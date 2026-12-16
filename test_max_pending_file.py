import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from max_mcp_server.config import Settings
from max_mcp_server.errors import NotFound
from max_mcp_server.security.policy import Policy
from max_mcp_server.tools.common import ToolDeps

from max_pending_file import register_file_approval


class FileApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_approved_bytes_and_name_reach_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'uploads'
            directory.mkdir()
            path = directory / 'image.png'
            path.write_bytes(b'fixture')
            adapter = AsyncMock()
            adapter.send.side_effect = NotFound('mock adapter')
            deps = ToolDeps(adapter, Policy(read_only=False, write_allow=frozenset({1})),
                            Settings(upload_dir=directory, upload_max_bytes=9))
            server = MCPServer('fixture')
            register_file_approval(server, deps)
            args = dict(chat_id=1, path=path.name)
            with self.assertRaisesRegex(ToolError, 'forbidden'):
                await server.call_tool('max_upload_fingerprint', dict(args, chat_id=2))
            stamp = (await server.call_tool('max_upload_fingerprint', args)).structured_content
            self.assertEqual(stamp.pop('size'), 7)
            checked = {**args, **stamp}
            path.write_bytes(b'changed')
            with self.assertRaisesRegex(ToolError, 'изменился'):
                await server.call_tool('max_send_file_verified', checked)
            path.write_bytes(b'fixture')
            with self.assertRaisesRegex(ToolError, 'изменился'):
                await server.call_tool('max_send_file_verified', dict(checked, filename='other.png'))
            adapter.send.assert_not_awaited()
            with self.assertRaisesRegex(ToolError, 'mock adapter'):
                await server.call_tool('max_send_file_verified', checked)
            adapter.send.assert_awaited_once()
            self.assertEqual(adapter.send.await_args.kwargs['files'][0].data, b'fixture')
            path.unlink()
            outside = Path(tmp) / 'outside'
            outside.write_bytes(b'private')
            for link in (os.link, os.symlink):
                link(outside, path)
                with self.assertRaisesRegex(ToolError, 'forbidden'):
                    await server.call_tool('max_upload_fingerprint', args)
                path.unlink()
            path.write_bytes(b'oversize!!')
            with self.assertRaisesRegex(ToolError, 'лимит'):
                await server.call_tool('max_upload_fingerprint', args)
