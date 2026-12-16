import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent, ListToolsResult, Tool

from gateway import Gateway
from max_ids import MAX_SAFE, structured_ids, upstream_ids


class MaxIDs(unittest.IsolatedAsyncioTestCase):
    def test_exact_dialog_user_id(self):
        user_id = MAX_SAFE + 2
        self.assertEqual(upstream_ids({'user_id': str(user_id)}), {'user_id': user_id})
        with self.assertRaises(ValueError):
            upstream_ids({'user_id': user_id})

    def test_numeric_boundaries(self):
        for sign in (-1, 1):
            safe = sign * MAX_SAFE
            big = sign * (MAX_SAFE + 1)
            raw = {'id': safe, 'replies': [{'reply_to': big}], 'missing': [safe, big], 'size': big}
            self.assertEqual(structured_ids(raw),
                {'id': safe, 'replies': [{'reply_to': str(big)}], 'missing': [safe, str(big)], 'size': big})
            self.assertEqual(upstream_ids({'message_ids': [safe, str(big)], 'reply_to': None, 'folder_id': '01'}),
                             {'message_ids': [safe, big], 'reply_to': None, 'folder_id': '01'})
            with self.assertRaises(ValueError):
                upstream_ids({'message_ids': [big]})

    async def test_exact_id_roundtrip_across_http_routes(self):
        message_id = MAX_SAFE + 2
        original = {'messages': [{'id': message_id, 'text': f'Message {message_id}'}]}
        text = json.dumps(original)
        fields = {'message_ids': {'type': 'array', 'minItems': 1, 'items': {'type': 'integer'}},
                  'reply_to': {'anyOf': [{'type': 'integer'}, {'type': 'null'}], 'default': None}}
        tool = Tool(name='max_get_messages', inputSchema={'properties': fields, 'type': 'object'})
        session = SimpleNamespace(tool_names={tool.name},
            list_tools=AsyncMock(return_value=ListToolsResult(tools=[tool])),
            call_tool=AsyncMock(return_value=CallToolResult(content=[TextContent(type='text', text=text),
                                TextContent(type='text', text='extra')], structuredContent=original)))
        with tempfile.TemporaryDirectory() as d:
            gateway = Gateway('test', {'max': session}, journal_path=Path(d)/'journal')
            async with TestClient(TestServer(gateway.app())) as client:
                async def rpc(path, method, params):
                    response = await client.post(path, headers={'Authorization': 'Bearer test'},
                        json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
                    return await response.json()

                for path, prefix in [('/mcp', 'max-'), ('/mcp/max', '')]:
                    listed = (await rpc(path, 'tools/list', {}))['result']['tools'][0]
                    self.assertEqual(listed['name'], prefix+tool.name)
                    props = listed['inputSchema']['properties']
                    self.assertEqual(props['message_ids']['minItems'], 1)
                    self.assertEqual(props['message_ids']['items']['anyOf'][1]['type'], 'string')
                    self.assertIn({'type': 'null'}, props['reply_to']['anyOf'])
                    params = {'name': listed['name'], 'arguments': {'message_ids': [str(message_id)]}}
                    reply = (await rpc(path, 'tools/call', params))['result']
                    session.call_tool.assert_awaited_with(tool.name, {'message_ids': [message_id]})
                    self.assertEqual(reply['structuredContent']['messages'][0]['id'], str(message_id))
                    self.assertEqual(json.loads(reply['content'][0]['text']), reply['structuredContent'])
                    self.assertEqual(reply['structuredContent']['messages'][0]['text'], f'Message {message_id}')
                    self.assertEqual(reply['content'][1]['text'], 'extra')
                    count = session.call_tool.await_count
                    params['arguments']['message_ids'] = [int(float(message_id))]
                    self.assertEqual((await rpc(path, 'tools/call', params))['error']['code'], -32602)
                    self.assertEqual(session.call_tool.await_count, count)
