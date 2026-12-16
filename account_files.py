"""Read saved account JSON without following a profile or file symlink."""
import errno
import json
import os


def read_account_json(directory, filename):
    if os.name == 'nt':
        return _read_windows(directory, filename)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('Invalid account file') from None
            raise
        with os.fdopen(fd, encoding='utf-8') as stream:
            return json.load(stream)
    finally:
        os.close(parent)


def _read_windows(directory, filename):
    import ctypes
    import msvcrt
    from ctypes import wintypes
    from pathlib import Path

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    def open_checked(path, flags):
        handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, flags | 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        info = (wintypes.DWORD * 2)()
        if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.get_last_error()
            kernel.CloseHandle(handle)
            raise ctypes.WinError(error)
        if info[0] & 0x400:
            kernel.CloseHandle(handle)
            raise ValueError('Invalid account file')
        return handle

    parent = open_checked(directory, 0x02000000)
    try:
        handle = open_checked(Path(directory) / filename, 0)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            kernel.CloseHandle(handle)
            raise
        with os.fdopen(fd, encoding='utf-8') as stream:
            return json.load(stream)
    finally:
        kernel.CloseHandle(parent)
