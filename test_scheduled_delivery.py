import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent

from gateway import Gateway
from scheduled_tasks import PROFITABILITY_TASK, ScheduledTasks
from task_runner import execute


class ScheduledDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.store = ScheduledTasks(home / 'reactions')
        self.reply = CallToolResult(content=[TextContent(type='text', text='Message sent successfully.')])
        self.telegram = SimpleNamespace(status='connected', tool_names={'send_message','social_send_private_text'},
                                        call_tool=AsyncMock(return_value=self.reply))
        self.accounts = SimpleNamespace(lock=asyncio.Lock(), settings={'accounts': {'telegram': 'fixed-profile'}})
        self.gateway = Gateway('ordinary', {'telegram': self.telegram}, self.accounts, journal_path=home/'journal',
                               admin_token='owner', reactions=self.store.reactions, schedules=self.store)
        self.client = TestClient(TestServer(self.gateway.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.destination = {'account':'telegram', 'chat_id':'me'}

    def job(self, mode, *, expect_reply=False):
        self.store.save('test','Test','codex','Send to Saved Messages',{'kind':'interval','minutes':60},
                        'UTC',send_mode=mode,expect_reply=expect_reply)
        self.store.manual('test')
        return self.store.claim()

    async def decision(self, run_id, action):
        response = await self.client.post('/api/sends/decision',headers={'Authorization':'Bearer owner'},
                                          json={'id':run_id,'decision':action})
        return (await response.json())['status']

    async def test_opposite_policies_and_one_approval_after_restart(self):
        self.gateway.policy.set_mode('fixed-profile', 'autonomous')
        job = self.job('confirm')
        send = self.gateway.send_scheduled
        self.assertEqual(await send(job, self.destination, 'sample'), 'pending')
        self.assertEqual(await send(job, self.destination, 'sample'), 'stale')
        [pending] = self.gateway.policy.pending()
        self.assertEqual((pending['origin'],pending['recipient'],pending['text']), ('scheduled','me','sample'))
        self.store.recover()
        results = await asyncio.gather(*(self.decision(job['run_id'],'approve') for _ in range(2)))
        self.assertCountEqual(results, ['sent','stale'])
        self.telegram.call_tool.assert_awaited_once_with('social_send_private_text',{'chat_id':'me','message':'sample'})
        self.assertEqual(self.store.history()[0]['status'], 'sent')

        self.gateway.policy.set_mode('fixed-profile', 'confirm_each')
        job = self.job('auto')
        self.assertEqual(await send(job,self.destination,'auto'), 'sent')
        self.assertEqual(await send(job,self.destination,'auto'), 'stale')
        self.assertEqual(self.gateway.policy.pending(), [])
        self.assertEqual(self.telegram.call_tool.await_count, 2)

    async def test_reject_invalidation_missing_or_ambiguous_profile(self):
        for decision in ('reject','stale','draft_replaced'):
            job = self.job('confirm')
            self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'sample'),'pending')
            if decision=='stale':
                self.store.pause(job['id'])
            if decision=='draft_replaced':
                self.accounts.settings['accounts']['telegram']='different'
            self.assertEqual(await self.decision(job['run_id'],'reject' if decision=='reject' else 'approve'),
                             'rejected' if decision=='reject' else 'stale')
            self.assertEqual(self.store.history()[0]['status'],'rejected' if decision=='reject' else 'stale')
        self.gateway.sessions['telegram_2']=self.telegram
        self.accounts.settings['accounts']['telegram_2']='another'
        job=self.job('auto')
        self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'ambiguous'), 'failed')
        job=self.job('none')
        self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'blocked'), 'failed')
        self.telegram.call_tool.assert_not_awaited()

    async def test_lost_response_and_failed_queue_never_replay(self):
        job=self.job('auto')
        self.telegram.call_tool.side_effect=TimeoutError()
        self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'sample'),'unknown')
        self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'sample'),'stale')
        self.telegram.call_tool.assert_awaited_once()
        job=self.job('confirm')
        with patch.object(self.gateway.policy,'enqueue',side_effect=sqlite3.OperationalError()):
            self.assertEqual(await self.gateway.send_scheduled(job,self.destination,'sample'),'failed')
        self.assertEqual(self.store.history()[0]['status'],'failed')

    async def test_profitability_preview_and_one_publication_in_pinned_topic_per_day(self):
        profile = 'a' * 16
        self.accounts.settings['accounts']['telegram'] = profile
        self.telegram.tool_names.add('social_reply_to_event')
        self.telegram.call_tool.return_value = CallToolResult(content=[], structuredContent={'status':'sent','message_id':65})
        instruction = f'https://t.me/c/12345/50\nTelegram-профиль: {profile}'
        self.store.save(PROFITABILITY_TASK, 'Report', 'codex', instruction, {'kind':'daily','time':'22:00'},
                        'Europe/Moscow', send_mode='auto')
        with patch('task_runner.subprocess.run', return_value=SimpleNamespace(stdout=b'{"text":"totals"}')) as run:
            for preview in (True, False, False):
                self.store.manual(PROFITABILITY_TASK, crm_preview=preview)
                job = self.store.claim()
                await execute(self.store, job, self.gateway.send_scheduled)
                if preview:
                    self.telegram.call_tool.assert_not_awaited()
                    self.assertEqual(self.store.history(PROFITABILITY_TASK)[0]['result'], 'totals')
            self.assertEqual(Path(run.call_args.args[0][1]).name, 'profitability_report.py')
        self.telegram.call_tool.assert_awaited_once_with('social_reply_to_event',
            {'chat_id':-1000000012345,'reply_to':50,'message':'totals'})
        self.assertCountEqual([row['status'] for row in self.store.history(PROFITABILITY_TASK)],
                              ['done','sent','skipped'])

    async def test_manual_report_before_22_does_not_consume_scheduled_delivery(self):
        zone = ZoneInfo('Europe/Moscow')
        afternoon = int(datetime(2026, 12, 4, 16, tzinfo=zone).timestamp())
        evening = afternoon + 6 * 3600
        profile = 'a' * 16
        self.accounts.settings['accounts']['telegram'] = profile
        self.telegram.tool_names.add('social_reply_to_event')
        self.telegram.call_tool.return_value = CallToolResult(content=[], structuredContent={'status':'sent','message_id':65})
        instruction = f'https://t.me/c/12345/50\nTelegram-профиль: {profile}'
        with patch('scheduled_tasks.time.time', return_value=afternoon):
            self.store.save(PROFITABILITY_TASK, 'Report', 'codex', instruction, {'kind':'daily','time':'22:00'},
                            'Europe/Moscow', send_mode='auto')
            self.store.manual(PROFITABILITY_TASK)
            manual = self.store.claim()
            self.assertTrue(self.store.reserve_delivery(manual['run_id'], 'auto', 'afternoon'))
            self.store.decide(manual['run_id'], 'sent')
        with patch('scheduled_tasks.time.time', return_value=evening):
            job = self.store.claim()
            self.assertEqual(job['trigger'], 'scheduled')
            with patch('task_runner.subprocess.run', return_value=SimpleNamespace(stdout=b'{"text":"evening"}')):
                await execute(self.store, job, self.gateway.send_scheduled)
            self.telegram.call_tool.assert_awaited_once_with('social_reply_to_event',
                {'chat_id':-1000000012345,'reply_to':50,'message':'evening'})
            self.assertEqual(self.store.history()[0]['status'], 'sent')
            self.assertEqual(self.gateway.policy.pending(), [])
            self.store.manual(PROFITABILITY_TASK)
            self.assertFalse(self.store.reserve_delivery(self.store.claim()['run_id'], 'auto', 'duplicate'))

    async def test_reply_expectation_uses_exact_approval_and_sent_message(self):
        self.telegram.tool_names.add('social_send_private_text_tracked')
        self.telegram.call_tool.return_value = CallToolResult(
            content=[], structuredContent={'status': 'sent', 'message_id': 44})
        response = await self.client.post('/mcp', headers={'Authorization': 'Bearer ordinary'},
                                          json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                                'params': {'name': 'telegram-send_and_wait',
                                                           'arguments': {'user_id': '321', 'text': 'question'}}})
        ident = (await response.json())['result']['structuredContent']['id']
        self.assertEqual(self.gateway.expectations.get(ident)['status'], 'pending')
        self.telegram.call_tool.assert_not_awaited()
        self.assertEqual(await self.decision(ident, 'approve'), 'sent')
        self.telegram.call_tool.assert_awaited_once_with('social_send_private_text_tracked',
                                                         {'chat_id': 321, 'message': 'question'})
        row = self.gateway.expectations.get(ident)
        self.assertEqual((row['status'], row['user_id'], row['chat_id'], row['message_id']),
                         ('open', '321', '321', '44'))

    async def test_scheduled_reply_rejects_stale_and_records_unknown_delivery(self):
        self.telegram.tool_names.add('social_send_private_text_tracked')
        job = self.job('confirm', expect_reply=True)
        self.assertTrue(job['expect_reply'])
        destination = {'account': 'telegram', 'chat_id': '321'}
        self.assertEqual(await self.gateway.send_scheduled(job, destination, 'question'), 'pending')
        self.store.pause(job['id'])
        self.assertEqual(await self.decision(job['run_id'], 'approve'), 'stale')
        self.assertEqual(self.gateway.expectations.get(job['run_id'])['status'], 'stale')
        self.telegram.call_tool.assert_not_awaited()
        job = self.job('auto', expect_reply=True)
        self.telegram.call_tool.side_effect = TimeoutError()
        self.assertEqual(await self.gateway.send_scheduled(job, destination, 'question'), 'unknown')
        self.assertEqual(self.gateway.expectations.get(job['run_id'])['status'], 'unknown')

    async def test_granted_run_queues_exact_cohort_atomically(self):
        self.telegram.tool_names.add('social_send_private_text_tracked')
        self.store.save('test', 'Test', 'codex', 'telegram:321\ntelegram:654',
                        {'kind': 'interval', 'minutes': 60}, 'UTC', send_mode='auto',
                        dialog_config={'mode': 'collect', 'question': 'question', 'participant_grant': True})
        self.store.manual('test')
        job = self.store.claim()
        pins = [{'account': 'telegram', 'chat_id': str(peer)} for peer in (321, 654)]
        self.assertEqual(await self.gateway.send_scheduled(job, pins, 'question'), 'queued')
        self.assertEqual(await self.gateway.send_scheduled(job, pins, 'question'), 'stale')
        self.assertEqual(self.store.history('test')[0]['status'], 'done')
        rows = self.gateway.task_dialogs.list('test')['runs']
        self.assertEqual({row['chat_id'] for row in rows}, {'321', '654'})
        self.assertEqual({row['batch_id'] for row in rows}, {job['run_id']})
        self.telegram.call_tool.assert_not_awaited()

    async def test_max_reply_expectation_resolves_exact_private_user(self):
        def result(payload):
            return CallToolResult(content=[], structuredContent=payload)
        max_connector = SimpleNamespace(
            status='connected', tool_names={'max_open_dialog', 'max_send_message'},
            call_tool=AsyncMock(side_effect=[
                result({'status': 'existing', 'peer_user_id': 52, 'chat_id': 21}),
                result({'status': 'prepared', 'peer_user_id': 53, 'chat_id': 22}),
                result({'sent': {'id': 64}}),
            ]))
        self.gateway.sessions['max'] = max_connector
        self.accounts.settings['accounts']['max'] = 'max-profile'
        self.gateway.policy.set_mode('max-profile', 'autonomous')
        with self.assertRaises(ValueError):
            await self.gateway.routed_call('max', 'send_and_wait', {'user_id': 53, 'text': 'question'})
        self.assertEqual(max_connector.call_tool.await_count, 1)
        result = await self.gateway.routed_call('max', 'send_and_wait', {'user_id': 53, 'text': 'question'})
        row = self.gateway.expectations.get(result['structuredContent']['operation_id'])
        self.assertEqual((row['status'], row['user_id'], row['chat_id'], row['message_id']),
                         ('open', '53', '22', '64'))

    async def test_reply_recovery_preserves_pending_approval_and_closes_orphaned_dispatch(self):
        self.telegram.tool_names.add('social_send_private_text_tracked')
        result = await self.gateway.routed_call('telegram', 'send_and_wait', {'user_id': '321', 'text': 'question'})
        queued = result['structuredContent']['id']
        for ident, status in (('interrupted', 'started'), ('rejected', 'rejected')):
            self.gateway.expectations.create(ident, 'fixed-profile', 'telegram', '321', '321', 'question')
            self.gateway.record(ident, 'telegram', 'send_message', status, 'panel')

        self.gateway.recover_expectations()

        statuses = {'interrupted': 'unknown', 'rejected': 'rejected', queued: 'pending'}
        self.assertEqual({row['op_id']: row['status'] for row in self.gateway.expectations.list()}, statuses)
        self.telegram.call_tool.assert_not_awaited()
