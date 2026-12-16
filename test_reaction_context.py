import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telethon.tl.types import PeerChat, User

from gateway import Gateway
from reaction_context import TOOL_NAME, bounded_messages, max_context, telegram_context


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def test_budget_and_order(self):
        rows = bounded_messages([('account', 'a' * 3900), ('participant', 'b' * 200)])
        self.assertEqual([len(x['text']) for x in rows], [100, 3900])
        self.assertEqual(len(bounded_messages([('account', 'a')] * 8)), 5)

    async def test_telegram_dm_rejects_mismatched_chat_and_future_messages(self):
        source = NS(id=12, chat_id=21, out=False)
        async def history(entity, *, offset_id, limit):
            self.assertEqual((entity.id, offset_id, limit), (21, 12, 5))
            for n, chat in ((13, 21), (11, 99), (10, 21)):
                yield NS(id=n, chat_id=chat, out=True, message='sample', sender_id=345)
        client = NS(get_entity=AsyncMock(return_value=User(id=21)), get_messages=AsyncMock(return_value=source),
                    iter_messages=history)
        self.assertEqual(await telegram_context(client, lambda *_: True, 21, 12, 'dm'),
                         [{'role': 'account', 'text': 'sample'}])
        with self.assertRaises(ValueError):
            await telegram_context(client, lambda *_: True, 21, 12, 'mention')
        source.chat_id = 99
        with self.assertRaises(ValueError):
            await telegram_context(client, lambda *_: True, 21, 12, 'dm')

    async def test_telegram_group_reads_only_same_chat_ancestors(self):
        from datetime import datetime, timezone
        from telethon.tl.types import Chat, ChatPhotoEmpty
        chat = Chat(2, 'group', ChatPhotoEmpty(), 2, datetime.now(timezone.utc), 1)
        def msg(n, parent, peer):
            return NS(chat_id=-2, id=n, out=False, message=str(n),
                      reply_to=NS(reply_to_peer_id=peer, reply_to_msg_id=parent, forum_topic=False))
        client = NS(get_entity=AsyncMock(return_value=chat),
                    get_messages=AsyncMock(side_effect=[msg(10, 7, None), msg(7, 3, PeerChat(3))]))
        self.assertEqual(await telegram_context(client, lambda *_: True, -2, 10, 'mention'),
                         [{'role': 'participant', 'text': '7'}])
        self.assertEqual(client.get_messages.await_count, 2)

    async def test_max_thread_refuses_cross_chat_link(self):
        def message(n, parent, chat):
            return NS(id=n, chat_id=17, sender=9 if n == 7 else 5, text=str(n), post_id=None, time=n,
                      status=None, link=NS(type='REPLY', chat_id=chat, message=NS(id=parent)))
        client = NS(get_messages=AsyncMock(side_effect=[[message(10, 7, 17)], [message(7, 2, 22)]]))
        async def call(fn):
            return await fn(client)
        adapter = NS(_chat_type=AsyncMock(return_value='group'), me=AsyncMock(return_value=NS(id=9)), _call=call)
        self.assertEqual(await max_context(adapter, 17, 10, 'mention'), [{'role': 'account', 'text': '7'}])
        self.assertEqual(client.get_messages.await_count, 2)

    async def test_max_dm_reads_before_anchor_only_and_filters_metadata(self):
        source = NS(id=10, chat_id=17, sender=5, post_id=None, time=23)
        client = NS(get_messages=AsyncMock(return_value=[source]), get_chat_id=lambda *args: 17)
        async def call(fn):
            return await fn(client)
        def row(n, chat, sender):
            return NS(chat_id=chat, key=(23, n), sender_id=sender, text=str(n), deleted=False)
        history = AsyncMock(return_value=[row(11, 17, 5), row(10, 17, 5), row(9, 17, 5),
                                          row(8, 44, 5), row(7, 17, 99), row(6, 17, 42)])
        adapter = NS(_chat_type=AsyncMock(return_value='dialog'), _client_ready=AsyncMock(return_value=client),
                     me=AsyncMock(return_value=NS(id=42)), _call=call, history=history)
        self.assertEqual(await max_context(adapter, 17, 10, 'dm'), [
            {'role': 'account', 'text': '6'}, {'role': 'participant', 'text': '9'}])
        history.assert_awaited_once_with(17, anchor_ms=23, backward=5, forward=0)

    async def test_gateway_uses_only_bound_profile_and_first_batch_anchor(self):
        accounts = NS(lock=asyncio.Lock(), settings={'accounts': {'max': 'a', 'max_2': 'b'}})
        session = NS(status='connected', tool_names={TOOL_NAME})
        gateway = Gateway('test', {'max': session, 'max_2': session}, accounts)
        gateway.call = AsyncMock(return_value={'structuredContent': {'messages': [
            {'role': 'participant', 'text': 'hi', 'sender_id': 123}]}})
        job = dict(account='b', chat_id='15', kind='dm', message_id='22', context_anchor_id='9007199254740993')
        self.assertEqual(await gateway.read_event_context(job), [{'role': 'participant', 'text': 'hi'}])
        gateway.call.assert_awaited_once_with('max_2', TOOL_NAME, dict(chat_id='15', kind='dm',
                                                                     message_id='9007199254740993'))
        accounts.settings['accounts']['max'] = 'b'
        self.assertEqual(await gateway.read_event_context(job), [])
        with self.assertRaises(ValueError):
            await gateway.routed_call('max', TOOL_NAME, {})

    async def test_stdio_text_result_for_history(self):
        accounts = NS(lock=asyncio.Lock(), settings={'accounts': {'telegram': 'a'}})
        session = NS(status='connected', tool_names={TOOL_NAME})
        gateway = Gateway('test', {'telegram': session}, accounts)
        job = dict(account='a', chat_id='15', kind='dm', message_id='22')
        block = {'type': 'text', 'text': '{"messages":[{"role":"participant","text":"old"}]}'}
        for blocks, expected in (([block], [{'role': 'participant', 'text': 'old'}]),
                                 ([block, block], []), ([{'type': 'text', 'text': 'invalid'}], [])):
            gateway.call = AsyncMock(return_value={'content': blocks, 'isError': False})
            self.assertEqual(await gateway.read_event_context(job), expected)
