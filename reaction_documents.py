"""Access UTF-8 documents inside folders explicitly granted by the account owner."""
try:
    import fcntl
except ImportError:
    fcntl = None
import json
import os
import re
import secrets
import stat
import subprocess
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath


DIR_FLAGS = getattr(os, "O_DIRECTORY", 0) | os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
MAX_DOCUMENT_BYTES = 16_000
OPERATIONS = ('list', 'read', 'create', 'edit')
DOCUMENT_TYPES = {'.md', '.txt'}


def _component(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and not value.startswith('.')
            and re.fullmatch(r'[\w -][\w .-]*', value) is not None)


def workspace_alias(directory, scopes):
    if directory == '/work':
        return None
    if isinstance(directory, str) and directory.startswith('/work/'):
        alias = directory.removeprefix('/work/')
        if _component(alias) and any(scope['alias'] == alias for scope in scopes):
            return alias
    raise ValueError('Выберите рабочую папку из разрешённых папок документов')


def _opened(stack, path, flags, parent=None):
    fd = os.open(path, flags, 0o600, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _check_directory(fd):
    meta = os.fstat(fd)
    if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
        raise ValueError('Недопустимые права папки документов')


def _root(stack, create=False):
    parent = _opened(stack, Path.home(), DIR_FLAGS)
    for name in ('.local', 'share', 'social-mcp-hub', 'documents'):
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        parent = _opened(stack, name, DIR_FLAGS, parent)
    _check_directory(parent)
    return parent


def _host_path(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or '\0' in value:
        raise ValueError('Укажите абсолютный путь на машине хаба')
    if re.match(r'^[A-Za-z]:[\\/]', value):
        windows = PureWindowsPath(value)
        if ('microsoft' not in os.uname().release.lower() or '..' in windows.parts
                or len(windows.parts) < 2 or ':' in value[2:]):
            raise ValueError('Недопустимый путь Windows для текущего хоста')
        try:
            value = subprocess.run(['wslpath', '-u', value], check=True, capture_output=True,
                                   text=True, timeout=3).stdout.rstrip('\n')
        except (OSError, subprocess.SubprocessError):
            raise ValueError('Не удалось определить путь Windows в WSL') from None
    path = Path(value)
    if (path.anchor != '/' or '..' in path.parts or path == Path('/')
            or re.fullmatch(r'/mnt/[a-zA-Z]', str(path)) or path == Path('/mnt')
            or path.parts[1:2] in (('proc',), ('sys',), ('dev',), ('run',))):
        raise ValueError('Укажите конкретную папку или файл на машине хаба')
    return path


def _parent_for_scope(stack, scope, create=False):
    """Walk every granted path component by fd so a linked ancestor cannot redirect an operation."""
    kind = scope.get('kind')
    if kind is None:
        parent = _root(stack, create=create)
        if create:
            try:
                os.mkdir(scope['path'], 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        parent = _opened(stack, scope['path'], DIR_FLAGS, parent)
        _check_directory(parent)
        return parent, None
    path = _host_path(scope['path'])
    parent = _opened(stack, '/', DIR_FLAGS)
    directories = path.parts[1:-1] if kind == 'file' else path.parts[1:]
    for name in directories:
        parent = _opened(stack, name, DIR_FLAGS, parent)
    return parent, path.name if kind == 'file' else None


def _windows_volume(fd):
    # Replacing a DrvFs/NTFS file by rename can silently discard Windows ACLs and streams.
    device = os.fstat(fd).st_dev
    major_minor = f'{os.major(device)}:{os.minor(device)}'
    mounts = Path('/proc/self/mountinfo').read_text().splitlines()
    for mount in mounts:
        options, _, filesystem = mount.partition(' - ')
        if options.split()[2] == major_minor:
            return filesystem.split()[0].lower() in {'9p', 'drvfs', 'ntfs', 'ntfs3', 'fuseblk'}
    raise ValueError('Не удалось проверить тип файловой системы для редактирования')


def _check_unchanged(parent, name, original):
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (not os.path.samestat(original, current) or current.st_size != original.st_size
            or current.st_mtime_ns != original.st_mtime_ns or current.st_ctime_ns != original.st_ctime_ns):
        raise ValueError('Документ изменился, повторите запрос')


def _write_contents(fd, data):
    if os.pwrite(fd, data, 0) != len(data):
        raise OSError('Incomplete document write')
    os.ftruncate(fd, len(data))
    os.fsync(fd)


def _windows_edit(fd, parent, name, original, text):
    # Keep the existing file identity, Windows ACLs, attributes and alternate data streams.
    backup = os.pread(fd, MAX_DOCUMENT_BYTES + 1, 0)
    _check_unchanged(parent, name, original)
    if len(backup) != original.st_size:
        raise ValueError('Документ изменился, повторите запрос')
    try:
        _write_contents(fd, text.encode())
    except OSError:
        _write_contents(fd, backup)
        raise
    return 'edited'


def _document_meta(meta, legacy):
    return (stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_size <= MAX_DOCUMENT_BYTES
            and (not legacy or meta.st_uid == os.getuid()))


def prepare_scopes(scopes):
    if not isinstance(scopes, list) or len(scopes) > 16:
        raise ValueError('Допустимо до 16 ресурсов')
    names = set()
    normalized = []
    for scope in scopes:
        if not isinstance(scope, dict) or set(scope) not in (
                {'alias', 'path', 'operations'}, {'alias', 'path', 'operations', 'kind'}):
            raise ValueError('Проверьте настройки ресурса')
        alias, location, ops = scope['alias'], scope['path'], scope['operations']
        if (not _component(alias) or alias in names or not isinstance(ops, list)
                or not ops or any(op not in OPERATIONS for op in ops)):
            raise ValueError('Укажите уникальную метку и разрешённые действия')
        item = dict(alias=alias, path=location, operations=[op for op in OPERATIONS if op in ops])
        if 'kind' in scope:
            kind = scope['kind']
            if kind not in ('file', 'directory'):
                raise ValueError('Выберите файл или папку')
            if os.name == 'nt':
                from reaction_documents_windows import _path
                path = _path(location)
            else:
                path = _host_path(location)
            if kind == 'file' and (not _component(path.name) or path.suffix.lower() not in DOCUMENT_TYPES
                                    or 'create' in ops):
                raise ValueError('Выберите существующий .md или .txt и допустимые операции')
            item.update(kind=kind, path=str(path))
        elif not _component(location):
            raise ValueError('Недопустимое имя подпапки документов')
        try:
            if os.name == 'nt':
                from reaction_documents_windows import prepare_scope
                item['path'] = prepare_scope(item)
            else:
                with ExitStack() as stack:
                    parent, name = _parent_for_scope(stack, item, create=True)
                    if name and not _document_meta(os.stat(name, dir_fd=parent, follow_symlinks=False), False):
                        raise ValueError('Недопустимый документ')
        except OSError:
            raise ValueError('Не удалось открыть выбранный ресурс') from None
        names.add(alias)
        normalized.append(item)
    return normalized


def _list_documents(parent, only_name, legacy):
    entries = []
    truncated = False
    with ExitStack() as stack:
        names = [only_name] if only_name else (entry.name for entry in stack.enter_context(os.scandir(parent)))
        for index, name in enumerate(names):
            if index >= 1024:
                truncated = True
                break
            if not _component(name):
                continue
            try:
                meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not only_name and stat.S_ISDIR(meta.st_mode):
                if legacy and (meta.st_uid != os.getuid() or meta.st_mode & 0o022):
                    continue
                kind = 'directory'
            elif _document_meta(meta, legacy) and Path(name).suffix.lower() in DOCUMENT_TYPES:
                kind = 'file'
            else:
                continue
            row = dict(name=name, kind=kind, modified_utc=datetime.fromtimestamp(
                meta.st_mtime, timezone.utc).isoformat(timespec='seconds'))
            if len(entries) >= 40 or len(json.dumps(entries + [row], ensure_ascii=False)) > 3900:
                truncated = True
                break
            entries.append(row)
    return json.dumps(dict(entries=sorted(entries, key=lambda r: r['name']), truncated=truncated), ensure_ascii=False)


def access_document(scopes, operation, alias, filename, text=None):
    """Apply one operation, using only the verified scope and relative filename."""
    if not isinstance(filename, str) or len(filename) > 512 or operation not in OPERATIONS:
        raise ValueError('Недопустимый запрос документа')
    scope = next((s for s in scopes if s['alias'] == alias and operation in s['operations']), None)
    if not scope:
        raise ValueError('Действие вне разрешённой области')
    legacy = 'kind' not in scope
    if legacy and not _component(scope['path']):
        raise ValueError('Недопустимая папка документов')
    if operation in ('edit', 'create') and (not isinstance(text, str) or '\x00' in text or len(text.encode()) > MAX_DOCUMENT_BYTES):
        raise ValueError('Допустим небольшой текстовый документ UTF-8')
    try:
        if os.name == 'nt':
            from reaction_documents_windows import access
            return access(scope, operation, filename, text)
        with ExitStack() as stack:
            parent, only_name = _parent_for_scope(stack, scope)
            if only_name:
                if filename not in ('.', only_name) or operation == 'create':
                    raise ValueError('Действие вне разрешённого файла')
                filename = only_name
            parts = [] if filename == '.' and operation == 'list' else filename.split('/')
            if not all(_component(part) for part in parts):
                raise ValueError('Недопустимое относительное имя документа')
            directories = parts if operation == 'list' and not only_name else parts[:-1]
            for directory in directories:
                parent = _opened(stack, directory, DIR_FLAGS, parent)
                if legacy:
                    _check_directory(parent)
            if operation == 'list':
                return _list_documents(parent, only_name, legacy)
            name = parts[-1]
            if Path(name).suffix.lower() not in DOCUMENT_TYPES:
                raise ValueError('Допустим относительный путь к документу .md или .txt')
            if operation in ('read', 'edit'):
                mode = os.O_RDWR if operation == 'edit' and not legacy else os.O_RDONLY
                fd = _opened(stack, name, mode | os.O_NOFOLLOW | os.O_NONBLOCK, parent)
                if operation == 'edit':
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                original = os.fstat(fd)
                if not _document_meta(original, legacy):
                    raise ValueError('Недопустимый документ')
                if operation == 'read':
                    with os.fdopen(os.dup(fd), 'rb') as stream:
                        data = stream.read(MAX_DOCUMENT_BYTES + 1)
                    if len(data) > MAX_DOCUMENT_BYTES or b'\x00' in data:
                        raise ValueError('Допустим небольшой текстовый документ UTF-8')
                    return data.decode('utf-8')
                if not legacy and _windows_volume(fd):
                    return _windows_edit(fd, parent, name, original, text)
            temp = '.reaction-' + secrets.token_hex(16)
            out = _opened(stack, temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, parent)
            try:
                with os.fdopen(os.dup(out), 'wb') as stream:
                    stream.write(text.encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                if operation == 'create':
                    os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                else:
                    if not legacy:
                        # Keep shared file ownership, mode and ACLs when replacing a host document.
                        new_meta = os.fstat(out)
                        if (original.st_uid, original.st_gid) != (new_meta.st_uid, new_meta.st_gid):
                            os.fchown(out, original.st_uid, original.st_gid)
                        os.fchmod(out, stat.S_IMODE(original.st_mode) & 0o777)
                        attrs = set(os.listxattr(fd))
                        for attr in set(os.listxattr(out)) - attrs:
                            os.removexattr(out, attr)
                        for attr in attrs:
                            value = os.getxattr(fd, attr)
                            if attr in os.listxattr(out) and os.getxattr(out, attr) == value:
                                continue
                            if attr.startswith(('security.', 'trusted.')):
                                raise ValueError('Защищённые атрибуты документа')
                            os.setxattr(out, attr, value)
                    _check_unchanged(parent, name, original)
                    os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
                return 'created' if operation == 'create' else 'edited'
            finally:
                try:
                    os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass
    except (OSError, UnicodeError):
        raise ValueError('Не удалось выполнить операцию с документом') from None
