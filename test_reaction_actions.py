import unittest
from unittest.mock import patch

from reaction_actions import document_request, private_output_reason


class ExternalPolicyTests(unittest.TestCase):
    def test_literal_private_identifiers(self):
        with patch('socket.gethostname', return_value='owner-computer'):
            for value in ('Пример 192.0.2.18.', '[2001:db8::8]', 'owner-computer', '/home/test',
                          'адрес name@example.org', '+7 (999) 555-55-55', 'КОМ\u200bПАНИЯ', r'C:\Users\Me'):
                with self.subTest(value=value):
                    self.assertTrue(private_output_reason(value, ['компания']))
            self.assertFalse(private_output_reason('Встреча в 15:30. Смета готова.', []))

    def test_only_known_document_operations(self):
        base = dict(action='document', alias='team', filename='plan.md', operation='read')
        self.assertEqual(document_request(base), base)
        for changes in (dict(operation='remove'), dict(text='hello'), dict(operation='edit'), dict(path='/tmp')):
            with self.assertRaises(ValueError):
                document_request(base | changes)


class DocumentReactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_can_create_only_allowed_documents_without_disclosing_secrets(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from reactions import Reactions

        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            store = Reactions(Path(tmp) / 'queue.sqlite3')
            store.save_agent('team', 'Team', 'codex', 'test', 'Help the group',
                             boundary_instructions='Team documents only', private_terms=['private company'],
                             document_scopes=[dict(alias='team', path='group-files', operations=['create'])])
            store.rule('A', 'mention', 'team', True, 'C', action='reply')
            folder = Path(tmp) / '.local/share/social-mcp-hub/documents/group-files'
            request = dict(action='document', operation='create', alias='team', filename='plan.md', text='Meeting')
            for n, (action, outcome) in enumerate([(request, 'available'),
                    (dict(request, operation='edit'), 'unavailable'),
                    (dict(request, filename='restricted.md', text='Private Company'), 'unavailable')]):
                store.ingest('A', 'mention', 'C', str(n), 'Team request')
                deliver = AsyncMock()
                with patch('reactions.run_draft', new=AsyncMock(side_effect=[action, 'Private Company'])) as run:
                    await store.once(deliver=deliver)
                first, second = run.await_args_list
                self.assertEqual(second.kwargs['request_result']['status'], outcome)
                self.assertNotIn('private company', repr(first))
                self.assertNotIn('group-files', repr(first))
                deliver.assert_not_awaited()
                self.assertEqual(store.recent()[0]['status'], 'skipped')
            self.assertEqual((folder / 'plan.md').read_text(), 'Meeting')
            self.assertFalse((folder / 'restricted.md').exists())
