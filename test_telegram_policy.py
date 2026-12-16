import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent, ListToolsResult, Tool

from gateway import Gateway


class TelegramPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / 'state/operations.jsonl'
        names = {'get_me', 'send_message', 'social_send_private_text', 'forward_message'}
        self.sessions = {key: SimpleNamespace(
            status='connected', tool_names=names.copy(),
            call_tool=AsyncMock(return_value=CallToolResult(
                content=[TextContent(type='text', text='Message sent successfully.')])),
            list_tools=AsyncMock(return_value=ListToolsResult(tools=[
                Tool(name=n, inputSchema={'type':'object'}) for n in names])))
            for key in ('telegram', 'telegram_2')}
        self.accounts = SimpleNamespace(lock=asyncio.Lock(), settings={
            'accounts': {'telegram': 'first-profile', 'telegram_2': 'second-profile'}})
        await self.start()

    async def start(self):
        self.client = TestClient(TestServer(Gateway('agent', self.sessions, self.accounts,
            journal_path=self.journal, admin_token='owner').app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def rpc(self, tool, args, path='/mcp', method='tools/call'):
        payload = {'jsonrpc':'2.0', 'id':1, 'method':method,
                   'params':{'name':tool,'arguments':args} if method == 'tools/call' else {}}
        reply = await self.client.post(path, headers={'Authorization':'Bearer agent'}, json=payload)
        return await reply.json()

    async def admin(self, action, data=None, token='owner'):
        route = '/api/telegram/' + action
        return await self.client.request('GET' if data is None else 'POST', route,
            headers={'Authorization':'Bearer ' + token}, json=data)

    async def decision(self, ident, decision='approve'):
        return await (await self.admin('decision', {'id':ident, 'decision':decision})).json()

    async def queue(self, target='telegram', recipient='me'):
        resp = await self.rpc('send_message', {'chat_id':recipient,'message':'private test'},
                              path='/mcp/'+target)
        receipt = resp['result']['structuredContent']
        self.assertEqual(receipt['status'], 'pending')
        return receipt['id']

    async def test_queue_restart_concurrent_approval_and_auth(self):
        ident = await self.queue()
        self.sessions['telegram'].call_tool.assert_not_awaited()
        self.assertEqual((await self.admin('policy', token='agent')).status, 401)
        self.assertEqual((await self.admin('decision', {'id':ident,'decision':'approve'}, 'agent')).status, 401)
        for route in ('/api/accounts/connect','/api/accounts/logout'):
            self.assertEqual((await self.client.post(route,headers={'Authorization':'Bearer agent'},json={})).status,401)
        await self.client.close()
        await self.start()
        state = await (await self.admin('policy')).json()
        self.assertEqual(state['pending'],[{'id':ident,'account':'telegram','recipient':'me','text':'private test'}])
        outcomes = await asyncio.gather(self.decision(ident),self.decision(ident))
        self.assertCountEqual([r['status'] for r in outcomes],['sent','stale'])
        self.sessions['telegram'].call_tool.assert_awaited_once_with('social_send_private_text',
            {'chat_id':'me','message':'private test'})
        self.sessions['telegram_2'].call_tool.assert_not_awaited()
        self.assertNotIn('private test',self.journal.read_text())
        self.assertNotIn(b'private test', self.journal.with_name('telegram-policy.sqlite3').read_bytes())
        records = [json.loads(s) for s in self.journal.read_text().splitlines()]
        self.assertEqual({e['operation_id'] for e in records},{ident})
        self.assertEqual([e['status'] for e in records],['queued','started','succeeded'])
        self.assertEqual(records[-1]['authorization'],'panel')

    async def test_mode_profile_binding_and_unknown(self):
        old = await self.queue()
        await self.admin('mode',{'account':'telegram','mode':'autonomous'})
        await self.client.close()
        await self.start()
        ok = await self.rpc('telegram-send_message',{'chat_id':'123','message':'hi'})
        self.assertIn('result',ok)
        self.sessions['telegram'].call_tool.assert_awaited_once_with('social_send_private_text',{'chat_id':123,'message':'hi'})
        second = await self.queue('telegram_2')
        self.assertEqual((await self.decision(second,'reject'))['status'],'rejected')
        self.accounts.settings['accounts']['telegram']='third-profile'
        self.assertEqual((await self.decision(old))['status'],'stale')
        ident = await self.queue()
        self.sessions['telegram'].call_tool.return_value=CallToolResult(content=[TextContent(type='text',text='Network error')])
        self.assertEqual((await self.decision(ident))['status'],'unknown')
        self.assertEqual((await self.decision(ident))['status'],'stale')
        self.assertEqual(self.sessions['telegram'].call_tool.await_count,2)

    async def test_failed_journal_after_rejection_cannot_restore_request(self):
        ident = await self.queue()
        with patch.object(Gateway, 'record', side_effect=OSError()), self.assertLogs('gateway', level='ERROR'):
            self.assertEqual((await self.decision(ident, 'reject'))['status'], 'rejected')
        self.assertEqual((await self.decision(ident))['status'], 'stale')
        self.sessions['telegram'].call_tool.assert_not_awaited()

    async def test_public_comment_requires_approval_with_exact_post_after_restart(self):
        channel = -1001234567890
        args = {'channel_id': channel, 'post_id': 123, 'message': 'Test'}
        self.sessions['telegram'].tool_names.add('send_post_comment')
        bad = await self.rpc('telegram-send_post_comment', dict(args, channel_id=-100))
        self.assertIn('error', bad)
        receipt = await self.rpc('telegram-send_post_comment', args)
        ident = receipt['result']['structuredContent']['id']
        self.sessions['telegram'].call_tool.assert_not_awaited()
        await self.client.close()
        await self.start()
        state = await (await self.admin('policy')).json()
        self.assertEqual(state['pending'][0]['recipient'], f'Канал {channel}, пост 123')
        self.assertEqual((await self.decision(ident))['status'], 'sent')
        self.sessions['telegram'].call_tool.assert_awaited_once_with('send_post_comment', args)
        self.assertEqual((await self.decision(ident))['status'], 'stale')

    async def test_unavailable_paths(self):
        for path, prefix in [('/mcp','telegram-'),('/mcp/telegram','')]:
            tools = (await self.rpc('',{},path,'tools/list'))['result']['tools']
            self.assertNotIn(prefix+'forward_message',[t['name'] for t in tools])
            for name,args in [('forward_message',{}),('social_send_private_text',{}),
                    ('send_message',{'chat_id':'@ambiguous','message':'text'}),
                    ('send_message',{'chat_id':'me','message':'text','parse_mode':'rich'}),
                    ('get_me',{'account':'other'})]:
                self.assertIn('error',await self.rpc(prefix+name,args,path))
        self.sessions['telegram'].tool_names.remove('social_send_private_text')
        self.assertIn('error',await self.rpc('telegram-send_message',{'chat_id':'me','message':'text'}))
        self.sessions['telegram'].call_tool.assert_not_awaited()
