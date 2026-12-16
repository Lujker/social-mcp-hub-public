"""Windows support for the pinned MAX connector's private session store."""
import os


def install():
    if os.name != 'nt':
        return
    import contextlib
    import msvcrt
    import sys
    import types
    from pathlib import Path
    import win32api
    import win32con
    import win32security as security

    fcntl = types.ModuleType('fcntl')
    fcntl.LOCK_EX, fcntl.LOCK_NB, fcntl.LOCK_UN = 1, 2, 4

    def flock(fd, operation):
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK if operation == fcntl.LOCK_UN else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if operation != fcntl.LOCK_UN:
                raise BlockingIOError from exc
            raise

    fcntl.flock = flock
    sys.modules['fcntl'] = fcntl
    try:
        from max_mcp_server.session import store
    finally:
        del sys.modules['fcntl']

    def private(path):
        descriptor = security.GetFileSecurity(str(path), security.OWNER_SECURITY_INFORMATION |
                                              security.DACL_SECURITY_INFORMATION)
        token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user, _ = security.GetTokenInformation(token, security.TokenUser)
        finally:
            token.Close()
        trusted = {security.ConvertSidToStringSid(user), 'S-1-5-18', 'S-1-5-32-544'}
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None or security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) not in trusted:
            return False
        for index in range(acl.GetAceCount()):
            header, _, sid = acl.GetAce(index)
            if header[0] != security.ACCESS_ALLOWED_ACE_TYPE or security.ConvertSidToStringSid(sid) not in trusted | {'S-1-3-4'}:
                return False
        return True

    def check(path, directory):
        path = Path(path)
        info = path.lstat()
        if (info.st_file_attributes & 0x400 or path.is_dir() != directory
                or not private(path)):
            raise store.InsecurePermissions(f'Небезопасные права или тип: {path}')

    def ensure_private_dir(path, *, fix=False):
        path = Path(path)
        if not path.exists():
            check(path.parent, True)
            path.mkdir()
        check(path, True)

    def check_private_file(path, *, fix=False):
        check(path, False)

    def write_private_bytes(path, data):
        tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        try:
            with open(tmp, 'xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            check(tmp, False)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise

    store.ensure_private_dir = ensure_private_dir
    store.check_private_file = check_private_file
    store.write_private_bytes = write_private_bytes

    from max_mcp_server.security import paths
    from max_mcp_server.errors import Forbidden, InvalidArgument, NotFound
    import win32file

    def read_upload(raw_path, upload_dir, *, max_bytes):
        if upload_dir is None:
            raise Forbidden('Отправка файлов выключена: задайте MAX_UPLOAD_DIR')
        if not raw_path or '\x00' in raw_path or '://' in raw_path:
            raise InvalidArgument('Некорректный путь к файлу')
        base = Path(upload_dir).expanduser().resolve()
        if not base.is_dir():
            raise Forbidden('MAX_UPLOAD_DIR не существует или это не каталог')
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            handle = win32file.CreateFile(str(candidate), win32con.GENERIC_READ, win32con.FILE_SHARE_READ,
                                          None, win32con.OPEN_EXISTING, 0x00200000, None)
        except Exception as exc:
            if getattr(exc, 'winerror', None) in (2, 3):
                raise NotFound('Файл не найден в MAX_UPLOAD_DIR') from exc
            raise Forbidden('Файл нельзя открыть') from exc
        with contextlib.closing(handle):
            attrs, _, _, _, _, size_hi, size_lo, links, _, _ = win32file.GetFileInformationByHandle(handle)
            actual = Path(win32file.GetFinalPathNameByHandle(handle, 0).removeprefix('\\\\?\\')).resolve()
            if (attrs & (win32con.FILE_ATTRIBUTE_REPARSE_POINT | win32con.FILE_ATTRIBUTE_DIRECTORY)
                    or links != 1 or not actual.is_relative_to(base) or actual == base):
                raise Forbidden('Файл недоступен для отправки')
            size = (size_hi << 32) | size_lo
            if not size or size > max_bytes:
                raise InvalidArgument('Файл пустой или превышает ограничение размера')
            chunks, total = [], 0
            while True:
                _, chunk = win32file.ReadFile(handle, min(1 << 20, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise InvalidArgument('Файл превышает ограничение размера')
                chunks.append(chunk)
            if total != size:
                raise InvalidArgument('Файл изменился во время чтения')
        return paths.UploadFile(name=paths.safe_filename(actual.name, fallback='file'), data=b''.join(chunks),
                                path=actual, rel=os.path.relpath(actual, base))

    paths.read_upload = read_upload
