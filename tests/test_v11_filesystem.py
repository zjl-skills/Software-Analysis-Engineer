"""在真实文件系统上验证安全打开和输出边界。"""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v1 import CLI

sys.path.insert(0, str(CLI.parent))
from analysis_engine import filesystem
from analysis_engine.project import read_source


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "root"
        self.root.mkdir()
        self.source = self.root / "source.txt"
        self.source.write_bytes(b"inside")

    def test_open_detects_replacement_of_a_regular_file(self):
        replacement = self.root / "replacement.txt"
        replacement.write_bytes(b"change")
        initial = self.source.stat()
        os.utime(replacement, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        with filesystem.open_directory(self.root) as directory:
            original_open = directory._open_read

            def replace_then_open(name):
                replacement.replace(self.source)
                return original_open(name)

            with patch.object(directory, "_open_read", side_effect=replace_then_open):
                with self.assertRaisesRegex(filesystem.AnalysisError, "资料发生变化"):
                    directory.read(self.source.name, 32)
        self.assertEqual(self.source.read_bytes(), b"change")

    @unittest.skipUnless(os.name == "nt", "Windows 原生重解析点句柄用例")
    def test_windows_native_handle_reads_reparse_attributes(self):
        from analysis_engine import _winfile
        candidates = (Path.home() / "Application Data",
                      Path(os.environ.get("SystemDrive", "C:") + "/Documents and Settings"))
        for path in candidates:
            if not os.path.lexists(path) or not filesystem.is_link(path.lstat()):
                continue
            try:
                handle, attributes = _winfile.open_handle(path, directory=True)
            except PermissionError:
                continue
            try:
                self.assertTrue(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            finally:
                _winfile.close_handle(handle)
            return
        self.skipTest("当前宿主没有可原生打开的系统重解析点")

    @unittest.skipUnless(os.name == "nt", "Windows 目录访问控制回归用例")
    def test_windows_traverse_only_ancestor_preserves_read_access(self):
        from analysis_engine import _winfile
        open_handle = _winfile.open_handle

        def deny_ancestor(path, directory):
            if path == self.base and directory:
                raise PermissionError("模拟只允许遍历的祖先")
            return open_handle(path, directory)

        with patch.object(_winfile, "open_handle", deny_ancestor):
            with self.assertRaises(PermissionError):
                with filesystem.open_directory(self.root):
                    self.fail("写入入口应要求可打开祖先目录")
            data, _ = read_source(self.root, "source.txt", 64)
            self.assertEqual(data, b"inside")

    @unittest.skipUnless(os.name == "posix", "POSIX 使用实建符号链接和目录描述符")
    def test_parent_switch_after_stat_does_not_follow_link(self):
        inner = self.root / "inner"
        inner.mkdir()
        (inner / "source.txt").write_bytes(b"internal")
        outside = self.base / "outside"
        outside.mkdir()
        marker = outside / "source.txt"
        marker.write_bytes(b"external fixture")
        original_stat = filesystem.SafeDirectory.stat

        def stat_then_switch(directory, name):
            info = original_stat(directory, name)
            if directory.path == self.root and name == "inner":
                inner.rename(self.root / "old-inner")
                inner.symlink_to(outside, target_is_directory=True)
            return info

        with patch.object(filesystem.SafeDirectory, "stat", stat_then_switch):
            with self.assertRaises((filesystem.AnalysisError, OSError)):
                read_source(self.root, "inner/source.txt", 32)
        self.assertEqual(marker.read_bytes(), b"external fixture")

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "O_PATH"), "只在 Linux 验证 O_PATH")
    def test_source_can_be_opened_below_search_only_ancestor(self):
        locked = self.root / "search-only"
        locked.mkdir()
        inner = locked / "public"
        inner.mkdir()
        (inner / "body.txt").write_bytes(b"accessible by name")
        locked.chmod(0o100)
        self.addCleanup(locked.chmod, 0o700)
        data, _ = read_source(self.root, "search-only/public/body.txt", 64)
        self.assertEqual(data, b"accessible by name")

    @unittest.skipUnless(os.name == "posix", "POSIX 支持创建 FIFO")
    def test_regular_file_switched_to_fifo_does_not_block(self):
        code = r"""
import os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from analysis_engine.filesystem import AnalysisError, SafeDirectory, open_directory
root = Path(sys.argv[2])
original_open = SafeDirectory._open_read
def switch(directory, name):
    path = directory.path / name
    path.unlink()
    os.mkfifo(path)
    return original_open(directory, name)
with open_directory(root) as directory, patch.object(SafeDirectory, "_open_read", switch):
    try:
        directory.read("source.txt", 32)
    except AnalysisError:
        sys.exit(0)
sys.exit(1)
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(CLI.parent), str(self.root)],
                                capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_state_replacement_and_publication_refuse_existing_target(self):
        with filesystem.open_directory(self.root) as directory:
            _, expected = directory.read("source.txt", 32)
            self.source.write_bytes(b"new contents")
            with self.assertRaisesRegex(filesystem.AnalysisError, "写入前发现文件已变化"):
                filesystem.atomic_write(directory, "source.txt", b"stale", expected)
            self.assertEqual(self.source.read_bytes(), b"new contents")
            self.assertFalse(list(self.root.glob(".write-*.tmp")))
            directory.mkdir("staging")
            directory.mkdir("destination")
            with self.assertRaises((filesystem.AnalysisError, OSError)):
                directory.rename_exclusive("staging", "destination")
            self.assertTrue((self.root / "staging").is_dir())
            self.assertTrue((self.root / "destination").is_dir())
