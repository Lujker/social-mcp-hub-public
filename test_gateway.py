import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from gateway import Gateway


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(
            next_cursor=None, tools=[SimpleNamespace(model_dump=lambda **kw: {'name': 'read', 'inputSchema': {}})])),
            call_tool=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {'content': []})))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Path(directory.name) / 'state' / 'operations.jsonl'
        self.session.tool_names = {'read'}
        self.client = TestClient(TestServer(Gateway('secret', {'fixture': self.session},
                                                   journal_path=self.journal).app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def rpc(self, method, params=None, path='/mcp'):
        response = await self.client.post(path, headers={'Authorization': 'Bearer secret'},
            json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})
        return await response.json()

    @unittest.skipUnless(shutil.which('node'), 'stdio bridge requires Node.js')
    async def test_external_client_through_stdio_bridge(self):
        token = self.journal.parent.parent / 'hub-token'
        token.write_text('secret')
        bridge = Path(__file__).parent / 'scripts' / 'social-mcp-hub-bridge.mjs'
        proc = await asyncio.create_subprocess_exec(
            shutil.which('node'), str(bridge), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env={'SOCIAL_MCP_TOKEN_FILE': str(token), 'SOCIAL_MCP_URL': str(self.client.make_url('/mcp'))})

        async def call(i, method, **params):
            request = {'jsonrpc': '2.0', 'id': i, 'method': method, 'params': params}
            proc.stdin.write((json.dumps(request) + '\n').encode())
            reply = json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=5))
            self.assertEqual(reply['id'], i)
            return reply['result']

        try:
            hello = await call(1, 'initialize', protocolVersion='2025-03-26')
            self.assertIn('tools', hello['capabilities'])
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            tools = (await call(2, 'tools/list'))['tools']
            self.assertEqual([t['name'] for t in tools], ['fixture-read'])
            await call(3, 'tools/call', name=tools[0]['name'], arguments={'limit': 1})
            self.session.call_tool.assert_awaited_once_with('read', {'limit': 1})
            events = list(map(json.loads, self.journal.read_text().splitlines()))
            self.assertEqual([e['status'] for e in events], ['started', 'succeeded'])
            self.assertEqual(events[0]['operation_id'], events[1]['operation_id'])
        finally:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5)

    async def test_authorization(self):
        response = await self.client.post('/mcp', json={})
        self.assertEqual(response.status, 401)
        response = await self.client.post('/mcp', headers={'Authorization': 'Bearer secret', 'Origin': 'http://evil'}, json={})
        self.assertEqual(response.status, 403)

    async def test_routing(self):
        result = await self.rpc('tools/list')
        self.assertEqual(result['result']['tools'][0]['name'], 'fixture-read')
        result = await self.rpc('tools/list', path='/mcp/fixture')
        self.assertEqual(result['result']['tools'][0]['name'], 'read')
        await self.rpc('tools/call', {'name': 'fixture-read', 'arguments': {'limit': 1}})
        self.session.call_tool.assert_awaited_once_with('read', {'limit': 1})

    async def test_unavailable_profile_does_not_hide_other_tools(self):
        self.session.list_tools.return_value.tools = [SimpleNamespace(
            model_dump=lambda **kw: {'name': 'get_me', 'inputSchema': {}})]
        sessions = {'whatsapp': SimpleNamespace(status='connecting'), 'vk': self.session}
        async with TestClient(TestServer(Gateway('secret', sessions).app())) as client:
            response = await client.post('/mcp', headers={'Authorization': 'Bearer secret'},
                json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
            tools = (await response.json())['result']['tools']
            self.assertEqual([tool['name'] for tool in tools], ['vk-get_me'])

    async def test_invalid_target_and_private_error(self):
        result = await self.rpc('tools/call', {'name': 'missing-read'})
        self.assertEqual(result['error']['code'], -32602)
        self.session.call_tool.side_effect = RuntimeError('private session secret')
        result = await self.rpc('tools/call', {'name': 'fixture-read'})
        self.assertNotIn('private', str(result))
        self.assertEqual(result['error']['code'], -32603)

    async def test_operation_journal_omits_private_call_data(self):
        private_name = 'unlisted-private-name'
        payload = {'chat_id': 'private-recipient', 'message': 'private-message'}
        self.session.call_tool.return_value = SimpleNamespace(model_dump=lambda **kw: {
            'isError': True, 'content': [{'type': 'text', 'text': 'private-reply'}]})
        result = await self.rpc('tools/call', {'name': private_name, 'arguments': payload},
                                path='/mcp/fixture')
        self.assertTrue(result['result']['isError'])
        raw = self.journal.read_text()
        for value in (private_name, *payload.values(), 'private-reply', 'secret'):
            self.assertNotIn(value, raw)
        start, end = map(json.loads, raw.splitlines())
        self.assertEqual([start['status'], end['status']], ['started', 'tool_error'])
        self.assertEqual(start['operation_id'], end['operation_id'])
        for event in (start, end):
            self.assertEqual(set(event), {'time', 'operation_id', 'connector', 'tool', 'status'})
            self.assertEqual(event['connector'], 'fixture')
            self.assertIsNone(event['tool'])
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.journal.parent.stat().st_mode & 0o777, 0o700)

    async def test_unavailable_journal_prevents_dispatch(self):
        self.journal.parent.touch()
        result = await self.rpc('tools/call', {'name': 'fixture-send'})
        self.assertEqual(result['error']['code'], -32603)
        self.session.call_tool.assert_not_awaited()

    async def test_self_send_receipt_matches_journal(self):
        from gateway import OutcomeUnknown
        hub = Gateway('test', {'vk': self.session, 'whatsapp': self.session}, journal_path=self.journal)
        for provider, tool in [('vk', 'send_self'), ('whatsapp', 'send_to_self')]:
            self.session.tool_names = {tool}
            for outcome, expected in [('confirmed', 'succeeded'), ('not_sent', 'tool_error'), ('unknown', 'unknown')]:
                self.session.call_tool.return_value = SimpleNamespace(model_dump=lambda **kw:
                    {'structuredContent': {'status': outcome}})
                if outcome == 'unknown':
                    with self.assertRaises(OutcomeUnknown):
                        await hub.call(provider, tool, {})
                else:
                    await hub.call(provider, tool, {})
                self.assertEqual(json.loads(self.journal.read_text().splitlines()[-1])['status'], expected)

    async def test_pagination_and_loop(self):
        page = self.session.list_tools.return_value
        self.session.list_tools.side_effect = [SimpleNamespace(tools=page.tools, next_cursor='next'), page]
        result = await self.rpc('tools/list')
        self.assertEqual(len(result['result']['tools']), 2)
        self.assertEqual(self.session.list_tools.call_args.kwargs['params'].cursor, 'next')
        self.session.list_tools.side_effect = None
        self.session.list_tools.return_value = SimpleNamespace(tools=[], next_cursor='loop')
        result = await self.rpc('tools/list')
        self.assertEqual(result['error']['code'], -32603)

    async def test_protocol_and_notifications(self):
        result = await self.rpc('initialize', {'protocolVersion': '2025-03-26'})
        self.assertEqual(result['result']['protocolVersion'], '2025-03-26')
        result = await self.rpc('unknown')
        self.assertEqual(result['error']['code'], -32601)
        response = await self.client.post('/mcp', headers={'Authorization': 'Bearer secret'},
            json={'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(response.status, 202)

    async def test_connector_failure_is_not_retried(self):
        from gateway import Connector
        for error in (RuntimeError('connection lost'), TimeoutError('response lost')):
            with self.subTest(error=type(error).__name__):
                committed = []
                async def send_then_fail(*args):
                    committed.append('write')
                    raise error
                connector = Connector({})
                connector.session = self.session
                connector.status = 'connected'
                self.session.call_tool.reset_mock()
                self.session.call_tool.side_effect = send_then_fail
                with self.assertRaises(type(error)):
                    await connector.call_tool('send', {})
                self.session.call_tool.assert_awaited_once()
                self.assertEqual(committed, ['write'])
                self.assertIsNone(connector.session)
                self.assertEqual(connector.status, 'disconnected')
                self.assertTrue(connector.failed.is_set())

    async def test_stdio_write_committed_before_disconnect_is_not_replayed(self):
        import asyncio
        import sys
        from gateway import Connector
        script = '''import sys,json
from pathlib import Path
ledger=Path(sys.argv[1])
for line in sys.stdin:
 m=json.loads(line)
 if 'id' not in m: continue
 method=m['method']
 if method=='initialize':
  result={'protocolVersion':'2025-11-25','capabilities':{'tools':{}},'serverInfo':{'name':'fake','version':'1'}}
 elif method=='tools/list':
  result={'tools':[{'name':name,'inputSchema':{'type':'object'}} for name in ['send','read']]}
 elif method=='tools/call':
  if m['params']['name']=='send':
   with ledger.open('a') as f: f.write('committed\\n')
   sys.exit(0)  # The write happened, but its response was lost.
  result={'content':[{'type':'text','text':ledger.read_text()}]}
 else: result={}
 print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':result}),flush=True)
'''
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'writes'
            connector = Connector({'command': sys.executable, 'args': ['-u', '-c', script, str(ledger)]})
            client = TestClient(TestServer(Gateway('secret', {'fixture': connector},
                                                   journal_path=self.journal).app()))
            await client.start_server()
            task = asyncio.create_task(connector.run())
            async def ready():
                async with asyncio.timeout(10):
                    while connector.status != 'connected':
                        await asyncio.sleep(.02)
            async def call(name):
                response = await client.post('/mcp', headers={'Authorization': 'Bearer secret'},
                    json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': 'fixture-' + name, 'arguments': {}}})
                return await response.json()
            try:
                await ready()
                first_session = connector.session
                result = await call('send')
                self.assertEqual(result['error']['code'], -32603)
                self.assertEqual(ledger.read_text(), 'committed\n')
                await ready()
                self.assertIsNot(connector.session, first_session)
                result = await call('read')
                self.assertEqual(result['result']['content'][0]['text'], 'committed\n')
                self.assertEqual(ledger.read_text().splitlines(), ['committed'])
            finally:
                await client.close()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertIsNone(connector.session)
            self.assertEqual(connector.status, 'disconnected')
            events = list(map(json.loads, self.journal.read_text().splitlines()))
            self.assertEqual([(e['tool'], e['status']) for e in events],
                             [('send', 'started'), ('send', 'unknown'),
                              ('read', 'started'), ('read', 'succeeded')])
            ids = [e['operation_id'] for e in events]
            self.assertEqual(ids[0], ids[1])
            self.assertEqual(ids[2], ids[3])
            self.assertNotEqual(ids[0], ids[2])


class AccountTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_rejects_linked_account_files(self):
        from gateway import Accounts
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'gateway.json'
            config.write_text('{"servers":{}}')
            profile = root / ('a' * 16)
            profile.mkdir()
            accounts = Accounts(config, root)
            for name in ('account.json', 'telegram.json'):
                fixture = root / name
                fixture.write_text('{"provider":"telegram","api_id":42,"api_hash":"test","session":"test"}')
                path = profile / name
                path.symlink_to(fixture)
                with self.assertRaisesRegex(ValueError, 'Invalid account file'):
                    await accounts.connect(profile.name, 'telegram')
                path.unlink()
                path.write_bytes(fixture.read_bytes())
            self.assertFalse(accounts.sessions)

    async def test_only_one_connector_can_own_vk_browser(self):
        from unittest.mock import patch
        from gateway import Accounts, BrowserLogoutUnconfirmed
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            path = state / 'gateway.json'
            path.write_text('{"servers":{}}')
            manager = Accounts(path, state)
            for account in ('a'*16, 'b'*16):
                directory = state / account
                directory.mkdir()
                (directory / 'account.json').write_text('{"provider":"vk","auth_method":"browser"}')
                (directory / 'vk-browser.json').write_text('{}')
            with patch.object(manager, 'start', side_effect=lambda n: setattr(manager.sessions[n], 'status', 'connected')):
                await manager.connect('a'*16, 'vk')
                with self.assertRaisesRegex(ValueError, 'already connected'):
                    await manager.connect('b'*16, 'vk')
            restored = Accounts(path, state)
            self.assertEqual(restored.sessions['vk'].config['args'][0], str(Path(__file__).with_name('vk_browser.py')))
            with patch('vk_browser.revoke', AsyncMock(side_effect=RuntimeError('still signed in'))):
                with self.assertRaises(BrowserLogoutUnconfirmed):
                    await restored.logout('vk')
            self.assertNotIn('vk', restored.settings.get('logout_pending', []))
            self.assertIn('vk', restored.sessions)
            with patch('vk_browser.revoke', AsyncMock()) as verify:
                await restored.logout('vk')
                verify.assert_awaited_once_with(state / ('a'*16))
            self.assertFalse((state / ('a'*16) / 'vk-browser.json').exists())

    async def test_whatsapp_and_vk_profiles_survive_gateway_reload(self):
        from unittest.mock import patch
        from gateway import Accounts
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            path = state / 'gateway.json'
            path.write_text('{"servers":{}}')
            manager = Accounts(path, state)
            for provider, account_id, filename in [('whatsapp', 'a'*16, 'whatsapp/session.db'),
                                                   ('vk', 'b'*16, 'vk.json')]:
                directory = state / account_id
                directory.mkdir()
                (directory / 'account.json').write_text(json.dumps({'provider': provider}))
                with self.assertRaises(ValueError):
                    await manager.connect(account_id, provider)
                session = directory / filename
                session.parent.mkdir(exist_ok=True)
                session.write_text('fixture')
                with patch.object(manager, 'start', side_effect=lambda n: setattr(manager.sessions[n], 'status', 'connected')):
                    await manager.connect(account_id, provider)
                restored = Accounts(path, state)
                self.assertEqual(restored.settings['accounts'][provider], account_id)
                self.assertEqual(restored.sessions[provider].config, manager.sessions[provider].config)
                self.assertIn('serve', restored.sessions[provider].config['args'])
            with patch('gateway.revoke_session', new=AsyncMock()):
                await restored.logout('vk')
            self.assertFalse((directory / 'vk.json').exists())
            self.assertIn('whatsapp', Accounts(path, state).sessions)
            chat_data = state / ('a'*16) / 'whatsapp'
            for suffix in ('', '-journal', '-wal', '-shm'):
                (chat_data / ('timeline.db' + suffix)).touch()
            with patch('gateway.revoke_session', new=AsyncMock(side_effect=RuntimeError)):
                with self.assertRaises(RuntimeError):
                    await restored.logout('whatsapp')
            self.assertTrue((chat_data / 'timeline.db').is_file())
            with patch('gateway.revoke_session', new=AsyncMock()):
                await restored.logout('whatsapp')
            self.assertFalse(list(chat_data.glob('*.db*')))

    async def test_switch_persistence_and_rollback(self):
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from gateway import Accounts
        events = []
        class FakeConnector:
            def __init__(self, config):
                self.config = config
                self.status = 'connecting'
            async def run(self):
                events.append('start')
                self.status = 'connected'
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append('stop')
                    self.status = 'disconnected'
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            saved = root / ('a' * 16)
            saved.mkdir()
            (saved / 'max').mkdir()
            (saved / 'max' / 'session.json').write_text('{}')
            (saved / 'account.json').write_text(json.dumps({'provider': 'max'}))
            path = root / 'gateway.json'
            original = {'servers': {'max': {'command': 'old', 'env': {'MAX_READ_ONLY': 'false', 'MAX_WRITE_CHATS': '0'}}}}
            path.write_text(json.dumps(original))
            with patch('gateway.Connector', FakeConnector):
                manager = Accounts(path, root)
                manager.start('max')
                await asyncio.sleep(0)
                try:
                    result = await manager.connect('a' * 16, 'max', 'max')
                    self.assertEqual(result['status'], 'connected')
                    self.assertEqual(events[:3], ['start', 'stop', 'start'])
                    config = json.loads(path.read_text())
                    self.assertEqual(config['accounts']['max'], 'a' * 16)
                    self.assertEqual(config['servers']['max']['env']['MAX_WRITE_CHATS'], '0')
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    with self.assertRaises(ValueError):
                        await manager.connect('../invalid', 'max')
                    with self.assertRaises(ValueError):
                        await manager.connect('a' * 16, 'max')
                    old = manager.sessions['max']
                    with patch.object(manager, 'save', side_effect=OSError('disk full')):
                        with self.assertRaises(OSError):
                            await manager.connect('a' * 16, 'max', 'max')
                    self.assertIs(manager.sessions['max'], old)
                    self.assertEqual(json.loads(path.read_text()), config)
                    with patch('gateway.revoke_session', new=AsyncMock()):
                        await manager.logout('max')
                    # A new QR session restores the stable /mcp/max endpoint.
                    replacement = root / ('b' * 16)
                    replacement.mkdir()
                    (replacement / 'max').mkdir()
                    (replacement / 'max' / 'session.json').write_text('{}')
                    (replacement / 'account.json').write_text(json.dumps({'provider': 'max'}))
                    result = await manager.connect('b' * 16, 'max')
                    self.assertEqual(result['name'], 'max')
                finally:
                    await manager.close()

    async def test_logout_revokes_after_stop_and_persists(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from gateway import Accounts
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'gateway.json'
            path.write_text(json.dumps({'servers': {'telegram': {'command': 'fake'}, 'max': {'command': 'fake'}}}))
            manager = Accounts(path, Path(root))
            manager.stop = AsyncMock()
            async def revoke(*args):
                manager.stop.assert_awaited_once_with('telegram')
                self.assertIn('telegram', json.loads(path.read_text())['logout_pending'])
            with patch('gateway.revoke_session', side_effect=revoke):
                self.assertEqual(await manager.logout('telegram'), {'ok': True})
            self.assertNotIn('telegram', manager.sessions)
            self.assertIn('max', manager.sessions)
            self.assertNotIn('telegram', Accounts(path).sessions)

    async def test_logout_failure_stays_disabled_after_restart(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from gateway import Accounts
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'gateway.json'
            path.write_text(json.dumps({'servers': {'max': {'command': 'fake'}}}))
            manager = Accounts(path, Path(root))
            with patch('gateway.revoke_session', side_effect=RuntimeError('remote failure')):
                with self.assertRaises(RuntimeError):
                    await manager.logout('max')
            restored = Accounts(path)
            restored.start('max')
            self.assertEqual(restored.sessions['max'].status, 'logout_pending')
            self.assertEqual(restored.tasks, {})
            with patch('gateway.revoke_session', new=AsyncMock()):
                await restored.logout('max')
            self.assertNotIn('max', restored.sessions)

    async def test_remote_logout_requires_confirmation(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch, MagicMock
        from account_logout import revoke_session
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / 'telegram.json').write_text(json.dumps({'api_id': 123, 'api_hash': 'a'*32, 'session': 'fake'}))
            client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
                                     is_user_authorized=AsyncMock(return_value=True), log_out=AsyncMock(return_value=False))
            with patch('telethon.TelegramClient', return_value=client), patch('telethon.sessions.StringSession'):
                with self.assertRaises(RuntimeError):
                    await revoke_session('telegram', {}, directory)
                client.disconnect.assert_awaited_once()
                client.log_out.return_value = True
                await revoke_session('telegram', {}, directory)
            with patch('max_mcp_server.session.store.ProfileLock', return_value=MagicMock()), \
                    patch('max_mcp_server.session.store.SecureFileStore') as store, \
                    patch('max_mcp_server.adapter.pymax_adapter.logout_remote', new=AsyncMock(return_value=False)) as remote:
                store.return_value.exists.return_value = True
                with self.assertRaises(RuntimeError):
                    await revoke_session('max', {'args': ['--profile', 'social-hub', 'serve']})
                store.return_value.delete.assert_not_called()
                remote.return_value = True
                await revoke_session('max', {'args': ['--profile', 'social-hub', 'serve']})
                from max_mcp_server.errors import SessionExpired
                remote.side_effect = SessionExpired()
                await revoke_session('max', {'args': ['--profile', 'social-hub', 'serve']})
                remote.side_effect = OSError('network unavailable')
                with self.assertRaises(OSError):
                    await revoke_session('max', {'args': ['--profile', 'social-hub', 'serve']})
