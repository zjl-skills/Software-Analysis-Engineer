"""目录清点、工程类型识别与只读资料访问。"""

import hashlib
import json
import os
import stat
from collections import Counter
from pathlib import Path, PurePosixPath


CONFIG = json.loads((Path(__file__).parent / "config/defaults.json").read_text(encoding="utf-8"))
MAX_ENTRIES = 20_000
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024


class AnalysisError(ValueError):
    """能够向调用方解释的分析失败。"""


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def relative_parts(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise AnalysisError("项目路径须使用相对 POSIX 路径")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
        raise AnalysisError(f"项目相对路径无效：{name}")
    return path.parts


def checked_source(root, name):
    parts = relative_parts(name)
    path = root
    for part in parts:
        path = path / part
        if is_link(path.lstat()):
            raise AnalysisError(f"项目路径包含链接或重解析点：{name}")
    return path


def signature(info):
    # Windows 的 Python 3.12 对路径和文件句柄返回的 ctime 含义不同。
    timestamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, timestamp)


def read_source(root, name, limit):
    path = checked_source(root, name)
    initial = path.lstat()
    if not stat.S_ISREG(initial.st_mode) or initial.st_size > limit:
        raise AnalysisError(f"仅支持读取普通文件，单文件上限 {limit} 字节：{name}")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if signature(opened) != signature(initial):
            raise AnalysisError(f"读取期间资料发生变化：{name}")
        data = stream.read(limit + 1)
        if signature(os.fstat(stream.fileno())) != signature(opened):
            raise AnalysisError(f"读取期间资料发生变化：{name}")
    if len(data) > limit or signature(checked_source(root, name).lstat()) != signature(opened):
        raise AnalysisError(f"读取期间资料发生变化或超过大小限制：{name}")
    return data, hashlib.sha256(data).hexdigest()


def project_classification(files):
    signals = {}
    linux = sorted(name for name in files if PurePosixPath(name).suffix.casefold() in {".dts", ".dtsi"})
    linux_config = [name for name in files if PurePosixPath(name).name.casefold() in {"kconfig", "defconfig"}]
    if linux and linux_config:
        signals["embedded-linux"] = linux[:5] + linux_config[:5]
    rtos = sorted(name for name in files if PurePosixPath(name).name.casefold() in {"freertosconfig.h", "freertos.h", "zephyr.dts", "tx_api.h"})
    if rtos:
        signals["rtos"] = rtos[:5]
    mcu = sorted(name for name in files if name.casefold().endswith(".ioc")
                 or ("/" not in name and name.casefold().endswith(".ld"))
                 or PurePosixPath(name).name.casefold().startswith(("startup_stm", "system_stm")))
    if mcu:
        signals["mcu"] = mcu[:5]
    boot = sorted(name for name in files if "bootloader" in PurePosixPath(name).parts[:-1])
    if boot:
        signals["bootloader"] = boot[:5]
    system = sorted(name for name in files if PurePosixPath(name).name.casefold() in {"kconfig", "kbuild"}
                    and {"kernel", "drivers"} & set(PurePosixPath(name).parts[:-1]))
    if system and "embedded-linux" not in signals:
        signals["system"] = system[:5]
    if len(signals) > 1:
        return "mixed", signals
    if signals:
        return next(iter(signals)), signals
    if any(PurePosixPath(name).suffix.casefold() in CONFIG["languages"] for name in files):
        return "general", signals
    return "unknown", signals


def inventory(root):
    files, directories, warnings = [], [], []
    pending = [root]
    visited = 0
    while pending and visited < MAX_ENTRIES:
        directory = pending.pop()
        try:
            if is_link(directory.lstat()):
                warnings.append(f"已跳过链接或重解析点：{directory.relative_to(root).as_posix()}")
                continue
            with os.scandir(directory) as entries:
                batch = []
                for entry in entries:
                    if visited >= MAX_ENTRIES:
                        warnings.append(f"清点达到 {MAX_ENTRIES} 项上限，范围可能不完整")
                        break
                    visited += 1
                    batch.append(entry)
            for entry in sorted(batch, key=lambda item: item.name):
                path = Path(entry.path)
                name = path.relative_to(root).as_posix()
                try:
                    relative_parts(name)
                    info = entry.stat(follow_symlinks=False)
                except (OSError, AnalysisError):
                    warnings.append(f"无法清点：{name}")
                    continue
                if is_link(info):
                    warnings.append(f"已跳过链接或重解析点：{name}")
                elif stat.S_ISDIR(info.st_mode) and entry.name.casefold() not in CONFIG["exclude_dirs"]:
                    directories.append(name)
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files.append(name)
        except OSError:
            warnings.append(f"无法清点目录：{directory.relative_to(root).as_posix()}")
    if pending and visited >= MAX_ENTRIES:
        warning = f"清点达到 {MAX_ENTRIES} 项上限，范围可能不完整"
        if warning not in warnings:
            warnings.append(warning)

    files.sort()
    languages = Counter(
        CONFIG["languages"][suffix] for name in files
        if (suffix := PurePosixPath(name).suffix.casefold()) in CONFIG["languages"]
    )
    build_files = [name for name in files if PurePosixPath(name).name.casefold() in CONFIG["build_files"]]
    entries = [name for name in files if PurePosixPath(name).name.casefold() in CONFIG["entry_names"]]
    project_type, signals = project_classification(files)
    return {
        "files": files, "directories": sorted(directories), "warnings": warnings,
        "languages": dict(sorted(languages.items())), "build_files": build_files,
        "entry_candidates": entries, "suggested_type": project_type, "type_signals": signals,
        "excluded_directory_names": CONFIG["exclude_dirs"],
    }


def in_scope(name, scope):
    return any(item == "." or name == item or name.startswith(item + "/") for item in scope)
