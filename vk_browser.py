"""Read the owner of the dedicated VK browser profile through agent-browser."""
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from browser_profile import BrowserProfile, BrowserUnavailable, _run
from panel import private_json

MARKER = 'vk-browser.json'
PROFILE = 'VK-browser-pilot'
HOSTS = {'vk.ru', 'id.vk.ru'}
FEED = 'https://vk.ru/feed'
# Only first-party navigation links identify the owner. Never inspect posts, messages, or browser storage.
IDENTITY_JS = r"""(() => {
    if (location.origin !== 'https://vk.ru') return null;
    const link = key => document.querySelector('nav #' + key + ' a[href]');
    const page = link('l_pr'), photos = link('l_ph'), audio = link('l_aud');
    if (![page, photos, audio].every(a => a && a.origin === location.origin)) return null;
    const uid = photos.pathname.match(/^\/photos([1-9][0-9]*)$/)?.[1];
    if (!uid || audio.pathname !== '/audios' + uid || !/^\/[A-Za-z0-9_.-]+$/.test(page.pathname)) return null;
    return {user_id: uid, profile_url: page.origin + page.pathname};
})()"""
# A newly-loaded VK feed must explicitly ask for sign-in. Timeouts and unknown page layouts do not confirm logout.
SIGNED_OUT_JS = r"""(() => {
    if (!['https://vk.ru','https://id.vk.ru'].includes(location.origin)) return false;
    if (location.origin === 'https://vk.ru' && !['/', '/login', '/feed'].includes(location.pathname)) return false;
    if (document.querySelector('nav #l_pr a[href]')) return false;
    return [...document.querySelectorAll('form input[type="tel"],form input[autocomplete="username"]')]
        .some(field => field.getClientRects().length > 0 && !field.disabled);
})()"""


EDGE = BrowserProfile(PROFILE, 'https://vk.ru/', 'social-mcp-hub-vk',
                      Path.home() / '.local/state/social-mcp-hub/browsers')


async def _browser(pair=False):
    return await EDGE.browser(pair)


async def _command(browser, *args):
    data = json.loads(await _run(*browser, *args))
    if not data.get('success'):
        raise BrowserUnavailable('VK browser command unavailable')
    return data['data']


async def _tab(browser):
    tabs = (await _command(browser, 'tab', 'list'))['tabs']
    for tab in sorted(tabs, key=lambda t: not t.get('active')):
        loc = urlsplit(tab.get('url', ''))
        if tab.get('type') == 'page' and loc.scheme == 'https' and loc.netloc in HOSTS:
            if not tab.get('active'):
                await _command(browser, 'tab', tab['tabId'])
            return
    await _command(browser, 'tab', 'new', FEED)


async def _fresh_feed(browser):
    # Keep the user's interactive tabs intact, and never authenticate against an old DOM.
    label = 'social-hub-check'
    tabs = (await _command(browser, 'tab', 'list'))['tabs']
    existing = next((tab for tab in tabs if tab.get('label') == label), None)
    if existing is None:
        await _command(browser, 'tab', 'new', '--label', label, FEED)
    else:
        await _command(browser, 'tab', label)
        if existing.get('url') == FEED:
            await _command(browser, 'reload')
        else:
            await _command(browser, 'open', FEED)


async def _identity(browser):
    value = (await _command(browser, 'eval', IDENTITY_JS)).get('result')
    if not isinstance(value, dict):
        return None
    if (not re.fullmatch(r'[1-9][0-9]*', str(value.get('user_id', ''))) or
            not re.fullmatch(r'https://vk\.ru/[A-Za-z0-9_.-]+', str(value.get('profile_url', '')))):
        raise BrowserUnavailable('Unrecognized VK profile')
    return {'user_id': value['user_id'], 'profile_url': value['profile_url']}


async def _wait_identity(browser, seconds):
    end = time.monotonic() + seconds
    while True:
        identity = await _identity(browser)
        if identity or time.monotonic() >= end:
            return identity
        await asyncio.sleep(1)


async def login(directory):
    async with EDGE.lock():
        try:
            browser = await _browser(pair=True)
            await _tab(browser)
            # Sign-in may open a VK ID tab and redirect back to the feed in another one.
            while True:
                identity = await _wait_identity(browser, 3)
                if identity:
                    private_json(Path(directory) / MARKER, {'profile': PROFILE, 'user_id': identity['user_id']})
                    return
                await _tab(browser)
        finally:
            if not EDGE.window.exists():
                await EDGE.launch('Close')


def _binding(directory):
    marker = json.loads((Path(directory) / MARKER).read_text())
    if marker.get('profile') != PROFILE or not re.fullmatch('[1-9][0-9]*', str(marker.get('user_id', ''))):
        raise BrowserUnavailable('Invalid VK browser link')
    return marker


async def get_me(directory):
    binding = _binding(directory)
    if binding.get('revoked'):
        raise BrowserUnavailable('VK browser link revoked')
    browser = await _browser()
    await _fresh_feed(browser)
    identity = await _wait_identity(browser, 5)
    if not identity or identity['user_id'] != binding['user_id']:
        EDGE.signin.touch()
        raise BrowserUnavailable('VK browser sign-in required for the linked account')
    EDGE.signin.unlink(missing_ok=True)
    return identity


async def revoke(directory):
    async with EDGE.lock():
        binding = _binding(directory)
        if binding.get('revoked'):
            return
        browser = await _browser()
        await _fresh_feed(browser)
        for _ in range(8):
            if await _identity(browser):
                break
            if (await _command(browser, 'eval', SIGNED_OUT_JS)).get('result') is True:
                private_json(Path(directory) / MARKER, {**binding, 'revoked': True})
                return
            await asyncio.sleep(1)
        raise BrowserUnavailable('Выйдите из VK в выделенном окне Edge и повторите проверку выхода.')


# All actions run against a tab reserved for the hub. Recheck origin, account navigation
# and chat header in the same JS task as each composer action, including the final click.
_SELF_JS = r"""
const saved = document.querySelector('.ConvoMain .ConvoHeader');
const heading = saved?.querySelector('h2.ConvoTitle__author');
const peerLink = saved?.querySelector('a.ConvoHeader__info');
if (location.pathname !== '/im' || location.search !== '?sel=' + owner ||
    !['Избранное','Saved Messages','Favorites'].includes(heading?.textContent.trim()) ||
    peerLink?.href !== identity.profile_url) return null;
const composer = document.querySelector('.ConvoMain .ConvoComposer');
const input = composer?.querySelector('[data-testid="vkme_composer_input"]');
const send = composer?.querySelector('button[data-testid="vkme_composer_send"]');
const clean = () => composer && ![...composer.children].some(e =>
    !e.matches('.ConvoComposer__inputPanel') && e.getClientRects().length && (e.textContent.trim() || e.querySelector('img,video,button'))) &&
    !composer.querySelector('[class*="__attachment"],[class*="__reply"],[class*="__forward"]');
"""
_ROWS_JS = r"""
const messages = [];
for (const article of document.querySelectorAll('.ConvoHistory article.ConvoHistory__messageBlock')) {
    const id = article.closest('[data-itemkey]')?.dataset.itemkey;
    const text = article.querySelector('[data-testid="vkme_message_text"]');
    if (/^[1-9][0-9]*$/.test(id) && text) messages.push({id, text:text.innerText});
}
"""
_CONTACTS_JS = r"""
const section = [...document.querySelectorAll('h1')].find(e =>
    /^(все друзья|all friends)$/i.test(e.textContent.trim()))?.closest('section');
if (location.pathname !== '/friends' || !section) return null;
const contacts = [];
for (const a of section.querySelectorAll('a[data-user-id]')) {
    if (contacts.length >= limit) break;
    if (a.origin === location.origin && /^[1-9][0-9]*$/.test(a.dataset.userId) && a.innerText.trim())
        contacts.push({id:a.dataset.userId, name:a.innerText.trim(), profile_url:a.origin + a.pathname});
}
return {contacts};
"""


async def _eval_bound(browser, owner, body, *, params=None, self_chat=True):
    script = ('(() => {const owner=' + json.dumps(owner) + '; const identity=' + IDENTITY_JS +
              '; if(identity?.user_id !== owner) return null; const {limit,text}=' +
              json.dumps(params or {}) + ';' + (_SELF_JS if self_chat else '') + body + '})()')
    data = json.loads(await _run(*browser, 'eval', '--stdin', input_data=script.encode()))
    if not data.get('success'):
        raise BrowserUnavailable('VK browser command unavailable')
    return data['data'].get('result')


async def _social_page(directory, *, friends=False):
    binding = _binding(directory)
    if binding.get('revoked'):
        raise BrowserUnavailable('VK browser link revoked')
    owner = binding['user_id']
    browser = await _browser()
    label = 'social-hub-friends' if friends else 'social-hub-saved'
    url = 'https://vk.ru/friends' if friends else 'https://vk.ru/im?sel=' + owner
    tabs = (await _command(browser, 'tab', 'list'))['tabs']
    target = next((tab for tab in tabs if tab.get('label') == label), None)
    if target is None:
        await _command(browser, 'tab', 'new', '--label', label, url)
    else:
        await _command(browser, 'tab', label)
        if target.get('url') != url:
            await _command(browser, 'open', url)
    return browser, owner


async def _ready(browser, owner, body, **kwargs):
    for _ in range(12):
        result = await _eval_bound(browser, owner, body, **kwargs)
        if result is not None:
            EDGE.signin.unlink(missing_ok=True)
            return result
        await asyncio.sleep(.4)
    if (await _command(browser, 'eval', SIGNED_OUT_JS)).get('result') is True:
        EDGE.signin.touch()
    raise BrowserUnavailable('VK did not confirm the linked account or requested page')


async def _rows(browser, owner):
    rows = await _ready(browser, owner, _ROWS_JS + "return document.querySelector('.ConvoHistory') ? messages : null;")
    # Virtual lists can render overlapping rows. IDs are decimal strings on the wire.
    by_id = {int(row['id']): row for row in rows}
    return [by_id[key] for key in sorted(by_id)]


def _events(rows, after, limit):
    if not after:
        return {'cursor': rows[-1]['id'] if rows else '0', 'events': [], 'gap': False}
    if not re.fullmatch(r'0|[1-9][0-9]{0,19}', after):
        raise ValueError('Invalid event cursor')
    newer = [row for row in rows if int(row['id']) > int(after)][:limit]
    return {'cursor': newer[-1]['id'] if newer else after,
            'events': [dict(type='message_visible', **row) for row in newer],
            'gap': bool(rows and after != '0' and int(after) < int(rows[0]['id']))}


async def _send_self(directory, text):
    if os.environ.get('VK_SELF_SEND') != '1':
        raise ValueError('Writing to VK Saved Messages is disabled')
    if not text.strip() or len(text) > 1024 or any(ord(char) < 32 for char in text):
        raise ValueError('Expected one line of plain text, up to 1024 characters')
    browser, owner = await _social_page(directory)
    before = await _rows(browser, owner)
    cursor = int(before[-1]['id']) if before else 0
    args = {'text': text}
    staged = await _eval_bound(browser, owner, """
        if (!clean() || !input?.isContentEditable || input.textContent || input.querySelector('img') ||
            !send?.classList.contains('ConvoComposer__sendButton--mic')) return false;
        input.focus();
        return document.execCommand('insertText', false, text) && input.innerText === text;
        """, params=args)
    if not staged:
        raise BrowserUnavailable('Unverified or occupied VK composer. Nothing sent.')
    try:
        # Never retry this action: losing the response cannot distinguish a click from a lost reply.
        clicked = await _eval_bound(browser, owner, """
            if (!clean() || !input?.isContentEditable || input.innerText !== text || !send || send.disabled ||
                !/^(отправить( сообщение)?|send( message)?)$/i.test(send.getAttribute('aria-label') || '')) return false;
            send.click(); return true;
            """, params=args)
        if not clicked:
            # Remove our draft only if the untouched, exact text still belongs to the self composer.
            cleared = await _eval_bound(browser, owner, """
                if (!clean() || !input?.isContentEditable || input.innerText !== text) return false;
                const range = document.createRange();
                range.selectNodeContents(input);
                input.focus();
                const selection = window.getSelection();
                selection.removeAllRanges(); selection.addRange(range);
                return document.execCommand('delete') && !input.innerText.trim();
                """, params=args)
            return {'status': 'not_sent', 'id': None, 'draft_may_remain': not cleared}
        for _ in range(12):
            rows = await _rows(browser, owner)
            matches = [r for r in rows if int(r['id']) > cursor and r['text'] == text]
            if len(matches) == 1:
                return {'status': 'confirmed', 'id': matches[0]['id']}
            await asyncio.sleep(.4)
    except Exception:
        pass
    return {'status': 'unknown', 'id': None}


def main():
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations
    if len(sys.argv) != 3 or sys.argv[1] != 'serve':
        raise SystemExit('usage: vk_browser.py serve DIRECTORY')
    directory = Path(sys.argv[2])
    async def check():
        async with EDGE.lock():
            await get_me(directory)
    asyncio.run(check())
    server = MCPServer('vk')

    @server.tool(name='get_me', annotations=ToolAnnotations(readOnlyHint=True))
    async def own_profile() -> dict[str, str]:
        """Получить ID и ссылку своего профиля VK в выделенном браузере."""
        async with EDGE.lock():
            return await get_me(directory)

    from typing import Annotated, Any
    from pydantic import Field
    limit_type = Annotated[int, Field(ge=1, le=50)]
    read = ToolAnnotations(readOnlyHint=True)

    @server.tool(annotations=read)
    async def list_contacts(limit: limit_type = 10) -> dict[str, Any]:
        """Read a bounded list of friends on the linked user's VK friends page."""
        async with EDGE.lock():
            browser, owner = await _social_page(directory, friends=True)
            return await _ready(browser, owner, _CONTACTS_JS, params={'limit': limit}, self_chat=False)

    @server.tool(annotations=read)
    async def self_history(limit: limit_type = 20) -> dict[str, Any]:
        """Read the latest loaded text messages in the owner's Saved Messages."""
        async with EDGE.lock():
            return {'messages': (await _rows(*await _social_page(directory)))[-limit:]}

    @server.tool(annotations=read)
    async def self_events(after_id: str = '', limit: limit_type = 20) -> dict[str, Any]:
        """Poll visible text additions to Saved Messages. Empty cursor sets a baseline; gap means older rows left the window."""
        async with EDGE.lock():
            return _events(await _rows(*await _social_page(directory)), after_id, limit)

    if os.environ.get('VK_SELF_SEND') == '1':
        @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False))
        async def send_self(text: str) -> dict[str, Any]:
            """Send one line of plain text to the verified owner’s Saved Messages. Never retry an unknown result."""
            async with EDGE.lock():
                return await _send_self(directory, text)

    server.run()


if __name__ == '__main__':
    main()
