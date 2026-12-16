import json
import unittest
from unittest.mock import patch

import reaction_openai


class FakeResponse:
    status = 200
    content = None

    def __init__(self, result):
        self.result = result
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        raw = json.dumps(self.result).encode()
        yield raw[:10]
        yield raw[10:]


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_chatgpt_stream_uses_account_and_no_tools(self):
        seen = {}
        class Response(FakeResponse):
            async def iter_chunked(self, size):
                result = {'type': 'response.completed', 'response': {'status': 'completed', 'output': [
                    {'type': 'message', 'content': [{'type': 'output_text', 'text': '{"action":"skip"}'}]}]}}
                raw = ('data: ' + json.dumps(result) + '\n\n').encode()
                yield raw[:17]
                yield raw[17:]
        class Session:
            def __init__(self, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            def post(self, url, **kwargs):
                seen.update(url=url, request=kwargs)
                return Response({})
        with patch.object(reaction_openai, 'credentials', return_value=(
                'https://chatgpt.com/backend-api/codex/responses', 'fixture', 'account-fixture')), \
             patch.object(reaction_openai.aiohttp, 'ClientSession', Session):
            self.assertEqual(await reaction_openai.run_codex('fixture', 'boundary', {'message': 'test'}),
                             '{"action":"skip"}')
        self.assertTrue(seen['request']['json']['stream'])
        self.assertEqual(seen['request']['json']['tools'], [])
        self.assertEqual(seen['request']['headers']['ChatGPT-Account-Id'], 'account-fixture')

    async def test_tool_free_request_and_reject_unexpected_tool_call(self):
        seen = {}
        result = {'status': 'completed', 'output': [{'type': 'message', 'content': [
            {'type': 'output_text', 'text': '{"action":"skip"}'}]}]}

        class Session:
            def __init__(self, **kwargs):
                seen['session'] = kwargs
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            def post(self, url, **kwargs):
                seen.update(url=url, request=kwargs)
                return FakeResponse(result)

        with patch.object(reaction_openai, 'credentials', return_value=('https://api.openai.com/v1/responses', 'fixture', None)), \
             patch.object(reaction_openai.aiohttp, 'ClientSession', Session):
            self.assertEqual(await reaction_openai.run_codex('fixture', 'boundary', {'message': 'test'}),
                             '{"action":"skip"}')
            payload = seen['request']['json']
            self.assertEqual(payload['tools'], [])
            self.assertEqual(payload['tool_choice'], 'none')
            self.assertFalse(payload['store'])
            self.assertEqual(payload['instructions'], 'boundary')
            self.assertEqual(json.loads(payload['input']), {'message': 'test'})
            self.assertFalse(seen['request']['allow_redirects'])
            self.assertFalse(seen['session']['trust_env'])
            result['output'].append({'type': 'function_call'})
            with self.assertRaises(reaction_openai.ModelError):
                await reaction_openai.run_codex('fixture', 'boundary', {})
