"""目录清点、工程候选识别与只读资料访问。"""

import hashlib
import json
import stat
from collections import Counter, deque
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from .filesystem import AnalysisError, SafeDirectory, descend, is_link, open_directory, relative_parts, resolve_path


CONFIG = json.loads((Path(__file__).parent / "config/defaults.json").read_text(encoding="utf-8"))
DEFAULT_ENTRIES = 20_000
MAX_ENTRIES = 100_000
MAX_INDEX_BYTES = 8 * 1024 * 1024
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_SCAN_WARNINGS = 50


def read_source(root, name, limit):
    parts = relative_parts(name)
    if not parts:
        raise AnalysisError("资料路径须为普通文件")
    if not isinstance(root, SafeDirectory):
        with open_directory(root, allow_traverse_only=True) as directory:
            return read_source(directory, name, limit)
    with descend(root, parts[:-1]) as parent:
        data, _ = parent.read(parts[-1], limit)
    return data, hashlib.sha256(data).hexdigest()


def scan_tree(root, limit):
    files, directories, warnings = [], [], []
    pending = deque([()])
    examined = index_bytes = omitted_warnings = 0
    truncated = False
    exclude = set(CONFIG["exclude_dirs"])

    def note(message):
        nonlocal omitted_warnings
        if len(warnings) < MAX_SCAN_WARNINGS:
            warnings.append(message)
        else:
            omitted_warnings += 1

    while pending and not truncated:
        parts = pending.popleft()
        try:
            with descend(root, parts) as directory, directory.entries() as entries:
                batch_files, batch_directories = [], []
                for entry in entries:
                    if examined == limit or index_bytes >= MAX_INDEX_BYTES:
                        truncated = True
                        break
                    examined += 1
                    item_parts = (*parts, entry.name)
                    name = "/".join(item_parts)
                    try:
                        relative_parts(name)
                        size = len(name.encode("utf-8"))
                        info = entry.stat(follow_symlinks=False)
                    except (OSError, AnalysisError, UnicodeError):
                        note(f"无法清点：{ascii(name)}")
                        continue
                    if is_link(info):
                        note(f"已跳过链接或重解析点：{name}")
                        continue
                    scanned_directory = stat.S_ISDIR(info.st_mode) and entry.name.casefold() not in exclude
                    if not scanned_directory and not stat.S_ISREG(info.st_mode):
                        continue
                    if index_bytes + size > MAX_INDEX_BYTES:
                        truncated = True
                        break
                    if scanned_directory:
                        batch_directories.append(item_parts)
                    else:
                        batch_files.append(name)
                    index_bytes += size
                directory.verify_binding()
                batch_directories.sort()
                pending.extend(batch_directories)
                directories.extend("/".join(parts) for parts in batch_directories)
                files.extend(batch_files)
        except (OSError, AnalysisError):
            note(f"无法清点目录：{'/'.join(parts) or '.'}")
    if truncated:
        warnings.append(f"清点达到 {limit} 项或 8 MiB 索引上限，范围可能不完整")
    if omitted_warnings:
        warnings.append(f"另有 {omitted_warnings} 条清点提示已省略")
    return sorted(files), sorted(directories), warnings, {
        "examined": examined, "limit": limit, "truncated": truncated,
    }


def match_name(name, patterns):
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def summarize(files):
    languages = Counter()
    build, entry, linker, startup = [], [], [], []
    dts, kconfig, kernel, linux, rtos, mcu, boot = [], [], [], [], [], [], []
    zephyr_config = zephyr_markers = False
    build_names = set(CONFIG["build_files"])
    entry_names = set(CONFIG["entry_names"])
    rtos_names = set(CONFIG["rtos_signals"])
    boot_dirs = set(CONFIG["boot_directories"])
    for path in files:
        parts = path.casefold().split("/")
        name = parts[-1]
        suffix = PurePosixPath(name).suffix
        language = CONFIG["languages"].get(suffix)
        if language:
            languages[language] += 1
        if name in build_names or match_name(name, CONFIG["build_patterns"]):
            build.append(path)
        if match_name(name, CONFIG["linker_patterns"]):
            linker.append(path)
        is_startup = suffix in {".s", ".asm", ".c", ".cpp"} and match_name(name, CONFIG["startup_patterns"])
        if is_startup:
            startup.append(path)
        if name in entry_names or is_startup or (parts[-3:-1] == ["src", "bin"] and suffix == ".rs"):
            entry.append(path)

        joined = "/" + "/".join(parts)
        if suffix in {".dts", ".dtsi"}:
            dts.append(path)
            if "/boot/dts/" in joined:
                linux.append(path)
        if name in {"kconfig", "kbuild", "defconfig"} or name.endswith("_defconfig"):
            kconfig.append(path)
        if joined.endswith("/init/main.c") or "/include/linux/" in joined:
            kernel.append(path)
        if suffix in {".bb", ".bbappend", ".bbclass"} or name == "pkg-generic.mk":
            linux.append(path)
        if name == "prj.conf":
            zephyr_config = True
        if name in {"west.yml", "zephyr.dts"} or "/include/zephyr/" in joined:
            zephyr_markers = True
        if name in rtos_names or name == "prj.conf" or "/include/zephyr/" in joined:
            rtos.append(path)
        if suffix == ".ioc" or name.startswith(("startup_stm", "system_stm")):
            mcu.append(path)
        if boot_dirs.intersection(parts[:-1]) or name == "u-boot.lds":
            boot.append(path)

    # prj.conf 单独存在时仅是候选配置文件。
    if not (zephyr_config and zephyr_markers):
        rtos = [path for path in rtos if not path.casefold().endswith("prj.conf")]
    signals = {}
    if linux or (dts and kernel):
        signals["embedded-linux"] = list(dict.fromkeys(linux + dts + kernel + kconfig))[:8]
    elif kernel:
        signals["system"] = kernel[:5]
    if rtos:
        signals["rtos"] = rtos[:5]
    if mcu or (startup and linker and not kernel):
        signals["mcu"] = list(dict.fromkeys(mcu + (startup[:2] + linker[:2] if startup and linker else [])))[:5]
    if boot:
        signals["bootloader"] = boot[:5]
    suggested = "mixed" if len(signals) > 1 else next(iter(signals), "general" if languages else "unknown")
    return {
        "languages": dict(sorted(languages.items())), "build_files": build, "entry_candidates": entry,
        "suggested_type": suggested, "type_signals": signals, "linker_scripts": linker, "startup_candidates": startup,
    }


def inventory(root, limit=DEFAULT_ENTRIES):
    if not 1 <= limit <= MAX_ENTRIES:
        raise AnalysisError(f"扫描项上限须在 1..{MAX_ENTRIES}")
    if not isinstance(root, SafeDirectory):
        with open_directory(resolve_path(root), allow_traverse_only=True) as directory:
            return inventory(directory, limit)
    files, directories, warnings, stats = scan_tree(root, limit)
    root.verify_binding()
    return {
        "files": files, "directories": directories, "warnings": warnings, **summarize(files),
        "excluded_directory_names": CONFIG["exclude_dirs"], "scan_stats": stats,
    }


def in_scope(name, scope):
    return any(item == "." or name == item or name.startswith(item + "/") for item in scope)
