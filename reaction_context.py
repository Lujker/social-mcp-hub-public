"""Private, event-anchored context readers for the reaction worker."""

MESSAGE_LIMIT = 5
CHAR_LIMIT = 4000
TOOL_NAME = 'social_read_reaction_context'


def bounded_messages(newest_first):
    """Keep the most recent text within budget, return it in conversational order."""
    rows = []
    remaining = CHAR_LIMIT
    for role, text in newest_first:
        if role not in ('account', 'participant') or not isinstance(text, str) or not text.strip():
            continue
        text = text[:remaining]
        rows.append({'role': role, 'text': text})
        remaining -= len(text)
        if not remaining or len(rows) == MESSAGE_LIMIT:
            break
    return rows[::-1]


async def telegram_context(client, allowed, chat_id, message_id, kind):
    from telethon import utils
    from telethon.tl.types import Channel, Chat, User

    raw_id, peer_type = utils.resolve_id(chat_id)
    entity = await client.get_entity(peer_type(raw_id))
    dm = isinstance(entity, User) and not entity.bot and not entity.is_self
    group = isinstance(entity, Chat) or isinstance(entity, Channel) and entity.megagroup
    if (utils.get_peer_id(entity) != chat_id or not allowed(chat_id, entity)
            or not ((kind == 'dm' and dm) or (kind == 'mention' and group))):
        raise ValueError('Reaction chat unavailable')
    source = await client.get_messages(entity, ids=message_id)
    if not source or source.id != message_id or source.chat_id != chat_id or source.out:
        raise ValueError('Incoming reaction source unavailable')
    previous = []
    if dm:
        async for msg in client.iter_messages(entity, offset_id=message_id, limit=MESSAGE_LIMIT):
            if msg.chat_id == chat_id and msg.id < message_id:
                previous.append(msg)
    else:
        msg = source
        for _ in range(MESSAGE_LIMIT):
            header = msg.reply_to
            if (not header or not header.reply_to_msg_id or header.reply_to_msg_id >= msg.id
                    or header.forum_topic and not header.reply_to_top_id
                    or header.reply_to_peer_id and utils.get_peer_id(header.reply_to_peer_id) != chat_id):
                break
            msg = await client.get_messages(entity, ids=header.reply_to_msg_id)
            if not msg or msg.id != header.reply_to_msg_id or msg.chat_id != chat_id:
                break
            previous.append(msg)
    return bounded_messages(('account' if msg.out else 'participant', msg.message) for msg in previous)


async def max_context(adapter, chat_id, message_id, kind):
    expected = {'dm': 'dialog', 'mention': 'group'}.get(kind)
    if not expected or await adapter._chat_type(chat_id) != expected:
        raise ValueError('Reaction chat unavailable')
    me = (await adapter.me()).id

    async def get_one(identifier):
        rows = await adapter._call(lambda client: client.get_messages(chat_id, [identifier]))
        if len(rows) == 1 and rows[0].chat_id == chat_id and rows[0].id == identifier:
            return rows[0]
        return None

    source = await get_one(message_id)
    if not source or not source.sender or source.sender == me or source.post_id is not None:
        raise ValueError('Incoming reaction source unavailable')
    if kind == 'dm':
        if (await adapter._client_ready()).get_chat_id(me, source.sender) != chat_id:
            raise ValueError('Reaction sender unavailable')
        rows = await adapter.history(chat_id, anchor_ms=source.time, backward=MESSAGE_LIMIT, forward=0)
        rows = sorted((m for m in rows if m.chat_id == chat_id and m.key < (source.time, message_id)
                       and m.sender_id in (me, source.sender) and not m.deleted), key=lambda m: m.key, reverse=True)
        return bounded_messages(('account' if m.sender_id == me else 'participant', m.text) for m in rows)
    msg = source
    previous = []
    for _ in range(MESSAGE_LIMIT):
        link = msg.link
        if not link or link.type != 'REPLY' or link.chat_id != chat_id:
            break
        parent = await get_one(link.message.id)
        if not parent or (parent.time, parent.id) >= (msg.time, msg.id) or parent.post_id is not None:
            break
        if parent.sender and parent.status != 'REMOVED':
            previous.append(('account' if parent.sender == me else 'participant', parent.text))
        msg = parent
    return bounded_messages(previous)
