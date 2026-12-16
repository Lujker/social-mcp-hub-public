"""Deliver production dialogue reports to the Telegram recipient approved for the task."""
import asyncio
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone


DIGEST_PERIOD = 3 * 86400
INITIAL_DISPATCH_TIMEOUT = 600
DIALOG_STATUS = {
    'ready': 'В очереди на отправку',
    'sending': 'Отправляется',
    'approval': 'Ожидает подтверждения отправки',
    'busy': 'Уже идёт диалог, повторный опрос пропущен',
    'waiting': 'Ответа нет, ожидание продолжается',
    'expired': 'Срок ожидания истёк',
    'failed': 'Не удалось отправить сообщение',
    'unavailable': 'Аккаунт или отправка недоступны',
    'unknown': 'Результат отправки неизвестен',
    'needs_review': 'Диалог требует проверки',
    'completed': 'Диалог завершён',
    'stale': 'Отправка отменена',
    'denied': 'Отправка отклонена',
    'rejected': 'Отправка отклонена',
}


class DialogReports:
    def __init__(self, store):
        self.store = store
        with store._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS task_report_dialog_deliveries (
                    run_id TEXT NOT NULL, turn INTEGER NOT NULL, delivery_id TEXT NOT NULL,
                    PRIMARY KEY(run_id,turn,delivery_id)
                );
                CREATE TABLE IF NOT EXISTS task_report_items (
                    run_id TEXT NOT NULL, turn INTEGER NOT NULL, PRIMARY KEY(run_id,turn)
                );
                CREATE TABLE IF NOT EXISTS task_report_deliveries (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, account TEXT NOT NULL,
                    recipient TEXT NOT NULL, mode TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_report_unreached (
                    run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, batch_id TEXT NOT NULL,
                    config TEXT NOT NULL, send_mode TEXT NOT NULL, contact TEXT NOT NULL,
                    reason TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_report_digest_items (run_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS task_report_dispatches (
                    task_id TEXT NOT NULL, batch_id TEXT NOT NULL, config TEXT NOT NULL,
                    send_mode TEXT NOT NULL, failure TEXT, scheduled_at REAL NOT NULL, completed_at REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'waiting', PRIMARY KEY(task_id,batch_id)
                );
                CREATE TABLE IF NOT EXISTS task_report_participants (
                    task_id TEXT NOT NULL, batch_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    contact TEXT NOT NULL, reason TEXT, delivery TEXT,
                    PRIMARY KEY(task_id,batch_id,run_id)
                );
                CREATE TABLE IF NOT EXISTS task_report_incident_deliveries (
                    task_id TEXT NOT NULL, batch_id TEXT NOT NULL, delivery_id TEXT NOT NULL,
                    PRIMARY KEY(task_id,batch_id,delivery_id)
                );
            """)

    def record_participant(self, run_id, task_id, config, send_mode, *, batch_id, contact,
                           reason=None, delivery=None, db=None):
        if db is None:
            with self.store._db() as db:
                self.record_participant(run_id, task_id, config, send_mode, batch_id=batch_id,
                                        contact=contact, reason=reason, delivery=delivery, db=db)
            return
        if delivery not in (None, 'sent', 'unknown'):
            raise ValueError('Invalid prior participant delivery')
        db.execute("""INSERT INTO task_report_participants VALUES(?,?,?,?,?,?)
                      ON CONFLICT(task_id,batch_id,run_id) DO UPDATE SET
                      contact=excluded.contact,reason=excluded.reason,
                      delivery=CASE WHEN delivery='sent' THEN delivery
                                    ELSE COALESCE(excluded.delivery,delivery) END""",
                   (task_id, batch_id, run_id, contact, reason, delivery))
        if reason and not delivery and config['report_mode'] == 'alerts_digest':
            db.execute("INSERT OR IGNORE INTO task_report_unreached VALUES(?,?,?,?,?,?,?,?)",
                       (run_id, task_id, batch_id, json.dumps(config, ensure_ascii=False),
                        send_mode, contact, reason, time.time()))

    def complete_dispatch(self, task_id, batch_id, config, send_mode, *, failure=None,
                          scheduled_at=None, db=None):
        if db is None:
            with self.store._db() as db:
                self.complete_dispatch(task_id, batch_id, config, send_mode, failure=failure,
                                       scheduled_at=scheduled_at, db=db)
            return
        now = time.time()
        db.execute("""INSERT OR IGNORE INTO task_report_dispatches
                      (task_id,batch_id,config,send_mode,failure,scheduled_at,completed_at) VALUES(?,?,?,?,?,?,?)""",
                   (task_id, batch_id, json.dumps(config, ensure_ascii=False), send_mode,
                    failure, scheduled_at if scheduled_at is not None else now, now))

    @staticmethod
    def dispatch_outcomes(db, task, batch):
        rows = db.execute("""WITH roster AS (
                SELECT run_id,contact,reason,delivery FROM task_report_participants
                    WHERE task_id=:task AND batch_id=:batch
                UNION ALL
                SELECT d.run_id,d.contact,NULL,NULL FROM task_dialog_runs d
                    WHERE d.task_id=:task AND d.batch_id=:batch AND d.preview=0
                    AND NOT EXISTS (SELECT 1 FROM task_report_participants p
                        WHERE p.task_id=:task AND p.batch_id=:batch AND p.run_id=d.run_id)
                UNION ALL
                SELECT u.run_id,u.contact,u.reason,NULL FROM task_report_unreached u
                    WHERE u.task_id=:task AND u.batch_id=:batch
                    AND NOT EXISTS (SELECT 1 FROM task_report_participants p
                        WHERE p.task_id=:task AND p.batch_id=:batch AND p.run_id=u.run_id)
                    AND NOT EXISTS (SELECT 1 FROM task_dialog_runs d
                        WHERE d.run_id=u.run_id AND d.task_id=:task AND d.batch_id=:batch AND d.preview=0)
            )
            SELECT r.contact,r.reason,r.delivery,d.status,d.turn,d.batch_id,e.sent_at
            FROM roster r
            LEFT JOIN task_dialog_runs d ON d.run_id=r.run_id AND d.task_id=:task AND d.preview=0
            LEFT JOIN expectations e ON e.op_id=d.op_id
            ORDER BY r.contact,r.run_id""", {'task': task, 'batch': batch})
        outcomes = {'delivered': [], 'prior_delivered': [], 'manual': [], 'pending': [], 'in_flight': []}
        transport_failures = 0
        for row in rows:
            status = row['status']
            if (row['delivery'] == 'sent' or row['sent_at'] or row['turn']
                    or status in ('waiting', 'completed')):
                group = 'prior_delivered' if row['delivery'] == 'sent' or row['batch_id'] != batch else 'delivered'
            elif status in ('ready', 'sending'):
                group = 'in_flight'
            elif status in ('approval', 'unknown', 'busy', 'cancelled', 'revoked') or row['delivery'] == 'unknown':
                group = 'pending'
            elif row['reason'] or status in ('failed', 'unavailable', 'denied', 'rejected', 'stale',
                                             'expired', 'needs_review'):
                group = 'manual'
                if row['batch_id'] == batch and status in ('failed', 'unavailable'):
                    transport_failures += 1
            else:
                group = 'pending'
            reason = DIALOG_STATUS.get(status, 'Результат автоматической отправки не подтверждён')
            outcomes[group].append((row['contact'], row['reason'] if group == 'manual' and row['reason'] else reason))
        return outcomes, transport_failures

    def dispatch_status(self, task_id, batch_id):
        with self.store._db() as db:
            return self.dispatch_status_db(db, task_id, batch_id)

    @classmethod
    def dispatch_status_db(cls, db, task_id, batch_id):
        row = db.execute('SELECT failure,state FROM task_report_dispatches WHERE task_id=? AND batch_id=?',
                         (task_id, batch_id)).fetchone()
        if not row:
            return None
        outcomes, transport_failures = cls.dispatch_outcomes(db, task_id, batch_id)
        deliveries = db.execute("""SELECT d.id,d.status FROM task_report_incident_deliveries i
                JOIN task_report_deliveries d ON d.id=i.delivery_id
                WHERE i.task_id=? AND i.batch_id=? ORDER BY d.rowid""", (task_id, batch_id))
        return {**{group: len(items) for group, items in outcomes.items()},
                'total': sum(map(len, outcomes.values())), 'failure': row['failure'],
                'transport_failures': transport_failures,
                'report_queued': row['state'] == 'queued',
                'report_deliveries': [dict(delivery) for delivery in deliveries]}

    def prepare_incidents(self, db, now):
        for row in db.execute("SELECT * FROM task_report_dispatches WHERE state='waiting'").fetchall():
            task, batch = row['task_id'], row['batch_id']
            config = json.loads(row['config'])
            outcomes, transport_failures = self.dispatch_outcomes(db, task, batch)
            if (outcomes['in_flight'] and not row['failure']
                    and now < row['completed_at'] + INITIAL_DISPATCH_TIMEOUT):
                continue
            state = 'closed'
            only_already_delivered = outcomes['prior_delivered'] and not (
                outcomes['manual'] or outcomes['pending'] or outcomes['in_flight'])
            incident = (row['failure'] or outcomes['manual'] or transport_failures or outcomes['in_flight']
                        or not outcomes['delivered'] and not only_already_delivered)
            if config['report_mode'] != 'none' and incident:
                scheduled = datetime.fromtimestamp(row['scheduled_at'], timezone.utc)
                checked = datetime.fromtimestamp(now, timezone.utc)
                explanation = row['failure']
                if not explanation:
                    if transport_failures:
                        explanation = f'Ошибок при автоматической отправке: {transport_failures}.'
                    elif outcomes['manual']:
                        explanation = 'Части участников нужно написать вручную.'
                    elif not outcomes['delivered']:
                        explanation = 'Нет новых подтверждённых автоматических отправок.'
                    else:
                        explanation = 'Часть автоматических отправок ещё не завершена.'
                body = (f"Уведомление об опросе по задаче {task}\nДата запуска {scheduled:%d.%m.%Y %H:%M} UTC\n"
                        f"{explanation}\nСтатус на {checked:%d.%m.%Y %H:%M} UTC"
                        f"\nПодтверждённых отправок в этом запуске: {len(outcomes['delivered'])}")
                if outcomes['prior_delivered']:
                    body += f"\nРанее доставлено: {len(outcomes['prior_delivered'])}"
                if outcomes['manual']:
                    body += '\n\nСвязаться вручную (сверьте актуальный статус перед отправкой)\n'
                    body += '\n'.join(f'{contact} — {reason}' for contact, reason in outcomes['manual'])
                if outcomes['pending'] or outcomes['in_flight']:
                    body += '\n\nСначала проверить отправку, повторно не писать\n'
                    body += '\n'.join(f'{contact} — {reason}' for contact, reason
                                      in outcomes['pending'] + outcomes['in_flight'])
                if not any(outcomes.values()):
                    body += ('\n\nСписок контактов недоступен. Проверьте выгрузку из CRM.' if row['failure']
                             else '\n\nВ выборке этого запуска нет участников.')
                ids = self.queue(db, task, config['report_account'], config['report_recipient'],
                                 self.delivery_mode(row, config), body)
                db.executemany('INSERT INTO task_report_incident_deliveries VALUES(?,?,?)',
                               ((task, batch, ident) for ident in ids))
                state = 'queued'
            db.execute('UPDATE task_report_dispatches SET state=? WHERE task_id=? AND batch_id=?',
                       (state, task, batch))

    def record_unreached(self, run_id, task_id, config, send_mode, *, batch_id, contact, reason):
        if config['report_mode'] != 'alerts_digest':
            return
        with self.store._db() as db:
            db.execute("INSERT OR IGNORE INTO task_report_unreached VALUES(?,?,?,?,?,?,?,?)",
                       (run_id, task_id, batch_id, json.dumps(config, ensure_ascii=False),
                        send_mode, contact, reason, time.time()))

    @staticmethod
    def queue(db, task, account, recipient, send_mode, body):
        ids = []
        for start in range(0, len(body), 2000):
            ident = uuid.uuid4().hex
            db.execute("INSERT INTO task_report_deliveries VALUES(?,?,?,?,?,?,'ready')",
                       (ident, task, account, recipient, send_mode, body[start:start+2000]))
            ids.append(ident)
        return ids

    @staticmethod
    def delivery_mode(row, config):
        if row['send_mode'] == 'auto' and config.get('participant_grant'):
            return 'grant'
        return row['send_mode']

    def prepare_digests(self, db, now):
        rows = db.execute("""WITH participants AS (
            SELECT d.run_id,d.task_id,d.config,d.send_mode,
                COALESCE(NULLIF(d.contact,''),d.provider || ':' || d.user_id) AS contact,d.summary,
                d.status,d.last_answer,COALESCE(u.created_at,d.created_at) AS created_at
            FROM task_dialog_runs d LEFT JOIN task_report_unreached u USING(run_id)
            WHERE d.preview=0 AND json_extract(d.config,'$.report_mode')='alerts_digest'
            UNION ALL
            SELECT u.run_id,u.task_id,u.config,u.send_mode,COALESCE(NULLIF(u.contact,''),u.run_id),
                   u.reason,'unreached','',u.created_at
            FROM task_report_unreached u LEFT JOIN task_dialog_runs d USING(run_id)
            WHERE d.run_id IS NULL
            ), anchored AS (
                SELECT *, MIN(created_at) OVER (PARTITION BY task_id) AS anchor FROM participants
            )
            SELECT a.* FROM anchored a
            LEFT JOIN task_report_digest_items i USING(run_id)
            WHERE i.run_id IS NULL AND a.status NOT IN ('cancelled','revoked')
            ORDER BY a.created_at,a.run_id""").fetchall()
        groups = {}
        for row in rows:
            task = row['task_id']
            window = (row['created_at'] - row['anchor']) // DIGEST_PERIOD
            end = row['anchor'] + (window + 1) * DIGEST_PERIOD
            if end <= now:
                config = json.loads(row['config'])
                group = (task, end, config['report_account'], config['report_recipient'])
                groups.setdefault(group, []).append(row)
        for (task, end, account, recipient), participants in groups.items():
            lines = []
            for row in participants:
                if row['status'] == 'unreached':
                    result = row['summary']
                else:
                    result = DIALOG_STATUS.get(row['status'], 'Статус диалога неизвестен')
                    if row['last_answer'] and row['status'] != 'needs_review':
                        result += f"\n{row['summary'] or 'Ответ получен'}"
                lines.append(f"{row['contact']}\n{result}")
                db.execute('INSERT INTO task_report_digest_items VALUES(?)', (row['run_id'],))
            modes = {self.delivery_mode(row, json.loads(row['config'])) for row in participants}
            mode = modes.pop() if len(modes) == 1 else 'confirm'
            started = datetime.fromtimestamp(end - DIGEST_PERIOD, timezone.utc)
            ended = datetime.fromtimestamp(end, timezone.utc)
            body = (f"Сводка по задаче {task}\n{started:%d.%m.%Y %H:%M} — {ended:%d.%m.%Y %H:%M} UTC\n\n"
                    + '\n\n'.join(lines))
            self.queue(db, task, account, recipient, mode, body)

    def prepare(self):
        with self.store._db() as db:
            self.prepare_incidents(db, time.time())
            entries = db.execute("""SELECT r.run_id,r.turn,r.answer,r.summary,d.task_id,d.batch_id,
                d.config,d.contact,d.user_id,d.provider,d.send_mode,d.created_at
                FROM task_dialog_reports r JOIN task_dialog_runs d USING(run_id)
                LEFT JOIN task_report_items i USING(run_id,turn)
                WHERE d.preview=0 AND i.run_id IS NULL AND d.status NOT IN ('cancelled','revoked')
                ORDER BY d.created_at,r.turn""").fetchall()
            groups = {}
            for row in entries:
                config = json.loads(row['config'])
                mode = config['report_mode']
                if mode == 'none':
                    continue
                if mode == 'summary':
                    end = db.execute("""SELECT MAX(created_at) FROM task_dialog_runs
                        WHERE task_id=? AND batch_id=? AND preview=0""", (row['task_id'],row['batch_id'])).fetchone()[0]
                    if time.time() < end + config['days'] * 86400:
                        continue
                group = (row['task_id'], config['report_account'], config['report_recipient'],
                         self.delivery_mode(row, config),
                         row['batch_id'] if mode == 'summary' else (row['run_id'], row['turn']))
                groups.setdefault(group, []).append(row)
            for (task, account, recipient, send_mode, _), rows in groups.items():
                lines = []
                for row in rows:
                    lines.append(f"{row['provider']} · {row['contact'] or row['user_id']}\n"
                                 f"{row['summary']}\nОтвет: {row['answer']}")
                    db.execute('INSERT INTO task_report_items VALUES(?,?)',(row['run_id'],row['turn']))
                body = f"Отчёт по задаче {task}\n\n" + '\n\n'.join(lines)
                ids = self.queue(db, task, account, recipient, send_mode, body)
                for row in rows:
                    db.executemany('INSERT INTO task_report_dialog_deliveries VALUES(?,?,?)',
                                   ((row['run_id'], row['turn'], ident) for ident in ids))
            self.prepare_digests(db, time.time())

    def allowed(self, gateway, ident):
        with self.store._db() as db:
            row = db.execute('SELECT * FROM task_report_deliveries WHERE id=?',(ident,)).fetchone()
        if not row or row['status'] not in ('ready','sending','pending'):
            return False
        try:
            task = gateway.schedules.get_task(row['task_id'])
        except (ValueError, KeyError):
            return False
        config = task['dialog_config'] or {}
        return (not task['dialog_revoked'] and config.get('report_mode') in ('summary','immediate','alerts_digest')
                and (config.get('report_account'), config.get('report_recipient')) == (row['account'],row['recipient']))

    def revoke(self, task_id, policy):
        with self.store._db() as db:
            db.execute("UPDATE task_report_dispatches SET state='revoked' WHERE task_id=?", (task_id,))
            db.execute("""INSERT OR IGNORE INTO task_report_items (run_id,turn)
                          SELECT r.run_id,r.turn FROM task_dialog_reports r JOIN task_dialog_runs d USING(run_id)
                          WHERE d.task_id=? AND d.preview=0""",(task_id,))
            db.execute("""INSERT OR IGNORE INTO task_report_digest_items (run_id)
                          SELECT run_id FROM task_dialog_runs WHERE task_id=? AND preview=0
                          UNION SELECT run_id FROM task_report_unreached WHERE task_id=?""", (task_id, task_id))
            for row in db.execute("SELECT id FROM task_report_deliveries WHERE task_id=? AND status='pending'",(task_id,)):
                policy.remove(row['id'])
            db.execute("""UPDATE task_report_deliveries SET status='revoked'
                          WHERE task_id=? AND status IN ('ready','pending','sending')""",(task_id,))

    def finish(self, ident, status):
        with self.store._db() as db:
            db.execute('UPDATE task_report_deliveries SET status=? WHERE id=?',(status,ident))

    def grant_allowed(self, gateway, row, target, args):
        if row['mode'] != 'grant' or not self.allowed(gateway, row['id']):
            return False
        task = gateway.schedules.get_task(row['task_id'])
        return (task['send_mode'] == 'auto' and task['dialog_config'].get('participant_grant')
                and gateway.task_text_auto_allowed(target, 'send_message', args))

    async def tick(self, gateway):
        self.prepare()
        with self.store._db() as db:
            rows = db.execute("SELECT * FROM task_report_deliveries WHERE status='ready' ORDER BY rowid").fetchall()
        for row in rows:
            ident = row['id']
            async with gateway.accounts.lock:
                if not self.allowed(gateway, ident):
                    self.finish(ident, 'revoked')
                    continue
                targets = [n for n,c in gateway.sessions.items() if n.split('_')[0]=='telegram'
                           and gateway.profile(n)==row['account'] and c.status=='connected']
                if len(targets)!=1:
                    continue
                target, = targets
                args = {'chat_id': int(row['recipient']), 'message': row['body']}
                grant = self.grant_allowed(gateway, row, target, args)
                confirm = not grant and (row['mode'] != 'auto' or gateway.policy.mode(row['account']) != 'autonomous')
                if not grant and not gateway.can_send(target, 'send_message', confirming=confirm):
                    continue
                with self.store._db() as db:
                    if not db.execute("UPDATE task_report_deliveries SET status='sending' WHERE id=? AND status='ready'",(ident,)).rowcount:
                        continue
                try:
                    if grant:
                        def recheck_grant():
                            if not self.grant_allowed(gateway, row, target, args):
                                raise ValueError('Разрешение на автоматический отчёт отозвано')

                        result = await gateway.call(target, 'send_message', args, operation_id=ident,
                                                    authorization='task_report_grant', claim=recheck_grant)
                    else:
                        result = await gateway.send_locked(target, row['account'], 'send_message', args,
                            confirming=confirm, operation_id=ident, origin='task_report')
                    self.finish(ident, 'failed' if result.get('isError') else 'pending' if confirm else 'sent')
                except Exception:
                    self.finish(ident, 'unknown')

    async def worker(self, gateway):
        # A gateway restart must never replay a delivery whose remote outcome was lost.
        with self.store._db() as db:
            for row in db.execute("SELECT id FROM task_report_deliveries WHERE status='sending'").fetchall():
                db.execute("UPDATE task_report_deliveries SET status=? WHERE id=?",
                           ('pending' if gateway.policy.get(row['id']) else 'unknown',row['id']))
        while True:
            try:
                await self.tick(gateway)
            except (OSError, sqlite3.Error, ValueError):
                logging.getLogger(__name__).warning('Could not process task reports, retrying')
            await asyncio.sleep(5)
