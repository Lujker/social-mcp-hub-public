"""Private queue for opt-in message reactions and their delivery receipts."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reaction_actions import document_request, perform_document, private_output_reason
from reaction_context import CHAR_LIMIT, MESSAGE_LIMIT
from reaction_documents import prepare_scopes, workspace_alias

KINDS = ('dm', 'mention')
BUILTIN_MODELS = {'dsh': 'deepseek-flash', 'codex': 'gpt-6.2-sol'}
SLUG = re.compile(r'[a-z][a-z0-9_-]{0,63}')
PROMPT = (Path(__file__).parent / 'skills/social-mcp-hub/reaction-template.md').read_text(encoding='utf-8').strip()


class Reactions:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS rules (
                    account TEXT, kind TEXT, chat_id TEXT, runner TEXT, enabled INTEGER,
                    PRIMARY KEY (account, kind, chat_id));
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, account TEXT, kind TEXT, chat_id TEXT,
                    message_id TEXT, selector TEXT, runner TEXT, status TEXT, created TEXT,
                    text TEXT, draft TEXT, error TEXT, lease_until REAL, token TEXT,
                    UNIQUE(account, chat_id, message_id));
                CREATE TABLE IF NOT EXISTS published_replies (
                    account TEXT, chat_id TEXT, message_id TEXT, event_id INTEGER NOT NULL,
                    PRIMARY KEY(account,chat_id,message_id));
                CREATE INDEX IF NOT EXISTS reaction_queue ON events(status, id);
            ''')
            if db.execute('PRAGMA user_version').fetchone()[0] < 7:
                db.execute('BEGIN IMMEDIATE')
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version < 1:
                    db.execute("ALTER TABLE rules ADD COLUMN action TEXT NOT NULL DEFAULT 'draft'")
                    db.execute("ALTER TABLE events ADD COLUMN action TEXT NOT NULL DEFAULT 'draft'")
                    db.execute('ALTER TABLE events ADD COLUMN operation_id TEXT')
                    db.execute('CREATE UNIQUE INDEX reaction_operation ON events(operation_id)')
                if version < 2:
                    db.execute("ALTER TABLE rules ADD COLUMN require_confirmation INTEGER NOT NULL DEFAULT 1")
                    db.execute("ALTER TABLE rules ADD COLUMN chat_label TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE events ADD COLUMN require_confirmation INTEGER NOT NULL DEFAULT 1")
                    db.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL, backend TEXT NOT NULL, "
                               "model TEXT NOT NULL, owner_instructions TEXT NOT NULL)")
                    for backend, model in BUILTIN_MODELS.items():
                        db.execute("INSERT INTO agents VALUES (?,?,?,?,?)",
                                   (backend, 'DSH' if backend == 'dsh' else 'Codex', backend, model, ''))
                    db.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), allow_autonomous INTEGER NOT NULL)")
                    db.execute("INSERT INTO settings VALUES (1,0)")
                    db.execute('PRAGMA user_version=2')
                if version < 3:
                    db.execute("ALTER TABLE agents ADD COLUMN boundary_instructions TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE agents ADD COLUMN allow_history INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE agents ADD COLUMN document_scopes TEXT NOT NULL DEFAULT '[]'")
                    db.execute("ALTER TABLE agents ADD COLUMN private_terms TEXT NOT NULL DEFAULT '[]'")
                    db.execute('PRAGMA user_version=3')
                if version < 4:
                    db.execute('ALTER TABLE events ADD COLUMN continuation INTEGER NOT NULL DEFAULT 0')
                    db.execute('ALTER TABLE events ADD COLUMN context_requested INTEGER NOT NULL DEFAULT 0')
                    db.execute('ALTER TABLE events ADD COLUMN context_anchor_id TEXT')
                    db.execute("ALTER TABLE events ADD COLUMN context_status TEXT")
                    db.execute("ALTER TABLE events ADD COLUMN context_count INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE events ADD COLUMN context_chars INTEGER NOT NULL DEFAULT 0")
                    db.execute('PRAGMA user_version=4')
                if version < 5:
                    db.execute("ALTER TABLE agents ADD COLUMN working_directory TEXT NOT NULL DEFAULT '/work'")
                    db.execute('PRAGMA user_version=5')
                if version < 6:
                    db.execute('''CREATE TABLE workspaces (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, document_scopes TEXT NOT NULL,
                        working_directory TEXT NOT NULL, legacy_runner TEXT UNIQUE)''')
                    db.execute("""INSERT INTO workspaces SELECT 'ws-' || lower(hex(randomblob(16))),name,
                                  document_scopes,working_directory,id FROM agents WHERE document_scopes!='[]'""")
                    db.execute('ALTER TABLE agents DROP COLUMN document_scopes')
                    db.execute('ALTER TABLE agents DROP COLUMN working_directory')
                    # NULL selects the legacy client's profile area; the empty string explicitly grants nothing.
                    db.execute('ALTER TABLE rules ADD COLUMN workspace_id TEXT')
                    db.execute("ALTER TABLE events ADD COLUMN workspace_id TEXT NOT NULL DEFAULT ''")
                    db.execute("UPDATE events SET workspace_id=coalesce((SELECT id FROM workspaces "
                               "WHERE legacy_runner=events.runner),'') WHERE status IN ('queued','running','pending','unknown')")
                    db.execute('PRAGMA user_version=6')
                if version < 7:
                    if "effort" not in {r[1] for r in db.execute("PRAGMA table_info(agents)")}:
                        db.execute("ALTER TABLE agents ADD COLUMN effort TEXT NOT NULL DEFAULT 'medium'")
                    db.execute('PRAGMA user_version=7')


    @contextlib.contextmanager
    def _db(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def workspaces(self):
        with self._db() as db:
            return [dict(row, document_scopes=json.loads(row['document_scopes'])) for row in db.execute(
                'SELECT id,name,document_scopes,working_directory FROM workspaces ORDER BY name,id')]

    def save_workspace(self, id, name, document_scopes, working_directory=None):
        if not isinstance(id, str) or not SLUG.fullmatch(id) or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError('Проверьте название и идентификатор рабочей области')
        scopes = prepare_scopes(document_scopes)
        if not scopes:
            raise ValueError('Добавьте в область хотя бы один файл или папку')
        if working_directory is None:
            working_directory = '/work/' + scopes[0]['alias'] if len(scopes) == 1 and scopes[0].get('kind') != 'file' else '/work'
        workspace_alias(working_directory, scopes)
        fields = (name.strip(), json.dumps(scopes, ensure_ascii=False), working_directory)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT name,document_scopes,working_directory FROM workspaces WHERE id=?', (id,)).fetchone()
            if old and tuple(old) == fields:
                return
            db.execute("""INSERT INTO workspaces(id,name,document_scopes,working_directory) VALUES (?,?,?,?)
                          ON CONFLICT(id) DO UPDATE SET name=excluded.name,document_scopes=excluded.document_scopes,
                          working_directory=excluded.working_directory""", (id, *fields))
            if old and tuple(old)[1:] != fields[1:]:
                self._invalidate(db, 'workspace_id=?', (id,))

    @staticmethod
    def _used_by_task(db, area_id):
        return (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_tasks'").fetchone()
                and db.execute('SELECT 1 FROM scheduled_tasks WHERE workspace_id=? LIMIT 1', (area_id,)).fetchone())

    def remove_workspace(self, id):
        if not isinstance(id, str):
            raise ValueError('Неизвестная рабочая область')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._used_by_task(db, id):
                raise ValueError('Сначала смените рабочую область в регулярных задачах')
            if db.execute("""SELECT 1 FROM rules r JOIN workspaces w
                              ON r.workspace_id=w.id OR (r.workspace_id IS NULL AND r.runner=w.legacy_runner)
                              WHERE w.id=? LIMIT 1""", (id,)).fetchone():
                raise ValueError('Сначала смените рабочую область в привязанных правилах')
            if db.execute('DELETE FROM workspaces WHERE id=?', (id,)).rowcount != 1:
                raise ValueError('Рабочая область отсутствует')
            self._invalidate(db, 'workspace_id=?', (id,))

    _agents_query = """SELECT a.*,coalesce(w.document_scopes,'[]') AS document_scopes,
                       coalesce(w.working_directory,'/work') AS working_directory
                       FROM agents a LEFT JOIN workspaces w ON w.legacy_runner=a.id"""

    def agents(self):
        with self._db() as db:
            return [self._decode_agent(row) for row in db.execute(self._agents_query + ' ORDER BY a.name,a.id')]

    @staticmethod
    def _decode_agent(row):
        return dict(row, allow_history=bool(row['allow_history']),
                    document_scopes=json.loads(row['document_scopes']), private_terms=json.loads(row['private_terms']))

    @staticmethod
    def backends():
        folder = Path.home() / '.config/social-mcp-hub/reaction-adapters'
        names = set(BUILTIN_MODELS)
        if folder.is_dir():
            names.update(p.name for p in folder.iterdir() if SLUG.fullmatch(p.name)
                         and not p.is_symlink() and p.is_file() and os.access(p, os.X_OK))
        return sorted(names)

    def save_agent(self, id, name, backend, model, owner_instructions, **policy):
        if not isinstance(id, str) or not SLUG.fullmatch(id) or backend not in self.backends():
            raise ValueError('Неизвестный агент или адаптер')
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 100
                or not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model)
                or not isinstance(owner_instructions, str) or len(owner_instructions.strip()) > 8000
                or (not owner_instructions.strip() and id not in BUILTIN_MODELS)):
            raise ValueError('Проверьте имя, модель и инструкцию владельца')
        values = (id, name.strip(), backend, model, owner_instructions.strip())
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute(self._agents_query + ' WHERE a.id=?', (id,)).fetchone()
            previous = (self._decode_agent(old) if old else
                        dict(boundary_instructions='', allow_history=False, document_scopes=[], private_terms=[],
                             working_directory='/work'))
            fields = ('boundary_instructions', 'allow_history', 'document_scopes', 'private_terms', 'working_directory')
            effort = policy.pop('effort', previous.get('effort', 'medium'))
            if effort not in ('low', 'medium', 'high'):
                raise ValueError('Проверьте уровень рассуждения')
            if set(policy) - set(fields):
                raise ValueError('Неизвестный параметр ограничений')
            boundary, history, scopes, terms, directory = (policy.get(k, previous[k]) for k in fields)
            if (not isinstance(boundary, str) or len(boundary) > 8000 or type(history) is not bool
                    or not isinstance(terms, list) or len(terms) > 100
                    or any(not isinstance(v,str) or not v.strip() or len(v)>256 for v in terms)):
                raise ValueError('Проверьте ограничения профиля')
            if 'document_scopes' in policy:
                scopes = prepare_scopes(scopes)
            if 'working_directory' not in policy and not any(directory == '/work/' + s['alias'] for s in scopes):
                directory = '/work'
            workspace_alias(directory, scopes)
            terms = list(dict.fromkeys(t.strip() for t in terms))
            values += (boundary.strip(), int(history), json.dumps(terms, ensure_ascii=False), effort)
            fields_changed = previous['document_scopes'] != scopes or previous['working_directory'] != directory
            if old and not fields_changed and tuple(old)[:len(values)] == values:
                return
            db.execute('INSERT OR REPLACE INTO agents(id,name,backend,model,owner_instructions,'
                       'boundary_instructions,allow_history,private_terms,effort) VALUES(?,?,?,?,?,?,?,?,?)', values)
            if fields_changed:
                # An old profile editor controls only its implicit grants, never other explicit rules.
                old_area = db.execute('SELECT id,name FROM workspaces WHERE legacy_runner=?', (id,)).fetchone()
                if old_area and (self._used_by_task(db, old_area['id']) or db.execute(
                        'SELECT 1 FROM rules WHERE workspace_id=? LIMIT 1', (old_area['id'],)).fetchone()):
                    db.execute('UPDATE workspaces SET legacy_runner=NULL WHERE id=?', (old_area['id'],))
                    old_area = None
                if scopes:
                    area_id = old_area['id'] if old_area else 'ws-' + uuid.uuid4().hex
                    area_name = old_area['name'] if old_area else name.strip()
                    db.execute('INSERT OR REPLACE INTO workspaces VALUES(?,?,?,?,?)', (area_id, area_name,
                               json.dumps(scopes, ensure_ascii=False), directory, id))
                elif old_area:
                    db.execute('DELETE FROM workspaces WHERE id=?', (old_area['id'],))
            self._invalidate(db, 'runner=?', (id,))

    @staticmethod
    def _invalidate(db, where, args):
        # If dispatch already started, preserve uncertainty until the connector reports its outcome.
        db.execute(f"""UPDATE events SET status=CASE status WHEN 'unknown' THEN 'unknown'
                          WHEN 'pending' THEN 'stale' ELSE 'cancelled' END,
                       text=NULL,token=CASE WHEN status='unknown' THEN 'invalidated' END
                       WHERE ({where}) AND status IN ('queued','running','pending','unknown')""", args)

    def remove_agent(self, id):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not isinstance(id, str) or db.execute('DELETE FROM agents WHERE id=?', (id,)).rowcount != 1:
                raise ValueError('Агент отсутствует')
            db.execute('UPDATE workspaces SET legacy_runner=NULL WHERE legacy_runner=?', (id,))
            db.execute("UPDATE rules SET workspace_id=coalesce(workspace_id,''),enabled=0 WHERE runner=?", (id,))
            self._invalidate(db, 'runner=?', (id,))

    def allow_autonomous(self):
        with self._db() as db:
            return bool(db.execute('SELECT allow_autonomous FROM settings WHERE id=1').fetchone()[0])

    def set_allow_autonomous(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('Ожидается переключатель подтверждений')
        with self._db() as db:
            db.execute('UPDATE settings SET allow_autonomous=? WHERE id=1', (enabled,))

    def must_confirm(self, account, kind, chat_id):
        with self._db() as db:
            db.execute('BEGIN')
            rule = self._match(db, account, kind, chat_id)
            return (not rule or not rule['enabled'] or rule['action'] != 'reply'
                    or bool(rule['require_confirmation'])
                    or not db.execute('SELECT allow_autonomous FROM settings WHERE id=1').fetchone()[0])

    def rule(self, account, kind, runner, enabled, chat_id='', action='draft', require_confirmation=True, chat_label='', workspace_id=None):
        if (not isinstance(account, str) or not account or kind not in KINDS or not isinstance(runner, str)
                or action not in ('draft', 'reply')):
            raise ValueError('invalid reaction rule')
        if (type(enabled) is not bool or not isinstance(chat_id, str) or type(require_confirmation) is not bool
                or not isinstance(chat_label, str) or len(chat_label) > 256):
            raise ValueError('invalid reaction selector')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM agents WHERE id=?', (runner,)).fetchone():
                raise ValueError('Агент отсутствует')
            old = db.execute('SELECT runner,enabled,action,require_confirmation,chat_label,workspace_id FROM rules '
                             'WHERE account=? AND kind=? AND chat_id=?', (account, kind, chat_id)).fetchone()
            if workspace_id is None and old:
                workspace_id = old['workspace_id']
            if workspace_id is not None and (not isinstance(workspace_id, str) or workspace_id and not
                    db.execute('SELECT 1 FROM workspaces WHERE id=?', (workspace_id,)).fetchone()):
                raise ValueError('Рабочая область отсутствует')
            if old and tuple(old) == (runner, enabled, action, require_confirmation, chat_label, workspace_id):
                return
            db.execute('INSERT OR REPLACE INTO rules (account,kind,chat_id,runner,enabled,action,require_confirmation,chat_label,workspace_id) '
                       'VALUES (?,?,?,?,?,?,?,?,?)', (account, kind, chat_id, runner, enabled, action, require_confirmation, chat_label, workspace_id))
            self._invalidate(db, 'account=? AND kind=? AND (selector=? OR chat_id=?)', (account, kind, chat_id, chat_id))

    def rules(self):
        with self._db() as db:
            return [dict(row, enabled=bool(row['enabled']), require_confirmation=bool(row['require_confirmation']))
                    for row in db.execute("""SELECT r.account,r.kind,r.chat_id,r.runner,r.enabled,r.action,r.require_confirmation,
                                             r.chat_label,coalesce(r.workspace_id,w.id,'') AS workspace_id
                                             FROM rules r LEFT JOIN workspaces w ON w.legacy_runner=r.runner
                                             ORDER BY r.account,r.kind,r.chat_id""")]

    def remove_rule(self, account, kind, chat_id):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('DELETE FROM rules WHERE account=? AND kind=? AND chat_id=?',
                              (account, kind, chat_id)).rowcount:
                return False
            self._invalidate(db, 'account=? AND kind=? AND selector=?', (account, kind, chat_id))
            return True

    def recent(self, limit=30):
        with self._db() as db:
            return [dict(row) for row in db.execute('''SELECT id,account,kind,chat_id,runner,status,action,operation_id,
                   created,draft,error,context_status,context_count,context_chars FROM events ORDER BY id DESC LIMIT ?''', (max(0, min(100, limit)),))]

    @staticmethod
    def _match(db, account, kind, chat_id):
        return db.execute('''SELECT chat_id,runner,enabled,action,require_confirmation,
                             coalesce(workspace_id,(SELECT id FROM workspaces WHERE legacy_runner=rules.runner),'') AS workspace_id
                             FROM rules WHERE account=? AND kind=?
                             AND chat_id IN ('',?) ORDER BY length(chat_id) DESC LIMIT 1''',
                          (account, kind, str(chat_id))).fetchone()

    def matches(self, account, kind, chat_id):
        with self._db() as db:
            rule = self._match(db, account, kind, chat_id)
            return bool(rule and rule['enabled'])

    def ingest(self, account, kind, chat_id, message_id, text, *, continuation=False):
        if kind not in KINDS or not text or chat_id in ('', None) or message_id in ('', None):
            return False
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            rule = self._match(db, account, kind, chat_id)
            if not rule or not rule['enabled']:
                return False
            inserted = db.execute('''INSERT INTO events(account,kind,chat_id,message_id,selector,runner,
                                   action,status,text,created,continuation,workspace_id,require_confirmation) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?)
                                   ON CONFLICT(account,chat_id,message_id) DO NOTHING''',
                                  (account, kind, str(chat_id), str(message_id), rule['chat_id'],
                                   rule['runner'], rule['action'], text[:4000], datetime.now(timezone.utc).isoformat(), bool(continuation), rule['workspace_id'],
                                   rule['require_confirmation'] or not db.execute('SELECT allow_autonomous FROM settings WHERE id=1').fetchone()[0]))
            return bool(inserted.rowcount)

    def _claim(self, dm_window=0):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT e.id,e.account,e.kind,e.chat_id,e.message_id,e.continuation,e.context_requested,e.context_anchor_id,e.workspace_id,e.runner,e.action,e.text,e.require_confirmation,
                                a.backend,a.model,a.effort,a.owner_instructions,a.boundary_instructions,a.allow_history,
                                coalesce(w.document_scopes,'[]') AS document_scopes,a.private_terms,
                                coalesce(w.working_directory,'/work') AS working_directory FROM events e JOIN agents a ON a.id=e.runner
                                LEFT JOIN workspaces w ON w.id=e.workspace_id
                                WHERE (status='queued' AND (kind!='dm' OR created IS NULL OR created<=?))
                                   OR (status='running' AND lease_until<?) ORDER BY e.id LIMIT 1''',
                             ((datetime.now(timezone.utc) - timedelta(seconds=dm_window)).isoformat(), time.time())).fetchone()
            if not row:
                return None
            row = self._decode_agent(row)
            if dm_window and row['kind'] == 'dm':
                self._combine_dm(db, row, dm_window)
            token = uuid.uuid4().hex
            db.execute("UPDATE events SET status='running',token=?,lease_until=? WHERE id=?",
                       (token, time.time() + 180, row['id']))
            return dict(row, token=token)

    @staticmethod
    def _combine_dm(db, job, seconds):
        first = db.execute('SELECT status,created FROM events WHERE id=?', (job['id'],)).fetchone()
        if first['status'] != 'queued' or not first['created']:
            return
        until = (datetime.fromisoformat(first['created']) + timedelta(seconds=seconds)).isoformat()
        rows = db.execute("""SELECT id,message_id,text,require_confirmation,continuation FROM events
                             WHERE account=? AND kind='dm' AND chat_id=? AND runner=? AND action=?
                             AND workspace_id=? AND status='queued' AND id>? AND created<=? ORDER BY id""",
                          (job['account'], job['chat_id'], job['runner'], job['action'], job['workspace_id'], job['id'], until))
        for row in rows.fetchall():
            combined = job['text'] + '\n' + row['text']
            if len(combined) > 4000:
                break
            db.execute("UPDATE events SET status='merged',text=NULL WHERE id=?", (job['id'],))
            job['context_anchor_id'] = job['context_anchor_id'] or job['message_id']
            job['continuation'] = job['continuation'] or row['continuation']
            job.update(id=row['id'], message_id=row['message_id'], text=combined,
                       require_confirmation=job['require_confirmation'] or row['require_confirmation'])
            db.execute('UPDATE events SET text=?,require_confirmation=?,continuation=?,context_anchor_id=? WHERE id=?',
                       (combined, job['require_confirmation'], job['continuation'], job['context_anchor_id'], job['id']))

    def _reserve_request(self, job, request):
        with self._db() as db:
            return bool(db.execute("""UPDATE events SET context_requested=1,lease_until=?,context_status=?
                       WHERE id=? AND token=? AND status='running' AND context_requested=0""",
                       (time.time() + 180, 'requested' if request['action'] == 'request_context' else None,
                        job['id'], job['token'])).rowcount)

    def _record_context(self, job, result):
        messages = result.get('messages', [])
        with self._db() as db:
            db.execute("UPDATE events SET context_status=?,context_count=?,context_chars=? "
                       "WHERE id=? AND token=? AND status='running'",
                       (result['status'], len(messages), sum(len(m['text']) for m in messages),
                        job['id'], job['token']))

    def _with_active_job(self, job, action=None):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute("SELECT 1 FROM events WHERE id=? AND token=? AND status='running'",
                                (job['id'], job['token'])).fetchone()
            if not active:
                raise RunnerError('Правило или профиль изменились')
            if action is not None:
                return perform_document(job, action)

    async def _requested_data(self, job, request, read_context):
        unavailable = {'status': 'unavailable'}
        try:
            if request == {'action': 'request_context'}:
                if not job['allow_history'] or read_context is None:
                    return unavailable
                await asyncio.to_thread(self._with_active_job, job)
                anchor = {k: job[k] for k in ('id', 'account', 'kind', 'chat_id', 'message_id', 'context_anchor_id')}
                history = await read_context(anchor)
                if (not isinstance(history, list) or not 1 <= len(history) <= MESSAGE_LIMIT
                        or any(not isinstance(m, dict) or set(m) != {'role', 'text'}
                               or m['role'] not in ('account', 'participant')
                               or not isinstance(m['text'], str) for m in history)
                        or sum(len(m['text']) for m in history) > CHAR_LIMIT
                        or private_output_reason('\n'.join(m['text'] for m in history), job['private_terms'])):
                    return unavailable
                return {'status': 'available', 'messages': history}
            result = await asyncio.to_thread(self._with_active_job, job, request)
            return {'status': 'available', 'document_result': result}
        except Exception:
            # Neither provider diagnostics nor filesystem errors enter the model's input.
            return unavailable

    async def _draft(self, job, read_context):
        options = dict(kind=job['kind'], model=job['model'], effort=job.get('effort'), working_directory=job['working_directory'],
                       owner_instructions=job['owner_instructions'],
                       boundary_instructions=job['boundary_instructions'], continuation=bool(job['continuation']),
                       allow_history=bool(job['allow_history']), document_scopes=[
                           {k: s[k] for k in ('alias', 'kind', 'operations') if k in s} for s in job['document_scopes']])
        # A previous process may have completed a document mutation and lost its result.
        result = {'status': 'unavailable'} if job['context_requested'] else None
        listed_alias = None
        if result is None:
            decision = await run_draft(job['backend'], job['text'], **options)
            if not isinstance(decision, dict):
                return decision
            if not await asyncio.to_thread(self._reserve_request, job, decision):
                raise RunnerError('Запрос события уже обработан')
            result = await self._requested_data(job, decision, read_context)
            if decision.get('operation') == 'list' and result['status'] == 'available':
                listed_alias = decision['alias']
                result['listed_alias'] = listed_alias
            if decision['action'] == 'request_context':
                await asyncio.to_thread(self._record_context, job, result)
        await asyncio.to_thread(self._with_active_job, job)
        decision = await run_draft(job['backend'], job['text'], **options, request_result=result)
        if (listed_alias is not None and isinstance(decision, dict) and decision.get('operation') == 'read'
                and decision['alias'] == listed_alias):
            result = await self._requested_data(job, decision, read_context)
            await asyncio.to_thread(self._with_active_job, job)
            decision = await run_draft(job['backend'], job['text'], **options, request_result=result)
        if isinstance(decision, dict):
            raise RunnerError('Повторный запрос данных запрещён')
        return decision

    async def once(self, dispatch=None, deliver=None, *, dm_window=0, read_context=None):
        job = await asyncio.to_thread(self._claim, dm_window)
        if not job:
            return False
        status, draft, error = 'done', None, None
        try:
            draft = (await dispatch(job['runner'], job['text']) if dispatch else
                     await self._draft(job, read_context))
            if draft is None:
                status = 'skipped'
            elif not isinstance(draft, str) or not draft.strip() or len(draft) > 4000:
                raise RunnerError('Пустой или слишком длинный ответ исполнителя')
            elif private_output_reason(draft, job['private_terms']):
                status, error, draft = 'skipped', 'Ответ содержит защищённые данные', None
        except RunnerError as exc:
            status, error, draft = 'failed', str(exc), None
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            status, error, draft = 'failed', 'Исполнитель недоступен', None
        if status == 'done' and job['action'] == 'reply':
            if deliver is None:
                status, error = 'failed', 'Шлюз отправки недоступен'
            else:
                event = {key: job[key] for key in ('id', 'account', 'kind', 'chat_id', 'message_id')}
                event['source_text'] = job['text']
                event['require_confirmation'] = bool(job['require_confirmation'])
                event['operation_id'] = uuid.uuid4().hex
                # From this durable boundary a crash may hide a successful dispatch. Never replay it.
                claimed = await asyncio.to_thread(self._finish, job, 'unknown', draft, None, event['operation_id'])
                if claimed:
                    try:
                        outcome, _ = await deliver(event, draft)
                    except Exception:
                        outcome = 'unknown'
                    await asyncio.to_thread(self.decide, event['operation_id'], outcome, initial=True)
                return True
        await asyncio.to_thread(self._finish, job, status, draft, error)
        return True

    def can_approve(self, operation_id):
        # Manual sends have no event. A queued owner decision may race the dispatch receipt.
        with self._db() as db:
            row = db.execute('SELECT status,token FROM events WHERE operation_id=?', (operation_id,)).fetchone()
            return row is None or (row['status'] in ('unknown', 'pending') and row['token'] != 'invalidated')

    def decide(self, operation_id, status, *, initial=False):
        if not operation_id or status not in ('pending', 'sent', 'rejected', 'failed', 'unknown', 'stale'):
            return
        with self._db() as db:
            db.execute("""UPDATE events SET status=CASE WHEN token='invalidated' AND ?='pending' THEN 'stale' ELSE ? END,
                          token=CASE WHEN token='invalidated' AND ?='unknown' THEN token END WHERE operation_id=?
                          AND status IN ('unknown','pending') AND (?=0 OR token IN (operation_id,'invalidated'))""",
                       (status, status, status, operation_id, initial))


    def _finish(self, job, status, draft, error, operation_id=None):
        with self._db() as db:
            changed = db.execute("""UPDATE events SET status=?,draft=?,error=?,operation_id=?,text=NULL,token=?,
                          lease_until=NULL WHERE id=? AND token=? AND status='running'""",
                       (status, draft, error, operation_id, operation_id, job['id'], job['token'])).rowcount
            # Keep recent drafts visible while retaining deduplication keys for late redelivery.
            db.execute('''UPDATE events SET draft=NULL WHERE draft IS NOT NULL AND id <=
                          (SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET 200)''')
            return bool(changed)

    async def worker(self, deliver=None, read_context=None):
        while True:
            try:
                if await self.once(deliver=deliver, dm_window=3, read_context=read_context):
                    continue
            except sqlite3.OperationalError as exc:
                if getattr(exc, 'sqlite_errorcode', 0) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            await asyncio.sleep(1)


class RunnerError(Exception):
    """Public diagnostic, always static and free of private subprocess output."""


def _dsh_runtime():
    configured = os.environ.get('SOCIAL_HUB_DSH_ROOT')
    roots = [Path(configured)] if configured else sorted(Path.home().glob(
        '.nvm/versions/node/*/lib/node_modules/@deepseek-ai/dsh'), reverse=True)
    for root in roots:
        node = root.parents[3] / 'bin/node'
        if node.is_file() and (root / 'lib/bin.js').is_file():
            return node, root
    raise RunnerError('Не найдена установка DSH')


def _dsh_profile(home, model, instructions):
    # This profile lists every plugin explicitly. No shells, MCP clients, skills or host config.
    profile = home / '.dsh/profiles/reaction'
    profile.mkdir(parents=True)
    (profile / 'package.json').write_text(json.dumps({'name': 'draft-profile', 'private': True,
                                          'dsh': {'profile': {'bundles': []}}}))
    (profile / 'cordis.yml').write_text('[]\n')
    packages = ['llm', 'session', 'session-projection', 'agent',
                'tools', 'agent-loop', 'agent-default-model', 'system-prompt',
                'llm-deepseek-api-key', 'credentials-local', 'headless/startup']
    configs = {'agent-default-model': {'provider': 'deepseek-official', 'model': model},
               'system-prompt': {'includeHarnessIdentity': False, 'includeRuntimeContext': False,
                                 'personaPrefix': instructions}}
    rows = [{'id': name.replace('/', '-'), 'name': '@deepseek-ai/dsh-' + name,
             'config': configs.get(name, {})} for name in packages]
    # Headless receives only stdin; late-bind the resolved value after startup has parsed it.
    (profile / 'cordis.patch.yml').write_text('- insert:\n' + ''.join(
        '    - ' + json.dumps(row, ensure_ascii=False) + '\n' for row in rows) +
        "    - id: runner\n      name: '@deepseek-ai/dsh-headless'\n      inject: [headlessStartup]\n"
        '      config:\n        task: !!js ctx.headlessStartup.task\n        json: false\n')


def _sandbox(working_directory='/work'):
    if os.name == 'nt':
        raise RunnerError('Изолированный запуск реакций на Windows пока недоступен')
    bwrap = shutil.which('bwrap')
    if not bwrap:
        raise RunnerError('Для изолированного запуска требуется bubblewrap')
    args = [bwrap, '--die-with-parent', '--unshare-all', '--share-net', '--new-session',
            '--ro-bind', '/usr/lib', '/usr/lib', '--symlink', 'usr/lib', '/lib',
            '--ro-bind', '/usr/lib64', '/usr/lib64', '--symlink', 'usr/lib64', '/lib64',
            '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--dir', working_directory,
            '--tmpfs', '/private', '--chdir', working_directory, '--clearenv',
            '--setenv', 'HOME', '/private', '--setenv', 'PATH', '/bin', '--setenv', 'LANG', 'C.UTF-8']
    for path in ('/etc/resolv.conf', '/etc/hosts', '/etc/nsswitch.conf', '/etc/ssl/certs',
                 '/etc/ssl/openssl.cnf'):
        if Path(path).exists():
            args += ['--ro-bind', path, path]
    return args


async def _run(args, data, timeout=100, pass_fds=()):
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env={}, cwd='/', start_new_session=True, pass_fds=pass_fds)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
    if proc.returncode:
        raise RunnerError('Изолированный исполнитель завершился с ошибкой')
    return out


async def _authenticated_run(sandbox, path, credential, command, data):
    # The only credential mounted in the sandbox lives in an anonymous fd, including after SIGKILL.
    with os.fdopen(os.memfd_create('model-auth'), 'w+b') as handle:
        handle.write(credential)
        handle.seek(0)
        args = sandbox + ['--perms', '0600', '--ro-bind-data', str(handle.fileno()), path] + command
        result = await _run(args, data, pass_fds=(handle.fileno(),))
        return result.decode().strip()


async def _dsh(home, args, data, model, instructions):
    node, root = _dsh_runtime()
    _dsh_profile(home, model, instructions)
    # Extract the model grant only. The DSH store can also hold unrelated service credentials.
    store = Path.home() / '.dsh/.credentials.yaml'
    filter_key = """
const fs = require('node:fs');
const yaml = require(process.argv[1]);
const {version, refs} = yaml.parse(fs.readFileSync(0,'utf8'));
const key = refs.DEEPSEEK_API_KEY;
if (typeof key !== 'string' || !key) process.exit(1);
process.stdout.write(JSON.stringify({version, records:{}, refs:{DEEPSEEK_API_KEY:key}}));
"""
    key = await _run([str(node), '-e', filter_key, str(root / 'node_modules/yaml')], store.read_bytes(), 5)
    args += ['--ro-bind', str(node), '/bin/node', '--ro-bind', str(root), '/opt/dsh',
             '--dir', '/private/.dsh', '--bind', str(home / '.dsh/profiles'), '/private/.dsh/profiles',
             '--setenv', 'DSH_HOME', '/private/.dsh', '--setenv', 'DSH_TELEMETRY_MODE', 'OFF']
    command = ['/bin/node', '/opt/dsh/lib/bin.js', '--profile', 'reaction', '-']
    return await _authenticated_run(args, '/private/.dsh/.credentials.yaml', key, command, data)


_CODEX_DISABLE = ('shell_tool', 'apps', 'plugins', 'image_generation', 'multi_agent',
                  'view_image', 'sleep_tool', 'standalone_web_search', 'goals', 'code_mode_host',
                  'hooks', 'enable_request_compression')


async def _codex(home, args, data, model, instructions, effort=None):
    codex = shutil.which('codex') or str(Path.home() / '.local/bin/codex')
    args += ['--ro-bind', str(Path(codex).resolve()), '/bin/codex', '--setenv', 'CODEX_HOME',
             '/private/.codex', '--dir', '/private/.codex']
    # The CLI's exposed tools can change by release and by server-provided model metadata.
    # Use only a tested release and its own bundled catalog, checked on the actual wire.
    if (await _run(args + ['/bin/codex', '--version'], b'', 5)).strip() != b'codex-cli 0.173.0':
        raise RunnerError('Версия Codex требует проверки изоляции инструментов')
    catalog = await _run(args + ['/bin/codex', 'debug', 'models', '--bundled'], b'', 5)
    (home / 'models.json').write_bytes(catalog)
    credentials = json.loads((Path.home() / '.codex/auth.json').read_text())
    if credentials.get('auth_mode') == 'chatgpt':
        # Refresh belongs to the owner's harness; a disposable process may use its access token.
        credentials['tokens']['refresh_token'] = ''
        credentials['OPENAI_API_KEY'] = None
        base_url = 'https://chatgpt.com/backend-api/codex'
    elif credentials.get('OPENAI_API_KEY'):
        credentials = {'OPENAI_API_KEY': credentials['OPENAI_API_KEY']}
        base_url = 'https://api.openai.com/v1'
    else:
        raise RunnerError('Не найдена модельная авторизация Codex')
    args += ['--ro-bind', str(home / 'models.json'), '/config/models.json']
    provider = f'model_providers.reaction={{name="OpenAI",base_url="{base_url}",wire_api="responses",requires_openai_auth=true}}'
    command = ['/bin/codex', 'exec', '--strict-config', '--ignore-user-config',
             '--ignore-rules', '--ephemeral', '--skip-git-repo-check', '-s', 'read-only',
             '-m', model, *(['-c', 'model_reasoning_effort=' + json.dumps(effort)] if effort else []), '-c', 'model_provider="reaction"',
             '-c', 'developer_instructions=' + json.dumps(instructions, ensure_ascii=False),
             '-c', provider, '-c', 'model_catalog_json="/config/models.json"',
             '-c', 'analytics.enabled=false', '-c', 'approval_policy="never"', '-c', 'web_search="disabled"',
             '-c', 'tools.experimental_request_user_input.enabled=false',
             '--enable', 'skip_host_skill_discovery']
    for feature in _CODEX_DISABLE:
        command += ['--disable', feature]
    return await _authenticated_run(args, '/private/.codex/auth.json', json.dumps(credentials).encode(),
                                    command + ['-'], data)


def _reaction_response(output, default_alias=None):
    try:
        decision = json.loads(output)
    except (ValueError, RecursionError):
        raise RunnerError('Исполнитель вернул некорректное решение') from None
    if decision == {'action': 'request_context'}:
        return decision
    if isinstance(decision, dict) and decision.get('action') == 'document':
        if default_alias is not None and 'alias' not in decision:
            decision['alias'] = default_alias
        try:
            return document_request(decision)
        except ValueError:
            raise RunnerError('Некорректный запрос документа') from None
    if decision == {'action': 'skip'}:
        return None
    if isinstance(decision, dict) and set(decision) == {'action', 'text'} and decision['action'] == 'reply':
        text = decision['text']
        if isinstance(text, str) and text.strip() and len(text) <= 4000 and not any(
                0xD800 <= ord(c) <= 0xDFFF for c in text):
            return text.strip()
    raise RunnerError('Исполнитель вернул некорректное решение')


async def run_draft(runner, text, *, kind='dm', owner_instructions='', model=None,
                    continuation=False, boundary_instructions='', allow_history=False, document_scopes=(),
                    request_result=None, working_directory='/work', effort=None):
    if kind not in KINDS:
        raise RunnerError('Неизвестный тип события')
    default_alias = workspace_alias(working_directory, document_scopes)
    instructions = PROMPT + '\n\nГраницы профиля, установленные владельцем:\n' + boundary_instructions
    instructions += '\nРазрешена история исходного чата: ' + ('да' if allow_history else 'нет')
    instructions += '\nРазрешённые папки и действия: ' + json.dumps(document_scopes, ensure_ascii=False)
    if default_alias is not None:
        instructions += '\nДля документов без поля alias используется рабочая папка ' + json.dumps(default_alias, ensure_ascii=False)
    instructions += '\nРоль и стиль, заданные владельцем в этих границах:\n' + owner_instructions
    event = {'kind': kind, 'continuation': continuation, 'message': text}
    if request_result is not None:
        event['request_result'] = request_result
    output = await run_profile(runner, model, instructions, owner_instructions, event, working_directory, **({'effort': effort} if effort else {}))
    return _reaction_response(output, default_alias)


async def run_profile(runner, model, instructions, owner_instructions, event, working_directory, *, effort=None):
    data = json.dumps(event, ensure_ascii=False).encode()
    if os.name == 'nt' and runner == 'codex':
        from reaction_openai import ModelError, run_codex
        try:
            return await run_codex(model or BUILTIN_MODELS['codex'], instructions, event, **({'effort': effort} if effort else {}))
        except ModelError as exc:
            raise RunnerError(str(exc)) from None
    if os.name == 'nt' and runner == 'dsh':
        from win_dsh_runner import run_dsh
        try:
            return await run_dsh(model or BUILTIN_MODELS['dsh'], instructions, event)
        except (RuntimeError, ValueError, OSError, TimeoutError, UnicodeError):
            raise RunnerError('Не удалось получить ответ модели DSH') from None
    with tempfile.TemporaryDirectory(prefix='social-draft-') as tmp:
        home = Path(tmp)
        if runner == 'dsh':
            output = await _dsh(home, _sandbox(working_directory), data, model or BUILTIN_MODELS['dsh'], instructions)
        elif runner == 'codex':
            output = await _codex(home, _sandbox(working_directory), data, model or BUILTIN_MODELS['codex'], instructions, **({'effort': effort} if effort else {}))
        elif runner in Reactions.backends():
            # Owner-installed single executable. Mount no host harness config or MCP credentials.
            adapter = Path.home() / '.config/social-mcp-hub/reaction-adapters' / runner
            cmd = _sandbox(working_directory) + ['--ro-bind', str(adapter), '/bin/adapter',
                                '--ro-bind', '/usr/bin/python3', '/usr/bin/python3', '/bin/adapter']
            payload = dict(json.loads(data), model=model, owner_instructions=owner_instructions, system_instructions=instructions)
            output = (await _run(cmd, json.dumps(payload, ensure_ascii=False).encode())).decode().strip()
        else:
            raise RunnerError('Адаптер исполнения отсутствует')
    return output
