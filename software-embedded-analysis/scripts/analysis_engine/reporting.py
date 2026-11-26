"""证据质量校验与选定报告发布。"""

import tempfile
from pathlib import Path
from string import Template

from .documents import input_limit
from .project import AnalysisError, CONFIG, in_scope, is_link, read_source
from .session import check_fields, require_text


CATEGORIES = {"fact": "已确认事实", "inference": "合理推断", "hypothesis": "待验证假设", "unknown": "未知信息"}
CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}
TEMPLATES = Path(__file__).resolve().parents[2] / "assets/templates"


def markdown(value):
    special = set("\\`*_{}[]<>#+-.!|()&")
    return "".join("\\" + char if char in special else char for char in " ".join(value.splitlines()))


def quote_text(value):
    return "\n".join("    " + line for line in value.splitlines())


def validate_evidence(run, root, decision, reference, digests):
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
    if path not in digests:
        _, digests[path] = read_source(root, path, input_limit(path))
    if observation["sha256"] != digests[path]:
        raise AnalysisError(f"来源已有变化，请重新读取再提交：{path}")
    return {
        "path": path, "sha256": observation["sha256"], "locator": locator,
        "observation": observation_id, "quote": quote,
    }


def validate_finding(run, root, decision, finding, digests):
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
            "evidence": [validate_evidence(run, root, decision, ref, digests) for ref in refs]}


def validate_reports(run, root, decision, payload):
    check_fields(payload, ("reports",))
    reports = payload["reports"]
    expected = decision["plan"]["deliverables"]
    if not isinstance(reports, dict) or reports.keys() != set(expected):
        raise AnalysisError("报告输入须与已确认的交付物清单完全一致")
    digests = {}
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
            "findings": [validate_finding(run, root, decision, item, digests) for item in findings],
            "limits": [require_text(item, "limits", 1000) for item in limits],
        }
    return result


def render_finding(index, finding):
    evidence = []
    for item in finding["evidence"]:
        evidence.append(
            f"证据 {markdown(item['path'])} · {markdown(item['locator'])} · "
            f"{item['observation']} · SHA-256 `{item['sha256']}`\n\n"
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


def publish_reports(folder, decision_id, content):
    destination = folder / f"reports-{decision_id}"
    if destination.exists() or destination.is_symlink():
        if is_link(destination.lstat()) or not destination.is_dir():
            raise AnalysisError("报告目录已被占用")
        actual = set(item.name for item in destination.iterdir())
        if actual != content.keys():
            raise AnalysisError("已发布报告与本次交付物不一致。请确认新决策后生成新版本")
        for name, rendered in content.items():
            item = destination / name
            if is_link(item.lstat()) or not item.is_file() or item.read_bytes() != rendered.encode("utf-8"):
                raise AnalysisError("已发布报告内容不同。请确认新决策后生成新版本")
        return destination
    with tempfile.TemporaryDirectory(prefix=".reports-", dir=folder) as temporary:
        staging = Path(temporary) / "bundle"
        staging.mkdir()
        for name, rendered in content.items():
            (staging / name).write_text(rendered, encoding="utf-8", newline="\n")
        staging.rename(destination)
    return destination
