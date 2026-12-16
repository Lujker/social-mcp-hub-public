import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from reactions import Reactions, run_draft


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'queue'
        self.s = Reactions(self.path)

    async def test_saved_model_and_owner_prompt_reach_worker(self):
        self.s.save_agent('helper', 'Helper', 'codex', 'other-model', 'owner-only')
        self.s.rule('A', 'mention', 'helper', True, '-123', action='reply', require_confirmation=False)
        self.assertTrue(self.s.must_confirm('A', 'mention', '-123'))
        self.s.set_allow_autonomous(True)
        self.assertFalse(self.s.must_confirm('A', 'mention', '-123'))
        self.s.ingest('A', 'mention', -123, 1, 'guest')
        deliver = AsyncMock(return_value=('pending', None))
        with patch('reactions.run_draft', new=AsyncMock(return_value='reply')) as run:
            await self.s.once(deliver=deliver)
        run.assert_awaited_once_with('codex','guest',kind='mention',model='other-model',effort='medium',owner_instructions='owner-only',
                                     boundary_instructions='',working_directory='/work',continuation=False,allow_history=False,document_scopes=[])
        self.assertFalse(deliver.await_args.args[0]['require_confirmation'])
        operation_id = self.s.recent()[0]['operation_id']
        self.assertTrue(self.s.can_approve(operation_id))
        self.s.remove_agent('helper')
        self.assertFalse(self.s.can_approve(operation_id))
        self.assertTrue(self.s.can_approve('manual'))
        self.assertTrue(self.s.must_confirm('A','mention','-123'))
        self.s.save_agent('helper', 'Helper', 'codex', 'new-model', 'new owner instruction')
        self.assertFalse(self.s.matches('A','mention','-123'))
        self.s.remove_agent('dsh')
        self.assertNotIn('dsh', [a['id'] for a in Reactions(self.path).agents()])

    async def test_scoped_adapter_gets_only_event_model_and_instructions(self):
        folder = self.root / '.config/social-mcp-hub/reaction-adapters'
        folder.mkdir(parents=True)
        adapter = folder / 'third'
        marker = self.root / 'owner-file'
        marker.write_text('private')
        adapter.write_text(
            "#!/usr/bin/python3\nimport json, os, sys\nr=json.load(sys.stdin)\n"
            f"assert not os.path.exists({str(marker)!r}) and os.environ.get('HOME')=='/private'\n"
            "assert r['model']=='fixture' and r['message']=='guest' and r['owner_instructions']=='instruct'\n"
            "assert r['kind']=='mention' and r['system_instructions']\n"
            "print(json.dumps({'action':'reply','text':'fixture result'}))\n")
        adapter.chmod(0o700)
        with patch.object(Path, 'home', return_value=self.root):
            self.assertIn('third', self.s.backends())
            self.s.save_agent('third', 'Third', 'third', 'fixture', 'instruct')
            self.assertEqual(await run_draft('third', 'guest', kind='mention', model='fixture',
                                              owner_instructions='instruct'), 'fixture result')
            for backend in ('/bin/sh', '../third', 'unknown'):
                with self.assertRaises(ValueError):
                    self.s.save_agent('bad','Bad',backend,'model','Prompt')
            self.assertFalse(self.s.allow_autonomous())

    async def test_workspace_selects_real_cwd_and_only_broker_can_read_granted_file(self):
        scope = dict(alias='Учебная группа', path='school', operations=['read'])
        cwd = '/work/Учебная группа'
        with patch.object(Path, 'home', return_value=self.root):
            folder = self.root / '.config/social-mcp-hub/reaction-adapters'
            folder.mkdir(parents=True)
            adapter = folder / 'teacher'
            docs = self.root / '.local/share/social-mcp-hub/documents/school'
            adapter.write_text(
                "#!/usr/bin/python3\nimport json, os, sys\nr=json.load(sys.stdin)\n"
                f"assert os.getcwd()=={cwd!r} and os.listdir('.')==[] and not os.path.exists({str(docs)!r})\n"
                "if 'request_result' in r:\n"
                "    res=r['request_result']\n"
                "    decision={'action':'reply','text':res.get('document_result',res['status'])}\n"
                "elif r['message']=='read':\n"
                "    decision={'action':'document','operation':'read','filename':'key.md'}\n"
                "else:\n"
                "    decision={'action':'document','operation':'edit','filename':'key.md','text':'changed'}\n"
                "print(json.dumps(decision))\n")
            adapter.chmod(0o700)
            args = ('teacher', 'Teacher', 'teacher', 'fixture', 'Only course materials')
            self.s.save_agent(*args, document_scopes=[scope], working_directory=cwd)
            (docs / 'key.md').write_text('Course timetable')
            self.s.rule('A', 'dm', 'teacher', True, '123')
            for n, (message, answer) in enumerate([('read', 'Course timetable'), ('edit', 'unavailable')]):
                self.s.ingest('A', 'dm', '123', n, message)
                await Reactions(self.path).once()
                self.assertEqual(self.s.recent()[0]['draft'], answer)
            self.assertEqual((docs / 'key.md').read_text(), 'Course timetable')
            for invalid in ('/work/other', '/home', '/work/../private', '/work/school', None):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    self.s.save_agent(*args, working_directory=invalid)
            self.s.save_agent(*args, document_scopes=[])
            self.assertEqual(next(p for p in self.s.agents() if p['id']=='teacher')['working_directory'], '/work')

    async def test_upgrade_v4_supplies_isolated_default(self):
        with self.s._db() as db:
            db.execute('DROP TABLE workspaces')
            db.execute('ALTER TABLE rules DROP COLUMN workspace_id')
            db.execute('ALTER TABLE events DROP COLUMN workspace_id')
            db.execute("ALTER TABLE agents ADD COLUMN document_scopes TEXT NOT NULL DEFAULT '[]'")
            db.execute('PRAGMA user_version=4')
        migrated = Reactions(self.path).agents()
        self.assertTrue(migrated)
        self.assertTrue(all(p['working_directory'] == '/work' for p in migrated))
