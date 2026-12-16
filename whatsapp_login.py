"""Feed rotating WhatsApp QR codes from the linked-device helper to the panel."""
import asyncio
import json
import os
from pathlib import Path


def executable():
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "SocialMcpHub/tools/social-whatsapp.exe"
    return Path(__file__).parent / ".venv/bin/social-whatsapp"


async def login(directory, show_qr_callback):
    command = executable()
    process = await asyncio.create_subprocess_exec(
        command, "login", directory / "whatsapp",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async for line in process.stdout:
            code = json.loads(line)["qr"]
            if not isinstance(code, str) or not code:
                raise ValueError("Invalid WhatsApp pairing response")
            await show_qr_callback(code)
        if await process.wait() != 0:
            raise RuntimeError("WhatsApp pairing failed")
    finally:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                process.kill()
                await process.wait()
