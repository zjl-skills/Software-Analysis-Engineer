"""以命令行、文件和审计记录验证 V1 的可见行为。"""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SKILL = Path(__file__).resolve().parents[1] / "software-embedded-analysis"
CLI = SKILL / "scripts/analyze.py"


def pdf_sample():
    """生成一页文字及一页空白的最小 PDF。"""
    stream = b"BT /F1 12 Tf 10 40 Td (REQ-17) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 80] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 80] >>",
    ]
    data, offsets = bytearray(b"%PDF-1.4\n"), []
    for index, value in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode("ascii") + value + b"\nendobj\n")
    start = len(data)
    data.extend(f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        data.extend(f"{offset:010} 00000 n \n".encode("ascii"))
    data.extend(f"trailer\n<< /Size {len(offsets) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode("ascii"))
    return bytes(data)


class V1CLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "样例工程"
        self.root.mkdir()
        self.run_dir = self.base / "分析运行"
        self.write("src/main.c", "int main(void) {\n    return init();\n}\n")
        self.write("docs/requirements.md", "# 需求 R2\n启动时执行初始化。\n")
        self.write("hardware/board.ioc", "board")
        self.write("hardware/FreeRTOSConfig.h", "#define configUSE_PREEMPTION 1\n")
        self.write("Makefile", "all:\n")
        self.write("build/irrelevant.py", "ignored\n")

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value, encoding="utf-8", newline="\n")
        return path

    def payload(self, name, value):
        path = self.base / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def cli(self, *arguments, failure=None, no_site=False):
        flags = ["-B", "-X", "utf8"]
        if no_site:
            flags.append("-S")
        result = subprocess.run([sys.executable, *flags, str(CLI), *map(str, arguments)],
                                cwd=self.base, capture_output=True, encoding="utf-8", timeout=20)
        if failure is not None:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(failure, json.loads(result.stderr)["error"])
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def command(self, command, *args, **options):
        return self.cli(command, "--run", self.run_dir, *args, **options)

    def scan(self):
        return self.command("scan", "--root", self.root)

    def propose(self, **overrides):
        value = {"goal": "理解项目启动", "project_type": "general", "scope": ["src", "docs"],
                 "modes": ["read", "analyze"], "level": "L3", "deliverables": ["architecture"]}
        value.update(overrides)
        return self.command("propose", "--plan", self.payload("plan.json", value))

    def confirm(self, **overrides):
        pending = self.propose(**overrides)
        return self.command("confirm", "--decision", pending["id"])

    def read(self, path, **options):
        return self.command("read", path, **options)

    def finding(self, observation=None, kind="fact", quote="return init();"):
        evidence = [{"observation": observation, "locator": "line:2", "quote": quote}] if observation else []
        return {"kind": kind, "statement": "主入口调用初始化。",
                "confidence": "high" if kind in {"fact", "inference"} else "low",
                "confidence_reason": "读取入口函数。", "method": "核对调用语句。",
                "verification": "检查其他构建目标。", "evidence": evidence}

    def publish(self, findings, delivery="architecture", **options):
        value = {"reports": {delivery: {"findings": findings}}}
        return self.command("report", "--findings", self.payload("findings.json", value), **options)

    def fingerprints(self):
        return {path.relative_to(self.root): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.root.rglob("*") if path.is_file()}

    def test_full_readonly_lifecycle_and_metadata(self):
        before = self.fingerprints()
        scanned = self.scan()
        self.assertEqual(scanned["inventory"]["entry_candidates"], ["src/main.c"])
        self.assertEqual(scanned["inventory"]["build_files"], ["Makefile"])
        self.assertEqual(scanned["inventory"]["suggested_type"], "mixed")
        self.assertEqual(scanned["inventory"]["type_signals"]["mcu"], ["hardware/board.ioc"])
        self.assertNotIn("build/irrelevant.py", scanned["inventory"]["files"])
        self.assertEqual(len(scanned["deliverables"]), 10)
        self.read("src/main.c", failure="Decision Gate")
        pending = self.propose(project_type="rtos")
        self.assertEqual(pending["plan"]["project_type"], "rtos")
        self.command("confirm", "--decision", "D099", failure="不匹配")
        self.command("confirm", "--decision", pending["id"])
        self.read("Makefile", failure="范围")
        observation = self.read("src/main.c")
        requirements = self.read("docs/requirements.md")
        self.assertEqual(requirements["segments"][1]["locator"], "line:2")
        self.assertIn("初始化", requirements["segments"][1]["text"])
        result = self.publish([self.finding(observation["id"]), self.finding(kind="unknown")])
        report = Path(result["files"][0])
        content = report.read_text(encoding="utf-8")
        self.assertIn("软件架构文档", content)
        self.assertIn("未知信息", content)
        self.assertIn("src/main\\.c", content)
        self.assertIn(observation["sha256"], content)
        self.assertEqual([path.name for path in report.parent.iterdir()], ["report-architecture.md"])
        self.assertEqual(self.fingerprints(), before)
        audit = self.command("status", "--audit")
        self.assertEqual([e["sequence"] for e in audit], list(range(1, len(audit) + 1)))
        self.assertTrue(any(event["operation"] == "read" and event["status"] == "failed" for event in audit))
        self.assertEqual(audit[-1]["detail"]["verified_sources"], ["src/main.c"])

    def test_each_mode_level_and_combination(self):
        self.scan()
        for mode, level in zip(("read", "analyze", "trace", "review"), ("L1", "L2", "L3", "L4")):
            decision = self.confirm(modes=[mode], level=level)
            self.assertEqual(list(decision["plan"]["route"]["mode_actions"]), [mode])
            self.assertTrue(decision["plan"]["route"]["level_focus"])
        both = self.confirm(modes=["read", "trace", "review"], level="L5")
        self.assertEqual(len(both["plan"]["route"]["mode_actions"]), 3)
        self.assertIn("端到端", both["plan"]["route"]["level_focus"])

    def test_scope_and_output_protection(self):
        self.cli("scan", "--root", self.root, "--run", self.root / "results", failure="彼此独立")
        self.assertFalse((self.root / "results").exists())
        self.scan()
        self.confirm(scope=["."])
        self.read("../plan.json", failure="文件清单")
        self.read("src/../Makefile", failure="文件清单")
        self.read(str(self.root / "Makefile"), failure="文件清单")
        self.command("read", "src/main.c", "--start", 0, failure="读取区间")
        self.command("read", "src/main.c", "--end", 101, failure="读取区间")

    def test_hold_revision_rejection_and_evidence_isolation(self):
        self.scan()
        self.confirm()
        first = self.read("src/main.c")["id"]
        self.command("hold", "--reason", "资料版本有冲突")
        self.read("src/main.c", failure="Decision Gate")
        state = self.command("status")
        self.assertEqual(state["gate"]["hold_reason"], "资料版本有冲突")
        self.command("propose", "--plan", self.payload("plan.json", state["gate"]["decisions"][0]["plan"]),
                     failure="输入字段")
        saved = dict(state["gate"]["decisions"][0]["plan"])
        saved.pop("route")
        self.command("propose", "--plan", self.payload("plan.json", saved), failure="resolution")
        decision = self.propose(resolution="用户选择当前代码版本。")
        self.command("reject", "--decision", decision["id"])
        self.read("src/main.c", failure="Decision Gate")
        self.confirm(resolution="用户复核后选择当前代码版本。")
        self.publish([self.finding(first)], failure="较早的决策")
        self.publish([self.finding(self.read("src/main.c")["id"])])

    def test_invalid_proposals_and_duplicate_json_do_not_open_gate(self):
        self.scan()
        request = self.payload("invalid.json", {
            "goal": "读取启动路径", "project_type": "general", "scope": ["src"],
            "modes": ["read"], "level": "L0", "deliverables": ["architecture"],
        })
        self.command("propose", "--plan", request, failure="L1–L5")
        request.write_text('{"goal": "one", "goal": "two"}', encoding="utf-8")
        self.command("propose", "--plan", request, failure="字段重复")
        self.read("src/main.c", failure="Decision Gate")
        self.assertEqual(self.command("status")["gate"]["status"], "unconfirmed")

    def test_invalid_stale_sources_retry_and_nonoverwrite(self):
        self.scan()
        self.confirm()
        old = self.read("src/main.c")["id"]
        self.publish([self.finding()], failure="须引用")
        self.publish([self.finding(old, quote="forged line")], failure="摘录")
        self.publish([self.finding(old)], delivery="project-report", failure="清单")
        self.write("src/main.c", "int main(void) {\n    return init();\n}\n// revision\n")
        self.publish([self.finding(old)], failure="已有变化")
        latest = self.read("src/main.c")["id"]
        findings = [self.finding(latest), self.finding(latest, "inference"), self.finding(kind="hypothesis")]
        first = self.publish(findings)
        self.assertEqual(self.publish(findings), first)
        self.publish([self.finding(latest)], failure="已发布报告内容不同")
        final = Path(first["files"][0]).read_text(encoding="utf-8")
        self.assertIn("合理推断", final)
        self.assertIn("待验证假设", final)

    def test_user_selected_builtin_and_custom_deliverables(self):
        self.scan()
        self.confirm(deliverables=["project-report", "notes"], custom_deliverables={"notes": "测试笔记"})
        observation = self.read("src/main.c")["id"]
        findings = [self.finding(observation)]
        value = {"reports": {name: {"findings": findings} for name in ("project-report", "notes")}}
        result = self.command("report", "--findings", self.payload("findings.json", value))
        self.assertEqual({Path(name).name for name in result["files"]}, {"report-project-report.md", "report-notes.md"})
        self.assertIn("测试笔记", Path(result["files"][1]).read_text(encoding="utf-8"))

    def test_missing_dependency_legacy_files_and_text_decoding(self):
        self.write("docs/scan.png", b"image")
        self.write("docs/old.doc", b"legacy")
        self.write("docs/manual.pdf", pdf_sample())
        self.write("docs/gb.txt", "工程说明".encode("gb18030"))
        self.write("docs/wide.txt", "工程说明".encode("utf-16"))
        self.scan()
        self.confirm()
        self.read("docs/manual.pdf", no_site=True, failure="需要当前 Python 环境中的 pypdf")
        self.read("docs/scan.png", failure="OCR")
        self.read("docs/old.doc", failure="需先转换")
        self.read("docs/gb.txt", failure="无法解码")
        result = self.command("read", "docs/gb.txt", "--encoding", "gb18030")
        self.assertEqual(result["segments"][0]["text"], "工程说明")
        self.assertEqual(self.read("docs/wide.txt")["segments"][0]["text"], "工程说明")
        (self.root / "docs/gb.txt").unlink()
        self.read("docs/gb.txt", failure="gb.txt")

    def test_link_replacement_is_blocked(self):
        sys.path.insert(0, str(CLI.parent))
        self.addCleanup(sys.path.remove, str(CLI.parent))
        from analysis_engine.project import AnalysisError, is_link, read_source

        if os.name == "nt":
            # Windows 沙箱拒绝新建链接。用只读系统联接验证真实重解析点拦截。
            known = (Path.home() / "Application Data",
                     Path(os.environ.get("SystemDrive", "C:") + "/Documents and Settings"))
            junction = next((path for path in known if os.path.lexists(path) and is_link(path.lstat())), None)
            if junction is None:
                self.skipTest("本机没有可读的系统联接供验证")
            with self.assertRaisesRegex(AnalysisError, "链接或重解析点"):
                read_source(junction.parent, f"{junction.name}/never-opened.txt", 100)
            return

        target = self.base / "outside"
        target.mkdir()
        (target / "main.c").write_text("outside", encoding="utf-8")
        original = self.root / "src"
        probe = self.root / "probe"
        os.symlink(target, probe, target_is_directory=True)
        self.addCleanup(probe.unlink)
        scanned = self.scan()
        self.assertNotIn("probe/main.c", scanned["inventory"]["files"])
        self.assertIn("probe", " ".join(scanned["inventory"]["warnings"]))
        self.confirm()
        original.rename(self.root / "old-src")
        os.symlink(target, original, target_is_directory=True)
        self.addCleanup(original.unlink)
        self.read("src/main.c", failure="链接或重解析点")
        self.assertEqual((target / "main.c").read_text(encoding="utf-8"), "outside")

    def test_scan_and_read_recheck_reparse_path(self):
        sys.path.insert(0, str(CLI.parent))
        self.addCleanup(sys.path.remove, str(CLI.parent))
        from analysis_engine import project

        real_is_link = project.is_link
        source = self.root / "src"
        original = project.signature(source.lstat())

        def mark_directory(info):
            return project.signature(info) == original or real_is_link(info)

        # 跨平台模拟已有目录换为重解析点，分别检查扫描和读路径。
        with patch.object(project, "is_link", side_effect=mark_directory):
            scanned = project.inventory(self.root)
            self.assertNotIn("src/main.c", scanned["files"])
            self.assertIn("src", " ".join(scanned["warnings"]))
            with self.assertRaisesRegex(project.AnalysisError, "链接或重解析点"):
                project.read_source(self.root, "src/main.c", 100)

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "当前解释器缺少 pypdf")
    def test_pdf_text_blank_and_malformed(self):
        self.write("docs/spec.pdf", pdf_sample())
        self.write("docs/bad.pdf", b"invalid PDF")
        self.scan()
        self.confirm()
        text = self.command("read", "docs/spec.pdf", "--end", 1)
        self.assertTrue(text["has_more"])
        self.assertEqual(text["segments"][0], {"locator": "page:1", "text": "REQ-17"})
        empty = self.command("read", "docs/spec.pdf", "--start", 2, "--end", 2)
        self.assertIn("没有可引用文本", " ".join(empty["notes"]))
        self.read("docs/bad.pdf", failure="无法解析")

    @unittest.skipUnless(importlib.util.find_spec("docx"), "当前解释器缺少 python-docx")
    def test_docx_paragraph_and_table(self):
        import docx
        document = docx.Document()
        document.add_paragraph("需求版本 R2")
        document.add_table(1, 1).cell(0, 0).text = "接口超时"
        document.save(self.root / "docs/design.docx")
        self.scan()
        self.confirm()
        rows = self.read("docs/design.docx")["segments"]
        self.assertEqual(rows, [{"locator": "paragraph:1", "text": "需求版本 R2"},
                                {"locator": "table:1/row:1", "text": "接口超时"}])

    @unittest.skipUnless(importlib.util.find_spec("openpyxl"), "当前解释器缺少 openpyxl")
    def test_xlsx_sheets_and_formula(self):
        import openpyxl
        workbook = openpyxl.Workbook()
        workbook.active.title = "测试结果"
        workbook.active.append(["REQ-1", "=2+2"])
        workbook.create_sheet("第二表").append(["REQ-2"])
        workbook.save(self.root / "docs/test.xlsx")
        workbook.close()
        self.scan()
        self.confirm()
        result = self.read("docs/test.xlsx")
        self.assertEqual(result["segments"][0], {"locator": "sheet:测试结果/row:1", "text": "A=REQ-1 | B==2+2"})
        self.assertEqual(result["segments"][1]["locator"], "sheet:第二表/row:1")

    @unittest.skipUnless(importlib.util.find_spec("pptx"), "当前解释器缺少 python-pptx")
    def test_pptx_text_and_table(self):
        from pptx import Presentation
        from pptx.util import Inches
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1)).text = "系统架构"
        slide.shapes.add_table(1, 1, Inches(1), Inches(3), Inches(2), Inches(1)).table.cell(0, 0).text = "接口"
        presentation.save(self.root / "docs/architecture.pptx")
        self.scan()
        self.confirm()
        self.assertEqual(self.read("docs/architecture.pptx")["segments"],
                         [{"locator": "slide:1", "text": "系统架构\n接口"}])


if __name__ == "__main__":
    unittest.main()
