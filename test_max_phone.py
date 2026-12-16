import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from max_mcp_server.config import Settings
from max_mcp_server.errors import NotFound
from max_mcp_server.server import make_policy
from max_mcp_server.tools.common import ToolDeps
from pymax.api.users.service import UserService
from pymax.protocol import InboundFrame, Opcode

from gateway import Gateway
from max_launcher import HubMaxAdapter, register_hub_tools


class PhoneGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_payload_cannot_reach_schema_validation_and_echo_phone(self):
        connector = AsyncMock()
        gateway = Gateway('test', {'max': connector})
        for arguments in ({'phone': 12025550123}, {'phone': '+12025550123', 'extra': True}):
            with self.assertRaisesRegex(ValueError, '^Expected a phone string$'):
                await gateway.call('max', 'max_search_by_phone', arguments)
        connector.call_tool.assert_not_awaited()


class PhoneLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.phone = '+12025550123'
        self.client = SimpleNamespace(search_by_phone=AsyncMock())
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        adapter._client_ready = AsyncMock(return_value=self.client)
        adapter._bucket = SimpleNamespace(acquire=AsyncMock())
        adapter.me = AsyncMock(return_value=SimpleNamespace(id=42))
        settings = Settings(read_only=True)
        self.server = MCPServer('test')
        register_hub_tools(self.server, ToolDeps(adapter, make_policy(settings), settings))

    async def lookup(self, phone):
        return await self.server.call_tool('max_search_by_phone', {'phone': phone})

    async def test_exact_lookup_exposes_public_user_and_hides_number(self):
        contact = {'id': 567, 'phone': int(self.phone), 'link': 'https://max.ru/example'}
        frame = InboundFrame(opcode=Opcode.CONTACT_INFO_BY_PHONE, payload={'contact': contact})
        app = SimpleNamespace(invoke=AsyncMock(return_value=frame), users={}, api=SimpleNamespace())
        app.api.users = UserService(app)
        self.client.search_by_phone = app.api.users.search_by_phone
        result = await self.lookup(self.phone)
        app.invoke.assert_awaited_once_with(Opcode.CONTACT_INFO_BY_PHONE, {'phone': self.phone})
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content['user']['id'], 567)
        self.assertNotIn(self.phone[1:], str(result))

    async def test_invalid_input_never_reaches_max(self):
        for phone in ('12025550123', '+0', '+1-202-555-0123', '+12025550123\n', '+' + '1' * 16):
            with self.subTest(phone=phone), self.assertRaisesRegex(ToolError, 'invalid_argument') as error:
                await self.lookup(phone)
            self.assertNotIn(phone, str(error.exception))
        self.client.search_by_phone.assert_not_awaited()

    async def test_missing_and_upstream_validation_hide_number(self):
        for exc, code in ((NotFound(self.phone), 'not_found'), (ValueError(self.phone), 'invalid_argument')):
            self.client.search_by_phone.side_effect = exc
            with self.assertRaisesRegex(ToolError, code) as error:
                await self.lookup(self.phone)
            self.assertNotIn(self.phone, str(error.exception))
