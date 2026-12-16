import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import vk_browser as vk


class VKBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        profile = vk.BrowserProfile('test', 'https://example.test', 'fixture', self.directory)
        self.enterContext(patch.object(vk, 'EDGE', profile))
        self.launch = self.enterContext(patch.object(profile, 'launch', new_callable=AsyncMock))
        self.marker = self.directory / vk.MARKER
        self.browser = self.enterContext(patch.object(vk, '_browser', new_callable=AsyncMock))
        self.browser.return_value = ['agent-browser']
        self.identity = {'user_id': '42', 'profile_url': 'https://vk.ru/owner'}
        self.identity_wait = self.enterContext(patch.object(vk, '_wait_identity', new_callable=AsyncMock))
        self.identity_wait.return_value = self.identity
        self.enterContext(patch.object(vk, '_tab', new_callable=AsyncMock))
        await vk.login(self.directory)

    async def test_saved_numeric_owner_survives_reload_and_alias_change(self):
        if os.name != 'nt':
            self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.marker.read_text()), {'user_id': '42', 'profile': vk.PROFILE})
        with patch.object(vk, '_fresh_feed', new_callable=AsyncMock) as fresh:
            self.identity_wait.return_value = {**self.identity, 'profile_url': 'https://vk.ru/newalias'}
            self.assertEqual((await vk.get_me(self.directory))['user_id'], '42')
            fresh.assert_awaited_once()
            self.identity_wait.return_value = {**self.identity, 'user_id': '43'}
            with self.assertRaises(vk.BrowserUnavailable):
                await vk.get_me(self.directory)

    async def test_manual_logout_requires_explicit_signed_out_state(self):
        with patch.object(vk, '_fresh_feed', new_callable=AsyncMock), \
             patch.object(vk, '_identity', new_callable=AsyncMock) as identity, \
             patch.object(vk, '_command', new_callable=AsyncMock) as cmd:
            identity.return_value = self.identity
            with self.assertRaises(vk.BrowserUnavailable):
                await vk.revoke(self.directory)
            self.assertNotIn('revoked', json.loads(self.marker.read_text()))
            cmd.assert_not_awaited()
            identity.return_value = None
            cmd.return_value = {'result': True}
            await vk.revoke(self.directory)
            self.assertTrue(json.loads(self.marker.read_text())['revoked'])
            self.browser.reset_mock()
            await vk.revoke(self.directory)
            with self.assertRaises(vk.BrowserUnavailable):
                await vk.get_me(self.directory)
            self.browser.assert_not_awaited()

    async def test_refreshes_only_dedicated_check_tab(self):
        with patch.object(vk, '_command', new_callable=AsyncMock) as cmd:
            cmd.return_value = {'tabs': [{'active': True, 'type': 'page', 'url': 'https://vk.ru/im'}]}
            await vk._fresh_feed(['cli'])
            cmd.assert_awaited_with(['cli'], 'tab', 'new', '--label', 'social-hub-check', vk.FEED)
            cmd.return_value = {'tabs': [{'label': 'social-hub-check', 'url': vk.FEED}]}
            await vk._fresh_feed(['cli'])
            cmd.assert_awaited_with(['cli'], 'reload')

    async def test_idle_waits_for_active_operation_and_keeps_manual_mode(self):
        import asyncio
        import os
        import time

        profile = vk.EDGE
        self.launch.return_value = {'window': True}
        await profile.set_window(True)
        self.assertTrue(profile.window.exists())
        await profile.close_idle(0)
        self.launch.assert_awaited_with('StopHidden')
        self.assertTrue(profile.window.exists())
        await profile.set_window(False)
        self.assertFalse(profile.window.exists())
        async with profile.lock():
            expired = time.time() - 150
            os.utime(profile.activity, (expired, expired))
            reaper = asyncio.create_task(profile.close_idle())
            await asyncio.sleep(.02)
            self.assertFalse(reaper.done())
        await reaper
        self.launch.assert_awaited_with('Background')
        self.assertTrue(profile.activity.exists())
