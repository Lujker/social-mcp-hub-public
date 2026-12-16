import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from reactions import Reactions, RunnerError


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        patched_home = patch.object(Path, 'home', return_value=home)
        patched_home.start()
        self.addCleanup(patched_home.stop)
        self.path = home / 'queue.sqlite3'
        self.s = Reactions(self.path)
        self.scope = dict(alias='team', path='groupdocs', operations=['read'])
        self.profile = ('teacher', 'Teacher', 'codex', 'test-model', 'Help the group.')
        self.s.save_agent(*self.profile)

    def test_v5_migration_preserves_grants_and_inflight_event(self):
        self.s.rule('A', 'dm', 'teacher', True, 'C')
        self.s.ingest('A', 'dm', 'C', 1, 'sample')
        with self.s._db() as db:
            db.execute('DROP TABLE workspaces')
            db.execute('ALTER TABLE rules DROP COLUMN workspace_id')
            db.execute('ALTER TABLE events DROP COLUMN workspace_id')
            db.execute("ALTER TABLE agents ADD COLUMN document_scopes TEXT NOT NULL DEFAULT '[]'")
            db.execute("ALTER TABLE agents ADD COLUMN working_directory TEXT NOT NULL DEFAULT '/work'")
            db.execute("UPDATE agents SET document_scopes=?, working_directory='/work/team' WHERE id='teacher'",
                       (json.dumps([self.scope]),))
            db.execute('PRAGMA user_version=5')
        migrated = Reactions(self.path)
        workspace, = migrated.workspaces()
        self.assertEqual(workspace['document_scopes'], [self.scope])
        self.assertEqual(migrated.rules()[0]['workspace_id'], workspace['id'])
        claimed = migrated._claim()
        self.assertEqual(claimed['workspace_id'], workspace['id'])
        self.assertEqual(claimed['document_scopes'], [self.scope])
        self.assertEqual(claimed['working_directory'], '/work/team')
        self.assertEqual(Reactions(self.path).workspaces(), [workspace])

    def test_sharing_revocation_and_explicit_empty_scope(self):
        self.s.save_agent(*self.profile, document_scopes=[self.scope])
        area, = self.s.workspaces()
        self.s.rule('A', 'dm', 'codex', True, 'shared', workspace_id=area['id'])
        self.s.rule('A', 'dm', 'teacher', True, 'closed', workspace_id='')
        self.s.save_agent(*self.profile, document_scopes=[dict(self.scope, operations=['read','edit'])])
        self.s.ingest('A', 'dm', 'closed', 1, 'request')
        self.assertEqual(self.s._claim()['document_scopes'], [])
        self.s.ingest('A', 'dm', 'shared', 2, 'request')
        job = self.s._claim()
        self.assertEqual(job['document_scopes'], [self.scope])
        with self.assertRaises(ValueError):
            self.s.remove_workspace(area['id'])
        self.s.save_workspace(area['id'], 'Shared', [dict(self.scope, operations=['create'])])
        self.assertEqual(self.s.recent()[0]['status'], 'cancelled')
        with self.assertRaises(RunnerError):
            self.s._with_active_job(job)
        self.s.rule('A', 'dm', 'codex', True, 'shared', workspace_id='')
        self.s.remove_workspace(area['id'])
        with self.assertRaises(ValueError):
            self.s.rule('A', 'dm', 'codex', True, 'shared', workspace_id=area['id'])

    async def test_list_then_read_only_one_document_from_original_scope(self):
        folder = self.path.parent / 'docs'
        folder.mkdir()
        (folder / 'timetable.md').write_text('Practice at noon')
        scope = dict(alias='team', kind='directory', path=str(folder), operations=['list','read'])
        self.s.save_workspace('project', 'Project', [scope])
        self.s.rule('A', 'dm', 'teacher', True, 'C', workspace_id='project')
        listing = dict(action='document', alias='team', filename='.', operation='list')
        read = dict(action='document', alias='team', filename='timetable.md', operation='read')
        for n, decisions in enumerate(([listing, read, 'At noon'], [listing, dict(read,alias='other')],
                                        [listing, read, listing], [listing, dict(read,operation='edit',text='x')])):
            self.s.ingest('A', 'dm', 'C', n, 'request')
            with patch('reactions.run_draft', new=AsyncMock(side_effect=decisions)) as run:
                await self.s.once()
            self.assertEqual(self.s.recent()[0]['status'], 'done' if n == 0 else 'failed')
            self.assertNotIn(str(folder), repr(run.await_args_list))
            if n == 0:
                self.assertEqual(run.await_args.kwargs['request_result']['document_result'], 'Practice at noon')
                self.assertEqual(run.await_args.kwargs['working_directory'], '/work/team')
            self.assertEqual((folder / 'timetable.md').read_text(), 'Practice at noon')
