"""使用真实 Windows 路径、文件和目录句柄验证 V1.1.1。"""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v1 import CLI


@unittest.skipUnless(os.name == "nt", "Windows 原生文件系统用例")
class WindowsFileTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(CLI.parent))
        self.addCleanup(sys.path.remove, str(CLI.parent))
        from analysis_engine import _winfile, filesystem, project

        self.win = _winfile
        self.fs = filesystem
        self.read_source = project.read_source
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "Long project directory"
        self.root.mkdir()
        self.source = self.root / "source document.txt"
        self.source.write_bytes(b"source")

    def short_path(self, path):
        function = self.win.kernel.GetShortPathNameW
        function.argtypes = [self.win.wintypes.LPCWSTR, self.win.wintypes.LPWSTR, self.win.wintypes.DWORD]
        function.restype = self.win.wintypes.DWORD
        return Path(self.win.query_path(function, str(path)))

    def test_reads_genuine_short_alias(self):
        alias = self.short_path(self.source)
        if self.win.path_key(alias) == self.win.path_key(self.source):
            alias_root = self.short_path(self.root)
            alias = alias_root / self.source.name
        self.assertNotEqual(self.win.path_key(alias), self.win.path_key(self.source))
        self.assertTrue(alias.samefile(self.source))
        self.assertEqual(self.read_source(alias.parent, alias.name, 32)[0], b"source")
        handle, _ = self.win.open_handle(alias, directory=False)
        try:
            self.assertEqual(self.win.path_key(self.win.final_path(handle)), self.win.path_key(self.source))
        finally:
            self.win.close_handle(handle)

    def test_reads_extended_path_beyond_max_path(self):
        directory = Path(self.win.extended_path(self.root))
        while len(str(directory / self.source.name)) < 290:
            directory /= "long child directory " + "x" * 38
            directory.mkdir()
            self.addCleanup(directory.rmdir)
        leaf = directory / self.source.name
        leaf.write_bytes(b"long path")
        self.addCleanup(leaf.unlink)
        self.assertGreater(len(str(leaf)) - 4, 260)
        self.assertEqual(self.read_source(directory, leaf.name, 32)[0], b"long path")

    def test_reads_case_alias_and_read_only_file(self):
        self.source.chmod(stat.S_IREAD)
        self.addCleanup(self.source.chmod, stat.S_IWRITE)
        alias = self.root.with_name(self.root.name.swapcase()) / self.source.name.swapcase()
        self.assertTrue(alias.samefile(self.source))
        self.assertEqual(self.read_source(alias.parent, alias.name, 32)[0], b"source")

    def test_unc_spellings_and_loopback_read(self):
        self.assertEqual(self.win.extended_path(r"\\localhost\Example\project"), r"\\?\UNC\localhost\Example\project")
        self.assertEqual(self.win.path_key(r"\\?\unc\LOCALHOST\example\project"),
                         self.win.path_key(r"\\localhost\Example\project"))
        unc = os.environ.get("SOFTWARE_ANALYSIS_TEST_UNC_ROOT")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            self.assertTrue(unc, "Windows CI 必须提供真实的环回 SMB 共享")
        if unc:
            path = Path(unc)
            self.assertEqual(self.read_source(path, "source.txt", 32)[0], b"unc fixture")
            self.assertEqual(self.read_source(Path(self.win.extended_path(path)), "source.txt", 32)[0], b"unc fixture")
            print("Windows UNC loopback: standard and extended reads passed", flush=True)

    def test_directory_replaced_between_stat_and_open_is_refused(self):
        child = self.root / "child"
        child.mkdir()
        replacement = self.root / "replacement"
        replacement.mkdir()
        (child / self.source.name).write_bytes(b"original")
        (replacement / self.source.name).write_bytes(b"replacement")
        open_handle = self.win.open_handle

        def switch_then_open(path, directory):
            if path == child and directory:
                child.rename(self.root / "previous")
                replacement.rename(child)
            return open_handle(path, directory)

        with patch.object(self.win, "open_handle", switch_then_open):
            with self.assertRaisesRegex(self.fs.AnalysisError, "目录在操作期间发生变化"):
                self.read_source(self.root, f"child/{self.source.name}", 32)
        self.assertEqual((child / self.source.name).read_bytes(), b"replacement")

    def test_wrong_directory_handle_cannot_pass_an_unchanged_path_stat(self):
        other = self.base / "outside"
        other.mkdir()
        open_handle = self.win.open_handle

        def open_other(path, directory):
            return open_handle(other if path == self.root and directory else path, directory)

        with patch.object(self.win, "open_handle", open_other):
            with self.assertRaisesRegex(self.fs.AnalysisError, "目录在操作期间发生变化"):
                with self.fs.open_directory(self.root):
                    self.fail("目录句柄必须属于原先检查的对象")

    def test_wrong_regular_file_handle_cannot_pass_an_unchanged_path_stat(self):
        other = self.base / "other.txt"
        other.write_bytes(b"change")
        original = self.source.stat()
        os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
        with self.fs.open_directory(self.root) as directory:
            def open_other(_):
                handle, _ = self.win.open_handle(other, directory=False)
                return self.win.as_read_descriptor(handle)

            with patch.object(directory, "_open_read", open_other):
                with self.assertRaisesRegex(self.fs.AnalysisError, "读取期间资料发生变化"):
                    directory.read(self.source.name, 32)
        self.assertEqual(self.source.read_bytes(), b"source")

    def test_reparse_point_installed_after_file_stat_is_not_followed(self):
        target = self.base / "target"
        target.mkdir()
        junction = self.root / "fixture-link"
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:ANALYSIS_TEST_LINK -Target $env:ANALYSIS_TEST_TARGET -ErrorAction Stop"],
            env={**os.environ, "ANALYSIS_TEST_LINK": str(junction), "ANALYSIS_TEST_TARGET": str(target)},
            capture_output=True, timeout=20,
        )
        if process.returncode:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail(process.stderr.decode(errors="replace"))
            # 受限本机使用现有系统联接验证原生打开；CI 必须运行实际替换。
            system = Path(os.environ.get("SystemDrive", "C:") + "/Documents and Settings")
            self.assertTrue(self.fs.is_link(system.lstat()))
            with self.assertRaisesRegex(self.fs.AnalysisError, "链接或重解析点"):
                with self.fs.directory_handle(system):
                    self.fail("禁止跟随系统联接")
            print("Windows reparse point: existing system junction verified", flush=True)
            return
        def remove_fixture_junction(path):
            if os.path.lexists(path) and self.fs.is_link(path.lstat()):
                path.rmdir()

        self.addCleanup(remove_fixture_junction, junction)
        self.addCleanup(remove_fixture_junction, self.source)
        with self.fs.open_directory(self.root) as directory:
            open_read = directory._open_read

            def replace_with_junction(name):
                self.source.rename(self.root / "previous.txt")
                junction.rename(self.source)
                return open_read(name)

            with patch.object(directory, "_open_read", replace_with_junction):
                with self.assertRaisesRegex(self.fs.AnalysisError, "链接或重解析点"):
                    directory.read(self.source.name, 32)
        self.assertTrue(target.is_dir())
        print("Windows reparse point: real junction replacement rejected", flush=True)

    def test_validation_permission_error_does_not_enable_traverse_fallback(self):
        verify = self.win.verify_final_path

        def deny_verification(handle, name, path):
            if path == self.base:
                raise PermissionError("模拟校验阶段的拒绝访问")
            return verify(handle, name, path)

        with patch.object(self.win, "verify_final_path", deny_verification):
            with self.assertRaisesRegex(OSError, "无法核验已打开的文件或目录"):
                self.read_source(self.root, self.source.name, 32)
