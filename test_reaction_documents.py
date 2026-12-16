import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from reaction_documents import access_document, prepare_scopes
from reactions import Reactions


class DocumentPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        patched_home = patch.object(Path, 'home', return_value=home)
        patched_home.start()
        self.addCleanup(patched_home.stop)
        self.store = Reactions(home / 'queue.sqlite3')
        self.root = home / '.local/share/social-mcp-hub/documents'
        self.scope = dict(alias='Учебная', path='school', operations=['read', 'create', 'edit'])

    def test_owner_policy_persists_on_partial_update_and_invalidates_work(self):
        args = ('student', 'School', 'codex', 'test-model', 'Answer briefly')
        self.store.save_agent(*args, boundary_instructions='Only coursework', allow_history=True,
                              document_scopes=[self.scope], private_terms=['Example Inc'])
        self.store.rule('A', 'dm', 'student', True, '123')
        self.store.ingest('A', 'dm', '123', '1', 'event')
        self.store.save_agent(*args)
        job = self.store._claim()
        self.assertEqual(job['document_scopes'], [self.scope])
        self.assertEqual(job['private_terms'], ['Example Inc'])
        self.assertTrue(job['allow_history'])
        self.assertEqual(job['boundary_instructions'], 'Only coursework')
        self.store.save_agent(*args, document_scopes=[], allow_history=False)
        self.assertEqual(self.store.recent()[0]['status'], 'cancelled')
        for bad in [dict(allow_history='no'), dict(document_scopes=['foo']), dict(private_terms='secret')]:
            with self.assertRaises(ValueError):
                self.store.save_agent(*args, **bad)

    def test_document_grants_are_relative_and_enforced_per_action(self):
        scopes = prepare_scopes([self.scope])
        def access(op, filename, text=None):
            return access_document(scopes, op, 'Учебная', filename, text)
        self.assertEqual(access('create', 'тема.md', 'тезис'), 'created')
        with self.assertRaises(ValueError):
            access('create', 'тема.md', 'замена')
        self.assertEqual(access('read', 'тема.md'), 'тезис')
        self.assertEqual(access('edit', 'тема.md', 'новая тема'), 'edited')
        restricted = prepare_scopes([dict(self.scope, operations=['read'])])
        for op in ('create', 'edit'):
            with self.assertRaises(ValueError):
                access_document(restricted, op, 'Учебная', 'тема.md', 'replacement')
        with self.assertRaises(ValueError):
            access_document(restricted, 'read', 'Other', 'тема.md')
        for path in ('../school/тема.md', '/tmp/doc.txt', '.keys.txt', 'run.py', 'dir/../тема.md'):
            with self.assertRaises(ValueError):
                access('create', path, 'test')
        for folder in ('..', '/tmp', '.config', 'school/elsewhere'):
            with self.assertRaises(ValueError):
                prepare_scopes([dict(self.scope, path=folder)])

    def test_linked_files_folders_and_oversized_content_fail_closed(self):
        scopes = prepare_scopes([self.scope])
        outside = self.root.parent / 'owner.txt'
        outside.write_text('private')
        allowed = self.root / 'school'
        (allowed / 'link.txt').symlink_to(outside)
        os.link(outside, allowed / 'hard.txt')
        (allowed / 'sub').symlink_to(outside.parent, target_is_directory=True)
        for path in ['link.txt', 'hard.txt', 'sub/owner.txt']:
            for op in ('read', 'create', 'edit'):
                with self.assertRaises(ValueError):
                    access_document(scopes, op, 'Учебная', path, 'replacement')
        self.assertEqual(outside.read_text(), 'private')
        with self.assertRaises(ValueError):
            access_document(scopes, 'create', 'Учебная', 'large.txt', 'ж' * 8001)

    def test_external_directory_lists_metadata_and_independent_grants(self):
        import json
        folder = self.path_for_external_fixture()
        (folder / 'plan.md').write_text('Meeting')
        (folder / 'other.bin').write_bytes(b'other')
        (folder / 'inner').mkdir()
        (folder / 'inner/notes.txt').write_text('Notes')
        (folder / 'linked.txt').symlink_to(folder / 'plan.md')
        scope = dict(kind='directory', path=str(folder), alias='work', operations=['list'])
        def apply(ops, operation, filename, text=None):
            scopes = prepare_scopes([dict(scope, operations=ops)])
            return access_document(scopes, operation, 'work', filename, text)
        listed = json.loads(apply(['list'], 'list', '.'))
        self.assertEqual([r['name'] for r in listed['entries']], ['inner', 'plan.md'])
        self.assertTrue(all('modified_utc' in r for r in listed['entries']))
        self.assertEqual(json.loads(apply(['list'], 'list', 'inner'))['entries'][0]['name'], 'notes.txt')
        with self.assertRaises(ValueError):
            apply(['read'], 'list', '.')
        with self.assertRaises(ValueError):
            apply(['list'], 'read', 'plan.md')
        self.assertEqual(apply(['create'], 'create', 'new.md', 'starter'), 'created')
        os.chmod(folder / 'new.md', 0o640)
        self.assertEqual(apply(['edit'], 'edit', 'new.md', 'updated'), 'edited')
        self.assertEqual((folder / 'new.md').stat().st_mode & 0o777, 0o640)
        for path in ('/', '/dev', '/proc', '/mnt/c', str(folder / '..')):
            with self.assertRaises(ValueError):
                prepare_scopes([dict(scope, path=path)])
        linked = folder.parent / 'linked'
        linked.symlink_to(folder)
        with self.assertRaises(ValueError):
            prepare_scopes([dict(scope, path=str(linked / 'inner'))])

    def path_for_external_fixture(self):
        folder = self.root.parents[3] / 'external-docs'
        folder.mkdir()
        return folder

    def test_file_scope_does_not_expose_siblings_or_follow_replacement_links(self):
        import json
        folder = self.path_for_external_fixture()
        item, sibling = folder / 'plan.md', folder / 'sibling.md'
        item.write_text('Team')
        sibling.write_text('Sibling')
        scopes = prepare_scopes([dict(kind='file', path=str(item), alias='one', operations=['list', 'read', 'edit'])])
        self.assertEqual(access_document(scopes, 'read', 'one', '.'), 'Team')
        rows = json.loads(access_document(scopes, 'list', 'one', '.'))['entries']
        self.assertEqual([r['name'] for r in rows], ['plan.md'])
        for op in ('read', 'edit', 'list'):
            with self.assertRaises(ValueError):
                access_document(scopes, op, 'one', sibling.name, 'replacement')
        item.unlink()
        item.symlink_to(sibling)
        with self.assertRaises(ValueError):
            access_document(scopes, 'edit', 'one', '.', 'replacement')
        self.assertEqual(sibling.read_text(), 'Sibling')

    def test_external_edit_detects_concurrent_changes(self):
        item = self.path_for_external_fixture() / 'plan.txt'
        item.write_text('Team')
        scopes = prepare_scopes([dict(kind='file', path=str(item), alias='one', operations=['edit'])])
        def concurrent_update(_):
            item.write_text('Changed by another editor')
        with patch('reaction_documents.os.fsync', side_effect=concurrent_update):
            with self.assertRaises(ValueError):
                access_document(scopes, 'edit', 'one', '.', 'Replacement')
        self.assertEqual(item.read_text(), 'Changed by another editor')

    def test_ntfs_keeps_identity_and_restores_original_after_write_error(self):
        item = self.path_for_external_fixture() / 'plan.txt'
        item.write_text('long original')
        ident = item.stat().st_ino
        scopes = prepare_scopes([dict(kind='file', path=str(item), alias='one', operations=['edit'])])
        with patch('reaction_documents._windows_volume', return_value=True):
            with patch('reaction_documents.os.fsync', side_effect=[OSError(), None]):
                with self.assertRaises(ValueError):
                    access_document(scopes, 'edit', 'one', '.', 'bad')
            self.assertEqual(item.read_text(), 'long original')
            self.assertEqual(access_document(scopes, 'edit', 'one', '.', 'short'), 'edited')
        self.assertEqual(item.read_text(), 'short')
        self.assertEqual(item.stat().st_ino, ident)
