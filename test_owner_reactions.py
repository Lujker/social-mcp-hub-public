import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from gateway import Gateway
from owner_reactions import load_owner_token
from reactions import Reactions


@unittest.skipUnless(os.name == 'nt', 'NTFS credentials')
class WindowsOwnerTokenTests(unittest.TestCase):
    def test_owner_token_rejects_shared_acl(self):
        import win32security as security

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            descriptor = security.GetFileSecurity(tmp, security.OWNER_SECURITY_INFORMATION)
            private_acl = security.ACL()
            private_acl.AddAccessAllowedAceEx(security.ACL_REVISION, 3, 0x1F01FF,
                                              descriptor.GetSecurityDescriptorOwner())
            security.SetNamedSecurityInfo(tmp, security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION |
                                          security.PROTECTED_DACL_SECURITY_INFORMATION, None, None, private_acl, None)
            token = load_owner_token(directory)
            self.assertTrue(token)
            self.assertEqual(token, load_owner_token(directory))
            path = str(directory / 'reaction-owner-token')
            descriptor = security.GetFileSecurity(path, security.DACL_SECURITY_INFORMATION)
            acl = descriptor.GetSecurityDescriptorDacl()
            acl.AddAccessAllowedAce(security.ACL_REVISION, 1, security.CreateWellKnownSid(security.WinWorldSid))
            security.SetNamedSecurityInfo(path, security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION,
                                          None, None, acl, None)
            with self.assertRaisesRegex(ValueError, 'Unsafe reaction owner token file'):
                load_owner_token(directory)


class OwnerRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.store = Reactions(home / 'reactions.sqlite3')
        self.profile = '1'*16
        accounts = SimpleNamespace(settings={'accounts': {'telegram': self.profile}}, lock=asyncio.Lock())
        self.session = SimpleNamespace(status='connected', tool_names={'social_reply_to_event'}, call_tool=AsyncMock())
        owner = load_owner_token(home)
        self.assertEqual((home / 'reaction-owner-token').stat().st_mode & 0o777, 0o600)
        self.assertEqual(load_owner_token(home), owner)
        self.owner = owner
        self.gateway = Gateway('ordinary', {'telegram': self.session}, accounts, journal_path=home/'journal',
                               owner_token=owner, admin_token='panel', reactions=self.store)
        self.client = TestClient(TestServer(self.gateway.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def rpc(self, method, params, *, token=None, url='/owner/mcp'):
        return await self.client.post(url, headers={'Authorization': 'Bearer '+(token or self.owner)},
                                      json=dict(jsonrpc='2.0', id=1, method=method, params=params))

    async def call(self, name, args):
        return await (await self.rpc('tools/call', {'name': name, 'arguments': args})).json()

    async def test_owner_plane_is_distinct_and_rules_default_off(self):
        for token in ('ordinary','panel'):
            self.assertEqual((await self.rpc('tools/list', {}, token=token)).status,401)
        self.assertEqual((await self.rpc('tools/list', {}, url='/mcp')).status,401)
        spoof = dict(name='reaction_set_rule', arguments={'is_owner': True})
        self.assertIn('error', await (await self.rpc('tools/call',spoof,token='ordinary',url='/mcp')).json())
        self.assertIn('error', await self.call('telegram-send_message', {}))
        self.assertEqual((await self.client.get('/api/sends/policy',headers={
            'Authorization':'Bearer '+self.owner})).status,401)
        agent = dict(id='project-agent',name='Project',backend='dsh',model='deepseek-flash',
                     owner_instructions='Reply briefly.')
        self.assertIn('result', await self.call('reaction_save_agent', dict(agent, private_terms=['never-return-this'])))
        self.assertEqual(self.store.rules(), [])
        args = dict(account=self.profile,kind='dm',runner=agent['id'],chat_id='25',action='reply')
        self.assertFalse((await self.call('reaction_set_rule',args))['result']['structuredContent']['enabled'])
        self.assertTrue((await self.call('reaction_set_rule',dict(args,enabled=True)))['result']['structuredContent']['enabled'])
        self.assertTrue(self.store.rules()[0]['require_confirmation'])
        self.assertIn('error',await self.call('reaction_set_rule',dict(args,account='a'*16, enabled=True)))
        state = (await self.call('reaction_status',{}))['result']['structuredContent']
        self.assertIn(dict(agent, effort='medium', working_directory='/work', boundary_instructions='', allow_history=False, document_scopes=[]), state['agents'])
        self.assertIn('result', await self.call('reaction_remove_agent', {'id':agent['id']}))
        self.assertFalse(self.store.rules()[0]['enabled'])

    async def test_owner_assigns_exact_file_and_releases_workspace(self):
        doc = self.store.path.parent / 'faq.md'
        doc.write_text('Team FAQ')
        workspace = dict(id='team', name='Team', document_scopes=[
            dict(kind='file', alias='faq', path=str(doc), operations=['read'])])
        self.assertIn('result', await self.call('reaction_save_workspace', workspace))
        rule = dict(account=self.profile, kind='mention', runner='dsh', chat_id='-2',
                    action='draft', enabled=True, workspace_id='team')
        self.assertIn('result', await self.call('reaction_set_rule', rule))
        state = (await self.call('reaction_status', {}))['result']['structuredContent']
        self.assertEqual(state['rules'][0]['workspace_id'], 'team')
        self.assertEqual(state['workspaces'][0]['document_scopes'][0]['kind'], 'file')
        self.assertIn('error', await self.call('reaction_remove_workspace', {'id': 'team'}))
        self.assertIn('result', await self.call('reaction_set_rule', dict(rule, workspace_id='')))
        self.assertIn('result', await self.call('reaction_remove_workspace', {'id': 'team'}))

    async def test_disabling_pending_rule_makes_owner_decision_stale(self):
        self.store.rule(self.profile,'dm','dsh',True,'25','reply')
        self.store.ingest(self.profile,'dm','25','46','fixture')
        await self.store.once(dispatch=AsyncMock(return_value='reply'), deliver=self.gateway.reply_to_event)
        [pending] = self.gateway.policy.pending()
        self.store.rule(self.profile,'dm','dsh',False,'25','reply')
        result = await self.client.post('/api/sends/decision',headers={'Authorization':'Bearer panel'},
                                      json={'id':pending['id'],'decision':'approve'})
        self.assertEqual((await result.json())['status'],'stale')
        self.session.call_tool.assert_not_awaited()

    async def test_reaction_uses_only_event_and_current_rule_and_global_switch(self):
        event=dict(account=self.profile,kind='dm',chat_id='42',message_id='12',require_confirmation=False)
        for i,(account_mode,allow,require,source_requires,expected) in enumerate([
            ('confirm_each',True,False,False,'sent'),('autonomous',False,False,False,'pending'),
            ('autonomous',True,True,False,'pending'),('autonomous',True,False,True,'pending'),
            ('autonomous',True,False,False,'sent')]):
            self.gateway.policy.set_mode(self.profile,account_mode)
            self.store.set_allow_autonomous(allow)
            self.store.rule(self.profile,'dm','dsh',True,'42','reply',require_confirmation=require)
            event.update(operation_id=f'{i+1:032x}',require_confirmation=source_requires)
            self.session.call_tool.return_value.model_dump = lambda **_: {
                'structuredContent':{'status':'sent','message_id': 52}, 'content':[]}
            self.assertEqual((await self.gateway.reply_to_event(event,'text'))[0],expected)
        self.assertEqual(self.session.call_tool.await_count,2)
