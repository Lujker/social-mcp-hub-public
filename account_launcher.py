"""Start the installed Telegram connector with one panel-owned session."""
from account_files import read_account_json
import os
import sys
from pathlib import Path


async def send_private_text(client, is_allowed, chat_id: int | str, message: str, *, return_id=False):
    """Resolve the approved person exactly, without the upstream alias/marked-ID fallback."""
    from telethon.tl.types import PeerUser, User

    if chat_id == 'me':
        entity = await client.get_me()
    elif type(chat_id) is int and chat_id > 0:
        entity = await client.get_entity(PeerUser(chat_id))
    else:
        raise ValueError('Expected a positive Telegram user ID or me')
    if not isinstance(entity, User) or (chat_id != 'me' and entity.id != chat_id):
        raise ValueError('Telegram user does not match the approved recipient')
    if not is_allowed(chat_id, entity):
        raise ValueError('Recipient is outside the configured allowlist')
    try:
        sent = await client.send_message(entity, message, parse_mode=None)
    except Exception:
        # Even a transport error can follow delivery. Do not report a definite rejection.
        return {'status': 'unknown'} if return_id else 'Delivery outcome unknown.'
    return {'status': 'sent', 'message_id': sent.id} if return_id else 'Message sent successfully.'


async def reply_to_source(client, is_allowed, chat_id: int, reply_to: int, message: str) -> dict:
    from telethon import utils
    from telethon.tl.types import User, Chat, Channel

    raw_id, peer_type = utils.resolve_id(chat_id)
    entity = await client.get_entity(peer_type(raw_id))
    if (utils.get_peer_id(entity) != chat_id or not is_allowed(chat_id, entity)
            or not (isinstance(entity, (User, Chat)) or isinstance(entity, Channel) and entity.megagroup)):
        raise ValueError('Reaction chat unavailable')
    source = await client.get_messages(entity, ids=reply_to)
    if not source or source.id != reply_to or source.chat_id != chat_id or source.out:
        raise ValueError('Incoming reaction source unavailable')
    try:
        sent = await client.send_message(entity, message, reply_to=source.id, parse_mode=None)
    except Exception:
        return {'status': 'unknown'}
    return {'status': 'sent', 'message_id': sent.id}


def register_private_sender(runtime):
    from mcp.types import ToolAnnotations

    from reaction_context import telegram_context

    pilot = Path.home() / '.config/crm-moyklass-mcp/first-lesson'
    binding = pilot / 'manager.json'
    if os.name == 'nt' and binding.is_file():
        import json
        config = json.loads(binding.read_text(encoding='utf-8-sig'))
        if config['profile'] == Path.cwd().name:
            @runtime.mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
            async def send_pilot_report(chat_id: int, filename: str, sha256: str) -> str:
                """Deliver the pinned school pilot CSV to its verified Telegram manager."""
                import hashlib
                import io
                from contextlib import ExitStack
                from reaction_documents_windows import _parents, _open, _fd
                from telegram_policy import outgoing_args
                from telethon.tl.types import User
                outgoing_args('telegram', 'send_pilot_report', dict(chat_id=chat_id, filename=filename, sha256=sha256))
                if runtime.is_multi_mode() or chat_id != config['chat_id']:
                    raise ValueError('Pilot manager mismatch')
                client = runtime.get_client()
                peer = await client.get_entity('popov7')
                if (not isinstance(peer, User) or peer.bot or peer.id != chat_id
                        or (peer.username or '').lower() != 'popov7' or not runtime.is_chat_allowed(chat_id, peer)):
                    raise ValueError('Pilot manager unavailable')
                path = pilot / 'reports' / filename
                with ExitStack() as stack:
                    _parents(stack, path, False)
                    handle, _ = _open(stack, path, max_bytes=1024 * 1024)
                    with os.fdopen(os.dup(_fd(stack, handle, os.O_RDONLY)), 'rb') as stream:
                        data = stream.read(1024 * 1024 + 1)
                if len(data) > 1024 * 1024 or hashlib.sha256(data).hexdigest() != sha256:
                    raise ValueError('Report changed after preparation')
                document = io.BytesIO(data)
                document.name = filename
                try:
                    sent = await client.send_file(peer, document, force_document=True)
                except Exception:
                    return 'Delivery outcome unknown.'
                return 'Message sent successfully.' if sent and sent.id else 'Delivery outcome unknown.'

    @runtime.mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def social_read_reaction_context(chat_id: int, message_id: int, kind: str) -> dict[str, list[dict[str, str]]]:
        if runtime.is_multi_mode():
            raise ValueError('Expected a connector bound to a single profile')
        rows = await telegram_context(runtime.get_client(), runtime.is_chat_allowed, chat_id, message_id, kind)
        return {'messages': rows}

    @runtime.mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def social_read_expectation_history(chat_id: int, since: str) -> dict:
        from datetime import datetime
        from telethon import utils
        from telethon.tl.types import PeerUser, User
        if runtime.is_multi_mode() or chat_id <= 0:
            raise ValueError('Expected one private profile')
        start = datetime.fromisoformat(since.replace('Z', '+00:00'))
        if start.tzinfo is None:
            raise ValueError('Expected timestamp with timezone')
        client = runtime.get_client()
        peer = await client.get_entity(PeerUser(chat_id))
        if (not isinstance(peer, User) or peer.id != chat_id or peer.bot or peer.is_self
                or not runtime.is_chat_allowed(chat_id, peer)):
            raise ValueError('Private chat unavailable')
        rows = []
        scanned = 0
        async for msg in client.iter_messages(peer, limit=1001):
            if msg.date < start:
                break
            scanned += 1
            if scanned > 1000:
                raise ValueError('History exceeds recovery limit')
            if not msg.out and msg.sender_id == chat_id and msg.chat_id == chat_id and msg.message:
                header = msg.reply_to
                reply = msg.reply_to_msg_id
                if header and header.reply_to_peer_id and utils.get_peer_id(header.reply_to_peer_id) != chat_id:
                    continue
                rows.append({'id': str(msg.id), 'text': msg.message, 'time': msg.date.isoformat(),
                             'reply_to': str(reply) if reply else None})
        return {'messages': rows}

    @runtime.mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
    async def social_send_private_text(chat_id: int | str, message: str) -> str:
        if runtime.is_multi_mode():
            raise ValueError('Expected a connector bound to a single profile')
        return await send_private_text(runtime.get_client(), runtime.is_chat_allowed, chat_id, message)

    @runtime.mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
    async def social_send_private_text_tracked(chat_id: int, message: str) -> dict[str, str | int]:
        if runtime.is_multi_mode():
            raise ValueError('Expected a connector bound to a single profile')
        return await send_private_text(runtime.get_client(), runtime.is_chat_allowed, chat_id, message, return_id=True)

    @runtime.mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
    async def social_reply_to_event(chat_id: int, reply_to: int, message: str) -> dict[str, str | int]:
        if runtime.is_multi_mode():
            raise ValueError('Expected a connector bound to a single profile')
        return await reply_to_source(runtime.get_client(), runtime.is_chat_allowed, chat_id, reply_to, message)


def main():
    os.umask(0o077)
    directory = Path(sys.argv[1]).resolve()
    data = read_account_json(directory, 'telegram.json')
    source = Path.home() / '.local/share/telegram-mcp'
    os.chdir(directory)
    sys.path.insert(0, str(source))
    for key in list(os.environ):
        if key.startswith('TELEGRAM_SESSION_') or key == 'TELEGRAM_EXPECTED_USERNAME':
            del os.environ[key]
    # The upstream loader otherwise reads shared .env credentials and user-wide state.
    os.environ.update(PYTHON_DOTENV_DISABLED='1',
                      TELEGRAM_ALIASES_FILE=str(directory / 'aliases.json'),
                      TELEGRAM_EVENT_FEED_FILE=str(directory / 'incoming_feed.jsonl'),
                      TELEGRAM_API_ID=str(data['api_id']), TELEGRAM_API_HASH=data['api_hash'],
                      TELEGRAM_SESSION_STRING=data['session'], MCP_TRANSPORT='stdio')
    from telegram_mcp import runner
    from telegram_discussion import register_discussion
    register_discussion(runner)
    register_private_sender(runner)
    from reaction_sources import profile_store, telegram_incoming
    store = profile_store(directory)
    if store is not None:
        from telethon import events

        async def on_incoming(event):
            await telegram_incoming(event, directory.name, store, runner.is_chat_allowed)

        runner.get_client().add_event_handler(on_incoming, events.NewMessage(incoming=True))
    sys.argv = [str(source / 'main.py'), '--transport', 'stdio', str(directory / 'files')]
    runner.main()


if __name__ == '__main__':
    main()
