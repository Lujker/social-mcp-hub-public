import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

from reactions import Reactions


class ReplyQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'queue.sqlite3'

    async def test_old_rules_and_events_migrate_as_draft(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''
                CREATE TABLE rules (account TEXT,kind TEXT,chat_id TEXT,runner TEXT,enabled INTEGER,
                    PRIMARY KEY(account,kind,chat_id));
                CREATE TABLE events (id INTEGER PRIMARY KEY,account TEXT,kind TEXT,chat_id TEXT,message_id TEXT,
                    selector TEXT,runner TEXT,status TEXT,created TEXT,text TEXT,draft TEXT,error TEXT,
                    lease_until REAL,token TEXT,UNIQUE(account,chat_id,message_id));
                INSERT INTO rules VALUES ('A','dm','1','dsh',1);
                INSERT INTO events (account,kind,chat_id,message_id,runner,status,text)
                    VALUES ('A','dm','1','2','dsh','queued','old');
            ''')
        stores = await asyncio.gather(*(asyncio.to_thread(Reactions, self.path) for _ in range(3)))
        s = stores[0]
        self.assertEqual(s.rules()[0]['action'], 'draft')
        deliver = AsyncMock()
        await s.once(AsyncMock(return_value='reply'), deliver)
        self.assertEqual(s.recent()[0]['status'], 'done')
        deliver.assert_not_awaited()

    async def test_route_is_pinned_and_immediate_owner_decision_wins(self):
        s = Reactions(self.path)
        s.rule('A', 'mention', 'codex', True, '-20', action='reply')
        s.ingest('A', 'mention', -20, 42, 'message')
        async def deliver(event, text):
            op = event['operation_id']
            self.assertEqual({k:v for k,v in event.items() if k not in ('operation_id','source_text')},
                             dict(account='A', kind='mention', chat_id='-20', message_id='42', id=1, require_confirmation=True))
            self.assertEqual(text, 'response')
            self.assertEqual(Reactions(self.path).recent()[0]['operation_id'], op)
            s.decide(op, 'sent')
            return 'pending', op
        await s.once(AsyncMock(return_value='response'), deliver)
        row = s.recent()[0]
        self.assertEqual(row['status'], 'sent')
        self.assertFalse(s.ingest('A','mention', -20, 42, 'duplicate'))
        self.assertFalse(await s.once())

    async def test_crash_after_dispatch_does_not_replay(self):
        s = Reactions(self.path)
        s.rule('A','dm','dsh',True, action='reply')
        s.ingest('A','dm','1','1','hi')
        with self.assertRaises(asyncio.CancelledError):
            await s.once(AsyncMock(return_value='reply'), AsyncMock(side_effect=asyncio.CancelledError()))
        self.assertEqual(s.recent()[0]['status'], 'unknown')
        self.assertFalse(await Reactions(self.path).once())

    async def test_skip_and_disable_prevent_delivery(self):
        s = Reactions(self.path)
        s.rule('A', 'dm', 'dsh', True, action='reply')
        s.ingest('A', 'dm', '1', '1', 'hi')
        deliver = AsyncMock()
        await s.once(AsyncMock(return_value=None), deliver)
        self.assertEqual(s.recent()[0]['status'], 'skipped')
        s.ingest('A', 'dm', '1', '2', 'hi again')
        async def disable(*args):
            s.rule('A', 'dm', 'dsh', False, action='reply')
            return 'ignored'
        await s.once(disable, deliver)
        self.assertEqual(s.recent()[0]['status'], 'cancelled')
        deliver.assert_not_awaited()
