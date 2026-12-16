import unittest
from unittest.mock import AsyncMock

from max_mcp_server.errors import NotFound, Unsupported

from max_launcher import HubMaxAdapter


class MaxLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_bot_in_nested_contact(self):
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        peer = {'id': 42, 'options': ['BOT'], 'link': 'https://max.ru/example'}
        adapter._call = AsyncMock(return_value={'user': {'contact': peer}})
        target = await adapter.resolve_link('https://max.ru/example')
        self.assertEqual((target.user.id, target.user.username, target.user.is_bot), (42, 'example', True))
        adapter._call.assert_awaited_once()

    async def test_unrecognized_link_shape_reports_limitation_without_payload(self):
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        adapter._call = AsyncMock(return_value={'contact': {'id': {'private': 'private'}}})
        with self.assertRaises(Unsupported) as raised:
            await adapter.resolve_link('https://max.ru/example')
        self.assertNotIn('private', str(raised.exception))
        self.assertIn('Адресат не подтверждён', str(raised.exception))
        adapter._call.assert_awaited_once()

    async def test_valid_contact_and_original_errors(self):
        adapter = HubMaxAdapter.__new__(HubMaxAdapter)
        adapter._call = AsyncMock(return_value={'contact': {'id': 42, 'options': ['BOT']}})
        target = await adapter.resolve_link('@example')
        self.assertEqual(target.user.id, 42)
        self.assertTrue(target.user.is_bot)
        adapter._call.side_effect = NotFound('MAX: объект не найден')
        with self.assertRaises(NotFound):
            await adapter.resolve_link('@missing')

    def test_pinned_launcher_preserves_existing_profile_and_arguments(self):
        import os
        from pathlib import Path
        from gateway import Connector

        root = Path(__file__).parent
        config = {'command': str(root / '.venv/bin/max-mcp'), 'args': ['--profile', 'test', 'serve']}
        connector = Connector(config)
        self.assertEqual(connector.config, config)
        python = '.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python'
        self.assertEqual(connector.launch_config['command'], str(root / python))
        self.assertEqual(connector.launch_config['args'], [str(root / 'max_launcher.py'), *config['args']])
