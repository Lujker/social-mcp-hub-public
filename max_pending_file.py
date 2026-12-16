"""Private connector operations binding a MAX approval to an upload's name and bytes."""
import asyncio
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from pydantic import Field

from max_mcp_server.errors import Forbidden, InvalidArgument
from max_mcp_server.security.paths import read_upload
from max_mcp_server.tools.common import WriteSpec, tool_guard
from max_mcp_server.tools.write import MAX_TEXT, WRITE_TOOLS, WriteTools


def upload_fingerprint(path, settings):
    directory = settings.upload_path
    upload = read_upload(path, directory, max_bytes=settings.upload_max_bytes)
    digest = hashlib.sha256(upload.data).hexdigest()

    if os.name == 'nt':
        return {'filename': upload.name, 'size': len(upload.data), 'sha256': digest}

    # Upstream allows hard links. Attest that the same bytes exist on a single-link
    # regular file inside the upload directory before exposing their fingerprint.
    fd = os.open(upload.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        meta = os.fstat(fd)
        actual = Path(os.readlink(f'/proc/self/fd/{fd}'))
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                or not actual.is_relative_to(directory.expanduser().resolve())
                or meta.st_size != len(upload.data)):
            raise Forbidden('Файл недоступен для подтверждения')
        checked = hashlib.sha256()
        for offset in range(0, meta.st_size, 1 << 20):
            checked.update(file.read(min(1 << 20, meta.st_size - offset)))
        if checked.hexdigest() != digest or file.read(1):
            raise InvalidArgument('Файл изменился во время подготовки')
    return {'filename': upload.name, 'size': len(upload.data), 'sha256': digest}


def register_file_approval(server, deps):
    if deps.policy.read_only:
        return []

    async def max_upload_fingerprint(chat_id: int, path: str) -> dict[str, Any]:
        return await asyncio.to_thread(upload_fingerprint, path, deps.settings)

    async def max_send_file_verified(chat_id: int, path: str, sha256: str, filename: str,
            caption: Annotated[str | None, Field(max_length=MAX_TEXT)] = None,
            kind: Literal['auto', 'photo', 'file', 'voice'] = 'auto', reply_to: int | None = None,
            duration_s: Annotated[float | None, Field(gt=0, le=3600)] = None) -> dict[str, Any]:
        # Inspect the exact immutable OutgoingFile passed to the connector. Do not reopen
        # the filename after this check. All MIME, caption and voice rules stay upstream.
        async def send(*args, files, **kwargs):
            if (len(files) != 1 or files[0].name != filename
                    or hashlib.sha256(files[0].data).hexdigest() != sha256):
                raise InvalidArgument('Файл изменился после создания запроса. Создайте новый запрос.')
            return await deps.adapter.send(*args, files=files, **kwargs)

        sender = WriteTools(SimpleNamespace(settings=deps.settings, serializer=deps.serializer,
                                            adapter=SimpleNamespace(send=send)))
        return await sender.max_send_file(chat_id, path, caption, kind, reply_to, duration_s)

    functions = [(max_upload_fingerprint, WriteSpec()), (max_send_file_verified, WRITE_TOOLS['max_send_file'][3])]
    for fn, spec in functions:
        server.add_tool(tool_guard(fn.__name__, deps=deps, spec=spec)(fn), name=fn.__name__)
    return [fn.__name__ for fn, _ in functions]
