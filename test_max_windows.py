import os
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.name == 'nt', 'Windows MAX compatibility')
class MaxWindowsTests(unittest.TestCase):
    def test_store_lock_and_upload(self):
        from max_windows import install
        install()
        from max_mcp_server.errors import Forbidden, ProfileLocked
        from max_mcp_server.security.paths import read_upload
        from max_mcp_server.session.store import ProfileLock, SecureFileStore

        root = Path.home() / '.local/state/social-mcp-hub-panel'
        with tempfile.TemporaryDirectory(dir=root) as directory:
            state = Path(directory) / 'max'
            with ProfileLock(state):
                with self.assertRaises(ProfileLocked), ProfileLock(state):
                    pass
                store = SecureFileStore(state)
                store.write({'test': 'dummy'})
                self.assertEqual(store.read()['test'], 'dummy')
            with ProfileLock(state):
                pass
            file = state / 'file.txt'
            file.write_bytes(b'dummy')
            self.assertEqual(read_upload('file.txt', state, max_bytes=100).data, b'dummy')
            os.link(file, state / 'hardlink.txt')
            with self.assertRaises(Forbidden):
                read_upload('file.txt', state, max_bytes=100)
