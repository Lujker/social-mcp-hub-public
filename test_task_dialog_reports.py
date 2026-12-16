import asyncio
import time
from types import SimpleNamespace

import pytest

from expectations import Expectations
from scheduled_tasks import normalize_dialog
from task_dialog import TaskDialogs
import task_dialog_reports
from task_dialog_reports import DialogReports


def test_digest_excludes_preview_and_uses_one_batch(tmp_path):
    store = Expectations(tmp_path / 'db')
    dialogs = TaskDialogs(store)
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='collect', report_mode='summary', report_recipient='123',
                                   report_account='a'*16, days=1))
    for i in range(3):
        ident = str(i)
        dialogs.attach(ident,'task',config,'a'*16,'telegram',ident,ident,'Question','confirm',batch_id='batch')
        with store._db() as db:
            db.execute("UPDATE task_dialog_runs SET status='completed',preview=? WHERE run_id=?", (i==2,ident))
            db.execute("INSERT INTO task_dialog_reports VALUES(?,0,'Question',?,'summary',?)",
                       (ident, 'answer-'+ident, time.time()))
    reports.prepare()
    with store._db() as db:
        assert not db.execute('SELECT 1 FROM task_report_deliveries').fetchone()
        db.execute('UPDATE task_dialog_runs SET created_at=created_at-90000')
    reports.prepare()
    reports.prepare()
    with store._db() as db:
        row, = db.execute('SELECT * FROM task_report_deliveries').fetchall()
        assert 'answer-0' in row['body'] and 'answer-1' in row['body'] and 'answer-2' not in row['body']
        assert row['recipient']=='123'
    reports.revoke('task',None)
    with store._db() as db:
        assert db.execute('SELECT status FROM task_report_deliveries').fetchone()[0]=='revoked'


def test_alerts_and_three_day_digest_survive_restart(tmp_path, monkeypatch):
    store = Expectations(tmp_path / 'db')
    dialogs = TaskDialogs(store)
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='collect', report_mode='alerts_digest', report_recipient='123',
                                   report_account='a'*16, days=1, participant_grant=True))
    start = time.time()
    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start)
    for run_id in ('answered', 'unanswered', 'preview'):
        dialogs.attach(run_id, 'task', config, 'a'*16, 'telegram', run_id, run_id, 'Question',
                       'auto', contact=run_id)
    reports.record_unreached('unmapped', 'task', config, 'auto', batch_id='first',
                             contact='unmapped', reason='Нет подтверждённого контакта')
    with store._db() as db:
        db.execute("UPDATE task_dialog_runs SET preview=1 WHERE run_id='preview'")
        db.execute("UPDATE task_dialog_runs SET status='completed', last_answer='reply', summary='result' WHERE run_id='answered'")
        for run_id in ('answered', 'preview'):
            db.execute("INSERT INTO task_dialog_reports VALUES(?,0,'Question',?,'Flagged',?)",
                       (run_id, f'reply-{run_id}', start))
    reports.prepare()
    with store._db() as db:
        alert, = db.execute('SELECT body,mode FROM task_report_deliveries')
        assert 'reply-answered' in alert['body'] and 'preview' not in alert['body']
        assert alert['mode'] == 'grant'

    # Another batch within the window belongs to the same digest, even after restart.
    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start + 86400)
    dialogs.attach('later', 'task', config, 'a'*16, 'telegram', '1', '1', 'Question',
                   'auto', batch_id='second', contact='later')
    reports = DialogReports(store)
    reports.prepare()
    with store._db() as db:
        assert db.execute('SELECT COUNT(*) FROM task_report_deliveries').fetchone()[0] == 1

    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start + 3 * 86400)
    reports.prepare()
    DialogReports(store).prepare()
    with store._db() as db:
        alert, digest = db.execute('SELECT body,mode FROM task_report_deliveries ORDER BY rowid')
        assert digest['mode'] == 'grant'
        assert 'answered\nДиалог завершён\nresult' in digest['body']
        assert 'unanswered\nОтвета нет' in digest['body']
        assert 'later\nОтвета нет' in digest['body']
        assert 'unmapped\nНет подтверждённого контакта' in digest['body']
        assert 'preview' not in digest['body']
        assert ' UTC' in digest['body']

    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start + 5 * 86400)
    reports.record_unreached('sparse', 'task', config, 'auto', batch_id='third',
                             contact='sparse', reason='Нет контакта')
    reports.prepare()
    with store._db() as db:
        assert db.execute('SELECT COUNT(*) FROM task_report_deliveries').fetchone()[0] == 2
    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start + 6 * 86400)
    DialogReports(store).prepare()
    with store._db() as db:
        sparse, = db.execute("SELECT body FROM task_report_deliveries WHERE body LIKE '%sparse%'")
        assert 'sparse\nНет контакта' in sparse['body'] and 'unmapped' not in sparse['body']

    reports.record_unreached('revoked', 'task', config, 'auto', batch_id='fourth',
                             contact='revoked', reason='Нет контакта')
    reports.revoke('task', None)
    monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: start + 12 * 86400)
    DialogReports(store).prepare()
    with store._db() as db:
        assert [row[0] for row in db.execute('SELECT status FROM task_report_deliveries')] == ['revoked'] * 3


@pytest.mark.parametrize(('live_grant', 'revoke_in_call', 'outcome'), [
    (True, False, 'sent'),
    (False, False, 'pending'),
    (True, True, 'unknown'),
])
def test_report_send_uses_only_live_pinned_grant(tmp_path, live_grant, revoke_in_call, outcome):
    store = Expectations(tmp_path / 'db')
    TaskDialogs(store)
    reports = DialogReports(store)
    account = 'a' * 16
    with store._db() as db:
        reports.queue(db, 'task', account, '123', 'grant', 'Report')
    task = {
        'dialog_revoked': False,
        'send_mode': 'auto',
        'dialog_config': {
            'report_mode': 'alerts_digest', 'report_account': account, 'report_recipient': '123',
            'participant_grant': live_grant,
        },
    }
    sends = []

    async def dispatch(target, name, args, *, operation_id, authorization, claim):
        assert authorization == 'task_report_grant'
        if revoke_in_call:
            task['dialog_revoked'] = True
        claim()
        sends.append(args)
        return {}

    async def queue(target, profile, name, args, *, confirming, operation_id, origin):
        assert confirming and origin == 'task_report'
        return {}

    gateway = SimpleNamespace(
        schedules=SimpleNamespace(get_task=lambda ident: task),
        accounts=SimpleNamespace(lock=asyncio.Lock()),
        sessions={'telegram_1': SimpleNamespace(status='connected')},
        profile=lambda target: account,
        policy=SimpleNamespace(mode=lambda profile: 'confirm_each'),
        task_text_auto_allowed=lambda target, name, args: args['chat_id'] == 123,
        can_send=lambda target, name, confirming: confirming,
        call=dispatch,
        send_locked=queue,
    )
    asyncio.run(reports.tick(gateway))
    with store._db() as db:
        assert db.execute('SELECT status FROM task_report_deliveries').fetchone()[0] == outcome
    assert sends == ([{'chat_id': 123, 'message': 'Report'}] if outcome == 'sent' else [])


@pytest.mark.parametrize('resolution', ['approval', 'deadline'])
def test_incident_waits_for_dispatch_and_respects_past_delivery(tmp_path, monkeypatch, resolution):
    store = Expectations(tmp_path / 'db')
    dialogs = TaskDialogs(store)
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='collect', report_mode='alerts_digest', report_recipient='123',
                                   report_account='a'*16, participant_grant=True))
    account = config['report_account']
    dialogs.enqueue_initial('pending', 'crm', config, account, 'telegram', '1', '1', 'Hi', 'auto',
                            batch_id='batch', contact='Pending participant')
    reports.record_participant('manual', 'crm', config, 'auto', batch_id='batch', contact='Manual participant',
                               reason='No verified account')
    reports.complete_dispatch('crm', 'batch', config, 'auto', scheduled_at=1)
    reports.prepare()
    assert reports.dispatch_status('crm', 'batch')['in_flight'] == 1
    assert not reports.dispatch_status('crm', 'batch')['report_queued']
    if resolution == 'approval':
        with store._db() as db:
            db.execute("UPDATE task_dialog_runs SET status='approval' WHERE run_id='pending'")
    else:
        deadline = time.time() + task_dialog_reports.INITIAL_DISPATCH_TIMEOUT
        monkeypatch.setattr(task_dialog_reports.time, 'time', lambda: deadline)
    reports.prepare()
    DialogReports(store).prepare()
    with store._db() as db:
        alert, = db.execute('SELECT body,mode FROM task_report_deliveries')
        assert alert['mode'] == 'grant'
        assert 'Дата запуска 01.01.1970' in alert['body']
        assert 'Manual participant — No verified account' in alert['body']
        assert 'повторно не писать\nPending participant' in alert['body']
        db.execute("UPDATE task_dialog_runs SET status='waiting' WHERE run_id='pending'")
    delivery, = reports.dispatch_status('crm', 'batch')['report_deliveries']
    assert delivery['status'] == 'ready'
    reports.finish(delivery['id'], 'sent')
    assert reports.dispatch_status('crm', 'batch')['report_deliveries'] == [{**delivery, 'status': 'sent'}]
    reports.record_participant('pending', 'crm', config, 'auto', batch_id='rerun', contact='Pending participant')
    reports.record_participant('legacy', 'crm', config, 'auto', batch_id='rerun', contact='Legacy participant',
                               delivery='sent')
    reports.complete_dispatch('crm', 'rerun', config, 'auto')
    reports.prepare()
    assert reports.dispatch_status('crm', 'rerun')['delivered'] == 0
    assert reports.dispatch_status('crm', 'rerun')['prior_delivered'] == 2
    assert not reports.dispatch_status('crm', 'rerun')['report_queued']
    reports.record_participant('legacy', 'crm', config, 'auto', batch_id='mixed', contact='Legacy participant',
                               delivery='sent')
    reports.record_participant('manual', 'crm', config, 'auto', batch_id='mixed', contact='Manual participant',
                               reason='No verified account')
    reports.complete_dispatch('crm', 'mixed', config, 'auto')
    reports.prepare()
    delivery, = reports.dispatch_status('crm', 'mixed')['report_deliveries']
    with store._db() as db:
        body = db.execute('SELECT body FROM task_report_deliveries WHERE id=?', (delivery['id'],)).fetchone()[0]
        assert 'Manual participant' in body and 'Legacy participant' not in body


def test_incident_reports_failure_even_if_some_participants_received_message(tmp_path):
    store = Expectations(tmp_path / 'db')
    dialogs = TaskDialogs(store)
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='collect', report_mode='immediate', report_recipient='123',
                                   report_account='a'*16))
    reports.record_participant('sent', 'crm', config, 'confirm', batch_id='partial', contact='Already sent',
                               delivery='sent')
    reports.record_participant('unknown', 'crm', config, 'confirm', batch_id='partial', contact='Unknown',
                               delivery='unknown')
    reports.complete_dispatch('crm', 'partial', config, 'confirm', failure='CRM unavailable')
    reports.complete_dispatch('crm', 'empty', config, 'confirm')
    for run_id in ('sent', 'failed'):
        dialogs.enqueue_initial(run_id, 'crm', config, config['report_account'], 'telegram', '1', '1',
                                'Hi', 'confirm', batch_id='transport', contact=run_id)
    reports.complete_dispatch('crm', 'transport', config, 'confirm')
    with store._db() as db:
        db.execute("UPDATE task_dialog_runs SET status='completed' WHERE run_id='sent'")
    reports.prepare()
    with store._db() as db:
        partial, empty = [row['body'] for row in db.execute('SELECT body FROM task_report_deliveries ORDER BY rowid')]
        assert 'CRM unavailable' in partial and 'Already sent' not in partial
        assert 'повторно не писать\nUnknown' in partial
        assert 'В выборке этого запуска нет участников' in empty
        db.execute("UPDATE task_dialog_runs SET status='failed' WHERE run_id='failed'")
    reports.prepare()
    status = reports.dispatch_status('crm', 'transport')
    assert status['delivered'] == status['transport_failures'] == 1
    with store._db() as db:
        body = db.execute('SELECT body FROM task_report_deliveries WHERE id=?',
                          (status['report_deliveries'][0]['id'],)).fetchone()[0]
        assert 'Ошибок при автоматической отправке: 1' in body
        assert 'failed — Не удалось отправить сообщение' in body


def test_manual_list_after_successful_send(tmp_path):
    store = Expectations(tmp_path / 'db')
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='collect', report_mode='alerts_digest', report_recipient='123',
                                   report_account='a'*16, participant_grant=True))
    TaskDialogs(store).enqueue_initial('sent', 'crm', config, config['report_account'], 'max', '1', '1',
                                       'Hi', 'auto', batch_id='mixed', contact='Already contacted')
    with store._db() as db:
        db.execute("UPDATE task_dialog_runs SET status='waiting' WHERE run_id='sent'")
    reports.record_participant('manual', 'crm', config, 'auto', batch_id='mixed', contact='Manual participant',
                               reason='No verified chat')
    reports.complete_dispatch('crm', 'mixed', config, 'auto')
    reports.prepare()
    reports.prepare()
    status = reports.dispatch_status('crm', 'mixed')
    assert status['delivered'] == 1 and status['transport_failures'] == 0
    delivery, = status['report_deliveries']
    with store._db() as db:
        body = db.execute('SELECT body FROM task_report_deliveries WHERE id=?', (delivery['id'],)).fetchone()[0]
    assert 'Manual participant — No verified chat' in body and 'Already contacted' not in body

@pytest.mark.asyncio
async def test_first_lesson_escalation_waits_for_confirmed_report(tmp_path):
    from task_dialog import decide, FIRST_LESSON_ESCALATION_PROMPT

    store = Expectations(tmp_path / 'db')
    dialogs = TaskDialogs(store)
    reports = DialogReports(store)
    config = normalize_dialog(dict(mode='dialog', prompt=FIRST_LESSON_ESCALATION_PROMPT, report_mode='alerts_digest',
                                   report_recipient='123', report_account='a'*16, days=3))
    for answer in ('Что можно улучшить?', 'Хорошо, но неудобно', 'Не знаю', 'Можно перенести?', 'нет', 'Всё хорошо, но есть замечание'):
        action, reply, summary, report = await decide(config, [], answer, 0, first_lesson=True)
        assert action == 'close' and report and 'администрации' in reply
    for answer in ('Всё понравилось, вопросов нет', 'Спасибо, всё хорошо!'):
        assert not (await decide(config, [], answer, 0, first_lesson=True))[3]
    assert (await decide(config, [], 'стоп', 0, first_lesson=True))[1] == ''
    dialogs.attach('run', 'crm-first-lesson-daily', config, 'a'*16, 'telegram', '77', '77', 'Question', 'auto')
    store.create('run', 'a'*16, 'telegram', '77', '77', 'Question')
    store.delivery('run', 'sent', sent_at=time.time()-2, message_id='10')
    store.inbound('a'*16, 'telegram', '77', '77', '11', 'Хорошо, но можно перенести?', time.time())
    gateway = SimpleNamespace()
    async def advance():
        with store._db() as db:
            row = db.execute("SELECT * FROM task_dialog_runs WHERE run_id='run'").fetchone()
        await dialogs.process(gateway, row)
    await advance()
    assert dialogs.status('run')['status'] == 'awaiting_report'
    reports.prepare()
    await advance()
    assert dialogs.status('run')['status'] == 'awaiting_report'
    with store._db() as db:
        db.execute("UPDATE task_report_deliveries SET status='unknown'")
    await advance()
    assert dialogs.status('run')['status'] == 'awaiting_report'
    with store._db() as db:
        db.execute("UPDATE task_report_deliveries SET status='sent'")
    await advance()
    assert dialogs.status('run')['status'] == 'ready'
