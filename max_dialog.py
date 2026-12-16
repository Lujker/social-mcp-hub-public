"""Resolve a private MAX dialog for the connected account without sending a message."""
from typing import Annotated, Any

from pydantic import Field

from max_mcp_server.errors import NotFound, Unsupported
from max_mcp_server.tools.common import tool_guard
from max_mcp_server.tools.read import READ_ANNOTATIONS


def register_dialog_tool(server, deps):
    @tool_guard('max_open_dialog')
    async def max_open_dialog(user_id: Annotated[int, Field(gt=0, le=2**63 - 1, strict=True)]) -> dict[str, Any]:
        """Открыть личный диалог по ID пользователя MAX. existing — MAX подтвердил чат и собеседника.
        prepared — пользователь подтверждён, ID диалога подготовлен, существующий чат не подтверждён.
        Операция не отправляет сообщение и не создаёт запись в списке чатов."""
        adapter = deps.adapter
        owner = await adapter.me()
        client = await adapter._client_ready()
        chat_id = client.get_chat_id(owner.id, user_id)
        deps.policy.check_read(chat_id)
        if user_id != owner.id:
            users = await adapter.users([user_id])
            if len(users) != 1 or users[0].id != user_id:
                raise NotFound('MAX не подтвердил пользователя с указанным ID.')

        result = {'chat_id': chat_id, 'peer_user_id': user_id}
        try:
            chats = await adapter.get_chats([chat_id])
        except NotFound:
            chats = []
        if not chats:
            return {**result, 'status': 'prepared'}
        chat = chats[0]
        if len(chats) != 1 or (chat.id, chat.type, chat.peer_user_id) != (chat_id, 'dialog', user_id):
            raise Unsupported('MAX вернул другой чат или не подтвердил собеседника.')
        return {**result, 'status': 'existing'}

    server.add_tool(max_open_dialog, name='max_open_dialog', title='MAX: открыть личный диалог по ID',
                    annotations=READ_ANNOTATIONS)
