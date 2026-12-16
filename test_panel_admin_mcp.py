import unittest
from unittest.mock import AsyncMock, patch

import panel_admin_mcp as admin


class PanelAdminTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_tools_and_restricted_operations(self):
        names = {tool.name for tool in await admin.mcp.list_tools()}
        self.assertIn('start_test_survey', names)
        with patch.object(admin, 'request', new_callable=AsyncMock, return_value={}) as request:
            await admin.manage_task('pause', {'op': 'run', 'id': 'example'})
            request.assert_awaited_once_with('tasks', {'op': 'pause', 'id': 'example'})
            with self.assertRaises(Exception):
                await admin.mcp.call_tool('panel_read', {'section': 'http://example.invalid/'})
            self.assertEqual(request.await_count, 1)
