"""结构 Schema 1.0 的记录、枚举和单条记录校验。"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from copy import deepcopy
from typing import Literal, TypeAlias, cast

from .identity import (
    ContractError, JSONValue, Record, argv_digest, config_digest, entry_digest, file_id,
    ordered_set, profile_id, project_path, require_digest, require_id,
)


BundleKind: TypeAlias = Literal["result", "evidence-set", "claim-set"]
Mode: TypeAlias = Literal["semantic", "syntax"]
COVERAGE_STATES = ("complete", "partial", "skipped", "failed")
MODES = ("semantic", "syntax")
RESOLUTIONS = ("resolved", "candidate", "unresolved")
RELATION_KINDS = ("declares", "defines", "references", "calls", "registers_callback",
                  "includes", "file_depends_on", "module_depends_on")
EVIDENCE_STATES = ("missing", "unverified", "verified", "stale")
RUNTIME_TYPES = ("runtime_log", "dynamic_trace", "hardware_observation")
CALLABLE_KINDS = {"function", "method", "constructor", "destructor", "function_template", "lambda"}
SYMBOL_KINDS = CALLABLE_KINDS | {
    "class", "struct", "union", "enum", "enumerator", "variable", "field", "parameter",
    "macro", "namespace", "typedef", "type_alias", "template", "specialization", "unknown",
}
BUNDLE_ID_FIELDS = {"result": "result_id", "evidence-set": "evidence_set_id", "claim-set": "claim_set_id"}
RECORD_IDS = {
    "profiles": ("profile_id", "profile"), "translation_units": ("tu_id", "tu"),
    "files": ("file_id", "file"), "symbols": ("symbol_id", "symbol"),
    "occurrences": ("occurrence_id", "occurrence"), "relations": ("relation_id", "relation"),
    "modules": ("module_id", "module"), "evidence": ("evidence_id", "evidence"),
    "claims": ("claim_id", "claim"),
}
SHARD_KINDS = {
    "result": {"profiles", "translation_units", "files", "symbols", "occurrences", "relations", "diagnostics"},
    "evidence-set": {"evidence"},
    "claim-set": {"modules", "relations", "claims", "diagnostics"},
}
EXTENSION_NAME = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+")
SCHEMA_VERSION = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")


def check(condition: object, field: str, message: str) -> None:
    if not condition:
        raise ContractError(f"{field}：{message}")


def obj(value: object, field: str, required: str = "", optional: str = "",
        *, open_keys: bool = False) -> Record:
    check(isinstance(value, dict), field, "须为对象")
    row = cast(Record, value)
    missing = set(required.split()) - row.keys()
    unknown = row.keys() - set(required.split()) - set(optional.split())
    if missing:
        raise ContractError(f"{field}：缺少字段 {', '.join(sorted(missing))}")
    if unknown and not open_keys:
        raise ContractError(f"{field}：未知字段 {', '.join(sorted(map(str, unknown)))}")
    return row


def array(value: object, field: str) -> list[JSONValue]:
    check(isinstance(value, list), field, "须为数组")
    return cast(list[JSONValue], value)


def text(value: object, field: str) -> str:
    check(isinstance(value, str) and value.strip() and "\0" not in value, field, "须为非空文本")
    return cast(str, value)


def integer(value: object, field: str, minimum: int = 0) -> int:
    check(type(value) is int and cast(int, value) >= minimum, field, f"须为不小于 {minimum} 的整数")
    return cast(int, value)


def choice(value: object, options: Collection[str], field: str) -> str:
    name = text(value, field)
    check(name in options, field, f"不支持的枚举值 {name!r}")
    return name


def strings(value: object, field: str) -> list[str]:
    return [text(item, field) for item in array(value, field)]


def ids(value: object, kind: str, field: str) -> list[str]:
    return [require_id(item, kind, field) for item in array(value, field)]


def local_decision(value: object, field: str = "decision_id") -> str:
    name = text(value, field)
    check(re.fullmatch(r"D[0-9]{3,}", name), field, "须为 V1 决定编号")
    return name


def schema_number(value: object) -> tuple[int, int]:
    match = SCHEMA_VERSION.fullmatch(text(value, "schema_version"))
    if match is None:
        raise ContractError("schema_version：须为主版本.次版本")
    return int(match[1]), int(match[2])


def coverage(value: object, field: str = "coverage") -> str:
    row = obj(value, field, "status reason_codes")
    status = choice(row["status"], COVERAGE_STATES, f"{field}.status")
    reasons = strings(row["reason_codes"], f"{field}.reason_codes")
    check(status == "complete" or reasons, field, "未完整覆盖时须记录原因")
    return status


def aggregate_coverage(states: Iterable[str]) -> str:
    """将计划内翻译单元聚合成配置覆盖。关系解析和证据状态不参与。"""
    states = set(states)
    check(states <= set(COVERAGE_STATES), "coverage.status", "包含未知翻译单元状态")
    if states == {"complete"}:
        return "complete"
    if states & {"complete", "partial"}:
        return "partial"
    return "failed" if "failed" in states else "skipped"


def reproducibility(value: object) -> str:
    row = obj(value, "reproducibility", "status reason_codes")
    status = choice(row["status"], ("verified", "unproven"), "reproducibility.status")
    reasons = strings(row["reason_codes"], "reproducibility.reason_codes")
    check(status != "unproven" or reasons, "reproducibility", "未经证明时须记录原因")
    return status


def parser_version(value: object) -> Record:
    row = obj(value, "parser_version", "backend version", "binding_version native_version grammar_version grammar_abi")
    for key in row.keys() - {"grammar_abi"}:
        text(row[key], f"parser_version.{key}")
    if "grammar_abi" in row:
        integer(row["grammar_abi"], "parser_version.grammar_abi", 1)
    return row


def compile_entry(value: object) -> tuple[str, str]:
    row = obj(value, "entry", "cwd path tool_mode argv argv_digest entry_digest")
    cwd = project_path(row["cwd"], "entry.cwd", directory=True)
    path = project_path(row["path"], "entry.path")
    tool_mode = text(row["tool_mode"], "entry.tool_mode")
    argv = array(row["argv"], "entry.argv")
    # 只校验数据形状。B 阶段负责重构可执行参数。
    check(all(isinstance(arg, str) and "\0" not in arg for arg in argv), "entry.argv", "需为字符串序列")
    argv_id = argv_digest(argv)
    check(row["argv_digest"] == argv_id, "entry.argv_digest", "与规范参数不一致")
    entry = entry_digest(cwd, path, tool_mode, argv_id)
    check(row["entry_digest"] == entry, "entry.entry_digest", "与规范条目不一致")
    return path, entry


def validate_profile(row: Record) -> None:
    obj(row, "profile", "profile_id target_id variant_id mode target_triple toolchain_config entries config_digest tu_ids")
    mode = choice(row["mode"], MODES, "profile.mode")
    entries = [compile_entry(entry) for entry in array(row["entries"], "profile.entries")]
    paths = [path.casefold() for path, _ in entries]
    check(len(set(paths)) == len(paths), "profile.entries", "存在主文件重复或路径拼写冲突")
    configuration = config_digest(
        text(row["target_id"], "profile.target_id"), text(row["variant_id"], "profile.variant_id"),
        mode, text(row["target_triple"], "profile.target_triple"),
        obj(row["toolchain_config"], "profile.toolchain_config", open_keys=True), entries,
    )
    check(row["config_digest"] == configuration, "profile.config_digest", "与配置内容不一致")
    check(row["profile_id"] == profile_id(configuration), "profile.profile_id", "与配置摘要不一致")
    ids(row["tu_ids"], "tu", "profile.tu_ids")


def validate_file(row: Record) -> None:
    obj(row, "file", "file_id origin path sha256")
    origin = text(row["origin"], "file.origin")
    check(origin == "project" or (origin.startswith("tool:") and origin[5:].strip()),
          "file.origin", "须为 project 或显式工具命名空间 tool:<name>")
    check(row["file_id"] == file_id(origin, project_path(row["path"], "file.path"),
                                    require_digest(row["sha256"], "file.sha256")),
          "file.file_id", "与路径或内容摘要不一致")


def validate_tu(row: Record) -> None:
    obj(row, "tu", "tu_id profile_id file_id entry_digest argv_digest input_refs artifact_digest backend mode coverage")
    require_digest(row["entry_digest"], "tu.entry_digest")
    require_digest(row["argv_digest"], "tu.argv_digest")
    state = coverage(row["coverage"], "tu.coverage")
    if row["file_id"] is None:
        check(state in {"skipped", "failed"}, "tu.file_id", "可用分析须有主文件")
    else:
        require_id(row["file_id"], "file", "tu.file_id")
    ids(row["input_refs"], "file", "tu.input_refs")
    if state in {"complete", "partial"}:
        require_digest(row["artifact_digest"], "tu.artifact_digest")
    else:
        check(row["artifact_digest"] is None, "tu.artifact_digest", "无可用输出时须为 null")
    text(row["backend"], "tu.backend")
    choice(row["mode"], MODES, "tu.mode")


def validate_symbol(row: Record) -> None:
    obj(row, "symbol", "symbol_id profile_id language kind name qualified_name signature linkage identity_kind entity_key",
        "tu_id")
    for key in ("language", "name", "qualified_name", "signature"):
        check(isinstance(row[key], str), f"symbol.{key}", "须为文本")
    text(row["language"], "symbol.language")
    choice(row["kind"], SYMBOL_KINDS, "symbol.kind")
    linkage = choice(row["linkage"], ("external", "internal", "local", "none", "unknown"), "symbol.linkage")
    identity_kind = choice(row["identity_kind"], ("usr", "internal", "local", "anonymous", "syntax"),
                           "symbol.identity_kind")
    key = row["entity_key"]
    check(isinstance(key, (str, list)) and key, "symbol.entity_key", "须为非空规范实体键")
    unit = row.get("tu_id")
    if unit is not None:
        require_id(unit, "tu", "symbol.tu_id")
    if linkage in {"internal", "local"} or identity_kind != "usr":
        # 局部种子显式纳入 TU，避免经同名头文件错误合并。
        check(isinstance(key, list) and unit is not None and unit in key,
              "symbol.entity_key", "局部身份须包含其翻译单元")


def validate_occurrence(row: Record) -> None:
    obj(row, "occurrence", "occurrence_id profile_id tu_id file_id role range symbol_id macro_position")
    require_id(row["tu_id"], "tu", "occurrence.tu_id")
    require_id(row["file_id"], "file", "occurrence.file_id")
    if row["symbol_id"] is not None:
        require_id(row["symbol_id"], "symbol", "occurrence.symbol_id")
    choice(row["role"], ("declaration", "definition", "reference", "call_site", "include_site"), "occurrence.role")
    choice(row["macro_position"], ("none", "spelling", "expansion"), "occurrence.macro_position")
    location = obj(row["range"], "occurrence.range", "start end line column")
    integer(location["end"], "range.end", integer(location["start"], "range.start"))
    integer(location["line"], "range.line", 1)
    integer(location["column"], "range.column", 1)


def endpoint(value: object, field: str) -> tuple[str, str]:
    row = obj(value, field, "kind id")
    kind = choice(row["kind"], ("symbol", "occurrence", "file", "module"), f"{field}.kind")
    return kind, require_id(row["id"], kind, f"{field}.id")


def relation_ref(value: object, field: str) -> tuple[str, str]:
    row = obj(value, field, "origin relation_id")
    origin = choice(row["origin"], ("base", "derived"), f"{field}.origin")
    return origin, require_id(row["relation_id"], "relation", f"{field}.relation_id")


def validate_basis(value: object, resolution: str, reason: JSONValue, mode: str) -> str:
    row = obj(value, "basis", "kind occurrence_ids", "method rule_id rule_version relation_refs limit_codes reason_code")
    kind = choice(row["kind"], ("direct_observation", "static_inference", "unknown"), "basis.kind")
    locations = ids(row["occurrence_ids"], "occurrence", "basis.occurrence_ids")
    if kind == "direct_observation":
        obj(row, "basis", "kind method occurrence_ids")
        method = choice(row["method"], ("ast", "preprocessor", "source_syntax"), "basis.method")
        check(locations, "basis.occurrence_ids", "直接观察须有位置")
        check(mode == "semantic" or method == "source_syntax", "basis.method", "语法结果不能声称语义工具依据")
    elif kind == "static_inference":
        obj(row, "basis", "kind rule_id rule_version occurrence_ids relation_refs limit_codes")
        text(row["rule_id"], "basis.rule_id")
        text(row["rule_version"], "basis.rule_version")
        links = [relation_ref(item, "basis.relation_refs") for item in array(row["relation_refs"], "basis.relation_refs")]
        check(locations or links, "basis", "推断至少需要来源位置或关系")
        strings(row["limit_codes"], "basis.limit_codes")
    else:
        obj(row, "basis", "kind occurrence_ids reason_code")
        check(resolution == "unresolved" and row["reason_code"] == reason, "basis", "未知依据须与未解析原因一致")
    return kind


def validate_candidates(value: object, field: str, *, callable_only: bool = False) -> str:
    row = obj(value, field, "items completeness scope limit_codes")
    state = choice(row["completeness"], ("complete", "partial", "unknown"), f"{field}.completeness")
    items = array(row["items"], f"{field}.items")
    text(row["scope"], f"{field}.scope")
    limits = strings(row["limit_codes"], f"{field}.limit_codes")
    check(bool(items) == (state != "unknown"), field, "候选数量与完整性不符")
    check(state == "complete" or limits, field, "完整性有缺口时须有原因码")
    targets = []
    for item in items:
        item_row = obj(item, f"{field}.item", "ref occurrence_ids")
        target = endpoint(item_row["ref"], f"{field}.ref")
        check(not callable_only or target[0] == "symbol", field, "动态候选须引用可调用符号")
        check(ids(item_row["occurrence_ids"], "occurrence", f"{field}.occurrence_ids"), field, "候选须有来源位置")
        targets.append(target)
    check(len(set(targets)) == len(targets), field, "候选目标不可重复")
    return state


def validate_relation(row: Record, mode: str) -> None:
    common = "relation_id profile_id kind source site_ids resolution basis reason_code"
    obj(row, "relation", common, "dispatch static_target dynamic_candidates target candidate_set")
    kind = choice(row["kind"], RELATION_KINDS, "relation.kind")
    endpoint(row["source"], "relation.source")
    check(ids(row["site_ids"], "occurrence", "relation.site_ids"), "relation.site_ids", "关系须有位置")
    resolution = choice(row["resolution"], RESOLUTIONS, "relation.resolution")
    reason = row["reason_code"]
    if resolution == "unresolved":
        text(reason, "relation.reason_code")
    else:
        check(reason is None, "relation.reason_code", "仅未解析关系可设置原因")
    basis = validate_basis(row["basis"], resolution, reason, mode)
    check(resolution != "candidate" or basis == "static_inference", "relation.basis", "候选须有静态推断依据")
    if kind != "calls":
        obj(row, "relation", common + " target candidate_set")
        target, candidates = row["target"], row["candidate_set"]
        if resolution == "resolved":
            endpoint(target, "relation.target")
        else:
            check(target is None, "relation.target", "候选或未解析关系不能指定唯一目标")
        if resolution == "candidate":
            check(validate_candidates(candidates, "candidate_set") != "unknown", "candidate_set", "候选集不可为空")
        else:
            check(candidates is None, "candidate_set", "仅候选关系可带候选集")
        return

    obj(row, "calls", common + " dispatch static_target dynamic_candidates")
    dispatch = choice(row["dispatch"], ("direct", "indirect", "virtual", "unknown"), "calls.dispatch")
    static, dynamic = row["static_target"], row["dynamic_candidates"]
    if static is not None:
        check(endpoint(static, "calls.static_target")[0] == "symbol", "calls.static_target", "须引用可调用符号")
    if mode == "syntax":
        check(dispatch == "unknown", "calls.dispatch", "语法结果只能登记未知派发")
    if dispatch == "direct":
        expected = "unresolved" if static is None else "resolved"
        check(dynamic is None and resolution == expected, "calls", "直接调用的静态目标、解析状态或动态候选不匹配")
        if static is not None:
            check(basis == "direct_observation" and cast(Record, row["basis"])["method"] == "ast",
                  "calls.basis", "直接绑定须有语义 AST 依据")
    elif dispatch == "unknown":
        check(static is None and dynamic is None and resolution == "unresolved", "calls", "未知派发须保留未解析状态")
    else:
        check(dispatch == "virtual" or static is None, "calls.static_target", "函数指针变量不能作为绑定目标")
        state = validate_candidates(dynamic, "dynamic_candidates", callable_only=True)
        expected = "unresolved" if state == "unknown" else "candidate"
        check(resolution == expected, "calls.resolution", "动态候选与解析状态不匹配")


def validate_module(row: Record) -> None:
    obj(row, "module", "module_id profile_id module_key label mapping_digest")
    text(row["module_key"], "module.module_key")
    text(row["label"], "module.label")
    require_digest(row["mapping_digest"], "module.mapping_digest")


def validate_diagnostic(row: Record) -> None:
    obj(row, "diagnostic", "profile_id tu_id severity code reason occurrence_id")
    choice(row["severity"], ("info", "warning", "error"), "diagnostic.severity")
    text(row["code"], "diagnostic.code")
    text(row["reason"], "diagnostic.reason")
    if row["tu_id"] is not None:
        require_id(row["tu_id"], "tu", "diagnostic.tu_id")
    if row["occurrence_id"] is not None:
        require_id(row["occurrence_id"], "occurrence", "diagnostic.occurrence_id")


def validate_runtime_trust(row: Record) -> None:
    """检查已声明的信任状态组合。实际采集与核实由后续阶段提供。"""
    byte_status = choice(row["byte_integrity"], ("unchecked", "match", "mismatch", "missing"), "byte_integrity")
    origin = choice(row["provenance_kind"], ("controlled_capture", "user_supplied", "unknown_origin"), "provenance_kind")
    provenance = choice(row["provenance_status"], ("unverified", "verified", "rejected"), "provenance_status")
    support = choice(row["event_support"], ("unassessed", "supported", "insufficient", "contradicted"), "event_support")
    status = row["evidence_status"]
    check((byte_status == "missing") == (status == "missing"), "byte_integrity", "缺失状态不一致")
    check(origin != "unknown_origin" or provenance != "verified", "provenance_status", "未知来源不能标为已核验")
    context = row["runtime_context"]
    if context is not None:
        details = obj(context, "runtime_context",
                      "record_ref locator observation_source run_id environment_id build_id profile_id "
                      "test_conditions observed_at provenance_ref event_key")
        for key in details.keys() - {"profile_id", "provenance_ref"}:
            text(details[key], f"runtime_context.{key}")
        require_id(details["profile_id"], "profile", "runtime_context.profile_id")
        if details["provenance_ref"] is not None:
            text(details["provenance_ref"], "runtime_context.provenance_ref")
    if provenance == "verified":
        check(context is not None and cast(Record, context)["provenance_ref"],
              "provenance_status", "来源核验须有证明引用")
    if status == "verified":
        check(byte_status == "match", "byte_integrity", "用途核验须有匹配字节")
        if row["purpose"] == "runtime_fact":
            check(provenance == "verified" and support == "supported" and context is not None
                  and cast(Record, context)["profile_id"] == row["profile_id"],
                  "evidence_status", "运行事实须有已核验来源、事件支持和同配置观测")


def validate_evidence(row: Record) -> None:
    common = ("evidence_id result_id profile_id decision_id occurrence_id evidence_type purpose evidence_status "
              "raw_sha256 authorization_ref")
    runtime = "byte_integrity provenance_kind provenance_status event_support runtime_context"
    obj(row, "evidence", common, runtime + " observation locator quote")
    require_id(row["result_id"], "result", "evidence.result_id")
    local_decision(row["decision_id"], "evidence.decision_id")
    if row["occurrence_id"] is not None:
        require_id(row["occurrence_id"], "occurrence", "evidence.occurrence_id")
    kind = choice(row["evidence_type"], ("source_excerpt", "ast_record", "configuration", *RUNTIME_TYPES),
                  "evidence.evidence_type")
    purpose = choice(row["purpose"], ("source_fact", "runtime_fact", "record_statement"), "evidence.purpose")
    status = choice(row["evidence_status"], EVIDENCE_STATES, "evidence.evidence_status")
    if status == "missing":
        check(row["raw_sha256"] is None, "evidence.raw_sha256", "缺失原件不能带字节摘要")
    else:
        require_digest(row["raw_sha256"], "evidence.raw_sha256")
    if status == "verified" or row["authorization_ref"] is not None:
        text(row["authorization_ref"], "evidence.authorization_ref")
    if kind in RUNTIME_TYPES:
        obj(row, "runtime evidence", common + " " + runtime)
        check(purpose != "source_fact", "evidence.purpose", "运行证据用途不匹配")
        validate_runtime_trust(row)
    elif kind == "source_excerpt" and status != "missing":
        obj(row, "source evidence", common + " observation locator quote")
        check(re.fullmatch(r"E[0-9]{6,}", text(row["observation"], "evidence.observation")),
              "evidence.observation", "须为 V1 观察编号")
        text(row["locator"], "evidence.locator")
        text(row["quote"], "evidence.quote")
        check(purpose != "runtime_fact", "evidence.purpose", "源码摘录不能支持运行事实")
    else:
        obj(row, "evidence", common)
        check(purpose != "runtime_fact", "evidence.purpose", "运行事实需要运行证据")


def validate_claim(row: Record) -> None:
    obj(row, "claim", "claim_id result_id profile_id claim_type statement relation_refs evidence_ids limit_codes reason_code",
        "event_key")
    require_id(row["result_id"], "result", "claim.result_id")
    kind = choice(row["claim_type"], ("confirmed_fact", "static_inference", "runtime_fact", "unknown"), "claim.claim_type")
    text(row["statement"], "claim.statement")
    for link in array(row["relation_refs"], "claim.relation_refs"):
        relation_ref(link, "claim.relation_refs")
    ids(row["evidence_ids"], "evidence", "claim.evidence_ids")
    strings(row["limit_codes"], "claim.limit_codes")
    if kind == "unknown":
        text(row["reason_code"], "claim.reason_code")
    else:
        check(row["reason_code"] is None, "claim.reason_code", "仅未知结论设置未知原因")
    if kind == "runtime_fact":
        text(row.get("event_key"), "claim.event_key")
    else:
        check("event_key" not in row, "claim.event_key", "仅运行事实使用事件键")


def _normalize_sets(row: Record, fields: str) -> None:
    for key in fields.split():
        if isinstance(row.get(key), list):
            row[key] = ordered_set(cast(list[JSONValue], row[key]))


def normalize_state(value: JSONValue) -> JSONValue:
    """复制覆盖或复现对象并规范其原因集合。"""
    state = deepcopy(value)
    if isinstance(state, dict):
        _normalize_sets(state, "reason_codes")
    return state


def normalize_record(kind: str, row: Record) -> Record:
    """按契约整理无序成员，保留位置、参数及搜索语义次序。"""
    row = deepcopy(row)
    if kind == "profiles":
        _normalize_sets(row, "tu_ids")
        entries = row.get("entries")
        if isinstance(entries, list):
            row["entries"] = sorted(entries, key=compile_entry)
    elif kind == "translation_units":
        _normalize_sets(row, "input_refs")
        if "coverage" in row:
            row["coverage"] = normalize_state(row["coverage"])
    elif kind == "claims":
        _normalize_sets(row, "relation_refs evidence_ids limit_codes")
    elif kind == "relations":
        _normalize_sets(row, "site_ids")
        basis = row.get("basis")
        if isinstance(basis, dict):
            _normalize_sets(basis, "occurrence_ids relation_refs limit_codes")
        for field in ("candidate_set", "dynamic_candidates"):
            candidates = row.get(field)
            if isinstance(candidates, dict) and isinstance(candidates.get("items"), list):
                _normalize_sets(candidates, "limit_codes")
                pairs = []
                for item in array(candidates["items"], f"{field}.items"):
                    entry = obj(item, f"{field}.item", "ref occurrence_ids")
                    _normalize_sets(entry, "occurrence_ids")
                    pairs.append((endpoint(entry["ref"], f"{field}.ref"), entry))
                candidates["items"] = [item for _, item in sorted(pairs, key=lambda pair: pair[0])]
    return row
