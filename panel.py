"""Local account onboarding. Session files stay outside the source checkout."""
import asyncio
import base64
import contextlib
import hmac
import io
from account_files import read_account_json
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from aiohttp import web
import qrcode
import qrcode.image.svg
from scheduled_tasks import CRM_BRANCH_INSTRUCTION, legacy_filial_id, CRM_TASKS, ScheduledTasks, preview
from agent_catalog import agent_catalog, probe_agent
from reactions import Reactions
from expectations import Expectations

GATEWAY_URL = "http://127.0.0.1:18880"
ROOT = Path(__file__).parent
STATE = Path.home() / ".local/state/social-mcp-hub-panel"
CONFIG = Path.home() / ".config/social-mcp-hub"
ORIGINS = {"http://127.0.0.1:18881", "http://localhost:18881"}
PROVIDERS = {"telegram", "max", "whatsapp", "vk"}
REACTION_KINDS = {"telegram": ["dm", "mention"], "max": ["dm", "mention"]}


def private_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with open(temporary, "w", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream)
    temporary.replace(path)


class Login:
    def __init__(self, provider, directory, connect=None, target=None):
        self.connect, self.target = connect, target
        self.provider = provider
        self.directory = directory
        self.phase = "connecting"
        self.message = "Подключаемся…"
        self.qr = None
        self.authorization_url = None
        self.vk_flow = None
        self.callback = asyncio.Queue(maxsize=1)
        self.attaching = False
        self.deadline = time.monotonic() + 300
        self.password = asyncio.Queue(maxsize=1)
        self.task = None

    def public(self):
        return {"provider": self.provider, "phase": self.phase, "attaching": self.attaching,
                "message": self.message, "qr": self.qr, "authorization_url": self.authorization_url,
                "seconds_left": max(0, int(self.deadline - time.monotonic()))}

    async def show_qr(self, url):
        # Only QR images leave the server; session strings and API secrets never do.
        image = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
        output = io.BytesIO()
        image.save(output)
        self.qr = "data:image/svg+xml;base64," + base64.b64encode(output.getvalue()).decode()
        self.phase, self.message = "qr", "Отсканируйте QR в приложении на телефоне."

    async def get_password(self, hint=None):
        self.qr = None
        self.phase, self.message = "password", "Введите облачный пароль двухфакторной защиты."
        return await self.password.get()

    async def telegram(self, data):
        from telethon import TelegramClient, errors
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(), int(data["api_id"]), data["api_hash"],
                                device_model="Social MCP Hub", system_version="Linux")
        try:
            await client.connect()
            while True:
                qr = await client.qr_login()
                await self.show_qr(qr.url)
                try:
                    await qr.wait(timeout=30)
                    break
                except asyncio.TimeoutError:
                    continue
                except errors.SessionPasswordNeededError:
                    for _ in range(3):
                        password = await self.get_password()
                        self.phase = "connecting"
                        try:
                            await client.sign_in(password=password)
                            break
                        except errors.PasswordHashInvalidError:
                            continue
                        finally:
                            password = None
                    else:
                        raise ValueError("password rejected")
                    break
            me = await client.get_me()
            if me is None:
                raise ValueError("authorization incomplete")
            private_json(self.directory / "telegram.json", {
                "api_id": int(data["api_id"]), "api_hash": data["api_hash"],
                "session": StringSession.save(client.session)})
        finally:
            await client.disconnect()

    async def max_login(self, data):
        from max_windows import install
        install()
        from max_mcp_server.config import Settings
        from max_mcp_server.adapter.pymax_adapter import login_qr
        from max_mcp_server.session.store import ProfileLock
        settings = Settings(state_dir=self.directory / "max", read_only=True)
        with ProfileLock(settings.state_path):
            await login_qr(settings, self, self, timeout=300)

    async def vk_id_login(self):
        from vk_account import finish_login
        self.phase, self.message = "authorize", "Разрешите вход на странице VK ID."
        callback = await self.callback.get()
        self.authorization_url = None
        await finish_login(self.directory, self.vk_flow, callback)

    async def attach(self):
        self.attaching = True
        self.phase, self.message = "connecting", "Сессия сохранена. Подключаем аккаунт…"
        self.qr = None
        try:
            await self.connect(self.directory.name, self.provider, self.target)
            self.phase, self.message = "connected", "Аккаунт подключён и доступен агентам."
        except Exception:
            self.phase, self.message = "saved", "Сессия сохранена, но подключить её не удалось. Повторите подключение."
        finally:
            self.attaching = False

    async def run(self, data):
        created = False
        try:
            self.directory.mkdir(parents=True, mode=0o700)
            created = True
            async with asyncio.timeout(300):
                if self.provider == "telegram":
                    await self.telegram(data)
                elif self.provider == "max":
                    await self.max_login(data)
                elif self.provider == "whatsapp":
                    from whatsapp_login import login
                    await login(self.directory, self.show_qr)
                elif self.provider == "vk":
                    if data.get("auth_method") == "browser":
                        from vk_browser import login
                        self.phase = "browser"
                        self.message = "Войдите на vk.ru в отдельном окне Edge на рабочем столе Windows. Панель проверит профиль автоматически."
                        await login(self.directory)
                    else:
                        await self.vk_id_login()
                else:
                    raise ValueError("Unknown provider")
            metadata = {"provider": self.provider, "id": self.directory.name, "target": self.target,
                        "created_at": int(time.time())}
            if self.provider == "vk":
                metadata["auth_method"] = data["auth_method"]
            private_json(self.directory / "account.json", metadata)
            self.phase = "saved"
            self.message = "Сессия сохранена."
            if self.connect:
                await self.attach()
        except asyncio.CancelledError:
            self.phase, self.message = "cancelled", "Вход отменён."
            raise
        except TimeoutError:
            self.phase, self.message = "error", "Время входа истекло. Начните заново."
        except Exception as exc:
            # Upstream exceptions may contain credentials or user-controlled text.
            self.phase = "error"
            self.message = "Не удалось завершить вход (" + type(exc).__name__ + "). Попробуйте снова."
        finally:
            data.clear()
            self.qr = None
            self.authorization_url = self.vk_flow = None
            while not self.callback.empty():
                self.callback.get_nowait()
            if self.provider in {"whatsapp", "vk"} and created and not (self.directory / "account.json").exists():
                await asyncio.to_thread(shutil.rmtree, self.directory, ignore_errors=True)
            while not self.password.empty():
                self.password.get_nowait()


class Panel:
    def __init__(self, password_file=CONFIG / "hub-admin-password", state=STATE,
                 journal_path=STATE.parent / "social-mcp-hub/operations.jsonl"):
        self.journal_path = journal_path
        self.reactions_path = journal_path.with_name("reactions.sqlite3")
        self.password_file, self.state = password_file, state
        self.cookies = {}
        self.failures = []
        self.probe_lock = asyncio.Lock()
        self.login = None

    @web.middleware
    async def guard(self, request, handler):
        if request.host not in {"127.0.0.1:18881", "localhost:18881"}:
            raise web.HTTPForbidden()
        if request.method not in {"GET", "HEAD"} and request.headers.get("Origin") not in ORIGINS:
            raise web.HTTPForbidden()
        if request.path.startswith("/api/") and request.path != "/api/unlock":
            cookie = request.cookies.get("panel_session", "")
            if self.cookies.get(cookie, 0) <= time.monotonic():
                raise web.HTTPUnauthorized()
        try:
            if request.path in {"/api/reactions", "/api/agents", "/api/tasks"} and request.method == "POST":
                request = request.clone(client_max_size=640 * 1024)  # Full profile, including JSON-escaped Unicode.
            response = await handler(request)
        except web.HTTPException as exc:
            response = web.Response(status=exc.status, text=exc.reason)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "Content-Security-Policy":
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; form-action 'self'"})
        return response

    async def body(self, request):
        try:
            data = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest()
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    async def unlock(self, request):
        now = time.monotonic()
        self.failures = [t for t in self.failures if now - t < 60]
        if len(self.failures) >= 5:
            raise web.HTTPTooManyRequests()
        data = await self.body(request)
        password = data.get("password", "")
        if not isinstance(password, str) or not hmac.compare_digest(
                password.encode(), self.password_file.read_text().strip().encode()):
            self.failures.append(now)
            raise web.HTTPUnauthorized()
        self.cookies = {k: v for k, v in self.cookies.items() if v > now}
        token = secrets.token_urlsafe(32)
        self.cookies[token] = now + 3600
        response = web.json_response({"ok": True})
        response.set_cookie("panel_session", token, httponly=True, samesite="Strict", max_age=3600)
        return response

    async def logout(self, request):
        self.cookies.pop(request.cookies.get("panel_session", ""), None)
        response = web.json_response({"ok": True})
        response.del_cookie("panel_session")
        return response

    def telegram_credentials(self):
        try:
            data = json.loads((self.state / "telegram-api.json").read_text())
            api_id, api_hash = data["api_id"], data["api_hash"]
            if (isinstance(api_id, str) and api_id.isascii() and api_id.isdigit()
                    and 0 < int(api_id) < 2**31 and isinstance(api_hash, str)
                    and re.fullmatch('[0-9a-fA-F]{32}', api_hash)):
                return {"api_id": api_id, "api_hash": api_hash}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    async def saved_telegram_api(self, request):
        return web.json_response(self.telegram_credentials() or {})

    def saved_account(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch('[a-f0-9]{16}', session_id):
            raise ValueError('Invalid session')
        directory = self.state / session_id
        path = directory / 'account.json'
        if directory.resolve().parent != self.state.resolve() or path.is_symlink():
            raise ValueError('Invalid path')
        data = read_account_json(directory, 'account.json')
        provider, target = data.get('provider'), data.get('target')
        if provider not in PROVIDERS or data.get('id') != session_id:
            raise ValueError('Invalid account')
        if target is not None and (not isinstance(target, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,100}', target)):
            raise ValueError('Invalid target')
        return {'id': session_id, 'provider': provider, 'target': target,
                'created_at': int(data['created_at'])}

    async def status(self, request):
        saved = []
        for path in self.state.glob("*/account.json"):
            try:
                saved.append(self.saved_account(path.parent.name))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        try:
            config = json.loads((self.state / "vk-app.json").read_text())
            vk_app = {k: config[k] for k in ("client_id", "redirect_uri")}
        except (OSError, KeyError, TypeError, ValueError):
            vk_app = {}
        return web.json_response({"login": self.login.public() if self.login else None, "saved": saved, "vk_app": vk_app,
                                  "telegram_api_saved": self.telegram_credentials() is not None})

    def recent_operations(self):
        try:
            with self.journal_path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                start = max(0, size - 128 * 1024)
                stream.seek(start)
                lines = stream.read(size - start).split(b"\n")[:-1]
                if start:
                    lines = lines[1:]  # The first line can start before our window.
        except FileNotFoundError:
            return []
        rows = {}
        for line in reversed(lines):
            try:
                entry = json.loads(line.decode("utf-8"))
                row = {key: entry[key] for key in ("time", "operation_id", "connector", "tool", "status")}
                if (not re.fullmatch(r"[a-f0-9]{32}", row["operation_id"])
                        or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["connector"])
                        or (row["tool"] is not None and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["tool"]))
                        or row["status"] not in ("started", "succeeded", "unknown", "tool_error", "queued", "rejected", "stale")
                        or datetime.fromisoformat(row["time"]).tzinfo is None):
                    continue
            except (TypeError, ValueError, KeyError, RecursionError):
                continue
            if entry.get("authorization") in ("panel", "autonomous", "scheduled_auto"):
                row["authorization"] = entry["authorization"]
            rows.setdefault(row["operation_id"], row)
            if len(rows) == 50:
                break
        return list(rows.values())

    async def operations(self, request):
        try:
            rows = await asyncio.to_thread(self.recent_operations)
        except OSError:
            raise web.HTTPServiceUnavailable() from None
        return web.json_response({"operations": rows})

    async def gateway_servers(self):
        try:
            token = (CONFIG / "hub-token").read_text().strip()
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as client:
                async with client.get(GATEWAY_URL + "/api/servers",
                                      headers={"Authorization": "Bearer " + token}) as response:
                    response.raise_for_status()
                    data = await response.json()
            return [{"name": s["name"], "provider": s.get("provider", s["name"].split("_", 1)[0]),
                     "status": s.get("status", "unknown"),
                     "account_id": s.get("account_id"), "send_mode": s.get("send_mode"),
                     **({"auth_method": s.get("auth_method", "oauth")} if s.get("provider") == "vk" else {})}
                    for s in data["data"]]
        except (OSError, ValueError, KeyError, aiohttp.ClientError, TimeoutError):
            return None

    async def connections(self, request):
        servers = await self.gateway_servers()
        for server in servers or []:
            if server.get("auth_method") == "browser":
                from vk_browser import EDGE
                server["manual_window"] = EDGE.window.exists()
                server["signin_required"] = EDGE.signin.exists()
        return web.json_response({"online": servers is not None, "servers": servers or []})

    async def browser_window(self, request):
        from vk_browser import EDGE, BrowserUnavailable
        data = await self.body(request)
        if type(data.get("visible")) is not bool:
            raise web.HTTPBadRequest()
        servers = await self.gateway_servers()
        if servers is None:
            raise web.HTTPServiceUnavailable()
        if not any(s.get("provider") == "vk" and s.get("auth_method") == "browser"
                   and s["name"] == data.get("name") for s in servers):
            raise web.HTTPNotFound()
        if self.login and self.login.task and not self.login.task.done():
            raise web.HTTPConflict()
        try:
            async with asyncio.timeout(60):
                await EDGE.set_window(data["visible"])
        except (BrowserUnavailable, OSError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        return web.json_response({"ok": True})

    async def browser_idle(self, app):
        from vk_browser import EDGE, BrowserUnavailable
        async def reap():
            while True:
                await asyncio.sleep(30)
                try:
                    await EDGE.close_idle()
                except (BrowserUnavailable, OSError, TimeoutError):
                    continue
        task = asyncio.create_task(reap())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def reaction_chats(self, request):
        data = await self.body(request)
        kind, query = data.get("kind"), data.get("query", "")
        if kind not in ("dm", "mention") or not isinstance(query, str) or len(query) > 160:
            raise web.HTTPBadRequest()
        servers = await self.gateway_servers()
        if servers is None:
            raise web.HTTPServiceUnavailable()
        server = next((s for s in servers if s.get("account_id") == data.get("account")
                       and s.get("account_id") and s["status"] == "connected"
                       and s["provider"] in REACTION_KINDS), None)
        if not server:
            raise web.HTTPBadRequest()
        telegram = server["provider"] == "telegram"
        name = "list_chats" if telegram else "max_list_chats"
        args = ({"chat_type": "user" if kind == "dm" else "group", "limit": 200} if telegram else
                {"type": "dialog" if kind == "dm" else "group", "query": query, "limit": 40})
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": server["name"] + "-" + name, "arguments": args}}
        try:
            token = (CONFIG / "hub-token").read_text().strip()
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as client:
                async with client.post(GATEWAY_URL + "/mcp", json=payload, allow_redirects=False,
                                       headers={"Authorization": "Bearer " + token}) as response:
                    response.raise_for_status()
                    result = (await response.json())["result"]
            if result.get("isError"):
                raise ValueError()
            value = result["structuredContent"]
            if telegram:
                records = [] if value["result"] == "No chats found matching the criteria." else json.loads(value["result"])["results"]
            else:
                records = value["chats"]
            chats = []
            for row in records:
                chat = str(row.get("chat_id" if telegram else "id", ""))
                label = row.get("title") or row.get("name") or ""
                if isinstance(label, dict):
                    label = label.get("untrusted", "")
                if not isinstance(label, str) or not re.fullmatch(r"-?[0-9]{1,20}", chat):
                    continue
                if not telegram:
                    label = label.removeprefix("<untrusted>").removesuffix("</untrusted>")
                username = row.get("username") or ""
                if query.lstrip("@").casefold() not in (label + " " + username + " " + chat).casefold():
                    continue
                chats.append({"id": chat, "name": label[:256] or chat, "username": username})
                if len(chats) == 40:
                    break
            return web.json_response({"chats": chats})
        except (OSError, KeyError, TypeError, ValueError, aiohttp.ClientError, TimeoutError):
            raise web.HTTPBadGateway() from None

    @staticmethod
    def change_agent(store, data):
        if data.get("op") == "save_workspace":
            store.save_workspace(data.get("id"), data.get("name"), data.get("document_scopes"),
                                 data.get("working_directory"))
        elif data.get("op") == "remove_workspace":
            store.remove_workspace(data.get("id"))
        elif data.get("op") == "remove_agent":
            store.remove_agent(data.get("id"))
        elif data.get("op") == "save_agent":
            store.save_agent(*(data.get(k) for k in ("id", "name", "backend", "model", "owner_instructions")),
                             **{k: data[k] for k in ("boundary_instructions", "allow_history",
                                "document_scopes", "private_terms", "working_directory", "effort") if k in data})
        else:
            raise web.HTTPBadRequest()

    async def agents(self, request):
        try:
            store = Reactions(self.reactions_path)
            if request.method == "POST":
                await asyncio.to_thread(self.change_agent, store, await self.body(request))
            agents = store.agents()
            scheduled = await asyncio.to_thread(lambda: ScheduledTasks(self.reactions_path).tasks())
            tasks = [{k: t[k] for k in ('id', 'name', 'runner', 'workspace_id', 'enabled')} for t in scheduled]
            return web.json_response({"agents": agents, "rules": store.rules(), "workspaces": store.workspaces(), "tasks": tasks,
                                      "catalog": await agent_catalog(store.backends(), agents)})
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except (OSError, sqlite3.Error):
            raise web.HTTPServiceUnavailable() from None

    async def expectations(self, request):
        data = await self.body(request) if request.method == 'POST' else None
        def state():
            store = Expectations(self.reactions_path)
            if data is not None:
                keys = {'account', 'provider', 'chat_id', 'user_id', 'message_id', 'op_id'}
                if set(data) != keys or any(not isinstance(data[k], str) or not data[k] for k in keys):
                    raise ValueError('Некорректный выбор')
                store.resolve(**data)
            return {'expectations': store.list(), 'ambiguous': store.ambiguous()}
        try:
            return web.json_response(await asyncio.to_thread(state))
        except (ValueError, KeyError):
            return web.json_response({'error': 'Ответ или ожидание изменились. Обновите список.'}, status=400)

    async def task_preview(self, request):
        data = await self.body(request)
        try:
            return web.json_response({"next": preview(data.get("schedule"), data.get("timezone"))})
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "Проверьте расписание и часовой пояс"}, status=400)

    async def tasks(self, request):
        data = await self.body(request) if request.method == 'POST' else None

        def state():
            profiles = Reactions(self.reactions_path)
            store = ScheduledTasks(self.reactions_path)
            pilot_root = Path.home() / 'projects/crm-moyklass-mcp'
            pilot_installed = (legacy_filial_id() is not None and os.name == 'nt' and (pilot_root / 'survey.py').is_file()
                               and (pilot_root / '.venv/Scripts/python.exe').is_file()
                               and (Path.home() / '.config/crm-moyklass-mcp/first-lesson/manager.json').is_file())
            if data is not None:
                op = data.get('op')
                if op == 'install-crm-pilot':
                    if not pilot_installed:
                        raise ValueError('Опрос CRM не установлен на сервере')
                    if set(data) == {'op'}:
                        task_id = 'crm-first-lesson-daily'
                        title = 'Основной филиал · Опрос после первого занятия'
                        instruction = CRM_TASKS[task_id]
                        branch_id = branch_name = None
                    elif set(data) == {'op', 'filial_id', 'branch_name'}:
                        branch_id = data['filial_id']
                        branch_name = data['branch_name']
                        if (type(branch_id) is not int or not 1 <= branch_id < 2**63
                                or not isinstance(branch_name, str) or not 1 <= len(branch_name.strip()) <= 60):
                            raise ValueError('Укажите числовой ID филиала и название до 60 символов')
                        if branch_id == legacy_filial_id():
                            raise ValueError('Для основного филиала используйте исходную задачу опроса')
                        branch_name = branch_name.strip()
                        task_id = f'crm-first-lesson-{branch_id}'
                        title = f'{branch_name.strip()} · Опрос после первого занятия'
                        instruction = CRM_BRANCH_INSTRUCTION
                    else:
                        raise ValueError('Укажите ID и название филиала')
                    store.save(id=task_id, name=title, runner='codex', instruction=instruction,
                               schedule={'kind': 'daily', 'time': '19:00'}, timezone='Europe/Moscow',
                               enabled=False, send_mode='confirm', provision=True, crm_branch_id=branch_id, crm_branch_name=branch_name)
                elif op == 'save':
                    fields = {'id','name','runner','workspace_id','instruction','schedule','timezone',
                              'send_mode','enabled','catch_up','expect_reply','dialog_config'}
                    if data.keys() - fields - {'op'}:
                        raise ValueError('Неизвестный параметр задачи')
                    store.save(**{k: data[k] for k in fields if k in data})
                elif op in ('run', 'preview-crm'):
                    store.manual(data.get('id'), crm_preview=op == 'preview-crm')
                elif op in ('pause', 'resume'):
                    store.pause(data.get('id'), paused=op == 'pause')
                elif op == 'remove':
                    store.remove(data.get('id'))
                else:
                    raise ValueError('Неизвестное действие')
            tasks = store.tasks()
            return {'tasks': tasks, 'runs': store.history(),
                    'can_install_crm_pilot': pilot_installed and 'crm-first-lesson-daily' not in {t['id'] for t in tasks},
                    'agents': [{k: a[k] for k in ('id', 'name', 'model')} for a in profiles.agents()],
                    'workspaces': [dict(id=w['id'], name=w['name'], document_scopes=[
                        {'alias': scope['alias'], 'operations': scope['operations']} for scope in w['document_scopes']])
                                   for w in profiles.workspaces()]}

        try:
            result = await asyncio.to_thread(state)
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (TypeError, KeyError):
            return web.json_response({'error': 'Проверьте параметры задачи'}, status=400)
        result['pending'] = []
        if any(run['status'] == 'pending' for run in result['runs']):
            try:
                token = self.password_file.read_text().strip()
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as client:
                    async with client.get(GATEWAY_URL + '/api/sends/policy', allow_redirects=False,
                                          headers={'Authorization': 'Bearer ' + token}) as reply:
                        reply.raise_for_status()
                        result['pending'] = [row for row in (await reply.json())['pending']
                                             if row.get('origin') == 'scheduled']
            except (OSError, aiohttp.ClientError, ValueError, TimeoutError):
                result['approvals_offline'] = True
        return web.json_response(result)

    async def test_agent(self, request):
        data = await self.body(request)
        if set(data) != {"id"} or not isinstance(data["id"], str):
            raise web.HTTPBadRequest()
        if self.probe_lock.locked():
            raise web.HTTPConflict()
        async with self.probe_lock:
            try:
                agents = Reactions(self.reactions_path).agents()
            except (OSError, sqlite3.Error):
                raise web.HTTPServiceUnavailable() from None
            agent = next((a for a in agents if a["id"] == data["id"]), None)
            if not agent:
                raise web.HTTPNotFound()
            return web.json_response(await probe_agent(agent))

    async def reaction_rules(self, request):
        servers = await self.gateway_servers()
        accounts = [{"account": s["account_id"], "name": s["name"], "kinds": REACTION_KINDS[s["provider"]],
                     "send_mode": s.get("send_mode")}
                    for s in servers or [] if s.get("provider") in REACTION_KINDS
                    and s.get("status") == "connected" and re.fullmatch("[a-f0-9]{16}", s.get("account_id") or "")]
        try:
            store = Reactions(self.reactions_path)
            if request.method == "POST":
                data = await self.body(request)
                op = data.get("op", "rule")
                if op == "settings":
                    store.set_allow_autonomous(data.get("allow_autonomous"))
                elif op in {"save_agent", "remove_agent"}:
                    await asyncio.to_thread(self.change_agent, store, data)
                elif op == "remove_rule":
                    account, kind, chat = (data.get(key) for key in ("account", "kind", "chat_id"))
                    if (not isinstance(account, str) or not re.fullmatch("[a-f0-9]{16}", account)
                            or kind not in ("dm", "mention") or not isinstance(chat, str)
                            or (chat and not re.fullmatch(r"-?[0-9]{1,20}", chat))):
                        raise web.HTTPBadRequest()
                    if not store.remove_rule(account, kind, chat):
                        raise web.HTTPNotFound()
                elif op == "rule":
                    account, kind, runner, enabled, chat = (data.get(key) for key in
                        ("account", "kind", "runner", "enabled", "chat_id"))
                    action = data.get("action", "draft")
                    if (action not in ("draft", "reply") or not isinstance(account, str)
                            or not re.fullmatch("[a-f0-9]{16}", account) or kind not in ("dm", "mention")
                            or not isinstance(runner, str) or type(enabled) is not bool or not isinstance(chat, str)
                            or (chat and not re.fullmatch(r"-?[0-9]{1,20}", chat))):
                        raise web.HTTPBadRequest()
                    if enabled and not any(a["account"] == account and kind in a["kinds"] for a in accounts):
                        if servers is None:
                            raise web.HTTPServiceUnavailable()
                        raise web.HTTPBadRequest()
                    if not enabled and not any((r["account"], r["kind"], r["chat_id"]) == (account, kind, chat)
                                               for r in store.rules()):
                        raise web.HTTPNotFound()
                    store.rule(account, kind, runner, enabled, chat, action=action,
                               require_confirmation=data.get("require_confirmation", True),
                               chat_label=data.get("chat_label", ""),
                               **({"workspace_id": data["workspace_id"]} if "workspace_id" in data else {}))
                else:
                    raise web.HTTPBadRequest()
            return web.json_response({"online": servers is not None, "accounts": accounts, "agents": store.agents(),
                                      "backends": store.backends(), "allow_autonomous": store.allow_autonomous(),
                                      "workspaces": store.workspaces(), "rules": store.rules(), "drafts": store.recent()})
        except ValueError:
            raise web.HTTPBadRequest() from None
        except (OSError, sqlite3.Error):
            raise web.HTTPServiceUnavailable() from None

    async def send_policy(self, request):
        # Only the fixed approval routes below may forward the owner credential.
        url = GATEWAY_URL + request.path
        body = await self.body(request) if request.method == "POST" else None
        try:
            token = self.password_file.read_text().strip()
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=150)) as client:
                async with client.request(request.method, url, json=body, allow_redirects=False,
                                          headers={"Authorization": "Bearer " + token}) as reply:
                    if reply.status != 200:
                        status = reply.status if reply.status in (400, 404, 409, 429) else 502
                        return web.json_response({"error": "Gateway request failed"}, status=status)
                    return web.json_response(await reply.json())
        except (OSError, aiohttp.ClientError, ValueError, TimeoutError):
            raise web.HTTPBadGateway() from None

    async def connect(self, session_id, provider, target):
        token = self.password_file.read_text().strip()
        payload = {"id": session_id, "provider": provider}
        if target:
            payload["target"] = target
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as client:
            async with client.post(GATEWAY_URL + "/api/accounts/connect",
                    allow_redirects=False, headers={"Authorization": "Bearer " + token}, json=payload) as response:
                response.raise_for_status()
                result = await response.json()
                if result.get("status") != "connected":
                    raise ValueError("Connection incomplete")

    async def revoke_account(self, name):
        token = self.password_file.read_text().strip()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as client:
            async with client.post(GATEWAY_URL + "/api/accounts/logout",
                    allow_redirects=False, headers={"Authorization": "Bearer " + token}, json={"name": name}) as response:
                response.raise_for_status()
                result = await response.json()
                if result.get("ok") is not True:
                    raise ValueError("Logout incomplete")

    async def logout_account(self, request):
        if self.login and self.login.task and not self.login.task.done():
            raise web.HTTPConflict()
        data = await self.body(request)
        name = data.get("name")
        if not isinstance(name, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,100}', name):
            raise web.HTTPBadRequest()
        try:
            await self.revoke_account(name)
        except aiohttp.ClientResponseError as exc:
            if exc.status == 409:
                return web.json_response({"code": "confirm_browser_logout"}, status=409)
            raise web.HTTPBadGateway() from None
        except (OSError, ValueError, aiohttp.ClientError, TimeoutError):
            return web.json_response({"error": "Не удалось завершить сессию. Проверьте подключение и повторите попытку."}, status=502)
        if self.login and name == (self.login.target or self.login.provider + '_' + self.login.directory.name):
            self.login = None
        return web.json_response({"ok": True})

    async def retry(self, request):
        if self.login and self.login.task and not self.login.task.done():
            raise web.HTTPConflict()
        data = await self.body(request)
        if 'id' in data:
            try:
                account = self.saved_account(data['id'])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                raise web.HTTPBadRequest()
            self.login = Login(account['provider'], self.state / account['id'], self.connect, account['target'])
            self.login.phase = 'saved'
        if not self.login or self.login.phase != "saved":
            raise web.HTTPConflict()
        self.login.task = asyncio.create_task(self.login.attach())
        return web.json_response(self.login.public(), status=202)

    async def start(self, request):
        if self.login and self.login.task and not self.login.task.done():
            raise web.HTTPConflict()
        data = await self.body(request)
        provider = data.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise web.HTTPBadRequest()
        if provider == "telegram":
            if not data.get("api_id") and not data.get("api_hash"):
                data.update(self.telegram_credentials() or {})
            api_id, api_hash = data.get("api_id", ""), data.get("api_hash", "")
            if not isinstance(api_id, str) or not api_id.isascii() or not api_id.isdigit() or not 0 < int(api_id) < 2**31:
                raise web.HTTPBadRequest()
            if not isinstance(api_hash, str) or len(api_hash) != 32 or any(c not in "0123456789abcdefABCDEF" for c in api_hash):
                raise web.HTTPBadRequest()
        target = data.get("target")
        if target is not None and (not isinstance(target, str) or not target or len(target) > 100 or not all(c.isascii() and (c.isalnum() or c in "-_") for c in target)):
            raise web.HTTPBadRequest()
        if provider == "telegram":
            private_json(self.state / "telegram-api.json", {"api_id": api_id, "api_hash": api_hash})
        job = Login(provider, self.state / secrets.token_hex(8), self.connect, target)
        if provider == "vk":
            method = data.get("auth_method", "oauth" if "client_id" in data or "redirect_uri" in data else "browser")
            if method == "browser":
                servers = await self.gateway_servers()
                if any(s.get("auth_method") == "browser" and s["name"] != target for s in servers or []):
                    return web.json_response({"code": "browser_profile_in_use"}, status=409)
                if self.login and self.login.task and not self.login.task.done():
                    raise web.HTTPConflict()
            elif method == "oauth":
                from vk_account import begin_login
                client_id, redirect_uri = data.get("client_id"), data.get("redirect_uri")
                if not isinstance(client_id, str) or not isinstance(redirect_uri, str):
                    raise web.HTTPBadRequest()
                try:
                    job.authorization_url, job.vk_flow = begin_login(client_id, redirect_uri)
                except ValueError:
                    raise web.HTTPBadRequest() from None
                private_json(self.state / "vk-app.json", {"client_id": client_id, "redirect_uri": redirect_uri})
            else:
                raise web.HTTPBadRequest()
            data["auth_method"] = method
        self.login = job
        self.login.task = asyncio.create_task(self.login.run(data))
        return web.json_response(self.login.public(), status=202)

    async def password(self, request):
        data = await self.body(request)
        password = data.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 1024:
            raise web.HTTPBadRequest()
        if not self.login or self.login.phase != "password" or self.login.password.full():
            raise web.HTTPConflict()
        self.login.password.put_nowait(password)
        self.login.phase, self.login.message = "connecting", "Проверяем пароль…"
        return web.json_response({"ok": True})

    async def vk_callback(self, request):
        data = await self.body(request)
        value = data.get("callback_url")
        if not isinstance(value, str) or not 1 <= len(value) <= 6000:
            raise web.HTTPBadRequest()
        if not self.login or self.login.provider != "vk" or self.login.phase != "authorize":
            raise web.HTTPConflict()
        self.login.callback.put_nowait(value)
        self.login.phase, self.login.message = "connecting", "Проверяем ответ VK ID…"
        self.login.authorization_url = None
        return web.json_response({"ok": True})

    async def cancel(self, request):
        if request is not None and self.login and self.login.attaching:
            raise web.HTTPConflict()
        if self.login and self.login.task and not self.login.task.done():
            self.login.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.login.task
            self.login.qr = None
            self.login.phase, self.login.message = "cancelled", "Вход отменён."
        return web.json_response({"ok": True})

    async def cleanup(self, app):
        await self.cancel(None)

    def app(self):
        app = web.Application(middlewares=[self.guard], client_max_size=8192)
        app.add_routes([web.post("/api/unlock", self.unlock), web.post("/api/logout", self.logout), web.get("/api/status", self.status),
            web.get("/api/expectations", self.expectations), web.post("/api/expectations", self.expectations),
            web.post("/api/task-dialog/{action:start|status|list|revoke|authorize}", self.send_policy),
            web.get("/api/tasks", self.tasks), web.post("/api/tasks", self.tasks), web.post("/api/tasks/preview", self.task_preview),
            web.get("/api/agents", self.agents), web.post("/api/agents", self.agents), web.post("/api/agents/test", self.test_agent),
            web.post("/api/reactions/chats", self.reaction_chats), web.get("/api/reactions", self.reaction_rules), web.post("/api/reactions", self.reaction_rules),
            web.get("/api/{scope:sends|telegram}/policy", self.send_policy),
            web.get("/api/{scope:sends|telegram}/count", self.send_policy),
            web.post("/api/{scope:sends|telegram}/mode", self.send_policy),
            web.post("/api/{scope:sends|telegram}/decision", self.send_policy),
            web.get("/api/operations", self.operations), web.get("/api/telegram-api", self.saved_telegram_api), web.get("/api/connections", self.connections), web.post("/api/start", self.start),
            web.post("/api/accounts/browser", self.browser_window), web.post("/api/accounts/logout", self.logout_account), web.post("/api/retry", self.retry), web.post("/api/password", self.password), web.post("/api/vk/callback", self.vk_callback), web.post("/api/cancel", self.cancel)])
        async def static(request):
            name = request.match_info.get("name") or "index.html"
            if name not in {"index.html", "app.js", "style.css", "favicon.svg", "inter-latin-wght-normal.woff2", "inter-cyrillic-wght-normal.woff2", "Inter-LICENSE.txt"}:
                raise web.HTTPNotFound()
            return web.FileResponse(ROOT / "web" / name)
        app.router.add_get("/", static)
        app.router.add_get("/{name}", static)
        app.cleanup_ctx.append(self.browser_idle)
        app.on_cleanup.append(self.cleanup)
        return app


if __name__ == "__main__":
    os.umask(0o077)
    # pythonw has no stderr; PyMax requires a writable stream even with logging disabled.
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    web.run_app(Panel().app(), host="127.0.0.1", port=18881, access_log=None)
