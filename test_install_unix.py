import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == 'posix', 'Unix installer runs on POSIX hosts')
class InstallUnixTest(unittest.TestCase):
    def test_install_rerun_preserves_configuration_and_rejects_other_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / 'hub'
            (root / 'scripts').mkdir(parents=True)
            for name in ('install-unix.sh', 'init-linux.py', 'social-mcp-hub-bridge.mjs'):
                shutil.copy(Path(__file__).parent / 'scripts' / name, root / 'scripts')
            commands = home / 'bin'
            commands.mkdir()
            (commands / 'uv').write_text('#!/bin/sh\nmkdir -p .venv/bin\nln -sf "' + os.path.realpath(os.sys.executable) + '" .venv/bin/python\n')
            (commands / 'git').write_text('''#!/bin/sh
if [ "$1" = clone ]; then mkdir -p "$3"; exit; fi
if [ "$3" = checkout ]; then echo "$5" > "$2/revision"; exit; fi
if [ "$3" = rev-parse ]; then cat "$2/revision"; exit; fi
exit 1
''')
            # git -C PATH checkout --detach REVISION and git -C PATH rev-parse HEAD
            for path in commands.iterdir():
                path.chmod(0o755)
            env = {**os.environ, 'HOME': tmp, 'PATH': str(commands) + os.pathsep + os.environ['PATH']}
            run = lambda: subprocess.run(['sh', str(root / 'scripts/install-unix.sh')], env=env, capture_output=True, text=True)
            first = run()
            self.assertEqual(first.returncode, 0, first.stderr)
            config = home / '.config/social-mcp-hub'
            before = {p.name: p.read_bytes() for p in config.iterdir()}
            self.assertEqual(run().returncode, 0)
            self.assertEqual(before, {p.name: p.read_bytes() for p in config.iterdir()})
            bridge = home / '.local/bin/social-mcp-hub-bridge'
            self.assertEqual(bridge.read_bytes(), (root / 'scripts/social-mcp-hub-bridge.mjs').read_bytes())
            self.assertEqual(bridge.stat().st_mode & 0o777, 0o700)
            bridge.write_text('custom')
            self.assertIn('left unchanged', run().stderr)
            self.assertEqual(bridge.read_text(), 'custom')
            bridge.unlink()
            target = home / 'absent'
            bridge.symlink_to(target)
            self.assertEqual(run().returncode, 0)
            self.assertTrue(bridge.is_symlink())
            self.assertFalse(target.exists())
            (home / '.local/share/telegram-mcp/revision').write_text('other')
            self.assertNotEqual(run().returncode, 0)
            self.assertEqual(before, {p.name: p.read_bytes() for p in config.iterdir()})

    @unittest.skipUnless(shutil.which('node'), 'stdio bridge requires Node.js')
    def test_reader_refuses_incomplete_environment_even_with_a_general_key(self):
        bridge = Path(__file__).parent / 'scripts/social-mcp-hub-bridge.mjs'
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / '.config/social-mcp-hub'
            config.mkdir(parents=True)
            (config / 'hub-token').write_text('general')
            token = config / 'reader-token'
            token.write_text('reader')
            for env in ({}, {'SOCIAL_MCP_TOKEN_FILE':str(token)},
                        {'SOCIAL_MCP_URL':'http://127.0.0.1:18880/profiles/reader/mcp'},
                        {'SOCIAL_MCP_TOKEN_FILE':str(token), 'SOCIAL_MCP_URL':'http://127.0.0.1:18880/mcp'}):
                result = subprocess.run([shutil.which('node'), str(bridge), '--reader'], env={'HOME':tmp, **env},
                                        input='', capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn('--reader requires', result.stderr)

    def test_start_stops_panel_if_gateway_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            shutil.copy(Path(__file__).parent / 'scripts/start-unix.sh', root / 'scripts')
            python = root / '.venv/bin/python'
            python.parent.mkdir(parents=True)
            python.write_text('''#!/bin/sh
if [ "$1" = gateway.py ]; then sleep 1; exit 1; fi
trap 'echo stopped > panel-stopped; exit' TERM
while :; do sleep 0.1; done
''')
            python.chmod(0o755)
            result = subprocess.run(['sh', str(root / 'scripts/start-unix.sh')],
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((root / 'panel-stopped').read_text().strip(), 'stopped')


if __name__ == '__main__':
    unittest.main()
