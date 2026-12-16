"""Text-only DSH model calls on Windows."""
import asyncio
import json
import os
import re
import shutil
from pathlib import Path


async def run_dsh(model, instructions, event):
    if os.name != 'nt':
        raise RuntimeError('DSH Windows runner is unavailable')
    if (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model)
            or not isinstance(instructions, str) or not isinstance(event, dict)):
        raise ValueError('Invalid DSH request')
    node = shutil.which('node.exe')
    if not node:
        raise RuntimeError('DSH runtime is unavailable')
    request = json.dumps({'model': model, 'instructions': instructions, 'event': event}, ensure_ascii=False).encode()
    env = {key: value for key, value in os.environ.items() if key.upper() not in {'NODE_OPTIONS', 'NODE_PATH'}}
    proc = await asyncio.create_subprocess_exec(node, str(Path(__file__).with_suffix('.cjs')),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(request), 100)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode or len(out) > 64000:
        raise RuntimeError('DSH model request failed')
    return out.decode('utf-8').strip()
