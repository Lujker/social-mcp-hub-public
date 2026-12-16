"""Replay private history for durable expectations after a connector reconnects."""
import asyncio
import logging

from gateway import result_object


async def recover(gateway):
    store = getattr(gateway, 'expectations', None)
    if store is None or not getattr(gateway, 'accounts', None):
        return
    candidates = await asyncio.to_thread(store.recovery_candidates)
    failed = False
    groups = {}
    for row in candidates:
        key = (row['account'], row['provider'], row['chat_id'], row['user_id'])
        groups[key] = min(row['sent_at'], groups.get(key, row['sent_at']))
    for (account, provider, chat, user), since in groups.items():
        targets = [name for name, session in gateway.sessions.items()
                   if name.split('_')[0] == provider and session.status == 'connected'
                   and gateway.profile(name) == account]
        if len(targets) != 1:
            continue
        target = targets[0]
        session = gateway.sessions[target]
        tool = 'social_read_expectation_history' if provider == 'telegram' else 'max_read_messages' if provider == 'max' else None
        if not tool or tool not in session.tool_names:
            continue
        try:
            if provider == 'telegram':
                if chat != user or not chat.isdigit() or int(chat) <= 0:
                    continue
                response = await gateway.call(target, tool, {'chat_id': int(chat), 'since': since})
                if response.get('isError'):
                    raise ValueError('history unavailable')
                data = result_object(response)
                rows = data.get('messages')
            else:
                args = {'chat_id': chat, 'date_from': since, 'order': 'asc', 'limit': 100, 'format': 'full'}
                rows = []
                seen = set()
                for _ in range(100):
                    response = await gateway.call(target, tool, args)
                    if response.get('isError'):
                        raise ValueError('history unavailable')
                    data = result_object(response)
                    page = data.get('messages')
                    if not isinstance(page, list):
                        raise ValueError('invalid history')
                    rows.extend(page)
                    if not data.get('has_more'):
                        break
                    cursor = data.get('next_cursor')
                    if not cursor or cursor in seen:
                        raise ValueError('invalid history cursor')
                    seen.add(cursor)
                    args['cursor'] = cursor
                else:
                    raise ValueError('history exceeds recovery limit')
            if not isinstance(rows, list):
                continue
            events = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if provider == 'max':
                    sender = row.get('sender') or {}
                    if (not isinstance(sender, dict) or str(sender.get('id')) != user
                            or str(row.get('chat_id')) != chat or row.get('post_id') is not None
                            or row.get('deleted') or row.get('truncated')):
                        continue
                text = row.get('text')
                if isinstance(text, dict):
                    text = text.get('untrusted')
                if provider == 'max' and isinstance(text, str):
                    prefix = f'<untrusted source="max:msg:{chat}:{row.get("id")}">'
                    suffix = '</untrusted>'
                    if text.startswith(prefix) and text.endswith(suffix):
                        text = text[len(prefix):-len(suffix)]
                ident, timestamp = row.get('id'), row.get('time')
                if ident is None or not isinstance(text, str) or not text.strip() or timestamp is None:
                    continue
                reply = row.get('reply_to')
                events.append((str(timestamp), str(ident), text, str(reply) if reply is not None else None))
            for timestamp, ident, text, reply in sorted(events):
                await asyncio.to_thread(store.inbound, account, provider, chat, user, ident, text, timestamp, reply_to=reply)
        except Exception:
            logging.getLogger(__name__).warning('Could not recover expected replies for %s', target)
            failed = True
    return not failed
