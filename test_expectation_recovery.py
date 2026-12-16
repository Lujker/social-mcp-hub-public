from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncio
from telethon.tl.types import User

from expectation_recovery import recover
from expectations import Expectations
from reaction_sources import telegram_incoming
from reactions import Reactions


def test_recover_expired_window_and_exact_quote(tmp_path):
    asyncio.run(_recover_expired_window_and_exact_quote(tmp_path))


async def _recover_expired_window_and_exact_quote(tmp_path):
    store = Expectations(tmp_path / 'db')
    for op in ('one', 'two'):
        store.create(op, 'account', 'max', '30', '20', '?')
        store.delivery(op, 'sent', sent_at='2026-01-01T00:00:00Z', message_id=op)
    assert len(store.list('expired')) == 2
    assert not store.list('open')
    session = SimpleNamespace(status='connected', tool_names={'max_read_messages'})
    rows = [{'id': '1', 'chat_id': '30', 'sender': {'id': '20'}, 'time': '2026-01-02T00:00:00Z',
             'text': '<untrusted source="max:msg:30:1">answer</untrusted>', 'reply_to': 'two'},
            {'id': '2', 'chat_id': '30', 'sender': {'id': '99'}, 'time': '2026-01-02T00:00:00Z', 'text': 'no'}]
    gateway = SimpleNamespace(expectations=store, accounts=True, sessions={'max_1': session},
                              profile=lambda _: 'account', call=AsyncMock(return_value={'structuredContent': {'messages': rows}}))
    await recover(gateway)
    assert store.get('two')['status'] == 'matched'
    assert store.list('matched')[0]['answer_text'] == 'answer'
    assert store.get('one')['status'] == 'expired'
    await recover(gateway)
    assert len(store.list_inbound()) == 1


def test_telegram_callback_without_reaction_subscription(tmp_path):
    asyncio.run(_telegram_callback_without_reaction_subscription(tmp_path))


async def _telegram_callback_without_reaction_subscription(tmp_path):
    store = Reactions(tmp_path / 'db')
    expected = Expectations(store.path)
    expected.create('op', 'a', 'telegram', '21', '21', '?')
    expected.delivery('op', 'sent', sent_at='2026-01-01T00:00:00Z', message_id='10')
    from datetime import datetime, timezone
    msg = SimpleNamespace(out=False, message='answer', id=12, date=datetime(2026, 1, 2, tzinfo=timezone.utc), reply_to_msg_id=10)
    event = SimpleNamespace(message=msg, chat_id=21, is_private=True, get_sender=AsyncMock(return_value=User(id=21)))
    await telegram_incoming(event, 'a', store, lambda *_: True)
    assert expected.get('op')['status'] == 'matched'
    assert store.recent() == []
