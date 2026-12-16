import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import reactions
from reactions import Reactions, RunnerError


class SandboxTests(unittest.TestCase):
    def test_windows_rejects_even_when_bwrap_is_on_path(self):
        with patch.object(reactions.os, 'name', 'nt'), patch.object(reactions.shutil, 'which', return_value='bwrap'):
            with self.assertRaisesRegex(RunnerError, 'Windows'):
                reactions._sandbox()


class WindowsRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_routing_has_no_cli(self):
        import reaction_openai
        import win_dsh_runner
        for name, module, method in [('codex', reaction_openai, 'run_codex'),
                                     ('dsh', win_dsh_runner, 'run_dsh')]:
            run = AsyncMock(return_value='{"action":"skip"}')
            with patch.object(reactions.os, 'name', 'nt'), patch.object(module, method, run), \
                 patch.object(reactions, '_sandbox', side_effect=AssertionError('unexpected CLI')):
                result = await reactions.run_profile(name, 'model', 'boundary', '', {'message': 'test'}, '/work')
            self.assertEqual(result, '{"action":"skip"}')
            run.assert_awaited_once_with('model', 'boundary', {'message': 'test'})


class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'private/queue.db'
        self.store = Reactions(self.path)

    async def test_opt_in_routing_and_persistent_dedup(self):
        s = self.store
        self.assertFalse(s.ingest('A', 'dm', 'chat', '1', 'text'))
        s.rule('A', 'dm', 'dsh', True)
        s.rule('A', 'dm', 'codex', True, 'chat')
        self.assertTrue(s.ingest('A', 'dm', 'chat', '1', 'text'))
        self.assertFalse(s.ingest('B', 'dm', 'chat', '1', 'private'))
        self.assertFalse(s.ingest('A', 'mention', 'chat', '1', 'private'))
        self.assertFalse(Reactions(self.path).ingest('A', 'dm', 'chat', '1', 'duplicate'))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        calls = []

        async def run(runner, text):
            calls.append((runner, text))
            await asyncio.sleep(.02)
            return 'draft'

        workers = [s.once(run), Reactions(self.path).once(run)]
        self.assertEqual(sorted(await asyncio.gather(*workers)), [False, True])
        self.assertEqual(calls, [('codex', 'text')])
        self.assertEqual(s.recent()[0]['draft'], 'draft')
        with s._db() as db:
            self.assertIsNone(db.execute('SELECT text FROM events').fetchone()[0])

    async def test_disable_and_restart_after_expired_claim(self):
        s = self.store
        s.rule('A', 'dm', 'dsh', True)
        s.ingest('A', 'dm', 1, 1, 'hi')
        s._claim()
        self.assertIsNone(Reactions(self.path)._claim())
        with s._db() as db:
            db.execute('UPDATE events SET lease_until=0')
        async def disable(runner, text):
            s.rule('A', 'dm', 'dsh', False, '1')
            return 'stale'
        self.assertTrue(await Reactions(self.path).once(disable))
        self.assertEqual(s.recent()[0]['status'], 'cancelled')
        self.assertIsNone(s.recent()[0]['draft'])
        self.assertFalse(s.matches('A', 'dm', '1'))
        self.assertTrue(s.matches('A', 'dm', '2'))

    async def test_runner_errors_redact_private_values(self):
        async def error(*args):
            raise OSError('private diagnostic')
        self.store.rule('A', 'dm', 'dsh', True)
        self.store.ingest('A', 'dm', 1, 1, 'private text')
        await self.store.once(error)
        row = self.store.recent()[0]
        self.assertEqual(row['status'], 'failed')
        self.assertNotIn('private', str(row))


@unittest.skipUnless(os.environ.get('REACTION_CLI_TEST') == '1', 'explicit local CLI policy check')
class RunnerPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_runner_wire_policy(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        captured = {}
        async def capture(request):
            if request.method == 'POST':
                body = await request.json()
                if 'fixture-p9' in json.dumps(body):
                    captured[request.path] = body
                return web.json_response({'error': 'synthetic'}, status=400)
            return web.json_response({})

        app = web.Application()
        app.router.add_route('*', '/{path:.*}', capture)
        async with TestServer(app) as server:
            url = str(server.make_url('/')).rstrip('/')
            original = reactions._run
            async def local_only(args, data, timeout=100, pass_fds=()):
                args = list(args)
                if '/opt/dsh/lib/bin.js' in args or 'exec' in args:
                    self.assertEqual(args[args.index('--chdir') + 1], '/work/Reference')
                if '/opt/dsh/lib/bin.js' in args:
                    where = args.index('/bin/node', args.index('DSH_TELEMETRY_MODE'))
                    args[where:where] = ['--setenv', 'DEEPSEEK_BASE_URL', url]
                if 'exec' in args:
                    for i, arg in enumerate(args):
                        args[i] = arg.replace('https://api.openai.com/v1', url)
                    args[-1:-1] = ['-c', f'chatgpt_base_url="{url}"']
                return await original(args, data, 15, pass_fds)

            codex = shutil.which("codex") or str(Path.home() / ".local/bin/codex")
            _, root = reactions._dsh_runtime()
            with tempfile.TemporaryDirectory() as tmp:
                owner = Path(tmp)
                (owner / '.local/bin').mkdir(parents=True)
                (owner / '.local/bin/codex').symlink_to(codex)
                for name in ('.dsh', '.codex'):
                    (owner / name).mkdir()
                (owner / '.dsh/.credentials.yaml').write_text(json.dumps({
                    'version': 1, 'refs': {'DEEPSEEK_API_KEY': 'fixture'}, 'records': {}}))
                (owner / '.codex/auth.json').write_text(json.dumps({'OPENAI_API_KEY': 'fixture'}))
                with patch.object(Path, 'home', return_value=owner), patch.dict(os.environ,
                        {'SOCIAL_HUB_DSH_ROOT': str(root)}), patch.object(reactions, '_run', local_only):
                    for runner in ('dsh', 'codex'):
                        with self.assertRaises(RunnerError):
                            await reactions.run_draft(runner, 'fixture-p9', boundary_instructions='boundary-fixture',
                                                      owner_instructions='owner-fixture',
                                                      working_directory='/work/Reference',
                                                      document_scopes=[{'alias':'Reference','operations':['read']}])
                        self.assertEqual(len(captured), 1 if runner == 'dsh' else 2, runner)
                for body in captured.values():
                    self.assertEqual(body.get('tools', []), [])
                    system = str(body.get('system', '')) + body.get('instructions', '') + str([m for m in body.get('messages', [])
                            if m.get('role') in ('system', 'developer')]) + str([m for m in body.get('input', [])
                            if isinstance(m, dict) and m.get('role') in ('system', 'developer')])
                    self.assertIn('boundary-fixture', system)
                    self.assertIn('owner-fixture', system)
                    self.assertIn('Reference', system)
                    self.assertNotIn('fixture-p9', system)
                cmd = reactions._sandbox() + ['--ro-bind', shutil.which('sh'), '/bin/sh',
                    '/bin/sh', '-c', 'test "$PWD" = /work && test "$HOME" = /private && '
                    'test ! -e /home && test ! -e /mnt/c && test ! -e /run/user']
                await original(cmd, b'')
