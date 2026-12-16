"""Tool-free OpenAI Responses API adapter for native Windows."""
import json
from pathlib import Path

import aiohttp


class ModelError(Exception):
    pass


def credentials():
    try:
        auth = json.loads((Path.home() / '.codex/auth.json').read_text(encoding='utf-8'))
        if auth.get('auth_mode') == 'chatgpt':
            tokens = auth['tokens']
            key, account = tokens['access_token'], tokens['account_id']
            if not isinstance(account, str) or not account:
                raise ValueError
            endpoint = 'https://chatgpt.com/backend-api/codex/responses'
        else:
            key, account = auth.get('OPENAI_API_KEY'), None
            endpoint = 'https://api.openai.com/v1/responses'
        if not isinstance(key, str) or not key:
            raise ValueError
        return endpoint, key, account
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        raise ModelError('Не найдена модельная авторизация Codex') from None


async def run_codex(model, instructions, event, *, effort=None):
    endpoint, key, account = credentials()
    payload = {'model': model, 'instructions': instructions, 'input': json.dumps(event, ensure_ascii=False),
               'tools': [], 'tool_choice': 'none', 'store': False}
    if effort is not None:
        payload['reasoning'] = {'effort': effort}
    headers = {'Authorization': 'Bearer ' + key}
    if account:
        headers['ChatGPT-Account-Id'] = account
        payload['stream'] = True
        payload['input'] = [{'role': 'user', 'content': [{'type': 'input_text', 'text': payload['input']}]}]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=100), trust_env=False) as session:
            async with session.post(endpoint, json=payload, headers=headers, allow_redirects=False) as response:
                if response.status != 200:
                    raise ModelError('Не удалось получить ответ модели Codex')
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 1_000_000:
                        raise ValueError
                if account:
                    result = None
                    for block in raw.decode('utf-8').replace('\r\n', '\n').split('\n\n'):
                        data = '\n'.join(line[5:].lstrip(' ') for line in block.split('\n')
                                         if line.startswith('data:'))
                        if not data or data == '[DONE]':
                            continue
                        event_data = json.loads(data)
                        if event_data.get('type') == 'response.completed':
                            if result is not None:
                                raise ValueError
                            result = event_data['response']
                    if result is None:
                        raise ValueError
                else:
                    result = json.loads(raw)
        if result.get('status') != 'completed':
            raise ValueError
        if any(item.get('type') not in ('message', 'reasoning') for item in result['output']):
            raise ValueError
        texts = [part['text'] for item in result['output'] if item.get('type') == 'message'
                 for part in item['content'] if part.get('type') == 'output_text']
        if len(texts) != 1 or not isinstance(texts[0], str):
            raise ValueError
        return texts[0]
    except (aiohttp.ClientError, TimeoutError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        raise ModelError('Не удалось получить корректный ответ модели Codex') from None
