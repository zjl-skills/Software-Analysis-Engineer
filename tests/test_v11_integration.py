"""V1.1 命令、历史记录、文档与工程扫描集成测试。"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v1 import CLI, CLIHarness, pdf_sample


FIXTURE = Path(__file__).parent / "fixtures/v1"


class V11CLI(CLIHarness, unittest.TestCase):
    def legacy_run(self):
        root = self.base / "legacy-project"
        source = root / "src" / "main.c"
        source.parent.mkdir(parents=True)
        source.write_bytes((self.root / "src/main.c").read_bytes())
        self.run_dir = self.base / "legacy-run"
        report_dir = self.run_dir / "reports-D001"
        report_dir.mkdir(parents=True)
        expected = (FIXTURE / "report-architecture.md").read_text(encoding="utf-8").encode("utf-8")
        report = report_dir / "report-architecture.md"
        report.write_bytes(expected)
        value = json.loads((FIXTURE / "run.json").read_text(encoding="utf-8")
                           .replace("__FIXTURE__", self.base.resolve().as_posix()))
        value["root"] = str(root.resolve())
        self.store_run(value)
        return root, report, expected

    def store_run(self, value):
        path = self.run_dir / "run.json"
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def state(self):
        return json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))

    def test_v1_history_and_report_bytes_remain_usable(self):
        root, report, expected = self.legacy_run()
        self.assertNotIn("integrity", self.state())
        status = self.command("status")
        self.assertEqual(status["schema_version"], "1.0")
        self.assertEqual(status["observation_count"], 1)
        self.assertEqual(status["gate"]["status"], "confirmed")
        result = self.publish([self.finding("E000001")])
        self.assertEqual(Path(result["files"][0]), report.resolve())
        self.assertEqual(report.read_bytes(), expected)
        self.assertEqual(self.read("src/main.c")["id"], "E000002")
        self.assertIn("integrity", self.state())
        root.rename(self.base / "relocated-project")
        self.assertEqual(self.command("status")["observation_count"], 2)

    def test_legacy_plain_text_excerpt_is_checked_against_source(self):
        _, report, expected = self.legacy_run()
        value = self.state()
        segment = value["observations"]["E000001"]["segments"][1]
        quote = "伪造的旧摘录"
        value["observation_chars"] += len(quote) - len(segment["text"])
        segment["text"] = quote
        self.store_run(value)
        self.publish([self.finding("E000001", quote=quote)], failure="证据摘录与源文件不匹配")
        self.assertEqual(report.read_bytes(), expected)

    def test_corrupt_states_and_nonfinite_input_fail_without_mutating(self):
        self.scan()
        value = self.state()
        value["observation_chars"] = 9999
        path = self.store_run(value)
        damaged = path.read_bytes()
        self.command("status", failure="integrity")
        self.command("confirm", "--decision", "D001", failure="integrity")
        self.assertEqual(path.read_bytes(), damaged)
        self.assertFalse((self.run_dir / ".run.lock").exists())
        value.pop("integrity")
        value["gate"].pop("decisions")
        self.store_run(value)
        self.command("status", failure="运行记录校验失败")
        invalid = self.base / "invalid.json"
        invalid.write_text('{"goal": 1e999}', encoding="utf-8")
        self.legacy_run()
        self.command("propose", "--plan", invalid, failure="JSON 数值超出有限范围")
        self.assertEqual(self.command("status")["gate"]["status"], "confirmed")

    def test_replaced_root_preserves_history_but_refuses_new_reads(self):
        self.scan()
        self.confirm()
        self.root.rename(self.base / "old-source")
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.write("src/main.c", "changed project\n")
        self.read("src/main.c", failure="原工程根目录已被替换")
        self.assertEqual(self.command("status")["gate"]["status"], "confirmed")

    def test_interrupted_report_recovers_after_owning_process_exits(self):
        self.scan()
        self.confirm()
        observation = self.read("src/main.c")
        report_payload = self.payload("findings.json", {"reports": {"architecture": {
            "findings": [self.finding(observation["id"])],
        }}})
        code = r"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import analyze
ready, release = map(Path, sys.argv[2:4])
save = analyze.save_run
def interrupt(*args):
    if args[1]["audit"][-1]["status"] == "completed":
        ready.touch()
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and not release.exists():
            time.sleep(0.02)
        os._exit(88)
    return save(*args)
analyze.save_run = interrupt
sys.argv = [sys.argv[0], *sys.argv[4:]]
sys.exit(analyze.main())
"""
        ready = self.base / "ready"
        release = self.base / "release"
        args = ["report", "--run", str(self.run_dir), "--findings", str(report_payload)]
        worker = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", code, str(CLI.parent),
                                   str(ready), str(release), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  encoding="utf-8")
        deadline = time.monotonic() + 18
        try:
            while not ready.exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "子进程尚未发布报告")
            self.cli(*args, failure="存在写锁")
        finally:
            release.touch()
            try:
                _, stderr = worker.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                _, stderr = worker.communicate()
        self.assertEqual(worker.returncode, 88, stderr)
        before = self.command("status", "--audit")
        self.assertEqual(before[-1]["status"], "started")
        published = self.run_dir / "reports-D001" / "report-architecture.md"
        original = published.read_bytes()
        (self.run_dir / ".run.lock").unlink()
        self.cli(*args)
        self.assertEqual(published.read_bytes(), original)
        after = self.command("status", "--audit")
        self.assertEqual(after[-3]["status"], "interrupted")
        self.assertEqual(after[-3]["detail"]["attempt"], before[-1]["sequence"])
        self.assertEqual(after[-1]["status"], "completed")

    def test_documented_ocr_origin_and_revalidation(self):
        self.write("docs/ocr.txt", "扫描页的电源说明\n")
        self.write("docs/manual.pdf", pdf_sample())
        self.scan()
        self.confirm(scope=["docs/ocr.txt"])
        self.command("read", "docs/ocr.txt", "--ocr-source", "docs/manual.pdf", "--ocr-page", 1, failure="范围")
        self.confirm(scope=["docs"])
        self.command("read", "docs/ocr.txt", "--ocr-page", 1, failure="须同时提供")
        observed = self.command("read", "docs/ocr.txt", "--ocr-source", "docs/manual.pdf", "--ocr-page", 1)
        self.assertEqual(observed["origin"]["path"], "docs/manual.pdf")
        finding = self.finding(observed["id"], quote="电源说明")
        finding["evidence"][0]["locator"] = "line:1"
        report = self.publish([finding])
        content = Path(report["files"][0]).read_text(encoding="utf-8")
        self.assertIn("物理页 1（调用方映射）", content)
        self.assertIn(observed["origin"]["sha256"], content)
        self.assertEqual(report["verified_sources"], ["docs/manual.pdf", "docs/ocr.txt"])
        self.write("docs/manual.pdf", pdf_sample() + b"\n% changed")
        self.publish([finding], failure="来源已有变化")

    def test_scanning_budget_prioritizes_shallow_project_files(self):
        self.root = self.base / "large-project"
        self.write(".git/hidden.c", "excluded")
        self.write("a-deep/files/001.c", "deep")
        self.write("b-core/main.cxx", "entry")
        self.write("b-core/CMakePresets.json", "{}")
        for number in range(100):
            self.write(f"a-deep/files/entry-{number}.c", "deep")
        scanned = self.command("scan", "--root", self.root, "--max-entries", 12)["inventory"]
        self.assertEqual(scanned["scan_stats"], {"examined": 12, "limit": 12, "truncated": True})
        self.assertEqual(scanned["build_files"], ["b-core/CMakePresets.json"])
        self.assertEqual(scanned["entry_candidates"], ["b-core/main.cxx"])
        self.assertNotIn(".git/hidden.c", scanned["files"])
        self.assertIn("范围可能不完整", " ".join(scanned["warnings"]))

    @unittest.skipUnless(importlib.util.find_spec("docx"), "当前解释器缺少 python-docx")
    def test_word_keeps_interleaving_and_locates_header_footer(self):
        import docx
        document = docx.Document()
        document.sections[0].header.paragraphs[0].text = "表头"
        document.sections[0].footer.paragraphs[0].text = "责任部门"
        document.add_paragraph("表前段落")
        document.add_table(1, 1).cell(0, 0).text = "REQ-11"
        document.add_paragraph("表后段落")
        document.save(self.root / "docs/ordered.docx")
        self.scan()
        self.confirm()
        segments = self.read("docs/ordered.docx")["segments"]
        self.assertEqual([item["locator"] for item in segments], [
            "paragraph:1", "table:1/row:1", "paragraph:2",
            "section:1/header:default/paragraph:1", "section:1/footer:default/paragraph:1",
        ])
        self.assertEqual([item["text"] for item in segments], ["表前段落", "REQ-11", "表后段落", "表头", "责任部门"])

    @unittest.skipUnless(importlib.util.find_spec("pptx"), "当前解释器缺少 python-pptx")
    def test_pptx_groups_and_notes_keep_slide_positions(self):
        from pptx import Presentation
        from pptx.util import Inches
        presentation = Presentation()
        first = presentation.slides.add_slide(presentation.slide_layouts[6])
        second = presentation.slides.add_slide(presentation.slide_layouts[6])
        group = first.shapes.add_group_shape()
        nested = group.shapes.add_group_shape()
        nested.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1)).text = "组内接口"
        second.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1)).text = "第二张"
        first.notes_slide.notes_text_frame.text = "说明"
        presentation.save(self.root / "docs/group.pptx")
        self.scan()
        self.confirm()
        segments = self.read("docs/group.pptx")["segments"]
        self.assertEqual(segments, [{"locator": "slide:1", "text": "组内接口"},
                                    {"locator": "slide:2", "text": "第二张"},
                                    {"locator": "slide:1/notes", "text": "说明"}])


class ParserAndProjectTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(CLI.parent))
        self.addCleanup(sys.path.remove, str(CLI.parent))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "当前解释器缺少 pypdf")
    def test_pdf_skips_unrequested_pages_and_bounds_decoded_content(self):
        from pypdf import PageObject
        from analysis_engine import documents
        (self.root / "manual.pdf").write_bytes(pdf_sample())
        extract = PageObject.extract_text
        extracted = []

        def record(page):
            extracted.append(page)
            return extract(page)

        with (patch.object(documents, "MAX_PDF_PAGE_BYTES", 20),
              patch.object(PageObject, "extract_text", record)):
            first = documents.read_window(self.root, "manual.pdf", 1, 1)
            second = documents.read_window(self.root, "manual.pdf", 2, 2)
        self.assertTrue(first["has_more"])
        self.assertIn("超过单页", " ".join(first["notes"]))
        self.assertEqual(second["segments"], [{"locator": "page:2", "text": ""}])
        self.assertNotIn("超过单页", " ".join(second["notes"]))
        self.assertEqual(len(extracted), 1)

    def test_large_office_archive_is_checked_before_parser_runs(self):
        import zipfile
        from analysis_engine import documents
        with zipfile.ZipFile(self.root / "medium.docx", "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", "x" * 500)
        with (patch.object(documents, "MAX_OFFICE_EXPANDED", 128),
              patch.object(documents.importlib.util, "find_spec", return_value=object())):
            with self.assertRaisesRegex(documents.AnalysisError, "Office 容器超过展开"):
                documents.read_window(self.root, "medium.docx", 1, 1)

    @unittest.skipUnless(os.name == "nt", "Windows MIME 注册表回退用例")
    def test_excel_mime_registry_denial_uses_built_in_types(self):
        import mimetypes
        from analysis_engine import documents
        notes = []
        with (patch.object(mimetypes, "inited", False),
              patch.object(mimetypes.MimeTypes, "read_windows_registry", side_effect=PermissionError) as registry):
            documents.prepare_excel_mime_types(notes)
            registry.assert_called_once()
            self.assertIsNotNone(mimetypes.MimeTypes().guess_type("document.xml")[0])
        self.assertIn("内置 MIME 类型", " ".join(notes))

    def test_platform_candidate_rules_on_real_project_layouts(self):
        from analysis_engine import project
        projects = {
            "cortex": ("mcu", ["boot/startup_cortex.s", "link/memory.sct", "keil/board.uvprojx"]),
            "zephyr": ("rtos", ["prj.conf", "west.yml", "boards/test.dts", "Kconfig", "src/main.c"]),
            "linux": ("embedded-linux", ["arch/arm64/boot/dts/a.dts", "include/linux/kernel.h", "init/main.c", "Kbuild"]),
            "boot": ("bootloader", ["U-Boot/Makefile", "U-Boot/loader.c", "u-boot.lds"]),
        }
        for label, (expected, files) in projects.items():
            with self.subTest(project=label):
                root = self.root / label
                for name in files:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                scanned = project.inventory(root)
                self.assertEqual(scanned["suggested_type"], expected)
                self.assertTrue(scanned["type_signals"][expected])
                self.assertTrue(scanned["build_files"])
                if label == "cortex":
                    self.assertEqual(scanned["startup_candidates"], ["boot/startup_cortex.s"])
                    self.assertEqual(scanned["linker_scripts"], ["link/memory.sct"])
                    self.assertIn("boot/startup_cortex.s", scanned["entry_candidates"])
        with patch.object(project, "MAX_INDEX_BYTES", 12):
            bounded = project.inventory(self.root / "zephyr")
        indexed = bounded["files"] + bounded["directories"]
        self.assertLessEqual(sum(len(path.encode("utf-8")) for path in indexed), 12)
        self.assertTrue(bounded["scan_stats"]["truncated"])
