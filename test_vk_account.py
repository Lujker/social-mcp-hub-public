import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import vk_account as vk


class VKTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / 'vk.json'
        self.url = 'https://localhost/vk/callback'
        self.authorization, self.flow = vk.begin_login('123', self.url)
        self.callback = self.url + '?' + urlencode(dict(state=self.flow['state'], device_id='dev', code='code'))
        self.calls = []
        self.failure = None
        self.user_id = '42'
        self.refresh_user_id = '42'
        self.patch = patch.object(vk, '_post', side_effect=self.request)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def request(self, method, params, form):
        self.calls.append((method, params, form))
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure
        if method == 'auth':
            refresh = params['grant_type'] == 'refresh_token'
            return dict(access_token='new' if refresh else 'first', refresh_token='rotated' if refresh else 'refresh',
                        expires_in=3600, user_id=self.refresh_user_id if refresh else '42', state=params['state'])
        if method == 'logout':
            return {'response': 1}
        return {'user': {'user_id': self.user_id, 'first_name': 'VK', 'email': 'hidden@example.invalid'}}

    async def test_login_then_reload_refresh_and_logout(self):
        query = parse_qs(urlsplit(self.authorization).query)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.flow['code_verifier'].encode()).digest()).decode().rstrip('=')
        self.assertEqual(query['code_challenge'], [challenge])
        self.assertNotIn(self.flow['code_verifier'], self.authorization)
        await vk.finish_login(self.directory, self.flow, self.callback)
        if os.name != 'nt':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((await vk.get_me(self.directory)), {'user_id': '42', 'first_name': 'VK'})
        session = json.loads(self.path.read_text())
        self.assertNotIn('code_verifier', session)
        session['expires_at'] = 1
        self.path.write_text(json.dumps(session))
        await vk.get_me(self.directory)
        self.assertEqual(json.loads(self.path.read_text())['refresh_token'], 'rotated')
        self.assertEqual(self.calls[-2][2], {'refresh_token': 'refresh'})
        self.failure = vk.VKError('invalid_token')
        await vk.revoke(self.directory)
        self.assertEqual([x[0] for x in self.calls[-3:]], ['logout', 'auth', 'logout'])
        self.assertEqual(json.loads(self.path.read_text()), {'revoked': True})
        calls = len(self.calls)
        await vk.revoke(self.directory)
        self.assertEqual(len(self.calls), calls)

    async def test_callback_identity_and_rotation_bound_to_profile(self):
        for callback in (self.callback.replace('localhost', 'example.com'), self.callback + '&state=another',
                         self.callback.replace(self.flow['state'], 'wrong')):
            with self.assertRaises(ValueError):
                await vk.finish_login(self.directory, self.flow, callback)
        self.assertFalse(self.calls)
        self.user_id = '43'
        with self.assertRaises(vk.VKError):
            await vk.finish_login(self.directory, self.flow, self.callback)
        self.assertFalse(self.path.exists())
        self.user_id = '42'
        await vk.finish_login(self.directory, self.flow, self.callback)
        self.refresh_user_id = '43'
        self.failure = vk.VKError('invalid_token')
        with self.assertRaises(vk.VKError):
            await vk.get_me(self.directory)
        self.assertEqual(json.loads(self.path.read_text())['access_token'], 'first')

    async def test_response_state_rejected_before_profile(self):
        with patch.object(vk, '_post', new=AsyncMock(return_value={'state': 'wrong'})) as post:
            with self.assertRaises(vk.VKError):
                await vk.finish_login(self.directory, self.flow, self.callback)
            self.assertEqual(post.await_count, 1)
        self.assertFalse(self.path.exists())
