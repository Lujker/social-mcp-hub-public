"""Revoke only the selected account's remote session, after its connector stops."""
import asyncio
from account_files import read_account_json
from pathlib import Path


async def revoke_session(provider, config, directory=None):
    if provider == 'telegram':
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        if directory is not None:
            data = read_account_json(directory, 'telegram.json')
            session = StringSession(data['session'])
        else:
            # The only legacy Telegram profile supported by this installation.
            if config['command'] != str(Path.home() / '.local/bin/social-telegram-mcp'):
                raise ValueError('Unknown Telegram profile')
            from dotenv import dotenv_values
            root = Path.home() / '.local/state/telegram-mcp-server/social-hub'
            env = dotenv_values(root / 'api.env')
            data = {'api_id': env['TELEGRAM_API_ID'], 'api_hash': env['TELEGRAM_API_HASH']}
            session = str(root / 'account')
        client = TelegramClient(session, int(data['api_id']), data['api_hash'])
        try:
            await client.connect()
            if await client.is_user_authorized() and not await client.log_out():
                raise RuntimeError('Remote logout not confirmed')
        finally:
            await client.disconnect()
    elif provider == 'max':
        from max_windows import install
        install()
        from max_mcp_server.config import Settings
        from max_mcp_server.adapter.pymax_adapter import logout_remote
        from max_mcp_server.errors import SessionExpired
        from max_mcp_server.session.store import ProfileLock, SecureFileStore
        env = config.get('env', {})
        args = config.get('args', [])
        profile = args[args.index('--profile') + 1] if '--profile' in args else env.get('MAX_PROFILE', 'default')
        settings = Settings(profile=profile, state_dir=Path(env['MAX_STATE_DIR']) if env.get('MAX_STATE_DIR') else None)
        with ProfileLock(settings.state_path):
            store = SecureFileStore(settings.state_path)
            if not store.exists():
                raise RuntimeError('No session available to confirm logout')
            try:
                if not await logout_remote(settings):
                    raise RuntimeError('Remote logout not confirmed')
            except SessionExpired:
                # The server already revoked this key (e.g. retry after a save failure).
                pass
    elif provider == 'vk' and directory is not None:
        from vk_account import revoke
        await revoke(directory)
    elif provider == 'whatsapp' and directory is not None:
        from whatsapp_login import executable
        process = await asyncio.create_subprocess_exec(
            executable(), 'logout', directory / 'whatsapp',
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            if await process.wait() != 0:
                raise RuntimeError('WhatsApp device logout not confirmed')
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    else:
        raise ValueError('Unsupported provider')
