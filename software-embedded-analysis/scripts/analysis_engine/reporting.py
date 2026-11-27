"""证据质量校验与选定报告发布。"""

import os
import re
from pathlib import Path, PurePosixPath
from string import Template
from uuid import uuid4

from .documents import PARSERS, input_limit, text_segments
from .filesystem import AnalysisError, identity, is_link
from .project import CONFIG, MAX_DOCUMENT_BYTES, in_scope, read_source
from .session import check_fields, require_text


CATEGORIES = {"fact": "已确认事实", "inference": "合理推断", "hypothesis": "待验证假设", "unknown": "未知信息"}
CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}
TEMPLATES = Path(__file__).resolve().parents[2] / "assets/templates"


def markdown(value):
    special = set("\\`*_{}[]<>#+-.!|()&")
    return "".join("\\" + char if char in special else char for char in " ".join(value.splitlines()))


def quote_text(value):
    return "\n".join("    " + line for line in value.splitlines())


def expect_source(sources, path, digest, limit):
    source = sources.setdefault(path, {"digest": digest, "limit": limit, "text": {}})
    if source["digest"] != digest:
        raise AnalysisError(f"同一来源引用了不同版本，请重新读取：{path}")
    source["limit"] = max(source["limit"], limit)
    return source["text"]


def verify_sources(root, sources):
    for path, expected in sources.items():
        data, digest = read_source(root, path, expected["limit"])
        if digest != expected["digest"]:
            raise AnalysisError(f"来源已有变化，请重新读取再提交：{path}")
        for encoding, quotes in expected["text"].items():
            unresolved = set(quotes)
            for locator, line in text_segments(data, encoding):
                if locator in unresolved:
                    if not all(quote in line for quote in quotes[locator]):
                        raise AnalysisError(f"证据摘录与源文件不匹配：{path}/{locator}")
                    unresolved.remove(locator)
                    if not unresolved:
                        break
            if unresolved:
                raise AnalysisError(f"证据定位未在源文件中找到：{path}/{min(unresolved)}")


def validate_evidence(run, decision, reference, sources):
    check_fields(reference, ("observation", "locator", "quote"))
    observation_id = require_text(reference["observation"], "observation", 40)
    locator = require_text(reference["locator"], "locator", 400)
    quote = reference["quote"]
    require_text(quote, "quote", 1000)
    observation = run["observations"].get(observation_id)
    if not observation or observation["decision"] != decision["id"]:
        raise AnalysisError(f"证据不存在或属于较早的决策：{observation_id}")
    if not in_scope(observation["path"], decision["plan"]["scope"]):
        raise AnalysisError("引用证据超出已确认范围")
    if not any(segment["locator"] == locator and quote in segment["text"] for segment in observation["segments"]):
        raise AnalysisError(f"证据摘录与已实际读取的内容不匹配：{observation_id}/{locator}")

    path = observation["path"]
    text = expect_source(sources, path, observation["sha256"], input_limit(path))
    if PurePosixPath(path).suffix.casefold() not in PARSERS:
        text.setdefault(observation["encoding"], {}).setdefault(locator, set()).add(quote)
    result = {
        "path": path, "sha256": observation["sha256"], "locator": locator,
        "observation": observation_id, "quote": quote,
    }
    if "origin" in observation:
        origin = observation["origin"]
        expect_source(sources, origin["path"], origin["sha256"], MAX_DOCUMENT_BYTES)
        result["origin"] = origin
    return result


def validate_finding(run, decision, finding, sources):
    required = ("kind", "statement", "confidence", "confidence_reason", "method", "verification", "evidence")
    check_fields(finding, required)
    kind = require_text(finding["kind"], "kind", 20)
    confidence = require_text(finding["confidence"], "confidence", 20)
    if kind not in CATEGORIES or confidence not in CONFIDENCE:
        raise AnalysisError("结论类别或置信度无效")
    refs = finding["evidence"]
    if not isinstance(refs, list) or len(refs) > 20:
        raise AnalysisError("evidence 须为至多二十项的列表")
    if kind in {"fact", "inference"} and not refs:
        raise AnalysisError("事实和推断须引用实际读取的证据")
    if kind in {"hypothesis", "unknown"} and confidence == "high":
        raise AnalysisError("假设和未知项须使用中或低置信度")
    fields = {key: require_text(finding[key], key, 2000)
              for key in ("statement", "confidence_reason", "method", "verification")}
    return {"kind": kind, "confidence": confidence, **fields,
            "evidence": [validate_evidence(run, decision, ref, sources) for ref in refs]}


def validate_reports(run, root, decision, payload):
    check_fields(payload, ("reports",))
    reports = payload["reports"]
    expected = decision["plan"]["deliverables"]
    if not isinstance(reports, dict) or reports.keys() != set(expected):
        raise AnalysisError("报告输入须与已确认的交付物清单完全一致")
    sources = {}
    result = {}
    for key in expected:
        report = reports[key]
        check_fields(report, ("findings",), ("limits",))
        findings = report["findings"]
        if not isinstance(findings, list) or not 1 <= len(findings) <= 100:
            raise AnalysisError("每份报告须包含 1–100 条结论或待验证事项")
        limits = report.get("limits", [])
        if not isinstance(limits, list) or len(limits) > 32:
            raise AnalysisError("limits 须为至多三十二项的列表")
        result[key] = {
            "findings": [validate_finding(run, decision, item, sources) for item in findings],
            "limits": [require_text(item, "limits", 1000) for item in limits],
        }
    verify_sources(root, sources)
    return result


def render_finding(index, finding):
    evidence = []
    for item in finding["evidence"]:
        origin = item.get("origin")
        provenance = (
            f"\n\nOCR 原件 {markdown(origin['path'])} · 物理页 {origin['page']}（调用方映射）"
            f" · SHA-256 `{origin['sha256']}`" if origin else ""
        )
        evidence.append(
            f"证据 {markdown(item['path'])} · {markdown(item['locator'])} · "
            f"{item['observation']} · SHA-256 `{item['sha256']}`{provenance}\n\n"
            f"{quote_text(item['quote'])}"
        )
    return (
        f"### {index}. {CATEGORIES[finding['kind']]}\n\n"
        f"{markdown(finding['statement'])}\n\n"
        f"- 置信度 {CONFIDENCE[finding['confidence']]}。{markdown(finding['confidence_reason'])}\n"
        f"- 方法。{markdown(finding['method'])}\n"
        f"- 验证方式。{markdown(finding['verification'])}\n\n"
        + "\n\n".join(evidence)
    ).rstrip()


def render_reports(run, decision, reports):
    plan = decision["plan"]
    titles = CONFIG["deliverables"] | plan["custom_deliverables"]
    content = {}
    for key, report in reports.items():
        template = TEMPLATES / ("architecture.md" if key == "architecture" else "report.md")
        limits = run["inventory"]["warnings"] + report["limits"]
        content[f"report-{key}.md"] = Template(template.read_text(encoding="utf-8")).substitute(
            title=markdown(titles[key]),
            profile="\n".join((f"- 工程 {markdown(Path(run['root']).name)}",
                               f"- 目标 {markdown(plan['goal'])}",
                               f"- 决策 {decision['id']}",
                               f"- 范围 {', '.join(map(markdown, plan['scope']))}",
                               f"- 工程类型 {plan['project_type']}",
                               f"- 模式 {', '.join(plan['modes'])}，级别 {plan['level']}")),
            findings="\n\n".join(render_finding(i, item) for i, item in enumerate(report["findings"], 1)),
            limits="\n".join(f"- {markdown(item)}" for item in limits) or "未提交额外限制。",
        )
    return content


def verify_publication(folder, destination, content):
    with folder.child(destination) as published:
        with published.entries() as entries:
            names = set(content)
            for entry in entries:
                if entry.name not in names:
                    raise AnalysisError("已发布报告与本次交付物不一致。请确认新决策后生成新版本")
                names.remove(entry.name)
        if names:
            raise AnalysisError("已发布报告与本次交付物不一致。请确认新决策后生成新版本")
        for name, expected in content.items():
            try:
                actual, _ = published.read(name, len(expected))
            except (AnalysisError, OSError) as exc:
                raise AnalysisError(f"已发布报告内容不同或不可安全读取：{name}。{exc}") from exc
            if actual != expected:
                raise AnalysisError("已发布报告内容不同。请确认新决策后生成新版本")


def discard_staging(folder, name, expected, files):
    current = folder.stat_if_present(name)
    if current is None or is_link(current) or identity(current) != expected:
        return
    with folder.child(name) as directory:
        if directory.identity != expected:
            return
        for path in files:
            if directory.stat_if_present(path) is not None:
                directory.unlink(path)
    folder.rmdir(name)


def publish_reports(folder, decision_id, reports):
    if not re.fullmatch(r"D[0-9]{3,}", decision_id):
        raise AnalysisError("报告决策编号无效")
    if any(not re.fullmatch(r"report-[a-z][a-z0-9-]{0,47}\.md", name) for name in reports):
        raise AnalysisError("报告文件名无效")
    content = {name: text.encode("utf-8") for name, text in reports.items()}
    destination = f"reports-{decision_id}"
    if folder.stat_if_present(destination) is not None:
        verify_publication(folder, destination, content)
        return folder.path / destination

    staging = f".reports-{uuid4().hex}"
    folder.mkdir(staging)
    expected = identity(folder.stat(staging))
    try:
        with folder.child(staging) as directory:
            if directory.identity != expected:
                raise AnalysisError("暂存报告目录发生变化")
            for name, data in content.items():
                with directory.create(name) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            directory.sync()
            directory.verify_binding()
        if identity(folder.stat(staging)) != expected:
            raise AnalysisError("暂存报告目录发生变化")
        folder.rename_exclusive(staging, destination)
        folder.sync()
    except (AnalysisError, OSError):
        discard_staging(folder, staging, expected, content)
        raise
    return folder.path / destination
