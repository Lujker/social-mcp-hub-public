"""Supervise local reply processing as part of the gateway lifecycle."""
import asyncio
import logging
import os
from pathlib import Path

from expectation_recovery import recover


def file_version(path):
    try:
        info = path.stat()
        return info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return None


async def stop_process(process):
    if process and process.returncode is None:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()


async def worker(gateway):
    home = Path.home()
    crm = Path(__file__).resolve().parent.parent / 'crm-moyklass-mcp'
    python = crm / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    pilot = home / '.config/crm-moyklass-mcp/first-lesson'
    db = pilot / 'campaign.sqlite3'
    process = previous = versions = None
    try:
        while True:
            sessions = {name: connector.session for name, connector in gateway.sessions.items()
                        if name.split('_')[0] in ('telegram', 'max') and connector.session is not None}
            connected = bool(sessions) and sessions != previous
            retry = False
            if sessions and (pilot / 'manager.json').is_file() and python.is_file():
                try:
                    # No messenger requests while idle. Resume on a local campaign change,
                    # a recorded delivery decision, or an inbound awaiting dispatch.
                    current = tuple(file_version(path) for path in (db, db.with_suffix('.sqlite3-wal'), gateway.journal_path))
                    if process is None or connected or versions != current or await asyncio.to_thread(gateway.expectations.pending_dispatches):
                        first = process is None
                        if first:
                            process = await asyncio.create_subprocess_exec(
                                str(python), str(crm / 'survey.py'), 'event-watch', '--panel-run',
                                cwd=crm, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.DEVNULL)
                        process.stdin.write(b'recover\n' if connected or first else b'sync\n')
                        await process.stdin.drain()
                        if (await asyncio.wait_for(process.stdout.readline(), 120)).strip() != b'OK':
                            raise RuntimeError('CRM worker unavailable')
                        versions = current
                except (OSError, RuntimeError, TimeoutError):
                    logging.getLogger(__name__).warning('CRM reply worker unavailable, retrying')
                    await stop_process(process)
                    process = None
                    retry = True
            if connected:
                if await recover(gateway) is False:
                    retry = True
            previous = None if retry else sessions
            await asyncio.sleep(10 if retry else 2)
    finally:
        await stop_process(process)
