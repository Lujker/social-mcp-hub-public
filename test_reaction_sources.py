import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.tl.types import Message, MessageEntityMention, MessageEntityMentionName, PeerChat, User
from max_mcp_server.adapter.pymax_adapter import Message as MaxMessage
from max_mcp_server.security.policy import Policy
from max_launcher import HubMaxAdapter
from reaction_sources import profile_store, telegram_incoming


class ReactionSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_exact_entity_mention_after_unicode_and_privacy_gate(self):
        store = Mock()
        me = User(id=10, username='owner')
        msg = Message(id=33, peer_id=PeerChat(20), message='🙂 @OWNER', entities=[MessageEntityMention(3, 6)])
        event = SimpleNamespace(message=msg, chat_id=-20, is_private=False, client=AsyncMock(),
                                get_chat=AsyncMock(), get_sender=AsyncMock())
        event.client.get_me.return_value = me
        await telegram_incoming(event, 'account', store, lambda *_: True)
        store.ingest.assert_called_once_with('account', 'mention', '-20', '33', '🙂 @OWNER')
        store.ingest.reset_mock()
        msg.entities = [MessageEntityMentionName(3, 6, 11)]
        await telegram_incoming(event, 'account', store, lambda *_: True)
        store.ingest.assert_not_called()
        msg.entities = [MessageEntityMentionName(3, 6, 10)]
        await telegram_incoming(event, 'account', store, lambda *_: False)
        store.ingest.assert_not_called()
        await telegram_incoming(event, 'account', store, lambda *_: True)
        store.ingest.assert_called_once()

    async def test_group_reply_requires_agent_message_from_same_chat(self):
        from continuation import remember_reply
        from reactions import Reactions
        from telethon.tl.types import MessageReplyHeader
        with tempfile.TemporaryDirectory() as tmp:
            store = Reactions(Path(tmp) / 'queue')
            store.rule('account', 'mention', 'dsh', True, '-20', action='reply')
            store.ingest('account', 'mention', '-20', 32, 'hello')
            async def publish(event, text):
                remember_reply(store.path, event['operation_id'], 33)
                return 'sent', event['operation_id']
            await store.once(AsyncMock(return_value='Wednesday'), publish)
            msg = Message(id=34, peer_id=PeerChat(20), message='And the next day?',
                          reply_to=MessageReplyHeader(reply_to_msg_id=33))
            event = SimpleNamespace(message=msg, chat_id=-20, is_private=False)
            await telegram_incoming(event, 'account', store, lambda *_: True)
            run = AsyncMock(return_value=None)
            await store.once(run)
            self.assertNotIn('Wednesday', run.await_args.args[1])
            self.assertIn('And the next day?', run.await_args.args[1])
    async def test_telegram_dm_and_disabled_rule(self):
        store = Mock()
        event = SimpleNamespace(message=SimpleNamespace(out=False, message='fixture', id=12), chat_id=21,
                                is_private=True, get_sender=AsyncMock(return_value=User(id=21)))
        await telegram_incoming(event, 'account', store, lambda *_: True)
        store.ingest.assert_called_once_with('account', 'dm', '21', '12', 'fixture')
        store.ingest.reset_mock()
        event.get_sender.return_value = User(id=21, is_self=True)
        await telegram_incoming(event, 'account', store, lambda *_: True)
        event.get_sender.reset_mock()
        store.matches.return_value = False
        await telegram_incoming(event, 'account', store, lambda *_: True)
        event.get_sender.assert_not_awaited()
        event.message.out = True
        store.matches.return_value = True
        await telegram_incoming(event, 'account', store, lambda *_: True)
        store.ingest.assert_not_called()

    async def test_profile_queue_survives_reopen_and_ignores_duplicate_and_other_account(self):
        with tempfile.TemporaryDirectory() as home:
            with patch('pathlib.Path.home', return_value=Path(home)):
                first = 'a' * 16
                second = 'b' * 16
                store = profile_store(Path(home) / first)
                self.assertIsNone(profile_store(Path(home) / 'legacy'))
                event = SimpleNamespace(message=SimpleNamespace(out=False, message='fixture', id=12), chat_id=21,
                                        is_private=True, get_sender=AsyncMock(return_value=User(id=21)))
                store.rule(first, 'dm', 'dsh', True, chat_id='21')
                for account in (second, first, first):
                    await telegram_incoming(event, account, store, lambda *_: True)
                rows = profile_store(Path(home) / first).recent()
                self.assertEqual([(r['account'], r['status']) for r in rows], [(first, 'queued')])

    async def test_max_native_callback_requires_readable_incoming_dialog(self):
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        adapter._events = AsyncMock()
        adapter._client = Mock()
        adapter._client.me.contact.id = 10
        adapter._client.get_chat_id.side_effect = lambda owner, sender: owner ^ sender
        adapter._reaction_store = store = Mock()
        adapter._reaction_account = 'account'
        adapter._reaction_policy = Policy()
        adapter._chat_type = AsyncMock(return_value='dialog')
        msg = MaxMessage(id=9007199254740993, chat_id=30, sender=20, text='fixture', type='TEXT', time=1)
        await adapter._on_message(msg)
        store.ingest.assert_called_once_with('account', 'dm', '30', '9007199254740993', 'fixture')
        store.ingest.reset_mock()
        adapter._chat_type.return_value = 'group'
        await adapter._on_message(msg)
        adapter._chat_type.reset_mock()
        for changes in ({'sender': 10}, {'sender': None}, {'post_id': 421}, {'chat_id': -887}):
            await adapter._on_message(msg.model_copy(update=changes))
        adapter._reaction_policy = Policy(deny=frozenset({30}))
        await adapter._on_message(msg)
        store.ingest.assert_not_called()
        adapter._chat_type.assert_not_awaited()

    async def test_max_native_group_mention_requires_explicit_owner_id(self):
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        adapter._events = AsyncMock()
        adapter._client = Mock()
        adapter._client.me.contact.id = 10
        adapter._client.get_chat_id.return_value = 30
        adapter._reaction_store = store = Mock()
        adapter._reaction_account = 'account'
        adapter._reaction_policy = Policy()
        adapter._chat_type = AsyncMock(return_value='group')
        body = dict(id=45, sender=20, text='@owner привет', time=1, type='USER')

        async def receive(**element):
            msg = MaxMessage.model_validate({'chatId': -40, 'message': {**body, 'elements': [element]}})
            await adapter._on_message(msg)

        await receive(type='USER_MENTION', entityId=11)
        await receive(type='USER_MENTION', entityName='owner')
        await receive(type='LINK', entityId=10)
        adapter._chat_type.assert_not_awaited()
        await receive(type='USER_MENTION', entityId='10')
        store.ingest.assert_called_once_with('account', 'mention', '-40', '45', '@owner привет')
        store.ingest.reset_mock()
        adapter._chat_type.return_value = 'channel'
        await receive(type='USER_MENTION', entityId=10)
        adapter._chat_type.reset_mock()
        store.matches.return_value = False
        await receive(type='USER_MENTION', entityId=10)
        store.matches.return_value = True
        adapter._reaction_policy = Policy(deny=frozenset({-40}))
        await receive(type='USER_MENTION', entityId=10)
        adapter._chat_type.assert_not_awaited()
        store.ingest.assert_not_called()
