"""Route two real stdio processes backed by separate synthetic Telegram profiles."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
from gateway import Connector, Gateway


class TelegramProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_is_visible_only_through_its_profile(self):
        launcher = Path(__file__).with_name('account_launcher.py')
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            package = home / '.local/share/telegram-mcp/telegram_mcp'
            package.mkdir(parents=True)
            (package / '__init__.py').touch()
            (package / 'runner.py').write_text("""import json, os
from pathlib import Path
from mcp.server.mcpserver import MCPServer

mcp = MCPServer('synthetic-telegram')

def main():
    profile = Path.cwd()
    assert os.environ['PYTHON_DOTENV_DISABLED'] == '1'
    assert 'TELEGRAM_SESSION_STRING_OTHER' not in os.environ
    assert os.environ['TELEGRAM_SESSION_STRING'] == profile.name
    assert Path(os.environ['TELEGRAM_ALIASES_FILE']) == profile / 'aliases.json'

    @mcp.tool()
    def get_messages() -> str:
        return Path(os.environ['TELEGRAM_EVENT_FEED_FILE']).read_text()

    mcp.run()
""")
            sessions = {}
            for name in ('telegram', 'telegram_second'):
                profile = home / name
                profile.mkdir()
                (profile / 'telegram.json').write_text(json.dumps({
                    'api_id': 123, 'api_hash': 'fixture', 'session': name}))
                (profile / 'incoming_feed.jsonl').write_text('')
                sessions[name] = Connector({'command': sys.executable, 'args': [str(launcher), str(profile)],
                                            'env': {'HOME': tmp, 'TELEGRAM_SESSION_STRING_OTHER': 'fixture'}})
            client = TestClient(TestServer(Gateway('token', sessions, journal_path=home / 'operations').app()))
            async with client:
                tasks = [asyncio.create_task(conn.run()) for conn in sessions.values()]
                try:
                    async with asyncio.timeout(12):
                        while not all(conn.status == 'connected' for conn in sessions.values()):
                            await asyncio.sleep(.05)
                    (home / 'telegram_second/incoming_feed.jsonl').write_text('only second received this reply')
                    for route, tool, expected in [
                            ('/mcp', 'telegram_second-get_messages', 'only second received this reply'),
                            ('/mcp/telegram', 'get_messages', ''),
                    ]:
                        response = await client.post(route, headers={'Authorization': 'Bearer token'},
                            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': tool}})
                        result = (await response.json())['result']
                        self.assertFalse(result.get('isError'))
                        self.assertEqual(''.join(i['text'] for i in result['content']), expected)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def test_only_exact_user_or_self_can_receive_private_text(self):
        from unittest.mock import AsyncMock
        from telethon.tl.types import PeerUser, User, ChatEmpty
        from account_launcher import send_private_text

        user = User(id=21)
        client = AsyncMock()
        for entity in (ChatEmpty(id=21), User(id=42)):
            client.get_entity.return_value = entity
            with self.assertRaises(ValueError):
                await send_private_text(client, lambda *_: True, 21, 'hello')
        client.get_entity.return_value = user
        with self.assertRaises(ValueError):
            await send_private_text(client, lambda *_: False, 21, 'hello')
        client.send_message.assert_not_awaited()
        result = await send_private_text(client, lambda *_: True, 21, 'hello')
        client.get_entity.assert_awaited_with(PeerUser(21))
        client.send_message.assert_awaited_once_with(user, 'hello', parse_mode=None)
        self.assertEqual(result, 'Message sent successfully.')
        client.get_me.return_value = user
        client.send_message.side_effect = TimeoutError()
        result = await send_private_text(client, lambda *_: True, 'me', 'hello')
        self.assertEqual(result, 'Delivery outcome unknown.')
        self.assertEqual(client.send_message.await_count, 2)
