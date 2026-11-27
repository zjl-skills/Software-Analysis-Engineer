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
close_handle = kernel.CloseHandle
close_handle.argtypes = [wintypes.HANDLE]
close_handle.restype = wintypes.BOOL


def final_path(handle):
    size = get_final_path(handle, None, 0, 0)
    if size:
        buffer = ctypes.create_unicode_buffer(size)
        if 0 < get_final_path(handle, buffer, size, 0) < size:
            return buffer.value
    raise ctypes.WinError(ctypes.get_last_error())


def open_handle(path, directory):
    # 确认路径已规范化，使用扩展路径避免 Win32 对路径分量作额外转换。
    name = str(path)
    if not name.startswith("\\\\?\\"):
        name = "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name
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
            try:
                actual = final_path(handle)
            except OSError as exc:
                # SMB 可能不允许查询规范化路径。父目录与末级属性仍由句柄核验。
                if not name.startswith("\\\\?\\UNC\\") or exc.winerror != 5:
                    raise
            else:
                if os.path.normcase(actual.rstrip("\\")) != os.path.normcase(name.rstrip("\\")):
                    raise OSError(f"打开的文件实际路径与已检查路径不一致：{path}")
    except (OSError, ValueError):
        close_handle(handle)
        raise
    return handle, info.attributes


def as_read_descriptor(handle):
    # 成功转换后由 Python 文件描述符负责关闭原生句柄。
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        close_handle(handle)
        raise
