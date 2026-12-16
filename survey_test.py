"""One owner-authorized first-lesson rehearsal in a verified Telegram conversation."""
import asyncio
import logging
import re
import sqlite3
import time
from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


@lru_cache(maxsize=1)
def survey_rules():
    path = Path(__file__).resolve().parent.parent / 'crm-moyklass-mcp' / 'survey_state.py'
    spec = spec_from_file_location('first_lesson_rehearsal_rules', path)
    rules = module_from_spec(spec)
    spec.loader.exec_module(rules)
    return rules


def template(stage):
    rules = survey_rules()
    return {'feedback': rules.INVITATION, 'clarify_feedback': rules.CLARIFY,
            'consultation': rules.CONSULTATION,
            'clarify_consultation': 'Подскажите, пожалуйста, нужна ли вам консультация или остались вопросы?',
            'declined': rules.CONSULTATION_DECLINED, 'closing': rules.CLOSING}[stage]


def next_stage(stage, answer):
    rules = survey_rules()
    body = answer.strip().lower().replace('ё', 'е')
    if rules.REFUSAL.search(body):
        return None
    if stage in ('consultation', 'clarify_consultation'):
        if rules.QUESTION.search(body) or rules.YES.search(body) and not rules.NO.search(body):
            return 'closing'
        if rules.NO.search(body):
            return 'declined'
        return 'clarify_consultation' if stage == 'consultation' else 'closing'
    sentiment = rules._sentiment(body)
    if sentiment == 'positive':
        return 'consultation'
    if sentiment == 'unknown' and stage == 'feedback':
        return 'clarify_feedback'
    return 'closing'


class SurveyTest:
    def __init__(self, expectations):
        self.store = expectations
        with self.store._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS survey_test_runs(
                    run_id TEXT PRIMARY KEY, proof_id TEXT NOT NULL, account TEXT NOT NULL,
                    user_id TEXT NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL, deadline REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS survey_test_active
                    ON survey_test_runs(account,user_id) WHERE status IN ('ready','sending','waiting','unknown');
            """)

    def start(self, proof_id, run_id):
        if not isinstance(run_id, str) or not re.fullmatch('[a-f0-9]{32}', run_id) or not isinstance(proof_id, str):
            raise ValueError('Invalid run or proof')
        template('feedback')  # Validate the installed survey before accepting the run.
        with self.store._db() as db:
            previous = db.execute('SELECT proof_id FROM survey_test_runs WHERE run_id=?', (run_id,)).fetchone()
            if previous:
                if previous['proof_id'] != proof_id:
                    raise ValueError('Run ID belongs to another request')
            else:
                proof = db.execute("""SELECT * FROM expectations WHERE op_id=? AND provider='telegram'
                    AND source='direct' AND status='matched' AND message_id IS NOT NULL AND chat_id=user_id""",
                                   (proof_id,)).fetchone()
                if not proof or not re.fullmatch('[1-9][0-9]{0,18}', proof['user_id']):
                    raise ValueError('A matched direct Telegram expectation is required')
                binding = (proof['account'], proof['user_id'])
                busy = db.execute("""SELECT 1 FROM survey_test_runs WHERE account=? AND user_id=?
                    AND status IN ('ready','sending','waiting','unknown')""", binding).fetchone()
                other = db.execute("""SELECT 1 FROM expectations WHERE account=? AND user_id=? AND
                    (status IN ('pending','unknown') OR (status='open' AND julianday(sent_at)+days >= julianday('now')))""",
                                   binding).fetchone()
                if busy or other:
                    raise ValueError('This conversation already has an outstanding question')
                db.execute("INSERT INTO survey_test_runs VALUES(?,?,?,?,'feedback','ready',?)",
                           (run_id, proof_id, *binding, time.time() + 3 * 86400))
        return self.status(run_id)

    def status(self, run_id):
        if not isinstance(run_id, str):
            raise ValueError('Invalid run ID')
        with self.store._db() as db:
            row = db.execute('SELECT run_id,account,user_id,stage,status FROM survey_test_runs WHERE run_id=?',
                             (run_id,)).fetchone()
        if not row:
            raise ValueError('Unknown run')
        return dict(row)

    def cancel(self, run_id):
        row = self.status(run_id)
        if row['status'] in ('ready', 'waiting', 'unknown', 'sending') and self.change(row, 'cancelled'):
            op = 'survey-test:' + run_id + ':' + row['stage']
            if self.store.get(op):
                self.store.retire(op)
        return self.status(run_id)

    def change(self, row, status, stage=None):
        with self.store._db() as db:
            return db.execute('UPDATE survey_test_runs SET stage=?,status=? WHERE run_id=? AND stage=? AND status=?',
                              (stage or row['stage'], status, row['run_id'], row['stage'], row['status'])).rowcount

    async def tick(self, gateway):
        with self.store._db() as db:
            rows = db.execute("SELECT * FROM survey_test_runs WHERE status IN ('ready','sending','waiting')").fetchall()
        for row in rows:
            stage = row['stage']
            op = 'survey-test:' + row['run_id'] + ':' + stage
            question = stage not in ('declined', 'closing')
            if row['status'] == 'sending':
                # On restart, only a durably confirmed delivery may continue. Never replay a claimed send.
                exp = self.store.get(op)
                if exp and exp['status'] in ('matched','open'):
                    self.change(row, 'waiting')
                else:
                    if exp and exp['status'] == 'pending':
                        self.store.delivery(op, 'unknown')
                    self.change(row, 'unknown')
                continue
            if row['deadline'] < time.time():
                if row['status'] == 'waiting':
                    self.store.retire(op)
                self.change(row, 'expired')
                continue
            if row['status'] == 'waiting':
                with self.store._db() as db:
                    answer = db.execute("SELECT text FROM expectation_inbound WHERE expectation_id=? AND status='matched'",
                                        (op,)).fetchone()
                if answer:
                    following = next_stage(stage, answer['text'])
                    self.change(row, 'ready' if following else 'completed', following)
                continue
            async with gateway.accounts.lock:
                targets = [name for name in gateway.sessions if name.split('_')[0] == 'telegram'
                           and gateway.profile(name) == row['account']]
                if len(targets) != 1:
                    self.change(row, 'unavailable')
                    continue
                target, = targets
                if gateway.sessions[target].status != 'connected':
                    continue
                if not gateway.can_track(target) or not gateway.can_send(target, 'send_message', confirming=True):
                    self.change(row, 'unavailable')
                    continue
                text = template(stage)
                if not self.change(row, 'sending'):
                    continue
                if question:
                    self.store.create(op, row['account'], 'telegram', row['user_id'], row['user_id'], text,
                                      source='survey-test')
                try:
                    result = await gateway.call(target, 'send_message', {'chat_id': int(row['user_id']), 'message': text},
                                                operation_id=op, authorization='owner_survey_test', expected=question)
                    outcome = 'failed' if result.get('isError') else ('waiting' if question else 'completed')
                except Exception:
                    outcome = 'unknown'
                    if question and self.store.get(op)['status'] == 'pending':
                        self.store.delivery(op, 'unknown')
                self.change({**row, 'status': 'sending'}, outcome)

    async def worker(self, gateway):
        while True:
            try:
                await self.tick(gateway)
            except (OSError, sqlite3.Error):
                logging.getLogger(__name__).warning("Could not process survey test; retrying")
            await asyncio.sleep(2)
