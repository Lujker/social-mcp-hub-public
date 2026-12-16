import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from reactions import Reactions, RunnerError, _reaction_response


class RequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'queue'
        self.s = Reactions(self.path)
        self.s.save_agent('helper', 'Helper', 'dsh', 'example', 'Use short answers.',
                          boundary_instructions='Books only.', allow_history=True, private_terms=['secret name'])
        self.s.rule('A', 'dm', 'helper', True, 'C')
        self.request = {'action': 'request_context'}

    async def test_one_bounded_read_and_only_counts_retained(self):
        messages = [{'role': 'participant', 'text': 'one earlier message'}]
        read = AsyncMock(return_value=messages)
        self.s.ingest('A', 'dm', 'C', '20', 'new', continuation=True)
        with patch('reactions.run_draft', new=AsyncMock(side_effect=[self.request, 'reply'])) as run:
            await self.s.once(read_context=read)
        first, second = run.await_args_list
        self.assertEqual(first.args, ('dsh', 'new'))
        self.assertTrue(first.kwargs['continuation'])
        self.assertNotIn('request_result', first.kwargs)
        self.assertEqual(second.kwargs['request_result'], {'status': 'available', 'messages': messages})
        self.assertEqual(read.await_count, 1)
        row = self.s.recent()[0]
        self.assertEqual((row['context_status'], row['context_count'], row['context_chars']),
                         ('available', 1, len(messages[0]['text'])))
        self.assertNotIn(messages[0]['text'].encode(), self.path.read_bytes())

    async def test_missing_oversize_and_private_history(self):
        examples = [OSError('private diagnostic'), [{'role': 'account', 'text': 'x' * 4001}],
                    [{'role': 'participant', 'text': 'secret name'}]]
        for number, result in enumerate(examples):
            self.s.ingest('A', 'dm', 'C', str(number), 'new')
            read = AsyncMock(side_effect=result if isinstance(result, Exception) else [result])
            with patch('reactions.run_draft', new=AsyncMock(side_effect=[self.request, self.request])) as run:
                await self.s.once(read_context=read)
            self.assertEqual(run.await_args.kwargs['request_result'], {'status': 'unavailable'})
            read.assert_awaited_once()
            self.assertEqual(self.s.recent()[0]['status'], 'failed')
            self.assertIsNone(self.s.recent()[0]['draft'])

    async def test_restart_after_reserved_request_cannot_repeat_action(self):
        self.s.ingest('A', 'dm', 'C', '20', 'new')
        job = self.s._claim()
        self.assertTrue(self.s._reserve_request(job, self.request))
        with self.s._db() as db:
            db.execute('UPDATE events SET lease_until=0')
        read = AsyncMock()
        with patch('reactions.run_draft', new=AsyncMock(return_value=None)) as run:
            await Reactions(self.path).once(read_context=read)
        self.assertEqual(run.await_count, 1)
        self.assertEqual(run.await_args.kwargs['request_result'], {'status': 'unavailable'})
        read.assert_not_awaited()

    async def test_simple_messages_use_no_history_and_private_reply_is_discarded(self):
        read = AsyncMock()
        drafts = ['answer'] * 25 + ['SECRET NAME']
        with patch('reactions.run_draft', new=AsyncMock(side_effect=drafts)) as run:
            for n in range(len(drafts)):
                self.s.ingest('A', 'dm', 'C', n, 'new')
                await self.s.once(read_context=read)
        self.assertEqual(run.await_count, len(drafts))
        self.assertTrue(all(call == run.await_args for call in run.await_args_list))
        self.assertNotIn('secret name', str(run.await_args))
        read.assert_not_awaited()
        self.assertEqual(self.s.recent()[0]['status'], 'skipped')
        self.assertIsNone(self.s.recent()[0]['draft'])

    async def test_history_disabled_in_profile(self):
        self.s.save_agent('helper', 'Helper', 'dsh', 'example', 'Short.', allow_history=False)
        self.s.ingest('A', 'dm', 'C', '20', 'new')
        read = AsyncMock()
        with patch('reactions.run_draft', new=AsyncMock(side_effect=[self.request, None])) as run:
            await self.s.once(read_context=read)
        read.assert_not_awaited()
        self.assertEqual(run.await_args.kwargs['request_result'], {'status': 'unavailable'})

    async def test_profile_revocation_during_read_discards_context(self):
        self.s.ingest('A', 'dm', 'C', '20', 'new')
        async def revoke(event):
            self.s.remove_agent('helper')
            return [{'role': 'account', 'text': 'older'}]
        with patch('reactions.run_draft', new=AsyncMock(return_value=self.request)) as run:
            await self.s.once(read_context=revoke)
        self.assertEqual(run.await_count, 1)
        self.assertEqual(self.s.recent()[0]['status'], 'cancelled')

    async def test_document_uses_one_request_without_disclosing_storage_path(self):
        scopes = [{'alias': 'books', 'path': 'private-folder', 'operations': ['create']}]
        request = dict(action='document', operation='create', alias='books', filename='notes.md', text='example')
        with patch.object(Path, 'home', return_value=self.path.parent):
            self.s.save_agent('helper', 'Helper', 'dsh', 'example', 'Books only.', document_scopes=scopes)
            self.s.ingest('A', 'dm', 'C', '20', 'new')
            with patch('reactions.run_draft', new=AsyncMock(side_effect=[request, self.request])) as run:
                await self.s.once()
            self.assertEqual(run.await_args.kwargs['request_result'],
                             {'status': 'available', 'document_result': 'created'})
            self.assertNotIn('private-folder', str(run.await_args))
            self.assertEqual(list(self.path.parent.rglob('notes.md'))[0].read_text(), 'example')
            self.assertEqual(self.s.recent()[0]['status'], 'failed')

    def test_request_has_no_target_arguments(self):
        self.assertEqual(_reaction_response('{"action":"request_context"}'), self.request)
        with self.assertRaises(RunnerError):
            _reaction_response('{"action":"request_context","chat_id":"C"}')
