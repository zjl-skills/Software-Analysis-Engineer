"""Windows 下打开并核验不跟随末级重解析点的句柄。"""

import ctypes
import msvcrt
import os
import stat
from ctypes import wintypes


READ_ATTRIBUTES = 0x80
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x01
FILE_SHARE_WRITE = 0x02
OPEN_EXISTING = 3
OPEN_REPARSE_POINT = 0x00200000
BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_TAG_INFO = 9
FILE_NAME_OPENED = 0x8
ERROR_ACCESS_DENIED = 5
INVALID_HANDLE = ctypes.c_void_p(-1).value


class AttributeTag(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("reparse_tag", wintypes.DWORD)]


kernel = ctypes.WinDLL("kernel32", use_last_error=True)
create_file = kernel.CreateFileW
create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
create_file.restype = wintypes.HANDLE
get_attributes = kernel.GetFileInformationByHandleEx
get_attributes.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
get_attributes.restype = wintypes.BOOL
get_final_path = kernel.GetFinalPathNameByHandleW
get_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
get_final_path.restype = wintypes.DWORD
get_long_path = kernel.GetLongPathNameW
get_long_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
get_long_path.restype = wintypes.DWORD
close_handle = kernel.CloseHandle
close_handle.argtypes = [wintypes.HANDLE]
close_handle.restype = wintypes.BOOL


def query_path(function, target, *flags):
    size = function(target, None, 0, *flags)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    written = function(target, buffer, size, *flags)
    if not written:
        raise ctypes.WinError(ctypes.get_last_error())
    if written >= size:
        raise OSError("Windows 路径在查询期间发生变化")
    return buffer.value


def final_path(handle, *, opened=False):
    return query_path(get_final_path, handle, FILE_NAME_OPENED if opened else 0)


def extended_path(path):
    name = str(path).replace("/", "\\")
    if name[:8].lower() == "\\\\?\\unc\\":
        return "\\\\?\\UNC\\" + name[8:]
    if name.startswith("\\\\?\\"):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


def path_key(path):
    return os.path.normcase(extended_path(path).rstrip("\\"))


def verify_final_path(handle, name, path):
    try:
        actual = final_path(handle)
    except OSError as exc:
        # SMB 可能禁止查询祖先的规范名称，仍须核对句柄报告的打开路径。
        if not name.startswith("\\\\?\\UNC\\") or getattr(exc, "winerror", None) != ERROR_ACCESS_DENIED:
            raise
        actual = final_path(handle, opened=True)
    actual_key = path_key(actual)
    if actual_key == path_key(name):
        return
    # 按需展开真实短名，避免为已经匹配的只可遍历路径查询祖先。
    if actual_key != path_key(query_path(get_long_path, name)):
        raise OSError(f"打开的文件实际路径与已检查路径不一致：{path}")


def open_handle(path, directory):
    # 扩展路径避免 Win32 对路径分量作额外转换。
    name = extended_path(path)
    access = READ_ATTRIBUTES if directory else GENERIC_READ
    # 持有目录句柄期间拒绝常规的重命名/删除操作。
    share = FILE_SHARE_READ | FILE_SHARE_WRITE
    handle = create_file(name, access, share, None, OPEN_EXISTING, OPEN_REPARSE_POINT | BACKUP_SEMANTICS, None)
    if handle == INVALID_HANDLE:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = str(path)
        raise error
    try:
        info = AttributeTag()
        if not get_attributes(handle, FILE_ATTRIBUTE_TAG_INFO, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            verify_final_path(handle, name, path)
    except (OSError, ValueError) as exc:
        close_handle(handle)
        if isinstance(exc, PermissionError):
            # 元数据回退仅适用于无法打开祖先目录的情况。
            raise OSError(f"无法核验已打开的文件或目录：{path}。{exc}") from exc
        raise
    return handle, info.attributes


def as_read_descriptor(handle):
    # 成功转换后由 Python 文件描述符负责关闭原生句柄。
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        close_handle(handle)
        raise
