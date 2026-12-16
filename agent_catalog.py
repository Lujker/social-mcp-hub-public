"""Local reaction adapter discovery and isolated, synthetic profile checks."""
import asyncio
import json
import os
import re
import shutil
from pathlib import Path

from reactions import BUILTIN_MODELS, RunnerError, _dsh_runtime, _run, _sandbox, run_draft

LABELS = {'codex': 'Codex', 'dsh': 'DSH', 'pi': 'Pi', 'claude': 'Claude Code'}
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}')


def _binary(name):
    candidate = shutil.which(name) or Path.home() / '.local/bin' / name
    return Path(candidate).resolve() if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else None


async def _builtin_catalog(name):
    models = []
    installed = False
    if os.name == 'nt' and name == 'codex':
        from reaction_openai import ModelError, credentials
        try:
            _, _, account = credentials()
        except ModelError:
            return False, [], 'Windows: не найдена авторизация Codex.'
        return True, ['gpt-6.1-terra'], ('Windows: используется вход Codex через ChatGPT.' if account else
                          'Windows: используется OpenAI API с ключом Codex.')
    if os.name == 'nt' and name == 'dsh':
        node = shutil.which('node.exe')
        installed = bool(node and (Path(node).parent / 'node_modules/@deepseek-ai/dsh/node_modules/'
                                   '@deepseek-ai/dsh-llm-deepseek/lib/index.js').is_file())
        return installed, [], ('Windows: подключается модельная авторизация DSH; проверьте запуск.'
                               if installed else 'Windows: не найден установленный модельный SDK DSH.')
    credential = Path.home() / ('.codex/auth.json' if name == 'codex' else '.dsh/.credentials.yaml')
    auth = ('Файл входа найден. Доступ к модели проверяется пробным запуском.'
            if credential.is_file() else 'Файл входа не найден.')
    try:
        if name == 'codex':
            exe = _binary(name)
            if not exe:
                return False, [], auth
            installed = True
            raw = await _run(_sandbox() + ['--ro-bind', str(exe), '/bin/codex', '/bin/codex',
                                           'debug', 'models', '--bundled'], b'', 5)
            models = [m['slug'] for m in json.loads(raw)['models'] if m.get('visibility') == 'list']
        else:
            node, root = _dsh_runtime()
            installed = True
            script = """import('/opt/dsh/node_modules/@deepseek-ai/dsh-llm-deepseek/lib/index.js')
                .then(m => console.log(JSON.stringify(m.resolveAdapterOptions({}).models.map(x => x.id))))"""
            raw = await _run(_sandbox() + ['--ro-bind', str(node), '/bin/node', '--ro-bind', str(root),
                                           '/opt/dsh', '/bin/node', '-e', script], b'', 5)
            models = json.loads(raw)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RunnerError, TimeoutError):
        pass
    return installed, models, auth


async def agent_catalog(backends, agents):
    codex, dsh = await asyncio.gather(_builtin_catalog('codex'), _builtin_catalog('dsh'))
    builtins = {'codex': codex, 'dsh': dsh}
    result = []
    for name in dict.fromkeys([*LABELS, *backends, *(a['backend'] for a in agents)]):
        if name in builtins:
            installed, models, auth = builtins[name]
            available = installed
        else:
            available = name in backends
            installed = available or (name in LABELS and _binary(name) is not None)
            models = []
            if available:
                auth = 'Доступ к модели проверяется пробным запуском адаптера.'
                path = Path.home() / '.config/social-mcp-hub/reaction-adapters' / (name + '.models.json')
                try:
                    if path.is_file() and not path.is_symlink() and path.stat().st_size <= 16_384:
                        models = json.loads(path.read_text())
                except (OSError, UnicodeError, ValueError):
                    pass
            elif installed:
                auth = 'CLI установлен. Подключите адаптер реакций.'
            else:
                auth = 'Адаптер реакций не установлен.'
        choices = [m for m in models if isinstance(m, str) and MODEL_NAME.fullmatch(m)] if isinstance(models, list) else []
        default = BUILTIN_MODELS.get(name)
        if default:
            choices.append(default)
        choices.extend(a['model'] for a in agents if a['backend'] == name)
        choices = list(dict.fromkeys(choices))
        result.append(dict(id=name, label=LABELS.get(name, name), installed=installed, available=available,
                           auth=auth, models=choices, default_model=default or next(iter(choices), '')))
    return result


async def probe_agent(agent):
    # Exercise the actual runner with no event, delivery callback or document broker.
    try:
        await run_draft(agent['backend'], 'Проверка соединения. Ответь коротко или пропусти обращение.',
                        model=agent['model'], effort=agent.get('effort'), owner_instructions=agent['owner_instructions'],
                        boundary_instructions=agent['boundary_instructions'], allow_history=agent['allow_history'],
                        document_scopes=[{k: v for k, v in s.items() if k in ('alias', 'operations', 'kind')}
                                         for s in agent['document_scopes']],
                        working_directory=agent['working_directory'])
    except RunnerError as exc:
        return {'ok': False, 'message': str(exc)}
    except (OSError, ValueError, KeyError, TypeError, TimeoutError):
        return {'ok': False, 'message': 'Не удалось запустить профиль. Проверьте установку, вход и выбранную модель.'}
    return {'ok': True, 'message': 'Исполнитель вернул корректный ответ на тестовое обращение.'}
