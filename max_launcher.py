"""Start the pinned MAX connector with the hub's recipient tools."""
import asyncio
import os
from dataclasses import replace
from functools import wraps
import re
from typing import Any

from pydantic import ValidationError

from max_windows import install
install()

from max_mcp_server import server as max_server
from max_mcp_server.adapter import pymax_adapter
from max_mcp_server.adapter.pymax_adapter import Chat, LinkTarget, User, map_user, raw
from max_mcp_server.cli import main
from max_mcp_server.errors import InvalidArgument, NotFound, Unsupported
from max_mcp_server.tools import register_tools
from max_mcp_server.tools.common import tool_guard
from max_mcp_server.tools.write import WRITE_TOOLS, WriteTools
from max_mcp_server.tools.read import READ_ANNOTATIONS, READ_TOOL_NAMES, register_read_tools
from max_dialog import register_dialog_tool
from max_pending_file import register_file_approval
from reaction_context import TOOL_NAME, max_context
from reaction_sources import profile_store, expectation_store, expectation_incoming
from continuation import is_published_reply


class HubMaxAdapter(pymax_adapter.PyMaxAdapter):
    def __init__(self, settings):
        super().__init__(settings)
        profile = settings.state_path.parent
        self._reaction_account = profile.name
        self._reaction_store = profile_store(profile) if settings.state_path.name == 'max' else None
        self._reaction_policy = max_server.make_policy(settings)

    async def _on_message(self, msg, client=None):
        await super()._on_message(msg, client)
        store = self._reaction_store
        me = self._me_id()
        if (store is None or me is None or not msg.text or not msg.sender or msg.sender == me
                or msg.post_id is not None or msg.chat_id is None or not self._reaction_policy.can_read(msg.chat_id)):
            return
        chat_id = str(msg.chat_id)
        link = getattr(msg, "link", None)
        replied = (link is not None and link.type == 'REPLY' and link.chat_id == msg.chat_id)
        if self._client.get_chat_id(me, msg.sender) == msg.chat_id:
            kind, expected_type = 'dm', 'dialog'
        else:
            mentioned = any(element.type == 'USER_MENTION' and str(getattr(element, 'entityId', None)) == str(me)
                            for element in msg.elements)
            if not (replied or mentioned):
                return
            kind, expected_type = 'mention', 'group'
        subscribed = await asyncio.to_thread(store.matches, self._reaction_account, kind, chat_id)
        interested = False
        expected = await asyncio.to_thread(expectation_store, store) if kind == 'dm' else None
        if expected:
            interested = await asyncio.to_thread(expected.has_interest, self._reaction_account, 'max', chat_id, str(msg.sender))
        if not subscribed and not interested:
            return
        if await self._chat_type(msg.chat_id) != expected_type:
            return
        if expected and not (link is not None and link.type == 'REPLY' and not replied):
            if await expectation_incoming(expected, self._reaction_account, 'max', chat_id, str(msg.sender), str(msg.id),
                                       msg.text, msg.time / 1000, str(link.message.id) if replied else None):
                return
        if not subscribed:
            return
        continuation = bool(replied and await asyncio.to_thread(
            is_published_reply, store.path, self._reaction_account, chat_id, link.message.id))
        if kind == 'mention' and not mentioned and not continuation:
            return
        await asyncio.to_thread(store.ingest, self._reaction_account, kind, chat_id, str(msg.id), msg.text,
                                **({'continuation': True} if continuation else {}))

    async def search_by_phone(self, phone: str):
        if not re.fullmatch(r'\+[1-9][0-9]{1,14}', phone):
            raise InvalidArgument('Введите номер в международном формате: + и цифры кода страны и номера.')
        try:
            peer = await self._call(lambda client: client.search_by_phone(phone))
        except NotFound:
            raise NotFound('MAX не вернул пользователя для этого номера.') from None
        except InvalidArgument:
            raise InvalidArgument('MAX не смог обработать запрос по номеру.') from None
        return map_user(peer)

    async def resolve_link(self, link: str) -> LinkTarget:
        if 'join/' in link:
            return await super().resolve_link(link)

        payload = await self._call(lambda client: raw.link_info(client, link))
        try:
            if isinstance(payload.get('chat'), dict):
                chat = Chat.model_validate(payload['chat'])
            else:
                for key in ('user', 'contact'):
                    peer = payload.get(key)
                    if isinstance(peer, dict):
                        # LINK_INFO also returns profiles with the public user under contact.
                        if 'id' not in peer and isinstance(peer.get('contact'), dict):
                            peer = peer['contact']
                        return LinkTarget(user=map_user(User.model_validate(peer)))
                return LinkTarget()
        except ValidationError:
            raise Unsupported('Формат ответа MAX по этой ссылке пока не поддерживается. '
                              'Адресат не подтверждён.') from None
        return LinkTarget(chat=(await self._map_chats([chat]))[0])


class _SendRegistration:
    """Give only message tools the profile's broader recipient scope."""
    def __init__(self, server, deps):
        self.server = server
        self.deps = replace(deps, policy=replace(deps.policy, write_allow='*'))
        self.tools = WriteTools(self.deps)

    def add_tool(self, fn, *, name, **metadata):
        if name == 'max_get_me':
            original = fn

            @wraps(original)
            async def with_send_scope(*args, **kwargs):
                result = await original(*args, **kwargs)
                result['mode']['message_send_scope'] = 'all_readable_chats'
                return result

            fn = with_send_scope
        if name in {'max_send_message', 'max_send_comment', 'max_send_poll', 'max_forward_messages'}:
            spec = WRITE_TOOLS[name][3]
            fn = tool_guard(name, deps=self.deps, spec=spec)(getattr(self.tools, name))
        return self.server.add_tool(fn, name=name, **metadata)


def register_hub_tools(server, deps):
    # Preserve the connector's original moderation, file and edit permissions.
    text_only = os.getenv('SOCIAL_HUB_MAX_TEXT_ONLY') == '1'
    if text_only:
        # Keep upstream read tools and expose just the individually scoped text operation.
        register_read_tools(server, deps)
        names = list(READ_TOOL_NAMES)
        if not deps.policy.read_only:
            allowed = deps.policy.write_allow
            if not isinstance(allowed, frozenset):
                raise ValueError('Text-only MAX requires an explicit MAX_WRITE_CHATS list')
            if os.getenv('SOCIAL_HUB_MAX_SEND_CHATS') == '*':
                deps = replace(deps, policy=replace(deps.policy, write_allow='*'))
            name = 'max_send_message'
            sender = tool_guard(name, deps=deps, spec=WRITE_TOOLS[name][3])(WriteTools(deps).max_send_message)
            server.add_tool(sender, name=name, title=WRITE_TOOLS[name][0])
            names.append(name)
    else:
        registration = (_SendRegistration(server, deps) if not deps.policy.read_only
                        and os.getenv('SOCIAL_HUB_MAX_SEND_CHATS') == '*' else server)
        names = register_tools(registration, deps)

    async def max_search_by_phone(phone: str) -> dict[str, Any]:
        """Найти пользователя по одному точному номеру в международном формате (+ и цифры). Только чтение."""
        user = await deps.adapter.search_by_phone(phone)
        serializer = await deps.serializer()
        return {'user': serializer.user(user)}

    @tool_guard(TOOL_NAME)
    async def social_read_reaction_context(chat_id: int, message_id: int, kind: str) -> dict[str, Any]:
        deps.policy.check_read(chat_id)
        return {'messages': await max_context(deps.adapter, chat_id, message_id, kind)}

    server.add_tool(social_read_reaction_context, name=TOOL_NAME, annotations=READ_ANNOTATIONS)
    name = 'max_search_by_phone'
    server.add_tool(tool_guard(name)(max_search_by_phone), name=name, annotations=READ_ANNOTATIONS)
    register_dialog_tool(server, deps)
    return [*names, name, TOOL_NAME, 'max_open_dialog', *([] if text_only else register_file_approval(server, deps))]


if __name__ == '__main__':
    # cmd_serve imports this class inside the command, retaining CLI settings and locks.
    pymax_adapter.PyMaxAdapter = HubMaxAdapter
    max_server.register_tools = register_hub_tools
    raise SystemExit(main())
