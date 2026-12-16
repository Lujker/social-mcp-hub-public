import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult
from telethon.tl.types import Chat, ChatPhotoEmpty, PeerChat

from account_launcher import reply_to_source
from gateway import Gateway


class ReactionGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_threaded_telegram_reply_rechecks_source_before_dispatch(self):
        client = AsyncMock()
        chat = Chat(123, 'test', ChatPhotoEmpty(), 2, None, 1)
        client.get_entity.return_value = chat
        source = SimpleNamespace(chat_id=-123, id=44, out=False)
        client.get_messages.return_value = source
        client.send_message.return_value.id = 45
        for changes in ({'chat_id': -999}, {'id': 42}, {'out': True}):
            client.get_messages.return_value = SimpleNamespace(**(vars(source) | changes))
            with self.assertRaises(ValueError):
                await reply_to_source(client, lambda *_: True, -123, 44, 'draft')
        with self.assertRaises(ValueError):
            await reply_to_source(client, lambda *_: False, -123, 44, 'draft')
        client.send_message.assert_not_awaited()
        client.get_messages.return_value = source
        self.assertEqual(await reply_to_source(client, lambda *_: True, -123, 44, 'draft'),
                         {'status': 'sent', 'message_id': 45})
        client.get_entity.assert_awaited_with(PeerChat(123))
        client.send_message.assert_awaited_once_with(chat, 'draft', reply_to=44, parse_mode=None)

    async def test_queue_and_autonomous_replies_use_only_incoming_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = {p: SimpleNamespace(status='connected', tool_names={t}, call_tool=AsyncMock(
                return_value=CallToolResult(content=[], structuredContent=r))) for p,t,r in [
                    ('telegram','social_reply_to_event',{'status':'sent','message_id':97}),
                    ('max','max_send_message',{'sent':{'id':98}})]}
            accounts = SimpleNamespace(settings={'accounts': {'telegram':'t', 'max':'m'}},lock=asyncio.Lock())
            store = Mock()
            store.must_confirm.return_value = False
            gateway = Gateway('test', sessions, accounts, journal_path=Path(tmp)/'journal',
                              admin_token='owner', reactions=store)
            async with TestClient(TestServer(gateway.app())) as client:
                event = dict(account='t', kind='mention', chat_id='-123', message_id='96', source_text='question', operation_id='a'*32)
                result = await gateway.reply_to_event(event, 'draft')
                self.assertEqual(result, ('pending', 'a'*32))
                sessions['telegram'].call_tool.assert_not_awaited()
                args = dict(chat_id=-123, reply_to=96, message='draft')
                self.assertEqual(gateway.policy.pending()[0]['arguments'], args)
                self.assertEqual(gateway.policy.pending()[0]['source_text'], 'question')
                self.assertEqual(gateway.policy.pending()[0]['origin'], 'reaction')
                for path,tool in [('/mcp','telegram-social_reply_to_event'),('/mcp/telegram','social_reply_to_event')]:
                    response = await client.post(path, headers={'Authorization':'Bearer test'},json={
                        'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':tool,'arguments':args}})
                    self.assertIn('error', await response.json())
                sessions['telegram'].call_tool.return_value = CallToolResult(
                    content=[{'type':'text','text':'{"status":"sent","message_id":97}'}])
                response = await client.post('/api/sends/decision',headers={'Authorization':'Bearer owner'},
                                             json={'id':event['operation_id'], 'decision':'approve'})
                self.assertEqual((await response.json())['status'],'sent')
                sessions['telegram'].call_tool.assert_awaited_once_with('social_reply_to_event',args)
                store.decide.assert_called_once_with('a'*32, 'sent')
                # An ordinary MAX call remains an initiative even when it quotes the exact
                # same message as a permitted reaction; neither MCP entry point can opt out.
                public_args = dict(chat_id=12, reply_to='9007199254740993', text='text')
                for path, name in [('/mcp','max-max_send_message'),('/mcp/max','max_send_message')]:
                    response = await client.post(path, headers={'Authorization':'Bearer test'},json={
                        'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':public_args}})
                    self.assertEqual((await response.json())['result']['structuredContent']['status'],'pending')
                self.assertEqual([r['origin'] for r in gateway.policy.pending()], ['outbound', 'outbound'])
                sessions['max'].call_tool.assert_not_awaited()
                event.update(account='m', kind='dm', require_confirmation=False, chat_id='12', message_id='9007199254740993',operation_id='b'*32)
                self.assertEqual(await gateway.reply_to_event(event, 'text'), ('sent','b'*32))
                sessions['max'].call_tool.assert_awaited_once_with('max_send_message',
                    dict(chat_id=12, reply_to=9007199254740993,text='text'))
                event['account'] = 'removed'
                self.assertEqual((await gateway.reply_to_event(event, 'text'))[0], 'failed')
