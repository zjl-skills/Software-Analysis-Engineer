"""受约束的只读文件打开和运行目录写入。"""

import ctypes
import errno
import os
import stat
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from uuid import uuid4


if os.name == "nt":
    from . import _winfile


def exclusive_rename():
    # 两个接口的参数相同，禁止覆盖标志由平台定义。
    platforms = {"linux": ("renameat2", 1), "darwin": ("renameatx_np", 4)}
    if sys.platform not in platforms:
        return None, None
    name, flag = platforms[sys.platform]
    operation = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if operation is not None:
        operation.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        operation.restype = ctypes.c_int
    return operation, flag


RENAME_EXCLUSIVE, RENAME_FLAG = exclusive_rename()


class AnalysisError(ValueError):
    """能够向调用方解释的分析失败。"""


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def relative_parts(name):
    if not isinstance(name, str) or not name or any(char in name for char in "\\:\0"):
        raise AnalysisError("项目路径须使用相对 POSIX 路径")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
        raise AnalysisError(f"项目相对路径无效：{name}")
    return path.parts


def identity(info):
    return info.st_dev, info.st_ino


def signature(info):
    # Windows Python 3.12 的路径与句柄 ctime 含义可能不同。
    timestamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (*identity(info), info.st_size, info.st_mtime_ns, timestamp)


def reject_link(info, path):
    if is_link(info):
        raise AnalysisError(f"路径包含链接或重解析点：{path}")


def resolve_path(path, strict=True):
    try:
        return path.resolve(strict=strict)
    except RuntimeError as exc:
        raise AnalysisError(f"无法解析路径：{path}。{exc}") from exc


class SafeDirectory:
    """保存打开目录的身份，POSIX 子项访问固定在目录描述符下。"""

    def __init__(self, path, parent, descriptor, info, search_only=False):
        self.path = path
        self.parent = parent
        self.descriptor = descriptor
        self.identity = identity(info)
        self.search_only = search_only

    def _path_args(self, name):
        if self.descriptor is None:
            return self.path / name, {}
        return name, {"dir_fd": self.descriptor}

    def stat(self, name):
        path, kwargs = self._path_args(name)
        return os.stat(path, follow_symlinks=False, **kwargs)

    def stat_if_present(self, name):
        try:
            return self.stat(name)
        except FileNotFoundError:
            return None

    def verify_binding(self):
        directory = self
        while directory is not None:
            directory.verify_entry()
            directory = directory.parent

    def verify_entry(self):
        current = self.parent.stat(self.path.name) if self.parent else self.path.lstat()
        reject_link(current, self.path)
        if not stat.S_ISDIR(current.st_mode) or identity(current) != self.identity:
            raise AnalysisError(f"目录在操作期间发生变化：{self.path}")

    def child(self, name):
        return directory_handle(self.path / name, self)

    def entries(self):
        # macOS 和 Linux 的 CPython 支持从目录描述符枚举。
        if self.search_only:
            raise PermissionError(f"目录只有搜索权限，无法清点：{self.path}")
        return os.scandir(self.descriptor if self.descriptor is not None else self.path)

    def mkdir(self, name):
        path, kwargs = self._path_args(name)
        os.mkdir(path, 0o700, **kwargs)

    def create(self, name):
        path, kwargs = self._path_args(name)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        return os.fdopen(os.open(path, flags, 0o600, **kwargs), "wb")

    def unlink(self, name):
        path, kwargs = self._path_args(name)
        os.unlink(path, **kwargs)

    def rmdir(self, name):
        path, kwargs = self._path_args(name)
        os.rmdir(path, **kwargs)

    def rename(self, source, target, replace=False):
        operation = os.replace if replace else os.rename
        if self.descriptor is None:
            operation(self.path / source, self.path / target)
        else:
            operation(source, target, src_dir_fd=self.descriptor, dst_dir_fd=self.descriptor)

    def rename_exclusive(self, source, target):
        self.verify_binding()
        if self.descriptor is None:
            self.rename(source, target)
            return
        if RENAME_EXCLUSIVE:
            if RENAME_EXCLUSIVE(self.descriptor, os.fsencode(source), self.descriptor,
                                os.fsencode(target), RENAME_FLAG) == 0:
                return
            error = ctypes.get_errno()
            if error not in {errno.EINVAL, errno.ENOTSUP, errno.ENOSYS}:
                raise OSError(error, os.strerror(error), str(self.path / target))
        # 旧文件系统依赖应用的排他锁和受控目录。
        if self.stat_if_present(target) is not None:
            raise AnalysisError("报告目录已被占用")
        self.rename(source, target)

    def sync(self):
        if self.descriptor is not None and not self.search_only:
            try:
                os.fsync(self.descriptor)
            except OSError as exc:
                if exc.errno not in {errno.EINVAL, errno.ENOTSUP}:
                    raise

    def read(self, name, limit):
        path = self.path / name
        initial = self.stat(name)
        reject_link(initial, path)
        if not stat.S_ISREG(initial.st_mode) or initial.st_size > limit:
            raise AnalysisError(f"仅支持读取普通文件，单文件上限 {limit} 字节：{path}")
        descriptor = self._open_read(name)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or signature(opened) != signature(initial):
                raise AnalysisError(f"读取期间资料发生变化：{path}")
            if self.descriptor is None:
                self.verify_binding()
            data = stream.read(opened.st_size + 1)
            current = self.stat(name)
            if (len(data) != opened.st_size or is_link(current) or signature(opened) != signature(current)
                    or signature(opened) != signature(os.fstat(descriptor))):
                raise AnalysisError(f"读取期间资料发生变化或超过大小限制：{path}")
            self.verify_binding()
        return data, signature(initial)

    def _open_read(self, name):
        if self.descriptor is not None:
            try:
                return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.descriptor)
            except OSError as exc:
                if exc.errno != errno.ELOOP:
                    raise
                raise AnalysisError(f"路径包含链接或重解析点：{self.path / name}") from exc

        path = self.path / name
        handle, attributes = _winfile.open_handle(path, directory=False)
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            _winfile.close_handle(handle)
            raise AnalysisError(f"路径包含链接或重解析点：{path}")
        return _winfile.as_read_descriptor(handle)


@contextmanager
def directory_handle(path, parent=None, allow_metadata_only=False):
    initial = parent.stat(path.name) if parent else path.lstat()
    reject_link(initial, path)
    if not stat.S_ISDIR(initial.st_mode):
        raise AnalysisError(f"路径须为目录：{path}")
    if os.name == "nt":
        directory = SafeDirectory(path, parent, None, initial)
        try:
            handle, attributes = _winfile.open_handle(path, directory=True)
        except PermissionError:
            if not allow_metadata_only:
                raise
            # 只读入口的祖先可能允许遍历但拒绝目录句柄。继续核验路径身份。
            directory.verify_entry()
            yield directory
            return
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            _winfile.close_handle(handle)
            raise AnalysisError(f"路径包含链接或重解析点：{path}")
        if not attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            _winfile.close_handle(handle)
            raise AnalysisError(f"路径须为目录：{path}")
        descriptor = _winfile.as_read_descriptor(handle)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(opened.st_mode) or identity(opened) != directory.identity:
                raise AnalysisError(f"目录在操作期间发生变化：{path}")
            directory.verify_entry()
            yield directory
        finally:
            os.close(descriptor)
        return

    if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd or not hasattr(os, "O_NOFOLLOW"):
        raise AnalysisError("当前平台缺少安全打开目录所需的文件描述符能力")
    target, kwargs = parent._path_args(path.name) if parent else (path, {})
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    search_only = False
    try:
        descriptor = os.open(target, os.O_RDONLY | flags, **kwargs)
    except PermissionError:
        search = getattr(os, "O_SEARCH", getattr(os, "O_PATH", None))
        if search is None:
            raise
        descriptor = os.open(target, search | flags, **kwargs)
        search_only = True
    try:
        if identity(os.fstat(descriptor)) != identity(initial):
            raise AnalysisError(f"目录在操作期间发生变化：{path}")
        yield SafeDirectory(path, parent, descriptor, initial, search_only)
    finally:
        os.close(descriptor)


@contextmanager
def descend(directory, parts):
    with ExitStack() as stack:
        for name in parts:
            directory = stack.enter_context(directory.child(name))
        yield directory


@contextmanager
def open_directory(path, create=False, forbidden=None, allow_traverse_only=False):
    if not path.is_absolute():
        raise AnalysisError(f"须提供绝对目录：{path}")
    parts = path.parts[1:]
    with ExitStack() as stack:
        current = stack.enter_context(directory_handle(Path(path.anchor), allow_metadata_only=allow_traverse_only and bool(parts)))
        for index, part in enumerate(parts, 1):
            if current.identity == forbidden:
                raise AnalysisError("运行目录与原工程目录必须彼此独立")
            if create and (index == len(parts) or current.stat_if_present(part) is None):
                current.mkdir(part)
            current = stack.enter_context(directory_handle(
                current.path / part, current, allow_metadata_only=allow_traverse_only and index < len(parts),
            ))
        yield current


def read_explicit_file(path, limit):
    # 用户直接指定的外部输入可使用路径别名。打开时使用已解析的实际路径。
    resolved = resolve_path(path)
    with open_directory(resolved.parent, allow_traverse_only=True) as directory:
        return directory.read(resolved.name, limit)[0]


def atomic_write(directory, name, data, expected=None):
    temporary = f".write-{uuid4().hex}.tmp"
    with directory.create(temporary) as stream:
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            staged = signature(os.fstat(stream.fileno()))
            stream.close()
            directory.verify_binding()
            current_stage = directory.stat(temporary)
            reject_link(current_stage, directory.path / temporary)
            if signature(current_stage) != staged:
                raise AnalysisError("暂存运行记录已发生变化")
            current = directory.stat_if_present(name)
            if current is not None:
                reject_link(current, directory.path / name)
            if (signature(current) if current else None) != expected:
                raise AnalysisError(f"写入前发现文件已变化：{directory.path / name}")
            directory.rename(temporary, name, replace=True)
            directory.sync()
            return signature(directory.stat(name))
        finally:
            try:
                directory.unlink(temporary)
            except FileNotFoundError:
                pass
