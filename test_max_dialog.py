import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from mcp.server.mcpserver.exceptions import ToolError

from max_dialog import register_dialog_tool
from max_mcp_server.errors import Forbidden, NotFound
from max_mcp_server.security.policy import Policy


class MaxDialogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = SimpleNamespace(get_chat_id=Mock(return_value=6))
        self.adapter = SimpleNamespace(
            me=AsyncMock(return_value=SimpleNamespace(id=5)),
            _client_ready=AsyncMock(return_value=self.client),
            users=AsyncMock(return_value=[SimpleNamespace(id=3)]),
            get_chats=AsyncMock(return_value=[]),
        )
        self.deps = SimpleNamespace(adapter=self.adapter, policy=Policy())
        server = Mock()
        register_dialog_tool(server, self.deps)
        self.open = server.add_tool.call_args.args[0]

    async def test_prepared_for_verified_user_without_chat(self):
        expected = {'status': 'prepared', 'chat_id': 6, 'peer_user_id': 3}
        self.assertEqual(await self.open(3), expected)
        self.client.get_chat_id.assert_called_once_with(5, 3)
        self.adapter.users.assert_awaited_once_with([3])
        self.adapter.get_chats.assert_awaited_once_with([6])
        self.adapter.get_chats.side_effect = NotFound('unknown chat')
        self.assertEqual(await self.open(3), expected)

    async def test_existing_matches_type_id_and_peer(self):
        self.adapter.get_chats.return_value = [SimpleNamespace(id=6, type='dialog', peer_user_id=3)]
        self.assertEqual((await self.open(3))['status'], 'existing')
        for chat in ((6, 'group', 3), (6, 'dialog', 4), (7, 'dialog', 3)):
            self.adapter.get_chats.return_value = [
                SimpleNamespace(id=chat[0], type=chat[1], peer_user_id=chat[2])]
            with self.assertRaisesRegex(ToolError, 'unsupported'):
                await self.open(3)

    async def test_restricted_or_mismatched_target_fails_before_chat_read(self):
        self.deps.policy = Policy(deny=frozenset({6}))
        with self.assertRaisesRegex(ToolError, 'forbidden'):
            await self.open(3)
        self.adapter.users.assert_not_awaited()
        self.deps.policy = Policy()
        self.adapter.users.return_value = [SimpleNamespace(id=4)]
        with self.assertRaisesRegex(ToolError, 'not_found'):
            await self.open(3)
        self.adapter.get_chats.assert_not_awaited()
        self.adapter.users.return_value = [SimpleNamespace(id=3)]
        self.adapter.get_chats.side_effect = Forbidden('chat restricted')
        with self.assertRaisesRegex(ToolError, 'forbidden'):
            await self.open(3)
