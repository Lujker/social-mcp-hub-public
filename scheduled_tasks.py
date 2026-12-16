"""Owner-defined recurring tasks and their durable execution/approval state."""
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from reactions import Reactions, SLUG

PROFITABILITY_TASK = 'crm-branch-profitability'


def profitability_destination(instruction):
    links = re.findall(r'(?<!\S)https://t\.me/c/([1-9]\d{0,11})/([1-9]\d{0,9})(?!\S)', instruction, re.ASCII)
    if len(links) != 1:
        raise ValueError('Укажите одну ссылку Telegram на сообщение в группе отдельным словом')
    group, message = map(int, links[0])
    if not (group < 10**12 and message < 2**31):
        raise ValueError('Проверьте ссылку Telegram')
    accounts = re.findall(r'^Telegram-профиль: ([0-9a-f]{16})$', instruction, re.MULTILINE)
    if len(accounts) != 1:
        raise ValueError('Укажите отдельной строкой Telegram-профиль: ID')
    return {'account': accounts[0], 'chat_id': str(-10**12 - group), 'reply_to': message}


CRM_RUNNER = 'crm-first-lesson'
CRM_TASKS = {'crm-first-lesson-daily': 'Ежедневный опрос после первого занятия',
             'crm-first-lesson-poll': 'Проверка ответов на опрос после первого занятия'}


def legacy_filial_id():
    value = os.environ.get('SOCIAL_HUB_CRM_DEFAULT_BRANCH', '')
    return int(value) if re.fullmatch(r'[1-9][0-9]{0,18}', value) and int(value) < 2**63 else None
CRM_BRANCH_INSTRUCTION = CRM_TASKS['crm-first-lesson-daily']
CRM_BRANCH_ID = re.compile(r'crm-first-lesson-([1-9][0-9]{0,18})')


DIALOG_DEFAULTS = dict(mode='finish', prompt='', question='', days=3, max_clarifications=1,
                       participant_grant=False, report_mode='none', report_account='', report_recipient='')


_COUNTS = {'ноль': 0, 'один': 1, 'одна': 1, 'одно': 1, 'одного': 1, 'одну': 1,
           'два': 2, 'две': 2, 'двух': 2, 'три': 3, 'трех': 3, 'четыре': 4, 'пять': 5}
_COUNT = r'(?:\d+|' + '|'.join(_COUNTS) + ')'


def _prompt_limits(text, days, clarifications):
    lower = text.lower().replace('ё', 'е')
    if re.search(r'(?:срок ожидания|ждать|жди|ожидать)(?: ответа)?[ :—-]*(?:до )?\w+\s+(?:час|минут|недел|месяц)', lower):
        raise ValueError('Укажите срок ожидания в днях от 1 до 30')
    for key, patterns, label, default in (
        ('days', [rf'(?:срок ожидания(?: ответа)?|(?:ждать|жди|ожидать)(?: ответа)?)\s*[:—-]?\s*(?:до |не более )?({_COUNT})\s*(?:день|дня|дней|дн\.|суток|сутки)'],
         'Срок ожидания', days),
        ('max_clarifications', [rf'(?:максимум уточнений|число уточнений|лимит уточнений)\s*[:—-]?\s*({_COUNT})\b',
                                rf'(?:не более |максимум |(?:задай|задать) )({_COUNT})\s+уточн',
                                r'(без уточнений|не задава[йть]+ уточняющ|не уточняй)'],
         'Максимум уточнений', clarifications)):
        results = []
        for pattern in patterns:
            for match in re.finditer(pattern, lower):
                count = match[1]
                results.append(int(count) if count.isdecimal() else _COUNTS.get(count, 0))
        for line in lower.splitlines():
            if line.strip().startswith(label.lower()) and not any(re.search(p, line) for p in patterns):
                raise ValueError(f'Некорректное ограничение «{label}»')
        if len(set(results)) > 1:
            raise ValueError(f'Противоречивое ограничение «{label}»')
        value = results[0] if results else default
        if key == 'days':
            days = value
        else:
            clarifications = value
        if not results:
            text += ('\n' if text else '') + f'{label}: {value}' + (' дн.' if key == 'days' else '')
    return text, days, clarifications


def normalize_dialog(config):
    if not isinstance(config, dict) or config.keys() - DIALOG_DEFAULTS.keys():
        raise ValueError('Неизвестные параметры диалога')
    value = {**DIALOG_DEFAULTS, **config}
    for field, limit in [('prompt', 8000), ('question', 4000)]:
        if not isinstance(value[field], str) or len(value[field]) > limit:
            raise ValueError('Проверьте текст сценария')
        value[field] = value[field].strip()
    if value['mode'] == 'dialog' and not value['prompt']:
        raise ValueError('Укажите инструкцию диалога')
    if value['mode'] != 'finish':
        value['prompt'], value['days'], value['max_clarifications'] = _prompt_limits(value['prompt'], value['days'], value['max_clarifications'])
    if (value['mode'] not in ('finish', 'collect', 'dialog')
            or type(value['days']) is not int or not 1 <= value['days'] <= 30
            or type(value['max_clarifications']) is not int or not 0 <= value['max_clarifications'] <= 5
            or type(value['participant_grant']) is not bool
            or value['report_mode'] not in ('none', 'summary', 'immediate', 'alerts_digest') or len(value['prompt']) > 8000):
        raise ValueError('Проверьте режим, инструкцию и пределы диалога')
    if value['report_mode'] == 'none':
        value.update(report_account='', report_recipient='')
    elif (value['mode'] == 'finish' or not isinstance(value['report_recipient'], str)
            or not re.fullmatch(r'[1-9][0-9]{0,18}', value['report_recipient'])
            or not isinstance(value['report_account'], str)
            or not re.fullmatch(r'[0-9a-f]{16}', value['report_account'])):
        raise ValueError('Для отчёта укажите профиль Telegram и числовой ID получателя')
    return value


def _stored_dialog(raw):
    if not raw:
        return None
    data = json.loads(raw)
    for field in ('model', 'effort'):
        data.pop(field, None)
    return normalize_dialog(data)


def _schedule(schedule, timezone):
    if not isinstance(timezone, str) or not timezone or len(timezone) > 128:
        raise ValueError('Укажите часовой пояс IANA')
    try:
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError('Неизвестный часовой пояс') from None
    if isinstance(schedule, dict):
        kind = schedule.get('kind')
        if kind == 'interval' and set(schedule) == {'kind','minutes'}:
            value = schedule['minutes']
            if type(value) is int and 1 <= value <= 525600:
                return dict(kind=kind, minutes=value), zone
        if kind in ('weekdays','daily') and isinstance(schedule.get('time'), str):
            days = schedule.get('days')
            clock = schedule['time']
            if re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', clock):
                if kind == 'daily' and set(schedule) == {'kind','time'}:
                    return dict(kind=kind,time=clock), zone
                if (kind == 'weekdays' and set(schedule) == {'kind','time','days'} and
                        isinstance(days, list) and 1 <= len(days) <= 7 and
                        all(type(d) is int and 0 <= d <= 6 for d in days)):
                    return dict(kind=kind,time=clock,days=sorted(set(days))), zone
    raise ValueError('Проверьте интервал, время и дни недели')


def _calendar(schedule, zone, after, *, backwards=False):
    first = datetime.fromtimestamp(after, zone).date()
    hour, minute = map(int, schedule['time'].split(':'))
    for i in range(16):
        date = first + timedelta(days=-i if backwards else i)
        if date.weekday() not in schedule.get('days', range(7)):
            continue
        wall = datetime(date.year, date.month, date.day, hour, minute)
        # One run in a repeated local hour; a local time skipped by DST has no slot.
        slot = int(wall.replace(tzinfo=zone, fold=0).timestamp())
        if datetime.fromtimestamp(slot, zone).replace(tzinfo=None) == wall:
            if (backwards and slot <= after) or (not backwards and slot > after):
                return slot
    raise ValueError('Не удалось вычислить следующий запуск')


def _next(schedule, zone, after):
    if schedule['kind'] == 'interval':
        return after + schedule['minutes'] * 60
    return _calendar(schedule, zone, after)


def preview(schedule, timezone, now=None):
    spec, zone = _schedule(schedule, timezone)
    ts = int(time.time() if now is None else now)
    slots = []
    for _ in range(3):
        ts = _next(spec, zone, ts)
        slots.append(ts)
    return slots


class ScheduledTasks:
    def __init__(self, path):
        self.reactions = Reactions(path)
        self._db = self.reactions._db
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, runner TEXT NOT NULL, workspace_id TEXT NOT NULL,
                    instruction TEXT NOT NULL, schedule TEXT NOT NULL, timezone TEXT NOT NULL,
                    send_mode TEXT NOT NULL, enabled INTEGER NOT NULL, catch_up INTEGER NOT NULL, next_run INTEGER);
                CREATE TABLE IF NOT EXISTS scheduled_runs (
                    run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, task_name TEXT NOT NULL, trigger TEXT NOT NULL,
                    scheduled_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER, status TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT '', operation_id TEXT, valid INTEGER NOT NULL DEFAULT 1);
                CREATE UNIQUE INDEX IF NOT EXISTS scheduled_busy ON scheduled_runs(task_id)
                    WHERE status IN ('queued','running','dispatching');
                CREATE INDEX IF NOT EXISTS scheduled_run_history ON scheduled_runs(task_id,scheduled_at);
            """)
            db.execute('BEGIN IMMEDIATE')
            if 'expect_reply' not in {column[1] for column in db.execute('PRAGMA table_info(scheduled_tasks)')}:
                db.execute('ALTER TABLE scheduled_tasks ADD COLUMN expect_reply INTEGER NOT NULL DEFAULT 0')
            for table in ('scheduled_tasks', 'scheduled_runs'):
                if 'dialog_config' not in {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN dialog_config TEXT')
            if 'dialog_revoked' not in {r[1] for r in db.execute('PRAGMA table_info(scheduled_tasks)')}:
                db.execute('ALTER TABLE scheduled_tasks ADD COLUMN dialog_revoked INTEGER NOT NULL DEFAULT 0')
            if 'crm_branch_id' not in {r[1] for r in db.execute('PRAGMA table_info(scheduled_tasks)')}:
                db.execute('ALTER TABLE scheduled_tasks ADD COLUMN crm_branch_id INTEGER')
            if 'crm_branch_name' not in {r[1] for r in db.execute('PRAGMA table_info(scheduled_tasks)')}:
                db.execute('ALTER TABLE scheduled_tasks ADD COLUMN crm_branch_name TEXT')
            db.execute("UPDATE scheduled_tasks SET runner='codex' WHERE runner=? AND id IN (?,?)", (CRM_RUNNER, *CRM_TASKS))
            for table, field in [('agents','runner'), ('workspaces','workspace_id')]:
                for event in ('INSERT','UPDATE','DELETE'):
                    identity = 'OLD' if event == 'DELETE' else 'NEW'
                    ids = f'SELECT id FROM scheduled_tasks WHERE {field}={identity}.id'
                    # Existing profile edits use INSERT OR REPLACE; the INSERT trigger also sees replacements.
                    pause = (f'UPDATE scheduled_tasks SET enabled=0,next_run=NULL WHERE {field}=OLD.id;'
                             if event == 'DELETE' else '')
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS scheduled_on_{table}_{event}
                        AFTER {event} ON {table} BEGIN
                        {self._revoke_sql('task_id IN (' + ids + ')')};
                        {pause} END""")

    @staticmethod
    def _revoke_sql(where):
        return f"""UPDATE scheduled_runs SET valid=0,
            status=CASE WHEN status='pending' THEN 'stale'
                        WHEN status IN ('dispatching','sending','unknown') THEN 'unknown'
                        ELSE 'cancelled' END, finished_at=unixepoch()
            WHERE ({where}) AND valid=1 AND status IN
            ('queued','running','pending','dispatching','sending','unknown')"""

    @staticmethod
    def _row(db, id):
        row = db.execute('SELECT * FROM scheduled_tasks WHERE id=?',(id,)).fetchone()
        if not row:
            raise ValueError('Задача отсутствует')
        return row

    @staticmethod
    def _task(row):
        return dict(row, schedule=json.loads(row['schedule']), enabled=bool(row['enabled']),
                    catch_up=bool(row['catch_up']), expect_reply=bool(row['expect_reply']),
                    dialog_config=_stored_dialog(row['dialog_config']),
                    dialog_revoked=bool(row['dialog_revoked']))

    def get_task(self, task_id):
        with self._db() as db:
            return self._task(self._row(db, task_id))

    def dialog_context(self, task_id):
        with self._db() as db:
            return self._dialog_context(db, self._row(db, task_id))

    @staticmethod
    def _dialog_context(db, task):
        agent = db.execute('SELECT * FROM agents WHERE id=?', (task['runner'],)).fetchone()
        workspace = db.execute('SELECT id,name,document_scopes,working_directory FROM workspaces WHERE id=?',
                               (task['workspace_id'],)).fetchone()
        if not agent or (task['workspace_id'] and not workspace):
            raise ValueError('Профиль или рабочая область отсутствует')
        workspace = dict(workspace, document_scopes=json.loads(workspace['document_scopes'])) if workspace else None
        agent = dict(agent, private_terms=json.loads(agent['private_terms']), allow_history=bool(agent['allow_history']),
                     document_scopes=workspace['document_scopes'] if workspace else [],
                     working_directory=workspace['working_directory'] if workspace else '/work')
        return dict(agent=agent, workspace=workspace)

    def set_dialog_revoked(self, task_id, revoked):
        if type(revoked) is not bool:
            raise ValueError('Некорректное разрешение')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._row(db, task_id)
            db.execute('UPDATE scheduled_tasks SET dialog_revoked=? WHERE id=?', (revoked, task_id))
            if revoked:
                db.execute(self._revoke_sql('task_id=?'), (task_id,))
        return self.get_task(task_id)

    @staticmethod
    def _references(db, runner, workspace):
        if runner == CRM_RUNNER and not workspace:
            return
        if not db.execute('SELECT 1 FROM agents WHERE id=?', (runner,)).fetchone():
            raise ValueError('Профиль агента отсутствует')
        if workspace and not db.execute('SELECT 1 FROM workspaces WHERE id=?', (workspace,)).fetchone():
            raise ValueError('Рабочая область отсутствует')

    def save(self, id, name, runner, instruction, schedule, timezone, workspace_id='', send_mode='none',
             enabled=True, catch_up=False, *, provision=False, expect_reply=None, dialog_config=None,
             crm_branch_id=None, crm_branch_name=None):
        if (not all(isinstance(v,str) and SLUG.fullmatch(v) for v in (id,runner)) or
                not isinstance(name,str) or not 1 <= len(name.strip()) <= 100 or
                not isinstance(workspace_id,str) or (workspace_id and not SLUG.fullmatch(workspace_id)) or
                not isinstance(instruction,str) or not 1 <= len(instruction.strip()) <= 8000 or
                send_mode not in ('none','confirm','auto') or type(enabled) is not bool or type(catch_up) is not bool
                or (expect_reply is not None and type(expect_reply) is not bool) or expect_reply and send_mode == 'none'):
            raise ValueError('Проверьте параметры задачи')
        spec, zone = _schedule(schedule, timezone)
        spec_json = json.dumps(spec)
        branch = CRM_BRANCH_ID.fullmatch(id)
        if (crm_branch_id is not None or crm_branch_name is not None) and (
                not provision or type(crm_branch_id) is not int or not 1 <= crm_branch_id < 2**63
                or crm_branch_id == legacy_filial_id() or not branch or branch[1] != str(crm_branch_id) or enabled
                or not isinstance(crm_branch_name, str) or not 1 <= len(crm_branch_name.strip()) <= 60
                or '\x00' in crm_branch_name or any(0xd800 <= ord(c) <= 0xdfff for c in crm_branch_name)):
            raise ValueError('Некорректный филиал задачи CRM')
        if runner == CRM_RUNNER and (id in CRM_TASKS or crm_branch_id is not None):
            runner = 'codex'
        values = (id,name.strip(),runner,workspace_id,instruction.strip(),spec_json,timezone,send_mode,enabled,catch_up)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM scheduled_tasks WHERE id=?',(id,)).fetchone()
            stored_branch = old['crm_branch_id'] if old else None
            branch_name = old['crm_branch_name'] if old else crm_branch_name
            if crm_branch_id is not None and old and (crm_branch_id, crm_branch_name) != (stored_branch, branch_name):
                raise ValueError('ID филиала уже занят задачей с другими параметрами')
            if provision and old:
                return
            branch_id = stored_branch if old else crm_branch_id
            crm_instruction = CRM_BRANCH_INSTRUCTION if branch_id is not None else CRM_TASKS.get(id)
            if branch and not old and branch_id is None:
                raise ValueError('ID зарезервирован для задачи CRM')
            if (dialog_config is None and old and old['dialog_config']
                    and (expect_reply is None or expect_reply == bool(old['expect_reply']))):
                dialog_config = _stored_dialog(old['dialog_config'])
            encoded = None
            if dialog_config is not None:
                dialog_config = normalize_dialog(dialog_config)
                expect_reply = dialog_config['mode'] != 'finish'
                if dialog_config['participant_grant'] and (not expect_reply or send_mode != 'auto'):
                    raise ValueError('Разрешение для участников требует автоматической отправки с ожиданием ответа')
                if dialog_config['participant_grant'] and crm_instruction is None:
                    from task_dialog import pinned_participants
                    pinned_participants(instruction)
                    if not dialog_config['question']:
                        raise ValueError('Укажите первое сообщение участникам задачи')
                if expect_reply and send_mode == 'none':
                    raise ValueError('Для ожидания ответа включите отправку')
                encoded = json.dumps(dialog_config, ensure_ascii=False, sort_keys=True)
            elif expect_reply is None:
                expect_reply = bool(old and old['expect_reply'])
            if crm_instruction is not None or runner == CRM_RUNNER or (old and old['runner'] == CRM_RUNNER):
                if (crm_instruction is None
                        or (send_mode != 'confirm' and not (encoded and send_mode == 'auto'))
                        or (expect_reply and not encoded)
                        or instruction != crm_instruction or (not old and not provision)):
                    raise ValueError('Недопустимые параметры встроенной задачи')
            if id == PROFITABILITY_TASK:
                profitability_destination(instruction)
                if expect_reply or timezone != 'Europe/Moscow':
                    raise ValueError('Отчёт по доходности использует московские даты и завершается после отправки')
            if enabled and branch_id is not None and encoded is None:
                raise ValueError('Перед включением опроса филиала сохраните настройки сценария')
            self._references(db, runner, workspace_id)
            if old and tuple(old)[:10] == values and bool(old['expect_reply']) == expect_reply and old['dialog_config'] == encoded:
                return
            due = None
            if enabled:
                if old and old['enabled'] and old['schedule']==spec_json and old['timezone']==timezone:
                    due = old['next_run']
                else:
                    due = _next(spec, zone, int(time.time()))
            db.execute(self._revoke_sql('task_id=?'),(id,))
            db.execute('INSERT OR REPLACE INTO scheduled_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (*values,due,expect_reply,encoded,old['dialog_revoked'] if old else 0,branch_id,branch_name))

    def pause(self, id, paused=True):
        if type(paused) is not bool:
            raise ValueError('Проверьте состояние задачи')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db,id)
            if bool(row['enabled']) == (not paused):
                return
            due = None
            if not paused:
                if row['crm_branch_id'] is not None and not row['dialog_config']:
                    raise ValueError('Перед включением опроса филиала сохраните настройки сценария')
                self._references(db,row['runner'],row['workspace_id'])
                due = preview(json.loads(row['schedule']),row['timezone'])[0]
            db.execute(self._revoke_sql('task_id=?'),(id,))
            db.execute('UPDATE scheduled_tasks SET enabled=?,next_run=? WHERE id=?',(not paused,due,id))

    def remove(self, id):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._row(db,id)
            db.execute(self._revoke_sql('task_id=?'),(id,))
            db.execute('DELETE FROM scheduled_tasks WHERE id=?',(id,))

    def tasks(self):
        with self._db() as db:
            rows = [self._task(row) for row in db.execute('SELECT * FROM scheduled_tasks ORDER BY name,id')]
        for row in rows:
            due = row['next_run']
            row['upcoming'] = ([due]+preview(row['schedule'],row['timezone'],due)[:2] if due is not None else [])
        return rows

    def history(self, task_id=None):
        with self._db() as db:
            rows = [dict(row) for row in db.execute("""SELECT run_id, task_id, task_name, trigger,
                    scheduled_at, started_at, finished_at, status, result, operation_id FROM scheduled_runs
                    WHERE (? IS NULL OR task_id=?) ORDER BY rowid DESC LIMIT 100""",(task_id,task_id))]
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_report_dispatches'").fetchone():
                from task_dialog_reports import DialogReports
                for run in rows:
                    dispatch = DialogReports.dispatch_status_db(db, run['task_id'], run['run_id'])
                    if dispatch is not None:
                        run['dispatch'] = dispatch
            return rows

    @staticmethod
    def _busy(db, id):
        return db.execute("""SELECT 1 FROM scheduled_runs WHERE task_id=?
            AND status IN ('queued','running','dispatching')""",(id,)).fetchone() is not None

    @staticmethod
    def _add_run(db, row, trigger, slot, status):
        key = uuid.uuid4().hex
        db.execute("""INSERT INTO scheduled_runs(run_id,task_id,task_name,trigger,scheduled_at,status,finished_at,dialog_config)
            VALUES(?,?,?,?,?,?,?,?)""",(key,row['id'],row['name'],trigger,slot,status,
                                       int(time.time()) if status=='skipped' else None,row['dialog_config']))
        return key

    def manual(self, id, *, crm_preview=False):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db,id)
            if crm_preview and id != PROFITABILITY_TASK and id not in CRM_TASKS and row['crm_branch_id'] is None:
                raise ValueError('Проверка без отправки доступна для задачи CRM')
            self._references(db,row['runner'],row['workspace_id'])
            if row['dialog_revoked']:
                raise ValueError('Разрешение сценария отозвано')
            if self._busy(db,id):
                raise ValueError('Задача уже запущена')
            return self._add_run(db,row,'preview' if crm_preview else 'manual',int(time.time()),'queued')

    def _tick(self, db, now, startup=False):
        due = db.execute('SELECT * FROM scheduled_tasks WHERE enabled=1 AND next_run<=? ORDER BY next_run,id',
                         (now,)).fetchall()
        for row in due:
            spec = json.loads(row['schedule'])
            slot = row['next_run']
            if spec['kind']=='interval':
                step = spec['minutes']*60
                latest = slot + ((now-slot)//step)*step
                following = latest+step
            else:
                zone = ZoneInfo(row['timezone'])
                latest = _calendar(spec,zone,now,backwards=True)
                following = _next(spec,zone,now)
            # Ignore all but the latest missed slot. Small polling delays are normal.
            missed = startup or (now-latest >= 60)
            status = 'skipped' if row['dialog_revoked'] or self._busy(db,row['id']) or (missed and not row['catch_up']) else 'queued'
            self._add_run(db,row,'scheduled',latest,status)
            db.execute('UPDATE scheduled_tasks SET next_run=? WHERE id=?',(following,row['id']))

    def recover(self):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""UPDATE scheduled_runs SET valid=CASE WHEN status='dispatching' THEN valid ELSE 0 END,
                 finished_at=unixepoch(),status='unknown' WHERE status IN ('running','dispatching','sending')""")
            self._tick(db,int(time.time()),startup=True)

    def claim(self):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            now = int(time.time())
            self._tick(db,now)
            run=db.execute("SELECT * FROM scheduled_runs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not run:
                return None
            task=self._task(self._row(db,run['task_id']))
            task['dialog_config'] = _stored_dialog(run['dialog_config'])
            try:
                context = self._dialog_context(db, task)
            except ValueError:
                db.execute("UPDATE scheduled_runs SET status='cancelled',valid=0,finished_at=? WHERE run_id=?",
                           (now,run['run_id']))
                return None
            db.execute("UPDATE scheduled_runs SET status='running',started_at=? WHERE run_id=?",(now,run['run_id']))
            return dict(task,run_id=run['run_id'],scheduled_at=run['scheduled_at'],trigger=run['trigger'],
                        **context)

    def perform(self, run_id, callback):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM scheduled_runs WHERE run_id=? AND valid AND status='running'",
                              (run_id,)).fetchone():
                raise ValueError('Запуск отозван')
            return callback()

    def active(self, run_id):
        with self._db() as db:
            return bool(db.execute("SELECT 1 FROM scheduled_runs WHERE run_id=? AND valid AND status='running'",
                                   (run_id,)).fetchone())

    def finish(self, run_id, status, result='', operation_id=None, *, before_finish=None):
        if status not in ('done','skipped','failed','unknown','cancelled'):
            raise ValueError('Недопустимый статус результата')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._tick(db,int(time.time()))
            finished = db.execute("""UPDATE scheduled_runs SET status=?, result=?, finished_at=unixepoch(),operation_id=?
                          WHERE run_id=? AND valid AND status='running'""",(status,result,operation_id,run_id)).rowcount
            if finished and before_finish:
                before_finish(db)
            return bool(finished)

    def reserve_delivery(self, run_id, mode, text):
        if mode not in ('confirm','auto') or not isinstance(text,str) or not text.strip() or len(text)>4000:
            return False
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT task_id,scheduled_at,trigger FROM scheduled_runs WHERE run_id=? AND valid AND status='running'",
                             (run_id,)).fetchone()
            if row and row['task_id'] == PROFITABILITY_TASK:
                start = datetime.fromtimestamp(row['scheduled_at'], ZoneInfo('Europe/Moscow')).replace(
                    hour=0, minute=0, second=0, microsecond=0)
                prior = db.execute("""SELECT 1 FROM scheduled_runs WHERE task_id=? AND run_id!=?
                    AND scheduled_at>=? AND scheduled_at<? AND operation_id=run_id
                    AND status IN ('dispatching','pending','sending','sent','unknown')
                    AND NOT (?='scheduled' AND trigger='manual' AND status='sent' AND scheduled_at<?)""",
                    (PROFITABILITY_TASK, run_id, start.timestamp(), (start + timedelta(days=1)).timestamp(),
                     row['trigger'], row['scheduled_at'])).fetchone()
                if prior:
                    db.execute("""UPDATE scheduled_runs SET status='skipped',finished_at=unixepoch(),
                        result='За эту дату уже зарегистрирована отправка' WHERE run_id=?""", (run_id,))
                    return False
            return bool(db.execute("""UPDATE scheduled_runs SET status='dispatching',operation_id=run_id,result=?
                WHERE run_id=? AND valid AND status='running' AND task_id IN (
                    SELECT id FROM scheduled_tasks WHERE send_mode=?)""",(text,run_id,mode)).rowcount)

    def can_approve(self, run_id):
        with self._db() as db:
            return bool(db.execute("""SELECT 1 FROM scheduled_runs r JOIN scheduled_tasks t ON r.task_id=t.id
                   WHERE r.run_id=? AND r.valid AND r.status IN ('dispatching','unknown','pending')
                     AND t.send_mode='confirm' AND r.operation_id=r.run_id""",(run_id,)).fetchone())

    def claim_approval(self, run_id):
        with self._db() as db:
            return bool(db.execute("""UPDATE scheduled_runs SET status='sending' WHERE run_id=? AND valid
                   AND operation_id=run_id AND status IN ('dispatching','unknown','pending') AND task_id IN
                   (SELECT id FROM scheduled_tasks WHERE send_mode='confirm')""",(run_id,)).rowcount)

    def decide(self, run_id, status):
        if status not in ('sent','pending','rejected','stale','failed','unknown'):
            raise ValueError('Недопустимый статус отправки')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._tick(db,int(time.time()))
            if status=='pending':
                condition="valid AND status='dispatching'"
            else:
                condition="status IN ('pending','dispatching','sending','unknown')"
            db.execute(f"""UPDATE scheduled_runs SET status=?,finished_at=unixepoch()
                      WHERE run_id=? AND operation_id=run_id AND {condition}""",(status,run_id))
