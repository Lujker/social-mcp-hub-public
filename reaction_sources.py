"""Feed subscribed private profiles from live connector callbacks."""
from continuation import is_published_reply
import asyncio
import re
from pathlib import Path


def profile_store(directory):
    if re.fullmatch(r'[0-9a-f]{16}', directory.name):
        from reactions import Reactions
        return Reactions(Path.home() / '.local/state/social-mcp-hub/reactions.sqlite3')
    return None


def expectation_store(store):
    if not isinstance(getattr(store, 'path', None), (str, Path)):
        return None
    if not hasattr(store, '_expectations'):
        from expectations import Expectations
        store._expectations = Expectations(store.path)
    return store._expectations


async def expectation_incoming(expected, account, provider, chat_id, user_id, message_id, text, occurred_at, reply_to=None):
    if occurred_at is None:
        return False
    result = await asyncio.to_thread(expected.inbound, account, provider, chat_id, user_id,
                                     message_id, text, occurred_at, reply_to=reply_to)
    return result['status'] in {'matched', 'ambiguous', 'deferred'}


async def telegram_incoming(event, account, store, allowed):
    from telethon import utils
    from telethon.tl.types import MessageEntityMention, MessageEntityMentionName

    msg = event.message
    if msg.out or not msg.message or event.chat_id is None:
        return
    chat_id = str(event.chat_id)
    kind = 'dm' if event.is_private else 'mention'
    mentions = [] if event.is_private else msg.get_entities_text((MessageEntityMention, MessageEntityMentionName))
    reply_to = getattr(msg, 'reply_to_msg_id', None)
    reply_peer = getattr(getattr(msg, 'reply_to', None), 'reply_to_peer_id', None)
    foreign_reply = bool(reply_peer and utils.get_peer_id(reply_peer) != event.chat_id)
    if foreign_reply:
        reply_to = None
    if kind == 'mention' and not mentions and not reply_to:
        return
    subscribed = await asyncio.to_thread(store.matches, account, kind, chat_id)
    interested = False
    expected = await asyncio.to_thread(expectation_store, store) if event.is_private else None
    if expected:
        interested = await asyncio.to_thread(expected.has_interest, account, 'telegram', chat_id, chat_id)
    if not subscribed and not interested:
        return
    if not allowed(event.chat_id) and not allowed(event.chat_id, await event.get_chat()):
        return
    if event.is_private:
        sender = await event.get_sender()
        if sender is None or sender.bot or sender.is_self or sender.id != event.chat_id:
            return
        if expected and not foreign_reply:
            if await expectation_incoming(expected, account, 'telegram', chat_id, str(sender.id), str(msg.id),
                                       msg.message, getattr(msg, 'date', None), str(reply_to) if reply_to else None):
                return
    if not subscribed:
        return
    continuation = bool(reply_to and await asyncio.to_thread(
        is_published_reply, store.path, account, chat_id, reply_to))
    if not event.is_private and not continuation:
        me = await event.client.get_me()
        if me is None:
            return
        handles = {'@' + me.username.lower()} if me.username else set()
        handles.update('@' + alias.username.lower() for alias in me.usernames or [] if alias.active)
        if not any((isinstance(entity, MessageEntityMentionName) and entity.user_id == me.id)
                   or (isinstance(entity, MessageEntityMention) and text.lower() in handles)
                   for entity, text in mentions):
            return
    await asyncio.to_thread(store.ingest, account, kind, chat_id, str(msg.id), msg.message,
                            **({'continuation': True} if continuation else {}))
