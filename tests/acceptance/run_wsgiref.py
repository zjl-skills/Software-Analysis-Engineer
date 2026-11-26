"""使用本机 Python 标准库的独立工程验收 V1。"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "software-embedded-analysis"


def fingerprints(source):
    return {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source.rglob("*") if path.is_file()}


def reference(observation, quote):
    for segment in observation["segments"]:
        if quote in segment["text"]:
            return {"observation": observation["id"], "locator": segment["locator"], "quote": quote}
    raise AssertionError(f"当前 wsgiref 版本未找到预期证据：{quote}")


def finding(kind, statement, reason, method, verification, *evidence):
    return {"kind": kind, "statement": statement,
            "confidence": {"fact": "high", "inference": "medium", "unknown": "low"}[kind],
            "confidence_reason": reason, "method": method, "verification": verification, "evidence": list(evidence)}


def exercise(source, base):
    cli = base / SKILL.name / "scripts/analyze.py"
    shutil.copytree(SKILL, cli.parents[1], ignore=shutil.ignore_patterns("__pycache__"))
    run = base / "run"

    def command(action, *arguments):
        result = subprocess.run([sys.executable, "-B", str(cli), action, "--run", str(run), *map(str, arguments)],
                                cwd=base, capture_output=True, encoding="utf-8", timeout=30)
        if result.returncode:
            raise RuntimeError(f"{action} 失败：{result.stderr}")
        return json.loads(result.stdout)

    def write_payload(name, value):
        path = base / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    before = fingerprints(source)
    scanned = command("scan", "--root", source)["inventory"]
    assert scanned["suggested_type"] == "general"
    assert set(scanned["files"]) >= {"__init__.py", "simple_server.py", "handlers.py", "validate.py"}
    plan = write_payload("plan.json", {
        "goal": "理解参考服务器如何将 HTTP 请求交给 WSGI 应用",
        "scope": ["__init__.py", "simple_server.py", "handlers.py"],
        "project_type": "general", "modes": ["read", "analyze", "trace"],
        "level": "L3", "deliverables": ["architecture"],
    })
    decision = command("propose", "--plan", plan)
    # 测试驱动提交本场景的模拟用户决策。CLI 调用和工程读取实际执行。
    command("confirm", "--decision", decision["id"])
    overview = command("read", "__init__.py")
    server = command("read", "simple_server.py", "--start", 105, "--end", 200)
    handler = command("read", "handlers.py", "--start", 115, "--end", 204)

    findings = [
        finding("fact", "包说明将服务器、网关处理和协议校验列为不同职责。",
                "模块说明分别列出 handlers、simple_server 和 validate。",
                "读取包级说明并对照扫描清单。",
                "进一步审阅 validate 模块可以核实其检查范围。",
                reference(overview, "base classes for server/gateway implementations"),
                reference(overview, "validation wrapper that sits between an app and a server")),
        finding("fact", "make_server 保存传入的应用，默认请求处理路径在请求解析成功后调用该应用的处理器。",
                "入口保存应用，handle 先判断解析结果，再将应用传给 ServerHandler.run。",
                "沿工厂函数和请求处理入口追踪。",
                "检查自定义 server_class 或 handler_class 及请求解析失败时的提前返回。",
                reference(server, "server.set_app(app)"),
                reference(server, "if not self.parse_request():"),
                reference(server, "handler.run(self.server.get_app())")),
        finding("inference", "默认路径中 HTTP 请求解析和 WSGI 应用调用构成两个可独立检查的边界。",
                "请求模块构造环境并调用处理器，处理器向应用传入环境与 start_response。",
                "交叉阅读请求模块与通用处理器，比较默认路径和失败分支。",
                "若替换处理器类，需重新核对环境构造和响应收尾。",
                reference(server, "self.get_stderr(), self.get_environ()"),
                reference(handler, "application(self.environ, self.start_response)"),
                reference(handler, "self.finish_response()")),
        finding("unknown", "本次资料无法确定部署环境的吞吐、并发上限和客户端可见延迟。",
                "本次范围仅包含包说明和默认请求实现。",
                "复核本次静态证据覆盖。",
                "需要目标部署配置和经授权的基准测试才能判断。"),
    ]
    payload = write_payload("findings.json", {"reports": {"architecture": {
        "findings": findings,
        "limits": [f"来源为本机 Python {sys.version.split()[0]} 随附的 wsgiref。",
                   "验收通过静态读取完成，覆盖参考服务器默认入口和通用处理器。"],
    }}})
    published = command("report", "--findings", payload)
    assert len(published["files"]) == 1
    report = Path(published["files"][0])
    assert report.name == "report-architecture.md" and list(report.parent.iterdir()) == [report]
    audit = command("status", "--audit")
    assert audit[-1]["operation"] == "report" and audit[-1]["status"] == "completed"
    assert before == fingerprints(source)

    content = report.read_text(encoding="utf-8")
    observations = {item["id"]: item for item in (overview, server, handler)}
    citations = sum((item["evidence"] for item in findings), [])
    for item in citations:
        observation = observations[item["observation"]]
        line = int(item["locator"].removeprefix("line:"))
        original = (source / observation["path"]).read_text(encoding="utf-8").splitlines()[line - 1]
        assert item["quote"] in original and item["quote"] in content
        assert before[observation["path"]] == observation["sha256"] and observation["sha256"] in content
    return report.read_bytes(), {
        "source": str(source), "python": sys.version.split()[0], "inventory_files": len(scanned["files"]),
        "fingerprints_verified": len(before), "verified_citations": len(citations),
        "report": report.name, "audit_events": len(audit), "source_unchanged": True,
    }


def main():
    parser = argparse.ArgumentParser(description="独立运行 wsgiref 工程 V1 验收")
    parser.add_argument("--save-report", type=Path)
    args = parser.parse_args()
    source = Path(sysconfig.get_path("stdlib")) / "wsgiref"
    with tempfile.TemporaryDirectory() as folder:
        content, receipt = exercise(source, Path(folder))
    if args.save_report:
        with args.save_report.open("xb") as stream:
            stream.write(content)
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
