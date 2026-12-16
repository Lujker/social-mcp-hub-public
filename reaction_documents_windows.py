"""Windows document access with locked, checked path components."""
import ctypes
import json
import msvcrt
import os
from contextlib import ExitStack
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from reaction_documents import MAX_DOCUMENT_BYTES, DOCUMENT_TYPES, _component

kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel.CreateFileW.restype = wintypes.HANDLE
kernel.CloseHandle.argtypes = [wintypes.HANDLE]
kernel.GetCurrentProcess.restype = wintypes.HANDLE
kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                   ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL,
                                   wintypes.DWORD]

class FileInfo(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD), ('creation', wintypes.FILETIME),
                ('access', wintypes.FILETIME), ('modified', wintypes.FILETIME),
                ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                ('size_low', wintypes.DWORD), ('links', wintypes.DWORD),
                ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD)]

kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInfo)]


def _open(stack, path, *, directory=False, write=False, create=False, max_bytes=MAX_DOCUMENT_BYTES):
    access = 0x80000000 | (0x40000000 if write else 0)
    # No delete sharing prevents replacing any component while it is in use.
    share = 1 if write else 3
    flags = 0x00200000 | (0x02000000 if directory else 0)
    handle = kernel.CreateFileW(str(path), access, share, None, 1 if create else 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    stack.callback(kernel.CloseHandle, handle)
    info = FileInfo()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if info.attributes & 0x400 or bool(info.attributes & 0x10) != directory:
        raise ValueError('Недопустимый ресурс')
    if not directory and (info.links != 1 or (info.size_high << 32 | info.size_low) > max_bytes):
        raise ValueError('Недопустимый документ')
    return handle, info


def _path(value):
    path = PureWindowsPath(value)
    if (not path.is_absolute() or path.drive.startswith('\\\\') or len(path.parts) < 2
            or '..' in path.parts or ':' in str(path)[2:]):
        raise ValueError('Укажите конкретную папку или файл на машине хаба')
    return Path(path)


def _parents(stack, path, include_last=True):
    parts = path.parts if include_last else path.parts[:-1]
    current = Path(parts[0])
    _open(stack, current, directory=True)
    for part in parts[1:]:
        current /= part
        _open(stack, current, directory=True)
    return current


def prepare_scope(item):
    if 'kind' not in item:
        raise ValueError('Укажите существующую папку или файл')
    path = _path(item['path'])
    with ExitStack() as stack:
        _parents(stack, path, item['kind'] == 'directory')
        if item['kind'] == 'file':
            _open(stack, path)
    return str(path)


def _fd(stack, handle, flags):
    # Duplicate so the fd and the retained handle have independent ownership.
    copy = wintypes.HANDLE()
    process = kernel.GetCurrentProcess()
    if not kernel.DuplicateHandle(process, handle, process, ctypes.byref(copy), 0, False, 2):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(copy.value, flags | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(copy)
        raise
    stack.callback(os.close, fd)
    return fd


def access(scope, operation, filename, text):
    path = _path(scope['path'])
    only = path.name if scope['kind'] == 'file' else None
    if only:
        if filename not in ('.', only) or operation == 'create':
            raise ValueError('Действие вне разрешённого файла')
        filename = only
    parts = [] if filename == '.' and operation == 'list' else filename.split('/')
    if not all(_component(part) for part in parts):
        raise ValueError('Недопустимое относительное имя документа')
    with ExitStack() as stack:
        base = _parents(stack, path, not only)
        directories = parts if operation == 'list' and not only else parts[:-1]
        for part in directories:
            base /= part
            _open(stack, base, directory=True)
        if operation == 'list':
            entries, truncated = [], False
            names = [only] if only else (entry.name for entry in stack.enter_context(os.scandir(base)))
            for index, name in enumerate(names):
                if index >= 1024:
                    truncated = True
                    break
                if not _component(name):
                    continue
                candidate = base / name
                try:
                    with ExitStack() as child:
                        if candidate.is_dir():
                            _, info = _open(child, candidate, directory=True)
                            kind = 'directory'
                        elif Path(name).suffix.lower() in DOCUMENT_TYPES:
                            _, info = _open(child, candidate)
                            kind = 'file'
                        else:
                            continue
                        # FILETIME is in 100 ns units since 1601.
                        ticks = info.modified.dwHighDateTime << 32 | info.modified.dwLowDateTime
                        modified = datetime.fromtimestamp(ticks / 10_000_000 - 11644473600, timezone.utc)
                        row = dict(name=name, kind=kind, modified_utc=modified.isoformat(timespec='seconds'))
                except (OSError, ValueError):
                    continue
                if len(entries) >= 40 or len(json.dumps(entries + [row], ensure_ascii=False)) > 3900:
                    truncated = True
                    break
                entries.append(row)
            return json.dumps(dict(entries=sorted(entries, key=lambda r: r['name']), truncated=truncated), ensure_ascii=False)
        if not parts or Path(parts[-1]).suffix.lower() not in DOCUMENT_TYPES:
            raise ValueError('Допустим относительный путь к документу .md или .txt')
        target = base / parts[-1]
        handle, _ = _open(stack, target, write=operation != 'read', create=operation == 'create')
        fd = _fd(stack, handle, os.O_RDONLY if operation == 'read' else os.O_RDWR)
        original = os.read(fd, MAX_DOCUMENT_BYTES + 1)
        if len(original) > MAX_DOCUMENT_BYTES or b'\0' in original:
            raise ValueError('Допустим небольшой текстовый документ UTF-8')
        if operation == 'read':
            return original.decode('utf-8')
        data = text.encode('utf-8')
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, data) != len(data):
                raise OSError('Incomplete document write')
            os.ftruncate(fd, len(data))
            os.fsync(fd)
        except OSError:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, original)
            os.ftruncate(fd, len(original))
            os.fsync(fd)
            raise
        return 'created' if operation == 'create' else 'edited'
