import asyncio
import json
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch, AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer
from panel import Login, Panel


class PanelTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        password = self.root / "password"
        password.write_text("panel-password")
        self.panel = Panel(password, self.root / "state", self.root / "operations.jsonl")
        self.client = TestClient(TestServer(self.panel.app()))
        await self.client.start_server()
        self.headers = {"Host": "127.0.0.1:18881", "Origin": "http://127.0.0.1:18881"}

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def unlock(self):
        response = await self.client.post('/api/unlock', json={"password": "panel-password"}, headers=self.headers)
        self.assertEqual(response.status, 200)
        self.headers['Cookie'] = 'panel_session=' + response.cookies['panel_session'].value

    async def test_auth_origin_host_and_body_limits(self):
        response = await self.client.get('/api/status', headers=self.headers)
        self.assertEqual(response.status, 401)
        await self.unlock()
        for headers in [dict(self.headers, Origin='https://evil.example'), dict(self.headers, Host='evil.example')]:
            response = await self.client.post('/api/start', json={"provider": "max"}, headers=headers)
            self.assertEqual(response.status, 403)
        response = await self.client.post('/api/start', json={"provider": "telegram", "api_id":"../bad", "api_hash":"x"}, headers=self.headers)
        self.assertEqual(response.status, 400)
        response = await self.client.post('/api/start', data='x'*9000, headers=self.headers)
        self.assertEqual(response.status, 413)
        response = await self.client.get('/api/status', headers=self.headers)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    async def test_send_decisions_require_owner_session_and_stay_on_gateway(self):
        from aiohttp import web
        forwarded = []

        async def upstream(request):
            forwarded.append((request.path, request.headers.get('Authorization'), await request.json()))
            return web.json_response({'status': 'rejected'})

        app = web.Application()
        paths = ('/api/sends/decision', '/api/telegram/decision')
        for path in paths:
            app.router.add_post(path, upstream)
        # Both MAX actions can reply to the same message; preserve the gateway's classification.
        pending = [dict(id=origin, origin=origin, account='max', arguments={'reply_to': 42})
                   for origin in ('outbound', 'reaction')]
        async def policy(_request):
            return web.json_response({'accounts': [], 'pending': pending})
        app.router.add_get('/api/sends/policy', policy)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        body = {'id': 'fixture', 'decision': 'reject'}
        with patch('panel.GATEWAY_URL', str(server.make_url('/')).rstrip('/')):
            for path in paths:
                self.assertEqual((await self.client.post(path, headers=self.headers, json=body)).status, 401)
            await self.unlock()
            for path in paths:
                self.assertEqual((await self.client.post(path, json=body,
                    headers=dict(self.headers, Origin='https://example.invalid'))).status, 403)
                response = await self.client.post(path, headers=self.headers, json=body)
                self.assertEqual(await response.json(), {'status': 'rejected'})
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            policy = await self.client.get('/api/sends/policy', headers=self.headers)
            self.assertEqual((await policy.json())['pending'], pending)
            self.assertEqual(forwarded, [(path, 'Bearer panel-password', body) for path in paths])

    async def test_send_count_requires_owner_and_forwards_to_gateway(self):
        from aiohttp import web
        app = web.Application()

        async def count(_request):
            return web.json_response({'count': 3})

        app.router.add_get('/api/sends/count', count)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        with patch('panel.GATEWAY_URL', str(server.make_url('/')).rstrip('/')):
            self.assertEqual((await self.client.get('/api/sends/count', headers=self.headers)).status, 401)
            await self.unlock()
            response = await self.client.get('/api/sends/count', headers=self.headers)
            self.assertEqual(await response.json(), {'count': 3})

    async def test_reactions_require_owner_and_match_current_account_capabilities(self):
        path = '/api/reactions'
        account = 'abc0123456789def'
        body = dict(account=account, kind='dm', chat_id='-42', runner='dsh', enabled=True)
        self.panel.gateway_servers = AsyncMock(return_value=[
            dict(name='max', provider='max', account_id=account, status='connected'),
            dict(name='vk', provider='vk', account_id='b' * 16, status='connected')])

        async def change(**overrides):
            return await self.client.post(path, headers=self.headers, json={**body, **overrides})

        self.assertEqual((await self.client.get(path, headers=self.headers)).status, 401)
        self.assertEqual((await change()).status, 401)
        await self.unlock()
        self.assertEqual((await self.client.post(path, headers=dict(self.headers, Origin='https://invalid.example'),
                                                 json=body)).status, 403)
        for invalid in [dict(account='max'), dict(account='b'*16), dict(kind='reaction'), dict(action='send-all'),
                        dict(runner='shell'), dict(chat_id=42), dict(enabled='yes')]:
            self.assertEqual((await change(**invalid)).status, 400)
        response = await change()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        data = await response.json()
        self.assertEqual(data['accounts'], [dict(name='max', account=account, kinds=['dm', 'mention'], send_mode=None)])
        self.assertEqual(data['rules'], [dict(body, action='draft', require_confirmation=True, chat_label='', workspace_id='')])
        self.assertEqual(data['drafts'], [])
        from reactions import Reactions
        store = Reactions(self.panel.reactions_path)
        store.ingest(account, 'dm', '-42', '1', 'private incoming text')
        await store.once(AsyncMock(return_value='fixture draft'))
        data = await (await self.client.get(path, headers=self.headers)).json()
        self.assertEqual(data['drafts'][0]['draft'], 'fixture draft')
        self.assertNotIn('private incoming text', json.dumps(data))
        self.assertEqual((await (await change(action='reply')).json())['rules'], [dict(body, action='reply', require_confirmation=True, chat_label='', workspace_id='')])
        self.panel.gateway_servers.return_value = None
        self.assertEqual((await change(runner='codex')).status, 503)
        self.assertFalse((await (await change(enabled=False)).json())['rules'][0]['enabled'])

    async def test_reaction_agent_lifecycle_and_master_switch(self):
        self.panel.gateway_servers = AsyncMock(return_value=[])
        url = '/api/reactions'
        async def change(op, **fields):
            return await self.client.post(url, json=dict(op=op, **fields), headers=self.headers)
        await self.unlock()
        agent = dict(id='project', name='Проект', backend='codex', model='gpt-6.2-sol',
                     owner_instructions='Ответь на вопрос по правилам проекта. ' * 200,
                     boundary_instructions='Учебные материалы', allow_history=True,
                     document_scopes=[], private_terms=['закрытая фраза'], effort='low')
        saved = await change('save_agent', **agent)
        self.assertEqual(saved.status, 200)
        self.assertIn(dict(agent, working_directory='/work', owner_instructions=agent['owner_instructions'].strip()), (await saved.json())['agents'])
        self.assertEqual((await change('settings', allow_autonomous='yes')).status, 400)
        self.assertTrue((await (await change('settings', allow_autonomous=True)).json())['allow_autonomous'])
        self.assertNotIn('project', [a['id'] for a in (await (await change('remove_agent', id='project')).json())['agents']])

    async def test_remove_reaction_rule_uses_exact_selector_and_preserves_history(self):
        from reactions import Reactions
        account = 'abc0123456789def'
        store = Reactions(self.panel.reactions_path)
        store.rule(account, 'dm', 'dsh', True, '')
        store.ingest(account, 'dm', '10', '1', 'default')
        await store.once(AsyncMock(return_value='completed'))
        store.rule(account, 'dm', 'dsh', True, '20')
        store.ingest(account, 'dm', '20', '2', 'queued')
        store.ingest(account, 'dm', '30', '3', 'other')
        self.panel.gateway_servers = AsyncMock(return_value=None)
        body = dict(op='remove_rule', account=account, kind='dm', chat_id='20')
        self.assertEqual((await self.client.post('/api/reactions', headers=self.headers, json=body)).status, 401)
        await self.unlock()
        response = await self.client.post('/api/reactions', headers=self.headers, json=body)
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual([r['chat_id'] for r in data['rules']], [''])
        self.assertEqual([d['status'] for d in data['drafts']], ['queued', 'cancelled', 'done'])
        self.assertEqual(data['drafts'][-1]['draft'], 'completed')
        self.assertEqual((await self.client.post('/api/reactions', headers=self.headers, json=body)).status, 404)
        self.assertEqual((await self.client.post('/api/reactions', headers=self.headers,
                                               json=dict(body, chat_id=None))).status, 400)
        response = await self.client.post('/api/reactions', headers=self.headers, json=dict(body, chat_id=''))
        self.assertEqual((await response.json())['rules'], [])
        self.assertEqual(store.recent()[0]['status'], 'cancelled')

    async def test_task_routes_and_preview(self):
        path = '/api/tasks'
        url = path + '/preview'
        body = dict(schedule=dict(kind='daily', time='09:00'), timezone='Europe/Moscow')
        self.assertEqual((await self.client.get(path, headers=self.headers)).status, 401)
        await self.unlock()
        async def change(op, **fields):
            return await self.client.post(path, headers=self.headers, json=dict(op=op, **fields))
        result = await self.client.post(url, headers=self.headers, json=body)
        self.assertEqual(len((await result.json())['next']), 3)
        response = await change('save', id='task-one', name='School', runner='codex', instruction='Report',
                                workspace_id='',send_mode='none',enabled=False,catch_up=False,**body)
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertFalse(data['tasks'][0]['enabled'])
        self.assertNotIn('private_terms', data['agents'][0])
        self.assertEqual((await (await change('run',id='task-one')).json())['runs'][0]['status'], 'queued')
        self.assertEqual((await change('run',id='task-one')).status,400)
        self.assertEqual((await change('remove',id='task-one')).status,200)

    @patch.dict('os.environ', SOCIAL_HUB_CRM_DEFAULT_BRANCH='554')
    async def test_crm_filial_owner_provisioning_and_preview(self):
        from scheduled_tasks import ScheduledTasks
        from task_runner import crm_command
        from pathlib import PurePosixPath

        async def change(op, **fields):
            return await self.client.post('/api/tasks', headers=self.headers, json=dict(op=op, **fields))

        fields = dict(filial_id=555, branch_name='Детский клуб')
        self.assertEqual((await change('install-crm-pilot', **fields)).status, 401)
        await self.unlock()
        for relative in ('projects/crm-moyklass-mcp/survey.py',
                         'projects/crm-moyklass-mcp/.venv/Scripts/python.exe',
                         '.config/crm-moyklass-mcp/first-lesson/manager.json'):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        with patch('panel.os') as os, patch.object(Path, 'home', return_value=self.root):
            os.name = 'nt'
            with patch.dict('os.environ', SOCIAL_HUB_CRM_DEFAULT_BRANCH=''):
                self.assertEqual((await change('install-crm-pilot', **fields)).status, 400)
            for filial_id in (0, True, 554):
                self.assertEqual((await change('install-crm-pilot', **dict(fields, filial_id=filial_id))).status, 400)
            response = await change('install-crm-pilot', **fields)
            self.assertEqual(response.status, 200)
            task, = (await response.json())['tasks']
            self.assertEqual((task['id'], task['crm_branch_id'], task['crm_branch_name'], task['enabled']),
                             ('crm-first-lesson-555', 555, 'Детский клуб', False))
            self.assertEqual((await change('install-crm-pilot', **dict(fields, branch_name='Другой'))).status, 400)
        id = task['id']
        self.assertEqual((await change('resume', id=id)).status, 400)
        response = await change('preview-crm', id=id)
        self.assertEqual(response.status, 200)
        store = ScheduledTasks(self.panel.reactions_path)
        job = store.claim()
        with patch('task_runner.os') as os, patch('task_runner.Path') as path:
            os.name = 'nt'
            path.home.return_value = PurePosixPath('/home/test')
            self.assertEqual(crm_command(job)[2:], ['preview', '--filial-id', '555', '--filial-name', 'Детский клуб'])
        settings = {key: task[key] for key in ('id', 'name', 'runner', 'instruction', 'schedule', 'timezone', 'enabled', 'send_mode')}
        self.assertEqual((await change('save', **dict(settings, crm_branch_id=556))).status, 400)
        self.assertEqual((await change('save', **settings, dialog_config={'mode': 'collect'})).status, 200)
        self.assertEqual((await change('resume', id=id)).status, 200)
        self.assertTrue(store.get_task(id)['enabled'])
        with patch('panel.os') as os, patch.object(Path, 'home', return_value=self.root):
            os.name = 'nt'
            self.assertEqual((await change('install-crm-pilot', **fields)).status, 200)
        self.assertTrue(store.get_task(id)['enabled'])
        await change('run', id=id)
        job = store.claim()
        with patch('task_runner.os') as os, patch('task_runner.Path') as path:
            os.name = 'nt'
            path.home.return_value = PurePosixPath('/home/test')
            self.assertEqual(crm_command(job)[2:],
                             ['daily', '--panel-run', '--filial-id', '555', '--filial-name', 'Детский клуб'])

    async def test_expectations_resolve_and_task_option(self):
        from expectations import Expectations
        store = Expectations(self.panel.reactions_path)
        for op in ('one', 'two'):
            store.create(op, 'account', 'max', '1', '2', 'Question ' + op)
            store.delivery(op, 'sent', sent_at=100)
        store.inbound('account', 'max', '1', '2', 'message', 'Answer', 101)
        self.assertEqual((await self.client.get('/api/expectations', headers=self.headers)).status, 401)
        await self.unlock()
        data = await (await self.client.get('/api/expectations', headers=self.headers)).json()
        self.assertEqual(set(data['ambiguous'][0]['candidate_ids']), {'one', 'two'})
        choice = dict(account='account', provider='max', chat_id='1', user_id='2', message_id='message', op_id='two')
        response = await self.client.post('/api/expectations', headers=self.headers, json=choice)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['ambiguous'], [])
        response = await self.client.post('/api/tasks', headers=self.headers, json=dict(op='save', id='task-reply',
            name='Reply', runner='codex', instruction='Ask', schedule={'kind':'daily', 'time':'09:00'},
            timezone='Europe/Moscow', send_mode='confirm', enabled=False, expect_reply=True))
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.json())['tasks'][0]['expect_reply'])

    async def test_workspace_shared_between_agents_and_rules(self):
        account = 'abc0123456789def'
        self.panel.gateway_servers = AsyncMock(return_value=[
            dict(name='telegram', provider='telegram', account_id=account, status='connected')])
        doc = self.root / 'faq.md'
        doc.write_text('Team schedule')
        grant = dict(alias='FAQ', kind='file', path=str(doc), operations=['read'])
        async def change(op, **fields):
            return await self.client.post('/api/agents', headers=self.headers, json=dict(op=op, **fields))
        await self.unlock()
        with patch('panel.agent_catalog', new=AsyncMock(return_value=[])):
            saved = await change('save_workspace', id='team', name='Team', document_scopes=[grant])
            self.assertEqual((await saved.json())['workspaces'][0]['document_scopes'], [grant])
            rule = dict(account=account, kind='mention', chat_id='-2', runner='codex',
                        enabled=True, workspace_id='team')
            updated = await self.client.post('/api/reactions', headers=self.headers, json=rule)
            self.assertEqual((await updated.json())['rules'][0]['workspace_id'], 'team')
            self.assertEqual((await change('remove_workspace', id='team')).status, 400)
            updated = await self.client.post('/api/reactions', headers=self.headers, json=dict(rule,workspace_id=''))
            self.assertEqual((await updated.json())['rules'][0]['workspace_id'], '')
            self.assertEqual((await (await change('remove_workspace', id='team')).json())['workspaces'], [])

    async def test_agent_tab_profile_and_probe_are_owner_scoped(self):
        path = '/api/agents'
        for method, url in [('get', path), ('post', path), ('post', path + '/test')]:
            self.assertEqual((await getattr(self.client, method)(url, headers=self.headers)).status, 401)
        await self.unlock()
        agent = dict(id='reader', name='Reader', backend='codex', model='fixture',
                     owner_instructions='я' * 8000, boundary_instructions='э' * 8000,
                     private_terms=['ю' * 255 + str(n) for n in range(10)],
                     working_directory='/work')
        with patch('panel.agent_catalog', new=AsyncMock(return_value=[])):
            response = await self.client.post(path, headers=self.headers, json=dict(op='save_agent', **agent))
            self.assertEqual(response.status, 200)
            state = await response.json()
            self.assertEqual(set(state), {'agents', 'catalog', 'rules', 'workspaces', 'tasks'})
            saved = next(a for a in state['agents'] if a['id'] == 'reader')
            for k, v in agent.items():
                self.assertEqual(saved[k], v)
        with patch('panel.probe_agent', new=AsyncMock(return_value={'ok': True, 'message': 'ok'})) as probe:
            for body, code in [({'id':'unknown'}, 404), ({'id':'reader','working_directory':'/'}, 400)]:
                self.assertEqual((await self.client.post(path + '/test', json=body, headers=self.headers)).status, code)
            probe.assert_not_awaited()
            response = await self.client.post(path + '/test', headers=self.headers, json={'id':'reader'})
            self.assertTrue((await response.json())['ok'])
            probe.assert_awaited_once_with(saved)

    async def test_chat_picker_filters_and_returns_only_names_and_exact_ids(self):
        from aiohttp import web
        account = 'a' * 16
        self.panel.gateway_servers = AsyncMock(return_value=[
            dict(account_id=account, name='telegram', provider='telegram', status='connected')])
        calls = []
        async def upstream(request):
            params = (await request.json())['params']
            calls.append(params)
            if params['name'] == 'telegram-list_chats':
                result = {'result': json.dumps({'results': [
                    {'chat_id': -42, 'title':'Форум', 'username':'forum'}, {'chat_id':-43,'title':'Другое'}]})}
            else:
                result = {'chats':[{'id':'9007199254740993', 'title':'<untrusted>Форум</untrusted>',
                                    'last_message':{'text':'secret fixture'}}]}
            return web.json_response({'result':{'structuredContent':result}})
        app = web.Application()
        app.router.add_post('/mcp', upstream)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        (self.root/'hub-token').write_text('fixture')
        url = '/api/reactions/chats'
        body = dict(account=account, kind='mention', query='фор')
        async def search():
            return await self.client.post(url, json=body, headers=self.headers)
        self.assertEqual((await search()).status, 401)
        await self.unlock()
        with patch('panel.CONFIG', self.root), patch('panel.GATEWAY_URL',str(server.make_url('/')).rstrip('/')):
            self.assertEqual((await (await search()).json())['chats'],[dict(id='-42', name='Форум',username='forum')])
            self.panel.gateway_servers.return_value[0].update(name='max', provider='max')
            self.assertEqual((await (await search()).json())['chats'],[dict(id='9007199254740993',name='Форум',username='')])
        self.assertEqual([c['name'] for c in calls], ['telegram-list_chats','max-max_list_chats'])

    async def test_operations_show_latest_private_metadata(self):
        async def fetch():
            return await self.client.get('/api/operations', headers=self.headers)
        self.assertEqual((await fetch()).status, 401)
        await self.unlock()
        self.assertEqual(await (await fetch()).json(), {"operations": []})
        base = {"time": "2026-12-02T10:00:00+00:00", "operation_id": "1" * 32,
                "connector": "max", "tool": "max_get_me", "status": "started"}
        other = dict(base, operation_id="2" * 32, tool=None)
        final = dict(base, status="unknown")
        with self.panel.journal_path.open("wb") as stream:
            for row in (base, other, dict(final, arguments={"text": "private"}), dict(base, tool={})):
                stream.write(json.dumps(row).encode() + b"\n")
            stream.write(b"garbage\n\xff\n" + json.dumps(dict(other, status="succeeded")).encode())
        response = await fetch()
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(await response.json(), {"operations": [final, other]})

    async def test_operations_reads_bounded_recent_window(self):
        await self.unlock()
        row = {"time": "2026-12-02T10:00:00+00:00", "operation_id": "a" * 32,
               "connector": "telegram", "tool": None, "status": "started"}
        with self.panel.journal_path.open("wb") as stream:
            stream.write(json.dumps(row).encode() + b"\n" + b"x" * (130 * 1024) + b"\n")
        response = await self.client.get('/api/operations', headers=self.headers)
        self.assertEqual(await response.json(), {"operations": []})
        with self.panel.journal_path.open("ab") as stream:
            for i in range(52):
                stream.write(json.dumps(dict(row, operation_id=f"{i:032x}")).encode() + b"\n")
        response = await self.client.get('/api/operations', headers=self.headers)
        self.assertEqual([r["operation_id"] for r in (await response.json())["operations"]],
                         [f"{i:032x}" for i in range(51, 1, -1)])

    async def test_saved_telegram_credentials_and_logout(self):
        response = await self.client.get('/api/telegram-api', headers=self.headers)
        self.assertEqual(response.status, 401)
        await self.unlock()
        api_hash = 'a' * 32
        captured = []
        async def fake_telegram(job, data):
            captured.append((data['api_id'], data['api_hash']))
        self.panel.connect = AsyncMock()
        with patch.object(Login, 'telegram', fake_telegram):
            response = await self.client.post('/api/start', json={"provider": "telegram",
                "api_id": "12345", "api_hash": api_hash}, headers=self.headers)
            self.assertEqual(response.status, 202)
            await self.panel.login.task
            stored = self.root / 'state' / 'telegram-api.json'
            self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
            restarted = Panel(self.root / 'password', self.root / 'state')
            self.assertEqual(restarted.telegram_credentials(), {'api_id': '12345', 'api_hash': api_hash})
            # A fresh Panel instance reads the persisted values before a new login.
            self.panel.telegram_credentials = restarted.telegram_credentials
            response = await self.client.post('/api/start', json={'provider': 'telegram'}, headers=self.headers)
            self.assertEqual(response.status, 202)
            await self.panel.login.task
            self.assertEqual(captured, [('12345', api_hash), ('12345', api_hash)])
        response = await self.client.get('/api/status', headers=self.headers)
        status = await response.json()
        self.assertTrue(status['telegram_api_saved'])
        self.assertNotIn(api_hash, json.dumps(status))
        response = await self.client.get('/api/telegram-api', headers=self.headers)
        self.assertEqual(await response.json(), {'api_id': '12345', 'api_hash': api_hash})
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = await self.client.post('/api/start', json={'provider': 'telegram', 'api_id': '42'}, headers=self.headers)
        self.assertEqual(response.status, 400)
        response = await self.client.post('/api/logout', json={}, headers=self.headers)
        self.assertEqual(response.status, 200)
        response = await self.client.get('/api/status', headers=self.headers)
        self.assertEqual(response.status, 401)
        self.assertTrue(stored.exists())

    async def test_account_logout_auth_validation_and_safe_failure(self):
        self.panel.revoke_account = AsyncMock()
        response = await self.client.post('/api/accounts/logout', json={'name':'telegram'}, headers=self.headers)
        self.assertEqual(response.status, 401)
        self.panel.revoke_account.assert_not_awaited()
        await self.unlock()
        response = await self.client.post('/api/accounts/logout', json={'name':'telegram'}, headers=dict(self.headers, Origin='https://evil.example'))
        self.assertEqual(response.status, 403)
        response = await self.client.post('/api/accounts/logout', json={'name':'../session'}, headers=self.headers)
        self.assertEqual(response.status, 400)
        self.panel.login = Login('telegram', self.root/'job', target='telegram')
        response = await self.client.post('/api/accounts/logout', json={'name':'telegram'}, headers=self.headers)
        self.assertEqual(response.status, 200)
        self.panel.revoke_account.assert_awaited_once_with('telegram')
        self.assertIsNone(self.panel.login)
        self.panel.revoke_account.side_effect = ValueError('secret token')
        response = await self.client.post('/api/accounts/logout', json={'name':'max'}, headers=self.headers)
        self.assertEqual(response.status, 502)
        self.assertNotIn('secret', await response.text())

    async def test_login_throttle(self):
        for _ in range(5):
            response = await self.client.post('/api/unlock', json={"password":"bad"}, headers=self.headers)
            self.assertEqual(response.status, 401)
        response = await self.client.post('/api/unlock', json={"password":"panel-password"}, headers=self.headers)
        self.assertEqual(response.status, 429)

    async def test_qr_password_completion_and_secret_cleanup(self):
        await self.unlock()
        async def fake_max(job, data):
            await job.show_qr('https://example.invalid/login/secret')
            password = await job.get_password()
            self.assertEqual(password, 'private-2fa')
        with patch.object(Login, 'max_login', fake_max):
            response = await self.client.post('/api/start', json={"provider":"max"}, headers=self.headers)
            self.assertEqual(response.status, 202)
            await asyncio.sleep(0)
            response = await self.client.post('/api/start', json={"provider":"max"}, headers=self.headers)
            self.assertEqual(response.status, 409)
            response = await self.client.post('/api/password', json={"password":"private-2fa"}, headers=self.headers)
            self.assertEqual(response.status, 200)
            await self.panel.login.task
        data = await (await self.client.get('/api/status', headers=self.headers)).json()
        self.assertEqual(data['login']['phase'], 'saved')
        self.assertIsNone(data['login']['qr'])
        self.assertNotIn('private-2fa', json.dumps(data))
        self.assertEqual(len(data['saved']), 1)
        metadata = next((self.root/'state').glob('*/account.json'))
        self.assertEqual(metadata.stat().st_mode & 0o777, 0o600)

    async def test_attach_saved_session_and_retry(self):
        await self.unlock()
        self.panel.connect = AsyncMock(side_effect=[RuntimeError('secret'), None])
        with patch.object(Login, 'max_login', AsyncMock()):
            response = await self.client.post('/api/start', json={"provider":"max", "target":"max"}, headers=self.headers)
            self.assertEqual(response.status, 202)
            await self.panel.login.task
        self.assertEqual(self.panel.login.phase, 'saved')
        self.assertNotIn('secret', self.panel.login.message)
        session_id = self.panel.login.directory.name
        self.panel.connect.assert_awaited_with(session_id, 'max', 'max')
        response = await self.client.post('/api/retry', json={}, headers=self.headers)
        self.assertEqual(response.status, 202)
        await self.panel.login.task
        self.assertEqual(self.panel.login.phase, 'connected')
        self.assertFalse(self.panel.login.attaching)

    async def test_retry_persisted_account_after_restart_and_path_validation(self):
        await self.unlock()
        self.panel.connect = AsyncMock(side_effect=RuntimeError('offline'))
        with patch.object(Login, 'max_login', AsyncMock()):
            await self.client.post('/api/start', json={"provider":"max", "target":"max"}, headers=self.headers)
            await self.panel.login.task
        session_id = self.panel.login.directory.name
        self.panel.login = None
        self.panel.connect = AsyncMock()
        for invalid_id in ['../outside', 'not-hex', '0' * 16]:
            response = await self.client.post('/api/retry', json={'id': invalid_id}, headers=self.headers)
            self.assertEqual(response.status, 400)
        response = await self.client.post('/api/retry', json={'id':session_id}, headers=self.headers)
        self.assertEqual(response.status, 202)
        await self.panel.login.task
        self.panel.connect.assert_awaited_once_with(session_id, 'max', 'max')
        self.assertEqual(self.panel.login.phase, 'connected')
        metadata = self.panel.login.directory / 'account.json'
        data = json.loads(metadata.read_text())
        data['provider'] = 'unknown'
        metadata.write_text(json.dumps(data))
        response = await self.client.post('/api/retry', json={'id':session_id}, headers=self.headers)
        self.assertEqual(response.status, 400)

    async def test_failed_login_never_replaces_connection(self):
        await self.unlock()
        self.panel.connect = AsyncMock()
        with patch.object(Login, 'max_login', AsyncMock(side_effect=ValueError('secret'))):
            await self.client.post('/api/start', json={"provider":"max", "target":"max"}, headers=self.headers)
            await self.panel.login.task
        self.panel.connect.assert_not_awaited()
        self.assertEqual(self.panel.login.phase, 'error')

    async def test_cancel_clears_qr_and_password(self):
        await self.unlock()
        async def wait_forever(job, data):
            await job.show_qr('https://example.invalid/qr')
            await asyncio.Event().wait()
        with patch.object(Login, 'max_login', wait_forever):
            await self.client.post('/api/start', json={"provider":"max"}, headers=self.headers)
            await asyncio.sleep(0)
            self.assertTrue(self.panel.login.qr.startswith('data:image/svg+xml;base64,'))
            await self.client.post('/api/cancel', json={}, headers=self.headers)
        self.assertEqual(self.panel.login.phase, 'cancelled')
        self.assertIsNone(self.panel.login.qr)

    async def test_whatsapp_qr_cancel_and_profile_restore(self):
        await self.unlock()
        qr_ready = asyncio.Event()
        async def hold(directory, show_qr):
            (directory / "whatsapp").mkdir()
            await show_qr("test-qr")
            qr_ready.set()
            await asyncio.Event().wait()
        with patch("whatsapp_login.login", hold):
            await self.client.post('/api/start', json={'provider': 'whatsapp'}, headers=self.headers)
            await qr_ready.wait()
            directory = self.panel.login.directory
            self.assertEqual(self.panel.login.phase, 'qr')
            await self.client.post('/api/cancel', json={}, headers=self.headers)
            self.assertFalse(directory.exists())
        self.panel.connect = AsyncMock()
        with patch("whatsapp_login.login", AsyncMock()):
            await self.client.post('/api/start', json={'provider': 'whatsapp'}, headers=self.headers)
            await self.panel.login.task
        account_id = self.panel.login.directory.name
        restarted = Panel(self.root / 'password', self.root / 'state')
        self.assertEqual(restarted.saved_account(account_id)['provider'], 'whatsapp')
        self.panel.connect.assert_awaited_once_with(account_id, 'whatsapp', None)

    async def test_vk_browser_login_cancel_and_rebind(self):
        from types import SimpleNamespace
        await self.unlock()
        started = asyncio.Event()
        async def hold(directory):
            started.set()
            await asyncio.Event().wait()
        backend = SimpleNamespace(login=AsyncMock(side_effect=hold))
        self.panel.gateway_servers = AsyncMock(return_value=[])
        self.panel.connect = AsyncMock()
        with patch.dict('sys.modules', {'vk_browser': backend}):
            response = await self.client.post('/api/start', json={'provider': 'vk'}, headers=self.headers)
            self.assertEqual(response.status, 202)
            await asyncio.wait_for(started.wait(), 2)
            job = self.panel.login
            self.assertEqual(job.phase, 'browser')
            self.assertIsNone(job.authorization_url)
            self.assertEqual((await self.client.post('/api/cancel', json={}, headers=self.headers)).status, 200)
            self.assertFalse(job.directory.exists())
            self.panel.connect.assert_not_awaited()

            self.panel.gateway_servers.return_value = [{'name': 'vk', 'auth_method': 'browser'}]
            response = await self.client.post('/api/start', json={'provider': 'vk'}, headers=self.headers)
            self.assertEqual(response.status, 409)
            self.assertEqual((await response.json())['code'], 'browser_profile_in_use')
            backend.login = AsyncMock()
            await self.client.post('/api/start', json={'provider': 'vk', 'target': 'vk'}, headers=self.headers)
            job = self.panel.login
            await job.task
            self.assertEqual(job.phase, 'connected')
            self.panel.connect.assert_awaited_once_with(job.directory.name, 'vk', 'vk')
            self.assertEqual(json.loads((job.directory / 'account.json').read_text())['auth_method'], 'browser')

    async def test_browser_window_requires_owner_and_browser_account(self):
        body = {'name': 'vk', 'visible': True}
        async def post(payload):
            return await self.client.post('/api/accounts/browser', json=payload, headers=self.headers)
        self.assertEqual((await post(body)).status, 401)
        await self.unlock()
        self.panel.gateway_servers = AsyncMock(return_value=[{'name':'vk', 'provider':'vk', 'auth_method':'oauth'}])
        with patch('vk_browser.EDGE.set_window', new_callable=AsyncMock) as switch:
            self.assertEqual((await post(body)).status, 404)
            self.assertEqual((await post({**body, 'visible': 'true'})).status, 400)
            switch.assert_not_awaited()
            self.panel.gateway_servers.return_value[0]['auth_method'] = 'browser'
            self.assertEqual((await post(body)).status, 200)
            switch.assert_awaited_once_with(True)

    async def test_vk_callback_is_private_and_bound_to_active_job(self):
        callback = {'callback_url': 'https://localhost/vk/callback?code=private-fixture'}
        self.assertEqual((await self.client.post('/api/vk/callback', json=callback, headers=self.headers)).status, 401)
        await self.unlock()
        for body in ({'provider': 'vk', 'auth_method': 'oauth'}, {'provider': 'vk', 'auth_method': 'other'}, {'provider': 'vk', 'client_id': '42', 'redirect_uri': 'https://other.invalid/cb'}):
            self.assertEqual((await self.client.post('/api/start', json=body, headers=self.headers)).status, 400)
        self.assertEqual((await self.client.post('/api/vk/callback', json=callback, headers=self.headers)).status, 409)
        self.panel.connect = AsyncMock()
        app = {'client_id': '42', 'redirect_uri': 'https://localhost/vk/callback'}
        with patch('vk_account.finish_login', AsyncMock()) as finish:
            await self.client.post('/api/start', json={'provider': 'vk', **app}, headers=self.headers)
            status = await (await self.client.get('/api/status', headers=self.headers)).json()
            self.assertEqual(status['vk_app'], app)
            self.assertEqual(status['login']['phase'], 'authorize')
            self.assertTrue(status['login']['authorization_url'].startswith('https://id.vk.ru/authorize?'))
            flow = self.panel.login.vk_flow
            self.assertNotIn(flow['code_verifier'], json.dumps(status))
            self.assertEqual((await self.client.post('/api/vk/callback', json=callback, headers=self.headers)).status, 200)
            await self.panel.login.task
            finish.assert_awaited_once_with(self.panel.login.directory, flow, callback['callback_url'])
        self.assertIsNone(self.panel.login.public()['authorization_url'])
        self.assertNotIn('private-fixture', json.dumps(self.panel.login.public()))
        self.assertEqual(self.panel.saved_account(self.panel.login.directory.name)['provider'], 'vk')

    async def test_upstream_error_does_not_expose_secrets(self):
        job = Login('max', self.root/'job')
        async def fail(data):
            raise RuntimeError('token=private-value')
        job.max_login = fail
        data = {'provider':'max', 'api_hash':'secret'}
        await job.run(data)
        self.assertEqual(job.phase, 'error')
        self.assertNotIn('private-value', json.dumps(job.public()))
        self.assertEqual(data, {})

    async def test_telegram_qr_refresh_2fa_and_private_session(self):
        from telethon import errors
        job = Login('telegram', self.root/'telegram')
        client = MagicMock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.get_me = AsyncMock(return_value=object())
        qr = MagicMock(url='tg://login?token=fake')
        qr.wait = AsyncMock(side_effect=[TimeoutError(), errors.SessionPasswordNeededError(request=None)])
        client.qr_login = AsyncMock(return_value=qr)
        client.sign_in = AsyncMock(side_effect=[errors.PasswordHashInvalidError(request=None), object()])
        job.get_password = AsyncMock(side_effect=['wrong', 'correct'])
        with patch('telethon.TelegramClient', return_value=client), patch('telethon.sessions.StringSession.save', return_value='private-session'):
            await job.run({'provider':'telegram','api_id':'123','api_hash':'a'*32})
        self.assertEqual(job.phase, 'saved')
        self.assertEqual(client.qr_login.await_count, 2)
        self.assertEqual(client.sign_in.await_count, 2)
        client.disconnect.assert_awaited_once()
        session = job.directory/'telegram.json'
        self.assertEqual(session.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(session.read_text())['session'], 'private-session')
        self.assertNotIn('private-session', json.dumps(job.public()))


if __name__ == '__main__':
    main()
