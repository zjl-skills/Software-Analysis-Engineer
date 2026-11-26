"""版本化运行记录和 Decision Gate。"""

import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .project import AnalysisError, CONFIG, is_link, relative_parts


MAX_INPUT_BYTES = 2 * 1024 * 1024
DELIVERY_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")


def read_json(path, limit=MAX_INPUT_BYTES):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AnalysisError(f"JSON 字段重复：{key!r}")
            result[key] = value
        return result

    if not path.is_file():
        raise AnalysisError(f"JSON 输入须为普通文件：{path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise AnalysisError(f"JSON 输入超过 {limit} 字节")
    try:
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as exc:
        raise AnalysisError(f"无效的 JSON：{exc}") from exc


def save_json(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                     newline="\n", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


@contextmanager
def run_lock(folder):
    lock = folder / ".run.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise AnalysisError("该运行目录存在写锁。确认其他进程已经退出后再处理残留锁") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(f"{os.getpid()}\n")
        yield
    finally:
        lock.unlink()


def assert_disjoint(root, folder):
    if root == folder or root in folder.parents or folder in root.parents:
        raise AnalysisError("运行目录与原工程目录必须彼此独立")


def audit(run, operation, status, **detail):
    run["audit"].append({
        "sequence": len(run["audit"]) + 1,
        "time": datetime.now(timezone.utc).isoformat(),
        "operation": operation,
        "status": status,
        "detail": detail,
    })


def require_text(value, field, limit=1000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise AnalysisError(f"{field} 须为非空文本，最多 {limit} 字符")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AnalysisError(f"{field} 含无效的 Unicode 字符") from exc
    return value.strip()


def check_fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise AnalysisError(f"输入字段不匹配。必填：{', '.join(required)}；可选：{', '.join(optional) or '无'}")


def unique_strings(values, field, limit):
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise AnalysisError(f"{field} 须包含 1–{limit} 项")
    items = [require_text(value, field) for value in values]
    if len(set(items)) != len(items):
        raise AnalysisError(f"{field} 有重复项")
    return items


def delivery_catalog(modes=()):
    recommended = {"project-report", "architecture"} if "analyze" in modes else {"project-report"}
    return [
        {"id": key, "title": title, "available": key in CONFIG["v1_deliverables"],
         "recommended": key in recommended,
         "note": None if key in CONFIG["v1_deliverables"] else "V1 尚无此专用交付模板"}
        for key, title in CONFIG["deliverables"].items()
    ]


def proposed_plan(run, value):
    check_fields(value, ("goal", "scope", "project_type", "modes", "level", "deliverables"),
                 ("custom_deliverables", "resolution"))
    goal = require_text(value["goal"], "goal")
    scope = unique_strings(value["scope"], "scope", 100)
    inventory = run["inventory"]
    known = set(inventory["files"]) | set(inventory["directories"]) | {"."}
    for path in scope:
        relative_parts(path)
        if path not in known:
            raise AnalysisError(f"选定范围不在扫描清单中：{path}")
    modes = unique_strings(value["modes"], "modes", len(CONFIG["modes"]))
    if set(modes) - CONFIG["modes"].keys():
        raise AnalysisError("选定模式无效")
    project_type = value["project_type"]
    if project_type not in CONFIG["project_types"]:
        raise AnalysisError("选定项目类型无效")
    level = value["level"]
    if not isinstance(level, str) or level not in CONFIG["levels"]:
        raise AnalysisError("分析级别须为 L1–L5")

    custom = value.get("custom_deliverables", {})
    if not isinstance(custom, dict) or len(custom) > 10:
        raise AnalysisError("custom_deliverables 须为至多十项的 ID 与标题映射")
    for key, title in custom.items():
        if not DELIVERY_ID.fullmatch(key) or key in CONFIG["deliverables"]:
            raise AnalysisError("自定义交付物 ID 无效或与内置 ID 重名")
        require_text(title, f"交付物 {key} 的标题", 120)
    deliveries = unique_strings(value["deliverables"], "deliverables", 12)
    if set(deliveries) - set(CONFIG["v1_deliverables"]) - custom.keys():
        raise AnalysisError("交付物未知或 V1 尚无对应的专用模板")
    if custom.keys() - set(deliveries):
        raise AnalysisError("仅填写已选择的自定义交付物")

    resolution = value.get("resolution")
    if resolution is not None or run["gate"]["hold_reason"]:
        resolution = require_text(resolution, "resolution")
    return {
        "goal": goal, "scope": scope, "project_type": project_type, "modes": modes,
        "level": level, "deliverables": deliveries, "custom_deliverables": custom,
        "resolution": resolution,
        "route": {"mode_actions": {mode: CONFIG["modes"][mode] for mode in modes},
                  "level_focus": CONFIG["levels"][level]},
    }


def propose(run, value):
    plan = proposed_plan(run, value)
    gate = run["gate"]
    decision_id = f"D{len(gate['decisions']) + 1:03}"
    if gate["status"] == "waiting":
        gate["decisions"][-1]["status"] = "superseded"
    decision = {"id": decision_id, "status": "waiting", "plan": plan}
    gate["decisions"].append(decision)
    gate["status"] = "waiting"
    return decision


def decide(run, decision_id, status):
    gate = run["gate"]
    if gate["status"] != "waiting" or gate["decisions"][-1]["id"] != decision_id:
        raise AnalysisError("决定编号与当前待确认计划不匹配")
    decision = gate["decisions"][-1]
    decision["status"] = status
    gate["status"] = status
    if status == "confirmed":
        gate["hold_reason"] = None
    return decision


def hold(run, reason):
    gate = run["gate"]
    if gate["status"] == "waiting":
        gate["decisions"][-1]["status"] = "suspended"
    gate["status"] = "held"
    gate["hold_reason"] = require_text(reason, "reason")
    return {"status": gate["status"], "reason": gate["hold_reason"]}


def active_decision(run):
    gate = run["gate"]
    if gate["status"] != "confirmed":
        raise AnalysisError("当前流程需要确认 Decision Gate")
    return gate["decisions"][-1]


def load_run(folder):
    path = folder / "run.json"
    if is_link(path.lstat()):
        raise AnalysisError("运行记录须为独立普通文件")
    run = read_json(path, 64 * 1024 * 1024)
    if not isinstance(run, dict) or run.get("schema_version") != "1.0":
        raise AnalysisError("运行记录版本无效")
    root = Path(run["root"])
    if root.resolve(strict=True) != root or not root.is_dir():
        raise AnalysisError("原工程目录发生变化")
    assert_disjoint(root, folder)
    return run, root
