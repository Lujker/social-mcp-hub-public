import os
import unittest
from unittest.mock import AsyncMock, patch

import vk_browser as vk


class VKSocialTests(unittest.IsolatedAsyncioTestCase):
    def test_cursor_baseline_pages_and_gap(self):
        rows = [{'id': str(i), 'text': 'fixture'} for i in (27, 31, 33)]
        self.assertEqual(vk._events([], '', 2)['cursor'], '0')
        self.assertEqual(vk._events(rows, '', 2)['cursor'], '33')
        page = vk._events(rows, '27', 1)
        self.assertEqual([x['id'] for x in page['events']], ['31'])
        self.assertEqual(vk._events(rows, page['cursor'], 1)['cursor'], '33')
        self.assertTrue(vk._events(rows, '25', 2)['gap'])
        with self.assertRaises(ValueError):
            vk._events(rows, '-1', 1)

    async def test_dispatch_is_gated_and_never_automatically_retried(self):
        page = self.enterContext(patch.object(vk, '_social_page', AsyncMock(return_value=([], '42'))))
        dispatch = self.enterContext(patch.object(vk, '_eval_bound', new_callable=AsyncMock))
        self.enterContext(patch.object(vk, '_rows', AsyncMock(return_value=[{'id': '4', 'text': 'old'}])))
        with patch.dict(os.environ, {'VK_SELF_SEND': '0'}):
            with self.assertRaises(ValueError):
                await vk._send_self(None, 'fixture')
        page.assert_not_awaited()
        with patch.dict(os.environ, {'VK_SELF_SEND': '1'}):
            dispatch.side_effect = [True, OSError('lost response')]
            self.assertEqual(await vk._send_self(None, 'fixture'), {'status': 'unknown', 'id': None})
            self.assertEqual(dispatch.await_count, 2)
            dispatch.side_effect = [True, False, True]
            self.assertEqual((await vk._send_self(None, 'fixture'))['draft_may_remain'], False)
            dispatch.side_effect = [False]
            with self.assertRaises(vk.BrowserUnavailable):
                await vk._send_self(None, 'fixture')
