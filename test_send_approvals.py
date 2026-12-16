"""Public HTTP entry points and on-disk upgrade of per-account send approvals."""
import asyncio
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from gateway import Gateway
from reactions import Reactions


class SendApprovals(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / 'operations.jsonl'
        names = {
            'telegram': ['send_message', 'social_send_private_text', 'send_post_comment'],
            'max': ['max_send_message', 'max_send_comment', 'max_send_file', 'max_forward_messages'],
            'whatsapp': ['send_to_self'], 'vk': ['send_self'],
        }
        self.sessions = {}
        for provider, tools in names.items():
            reply = {'sent': {'id': 42}} if provider == 'max' else {'status': 'confirmed'}
            self.sessions[provider] = SimpleNamespace(status='connected', tool_names=set(tools),
                list_tools=AsyncMock(return_value=ListToolsResult(tools=[
                    Tool(name=name, inputSchema={'type':'object'}) for name in tools])),
                call_tool=AsyncMock(return_value=CallToolResult(structuredContent=reply,
                    content=[TextContent(type='text', text='Message sent successfully.'
                        if provider == 'telegram' else json.dumps(reply))])))
        self.accounts = SimpleNamespace(lock=asyncio.Lock(), settings={
            'accounts': {p: p+'-profile' for p in names}})

    async def start(self, *, tracking=False):
        gateway = Gateway('agent', self.sessions, self.accounts, journal_path=self.journal, admin_token='owner',
                          reactions=Reactions(self.journal.with_suffix('.db')) if tracking else None)
        self.client = TestClient(TestServer(gateway.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def rpc(self, provider, tool, args, direct=False):
        response = await self.client.post('/mcp/'+provider if direct else '/mcp',
            headers={'Authorization': 'Bearer agent'}, json={'jsonrpc': '2.0', 'id': 1,
                'method': 'tools/call', 'params': {'name': tool if direct else provider+'-'+tool,
                                                  'arguments': args}})
        return await response.json()

    async def admin(self, action, data=None, token='owner', prefix='sends'):
        return await self.client.request('GET' if data is None else 'POST', '/api/'+prefix+'/'+action,
            headers={'Authorization': 'Bearer '+token}, json=data)

    async def decide(self, ident):
        return (await (await self.admin('decision', {'id': ident, 'decision': 'approve'})).json())['status']

    async def test_exact_approval_across_messengers(self):
        await self.start()
        self.assertEqual((await self.admin('policy', token='agent')).status, 401)
        cases = [
            ('max', 'max_send_comment', {'chat_id': -23, 'post_id':'9007199254740993',
                                         'text':'draft', 'markdown':True}),
            ('whatsapp', 'send_to_self', {'text':'draft'}),
            ('vk', 'send_self', {'text':'draft'}),
        ]
        for n, (provider, tool, args) in enumerate(cases):
            with self.subTest(provider=provider):
                receipt = (await self.rpc(provider, tool, args, direct=bool(n % 2)))['result']['structuredContent']
                self.assertEqual(receipt['status'], 'pending')
                self.sessions[provider].call_tool.assert_not_awaited()
                pending = (await (await self.admin('policy')).json())['pending']
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]['account'], provider)
                self.assertEqual(pending[0]['tool'], tool)
                self.assertEqual(pending[0]['arguments'], args)
                decision = {'id': receipt['id'], 'decision':'approve'}
                self.assertEqual((await self.admin('decision', decision, token='agent')).status, 401)
                self.assertCountEqual(await asyncio.gather(self.decide(receipt['id']), self.decide(receipt['id'])),
                                      ['sent','stale'])
                expected = dict(args, post_id=int(args['post_id'])) if 'post_id' in args else args
                self.sessions[provider].call_tool.assert_awaited_once_with(tool, expected)
        self.assertNotIn('draft', self.journal.read_text())

    async def test_mode_isolated_and_stale_account(self):
        await self.start()
        args = {'chat_id': 42, 'text':'hello'}
        set_mode = {'account':'max','mode':'autonomous'}
        self.assertEqual((await self.admin('mode', set_mode, token='agent')).status, 401)
        self.assertEqual((await self.admin('mode', set_mode)).status, 200)
        for direct in (True, False):
            await self.rpc('max', 'max_send_message', args, direct)
        self.assertEqual(self.sessions['max'].call_tool.await_count, 2)
        receipt = (await self.rpc('vk', 'send_self', {'text':'hello'}))['result']['structuredContent']
        self.accounts.settings['accounts']['vk'] = 'another-profile'
        self.assertEqual(await self.decide(receipt['id']), 'stale')
        self.sessions['vk'].call_tool.assert_not_awaited()

    async def test_file_cannot_bypass_and_forward_uses_exact_ids(self):
        await self.start()
        for direct in (True, False):
            reply = await self.rpc('max', 'max_send_file',
                {'chat_id': 9, 'path':'private.bin'}, direct)
            self.assertIn('error', reply)
        self.sessions['max'].call_tool.assert_not_awaited()
        big = 9007199254740993
        args = {'from_chat_id': -17, 'to_chat_id': 9, 'message_ids':[str(big)], 'notify': False}
        receipt = (await self.rpc('max', 'max_forward_messages', args))['result']['structuredContent']
        self.assertEqual(receipt['status'], 'pending')
        self.assertEqual((await (await self.admin('policy', prefix='telegram')).json())['pending'], [])
        self.sessions['max'].call_tool.return_value = CallToolResult(
            structuredContent={'forwarded':[{'id':43}]}, content=[])
        self.assertEqual(await self.decide(receipt['id']), 'sent')
        self.sessions['max'].call_tool.assert_awaited_once_with('max_forward_messages',
                                                               dict(args, message_ids=[big]))

    async def test_file_approval_binds_fingerprint_and_internal_tools_are_private(self):
        await self.start()
        connector = self.sessions['max']
        helpers = {'max_upload_fingerprint', 'max_send_file_verified'}
        connector.tool_names.update(helpers)
        for direct in (True, False):
            for name in helpers:
                self.assertIn('error', await self.rpc('max', name, {}, direct))
        connector.call_tool.assert_not_awaited()
        stamp = {'sha256':'a' * 64, 'filename':'report.txt', 'size':12}
        connector.call_tool.return_value = CallToolResult(content=[], structuredContent=stamp)
        args = {'chat_id':9, 'path':'report.txt', 'caption':'Review'}
        receipt = (await self.rpc('max', 'max_send_file', args))['result']['structuredContent']
        connector.call_tool.assert_awaited_once_with('max_upload_fingerprint', {'chat_id':9, 'path':'report.txt'})
        [pending] = (await (await self.admin('policy')).json())['pending']
        self.assertEqual(pending['arguments'], {**args, **stamp})
        connector.call_tool.return_value = CallToolResult(content=[], structuredContent={'sent':{'id':43}})
        self.assertEqual(await self.decide(receipt['id']), 'sent')
        connector.call_tool.assert_awaited_with('max_send_file_verified',
            dict(args, sha256=stamp['sha256'], filename=stamp['filename']))
        self.assertEqual(await self.decide(receipt['id']), 'stale')

    async def test_unclassified_connector_send_is_hidden_and_rejected(self):
        await self.start()
        for provider, connector in self.sessions.items():
            blocked = {'future_send'}
            if provider == 'max':
                blocked.update(('max_delete_messages', 'max_react', 'max_mark_read', 'max_vote_poll',
                                'max_pin_message', 'max_create_group', 'max_add_members', 'max_remove_members',
                                'max_update_group', 'max_join_chat', 'max_leave_chat'))
            connector.tool_names.update(blocked)
            connector.list_tools.return_value.tools.extend(
                Tool(name=name, inputSchema={'type':'object'}) for name in blocked)
            for direct in (True, False):
                path = '/mcp/'+provider if direct else '/mcp'
                response = await self.client.post(path, headers={'Authorization':'Bearer agent'},
                    json={'jsonrpc':'2.0','id':1,'method':'tools/list'})
                tools = (await response.json())['result']['tools']
                listed = {item['name'] for item in tools}
                for name in blocked:
                    self.assertNotIn(name if direct else provider+'-'+name, listed)
                    self.assertIn('error', await self.rpc(provider, name, {}, direct))
            connector.call_tool.assert_not_awaited()

    async def test_pilot_text_requires_approval_even_if_account_defaults_to_auto(self):
        await self.start()
        self.sessions['max'].config = {'env': {'SOCIAL_HUB_MAX_TEXT_ONLY':'1','MAX_WRITE_CHATS':'17',
                                              'MAX_READ_ONLY':'false'}}
        await self.admin('mode', {'account':'max','mode':'autonomous'})
        wrong = await self.rpc('max','max_send_message',{'chat_id':'18','text':'fixture'})
        self.assertIn('error', wrong)
        req = await self.rpc('max','max_send_message',{'chat_id':'17','text':'fixture'})
        receipt = req['result']['structuredContent']
        self.assertEqual(receipt['status'], 'pending')
        self.sessions['max'].call_tool.assert_not_awaited()
        self.assertEqual(await self.decide(receipt['id']), 'sent')
        self.sessions['max'].call_tool.assert_awaited_once()

    async def test_wider_max_text_requires_private_dialog_and_owner_confirmation(self):
        await self.start(tracking=True)
        connector = self.sessions['max']
        connector.config = {'env': {'SOCIAL_HUB_MAX_TEXT_ONLY': '1', 'MAX_WRITE_CHATS': '17',
                                    'MAX_READ_ONLY': 'false', 'SOCIAL_HUB_MAX_SEND_CHATS': '*',
                                    'MAX_DENY_CHATS': '20'}}
        connector.tool_names.update({'max_open_dialog', 'max_get_chat'})

        async def call(tool, args):
            if tool == 'max_get_chat':
                chat = args['chat_id']
                value = {'chat': {'type': 'group' if chat == 19 else 'dialog', 'peer_user_id': chat + 100}}
            elif tool == 'max_open_dialog':
                user = args['user_id']
                value = {'status': 'existing', 'peer_user_id': user, 'chat_id': user - 100}
            else:
                self.assertEqual((tool, args), ('max_send_message', {'chat_id': 18, 'text': 'fixture'}))
                value = {'sent': {'id': 42}}
            return CallToolResult(content=[], structuredContent=value)

        connector.call_tool.side_effect = call
        for chat in ('19', '20'):
            self.assertIn('error', await self.rpc('max', 'max_send_message', {'chat_id': chat, 'text': 'fixture'}))
        req = await self.rpc('max', 'max_send_message', {'chat_id': '18', 'text': 'fixture'})
        receipt = req['result']['structuredContent']
        self.assertEqual(receipt['status'], 'pending')
        self.assertNotIn('max_send_message', [event.args[0] for event in connector.call_tool.await_args_list])
        self.assertEqual(await self.decide(receipt['id']), 'sent')
        self.assertEqual([event.args[0] for event in connector.call_tool.await_args_list].count('max_send_message'), 1)

    async def test_real_legacy_db_pending_and_mode(self):
        path = self.journal.with_name('telegram-policy.sqlite3')
        ident = '1' * 32
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
                CREATE TABLE modes (profile TEXT PRIMARY KEY, mode TEXT NOT NULL);
                CREATE TABLE pending (id TEXT PRIMARY KEY, account TEXT NOT NULL, profile TEXT NOT NULL,
                    recipient TEXT NOT NULL, message TEXT NOT NULL, post_id INTEGER);
            ''')
            db.execute('INSERT INTO modes VALUES (?,?)', ('telegram-profile', 'autonomous'))
            db.execute('INSERT INTO pending VALUES (?,?,?,?,?,?)',
                       (ident, 'telegram', 'telegram-profile', '-1001234567890', 'legacy', 23))
        await self.start()
        state = await (await self.admin('policy')).json()
        self.assertEqual({a['name']: a['mode'] for a in state['accounts']},
            {'telegram':'autonomous', 'max':'confirm_each', 'vk':'confirm_each', 'whatsapp':'confirm_each'})
        self.assertEqual(state['pending'][0]['id'], ident)
        self.assertEqual(await self.decide(ident), 'sent')
        self.sessions['telegram'].call_tool.assert_awaited_once_with('send_post_comment',
            {'channel_id':-1001234567890, 'post_id':23, 'message':'legacy'})
        reply = await self.rpc('telegram', 'send_post_comment',
                               {'channel_id':-1001234567890, 'post_id':24, 'message':'new'})
        self.assertIn('result', reply)
        self.assertEqual(self.sessions['telegram'].call_tool.await_count, 2)

    async def test_pending_count_is_scoped_and_owner_only(self):
        await self.start()
        self.assertEqual((await self.admin('count', token='agent')).status, 401)
        self.assertEqual((await (await self.admin('count')).json())['count'], 0)
        await self.rpc('max', 'max_send_message', {'chat_id': 9, 'text': 'hi'})
        await self.rpc('telegram', 'send_message', {'chat_id': 42, 'message': 'hi'})
        self.assertEqual((await (await self.admin('count')).json())['count'], 2)
        self.assertEqual((await (await self.admin('count', prefix='telegram')).json())['count'], 1)
        receipt = (await self.rpc('telegram', 'send_message',
                                  {'chat_id': 43, 'message': 'more'}))['result']['structuredContent']
        self.assertEqual(await self.decide(receipt['id']), 'sent')
        self.assertEqual((await (await self.admin('count')).json())['count'], 2)
