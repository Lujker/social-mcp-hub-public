import concurrent.futures
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scheduled_tasks import CRM_RUNNER, CRM_TASKS, ScheduledTasks, preview


def instant(iso):
    return int(datetime.fromisoformat(iso).timestamp())


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.db'
        self.s = ScheduledTasks(self.path)
        self.config = dict(id='morning',name='Morning',runner='codex',instruction='Summarise the project.',
                           workspace_id='',send_mode='confirm',schedule={'kind':'interval','minutes':5},
                           timezone='Europe/Moscow',catch_up=False,enabled=True)

    def test_dialog_snapshot_and_revocation(self):
        config = dict(self.config, send_mode='confirm', dialog_config={'mode':'dialog','prompt':'Собери отзыв'})
        self.s.save(**config)
        task = self.s.get_task(config['id'])
        self.assertTrue(task['expect_reply'])
        self.assertNotIn('effort', task['dialog_config'])
        self.assertIn('Максимум уточнений: 1', task['dialog_config']['prompt'])
        run = self.s.manual(config['id'])
        self.assertEqual(self.s.claim()['dialog_config'], task['dialog_config'])
        self.s.set_dialog_revoked(config['id'], True)
        self.assertFalse(self.s.active(run))
        self.s.save(**dict(config, name='Changed'))
        with self.assertRaises(ValueError):
            self.s.manual(config['id'])
        self.s.set_dialog_revoked(config['id'], False)
        self.s.manual(config['id'])
        for bad in ({'days':0}, {'report_mode':'summary'}, {'prompt':''}):
            with self.assertRaises(ValueError):
                self.s.save(**dict(config, dialog_config={**config['dialog_config'], **bad}))

    def test_participant_grant_requires_explicit_auto_dialog(self):
        config = dict(mode='dialog', prompt='Спроси о занятии', question='Как прошло занятие?', participant_grant=True,
                      report_mode='alerts_digest', report_account='a' * 16, report_recipient='123')
        for mode in ('none', 'confirm'):
            with self.assertRaises(ValueError):
                self.s.save(**dict(self.config, send_mode=mode, dialog_config=config))
        with self.assertRaises(ValueError):
            self.s.save(**dict(self.config, send_mode='auto', dialog_config={**config, 'participant_grant':'yes'}))
        with self.assertRaises(ValueError):
            self.s.save(**dict(self.config, send_mode='auto', dialog_config=config))
        self.s.save(**dict(self.config, instruction='Участники\ntelegram:123\ntelegram:456', send_mode='auto', dialog_config=config))
        self.assertTrue(self.s.get_task(self.config['id'])['dialog_config']['participant_grant'])

    def test_prompt_limits(self):
        def save(prompt):
            self.s.save(**dict(self.config, dialog_config={'mode':'dialog', 'prompt':prompt}))
            return self.s.get_task(self.config['id'])['dialog_config']
        c = save('Ждать ответа два дня. Без уточнений.')
        self.assertEqual((c['days'], c['max_clarifications']), (2, 0))
        for text in ['Ждать ответа два часа', 'Срок ожидания: завтра', 'Максимум уточнений: 6', 'Ждать один день. Ждать два дня.']:
            with self.assertRaises(ValueError):
                save(text)

    def test_timezone_weekdays_gap_and_fold(self):
        spec={'kind':'weekdays','days':[0,4], 'time':'09:00'}
        monday = instant('2026-03-23T09:00:00+03:00')
        self.assertEqual(preview(spec,'Europe/Moscow',monday-1),[monday,monday+4*86400,monday+7*86400])
        spec={'kind':'daily','time':'02:30'}
        march28=instant('2026-03-28T02:30:00+01:00')
        self.assertEqual(preview(spec,'Europe/Berlin',march28)[0],instant('2026-03-30T02:30:00+02:00'))
        first_fold=instant('2026-10-25T02:30:00+02:00')
        self.assertEqual(preview(spec,'Europe/Berlin',first_fold-10)[:2],
                         [first_fold,instant('2026-10-26T02:30:00+01:00')])
        for bad in ({'kind':'interval','minutes':True},{'kind':'weekdays','days':[7],'time':'12:00'}):
            with self.assertRaises(ValueError):
                preview(bad,'UTC')

    def test_reserved_crm_tasks_require_provisioning_and_fixed_policy(self):
        id = 'crm-first-lesson-daily'
        config = dict(self.config, id=id, runner=CRM_RUNNER, instruction=CRM_TASKS[id],
                      send_mode='confirm', enabled=False)
        with self.assertRaises(ValueError):
            self.s.save(**config)
        self.s.save(**config, provision=True)
        self.s.save(**dict(config, name='Changed'))
        for change in (dict(id='other'), dict(instruction='other'),
                       dict(send_mode='auto'), dict(workspace_id='team')):
            with self.assertRaises(ValueError):
                self.s.save(**dict(config, **change))
        self.s.save(**dict(config, runner='dsh'))
        run = self.s.manual(id)
        job = self.s.claim()
        self.assertEqual((job['run_id'], job['agent']['id'], job['enabled']), (run, 'dsh', False))
        self.assertEqual(self.s.dialog_context(id)['agent'], job['agent'])
        self.s.pause(id, False)
        self.assertFalse(self.s.active(run))

    def test_skip_catch_up_and_keep_interval_phase(self):
        with patch('scheduled_tasks.time.time',return_value=1000):
            self.s.save(**self.config)
            self.s.save(**dict(self.config,id='catch',catch_up=True))
        with patch('scheduled_tasks.time.time',return_value=2000):
            self.s.recover()
            job=self.s.claim()
            self.assertEqual((job['id'],job['scheduled_at']),('catch',1900))
            self.assertIsNone(self.s.claim())
            self.assertEqual(self.s.history('morning')[0]['status'],'skipped')
            self.assertEqual([x['next_run'] for x in self.s.tasks()],[2200,2200])
            self.s.recover()
            self.assertEqual(self.s.history('catch')[0]['status'],'unknown')
            self.assertIsNone(self.s.claim())

    def test_concurrent_claim_and_slot_during_execution(self):
        with patch('scheduled_tasks.time.time',return_value=1000):
            self.s.save(**self.config)
        with patch('scheduled_tasks.time.time',return_value=1300):
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                jobs = [job for job in pool.map(lambda _: self.s.claim(), range(4)) if job]
            self.assertEqual(len(jobs),1)
            self.assertEqual(jobs[0]['scheduled_at'],1300)
        with patch('scheduled_tasks.time.time',return_value=1600):
            self.s.finish(jobs[0]['run_id'],'done','Ready')
            self.assertIsNone(self.s.claim())
            history = self.s.history()
            self.assertEqual([(r['scheduled_at'],r['status']) for r in history],
                             [(1600,'skipped'),(1300,'done')])

    def test_atomic_manual_and_revoke_on_task_profile_and_workspace_change(self):
        self.s.save(**self.config)
        def click(_):
            try:
                return self.s.manual('morning')
            except ValueError:
                return None
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(len([v for v in pool.map(click,range(4)) if v]),1)
        job=self.s.claim()
        self.assertEqual(job['agent']['model'],'gpt-6.2-sol')
        self.assertEqual(self.s.perform(job['run_id'],lambda:'ok'),'ok')
        self.s.save(**dict(self.config, instruction='Update'))
        self.assertFalse(self.s.active(job['run_id']))
        with self.assertRaises(ValueError):
            self.s.perform(job['run_id'],lambda:'x')
        self.s.reactions.save_workspace('one','One',[dict(alias='team',kind='directory',path=str(self.path.parent),operations=['read'])])
        self.s.save(**dict(self.config,workspace_id='one'))
        run=self.s.manual('morning')
        self.assertEqual(self.s.claim()['agent']['working_directory'],'/work/team')
        self.s.reactions.save_workspace('one','One',[dict(alias='team',kind='directory',path=str(self.path.parent),operations=['list'])])
        self.assertFalse(self.s.reserve_delivery(run,'confirm','output'))
        run=self.s.manual('morning')
        self.s.claim()
        self.assertTrue(self.s.reserve_delivery(run,'confirm','output'))
        self.s.decide(run,'pending')
        self.s.reactions.save_agent('codex','Codex','codex','updated-model','Prompt')
        self.assertFalse(self.s.claim_approval(run))
        self.assertEqual(self.s.history()[0]['status'],'stale')
        self.s.reactions.remove_agent('codex')
        self.assertFalse(self.s.tasks()[0]['enabled'])

    def test_confirmation_crash_and_completion_do_not_redispatch(self):
        self.s.save(**self.config)
        run=self.s.manual('morning')
        self.s.claim()
        self.assertFalse(self.s.reserve_delivery(run,'auto','text'))
        self.assertTrue(self.s.reserve_delivery(run,'confirm','text'))
        self.assertFalse(self.s.reserve_delivery(run,'confirm','text'))
        self.s.recover()
        self.assertTrue(self.s.can_approve(run))
        self.assertTrue(self.s.claim_approval(run))
        self.assertFalse(self.s.claim_approval(run))
        self.s.decide(run,'sent')
        self.s.decide(run,'pending')
        self.assertEqual(self.s.history()[0]['status'],'sent')
        self.s.pause('morning')
        run=self.s.manual('morning')
        self.assertEqual(self.s.claim()['run_id'],run)
        self.s.finish(run,'done','test')
        self.assertIsNone(self.s.tasks()[0]['next_run'])
        self.s.remove('morning')
        self.assertEqual(self.s.tasks(),[])
        self.assertEqual(self.s.history()[0]['result'],'test')
