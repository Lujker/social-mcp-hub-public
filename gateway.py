"""Local MCP tool gateway. Configuration and credentials live outside Git."""
import asyncio
import hmac
import profile_catalog
from account_files import read_account_json
import json
import logging
import os
import signal
import sqlite3
import re
import tempfile
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from account_logout import revoke_session
from owner_reactions import TOOLS as OWNER_TOOLS, configure, load_owner_token
from max_ids import expose_id_inputs, expose_result_ids, upstream_ids
from scheduled_tasks import PROFITABILITY_TASK, profitability_destination
from expectations import Expectations
from survey_test import SurveyTest
from task_dialog import TaskDialogs, pinned_participants, with_profile
from telegram_policy import PUBLIC_TOOLS, SEND_TOOLS, TelegramPolicy, outgoing_args, queued_request

CONFIG = Path.home() / '.config/social-mcp-hub'
JOURNAL = Path.home() / '.local/state/social-mcp-hub/operations.jsonl'


class JournalUnavailable(Exception):
    pass


class OutcomeUnknown(Exception):
    pass


class StaleScheduledRun(Exception):
    pass


class BrowserLogoutUnconfirmed(Exception):
    pass


def uses_vk_browser(config):
    return config.get('args', [])[:2] == [str(Path(__file__).with_name('vk_browser.py')), 'serve']


def max_chat_allowed(env, chat, *, wider=False):
    def scope(key):
        return {item.strip() for item in env.get(key, '').split(',') if item.strip()}

    read, deny, write = (scope(key) for key in ('MAX_READ_CHATS', 'MAX_DENY_CHATS', 'MAX_WRITE_CHATS'))
    return (chat is not None and str(env.get('MAX_READ_ONLY', 'true')).lower() in ('false', '0')
            and str(chat) not in deny and (not read or str(chat) in read)
            and (str(chat) in write or wider and env.get('SOCIAL_HUB_MAX_SEND_CHATS') == '*'
                 or write == {'*'} and env.get('SOCIAL_HUB_MAX_TEXT_ONLY') != '1'))


def result_object(result):
    payload = result.get('structuredContent')
    if payload is None:
        # Older FastMCP serializes returned dictionaries as a single JSON text block.
        blocks = result.get('content', [])
        if len(blocks) != 1 or blocks[0].get('type') != 'text':
            return {}
        try:
            payload = json.loads(blocks[0]['text'])
        except (ValueError, KeyError, TypeError, RecursionError):
            return {}
    return payload if isinstance(payload, dict) else {}


class Connector:
    """One task owns the stdio process and its session throughout reconnects."""
    def __init__(self, config):
        self.config = config
        # Apply hub compatibility to existing and newly saved pinned MAX profiles at launch.
        max_cli = Path(__file__).parent / '.venv/bin/max-mcp'
        if config.get('command') == str(max_cli):
            python = (Path(__file__).parent / '.venv/Scripts/python.exe' if os.name == 'nt'
                      else max_cli.with_name('python'))
            config = {**config, 'command': str(python),
                      'args': [str(Path(__file__).with_name('max_launcher.py')), *config.get('args', [])]}
        self.launch_config = config
        self.session = None
        self.status = 'connecting'
        self.failed = asyncio.Event()
        self.tool_names = set()

    async def run(self):
        while True:
            self.status = 'connecting'
            self.failed.clear()
            try:
                async with AsyncExitStack() as stack:
                    errlog = stack.enter_context(open(os.devnull, 'w'))
                    read, write = await stack.enter_async_context(stdio_client(
                        StdioServerParameters(**self.launch_config), errlog=errlog))
                    session = await stack.enter_async_context(ClientSession(read, write, read_timeout_seconds=130))
                    async with asyncio.timeout(45):
                        await session.initialize()
                        page = await session.list_tools()
                        self.tool_names = {tool.name for tool in page.tools}
                    self.session, self.status = session, 'connected'
                    while not self.failed.is_set():
                        try:
                            await asyncio.wait_for(self.failed.wait(), 10)
                        except TimeoutError:
                            async with asyncio.timeout(10):
                                await session.send_ping()
                    self.session = None
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self.session = None
                self.status = 'disconnected'
            await asyncio.sleep(2)

    async def invoke(self, method, *args, **kwargs):
        session = self.session
        if session is None:
            raise RuntimeError('Connector unavailable')
        try:
            return await getattr(session, method)(*args, **kwargs)
        except Exception:
            self.session = None
            self.status = 'disconnected'
            self.failed.set()
            # Never retry a call: its side effect might already have happened.
            raise

    async def list_tools(self, **kwargs):
        page = await self.invoke('list_tools', **kwargs)
        self.tool_names.update(tool.name for tool in page.tools)
        return page

    async def call_tool(self, name, arguments):
        return await self.invoke('call_tool', name, arguments)


class Accounts:
    def __init__(self, path, state=None):
        self.path = Path(path)
        self.state = state or Path.home() / '.local/state/social-mcp-hub-panel'
        self.settings = json.loads(self.path.read_text())
        self.sessions = {name: Connector(config) for name, config in self.settings['servers'].items()}
        self.tasks = {}
        self.lock = asyncio.Lock()

    def start(self, name):
        if name in self.settings.get('logout_pending', []):
            self.sessions[name].status = 'logout_pending'
            return
        self.tasks[name] = asyncio.create_task(self.sessions[name].run())

    async def stop(self, name):
        task = self.tasks.pop(name, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        for name in list(self.tasks):
            await self.stop(name)

    def save(self):
        fd, temporary = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(self.settings, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    async def logout(self, name):
        async with self.lock:
            if not isinstance(name, str) or name not in self.sessions:
                raise ValueError()
            config = self.sessions[name].config
            account_id = self.settings.get('accounts', {}).get(name)
            directory = self.state / account_id if account_id else None
            browser = uses_vk_browser(config)
            pending = self.settings.setdefault('logout_pending', [])
            if browser and name not in pending:
                # The owner signs out on vk.ru. A premature confirmation keeps the connector usable.
                from vk_browser import revoke
                try:
                    async with asyncio.timeout(60):
                        await revoke(directory)
                except Exception:
                    raise BrowserLogoutUnconfirmed from None
            if name not in pending:
                pending.append(name)
                try:
                    self.save()
                except BaseException:
                    pending.remove(name)
                    raise
            await self.stop(name)
            self.sessions[name].status = 'logout_pending'
            if not browser:
                async with asyncio.timeout(60):
                    await revoke_session(name.split('_')[0], config, directory)
            # Keep the tombstone until persistence succeeds; never restart a revoked key.
            previous = json.loads(json.dumps(self.settings))
            if account_id:
                self.settings.setdefault('revoked_accounts', []).append(account_id)
            del self.settings['servers'][name]
            self.settings.get('accounts', {}).pop(name, None)
            self.settings['logout_pending'].remove(name)
            try:
                self.save()
            except BaseException:
                self.settings = previous
                raise
            del self.sessions[name]
            if directory:
                # Metadata removal makes a revoked saved session unavailable to retry.
                (directory / 'account.json').unlink(missing_ok=True)
                (directory / 'telegram.json').unlink(missing_ok=True)
                (directory / 'max' / 'session.json').unlink(missing_ok=True)
                if name.split('_')[0] == 'vk':
                    (directory / 'vk.json').unlink(missing_ok=True)
                    (directory / 'vk-browser.json').unlink(missing_ok=True)
                elif name.split('_')[0] == 'whatsapp':
                    for database in ('session.db', 'timeline.db'):
                        for suffix in ('', '-journal', '-wal', '-shm'):
                            (directory / 'whatsapp' / (database + suffix)).unlink(missing_ok=True)
            return {'ok': True}

    async def connect(self, account_id, provider, target=None):
        if not isinstance(account_id, str) or not re.fullmatch('[a-f0-9]{16}', account_id) or provider not in {'telegram', 'max', 'whatsapp', 'vk'}:
            raise ValueError()
        if account_id in self.settings.get('revoked_accounts', []):
            raise ValueError()
        directory = self.state / account_id
        if directory.is_symlink() or directory.resolve().parent != self.state.resolve():
            raise ValueError()
        metadata = read_account_json(directory, 'account.json')
        if metadata.get('provider') != provider:
            raise ValueError()
        if target is not None and (not isinstance(target, str) or target not in self.sessions or target.split('_')[0] != provider):
            raise ValueError()
        if provider == 'telegram':
            data = read_account_json(directory, 'telegram.json')
            if not all(data.get(key) for key in ('api_id', 'api_hash', 'session')):
                raise ValueError()
            python = '.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python'
            config = {'command': str(Path.home() / '.local/share/telegram-mcp' / python),
                      'args': [str(Path(__file__).with_name('account_launcher.py')), str(directory)]}
        elif provider == 'max':
            if not (directory / 'max' / 'session.json').is_file():
                raise ValueError()
            config = {'command': str(Path(__file__).parent / '.venv/bin/max-mcp'), 'args': ['serve'],
                      'env': {'MAX_STATE_DIR': str(directory / 'max'), 'MAX_READ_ONLY': 'true'}}
        elif provider == 'whatsapp':
            if not (directory / 'whatsapp' / 'session.db').is_file():
                raise ValueError()
            from whatsapp_login import executable
            config = {'command': str(executable()),
                      'args': ['serve', str(directory / 'whatsapp')]}
        else:
            method = metadata.get('auth_method', 'oauth')
            if method not in ('browser', 'oauth'):
                raise ValueError()
            browser = method == 'browser'
            session_file = directory / ('vk-browser.json' if browser else 'vk.json')
            if not session_file.is_file() or session_file.is_symlink():
                raise ValueError()
            python = '.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python'
            config = {'command': str(Path(__file__).parent / python),
                      'args': [str(Path(__file__).with_name('vk_browser.py' if browser else 'vk_account.py')),
                               'serve', str(directory)]}
        async with self.lock:
            name = target or (provider if provider not in self.sessions else provider + '_' + account_id)
            if uses_vk_browser(config) and any(current != name and uses_vk_browser(connector.config)
                                               for current, connector in self.sessions.items()):
                raise ValueError('Browser profile already connected')
            # A saved session may only be owned by one connector.
            for current, value in self.settings.get('accounts', {}).items():
                if value == account_id and current != name:
                    raise ValueError()
            if name in self.settings.get('logout_pending', []):
                raise ValueError()
            old = self.sessions.get(name)
            if old:
                same_profile = self.settings.get('accounts', {}).get(name) == account_id
                keep = set()
                if provider == 'max':
                    keep = {'MAX_READ_ONLY', 'MAX_WRITE_CHATS', 'MAX_READ_CHATS', 'MAX_DENY_CHATS'}
                    if same_profile:
                        keep.update({'SOCIAL_HUB_MAX_SEND_CHATS', 'SOCIAL_HUB_MAX_TEXT_ONLY'})
                    elif old.config.get('env', {}).get('SOCIAL_HUB_MAX_TEXT_ONLY') == '1':
                        keep = set()
                elif same_profile and provider == 'whatsapp':
                    keep = {'WHATSAPP_SELF_SEND'}
                elif same_profile and uses_vk_browser(config) and uses_vk_browser(old.config):
                    keep = {'VK_SELF_SEND'}
                if keep:
                    config.setdefault('env', {}).update({k: v for k, v in old.config.get('env', {}).items() if k in keep})
                await self.stop(name)
            candidate = Connector(config)
            self.sessions[name] = candidate
            self.start(name)
            previous_settings = json.loads(json.dumps(self.settings))
            try:
                async with asyncio.timeout(100):
                    while candidate.status != 'connected':
                        await asyncio.sleep(.1)
                self.settings['servers'][name] = config
                self.settings.setdefault('accounts', {})[name] = account_id
                self.save()
            except BaseException:
                await self.stop(name)
                self.settings = previous_settings
                if old:
                    self.sessions[name] = old
                    self.start(name)
                else:
                    del self.sessions[name]
                raise
            return {'name': name, 'status': candidate.status}


class Gateway:
    def __init__(self, token, sessions, accounts=None, *, journal_path=JOURNAL, admin_token=None, reactions=None, owner_token=None, schedules=None, profile_dir=CONFIG):
        self.profile_dir = profile_dir
        if not token:
            raise ValueError('Empty gateway token')
        self.token, self.sessions = token, sessions
        self.accounts = accounts
        self.reactions = reactions
        self.schedules = schedules
        reaction_path = getattr(reactions, 'path', None)
        self.expectations = Expectations(reaction_path) if isinstance(reaction_path, (str, Path)) else None
        self.survey_test = SurveyTest(self.expectations) if self.expectations else None
        self.task_dialogs = TaskDialogs(self.expectations) if self.expectations else None
        self.journal_path = Path(journal_path)
        if admin_token == token:
            raise ValueError('Admin and MCP credentials must be distinct')
        if owner_token is not None and owner_token in (token, admin_token):
            raise ValueError('Reaction owner credential must be distinct')
        self.owner_token = owner_token
        self.admin_token = admin_token
        self.policy = TelegramPolicy(self.journal_path.with_name('telegram-policy.sqlite3')) if admin_token else None

    def record(self, operation_id, connector, tool, status, authorization=None):
        path = self.journal_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), 'a', encoding='utf-8') as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps({'time': datetime.now(timezone.utc).isoformat(),
                                     'operation_id': operation_id, 'connector': connector,
                                     'tool': tool, 'status': status,
                                     **({'authorization': authorization} if authorization else {})}) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    async def call(self, target, name, arguments, *, operation_id=None, authorization=None, claim=None, expected=False):
        connector = self.sessions[target]
        is_max = target.split('_')[0] == 'max'
        if is_max:
            env = getattr(connector, 'config', {}).get('env', {})
            if name in SEND_TOOLS['max'] and env.get('SOCIAL_HUB_MAX_TEXT_ONLY') == '1':
                chat = arguments.get('chat_id')
                if (name != 'max_send_message' or claim is None
                        or authorization not in ('panel', 'task_participant_grant')
                        or not max_chat_allowed(env, chat, wider=True)):
                    raise ValueError('Outside approved MAX text scope')
                if authorization == 'task_participant_grant' and set(arguments) != {'chat_id', 'text'}:
                    raise ValueError('Task grant requires plain text')
                if authorization == 'panel' and not max_chat_allowed(env, chat):
                    tracked = self.expectations.get(operation_id) if expected else None
                    if (tracked and tracked['provider'] == 'max' and tracked['chat_id'] == str(chat)
                            and tracked['account'] == self.profile(target)):
                        verified_chat, _ = await self.expected_peer(target, tracked['user_id'])
                        if verified_chat != str(chat):
                            raise ValueError('MAX private recipient changed')
                    else:
                        await self.expected_peer(target, chat, scheduled=True)
            if name == 'max_search_by_phone' and (set(arguments) != {'phone'} or not isinstance(arguments['phone'], str)):
                raise ValueError('Expected a phone string')
            arguments = upstream_ids(arguments)
        operation_id = operation_id or uuid.uuid4().hex
        tool = name if name in getattr(connector, 'tool_names', ()) else None
        try:
            await asyncio.to_thread(self.record, operation_id, target, tool, 'started', authorization)
        except OSError:
            raise JournalUnavailable from None
        if claim:
            claim()  # Durable removal before any dispatch; crash cannot replay this operation.
        status = 'unknown'
        sent_id = None
        dispatched_at = int(datetime.now(timezone.utc).timestamp())
        try:
            upstream = 'social_send_private_text' if target.split('_')[0] == 'telegram' and name == 'send_message' else name
            if is_max and name == 'max_send_file' and authorization == 'panel':
                upstream = 'max_send_file_verified'
            if expected and not is_max:
                upstream = 'social_send_private_text_tracked'
            response = await connector.call_tool(upstream, arguments)
            result = response.model_dump(by_alias=True, exclude_none=True)
            if is_max:
                expose_result_ids(result)
            status = 'tool_error' if result.get('isError') else 'succeeded'
            if (target.split('_')[0], name) in {('vk', 'send_self'), ('whatsapp', 'send_to_self')} and not result.get('isError'):
                outcome = (result.get('structuredContent') or {}).get('status')
                if outcome == 'not_sent':
                    status = 'tool_error'
                    result['isError'] = True
                elif outcome != 'confirmed':
                    raise OutcomeUnknown()
            if is_max and authorization and result.get('isError'):
                error_text = ' '.join(p.get('text', '') for p in result.get('content', []))
                if '[upstream_error]' in error_text or '[internal_error]' in error_text:
                    raise OutcomeUnknown()
            if is_max and authorization and not result.get('isError'):
                payload = result.get('structuredContent') or {}
                key = {'max_edit_message': 'edited', 'max_forward_messages': 'forwarded'}.get(name, 'sent')
                if not payload.get(key):
                    raise OutcomeUnknown()
            if expected and not result.get('isError'):
                sent = result_object(result)
                if is_max:
                    sent_id = (sent.get('sent') or {}).get('id')
                else:
                    sent_id = sent.get('message_id')
                    if sent.get('status') != 'sent' or type(sent_id) is not int or sent_id <= 0:
                        raise OutcomeUnknown()
                result['structuredContent'] = dict(sent, operation_id=operation_id)
            elif name == 'social_reply_to_event' and not result.get('isError'):
                sent = result_object(result)
                if (sent.get('status') != 'sent'
                        or type(sent.get('message_id')) is not int or sent['message_id'] <= 0):
                    raise OutcomeUnknown()
                result['structuredContent'] = sent
            elif authorization and target.split('_')[0] == 'telegram' and not result.get('isError') and not any(
                    part.get('text') == 'Message sent successfully.' for part in result.get('content', [])):
                # The pinned connector reports some failures as ordinary MCP text.
                raise OutcomeUnknown()
            if self.reactions and status == 'succeeded' and name in ('social_reply_to_event', 'max_send_message'):
                payload = result.get('structuredContent') or {}
                sent_id = payload.get('message_id') if not is_max else (payload.get('sent') or {}).get('id')
                if sent_id:
                    try:
                        from continuation import remember_reply
                        await asyncio.to_thread(remember_reply, self.reactions.path, operation_id, sent_id)
                    except Exception:
                        logging.getLogger(__name__).error('Could not index sent reply for %s', operation_id)
            return result
        except Exception:
            status = 'unknown'
            raise OutcomeUnknown from None
        finally:
            if expected:
                outcome = {'succeeded': 'sent', 'tool_error': 'failed', 'unknown': 'unknown'}[status]
                self.expectation_delivery(operation_id, outcome, sent_at=dispatched_at if outcome == 'sent' else None,
                                          message_id=str(sent_id) if outcome == 'sent' and sent_id is not None else None)
            try:
                await asyncio.to_thread(self.record, operation_id, target, tool, status, authorization)
            except OSError:
                # Preserve the connector's reply; a lone started event has unknown outcome.
                logging.getLogger(__name__).error('Could not persist final operation status for %s', operation_id)

    def recover_expectations(self):
        if not self.expectations or not self.policy:
            return
        pending = {row['op_id']: row for row in self.expectations.pending_operations()
                   if row['source'] in ('direct', 'scheduled')}
        if not pending:
            return
        latest = {}
        try:
            with self.journal_path.open(encoding='utf-8') as journal:
                for line in journal:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    ident = entry.get('operation_id') if isinstance(entry, dict) else None
                    if isinstance(ident, str) and ident in pending:
                        latest[ident] = entry
        except FileNotFoundError:
            pass
        for ident, expectation in pending.items():
            if self.policy.get(ident) is not None:
                if expectation['source'] == 'scheduled' and self.schedules and not self.schedules.can_approve(ident):
                    self.expectation_delivery(ident, 'stale')
                continue
            entry = latest.get(ident, {})
            status = {'tool_error': 'failed', 'stale': 'stale', 'rejected': 'rejected'}.get(entry.get('status'), 'unknown')
            # A crash can lose the message ID between the connector response and durable activation.
            self.expectation_delivery(ident, status)

    def expectation_delivery(self, ident, status, **delivery):
        try:
            self.expectations.delivery(ident, status, **delivery)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).error('Could not update reply expectation for %s', ident)

    async def expected_peer(self, target, identifier, *, scheduled=False):
        if self.expectations is None:
            raise ValueError()
        provider = target.split('_')[0]
        if provider == 'telegram':
            user = upstream_ids({'user_id': identifier})['user_id']
            if type(user) is not int or not 0 < user < 2**63:
                raise ValueError()
            return user, user
        if provider != 'max':
            raise ValueError()
        if 'max_open_dialog' not in self.sessions[target].tool_names:
            raise ValueError()
        if scheduled:
            expected_chat = upstream_ids({'chat_id': identifier})['chat_id']
            details = await self.call(target, 'max_get_chat', {'chat_id': identifier})
            chat = result_object(details).get('chat') or {}
            if details.get('isError') or chat.get('type') != 'dialog':
                raise ValueError()
            identifier = chat.get('peer_user_id')
        user = upstream_ids({'user_id': identifier})['user_id']
        if type(user) is not int or not 0 < user < 2**63:
            raise ValueError()
        opened = await self.call(target, 'max_open_dialog', {'user_id': str(user)})
        dialog = result_object(opened)
        if opened.get('isError') or dialog.get('status') not in ('existing', 'prepared'):
            raise ValueError()
        peer = upstream_ids({'user_id': dialog.get('peer_user_id')})['user_id']
        chat_id = upstream_ids({'chat_id': dialog.get('chat_id')})['chat_id']
        if peer != user or type(chat_id) is not int or (scheduled and chat_id != expected_chat):
            raise ValueError()
        return str(chat_id), user

    def profile(self, name):
        if not isinstance(name, str) or name.split('_')[0] not in SEND_TOOLS or name not in self.sessions:
            return None
        if not self.accounts or name in self.accounts.settings.get('logout_pending', []):
            return None
        return self.accounts.settings.get('accounts', {}).get(name)

    def can_send(self, target, tool, *, confirming):
        tools = self.sessions[target].tool_names
        if tool == 'send_message' and 'social_send_private_text' not in tools:
            return False
        if tool == 'max_send_file' and confirming and not {'max_upload_fingerprint', 'max_send_file_verified'} <= tools:
            return False
        return tool in tools

    def task_text_auto_allowed(self, target, tool, args):
        """Apply the connector's text scope before a task grant can authorize dispatch."""
        if not self.profile(target) or self.sessions[target].status != 'connected':
            return False
        provider = target.split('_')[0]
        if tool != {'telegram': 'send_message', 'max': 'max_send_message'}.get(provider):
            return False
        if not self.can_send(target, tool, confirming=False):
            return False
        if set(args) != {'chat_id', 'message' if provider == 'telegram' else 'text'}:
            return False
        try:
            args = outgoing_args(provider, tool, args)
        except (ValueError, TypeError):
            return False
        if provider == 'telegram':
            # The private text connector resolves and checks the peer against its live allowlist.
            return type(args['chat_id']) is int
        env = getattr(self.sessions[target], 'config', {}).get('env', {})
        return max_chat_allowed(env, args['chat_id'], wider=True)

    async def max_task_peer_matches(self, target, chat, user):
        try:
            return await self.expected_peer(target, user) == (chat, int(user))
        except (ValueError, JournalUnavailable, OutcomeUnknown):
            return False

    def can_track(self, target):
        return {'telegram': 'social_send_private_text_tracked', 'max': 'max_open_dialog'}.get(
            target.split('_')[0]) in self.sessions[target].tool_names

    def profile_session(self, profile, key):
        target, _, tool = key.partition('-')
        session = self.sessions.get(target)
        if not tool or session is None or getattr(session, 'status', 'connected') != 'connected':
            return None
        provider = target.split('_')[0]
        if provider in PUBLIC_TOOLS:
            account = self.profile(target)
            if not account or profile.get('accounts', {}).get(target) != account:
                return None
            # A replacement connector can be online before Accounts.connect commits the new account.
            if isinstance(session, Connector) and session.config != self.accounts.settings['servers'].get(target):
                return None
            if tool not in PUBLIC_TOOLS[provider] and not (
                    provider in ('telegram', 'max') and tool == 'send_and_wait'):
                return None
        return session

    async def routed_call(self, target, name, arguments, *, guard=None):
        provider = target.split('_')[0]
        if name == 'send_and_wait' and provider in ('telegram', 'max'):
            return await self.send_and_wait(target, provider, arguments, guard=guard)
        if provider in PUBLIC_TOOLS and name not in PUBLIC_TOOLS[provider]:
            raise ValueError()
        if provider == 'telegram' and arguments.get('account') not in (None, 'default'):
            raise ValueError()
        if name not in SEND_TOOLS.get(provider, ()):
            return await self.call(target, name, arguments)
        args = outgoing_args(provider, name, arguments)
        if not self.policy or not self.accounts:
            raise ValueError()
        async with self.accounts.lock:
            if guard:
                guard()
            profile = self.profile(target)
            if not profile:
                raise ValueError()
            env = getattr(self.sessions[target], 'config', {}).get('env', {})
            pilot = provider == 'max' and env.get('SOCIAL_HUB_MAX_TEXT_ONLY') == '1'
            if pilot:
                chat = args.get('chat_id')
                if name != 'max_send_message' or not max_chat_allowed(env, chat, wider=True):
                    raise ValueError()
                if not max_chat_allowed(env, chat):
                    await self.expected_peer(target, chat, scheduled=True)
            return await self.send_locked(target, profile, name, args, confirming=pilot or self.policy.mode(profile) != 'autonomous')

    async def send_and_wait(self, target, provider, args, *, guard=None):
        days, text = args.get('days', 3), args.get('text')
        if (not {'user_id', 'text'} <= args.keys() <= {'user_id', 'text', 'days'}
                or type(days) is not int or not 1 <= days <= 30
                or not isinstance(text, str) or not text.strip() or len(text) > 4000
                or not self.accounts or not self.policy or not self.expectations):
            raise ValueError()
        async with self.accounts.lock:
            if guard:
                guard()
            profile = self.profile(target)
            if not profile or not self.can_track(target):
                raise ValueError()
            chat, user = await self.expected_peer(target, args['user_id'])
            tool, text_key = ('send_message', 'message') if provider == 'telegram' else ('max_send_message', 'text')
            send_args = outgoing_args(provider, tool, {'chat_id': chat, text_key: text})
            env = getattr(self.sessions[target], 'config', {}).get('env', {})
            pilot = provider == 'max' and env.get('SOCIAL_HUB_MAX_TEXT_ONLY') == '1'
            if pilot and not max_chat_allowed(env, chat, wider=True):
                raise ValueError()
            confirming = pilot or self.policy.mode(profile) != 'autonomous'
            if not self.can_send(target, tool, confirming=confirming):
                raise ValueError()
            ident = uuid.uuid4().hex
            self.expectations.create(ident, profile, provider, str(chat), str(user), text, days=days)
            try:
                return await self.send_locked(target, profile, tool, send_args, confirming=confirming,
                                              operation_id=ident, expected=True)
            except (JournalUnavailable, OSError, sqlite3.Error, ValueError):
                self.expectation_delivery(ident, 'failed')
                raise

    async def read_event_context(self, event):
        from reaction_context import TOOL_NAME, bounded_messages

        if not self.accounts or event['kind'] not in ('dm', 'mention'):
            return []
        async with self.accounts.lock:
            targets = [name for name in self.sessions if self.profile(name) == event['account']]
            if len(targets) != 1:
                return []
            target = targets[0]
            connector = self.sessions[target]
            provider = target.split('_')[0]
            if (provider not in ('telegram', 'max') or connector.status != 'connected'
                    or TOOL_NAME not in connector.tool_names):
                return []
            chat = event['chat_id']
            anchor = event.get('context_anchor_id') or event['message_id']
            convert = int if provider == 'telegram' else str
            result = await self.call(target, TOOL_NAME, dict(chat_id=convert(chat), message_id=convert(anchor),
                                                             kind=event['kind']))
            if result.get('isError'):
                return []
            rows = result_object(result).get('messages', [])
            if not isinstance(rows, list):
                return []
            return bounded_messages((r.get('role'), r.get('text')) for r in reversed(rows) if isinstance(r, dict))

    async def reply_to_event(self, event, text):
        operation_id = event['operation_id']
        if not self.policy or not self.accounts:
            return 'failed', operation_id
        async with self.accounts.lock:
            if self.reactions is not None and not self.reactions.can_approve(operation_id):
                return 'stale', operation_id
            targets = [name for name in self.sessions if self.profile(name) == event['account']]
            if len(targets) != 1:
                return 'failed', operation_id
            target = targets[0]
            provider = target.split('_')[0]
            try:
                if provider == 'telegram':
                    name = 'social_reply_to_event'
                    args = dict(chat_id=int(event['chat_id']), reply_to=int(event['message_id']), message=text)
                elif provider == 'max':
                    name = 'max_send_message'
                    args = dict(chat_id=event['chat_id'], reply_to=event['message_id'], text=text)
                else:
                    return 'failed', operation_id
                args = outgoing_args(provider, name, args)
                require_confirmation = (event.get('require_confirmation', True) or self.reactions is None
                                        or self.reactions.must_confirm(event['account'], event['kind'], event['chat_id']))
                result = await self.send_locked(target, event['account'], name, args, operation_id=operation_id,
                                                confirming=require_confirmation, source_text=event.get('source_text', ''))
            except OutcomeUnknown:
                return 'unknown', operation_id
            except (ValueError, JournalUnavailable):
                return 'failed', operation_id
            if result.get('isError'):
                return 'failed', operation_id
            if (result.get('structuredContent') or {}).get('status') == 'pending':
                return 'pending', operation_id
            return 'sent', operation_id

    def _scheduled_target(self, account):
        # A provider shorthand identifies a single linked profile, including any offline profiles.
        targets = [name for name in self.sessions if self.profile(name) and
                   account in (self.profile(name), name.split('_')[0])]
        if len(targets) != 1 or self.sessions[targets[0]].status != 'connected':
            raise ValueError()
        return targets[0]

    def _scheduled_request(self, destination, text):
        if not isinstance(destination, dict) or set(destination) != {'account', 'chat_id'}:
            raise ValueError()
        target = self._scheduled_target(destination['account'])
        chat = destination['chat_id']
        provider = target.split('_')[0]
        if provider == 'telegram':
            tool, args = 'send_message', {'chat_id': chat, 'message': text}
        elif provider == 'max':
            tool, args = 'max_send_message', {'chat_id': chat, 'text': text}
        elif provider in ('whatsapp', 'vk') and chat == 'me':
            tool = 'send_to_self' if provider == 'whatsapp' else 'send_self'
            args = {'text': text}
        else:
            raise ValueError()
        return target, tool, outgoing_args(provider, tool, args)

    async def _queue_scheduled_dialogs(self, job, destinations, text):
        config = with_profile(job['dialog_config'], job['agent'], job.get('workspace'))
        ident = job['run_id']
        async with self.accounts.lock:
            if not self.schedules.active(ident):
                return 'stale'
            try:
                if (not job.get('expect_reply') or text != config['question']
                        or destinations != pinned_participants(job['instruction'])
                        or not self.task_dialogs.participant_granted(self, job['id'], config)):
                    raise ValueError()
                peers = set()
                for destination in destinations:
                    target, tool, args = self._scheduled_request(destination, text)
                    if not self.task_text_auto_allowed(target, tool, args) or not self.can_track(target):
                        raise ValueError()
                    provider = target.split('_')[0]
                    chat, user = await self.expected_peer(target, args['chat_id'], scheduled=True)
                    peer = (self.profile(target), provider, str(chat), str(user))
                    if peer in peers:
                        raise ValueError()
                    peers.add(peer)
                if not self.task_dialogs.participant_granted(self, job['id'], config):
                    return 'stale'
                committed = self.schedules.finish(
                    ident, 'done', f'Диалоги поставлены в очередь: {len(peers)}',
                    before_finish=lambda db: self.task_dialogs.enqueue_batch(db, job, config, sorted(peers)),
                )
                return 'queued' if committed else 'stale'
            except (ValueError, KeyError, TypeError, JournalUnavailable):
                self.schedules.finish(ident, 'failed', 'Недоступен выбранный аккаунт или участник')
                return 'failed'

    async def send_scheduled(self, job, destination, text):
        """One text delivery, pinned to the run and its own send mode."""
        ident, mode = job['run_id'], job['send_mode']
        if not self.schedules:
            raise RuntimeError('Scheduler storage unavailable')
        if mode not in ('confirm', 'auto') or not self.accounts or not self.policy:
            self.schedules.finish(ident, 'failed', 'Отправка недоступна для задачи')
            return 'failed'
        if (job.get('dialog_config') or {}).get('participant_grant'):
            return await self._queue_scheduled_dialogs(job, destination, text)

        def reserve():
            if not self.schedules.reserve_delivery(ident, mode, text):
                raise StaleScheduledRun()

        async with self.accounts.lock:
            if not self.schedules.active(ident):
                return 'stale'
            try:
                if job['id'] == PROFITABILITY_TASK:
                    if destination != profitability_destination(job['instruction']) or job.get('expect_reply'):
                        raise ValueError()
                    target = self._scheduled_target(destination['account'])
                    if target.split('_')[0] != 'telegram':
                        raise ValueError()
                    tool = 'social_reply_to_event'
                    args = outgoing_args('telegram', tool, dict(chat_id=int(destination['chat_id']),
                                         reply_to=destination['reply_to'], message=text))
                else:
                    target, tool, args = self._scheduled_request(destination, text)
                if not self.can_send(target, tool, confirming=mode == 'confirm'):
                    raise ValueError()
            except ValueError:
                self.schedules.finish(ident, 'failed', 'Недоступен выбранный аккаунт или адресат')
                return 'failed'
            expected = False
            try:
                config = job.get('dialog_config')
                if config:
                    config = with_profile(config,job['agent'],job.get('workspace'))
                if config and not self.task_dialogs.authorized(self, job['id']):
                    raise ValueError()
                if job.get('expect_reply'):
                    if not self.can_track(target):
                        raise ValueError()
                    provider = target.split('_')[0]
                    chat, user = await self.expected_peer(target, args['chat_id'], scheduled=True)
                    if not self.schedules.active(ident):
                        raise StaleScheduledRun()
                    self.expectations.create(ident, self.profile(target), provider, str(chat), str(user), text,
                                             days=config['days'] if config else 3, source='scheduled')
                    if config:
                        self.task_dialogs.attach(ident,job['id'],config,self.profile(target),provider,
                                                 str(chat),str(user),text,mode)
                    expected = True
                if mode == 'confirm':
                    reserve()
                    await self.send_locked(target, self.profile(target), tool, args, confirming=True,
                                           operation_id=ident, origin='scheduled', expected=expected)
                    status = 'pending'
                else:
                    result = await self.call(target, tool, args, authorization='scheduled_auto',
                                             operation_id=ident, claim=reserve, expected=expected)
                    status = 'failed' if result.get('isError') else 'sent'
            except StaleScheduledRun:
                if expected:
                    self.expectation_delivery(ident, 'stale')
                return 'stale'
            except OutcomeUnknown:
                status = 'unknown'
            except (JournalUnavailable, OSError, sqlite3.Error, ValueError):
                # Autonomous calls write the journal before the durable delivery reservation.
                self.schedules.finish(ident, 'failed', 'Не удалось сохранить операцию отправки')
                status = 'failed'
                if expected:
                    self.expectation_delivery(ident, 'failed')
            self.schedules.decide(ident, status)
            return status

    async def send_locked(self, target, profile, name, args, *, confirming, operation_id=None, source_text=None, origin=None, expected=False):
        if not self.can_send(target, name, confirming=confirming):
            raise ValueError()
        if not confirming:
            return await self.call(target, name, args, authorization='autonomous', operation_id=operation_id, expected=expected)
        if name == 'max_send_file':
            fingerprint = await self.call(target, 'max_upload_fingerprint', {'chat_id': args['chat_id'], 'path': args['path']})
            if fingerprint.get('isError'):
                return fingerprint
            file = fingerprint.get('structuredContent') or {}
            if (not re.fullmatch('[a-f0-9]{64}', str(file.get('sha256')))
                    or not isinstance(file.get('filename'), str) or not file['filename']
                    or type(file.get('size')) is not int or file['size'] < 0):
                raise ValueError()
            args = dict(args, sha256=file['sha256'], filename=file['filename'], size=file['size'])
        ident = self.policy.enqueue(target, profile, name, args, operation_id=operation_id, source_text=source_text, origin=origin)
        try:
            self.record(ident, target, name, 'queued')
        except OSError:
            self.policy.remove(ident)
            raise JournalUnavailable from None
        return self.policy.receipt(ident)

    async def send_admin(self, request):
        telegram_only = request.path.startswith('/api/telegram/')
        if not self.policy or not self.accounts:
            raise web.HTTPServiceUnavailable()
        async with self.accounts.lock:
            if request.method == 'GET':
                if request.path.endswith('/count'):
                    return web.json_response({'count': self.policy.pending_count(telegram_only=telegram_only)},
                                             headers={'Cache-Control': 'no-store'})
                payload = {'accounts': [{'name': name, 'mode': self.policy.mode(profile)}
                                        for name in self.sessions if (not telegram_only or name.split('_')[0] == 'telegram')
                                        and (profile := self.profile(name))],
                           'pending': self.policy.pending(telegram_only=telegram_only)}
                return web.json_response(payload, headers={'Cache-Control': 'no-store'})
            try:
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError()
                if request.path.endswith('/mode'):
                    profile = self.profile(data.get('account'))
                    if not profile or (telegram_only and data['account'].split('_')[0] != 'telegram'):
                        raise ValueError()
                    self.policy.set_mode(profile, data.get('mode'))
                    return web.json_response({'ok': True})
                ident, action = data.get('id'), data.get('decision')
                if not isinstance(ident, str) or action not in ('approve', 'reject'):
                    raise ValueError()
                row = self.policy.get(ident)
                if row is None or (telegram_only and row['account'].split('_')[0] != 'telegram'):
                    return web.json_response({'status': 'stale'})
                scheduled = row['origin'] == 'scheduled'
                if scheduled and not self.schedules:
                    raise web.HTTPServiceUnavailable()
                account = row['account']
                tool, arguments = queued_request(row)
                expected = (tool in ('send_message', 'max_send_message') and self.expectations is not None
                            and self.expectations.get(ident) is not None)
                if (action == 'reject' or self.profile(account) != row['profile']
                        or row['origin'] == 'task_report' and not self.dialog_reports.allowed(self, ident)
                        or scheduled and not self.schedules.can_approve(ident)
                        or row['origin'] == 'task-dialog' and not self.task_dialogs.can_approve(self, ident)
                        or not scheduled and self.reactions is not None and not self.reactions.can_approve(ident)):
                    status = 'rejected' if action == 'reject' else 'stale'
                    if scheduled:
                        self.schedules.decide(ident, status)
                    self.policy.remove(ident)
                    try:
                        self.record(ident, account, tool, status, 'panel')
                    except OSError:
                        logging.getLogger(__name__).error('Could not persist final operation status for %s', ident)
                else:
                    if (not self.can_send(account, tool, confirming=True) or self.sessions[account].status != 'connected'
                            or expected and not self.can_track(account)):
                        raise web.HTTPServiceUnavailable()
                    provider = account.split('_')[0]
                    if tool not in SEND_TOOLS.get(provider, ()) and (provider, tool) != ('telegram', 'social_reply_to_event'):
                        raise ValueError()
                    if tool == 'max_send_file':
                        pinned = {key: arguments.pop(key) for key in ('sha256', 'filename')}
                        arguments.pop('size')
                        args = {**outgoing_args(provider, tool, arguments), **pinned}
                    else:
                        args = outgoing_args(provider, tool, arguments)
                    def claim():
                        if scheduled and not self.schedules.claim_approval(ident):
                            self.policy.remove(ident)
                            raise StaleScheduledRun()
                        self.policy.remove(ident)
                    result = await self.call(account, tool, args, operation_id=ident,
                                             authorization='panel', claim=claim, expected=expected)
                    status = 'tool_error' if result.get('isError') else 'sent'
            except ValueError:
                raise web.HTTPBadRequest() from None
            except StaleScheduledRun:
                status = 'stale'
            except OutcomeUnknown:
                status = 'unknown'
            except JournalUnavailable:
                raise web.HTTPServiceUnavailable() from None
            if row['origin'] == 'task_report':
                self.dialog_reports.finish(ident, status)
            if row['origin'] == 'task-dialog':
                self.task_dialogs.delivered(ident, 'failed' if status == 'tool_error' else status)
            if expected and status in ('rejected', 'stale'):
                self.expectation_delivery(ident, status)
            if scheduled:
                await asyncio.to_thread(self.schedules.decide, ident, 'failed' if status == 'tool_error' else status)
            elif self.reactions:
                await asyncio.to_thread(self.reactions.decide, ident, 'failed' if status == 'tool_error' else status)
            return web.json_response({'status': status})

    def client_profile(self, request):
        try:
            return profile_catalog.authenticate(self.profile_dir, request.match_info['catalog'],
                                                request.headers.get('Authorization', ''),
                                                (self.token, self.owner_token, self.admin_token))
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            raise web.HTTPUnauthorized() from None

    @web.middleware
    async def authenticate(self, request, handler):
        if request.headers.get('Origin') or request.host.split(':')[0] not in {'localhost', '127.0.0.1'}:
            raise web.HTTPForbidden()
        if 'catalog' in request.match_info:
            request['profile'] = self.client_profile(request)
            return await handler(request)
        token = self.admin_token if request.path.startswith(('/api/telegram/', '/api/sends/', '/api/accounts/', '/api/survey-test/', '/api/task-dialog/')) else self.token
        if request.path == '/owner/mcp':
            token = self.owner_token
        if not token or not hmac.compare_digest(request.headers.get('Authorization', '').encode(),
                                                ('Bearer ' + token).encode()):
            raise web.HTTPUnauthorized()
        return await handler(request)

    async def task_dialog_admin(self, request):
        if not self.accounts or not self.task_dialogs or not self.schedules:
            raise web.HTTPServiceUnavailable()
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError()
            action = request.match_info['action']
            async with self.accounts.lock:
                if action == 'start' and set(data) == {'task_id','proof_id','run_id'}:
                    task = self.schedules.get_task(data['task_id'])
                    if task['dialog_revoked']:
                        raise ValueError('Разрешение отозвано')
                    context = self.schedules.dialog_context(task['id'])
                    task['dialog_config'] = with_profile(task['dialog_config'], **context)
                    result = self.task_dialogs.start(task,data['proof_id'],data['run_id'])
                elif action == 'status' and set(data) == {'run_id'}:
                    result = self.task_dialogs.status(data['run_id'])
                elif action == 'cancel' and set(data) == {'run_id'}:
                    result = self.task_dialogs.cancel(self,data['run_id'])
                elif action == 'list' and set(data) <= {'task_id'}:
                    result = self.task_dialogs.list(**data)
                elif action in ('revoke','authorize') and set(data) == {'task_id'}:
                    task_id = data['task_id']
                    self.schedules.set_dialog_revoked(task_id,action=='revoke')
                    result = {'task_id':task_id,'revoked':action=='revoke'}
                    if action == 'revoke':
                        result.update(self.task_dialogs.revoke(self,task_id))
                        if getattr(self,'dialog_reports',None):
                            self.dialog_reports.revoke(task_id,self.policy)
                else:
                    raise ValueError('Unknown dialog action')
                return web.json_response(result)
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None

    async def survey_admin(self, request):
        if not self.accounts or not self.survey_test:
            raise web.HTTPServiceUnavailable()
        try:
            data = await request.json()
            if isinstance(data, dict):
                if request.path.endswith('/start') and set(data) == {'proof_id', 'run_id'}:
                    return web.json_response(self.survey_test.start(**data))
                if request.path.endswith('/cancel') and set(data) == {'run_id'}:
                    async with self.accounts.lock:
                        return web.json_response(self.survey_test.cancel(**data))
                if request.path.endswith('/status') and set(data) == {'run_id'}:
                    return web.json_response(self.survey_test.status(**data))
        except FileNotFoundError:
            raise web.HTTPServiceUnavailable() from None
        except (ValueError, TypeError):
            pass
        raise web.HTTPBadRequest()

    async def servers(self, request):
        rows = []
        for name, session in self.sessions.items():
            provider = name.split('_')[0]
            row = {'name': name, 'provider': provider, 'status': getattr(session, 'status', 'connected')}
            if self.accounts and name not in self.accounts.settings.get('logout_pending', []):
                row['account_id'] = self.accounts.settings.get('accounts', {}).get(name)
            if row.get('account_id') and self.policy:
                row['send_mode'] = self.policy.mode(row['account_id'])
            if provider == 'vk':
                row['auth_method'] = 'browser' if uses_vk_browser(getattr(session, 'config', {})) else 'oauth'
            rows.append(row)
        return web.json_response({'data': rows})

    async def connect_account(self, request):
        if self.accounts is None:
            raise web.HTTPServiceUnavailable()
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError()
            result = await self.accounts.connect(data.get('id'), data.get('provider'), data.get('target'))
            return web.json_response(result)
        except (ValueError, KeyError, FileNotFoundError):
            return web.json_response({'error': 'Invalid saved account'}, status=400)
        except Exception:
            return web.json_response({'error': 'Connection failed; previous configuration restored'}, status=502)

    async def logout_account(self, request):
        if self.accounts is None:
            raise web.HTTPServiceUnavailable()
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError()
            return web.json_response(await self.accounts.logout(data.get('name')))
        except BrowserLogoutUnconfirmed:
            return web.json_response({'error': 'Confirm sign-out in the dedicated VK browser first'}, status=409)
        except ValueError:
            return web.json_response({'error': 'Invalid account'}, status=400)
        except Exception:
            return web.json_response({'error': 'Logout not confirmed; account stopped, retry logout'}, status=502)

    async def public_tools(self, sessions, provider):
        tools = []
        for name, session in list(sessions.items()):
            if not provider and getattr(session, 'status', 'connected') != 'connected':
                continue
            cursor, seen = None, set()
            while True:
                page = await session.list_tools(**({'params': types.PaginatedRequestParams(cursor=cursor)} if cursor else {}))
                for tool in page.tools:
                    item = tool.model_dump(by_alias=True, exclude_none=True)
                    provider_kind = name.split('_')[0]
                    tool_name = item['name']
                    if provider_kind in PUBLIC_TOOLS and tool_name not in PUBLIC_TOOLS[provider_kind]:
                        continue
                    if tool_name in SEND_TOOLS.get(provider_kind, ()):
                        profile = self.profile(name)
                        if not self.policy or not profile or not self.can_send(
                                name, tool_name, confirming=self.policy.mode(profile) != 'autonomous'):
                            continue
                        item.pop('outputSchema', None)
                        item['description'] = item.get('description', '') + ' A pending receipt awaits owner approval; do not resend.'
                    if provider_kind == 'max':
                        expose_id_inputs(item['inputSchema'])
                    if name.split('_')[0] == 'telegram':
                        if item['name'] == 'send_message':
                            item['description'] = ('Send private plain text to an exact positive Telegram user ID or me. '
                                                   'Pending means awaiting owner approval; do not resend.')
                            item['inputSchema'] = {'type': 'object', 'properties': {
                                'chat_id': {'anyOf': [{'type': 'integer', 'minimum': 1},
                                                      {'type': 'string', 'pattern': '^(me|[1-9][0-9]*)$'}]},
                                'message': {'type': 'string', 'minLength': 1, 'maxLength': 4096}},
                                'additionalProperties': False, 'required': ['chat_id', 'message']}
                            item.pop('outputSchema', None)
                    if not provider:
                        item['name'] = name + '-' + item['name']
                    tools.append(item)
                cursor = page.next_cursor
                if not cursor:
                    break
                if cursor in seen:
                    raise RuntimeError('Repeated pagination cursor')
                seen.add(cursor)
            kind = name.split('_')[0]
            send_tool = {'telegram': 'send_message', 'max': 'max_send_message'}.get(kind)
            if (self.expectations and self.policy and self.profile(name) and send_tool
                    and self.can_send(name, send_tool, confirming=True)
                    and self.can_track(name)):
                schema = {'type': 'object', 'properties': {
                    'user_id': {'anyOf': [{'type': 'integer', 'minimum': 1, 'maximum': 2**53 - 1},
                                          {'type': 'string', 'pattern': '^[1-9][0-9]*$'}]},
                    'text': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
                    'days': {'type': 'integer', 'minimum': 1, 'maximum': 30, 'default': 3}},
                    'additionalProperties': False, 'required': ['user_id', 'text']}
                tools.append({'name': 'send_and_wait' if provider else name + '-send_and_wait',
                              'description': 'Send private text and collect replies after confirmed delivery. '
                                             'Pending means awaiting owner approval; do not resend.',
                              'inputSchema': schema})
        return tools

    async def rpc(self, request):
        try:
            message = await request.json()
        except (ValueError, UnicodeError):
            return web.json_response({'jsonrpc': '2.0', 'id': None,
                                      'error': {'code': -32700, 'message': 'Parse error'}})
        if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
                or not isinstance(message.get('method'), str)
                or ('id' in message and (isinstance(message['id'], bool) or not isinstance(message['id'], (str, int))))):
            return web.json_response({'jsonrpc': '2.0', 'id': None,
                                      'error': {'code': -32600, 'message': 'Invalid request'}})
        if 'id' not in message:
            return web.Response(status=202)
        envelope = {'jsonrpc': '2.0', 'id': message['id']}
        provider = request.match_info.get('provider')
        if provider and provider not in self.sessions:
            raise web.HTTPNotFound()
        sessions = {provider: self.sessions[provider]} if provider else self.sessions
        method, params = message['method'], message.get('params', {})
        try:
            if not isinstance(params, dict):
                raise ValueError()
            if method == 'initialize':
                version = params.get('protocolVersion')
                if not isinstance(version, str):
                    raise ValueError()
                result = {'protocolVersion': version if version in {'2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'} else '2024-11-05', 'capabilities': {'tools': {}},
                          'serverInfo': {'name': 'social-mcp-hub', 'version': '0.1.0'}}
            elif method == 'ping':
                result = {}
            elif 'profile' in request and method in ('tools/list', 'tools/call'):
                def check():
                    if self.client_profile(request) != request['profile']:
                        raise ValueError()
                check()
                if method == 'tools/list':
                    if params.get('cursor') is not None:
                        raise ValueError()
                    result = {'tools': profile_catalog.TOOLS}
                else:
                    result = await profile_catalog.dispatch(self, request['profile'], params, check)
            elif request.path == '/owner/mcp' and method in ('tools/list', 'tools/call'):
                if self.reactions is None:
                    raise ValueError()
                if method == 'tools/list':
                    result = {'tools': OWNER_TOOLS}
                else:
                    if not self.accounts:
                        raise ValueError()
                    async with self.accounts.lock:
                        accounts = [{'name': name, 'account': self.profile(name)} for name in self.sessions
                                    if name.split('_')[0] in ('telegram', 'max') and self.profile(name)
                                    and self.sessions[name].status == 'connected']
                        result = await asyncio.to_thread(configure, self.reactions, accounts, params.get('name'),
                                                         params.get('arguments', {}))
            elif method == 'tools/list':
                if params.get('cursor') is not None:
                    raise ValueError()
                tools = await self.public_tools(sessions, provider)
                result = {'tools': tools}
            elif method == 'tools/call':
                name = params.get('name')
                if not isinstance(name, str) or not isinstance(params.get('arguments', {}), dict):
                    raise ValueError()
                if provider:
                    target = provider
                else:
                    target, separator, name = name.partition('-')
                    if not separator:
                        raise ValueError()
                if target not in sessions:
                    raise ValueError()
                result = await self.routed_call(target, name, params.get('arguments', {}))
            else:
                envelope['error'] = {'code': -32601, 'message': 'Method not found'}
                return web.json_response(envelope)
            envelope['result'] = result
        except ValueError:
            envelope['error'] = {'code': -32602, 'message': 'Invalid params'}
        except JournalUnavailable:
            envelope['error'] = {'code': -32603, 'message': 'Operation journal unavailable; tool was not called'}
        except OutcomeUnknown:
            envelope['error'] = {'code': -32603, 'message': 'Tool outcome unknown; verify before retrying'}
        except Exception:
            # Connector exceptions can contain private account data.
            envelope['error'] = {'code': -32603, 'message': 'Connector request failed'}
        return web.json_response(envelope)

    def app(self):
        app = web.Application(middlewares=[self.authenticate], client_max_size=1024 * 1024)
        app.add_routes([web.post('/profiles/{catalog}/mcp', self.rpc),
                        web.post('/mcp', self.rpc), web.post('/mcp/{provider}', self.rpc), web.post('/owner/mcp', self.rpc),
                        *[route for prefix in ('/api/telegram', '/api/sends') for route in (
                            web.get(prefix + '/policy', self.send_admin), web.get(prefix + '/count', self.send_admin),
                            web.post(prefix + '/mode', self.send_admin),
                            web.post(prefix + '/decision', self.send_admin))],
                        web.post('/api/task-dialog/{action:start|status|list|cancel|revoke|authorize}', self.task_dialog_admin),
                        web.post('/api/survey-test/start', self.survey_admin), web.post('/api/survey-test/status', self.survey_admin),
                        web.post('/api/survey-test/cancel', self.survey_admin),
                        web.get('/api/servers', self.servers), web.post('/api/accounts/connect', self.connect_account), web.post('/api/accounts/logout', self.logout_account)])
        return app


async def main():
    settings = json.loads((CONFIG / 'gateway.json').read_text())
    accounts = Accounts(CONFIG / 'gateway.json')
    connectors = accounts.sessions
    for name in connectors:
        accounts.start(name)
    from reactions import Reactions
    from scheduled_tasks import ScheduledTasks
    from task_runner import worker as run_schedules
    reactions = Reactions(JOURNAL.with_name('reactions.sqlite3'))
    schedules = ScheduledTasks(reactions.path)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if os.name != "nt":
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    gateway = Gateway((CONFIG / 'hub-token').read_text().strip(), connectors, accounts,
                      admin_token=(CONFIG / 'hub-admin-password').read_text().strip(), reactions=reactions,
                      owner_token=load_owner_token(CONFIG), schedules=schedules)
    from expectation_worker import worker as watch_replies
    await asyncio.to_thread(gateway.recover_expectations)
    runner = web.AppRunner(gateway.app(), access_log=None)
    workers = [asyncio.create_task(gateway.survey_test.worker(gateway)), asyncio.create_task(gateway.task_dialogs.worker(gateway)), asyncio.create_task(watch_replies(gateway)),
               asyncio.create_task(reactions.worker(deliver=gateway.reply_to_event, read_context=gateway.read_event_context)),
               asyncio.create_task(run_schedules(schedules, reactions, gateway.send_scheduled))]
    from task_dialog_reports import DialogReports
    gateway.dialog_reports = DialogReports(gateway.expectations)
    workers.append(asyncio.create_task(gateway.dialog_reports.worker(gateway)))
    stopping = asyncio.create_task(stop.wait())
    try:
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', settings.get('port', 18880)).start()
        done, _ = await asyncio.wait([*workers, stopping], return_when=asyncio.FIRST_COMPLETED)
        for task in workers:
            if task in done:
                await task
                raise RuntimeError('Gateway worker stopped')
    finally:
        for task in [*workers, stopping]:
            task.cancel()
        await asyncio.gather(*workers, stopping, return_exceptions=True)
        await runner.cleanup()
        await accounts.close()


if __name__ == '__main__':
    os.umask(0o077)
    asyncio.run(main())
