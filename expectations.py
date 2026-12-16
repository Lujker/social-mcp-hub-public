"""Durable expectations and an outbox for matched replies."""
import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone


def _time(value):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        dt = datetime.fromtimestamp(value, timezone.utc)
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    else:
        raise ValueError('invalid timestamp')
    if dt.tzinfo is None:
        raise ValueError('timestamp must include timezone')
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _required(**values):
    for key, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{key} must be a non-empty string')


class Expectations:
    def __init__(self, path):
        self.path = str(path)
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS expectations (
                    op_id TEXT PRIMARY KEY, account TEXT NOT NULL, provider TEXT NOT NULL,
                    chat_id TEXT NOT NULL, user_id TEXT NOT NULL, question TEXT NOT NULL,
                    handler TEXT NOT NULL, days REAL NOT NULL, source TEXT NOT NULL,
                    status TEXT NOT NULL, sent_at TEXT, message_id TEXT
                );
                CREATE TABLE IF NOT EXISTS expectation_inbound (
                    account TEXT NOT NULL, provider TEXT NOT NULL, chat_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, message_id TEXT NOT NULL, text TEXT NOT NULL,
                    occurred_at TEXT NOT NULL, reply_to TEXT, status TEXT NOT NULL,
                    expectation_id TEXT,
                    PRIMARY KEY (account, provider, chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS expectation_dispatch (
                    id INTEGER PRIMARY KEY, expectation_id TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending', lease_until TEXT
                );
            ''')

    @contextlib.contextmanager
    def _db(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def create(self, op_id, account, provider, chat_id, user_id, question,
               handler='collect', days=3, source='direct'):
        _required(op_id=op_id, account=account, provider=provider, chat_id=chat_id,
                  user_id=user_id, question=question, handler=handler, source=source)
        if isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 < days <= 3650:
            raise ValueError('days must be positive and at most 3650')
        values = (op_id, account, provider, chat_id, user_id, question, handler, days, source)
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO expectations VALUES (?,?,?,?,?,?,?,?,?, ?,NULL,NULL)', (*values, 'pending'))
            row = db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone()
            if tuple(row[k] for k in ('op_id','account','provider','chat_id','user_id','question','handler','days','source')) != values:
                raise ValueError('operation ID already has different expectation')
            return dict(row)

    def delivery(self, op_id, status, *, sent_at=None, message_id=None):
        if status not in ('pending', 'open', 'sent', 'rejected', 'unknown', 'failed', 'stale'):
            raise ValueError('invalid delivery status')
        if status in ('open', 'sent'):
            if sent_at is None:
                raise ValueError('sent_at required for delivered operation')
            sent_at = _time(sent_at)
            if message_id is not None:
                _required(message_id=message_id)
            status = 'open'
        with self._db() as db:
            row = db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone()
            if row is None:
                raise KeyError(op_id)
            if row['status'] in ('open', 'matched'):
                if status != 'open' or row['sent_at'] != sent_at or (message_id is not None and row['message_id'] not in (None, message_id)):
                    raise ValueError('cannot change confirmed delivery')
                if message_id and not row['message_id']:
                    db.execute('UPDATE expectations SET message_id=? WHERE op_id=?', (message_id, op_id))
            elif row['status'] in ('rejected', 'retired', 'stale') and status != row['status']:
                raise ValueError('cannot change terminal delivery')
            else:
                db.execute('UPDATE expectations SET status=?,sent_at=?,message_id=? WHERE op_id=?',
                           (status, sent_at, message_id, op_id))
            for event in db.execute("SELECT * FROM expectation_inbound WHERE status='deferred' ORDER BY occurred_at, message_id").fetchall():
                self._match(db, event)
            db.execute("DELETE FROM expectation_inbound WHERE status='unmatched'")
            return dict(db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone())

    def inbound(self, account, provider, chat_id, user_id, message_id, text, occurred_at, reply_to=None):
        _required(account=account, provider=provider, chat_id=chat_id, user_id=user_id,
                  message_id=message_id, text=text)
        if reply_to is not None:
            _required(reply_to=reply_to)
        occurred_at = _time(occurred_at)
        values = (account, provider, chat_id, user_id, message_id, text, occurred_at, reply_to)
        with self._db() as db:
            interested = db.execute("SELECT 1 FROM expectations WHERE account=? AND provider=? AND chat_id=? AND user_id=? AND status IN ('pending','unknown','open') LIMIT 1", (account, provider, chat_id, user_id)).fetchone()
            existing = db.execute('SELECT 1 FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND message_id=?', (account, provider, chat_id, message_id)).fetchone()
            if not interested and not existing:
                return {'status': 'unmatched', 'expectation_id': None}
            db.execute("INSERT OR IGNORE INTO expectation_inbound VALUES (?,?,?,?,?,?,?,?, 'deferred',NULL)", values)
            event = db.execute('SELECT * FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND message_id=?',
                               (account, provider, chat_id, message_id)).fetchone()
            if tuple(event[k] for k in ('account','provider','chat_id','user_id','message_id','text','occurred_at','reply_to')) != values:
                raise ValueError('message ID already has different event')
            if event['status'] == 'deferred':
                self._match(db, event)
            result = dict(db.execute('SELECT * FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND message_id=?',
                                   (account, provider, chat_id, message_id)).fetchone())
            if result['status'] == 'unmatched':
                db.execute('DELETE FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND message_id=?', (account, provider, chat_id, message_id))
            return result

    def _match(self, db, event):
        rows = db.execute('SELECT * FROM expectations WHERE account=? AND provider=? AND chat_id=? AND user_id=?',
                          (event['account'], event['provider'], event['chat_id'], event['user_id'])).fetchall()
        when = datetime.fromisoformat(event['occurred_at'])
        eligible = [r for r in rows if r['status'] == 'open' and
                    datetime.fromisoformat(r['sent_at']) <= when <= datetime.fromisoformat(r['sent_at']) + timedelta(days=r['days'])]
        waiting = any(r['status'] in ('pending', 'unknown') for r in rows)
        if event['reply_to'] is not None:
            waiting = waiting or any(r['message_id'] is None for r in eligible)
            eligible = [r for r in eligible if r['message_id'] == event['reply_to']]
        if len(eligible) == 1 and (event['reply_to'] is not None or not waiting):
            self._attach(db, event, eligible[0])
            return
        status = 'ambiguous' if len(eligible) > 1 else 'deferred' if waiting else 'unmatched'
        db.execute('UPDATE expectation_inbound SET status=? WHERE account=? AND provider=? AND chat_id=? AND message_id=?',
                   (status, event['account'], event['provider'], event['chat_id'], event['message_id']))

    def _attach(self, db, event, expectation):
        db.execute("UPDATE expectations SET status='matched' WHERE op_id=?", (expectation['op_id'],))
        db.execute("UPDATE expectation_inbound SET status='matched',expectation_id=? WHERE account=? AND provider=? AND chat_id=? AND message_id=?",
                   (expectation['op_id'], event['account'], event['provider'], event['chat_id'], event['message_id']))
        if expectation['handler'] == 'crm-first-lesson':
            db.execute('INSERT OR IGNORE INTO expectation_dispatch(expectation_id) VALUES (?)', (expectation['op_id'],))

    def resolve(self, account, provider, chat_id, user_id, message_id, op_id):
        with self._db() as db:
            event = db.execute('SELECT * FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND user_id=? AND message_id=?',
                               (account, provider, chat_id, user_id, message_id)).fetchone()
            exp = db.execute('SELECT * FROM expectations WHERE op_id=? AND account=? AND provider=? AND chat_id=? AND user_id=?',
                             (op_id, account, provider, chat_id, user_id)).fetchone()
            if not event or not exp:
                raise KeyError('event or expectation not found')
            if event['status'] == 'matched' and event['expectation_id'] == op_id:
                return dict(event)
            if event['status'] != 'ambiguous' or exp['status'] != 'open':
                raise ValueError('event is not resolvable')
            when = datetime.fromisoformat(event['occurred_at'])
            if not datetime.fromisoformat(exp['sent_at']) <= when <= datetime.fromisoformat(exp['sent_at']) + timedelta(days=exp['days']):
                raise ValueError('expectation is outside the event window')
            if event['reply_to'] is not None and event['reply_to'] != exp['message_id']:
                raise ValueError('reply anchor does not match')
            self._attach(db, event, exp)
            return dict(db.execute('SELECT * FROM expectation_inbound WHERE account=? AND provider=? AND chat_id=? AND message_id=?',
                                   (account, provider, chat_id, message_id)).fetchone())

    def retire(self, op_id):
        with self._db() as db:
            row = db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone()
            if not row:
                raise KeyError(op_id)
            if row['status'] in ('open', 'pending', 'unknown'):
                db.execute("UPDATE expectations SET status='retired' WHERE op_id=?", (op_id,))
                for event in db.execute("SELECT * FROM expectation_inbound WHERE status='deferred' ORDER BY occurred_at, message_id").fetchall():
                    self._match(db, event)
                db.execute("DELETE FROM expectation_inbound WHERE status='unmatched'")
            return dict(db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone())

    def get(self, op_id):
        with self._db() as db:
            row = db.execute('SELECT * FROM expectations WHERE op_id=?', (op_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            if row['sent_at']:
                result['expires_at'] = _time(datetime.fromisoformat(row['sent_at']) + timedelta(days=row['days']))
                if row['status'] == 'open' and result['expires_at'] < _time(datetime.now(timezone.utc)):
                    result['status'] = 'expired'
            else:
                result['expires_at'] = None
            return result

    def has_interest(self, account, provider, chat_id, user_id):
        with self._db() as db:
            return bool(db.execute("SELECT 1 FROM expectations WHERE account=? AND provider=? AND chat_id=? AND user_id=? AND status IN ('pending','unknown','open') LIMIT 1", (account, provider, chat_id, user_id)).fetchone())

    def list(self, status=None, limit=100):
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError('invalid limit')
        with self._db() as db:
            rows = db.execute("SELECT e.*,i.message_id AS answer_id,i.text AS answer_text FROM expectations e LEFT JOIN expectation_inbound i ON i.expectation_id=e.op_id ORDER BY e.rowid DESC").fetchall()
            result = [dict(row) for row in rows]
            for row in result:
                row['expires_at'] = _time(datetime.fromisoformat(row['sent_at']) + timedelta(days=row['days'])) if row['sent_at'] else None
                if row['status'] == 'open' and row['expires_at'] < _time(datetime.now(timezone.utc)):
                    row['status'] = 'expired'
            return [row for row in result if status is None or row['status'] == status][:limit]

    def recovery_candidates(self):
        with self._db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM expectations WHERE status='open' ORDER BY rowid")]

    def pending_operations(self):
        with self._db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM expectations WHERE status='pending' ORDER BY rowid")]

    def ambiguous(self, limit=100):
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError('invalid limit')
        with self._db() as db:
            events = db.execute("SELECT * FROM expectation_inbound WHERE status='ambiguous' ORDER BY rowid LIMIT ?", (limit,)).fetchall()
            result = []
            for event in events:
                rows = db.execute("SELECT * FROM expectations WHERE account=? AND provider=? AND chat_id=? AND user_id=? AND status='open'", (event['account'], event['provider'], event['chat_id'], event['user_id'])).fetchall()
                when = datetime.fromisoformat(event['occurred_at'])
                candidates = [r['op_id'] for r in rows if datetime.fromisoformat(r['sent_at']) <= when <= datetime.fromisoformat(r['sent_at']) + timedelta(days=r['days']) and (event['reply_to'] is None or event['reply_to'] == r['message_id'])]
                result.append({**dict(event), 'candidate_ids': candidates})
            return result

    def list_inbound(self, status=None):
        with self._db() as db:
            return [dict(row) for row in db.execute('SELECT * FROM expectation_inbound' + (' WHERE status=?' if status else '') + ' ORDER BY rowid', (status,) if status else ())]

    def pending_dispatches(self):
        with self._db() as db:
            return [dict(row) for row in db.execute('''SELECT d.*, e.account,e.provider,e.chat_id,e.user_id,e.question,
                i.message_id,i.text,i.occurred_at FROM expectation_dispatch d
                JOIN expectations e ON e.op_id=d.expectation_id
                JOIN expectation_inbound i ON i.expectation_id=e.op_id WHERE d.status != 'done' ORDER BY d.id''')]

    def claim_dispatch(self, dispatch_id, *, now=None, lease_seconds=60):
        now = datetime.fromisoformat(_time(now or datetime.now(timezone.utc)))
        if not isinstance(lease_seconds, (int, float)) or isinstance(lease_seconds, bool) or not 0 < lease_seconds <= 86400:
            raise ValueError('invalid lease')
        with self._db() as db:
            row = db.execute('SELECT * FROM expectation_dispatch WHERE id=?', (dispatch_id,)).fetchone()
            if not row:
                raise KeyError(dispatch_id)
            if row['status'] == 'done' or (row['lease_until'] and row['lease_until'] > _time(now)):
                return None
            db.execute("UPDATE expectation_dispatch SET status='claimed',lease_until=? WHERE id=?", (_time(now + timedelta(seconds=lease_seconds)), dispatch_id))
            return dict(db.execute('SELECT * FROM expectation_dispatch WHERE id=?', (dispatch_id,)).fetchone())

    def ack_dispatch(self, dispatch_id):
        with self._db() as db:
            if not db.execute("UPDATE expectation_dispatch SET status='done',lease_until=NULL WHERE id=?", (dispatch_id,)).rowcount:
                raise KeyError(dispatch_id)
            return dict(db.execute('SELECT * FROM expectation_dispatch WHERE id=?', (dispatch_id,)).fetchone())
