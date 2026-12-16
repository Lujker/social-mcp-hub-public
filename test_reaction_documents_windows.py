import json
import os
import tempfile
import unittest
import subprocess
from contextlib import ExitStack
from pathlib import Path

from reaction_documents import access_document, prepare_scopes


@unittest.skipUnless(os.name == 'nt', 'native Windows only')
class WindowsWorkspaceTests(unittest.TestCase):
    def test_documents_and_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'docs'
            folder.mkdir()
            source = folder / 'source.txt'
            source.write_text('hello', encoding='utf-8')
            scopes = prepare_scopes([dict(alias='docs', kind='directory', path=str(folder),
                                          operations=['list', 'read', 'create', 'edit'])])
            self.assertEqual(access_document(scopes, 'read', 'docs', 'source.txt'), 'hello')
            self.assertEqual(access_document(scopes, 'edit', 'docs', 'source.txt', 'new'), 'edited')
            self.assertEqual(access_document(scopes, 'create', 'docs', 'other.md', 'text'), 'created')
            self.assertEqual(source.read_text(), 'new')
            self.assertEqual(len(json.loads(access_document(scopes, 'list', 'docs', '.'))['entries']), 2)
            os.link(source, folder / 'link.txt')
            with self.assertRaises(ValueError):
                access_document(scopes, 'read', 'docs', 'link.txt')
            with self.assertRaises(ValueError):
                access_document(scopes, 'read', 'docs', '../source.txt')

    def test_junction_and_ancestor_replacement_are_rejected(self):
        from reaction_documents_windows import _parents
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder, outside = base / 'docs', base / 'outside'
            folder.mkdir()
            outside.mkdir()
            (outside / 'secret.txt').write_text('secret')
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(folder / 'junction'), str(outside)],
                           check=True, capture_output=True)
            scopes = prepare_scopes([dict(alias='docs', kind='directory', path=str(folder), operations=['read'])])
            with self.assertRaises(ValueError):
                access_document(scopes, 'read', 'docs', 'junction/secret.txt')
            with ExitStack() as stack:
                _parents(stack, folder)
                with self.assertRaises(OSError):
                    folder.rename(base / 'renamed')
