"""Profile boundary exercised through the local HTTP gateway with fake connectors."""
import asyncio
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, ListToolsResult, Tool

from gateway import Connector, Gateway
from profile_catalog import create_reader


TOKEN = 'reader-' + 'x' * 32
PATH = '/profiles/reader/mcp'


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def data(reply):
    return json.loads(reply['result']['content'][0]['text'])


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.file = root / 'profiles.json'
        self.reader = {'sha256': digest(TOKEN), 'accounts': {'telegram': 'work'},
                       'tools': {'telegram-list_messages': 'переписка история чата'},
                       'skills': {'daily': {'summary': 'договорённости сводка', 'instructions': 'private steps'}}}
        self.profiles = {'reader': self.reader, 'other': {'sha256': digest('y'*40),
                         'skills': {'secret': {'summary': 'секрет', 'instructions': 'other'}}}}
        self.save()
        names = ['list_messages', 'send_message', 'social_send_private_text']
        self.session = SimpleNamespace(status='connected', tool_names=set(names),
            list_tools=AsyncMock(return_value=ListToolsResult(tools=[
                Tool(name=n, inputSchema={'type': 'object'}) for n in names])),
            call_tool=AsyncMock(return_value=CallToolResult(content=[])))
        self.accounts = SimpleNamespace(lock=asyncio.Lock(), settings={'accounts': {'telegram': 'work'}})
        self.sessions = {'telegram': self.session}
        self.hub = Gateway('g'*40, self.sessions, self.accounts, profile_dir=root,
                           admin_token='a'*40, owner_token='o'*40, journal_path=root/'events.jsonl')
        self.client = TestClient(TestServer(self.hub.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def save(self):
        self.file.write_text(json.dumps(self.profiles))

    async def request(self, name=None, *, path=PATH, token=TOKEN, **args):
        return await self.client.post(path, headers={'Authorization': 'Bearer '+token},
            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call' if name else 'tools/list',
                  'params': {'name': name, 'arguments': args} if name else {}})

    async def rpc(self, *args, **kwargs):
        return await (await self.request(*args, **kwargs)).json()

    async def test_on_demand(self):
        self.assertEqual([x['name'] for x in (await self.rpc())['result']['tools']], ['search','describe','call'])
        self.assertEqual(data(await self.rpc('search', query='сводка'))[0],
                         {'id': 'skill:daily', 'summary': 'договорённости сводка'})
        self.assertEqual(data(await self.rpc('describe', id='skill:daily')), {'instructions': 'private steps'})
        key = data(await self.rpc('search', query='история чата'))[0]['id']
        self.session.list_tools.assert_not_awaited()
        self.assertIn('inputSchema', data(await self.rpc('describe', id=key)))
        self.assertIn('result', await self.rpc('call', id=key, arguments={'limit': 2}))
        self.session.call_tool.assert_awaited_once_with('list_messages', {'limit': 2})

    async def test_no_bypass(self):
        for path in ['/mcp','/owner/mcp','/mcp/telegram','/profiles/other/mcp']:
            self.assertEqual((await self.request(path=path)).status, 401)
        self.assertEqual(data(await self.rpc('search', query='секрет send')), [])
        for name, args in [('telegram-send_message', {}), ('telegram-list_messages', {}),
                           ('describe', {'id': 'skill:secret'}), ('describe', {'id':'tool:telegram-send_message'}),
                           ('call', {'id':'tool:telegram-send_message','arguments':{}}),
                           ('call', {'id':'skill:daily','arguments':{}})]:
            self.assertEqual((await self.rpc(name, **args))['error']['code'], -32602)
        self.session.call_tool.assert_not_awaited()

    async def test_credentials(self):
        for token in ['g'*40,'a'*40,'o'*40,'short','y'*40]:
            self.reader['sha256'] = digest(token)
            self.save()
            self.assertEqual((await self.request(token=token)).status, 401)
        self.file.write_text('{')
        self.assertEqual((await self.request()).status, 401)
        self.file.unlink()
        self.assertEqual((await self.request()).status, 401)

    async def test_account_and_revocation(self):
        key = 'tool:telegram-list_messages'
        self.accounts.settings['accounts']['telegram'] = 'personal'
        self.assertEqual(data(await self.rpc('search', query='история')), [])
        self.assertIn('error', await self.rpc('describe', id=key))
        self.assertIn('error', await self.rpc('call', id=key, arguments={}))
        self.accounts.settings['accounts']['telegram'] = 'work'
        self.session.status = 'offline'
        self.assertEqual(data(await self.rpc('search', query='история')), [])
        self.session.status = 'connected'

        def revoke():
            self.reader['tools'].clear()
            self.save()
            return self.session.list_tools.return_value

        self.session.list_tools.side_effect = revoke
        self.assertIn('error', await self.rpc('call', id=key, arguments={}))
        self.session.list_tools.assert_awaited_once()
        self.session.call_tool.assert_not_awaited()

    async def test_connector_replacement_in_progress(self):
        self.accounts.settings['servers'] = {'telegram': {'command':'old'}}
        new = Connector({'command':'new'})
        new.status = 'connected'
        self.sessions['telegram'] = new
        self.assertEqual(data(await self.rpc('search', query='история')), [])
        self.assertIn('error', await self.rpc('call', id='tool:telegram-list_messages', arguments={}))

    @unittest.skipUnless(shutil.which('node'), 'stdio bridge requires Node.js')
    async def test_first_profile_through_bridge(self):
        root = self.file.parent
        self.file.unlink()
        (root/'gateway.json').write_text(json.dumps({**self.accounts.settings, 'servers': {'telegram': {}}}))
        with self.assertRaises(ValueError):
            create_reader(root, 'telegram_missing')
        create_reader(root, 'telegram')
        with self.assertRaises(FileExistsError):
            create_reader(root, 'telegram')
        self.session.list_tools.return_value = ListToolsResult(tools=[
            Tool(name='get_messages', inputSchema={'type':'object'})])
        bridge = Path(__file__).parent / 'scripts/social-mcp-hub-bridge.mjs'
        proc = await asyncio.create_subprocess_exec(shutil.which('node'), str(bridge), '--reader',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env={'SOCIAL_MCP_TOKEN_FILE':str(root/'reader-token'), 'SOCIAL_MCP_URL':str(self.client.make_url(PATH))})

        async def call(name, **args):
            request = {'jsonrpc':'2.0', 'id':1, 'method':'tools/call', 'params':{'name':name, 'arguments':args}}
            proc.stdin.write((json.dumps(request)+'\n').encode())
            return json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=5))

        try:
            key = data(await call('search', query='переписка'))[0]['id']
            self.assertIn('inputSchema', data(await call('describe', id=key)))
            self.assertIn('result', await call('call', id=key, arguments={'chat_id':1}))
            self.session.call_tool.assert_awaited_once_with('get_messages', {'chat_id':1})
            self.assertIn('error', await call('call', id='tool:telegram-send_message', arguments={}))
        finally:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5)

    async def test_send_still_needs_approval(self):
        self.reader['tools'].update({'telegram-send_message':'send', 'telegram-social_send_private_text':'internal'})
        self.save()
        self.assertEqual(data(await self.rpc('search', query='internal')), [])
        args = {'chat_id':'me','message':'draft'}
        self.assertIn('error', await self.rpc('call', id='tool:telegram-social_send_private_text', arguments=args))
        receipt = await self.rpc('call', id='tool:telegram-send_message', arguments=args)
        self.assertEqual(receipt['result']['structuredContent']['status'], 'pending')
        self.session.call_tool.assert_not_awaited()

    async def test_large_catalog(self):
        summaries = {f'report_{i}': f'archive report for project {i}' for i in range(497)}
        summaries.update(list_messages='переписка история чата', search_messages='найти текст сообщения',
                         send_message='отправить сообщение')
        tools = [Tool(name=n, description=s, inputSchema={'type':'object', 'properties':{'id':{'type':'string'}}})
                 for n, s in summaries.items()]
        self.sessions.clear()
        self.sessions['fixture'] = SimpleNamespace(list_tools=AsyncMock(return_value=ListToolsResult(tools=tools)))
        self.reader['tools'] = {'fixture-'+n:s for n,s in summaries.items()}
        self.save()
        def size(reply):
            return len(json.dumps(reply['result'], ensure_ascii=False, separators=(',',':')).encode())
        full, compact = await self.rpc(path='/mcp', token='g'*40), await self.rpc()
        self.assertEqual(len(full['result']['tools']), 500)
        self.assertLess(size(compact)*50, size(full))
        cases = {'история чата':'tool:fixture-list_messages', 'найти сообщения':'tool:fixture-search_messages',
                 'отправить сообщение':'tool:fixture-send_message', 'report 270':'tool:fixture-report_270',
                 'сводка договорённости':'skill:daily', 'календарь':None}
        for query, want in cases.items():
            hits = data(await self.rpc('search', query=query))
            self.assertLessEqual(len(hits), 5)
            self.assertEqual(hits[0]['id'] if hits else None, want)
        print(f'500 tools, tools/list JSON bytes {size(full)} -> {size(compact)}, {len(cases)} queries passed')
