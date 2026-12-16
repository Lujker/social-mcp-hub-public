"""Lifecycle of a dedicated Windows Edge profile controlled from WSL."""
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

POWERSHELL = 'powershell.exe' if os.name == 'nt' else '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'


class BrowserUnavailable(RuntimeError):
    pass


async def _run(*args, timeout=25, input_data=None):
    env = os.environ.copy()
    if not env.get('WSL_INTEROP') and Path('/run/WSL/1_interop').is_socket():
        env['WSL_INTEROP'] = '/run/WSL/1_interop'
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env)
    try:
        async with asyncio.timeout(timeout):
            stdout, _ = await proc.communicate(input_data)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise BrowserUnavailable('Browser command unavailable')
    return stdout.decode('utf-8-sig').strip()


class BrowserProfile:
    def __init__(self, profile, url, session, state):
        self.profile, self.url, self.session = profile, url, session
        self.state = Path(state) / profile
        self.window = self.state / 'manual'
        self.activity = self.state / 'active'
        self.signin = self.state / 'signin'

    @asynccontextmanager
    async def lock(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.state / 'lock').open('a+b') as stream:
            if os.name == 'nt':
                import msvcrt
                if stream.tell() == 0:
                    stream.write(b'0')
                    stream.flush()
            else:
                import fcntl
            while True:
                try:
                    if os.name == 'nt':
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, PermissionError):
                    await asyncio.sleep(.1)
            try:
                yield
            finally:
                if self.activity.exists():
                    self.activity.touch()
                if os.name == 'nt':
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    async def launch(self, mode):
        script = Path(__file__).parent / 'scripts/profile-edge.ps1'
        native = str(script) if os.name == 'nt' else await _run('/usr/bin/wslpath', '-w', script)
        raw = await _run(POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                         '-File', native, '-Mode', mode, '-Profile', self.profile, '-StartUrl', self.url, timeout=40)
        return json.loads(raw) if raw else {}

    async def browser(self, pair=False):
        mode = 'Window' if pair else ('Use' if self.window.exists() else 'Background')
        self.activity.touch()
        config = await self.launch(mode)
        if not config['window']:
            self.window.unlink(missing_ok=True)
        cli = config['cli'] if os.name == 'nt' else await _run('/usr/bin/wslpath', '-u', config['cli'])
        return [cli, '--json', '--session', self.session, '--cdp', config['endpoint']]

    async def set_window(self, visible):
        async with self.lock():
            await self.launch('Window' if visible else 'Background')
            if visible:
                self.window.touch()
            else:
                self.window.unlink(missing_ok=True)
            self.activity.touch()

    async def close_idle(self, idle_seconds=120):
        def idle():
            try:
                return time.time() - self.activity.stat().st_mtime >= idle_seconds
            except FileNotFoundError:
                return False
        if idle():
            async with self.lock():
                if idle():
                    status = await self.launch('StopHidden')
                    if not status.get('window'):
                        self.window.unlink(missing_ok=True)
                        self.activity.unlink(missing_ok=True)
