import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from continuation import is_published_reply, remember_reply
from reactions import Reactions


class ThreadTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_identity_is_scoped_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'r'
            store = Reactions(path)
            store.rule('a', 'mention', 'dsh', True, '-20', action='reply')
            store.ingest('a', 'mention', '-20', '1', 'hello')
            async def send(event, text):
                remember_reply(path, event['operation_id'], '42')
                return 'sent', event['operation_id']
            await store.once(AsyncMock(return_value='answer'), send)
            self.assertTrue(is_published_reply(path, 'a', '-20', 42))
            self.assertFalse(is_published_reply(path, 'b', '-20', 42))
            self.assertFalse(is_published_reply(path, 'a', '-21', 42))

    async def test_dm_burst_processed_once_at_last_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Reactions(Path(tmp) / 'r')
            store.rule('a', 'dm', 'dsh', True, '20', action='reply')
            for n in (1, 2):
                store.ingest('a', 'dm', '20', n, f'part{n}')
            self.assertIsNone(store._claim(dm_window=3))
            with store._db() as db:
                db.execute("UPDATE events SET created='2025-01-01T10:00:00+00:00'")
            run = AsyncMock(return_value='answer')
            send = AsyncMock(return_value=('sent', None))
            await store.once(run, send, dm_window=3)
            run.assert_awaited_once_with('dsh', 'part1\npart2')
            self.assertEqual(send.await_args.args[0]['message_id'], '2')
            self.assertEqual([x['status'] for x in store.recent()], ['sent','merged'])
            self.assertFalse(store.ingest('a','dm','20','1','repeat'))
