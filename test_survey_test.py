import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent

from gateway import Gateway
from reactions import Reactions
from survey_test import template


class SurveyTestFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.sent = []

        async def send(name, args):
            self.assertIn(name, ('social_send_private_text_tracked', 'social_send_private_text'))
            self.assertEqual(args['chat_id'], 77)
            self.sent.append(args['message'])
            if name.endswith('_tracked'):
                return CallToolResult(content=[], structuredContent={'status':'sent','message_id':len(self.sent)})
            return CallToolResult(content=[TextContent(type='text', text='Message sent successfully.')])

        self.tg = SimpleNamespace(status='connected', tool_names={'send_message','social_send_private_text',
                                                                'social_send_private_text_tracked'},
                                  call_tool=AsyncMock(side_effect=send))
        accounts = SimpleNamespace(lock=asyncio.Lock(), settings={'accounts': {'telegram': 'exact'}})
        self.gw = Gateway('ordinary', {'telegram':self.tg}, accounts, journal_path=home/'journal',
                          admin_token='owner', reactions=Reactions(home/'reactions'))
        self.store = self.gw.expectations
        self.run_id = 'abcd'*8
        self.client = TestClient(TestServer(self.gw.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.store.create('proof','exact','telegram','77','77','previous')
        self.store.delivery('proof','sent',sent_at=10,message_id='25')
        self.store.inbound('exact','telegram','77','77','26','sent',11)

    async def test_authenticated_run_and_replies(self):
        args = {'run_id': self.run_id,'proof_id':'proof'}
        async def start(token):
            return await self.client.post('/api/survey-test/start', headers={'Authorization':'Bearer '+token}, json=args)
        self.assertEqual((await start('ordinary')).status, 401)
        self.assertEqual((await start('owner')).status, 200)
        survey = self.gw.survey_test
        with self.assertRaises(ValueError):
            survey.start('proof', 'ab'*16)
        await survey.tick(self.gw)
        self.assertEqual((await start('owner')).status, 200)
        import time
        for stage, answer in [('feedback','Отлично'), ('consultation','Нет, спасибо')]:
            self.assertEqual(survey.status(self.run_id)['stage'], stage)
            self.assertEqual(self.store.inbound('exact','telegram','66','66','30','Хорошо',time.time())['status'],'unmatched')
            incoming = self.store.inbound('exact','telegram','77','77',stage,answer,time.time())
            self.assertEqual(incoming['status'],'matched')
            await survey.tick(self.gw)
            await survey.tick(self.gw)
        self.assertEqual(survey.status(self.run_id)['status'],'completed')
        self.assertEqual(self.sent,[template('feedback'),template('consultation'),template('declined')])
        self.assertEqual(self.gw.policy.mode('exact'),'confirm_each')
        self.assertFalse(self.gw.policy.pending())
        self.assertFalse(self.store.pending_dispatches())

    async def test_owner_can_stop_an_open_survey(self):
        survey = self.gw.survey_test
        survey.start('proof', self.run_id)
        await survey.tick(self.gw)
        response = await self.client.post('/api/survey-test/cancel', headers={'Authorization': 'Bearer owner'},
                                          json={'run_id': self.run_id})
        self.assertEqual((await response.json())['status'], 'cancelled')
        self.assertFalse(self.store.has_interest('exact', 'telegram', '77', '77'))
        await survey.tick(self.gw)
        self.assertEqual(len(self.sent), 1)

    async def test_unknown_send_is_never_replayed(self):
        survey = self.gw.survey_test
        survey.start('proof', self.run_id)
        self.tg.call_tool.side_effect=TimeoutError()
        await survey.tick(self.gw)
        await survey.tick(self.gw)
        self.assertEqual(self.tg.call_tool.await_count,1)
        self.assertEqual(survey.status(self.run_id)['status'],'unknown')
