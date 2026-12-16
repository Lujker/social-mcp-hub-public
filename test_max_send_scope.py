import os
import unittest
from unittest.mock import AsyncMock, patch

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from max_mcp_server.config import Settings
from max_mcp_server.security.policy import Policy
from max_mcp_server.tools.common import ToolDeps

from max_launcher import register_hub_tools


class SendScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_message_tools_gain_access_and_deny_still_applies(self):
        adapter = AsyncMock()
        from max_mcp_server.errors import NotFound
        adapter.send.side_effect = NotFound('fixture')
        policy = Policy(read_only=False, write_allow=frozenset({0}), deny=frozenset({2}))
        deps = ToolDeps(adapter, policy, Settings(read_only=False))
        server = MCPServer('fixture')
        with patch.dict(os.environ, SOCIAL_HUB_MAX_SEND_CHATS='*'):
            register_hub_tools(server, deps)
        for name, args in [('max_send_message', dict(chat_id=2, text='test')),
                           ('max_create_group', dict(title='fixture', user_ids=[3])),
                           ('max_delete_messages', dict(chat_id=1, message_ids=[3]))]:
            with self.assertRaisesRegex(ToolError, 'forbidden'):
                await server.call_tool(name, args)
        adapter.send.assert_not_awaited()
        with self.assertRaisesRegex(ToolError, 'not_found'):
            await server.call_tool('max_send_message', dict(chat_id=1, text='test'))
        adapter.send.assert_awaited_once()

    async def test_text_only_registers_text_and_enforces_multiple_explicit_chats(self):
        adapter = AsyncMock()
        from max_mcp_server.errors import NotFound
        adapter.send.side_effect = NotFound('fixture')
        deps = ToolDeps(adapter, Policy(read_only=False, write_allow=frozenset({17, 18})), Settings(read_only=False))
        server = MCPServer('pilot')
        with patch.dict(os.environ, SOCIAL_HUB_MAX_TEXT_ONLY='1'):
            names = register_hub_tools(server, deps)
        self.assertIn('max_send_message', names)
        self.assertNotIn('max_send_file_verified', names)
        self.assertNotIn('max_forward_messages', names)
        with self.assertRaisesRegex(ToolError, 'forbidden'):
            await server.call_tool('max_send_message', dict(chat_id=19, text='test'))
        adapter.send.assert_not_awaited()
        for chat in [17, 18]:
            with self.assertRaisesRegex(ToolError, 'not_found'):
                await server.call_tool('max_send_message', dict(chat_id=chat, text='test'))
        self.assertEqual(adapter.send.await_count, 2)
