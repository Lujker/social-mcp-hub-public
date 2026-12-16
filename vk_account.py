"""VK ID authorization-code + PKCE, read-only MCP profile tool.

Protocol reference: https://github.com/VKCOM/vkid-web-sdk/blob/master/src/auth/auth.ts
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp

from panel import private_json

VK_ID = 'https://id.vk.ru'


def begin_login(client_id, redirect_uri):
    client_id = str(client_id)
    if not re.fullmatch(r'[1-9][0-9]{0,15}', client_id):
        raise ValueError('Ожидается числовой ID приложения VK ID.')
    parsed = urlsplit(redirect_uri)
    if (parsed.scheme not in {'http', 'https'} or parsed.hostname not in {'localhost', '127.0.0.1', '::1'}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or not parsed.path or parsed.path == '/'):
        raise ValueError('Укажите зарегистрированный в VK ID адрес возврата на localhost.')
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    flow = dict(client_id=client_id, redirect_uri=redirect_uri, state=secrets.token_urlsafe(32),
                code_verifier=verifier)
    params = dict(client_id=client_id, redirect_uri=redirect_uri, response_type='code',
                  state=flow['state'], code_challenge=challenge, code_challenge_method='S256')
    return VK_ID + '/authorize?' + urlencode(params), flow


class VKError(RuntimeError):
    def __init__(self, code='vk_error'):
        self.code = code
        super().__init__('VK ID не подтвердил запрос.')


async def _post(method, params, form):
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(VK_ID + '/oauth2/' + method, params=params, data=form, allow_redirects=False) as res:
                body = await res.json(content_type=None)
                if isinstance(body, dict) and 'error' in body:
                    code = body['error']
                    raise VKError(code if code in ('invalid_token', 'invalid_grant') else 'vk_error')
                if res.status != 200 or not isinstance(body, dict):
                    raise VKError()
                return body
    except (aiohttp.ClientError, TimeoutError, ValueError):
        raise VKError() from None


def _tokens(config, response, state):
    if (response.get('state') != state or not isinstance(response.get('access_token'), str)
            or not response['access_token'] or not isinstance(response.get('refresh_token'), str)
            or not response['refresh_token'] or not re.fullmatch(r'[1-9][0-9]*', str(response.get('user_id')))
            or type(response.get('expires_in')) is not int or response['expires_in'] <= 0):
        raise VKError()
    return {**config, 'access_token': response['access_token'], 'refresh_token': response['refresh_token'],
            'user_id': str(response['user_id']), 'expires_at': time.time() + response['expires_in']}


async def _profile(session):
    info = await _post('user_info', {'client_id': session['client_id']}, {'access_token': session['access_token']})
    user = info.get('user')
    if not isinstance(user, dict) or str(user.get('user_id')) != session['user_id']:
        raise VKError()
    return {k: user[k] for k in ('user_id', 'first_name', 'last_name') if k in user}


async def finish_login(directory, flow, callback_url):
    callback = urlsplit(callback_url)
    query = parse_qs(callback.query, max_num_fields=24)
    if (callback._replace(query='').geturl() != flow['redirect_uri']
            or query.get('state') != [flow['state']] or 'error' in query
            or any(len(query.get(k, [])) != 1 for k in ('code', 'device_id'))):
        raise ValueError('Неверный адрес возврата VK ID или попытка входа истекла.')
    config = {k: flow[k] for k in ('client_id', 'redirect_uri')}
    config['device_id'] = query['device_id'][0]
    params = dict(config, state=flow['state'], grant_type='authorization_code', code_verifier=flow['code_verifier'])
    response = await _post('auth', params, {'code': query['code'][0]})
    session = _tokens(config, response, flow['state'])
    await _profile(session)
    private_json(Path(directory) / 'vk.json', session)


async def _refresh(path, session):
    config = {k: session[k] for k in ('client_id', 'device_id', 'redirect_uri')}
    state = secrets.token_urlsafe(32)
    response = await _post('auth', dict(config, state=state, grant_type='refresh_token'),
                           {'refresh_token': session['refresh_token']})
    updated = _tokens(config, response, state)
    if updated['user_id'] != session['user_id']:
        raise VKError()
    private_json(path, updated)
    return updated


async def _access(path):
    session = json.loads(path.read_text())
    if session['expires_at'] <= time.time() + 30:
        session = await _refresh(path, session)
    return session


async def _authenticated(directory, operation):
    path = Path(directory) / 'vk.json'
    session = await _access(path)
    try:
        return await operation(session)
    except VKError as exc:
        if exc.code != 'invalid_token':
            raise
    return await operation(await _refresh(path, session))


async def get_me(directory):
    return await _authenticated(directory, _profile)


async def revoke(directory):
    path = Path(directory) / 'vk.json'
    if json.loads(path.read_text()).get('revoked') is True:
        return

    async def logout(session):
        response = await _post('logout', {'client_id': session['client_id']}, {'access_token': session['access_token']})
        if response.get('response') != 1:
            raise VKError()

    await _authenticated(directory, logout)
    private_json(path, {'revoked': True})


def main():
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations
    if len(sys.argv) != 3 or sys.argv[1] != 'serve':
        raise SystemExit('usage: vk_account.py serve DIRECTORY')
    os.umask(0o077)
    directory = Path(sys.argv[2])
    if not (directory / 'vk.json').is_file():
        raise SystemExit('VK ID session is missing')
    asyncio.run(get_me(directory))
    server = MCPServer('vk')
    lock = asyncio.Lock()

    @server.tool(name='get_me', annotations=ToolAnnotations(readOnlyHint=True))
    async def own_profile() -> dict:
        """Получить ID и имя владельца подключённого аккаунта VK ID."""
        async with lock:
            return await get_me(directory)

    server.run()


if __name__ == '__main__':
    main()
