import asyncio
import io
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, patch

from scheduled_tasks import CRM_RUNNER, CRM_TASKS, ScheduledTasks
from task_runner import crm_command, crm_failure, crm_result, destination, execute


class TaskRunnerTests(unittest.IsolatedAsyncioTestCase):
    def test_crm_result_only_contains_whitelisted_numbers(self):
        raw = b'{"eligible":2,"verified":1,"name":"secret","simulation":{"feedback":{"positive":1,"negative":1},"duplicate_deliveries":0}}'
        result = crm_result(raw)
        self.assertIn('Первая тренировка: 2', result)
        self.assertEqual(crm_result(b'{"filial_id":555,"eligible":0}', 555), 'Филиал CRM: 555. Первая тренировка: 0.')
        with self.assertRaises(ValueError):
            crm_result(b'{"filial_id":556,"eligible":0}', 555)
        self.assertIn('Повторных доставок: 0', result)
        self.assertNotIn('secret', result)
        self.assertEqual(crm_result(b'{"eligible":true,"verified":"secret"}'), 'CRM: выполнено')

    def test_crm_status_describes_only_current_run_and_redacts_errors(self):
        raw = b'{"eligible":4,"matching":{"matched":1,"unmatched":2,"errors":1},"campaign":{"invitations":{"sent":80}}}'
        summary = crm_result(raw)
        self.assertIn('Ошибок поиска: 1', summary)
        self.assertNotIn('80', summary)
        self.assertIn('HTTP 503', crm_failure(b'{"error":{"stage":"cohort","reason":"http_503"}}'))
        self.assertNotIn('secret', crm_failure(b'{"error":{"stage":"secret","reason":"secret"}}'))

    def test_crm_command_modes(self):
        with patch('task_runner.os.name', 'nt'), patch('task_runner.Path') as path:
            path.home.return_value = PurePosixPath('/home/test')
            for id, enabled, mode, tail in [
                    ('crm-first-lesson-daily', False, 'preview', []),
                    ('crm-first-lesson-poll', False, 'simulate', []),
                    ('crm-first-lesson-daily', True, 'daily', ['--panel-run']),
                    ('crm-first-lesson-poll', True, 'poll', ['--panel-run'])]:
                self.assertEqual(crm_command(dict(id=id, enabled=enabled, trigger='manual'))[2:], [mode, *tail])

    async def test_crm_revocation_terminates_process(self):
        with tempfile.TemporaryDirectory() as d:
            store = ScheduledTasks(Path(d) / 'jobs.db')
            id = 'crm-first-lesson-daily'
            store.save(id, 'CRM', CRM_RUNNER, CRM_TASKS[id], dict(kind='daily', time='09:00'),
                       'UTC', send_mode='confirm', enabled=False, provision=True)
            store.manual(id)
            job = store.claim()
            with patch('task_runner.crm_command', return_value=['python', 'survey.py', 'preview']), \
                 patch('task_runner.subprocess.CREATE_NEW_PROCESS_GROUP', 0, create=True), \
                 patch('task_runner.subprocess.Popen') as popen, patch('task_runner.subprocess.run') as kill:
                process = popen.return_value
                process.stdout = io.BytesIO(b'')
                process.poll.return_value = None
                task = asyncio.create_task(execute(store, job, AsyncMock()))
                while not popen.called:
                    await asyncio.sleep(.01)
                store.pause(id, False)
                await asyncio.wait_for(task, 2)
                kill.assert_called_once()
                process.wait.assert_called_once()
                self.assertEqual(store.history(id)[0]['status'], 'cancelled')

    async def test_crm_paused_manual_and_enabled_modes(self):
        with tempfile.TemporaryDirectory() as d:
            store = ScheduledTasks(Path(d) / 'jobs.db')
            for id, mode in [('crm-first-lesson-daily', 'preview'), ('crm-first-lesson-poll', 'simulate')]:
                store.save(id, 'CRM', CRM_RUNNER, CRM_TASKS[id], dict(kind='daily', time='09:00'),
                           'UTC', send_mode='confirm', enabled=False, provision=True)
                store.manual(id)
                job = store.claim()
                with patch('task_runner.crm_command', return_value=['python', 'survey.py', mode]), \
                     patch('task_runner.subprocess.CREATE_NEW_PROCESS_GROUP', 0, create=True), \
                     patch('task_runner.subprocess.Popen') as popen:
                    popen.return_value.poll.return_value = 0
                    popen.return_value.returncode = 0
                    popen.return_value.stdout = io.BytesIO(b'')
                    await execute(store, job, AsyncMock())
                self.assertEqual(store.history(id)[0]['result'], 'Проверка без отправки. CRM: выполнено')
                store.pause(id, False)
                store.manual(id)
                self.assertTrue(store.claim()['enabled'])

    async def test_destination_pinned_before_files_and_result_mode(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            store = ScheduledTasks(root / 'jobs.db')
            doc = root/'brief.md'
            doc.write_text('Team agenda')
            store.reactions.save_workspace('team', 'Team', [dict(kind='file', alias='brief', path=str(doc),
                                                                  operations=['read'])])
            for mode in ('auto', 'none'):
                store.save('job','Example','dsh','Пришли сводку в Избранное Telegram',
                           dict(kind='daily',time='09:00'),'UTC',workspace_id='team',send_mode=mode,enabled=False)
                store.manual('job')
                job = store.claim()
                decisions = ['{"action":"send","account":"telegram","chat_id":"me"}'] if mode=='auto' else []
                decisions += ['{"action":"document","operation":"read","alias":"brief","filename":"."}',
                              '{"action":"result","text":"Team agenda"}']
                send = AsyncMock()
                with patch('task_runner.run_profile', new=AsyncMock(side_effect=decisions)):
                    await execute(store,job,send)
                if mode=='auto':
                    send.assert_awaited_once_with(job,dict(account='telegram',chat_id='me'),'Team agenda')
                    store.finish(job['run_id'],'done')
                else:
                    send.assert_not_awaited()
                    self.assertEqual(store.history()[0]['result'],'Team agenda')

    def test_explicit_chat_identity_required(self):
        for chat in ('999', 'me'):
            with self.assertRaises(ValueError):
                destination(dict(action='send',account='telegram',chat_id=chat), 'Сохрани отчёт в файл.')

    async def test_granted_task_uses_owner_pin_and_question_without_model(self):
        job = dict(id='job', agent={'private_terms': []}, send_mode='auto',
                   instruction='Опрос после занятия\ntelegram:123\nmax:456',
                   dialog_config={'participant_grant': True, 'question': 'Как прошло занятие?'})
        deliver = AsyncMock()
        with patch('task_runner.run_profile', new_callable=AsyncMock) as runner:
            await execute(None, job, deliver)
            deliver.assert_awaited_once_with(job, [{'account': 'telegram', 'chat_id': '123'},
                                                  {'account': 'max', 'chat_id': '456'}],
                                            'Как прошло занятие?')
            runner.assert_not_awaited()
            with self.assertRaises(ValueError):
                await execute(None, {**job, 'instruction': 'telegram:123\ntelegram:123'}, deliver)
