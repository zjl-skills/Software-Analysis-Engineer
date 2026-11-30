"""清单、分片及跨记录引用的校验。与实际目录读写解耦。"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Iterable, cast

from . import identity as keys
from .identity import ContractError, JSONValue, Record
from .models import (
    BUNDLE_ID_FIELDS, CALLABLE_KINDS, EXTENSION_NAME, RECORD_IDS, RUNTIME_TYPES, SHARD_KINDS, BundleKind,
    aggregate_coverage, array, check, choice, compile_entry, coverage, endpoint, ids, integer, local_decision,
    normalize_record, normalize_state, obj, parser_version, relation_ref, reproducibility, schema_number, strings,
    text, validate_claim, validate_diagnostic, validate_evidence, validate_file, validate_module, validate_occurrence,
    validate_profile, validate_relation, validate_symbol, validate_tu,
)


SHARD_NAME = re.compile(r"([a-z_]+)(?:-[a-z0-9][a-z0-9-]{0,59})?\.json")
RECORD_KIND = {kind: name for name, (_, kind) in RECORD_IDS.items()}
COMMON_MANIFEST = "bundle_kind schema_version profile_id decision_id rule_version required_features"
RESULT_FIELDS = "producer_version parser_version plan_digest request_digest input_digest input reproducibility coverage"
VALIDATORS = {
    "profiles": validate_profile, "translation_units": validate_tu, "files": validate_file,
    "symbols": validate_symbol, "occurrences": validate_occurrence, "modules": validate_module,
    "diagnostics": validate_diagnostic, "evidence": validate_evidence, "claims": validate_claim,
}
Tables = dict[str, dict[str, Record]]


@dataclass(frozen=True)
class BundleRef:
    """带基础结果作用域的固定引用，从不指向一个可变的最新版本。"""

    kind: BundleKind
    result_id: str
    bundle_id: str

    def __post_init__(self) -> None:
        choice(self.kind, BUNDLE_ID_FIELDS, "bundle.kind")
        keys.require_id(self.result_id, "result", "bundle.result_id")
        keys.require_id(self.bundle_id, self.kind, "bundle.bundle_id")
        check(self.kind != "result" or self.result_id == self.bundle_id,
              "bundle.bundle_id", "基础结果的引用 ID 必须一致")

    @classmethod
    def from_manifest(cls, manifest: Record) -> BundleRef:
        kind = cast(BundleKind, choice(manifest.get("bundle_kind"), BUNDLE_ID_FIELDS, "bundle_kind"))
        return cls(kind, keys.require_id(manifest.get("result_id"), "result", "result_id"),
                   keys.require_id(manifest.get(BUNDLE_ID_FIELDS[kind]), kind, BUNDLE_ID_FIELDS[kind]))


@dataclass(frozen=True)
class Shard:
    """按相对名称区分一个逻辑记录分片，名称须以该记录类型开头。"""

    name: str
    kind: str
    records: tuple[Record, ...]


@dataclass(frozen=True)
class BundleData:
    """独立的清单和记录快照，交给存储前仍须校验。"""

    manifest: Record
    shards: tuple[Shard, ...]

    @property
    def ref(self) -> BundleRef:
        return BundleRef.from_manifest(self.manifest)

    def records(self, kind: str) -> Iterable[Record]:
        return (row for shard in self.shards if shard.kind == kind for row in shard.records)


def _inputs(value: object) -> Record:
    row = obj(value, "input", "files candidate_paths tool_resources include_context non_file_inputs")
    ids(row["files"], "file", "input.files")
    paths = [keys.project_path(path, "input.candidate_paths", directory=True)
             for path in array(row["candidate_paths"], "input.candidate_paths")]
    _check_paths(paths, "input.candidate_paths")
    array(row["tool_resources"], "input.tool_resources")
    array(row["include_context"], "input.include_context")
    obj(row["non_file_inputs"], "input.non_file_inputs", open_keys=True)
    return row


def validate_manifest(manifest: Record, *, draft: bool = False) -> BundleKind:
    kind = cast(BundleKind, choice(manifest.get("bundle_kind"), BUNDLE_ID_FIELDS, "bundle_kind"))
    id_field = BUNDLE_ID_FIELDS[kind]
    fields = COMMON_MANIFEST
    if kind == "result":
        fields += " " + RESULT_FIELDS
    elif kind == "evidence-set":
        fields += " result_id previous_evidence_set_id"
    else:
        fields += " result_id evidence_set_id previous_claim_set_id"
    optional = "extensions migration"
    if draft:
        optional += " shards " + id_field
    else:
        fields += " shards " + id_field
    obj(manifest, "manifest", fields, optional)
    schema_number(manifest["schema_version"])
    profile = keys.require_id(manifest["profile_id"], "profile", "profile_id")
    local_decision(manifest["decision_id"])
    text(manifest["rule_version"], "rule_version")
    strings(manifest["required_features"], "required_features")
    if "extensions" in manifest:
        extensions = obj(manifest["extensions"], "extensions", open_keys=True)
        check(all(EXTENSION_NAME.fullmatch(name) for name in extensions),
              "extensions", "可选扩展名须使用命名空间")
    if kind == "result":
        text(manifest["producer_version"], "producer_version")
        parser_version(manifest["parser_version"])
        keys.require_digest(manifest["plan_digest"], "plan_digest")
        keys.require_digest(manifest["request_digest"], "request_digest")
        check(manifest["input_digest"] == keys.input_digest(profile, _inputs(manifest["input"])),
              "input_digest", "与有效输入材料不一致")
        coverage(manifest["coverage"])
        reproducibility(manifest["reproducibility"])
    else:
        keys.require_id(manifest["result_id"], "result", "result_id")
        previous = manifest["previous_evidence_set_id" if kind == "evidence-set" else "previous_claim_set_id"]
        if previous is not None:
            keys.require_id(previous, kind, "previous set")
            check(previous != manifest.get(id_field), "previous set", "不能引用自身")
        if kind == "claim-set" and manifest["evidence_set_id"] is not None:
            keys.require_id(manifest["evidence_set_id"], "evidence-set", "evidence_set_id")
    if "migration" in manifest:
        migration_source(manifest)
    if id_field in manifest:
        keys.require_id(manifest[id_field], kind, id_field)
    if "shards" in manifest:
        shard_descriptors(manifest)
    return kind


def shard_descriptors(manifest: Record) -> list[Record]:
    descriptors = []
    names = set()
    for value in array(manifest["shards"], "shards"):
        row = obj(value, "shard", "name kind bytes count sha256")
        name, kind = shard_spec(row["name"], row["kind"], cast(BundleKind, manifest["bundle_kind"]))
        check(name not in names, "shards", "分片名称重复")
        names.add(name)
        integer(row["bytes"], "shard.bytes", 1)
        integer(row["count"], "shard.count")
        keys.require_digest(row["sha256"], "shard.sha256")
        descriptors.append(row)
    check(descriptors == sorted(descriptors, key=lambda row: (str(row["kind"]), str(row["name"]))),
          "shards", "分片清单须按类型和名称排序")
    return descriptors


def shard_spec(name: object, kind: object, bundle: BundleKind) -> tuple[str, str]:
    name = text(name, "shard.name")
    kind = choice(kind, SHARD_KINDS[bundle], "shard.kind")
    match = SHARD_NAME.fullmatch(name)
    check(match is not None and match[1] == kind, "shard.name", f"非法或不匹配的分片名称 {name!r}")
    return name, kind


def normalized_shards(shards: Iterable[Shard], bundle: BundleKind) -> tuple[Shard, ...]:
    by_name: dict[str, Shard] = {}
    for shard in shards:
        name, kind = shard_spec(shard.name, shard.kind, bundle)
        check(name not in by_name, "shards", f"分片名称重复：{name}")
        rows = [normalize_record(kind, obj(row, kind, open_keys=True)) for row in shard.records]
        if kind in RECORD_IDS:
            field, domain = RECORD_IDS[kind]
            rows.sort(key=lambda row: keys.require_id(row.get(field), domain, f"{kind}.{field}"))
        else:
            rows = [cast(Record, row) for row in keys.ordered_set(rows)]
        by_name[name] = Shard(name, kind, tuple(rows))
    return tuple(sorted(by_name.values(), key=lambda shard: (shard.kind, shard.name)))


def migration_source(manifest: Record) -> BundleRef | None:
    if "migration" not in manifest:
        return None
    migration = obj(manifest["migration"], "migration", "source_version source_result_id source_id id_map")
    schema_number(migration["source_version"])
    check(migration["source_version"] != manifest["schema_version"], "migration", "迁移需要不同版本")
    kind = cast(BundleKind, manifest["bundle_kind"])
    source = BundleRef(kind, cast(str, migration["source_result_id"]), cast(str, migration["source_id"]))
    check(source.bundle_id != manifest.get(BUNDLE_ID_FIELDS[kind]), "migration", "不能引用自身")
    obj(migration["id_map"], "migration.id_map", open_keys=True)
    return source


def record_tables(bundle: BundleData) -> Tables:
    tables: Tables = {name: {} for name in RECORD_IDS}
    for shard in bundle.shards:
        if shard.kind not in RECORD_IDS:
            continue
        id_field, domain = RECORD_IDS[shard.kind]
        table = tables[shard.kind]
        for row in shard.records:
            record_id = keys.require_id(row.get(id_field), domain, f"{shard.kind}.{id_field}")
            check(record_id not in table, shard.kind, f"记录 ID 重复：{record_id}")
            table[record_id] = row
    return tables


def _check_paths(paths: Iterable[str], field: str) -> None:
    seen: dict[str, str] = {}
    for path in paths:
        pieces = path.split("/")
        for length in range(1, len(pieces) + 1):
            component = "/".join(pieces[:length])
            check(seen.setdefault(component.casefold(), component) == component, field, f"路径拼写冲突：{path}")


def record_at(tables: Tables, kind: str, record_id: JSONValue, field: str) -> Record:
    value = keys.require_id(record_id, kind, field)
    row = tables[RECORD_KIND[kind]].get(value)
    if row is None:
        raise ContractError(f"{field}：引用不存在或类型不匹配：{value}")
    return row


def _unit_sources(table: Tables, row: Record) -> None:
    unit = record_at(table, "tu", row["tu_id"], "occurrence.tu_id")
    check(coverage(unit["coverage"]) in {"complete", "partial"},
          "occurrence.tu_id", "跳过或失败的翻译单元不能提供位置")
    record_at(table, "file", row["file_id"], "occurrence.file_id")
    check(row["file_id"] in array(unit["input_refs"], "tu.input_refs"),
          "occurrence.file_id", "位置文件不属于翻译单元输入")
    if row["symbol_id"] is not None:
        symbol = record_at(table, "symbol", row["symbol_id"], "occurrence.symbol_id")
        check(symbol.get("tu_id") in (None, row["tu_id"]),
              "occurrence.symbol_id", "局部符号属于其他翻译单元")


def _base_records(bundle: BundleData, table: Tables) -> str:
    manifest = bundle.manifest
    profile_key = cast(str, manifest["profile_id"])
    profile = record_at(table, "profile", profile_key, "profile_id")
    check(len(table["profiles"]) == 1, "profiles", "一份结果只能有一个配置")
    mode = cast(str, profile["mode"])
    parser = parser_version(manifest["parser_version"])
    expected = {keys.tu_id(profile_key, *compile_entry(entry)): cast(Record, entry) for entry in array(profile["entries"], "profile.entries")}
    units = table["translation_units"]
    check(set(expected) == units.keys() == set(ids(profile["tu_ids"], "tu", "profile.tu_ids")),
          "profile.tu_ids", "翻译单元与选定条目不一致")
    files = table["files"]
    check(set(ids(_inputs(manifest["input"])["files"], "file", "input.files")) == files.keys(),
          "input.files", "输入清单与文件记录不一致")
    namespace_paths: dict[str, list[str]] = defaultdict(list)
    for file in files.values():
        namespace_paths[cast(str, file["origin"])].append(cast(str, file["path"]))
    for paths in namespace_paths.values():
        _check_paths(paths, "file.path")
        check(len(paths) == len(set(paths)), "file.path", "同一输入路径有不同文件记录")
    states = {}
    for unit_id, unit in units.items():
        entry = expected[unit_id]
        for name in ("entry_digest", "argv_digest"):
            check(unit[name] == entry[name], f"tu.{name}", "与选定条目不一致")
        check(unit["mode"] == mode and unit["backend"] == parser["backend"], "tu", "后端或模式与配置不一致")
        states[unit_id] = coverage(unit["coverage"])
        refs = ids(unit["input_refs"], "file", "tu.input_refs")
        check(files.keys() >= set(refs), "tu.input_refs", "有未登记的输入文件")
        if unit["file_id"] is not None:
            file = record_at(table, "file", unit["file_id"], "tu.file_id")
            check(file["origin"] == "project" and file["path"] == entry["path"] and unit["file_id"] in refs,
                  "tu.file_id", "主文件须与条目及输入清单匹配")
    state = coverage(manifest["coverage"])
    check(state == aggregate_coverage(states.values()), "coverage.status", "与翻译单元聚合不一致")
    check(state not in {"failed", "skipped"} or not table["symbols"], "symbols", "无可用翻译单元时不能产生符号")
    for row in table["symbols"].values():
        unit = row.get("tu_id")
        if unit is not None:
            record_at(table, "tu", unit, "symbol.tu_id")
            check(states[cast(str, unit)] in {"complete", "partial"}, "symbol.tu_id", "翻译单元没有可用输出")
        check((row["identity_kind"] == "syntax") == (mode == "syntax"), "symbol.identity_kind", "符号身份与模式不符")
        check(row["symbol_id"] == keys.symbol_id(profile_key, mode, cast(str, row["language"]), parser, row["entity_key"]),
              "symbol.symbol_id", "与规范实体键不一致")
    for row in table["occurrences"].values():
        _unit_sources(table, row)
        check(row["occurrence_id"] == keys.occurrence_id(row), "occurrence.occurrence_id", "与规范位置不一致")
    return mode


def _resolve_endpoint(table: Tables, value: JSONValue, field: str, *, callable_only: bool = False) -> Record:
    kind, record_id = endpoint(value, field)
    row = record_at(table, kind, record_id, field)
    if callable_only:
        check(kind == "symbol" and row.get("kind") in CALLABLE_KINDS, field, "目标不是可调用符号")
    return row


def _relations(bundle: BundleData, table: Tables, base: Tables, mode: str) -> None:
    is_base = bundle.manifest["bundle_kind"] == "result"
    local = table["relations"]
    dependencies = {}
    for key, row in local.items():
        validate_relation(row, mode)
        _resolve_endpoint(base, row["source"], "relation.source")
        call = row["kind"] == "calls"
        target = row["static_target"] if call else row["target"]
        callable_only = call or row["kind"] == "registers_callback"
        if target is not None:
            symbol = _resolve_endpoint(base, target, "relation.target", callable_only=callable_only)
            if row.get("dispatch") == "virtual":
                check(symbol["kind"] in {"method", "destructor"}, "calls.static_target", "虚调用静态目标须为方法")
        candidate_set = row["dynamic_candidates"] if call else row["candidate_set"]
        basis = cast(Record, row["basis"])
        sites = ids(row["site_ids"], "occurrence", "relation.site_ids")
        if call:
            for site in sites:
                check(record_at(base, "occurrence", site, "calls.site_ids")["role"] == "call_site",
                      "calls.site_ids", "调用关系须引用调用位置")
        sites.extend(ids(basis["occurrence_ids"], "occurrence", "basis.occurrence_ids"))
        if candidate_set is not None:
            for item in array(cast(Record, candidate_set)["items"], "candidates.items"):
                candidate = cast(Record, item)
                _resolve_endpoint(base, candidate["ref"], "candidates.ref", callable_only=callable_only)
                sites.extend(ids(candidate["occurrence_ids"], "occurrence", "candidates.occurrence_ids"))
        for site in sites:
            record_at(base, "occurrence", site, "relation provenance")
        dependencies[key] = set()
        for ref in array(basis.get("relation_refs", []), "basis.relation_refs"):
            origin, reference = relation_ref(ref, "basis.relation_refs")
            check(not is_base or origin == "base", "basis.relation_refs", "基础关系不能引用派生关系")
            if is_base or origin == "derived":
                record_at(table, "relation", reference, "basis.relation_refs")
                dependencies[key].add(reference)
            else:
                record_at(base, "relation", reference, "basis.relation_refs")
    _acyclic(dependencies)
    # 先校验依据图，不能用摘要不匹配掩盖循环引用。
    for key, row in local.items():
        scope = None if is_base else cast(str, bundle.manifest["result_id"])
        check(key == keys.relation_id(row, cast(str, bundle.manifest["rule_version"]), scope),
              "relation.relation_id", "与规范关系记录不一致")


def _acyclic(dependencies: dict[str, set[str]]) -> None:
    users: dict[str, list[str]] = defaultdict(list)
    for item, sources in dependencies.items():
        for source in sources:
            users[source].append(item)
    ready = deque(key for key, sources in dependencies.items() if not sources)
    visited = 0
    while ready:
        key = ready.popleft()
        visited += 1
        for user in users[key]:
            sources = dependencies[user]
            sources.remove(key)
            if not sources:
                ready.append(user)
    check(visited == len(dependencies), "basis.relation_refs", "存在自引用或循环哈希依赖")


def tu_output_digests(shards: Iterable[Shard]) -> dict[str, str]:
    """从独立的 TU 规范输出计算摘要，不读 TU 自身的摘要字段。"""
    return _tu_output_digests(BundleData({}, normalized_shards(shards, "result")))


def _tu_output_digests(bundle: BundleData) -> dict[str, str]:
    units = {cast(str, row["tu_id"]): {"symbols": [], "occurrences": [], "relations": [], "diagnostics": []}
             for row in bundle.records("translation_units")}
    sites: dict[str, str] = {}
    uses: dict[str, set[str]] = defaultdict(set)
    for row in bundle.records("occurrences"):
        unit, location = cast(str, row["tu_id"]), cast(str, row["occurrence_id"])
        sites[location] = unit
        units[unit]["occurrences"].append(row)
        if row["symbol_id"] is not None:
            uses[cast(str, row["symbol_id"])].add(unit)
    for row in bundle.records("relations"):
        for unit in {sites[item] for item in ids(row["site_ids"], "occurrence", "site_ids")}:
            units[unit]["relations"].append(row)
            for ref in (row["source"], row.get("static_target", row.get("target"))):
                if isinstance(ref, dict) and ref["kind"] == "symbol":
                    uses[cast(str, ref["id"])].add(unit)
    for row in bundle.records("symbols"):
        associated = uses[cast(str, row["symbol_id"])]
        if row.get("tu_id") is not None:
            associated.add(cast(str, row["tu_id"]))
        for unit in associated:
            units[unit]["symbols"].append(row)
    for row in bundle.records("diagnostics"):
        if row["tu_id"] is not None:
            units[cast(str, row["tu_id"])]["diagnostics"].append(row)
    for output in units.values():
        for kind, values in output.items():
            if kind in RECORD_IDS:
                field = RECORD_IDS[kind][0]
                values.sort(key=lambda row: cast(str, row[field]))
            else:
                values.sort(key=keys.canonical_json)
    return {unit: keys.sha256(keys.canonical_json(output)) for unit, output in units.items()}


def _validate_diagnostics(bundle: BundleData, base: Tables) -> None:
    for row in bundle.records("diagnostics"):
        if row["tu_id"] is not None:
            record_at(base, "tu", row["tu_id"], "diagnostic.tu_id")
        if row["occurrence_id"] is not None:
            spelling = record_at(base, "occurrence", row["occurrence_id"], "diagnostic.occurrence_id")
            check(row["tu_id"] in (None, spelling["tu_id"]), "diagnostic", "位置与翻译单元不匹配")


def _verify_claims(bundle: BundleData, table: Tables, base: Tables, evidence: Tables | None) -> None:
    manifest = bundle.manifest
    evidence_set = cast(str | None, manifest["evidence_set_id"])
    for row in table["claims"].values():
        check(row["result_id"] == manifest["result_id"], "claim.result_id", "引用了其他基础结果")
        relations = []
        for ref in array(row["relation_refs"], "claim.relation_refs"):
            origin, reference = relation_ref(ref, "claim.relation_refs")
            relations.append(record_at(base if origin == "base" else table, "relation", reference, "claim.relation_refs"))
        refs = ids(row["evidence_ids"], "evidence", "claim.evidence_ids")
        check(evidence is not None or not refs, "claim.evidence_ids", "证据引用须锁定集合版本")
        records = [record_at(cast(Tables, evidence), "evidence", item, "claim.evidence_ids") for item in refs]
        verified = [entry for entry in records if entry["evidence_status"] == "verified"]
        claim_type = row["claim_type"]
        if claim_type == "runtime_fact":
            check(any(entry["purpose"] == "runtime_fact" and entry["evidence_type"] in RUNTIME_TYPES
                      and cast(Record, entry["runtime_context"])["event_key"] == row["event_key"] for entry in verified),
                  "claim", "运行事实须有同一事件的已核验运行证据")
        elif claim_type == "confirmed_fact":
            check(any(entry["purpose"] == "source_fact" and entry["evidence_type"] in {"source_excerpt", "configuration"}
                      for entry in verified), "claim", "确认事实须有实读且已核验的原件")
        elif claim_type == "static_inference":
            check(any(cast(Record, edge["basis"])["kind"] == "static_inference" for edge in relations),
                  "claim", "静态推断须有可追溯的规则关系")
        check(row["claim_id"] == keys.claim_id(row, evidence_set), "claim.claim_id", "与结论及固定证据版本不一致")


def validate_records(bundle: BundleData, base_bundle: BundleData | None = None,
                     evidence_bundle: BundleData | None = None) -> None:
    """验证内容与已提交依赖的作用域、引用、状态及稳定身份。"""
    manifest = bundle.manifest
    kind = cast(BundleKind, manifest["bundle_kind"])
    table = record_tables(bundle)
    for shard in bundle.shards:
        for row in shard.records:
            if shard.kind != "files":
                check(row.get("profile_id") == manifest["profile_id"], shard.kind, "跨配置记录不可混用")
            if shard.kind in VALIDATORS:
                VALIDATORS[shard.kind](row)
    if kind == "result":
        mode = _base_records(bundle, table)
        _validate_diagnostics(bundle, table)
        _relations(bundle, table, table, mode)
        available = _tu_output_digests(bundle)
        for unit_id, unit in table["translation_units"].items():
            if unit["artifact_digest"] is not None:
                check(unit["artifact_digest"] == available[unit_id], "tu.artifact_digest", "TU 输出与摘要不一致")
        return

    check(base_bundle is not None, "result_id", "证据与结论需要已提交的基础结果")
    base_bundle = cast(BundleData, base_bundle)
    for field in ("result_id", "profile_id", "decision_id"):
        check(manifest[field] == base_bundle.manifest[field], field, "与基础结果作用域不一致")
    base = record_tables(base_bundle)
    if kind == "evidence-set":
        for row in table["evidence"].values():
            check(row["result_id"] == manifest["result_id"] and row["decision_id"] == manifest["decision_id"],
                  "evidence", "证据属于其他结果或决定")
            if row["occurrence_id"] is not None:
                position = record_at(base, "occurrence", row["occurrence_id"], "evidence.occurrence_id")
                if row["evidence_type"] == "source_excerpt" and row["evidence_status"] == "verified":
                    source = record_at(base, "file", position["file_id"], "evidence.file")
                    check(source["sha256"] == row["raw_sha256"], "evidence.raw_sha256", "原件与结构位置的文件版本不一致")
            check(row["evidence_id"] == keys.evidence_id(row), "evidence.evidence_id", "与证据记录不一致")
        return

    profile = record_at(base, "profile", manifest["profile_id"], "profile_id")
    # 派生关系可使用本版本的模块，基础记录仍独立且不可修改。
    base["modules"] = table["modules"]
    for key, row in table["modules"].items():
        expected = keys.module_id(cast(str, row["profile_id"]), cast(str, row["module_key"]), cast(str, row["mapping_digest"]))
        check(key == expected, "module.module_id", "与确认的模块映射不一致")
    _validate_diagnostics(bundle, base)
    _relations(bundle, table, base, cast(str, profile["mode"]))
    _verify_claims(bundle, table, base, record_tables(evidence_bundle) if evidence_bundle is not None else None)
