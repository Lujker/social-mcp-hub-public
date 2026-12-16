import json
import tempfile
import unittest
from pathlib import Path

from account_files import read_account_json


class AccountFileTests(unittest.TestCase):
    def test_reads_json_and_rejects_linked_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / 'profile'
            profile.mkdir()
            target = root / 'target.json'
            target.write_text(json.dumps({'provider': 'telegram'}), encoding='utf-8')
            account = profile / 'account.json'
            account.write_bytes(target.read_bytes())
            self.assertEqual(read_account_json(profile, account.name), {'provider': 'telegram'})
            account.unlink()
            try:
                account.symlink_to(target)
            except OSError:
                self.skipTest('Creating symlinks is not permitted')
            with self.assertRaises(ValueError):
                read_account_json(profile, account.name)
