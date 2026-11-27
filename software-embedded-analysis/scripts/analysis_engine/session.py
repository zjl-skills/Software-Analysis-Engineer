"""版本化运行记录和 Decision Gate。"""

import hashlib
import json
import math
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .documents import IMAGES, MAX_POSITION, MAX_SEGMENT_CHARS, MAX_WINDOW, OCR_TEXT
from .filesystem import AnalysisError, atomic_write, identity, is_link, read_explicit_file, relative_parts
from .project import CONFIG, in_scope


MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_STATE_BYTES = 64 * 1024 * 1024
MAX_OBSERVATION_CHARS = 4_000_000
DELIVERY_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
SHA256 = re.compile(r"[a-f0-9]{64}")


def decode_json(data):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AnalysisError(f"JSON 字段重复：{key!r}")
            result[key] = value
        return result

    def invalid_number(value):
        raise AnalysisError(f"JSON 数值超出有限范围：{value!r}")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            invalid_number(value)
        return number

    try:
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_fields,
                          parse_constant=invalid_number, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise AnalysisError(f"无效的 JSON：{exc}") from exc


def read_json(path):
    return decode_json(read_explicit_file(path, MAX_INPUT_BYTES))


def run_digest(run):
    fields = {key: value for key, value in run.items() if key != "integrity"}
    canonical = json.dumps(fields, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def save_run(folder, run, expected=None):
    run["integrity"] = run_digest(run)
    data = (json.dumps(run, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_STATE_BYTES:
        raise AnalysisError("运行记录已达 64 MiB 上限，请开启新的运行目录")
    return atomic_write(folder, "run.json", data, expected)


@contextmanager
def run_lock(folder):
    lock = ".run.lock"
    owned = None
    try:
        try:
            stream = folder.create(lock)
        except FileExistsError as exc:
            raise AnalysisError("该运行目录存在写锁。确认其他进程已经退出后再处理残留锁") from exc
        with stream:
            owned = identity(os.fstat(stream.fileno()))
            stream.write(f"{os.getpid()}\n".encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        if owned is not None:
            current = folder.stat_if_present(lock)
            if current and not is_link(current) and identity(current) == owned:
                folder.unlink(lock)


def assert_disjoint(root, folder):
    if root == folder or root in folder.parents or folder in root.parents:
        raise AnalysisError("运行目录与原工程目录必须彼此独立")


def audit(run, operation, status, **detail):
    sequence = len(run["audit"]) + 1
    run["audit"].append({
        "sequence": sequence,
        "time": datetime.now(timezone.utc).isoformat(),
        "operation": operation,
        "status": status,
        "detail": detail,
    })
    return sequence


def begin_operation(run, operation, detail):
    last = run["audit"][-1]
    if last["status"] == "started":
        audit(run, last["operation"], "interrupted", attempt=last["sequence"])
    return audit(run, operation, "started", **detail)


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


def proposed_plan(value, known, hold_reason=None):
    check_fields(value, ("goal", "scope", "project_type", "modes", "level", "deliverables"),
                 ("custom_deliverables", "resolution"))
    goal = require_text(value["goal"], "goal")
    scope = unique_strings(value["scope"], "scope", 100)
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
    if resolution is not None or hold_reason:
        resolution = require_text(resolution, "resolution")
    return {
        "goal": goal, "scope": scope, "project_type": project_type, "modes": modes,
        "level": level, "deliverables": deliveries, "custom_deliverables": custom,
        "resolution": resolution,
        "route": {"mode_actions": {mode: CONFIG["modes"][mode] for mode in modes},
                  "level_focus": CONFIG["levels"][level]},
    }


def propose(run, value):
    gate = run["gate"]
    inventory = run["inventory"]
    known = set(inventory["files"]) | set(inventory["directories"]) | {"."}
    plan = proposed_plan(value, known, gate["hold_reason"])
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


def require_record(condition, field):
    if not condition:
        raise AnalysisError(f"运行记录字段无效：{field}")


def observation_cost(segments):
    return 500 + sum(len(item["text"]) + len(item["locator"]) + 200 for item in segments)


def file_index(inventory):
    require_record(isinstance(inventory, dict), "inventory")
    for key in ("files", "directories", "warnings"):
        require_record(isinstance(inventory.get(key), list)
                       and all(isinstance(item, str) for item in inventory[key]), f"inventory.{key}")
    files, directories = set(inventory["files"]), set(inventory["directories"])
    require_record(not files.intersection(directories) and "." not in files | directories, "inventory.paths")
    for path in files | directories:
        relative_parts(path)
    return files, files | directories | {"."}


def validate_gate(gate, known):
    check_fields(gate, ("status", "decisions", "hold_reason"))
    decisions = gate["decisions"]
    status = gate["status"]
    require_record(isinstance(decisions, list), "gate.decisions")
    require_record(status in ("unconfirmed", "waiting", "confirmed", "rejected", "held"), "gate.status")
    if gate["hold_reason"] is not None:
        require_text(gate["hold_reason"], "gate.hold_reason")
        require_record(status in ("waiting", "rejected", "held"), "gate.hold_reason")
    if status == "held":
        require_record(gate["hold_reason"] is not None, "gate.hold_reason")
    elif status == "unconfirmed":
        require_record(not decisions, "gate.decisions")
    else:
        require_record(bool(decisions), "gate.decisions")
    confirmed = {}
    for index, decision in enumerate(decisions, 1):
        check_fields(decision, ("id", "status", "plan"))
        require_record(decision["id"] == f"D{index:03}", "gate.decision.id")
        state = decision["status"]
        require_record(state in ("waiting", "confirmed", "rejected", "superseded", "suspended"), "gate.decision.status")
        if state == "waiting" or (index == len(decisions) and status not in ("unconfirmed", "held")):
            require_record(index == len(decisions) and status == state, "gate.status")
        plan = decision["plan"]
        require_record(isinstance(plan, dict) and isinstance(plan.get("route"), dict), "gate.plan")
        proposed_plan({key: value for key, value in plan.items() if key != "route"}, known)
        if state == "confirmed":
            confirmed[decision["id"]] = plan
    return confirmed


def validate_observations(observations, files, confirmed, count):
    require_record(isinstance(observations, dict), "observations")
    require_record(type(count) is int and count >= 0, "observation_chars")
    cost = 0
    for index in range(1, len(observations) + 1):
        key = f"E{index:06}"
        observation = observations.get(key)
        check_fields(observation, ("id", "decision", "start", "end", "encoding", "path", "sha256",
                                   "has_more", "notes", "segments"), ("origin",))
        require_record(observation["id"] == key, "observation.id")
        decision = require_text(observation["decision"], "observation.decision")
        path = observation["path"]
        require_record(isinstance(path, str) and path in files, "observation.path")
        require_record(decision in confirmed and in_scope(path, confirmed[decision]["scope"]), "observation.decision")
        require_record(isinstance(observation["sha256"], str) and SHA256.fullmatch(observation["sha256"]), "observation.sha256")
        start, end = observation["start"], observation["end"]
        require_record(type(start) is int and type(end) is int and 1 <= start <= end <= MAX_POSITION
                       and end - start < MAX_WINDOW, "observation.range")
        require_record(observation["encoding"] is None or isinstance(observation["encoding"], str), "observation.encoding")
        require_record(type(observation["has_more"]) is bool and isinstance(observation["notes"], list)
                       and all(isinstance(note, str) for note in observation["notes"]), "observation.notes")
        segments = observation["segments"]
        require_record(isinstance(segments, list) and len(segments) <= end - start + 1, "observation.segments")
        for segment in segments:
            check_fields(segment, ("locator", "text"))
            require_text(segment["locator"], "observation.locator", 400)
            require_record(isinstance(segment["text"], str) and len(segment["text"]) <= MAX_SEGMENT_CHARS, "observation.text")
        cost += observation_cost(segments)
        if "origin" in observation:
            origin = observation["origin"]
            check_fields(origin, ("path", "sha256", "page"))
            require_record(isinstance(origin["path"], str) and origin["path"] in files
                           and in_scope(origin["path"], confirmed[decision]["scope"]), "origin.path")
            require_record(isinstance(origin["sha256"], str) and SHA256.fullmatch(origin["sha256"]), "origin.sha256")
            require_record(Path(path).suffix.casefold() in OCR_TEXT
                           and Path(origin["path"]).suffix.casefold() in IMAGES | {".pdf"}, "origin.format")
            require_record(type(origin["page"]) is int and 1 <= origin["page"] <= MAX_POSITION, "origin.page")
    require_record(count == cost and cost <= MAX_OBSERVATION_CHARS, "observation_chars")


def validate_history(run, confirmed):
    events = run["audit"]
    require_record(isinstance(events, list) and bool(events), "audit")
    for index, event in enumerate(events, 1):
        check_fields(event, ("sequence", "time", "operation", "status", "detail"))
        sequence = event["sequence"]
        require_record(type(sequence) is int and sequence == index and isinstance(event["detail"], dict), "audit.sequence")
        require_record(event["status"] in ("started", "completed", "failed", "interrupted"), "audit.status")
        require_text(event["time"], "audit.time")
        require_text(event["operation"], "audit.operation")
        if "attempt" in event["detail"]:
            attempt = event["detail"]["attempt"]
            require_record(type(attempt) is int and 1 <= attempt < index
                           and events[attempt-1]["status"] == "started"
                           and events[attempt-1]["operation"] == event["operation"], "audit.attempt")
    require_record(events[0]["operation"] == "scan" and events[0]["status"] == "completed", "audit.first")
    publications = run["publications"]
    require_record(isinstance(publications, dict), "publications")
    for decision, receipt in publications.items():
        check_fields(receipt, ("decision", "folder", "files", "verified_sources"))
        require_record(decision in confirmed and receipt["decision"] == decision, "publication.decision")
        require_text(receipt["folder"], "publication.folder", MAX_INPUT_BYTES)
        for key in ("files", "verified_sources"):
            require_record(isinstance(receipt[key], list) and all(isinstance(item, str) for item in receipt[key]), f"publication.{key}")


def load_run(folder):
    data, token = folder.read("run.json", MAX_STATE_BYTES)
    run = decode_json(data)
    if not isinstance(run, dict) or run.get("schema_version") != "1.0":
        raise AnalysisError("运行记录版本无效")
    try:
        check_fields(run, ("schema_version", "root", "inventory", "gate", "observations",
                           "observation_chars", "publications", "audit"), ("integrity", "source_identity"))
        require_record("integrity" not in run or run["integrity"] == run_digest(run), "integrity")
        require_text(run["root"], "root", MAX_INPUT_BYTES)
        root = Path(run["root"])
        require_record(root.is_absolute() and ".." not in root.parts and str(root) == run["root"], "root")
        assert_disjoint(root, folder.path)
        if "source_identity" in run:
            source_identity = run["source_identity"]
            require_record(isinstance(source_identity, list) and len(source_identity) == 2
                           and all(type(item) is int for item in source_identity), "source_identity")
        files, known = file_index(run["inventory"])
        confirmed = validate_gate(run["gate"], known)
        validate_observations(run["observations"], files, confirmed, run["observation_chars"])
        validate_history(run, confirmed)
    except AnalysisError as exc:
        raise AnalysisError(f"运行记录校验失败：{exc}") from exc
    return run, root, token
