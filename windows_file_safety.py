"""Windows file handles and stream enumeration for safe transfers.

The handle denies write and delete sharing while a source or destination is
being validated. Mutations use the handle itself so a path cannot be swapped
between validation and the operation.
"""
import ctypes
import os
import uuid
from ctypes import wintypes


if os.name == 'nt':
    import msvcrt

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE]
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL
    _kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    wintypes.LPVOID, wintypes.DWORD]
    _kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.LPVOID,
                                        wintypes.DWORD]
    _kernel.FindFirstStreamW.restype = wintypes.HANDLE
    _kernel.FindNextStreamW.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel.FindNextStreamW.restype = wintypes.BOOL
    _kernel.FindClose.argtypes = [wintypes.HANDLE]
    _kernel.FindClose.restype = wintypes.BOOL
    _kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     wintypes.LPVOID, wintypes.DWORD]
    _kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    _kernel.GetVolumePathNameW.restype = wintypes.BOOL
    _kernel.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                              ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                              ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    _kernel.GetVolumeInformationW.restype = wintypes.BOOL

    class _StreamData(ctypes.Structure):
        _fields_ = [('size', ctypes.c_longlong), ('name', wintypes.WCHAR * 296)]

    class _BasicInfo(ctypes.Structure):
        _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong),
                    ('modified', ctypes.c_longlong), ('changed', ctypes.c_longlong),
                    ('attributes', wintypes.DWORD)]


_READ = 0x80000000
_DELETE = 0x00010000
_READ_ATTRIBUTES = 0x80
_SHARE_READ = 1
_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _error(path):
    code = ctypes.get_last_error()
    return OSError(None, ctypes.FormatError(code).strip(), path, code)


def _open(path, access, share):
    handle = _kernel.CreateFileW(path, access, share, None, _OPEN_EXISTING, 0, None)
    if handle == _INVALID_HANDLE:
        raise _error(path)
    return handle


class LockedFile:
    """An open file that denies new writers and path replacement."""

    def __init__(self, path, *, delete=False, read=True):
        if os.name != 'nt':
            raise OSError('Safe Windows file locking is unavailable on this platform.')
        self.path = path
        access = (_READ if read else _READ_ATTRIBUTES) | (_DELETE if delete else 0)
        self.handle = _open(path, access, _SHARE_READ)

    def close(self):
        if self.handle is not None:
            _kernel.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def reader(self):
        """Duplicate the handle into a Python stream without releasing the lock."""
        duplicate = wintypes.HANDLE()
        process = _kernel.GetCurrentProcess()
        _kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                             wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
                                             wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _kernel.DuplicateHandle.restype = wintypes.BOOL
        if not _kernel.DuplicateHandle(process, self.handle, process, ctypes.byref(duplicate),
                                       0, False, 2):
            raise _error(self.path)
        try:
            descriptor = msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
        except Exception:
            _kernel.CloseHandle(duplicate)
            raise
        return os.fdopen(descriptor, 'rb')

    def rename(self, new_path):
        """Rename this exact file to an unused path without releasing the lock."""
        new_path = os.path.abspath(new_path)
        byte_length = len(new_path.encode('utf-16-le', 'surrogatepass'))
        class _RenameInfo(ctypes.Structure):
            _fields_ = [('replace', wintypes.DWORD), ('root', wintypes.HANDLE),
                        ('length', wintypes.DWORD), ('name', wintypes.WCHAR * (byte_length // 2 + 1))]
        info = _RenameInfo(0, None, byte_length, new_path)
        if not _kernel.SetFileInformationByHandle(self.handle, 3, ctypes.byref(info), ctypes.sizeof(info)):
            raise _error(new_path)
        self.path = new_path

    def delete(self, validate=None):
        """Mark this exact open file for deletion when the handle closes."""
        if validate is not None and not validate():
            raise OSError('The file or its additional data changed and the original was kept.')
        disposition = ctypes.c_ubyte(1)
        if not _kernel.SetFileInformationByHandle(self.handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise _error(self.path)


def stream_names(path):
    """Return named data stream suffixes, raising when they cannot be checked."""
    if os.name != 'nt':
        return []
    data = _StreamData()
    handle = _kernel.FindFirstStreamW(path, 0, ctypes.byref(data), 0)
    if handle == _INVALID_HANDLE:
        code = ctypes.get_last_error()
        if code == 38:
            return []
        if code in (1, 87) and not _volume_has_streams(path):
            return []
        raise OSError(None, ctypes.FormatError(code).strip(), path, code)
    names = []
    try:
        while True:
            name = data.name
            if name != '::$DATA' and name.endswith(':$DATA'):
                names.append(name[:-6])
            if not _kernel.FindNextStreamW(handle, ctypes.byref(data)):
                code = ctypes.get_last_error()
                if code != 38:
                    raise _error(path)
                break
    finally:
        _kernel.FindClose(handle)
    return names


def _volume_has_streams(path):
    """Fail closed if a provider cannot establish its stream capabilities."""
    root = ctypes.create_unicode_buffer(32768)
    if not _kernel.GetVolumePathNameW(os.path.abspath(path), root, len(root)):
        raise _error(path)
    flags = wintypes.DWORD()
    if not _kernel.GetVolumeInformationW(root.value, None, 0, None, None,
                                         ctypes.byref(flags), None, 0):
        raise _error(path)
    return bool(flags.value & 0x00040000)  # FILE_NAMED_STREAMS


def change_token(path):
    """Detect content or metadata changes even when modification time is restored."""
    if os.name != 'nt':
        return os.stat(path, follow_symlinks=False).st_ctime_ns
    handle = _open(path, _READ_ATTRIBUTES, _SHARE_READ | 2 | _SHARE_DELETE)
    try:
        return handle_change_token(handle, path)
    finally:
        _kernel.CloseHandle(handle)


def handle_change_token(handle, path):
    info = _BasicInfo()
    if not _kernel.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
        raise _error(path)
    return info.changed


def open_stream(path):
    """Open an alternate stream without allowing concurrent writers."""
    handle = _open(path, _READ, _SHARE_READ | _SHARE_DELETE)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        _kernel.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, 'rb')


def unique_backup(path):
    name = os.path.basename(path)[:80] or 'file'
    return os.path.join(os.path.dirname(path), f'.waypane-backup-{name}-{uuid.uuid4().hex}')
