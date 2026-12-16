import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent

from gateway import Gateway
from reactions import Reactions
from scheduled_tasks import ScheduledTasks
from task_dialog import FIRST_LESSON_PROMPT


class TaskConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        store = Reactions(home / 'db')
        self.tasks = ScheduledTasks(store.path)
        self.config = dict(
            mode='dialog',
            prompt=FIRST_LESSON_PROMPT,
            question='Как прошло занятие?',
            report_mode='summary',
            report_account='a' * 16,
            report_recipient='999',
        )
        self.task_args = dict(
            id='test',
            name='survey',
            runner='codex',
            instruction='run',
            schedule={'kind': 'daily', 'time': '12:00'},
            timezone='UTC',
            enabled=False,
            send_mode='confirm',
        )
        self.tasks.save(**self.task_args, dialog_config=self.config)
        self.sent = []

        async def send(name, args):
            self.assertEqual(args['chat_id'], 77)
            self.sent.append(args['message'])
            if name.endswith('_tracked'):
                return CallToolResult(
                    content=[], structuredContent={'status': 'sent', 'message_id': len(self.sent)}
                )
            return CallToolResult(content=[TextContent(type='text', text='Message sent successfully.')])

        session = SimpleNamespace(
            status='connected',
            tool_names={'send_message', 'social_send_private_text', 'social_send_private_text_tracked'},
            call_tool=AsyncMock(side_effect=send),
        )
        accounts = SimpleNamespace(lock=asyncio.Lock(), settings={'accounts': {'telegram': 'a' * 16}})
        self.gw = Gateway(
            'ordinary',
            {'telegram': session},
            accounts,
            journal_path=home / 'journal',
            admin_token='owner',
            reactions=store,
            schedules=self.tasks,
        )
        self.dialog = self.gw.task_dialogs
        self.client = TestClient(TestServer(self.gw.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.run_id = '1' * 32
        self.store = self.gw.expectations
        self.store.create('proof', 'a' * 16, 'telegram', '77', '77', 'previous')
        self.store.delivery('proof', 'sent', sent_at=10, message_id='25')
        self.store.inbound('a' * 16, 'telegram', '77', '77', '26', 'sent', 11)

    async def post(self, url, data, token='owner'):
        return await self.client.post('/api/' + url, headers={'Authorization': 'Bearer ' + token}, json=data)

    async def start_preview(self):
        args = {'run_id': self.run_id, 'task_id': 'test', 'proof_id': 'proof'}
        self.assertEqual((await self.post('task-dialog/start', args, 'ordinary')).status, 401)
        self.assertEqual((await self.post('task-dialog/start', args)).status, 200)
        self.assertEqual((await self.post('task-dialog/start', args)).status, 200)
        await self.dialog.tick(self.gw)
        self.assertEqual(self.sent, ['Как прошло занятие?'])

    def answer(self, text):
        result = self.store.inbound('a' * 16, 'telegram', '77', '77', '42', text, time.time())
        self.assertEqual(result['status'], 'matched')

    async def test_preview_freezes_rules_and_records_report_locally(self):
        self.gw.reactions.save_agent(
            'survey-agent',
            'Отзывы',
            'codex',
            'test-model',
            'Роль',
            boundary_instructions='Только опрос',
            private_terms=['закрытый-термин'],
            effort='medium',
        )
        self.gw.reactions.save_workspace(
            'lesson',
            'Занятия',
            [
                {
                    'alias': 'guide',
                    'path': str(self.gw.reactions.path.parent),
                    'kind': 'directory',
                    'operations': ['read'],
                }
            ],
        )
        task_args = {**self.task_args, 'runner': 'survey-agent', 'workspace_id': 'lesson'}
        self.tasks.save(**task_args, dialog_config=self.config)
        await self.start_preview()
        self.gw.reactions.save_agent(
            'survey-agent', 'Отзывы', 'codex', 'updated-model', 'Новая роль', effort='high'
        )
        self.tasks.save(**task_args, dialog_config={**self.config, 'prompt': 'other'})
        self.answer('Хорошо, но как перенести занятие?')
        doc = dict(action='document', operation='read', alias='guide', filename='faq.txt')
        decision = dict(action='close', reply='Спасибо за вопрос!', summary='Вопрос о переносе', report=True)
        with (
            patch(
                'reactions.run_profile', new_callable=AsyncMock, side_effect=[json.dumps(doc), json.dumps(decision)]
            ) as model,
            patch('reaction_actions.perform_document', return_value='Материал школы') as read,
        ):
            await self.dialog.tick(self.gw)
            self.assertEqual(model.await_count, 2)
            args = model.await_args.args
            self.assertEqual(args[:2], ('codex', 'test-model'))
            self.assertIn(FIRST_LESSON_PROMPT, args[2])
            self.assertIn('Только опрос', args[2])
            self.assertEqual(args[3], 'Роль')
            self.assertEqual(args[4]['document_results'][0]['result'], 'Материал школы')
            self.assertEqual(args[5], '/work/guide')
            self.assertEqual(model.await_args.kwargs, {'effort': 'medium'})
            self.assertEqual(read.call_count, 1)
        await self.dialog.tick(self.gw)
        result = self.dialog.status(self.run_id)
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(result['preview'])
        self.assertNotIn('_execution', result['config'])
        self.assertEqual(result['workspace']['name'], 'Занятия')
        self.assertEqual(result['agent']['model'], 'test-model')
        self.assertEqual(result['report_rows'][0]['answer'], 'Хорошо, но как перенести занятие?')
        self.assertEqual(self.sent[-1], 'Спасибо за вопрос!')
        self.assertFalse(self.gw.policy.pending())

    async def test_profile_filters_outbound_answer_and_disallows_ungranted_documents(self):
        agent = self.gw.reactions
        agent.save_agent(
            'private-agent', 'Закрытый', 'dsh', 'deepseek-flash', 'Опрос', private_terms=['секретный-маркер']
        )
        self.tasks.save(**{**self.task_args, 'runner': 'private-agent'}, dialog_config=self.config)
        await self.start_preview()
        self.answer('Можно подробнее?')
        with patch(
            'reactions.run_profile',
            new_callable=AsyncMock,
            return_value=json.dumps(
                {'action': 'close', 'reply': 'секретный-маркер', 'summary': 'вопрос', 'report': True}
            ),
        ) as runner:
            await self.dialog.tick(self.gw)
        self.assertEqual(runner.await_args.args[:2], ('dsh', 'deepseek-flash'))
        self.assertEqual(self.dialog.status(self.run_id)['status'], 'needs_review')
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.dialog.status(self.run_id)['report_rows'])
        with self.store._db() as db:
            row = db.execute('SELECT * FROM task_dialog_runs WHERE run_id=?', (self.run_id,)).fetchone()
        with patch('reaction_actions.perform_document') as read, self.assertRaises(ValueError):
            self.dialog._read_document(
                self.gw,
                row,
                json.loads(row['config'])['_execution'],
                {'action': 'document', 'alias': 'unknown', 'filename': 'file.txt', 'operation': 'read'},
            )
        read.assert_not_called()

    async def test_collect_silent_and_finish(self):
        self.tasks.save(**self.task_args, dialog_config={'mode': 'collect', 'question': self.config['question']})
        await self.start_preview()
        self.answer('здорово')
        await self.dialog.tick(self.gw)
        self.assertEqual(self.dialog.status(self.run_id)['status'], 'completed')
        self.assertEqual(len(self.sent), 1)
        self.tasks.save(**self.task_args, dialog_config={'mode': 'finish', 'question': 'Объявление'})
        self.dialog.start(self.tasks.get_task('test'), 'proof', '2' * 32)
        await self.dialog.tick(self.gw)
        self.assertEqual(self.sent[-1], 'Объявление')
        self.assertEqual(self.dialog.status('2' * 32)['status'], 'completed')

    async def test_real_queue_requires_approval_and_revocation(self):
        config = self.tasks.get_task('test')['dialog_config']
        self.dialog.enqueue_initial(
            'crm:1', 'test', config, 'a' * 16, 'telegram', '77', '77', 'first', 'confirm', batch_id='batch'
        )
        await self.dialog.tick(self.gw)
        self.assertFalse(self.sent)
        (item,) = self.gw.policy.pending()
        self.assertEqual(item['origin'], 'task-dialog')
        result = await self.post('sends/decision', {'id': item['id'], 'decision': 'approve'})
        self.assertEqual((await result.json())['status'], 'sent')
        self.assertEqual(self.sent, [self.config['question']])
        self.answer('Все понравилось')
        with patch('reaction_openai.run_codex', new_callable=AsyncMock) as model:
            await self.dialog.tick(self.gw)
            model.assert_not_awaited()
        await self.dialog.tick(self.gw)
        (final,) = self.gw.policy.pending()
        await self.post('task-dialog/revoke', {'task_id': 'test'})
        self.assertTrue(self.tasks.get_task('test')['dialog_revoked'])
        result = await self.post('sends/decision', {'id': final['id'], 'decision': 'approve'})
        self.assertEqual((await result.json())['status'], 'stale')
        self.assertEqual(self.dialog.status('crm:1')['status'], 'cancelled')
        self.assertEqual(len(self.sent), 1)

    async def test_verified_cohort_grant_skips_only_its_own_confirmation(self):
        self.tasks.save(**{**self.task_args, 'send_mode': 'auto', 'instruction': 'telegram:77'},
                        dialog_config={**self.config, 'participant_grant': True})
        config = self.tasks.get_task('test')['dialog_config']
        self.dialog.enqueue_initial(
            'crm:2', 'test', config, 'a' * 16, 'telegram', '77', '77', 'first', 'auto'
        )
        await self.dialog.tick(self.gw)
        self.assertEqual(self.sent, [self.config['question']])
        self.assertEqual(self.gw.policy.mode('a' * 16), 'confirm_each')
        self.dialog.enqueue_initial(
            'crm:3', 'test', config, 'a' * 16, 'telegram', '77', '77', 'first', 'auto', batch_id='another-batch'
        )
        await self.dialog.tick(self.gw)
        self.assertEqual(self.dialog.status('crm:3')['status'], 'busy')
        await self.gw.routed_call('telegram', 'send_message', {'chat_id': 77, 'message': 'Ordinary'})
        self.assertEqual(len(self.gw.policy.pending()), 1)
        self.assertEqual(len(self.sent), 1)
        self.answer('Все понравилось')
        await self.dialog.tick(self.gw)
        self.tasks.save(**{**self.task_args, 'send_mode': 'auto'}, dialog_config=self.config)
        await self.dialog.tick(self.gw)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.dialog.status('crm:2')['status'], 'cancelled')

    async def test_task_grant_preserves_max_connector_scope(self):
        env = {'MAX_READ_ONLY': 'false', 'MAX_WRITE_CHATS': '17,18', 'MAX_DENY_CHATS': '18'}
        self.gw.sessions['max'] = SimpleNamespace(
            status='connected', tool_names={'max_send_message'}, config={'env': env}
        )
        self.gw.accounts.settings['accounts']['max'] = 'b' * 16
        allowed = self.gw.task_text_auto_allowed
        self.assertTrue(allowed('max', 'max_send_message', {'chat_id': '17', 'text': 'hello'}))
        self.assertFalse(allowed('max', 'max_send_message', {'chat_id': '18', 'text': 'hello'}))
        self.assertFalse(allowed('max', 'max_send_message', {'chat_id': '19', 'text': 'hello'}))
        env['MAX_READ_ONLY'] = 'true'
        self.assertFalse(allowed('max', 'max_send_message', {'chat_id': '17', 'text': 'hello'}))

    async def test_max_text_task_grant_sends_to_multiple_verified_private_peers(self):
        async def call(tool, args):
            user = args.get('user_id')
            value = ({'status': 'prepared', 'peer_user_id': user, 'chat_id': user + 100}
                     if tool == 'max_open_dialog' else {'sent': {'id': args['chat_id']}})
            return CallToolResult(content=[], structuredContent=value)

        conn = SimpleNamespace(
            status='connected', tool_names={'max_open_dialog', 'max_send_message'},
            config={'env': {'MAX_READ_ONLY': 'false', 'MAX_WRITE_CHATS': '17',
                            'SOCIAL_HUB_MAX_TEXT_ONLY': '1', 'SOCIAL_HUB_MAX_SEND_CHATS': '*',
                            'MAX_DENY_CHATS': '103'}},
            call_tool=AsyncMock(side_effect=call),
        )
        self.gw.sessions['max'] = conn
        account = 'b' * 16
        self.gw.accounts.settings['accounts']['max'] = account
        self.tasks.save(**{**self.task_args, 'send_mode': 'auto', 'instruction': 'max:101\nmax:102'},
                        dialog_config={**self.config, 'participant_grant': True})
        config = self.tasks.get_task('test')['dialog_config']
        for chat, user, profile in [(101, 1, account), (102, 2, account), (103, 3, account),
                                    (104, 5, account), (106, 6, 'c' * 16)]:
            self.dialog.enqueue_initial(f'max:{chat}', 'test', config, profile, 'max', chat, user, 'first', 'auto')
        await self.dialog.tick(self.gw)
        self.assertEqual([call.args[1]['chat_id'] for call in conn.call_tool.await_args_list
                          if call.args[0] == 'max_send_message'], [101, 102])
        for chat, status in [(101, 'waiting'), (102, 'waiting'), (103, 'unavailable'),
                             (104, 'unavailable'), (106, 'unavailable')]:
            self.assertEqual(self.dialog.status(f'max:{chat}')['status'], status)
        self.assertEqual(self.gw.policy.mode(account), 'confirm_each')
        self.assertEqual(self.gw.policy.pending(), [])
