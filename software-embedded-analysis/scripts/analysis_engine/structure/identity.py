"""V2.1 结构数据的规范 JSON、摘要和稳定标识。"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable, TypeAlias, Union, cast

from ..filesystem import AnalysisError, relative_parts


JSONValue: TypeAlias = Union[None, bool, int, str, list["JSONValue"], dict[str, "JSONValue"]]
Record: TypeAlias = dict[str, JSONValue]
SHA256 = re.compile(r"[0-9a-f]{64}")
ID_KIND = re.compile(r"[a-z][a-z-]*")


class ContractError(AnalysisError):
    """输入或持久结果不满足结构数据契约。"""


def _validate_json(value: object) -> None:
    if value is None or type(value) in (bool, int, str):
        return
    if isinstance(value, list):
        for item in value:
            _validate_json(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise ContractError("JSON 对象键须为字符串")
            _validate_json(item)
        return
    raise ContractError("规范 JSON 仅接受对象、数组、整数、字符串、布尔值和 null")


def canonical_json(value: object) -> bytes:
    """返回严格 UTF-8 的规范 JSON，不接受浮点、代理项或循环对象。"""
    try:
        _validate_json(value)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except ContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ContractError(f"无法编码规范 JSON：{exc}") from exc


def read_json(data: bytes) -> JSONValue:
    """严格解码 UTF-8 JSON，重复键和非整数数字在解析时拒绝。"""
    def unique_fields(pairs: list[tuple[str, JSONValue]]) -> Record:
        fields: Record = {}
        for key, value in pairs:
            if key in fields:
                raise ContractError(f"JSON 字段重复：{key!r}")
            fields[key] = value
        return fields

    def invalid_number(value: str) -> None:
        raise ContractError(f"规范 JSON 不接受此数值：{value}")

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields,
                           parse_float=invalid_number, parse_constant=invalid_number)
        canonical_json(value)
        return cast(JSONValue, value)
    except ContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ContractError(f"无法读取结构 JSON：{exc}") from exc


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(kind: str, value: JSONValue) -> str:
    """计算带类型域的 H(kind, value)。"""
    if not isinstance(kind, str) or not ID_KIND.fullmatch(kind):
        raise ContractError("摘要类型域无效")
    return sha256(canonical_json([kind, value]))


def stable_id(kind: str, value: JSONValue) -> str:
    return f"{kind}:{digest(kind, value)}"


def require_digest(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA256.fullmatch(value):
        raise ContractError(f"{field} 须为小写 SHA-256 十六进制摘要")
    return value


def require_id(value: object, kind: str, field: str) -> str:
    if not isinstance(value, str) or not value.startswith(f"{kind}:"):
        raise ContractError(f"{field} 须为 {kind} ID")
    require_digest(value[len(kind) + 1:], field)
    return value


def project_path(value: object, field: str, *, directory: bool = False) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{field} 须为项目相对 POSIX 路径")
    try:
        parts = relative_parts(value)
    except AnalysisError as exc:
        raise ContractError(f"{field}：{exc}") from exc
    if not parts and not directory:
        raise ContractError(f"{field} 须为项目文件路径")
    return value


def ordered_set(values: Iterable[JSONValue]) -> list[JSONValue]:
    """只用于无序集合。参数、搜索路径和位置的次序由调用方保留。"""
    by_bytes = {canonical_json(value): value for value in values}
    return [by_bytes[key] for key in sorted(by_bytes)]


def file_id(origin: str, path: str, content_digest: str) -> str:
    if not isinstance(origin, str) or not origin.strip():
        raise ContractError("file.origin 须为非空命名空间")
    return stable_id("file", [origin, project_path(path, "file.path"),
                             require_digest(content_digest, "file.sha256")])


def argv_digest(argv: list[JSONValue]) -> str:
    return digest("argv", argv)


def entry_digest(cwd: str, path: str, tool_mode: str, arguments_digest: str) -> str:
    return digest("entry", [cwd, path, tool_mode, arguments_digest])


def config_digest(target_id: str, variant_id: str, mode: str, target_triple: str,
                  toolchain_config: Record, entries: Iterable[tuple[str, str]]) -> str:
    return digest("config", [target_id, variant_id, mode, target_triple, toolchain_config,
                             [list(entry) for entry in sorted(entries)]])


def profile_id(configuration_digest: str) -> str:
    return stable_id("profile", configuration_digest)


def tu_id(profile: str, path: str, entry: str) -> str:
    return stable_id("tu", [profile, path, entry])


def plan_digest(plan: Record) -> str:
    return digest("plan", plan)


def request_digest(run_binding: tuple[str, str], decision_id: str, plan: str,
                   selection: Record, scope: list[JSONValue], resource_policy: Record) -> str:
    return digest("request", [list(run_binding), decision_id, plan, selection,
                              ordered_set(scope), resource_policy])


def input_digest(profile: str, inputs: Record) -> str:
    file_ids = cast(list[JSONValue], inputs["files"])
    paths = cast(list[JSONValue], inputs["candidate_paths"])
    resources = cast(list[JSONValue], inputs["tool_resources"])
    return digest("input", [profile, ordered_set(file_ids), ordered_set(paths),
                            ordered_set(resources), inputs["include_context"], inputs["non_file_inputs"]])


def symbol_id(profile: str, mode: str, language: str, parser: JSONValue, entity_key: JSONValue) -> str:
    return stable_id("symbol", [profile, mode, language, parser, entity_key])


def occurrence_id(row: Record) -> str:
    location = cast(Record, row["range"])
    return stable_id("occurrence", [
        row["profile_id"], row["tu_id"], row["file_id"],
        [location["start"], location["end"]], row["role"],
        row["symbol_id"], row["macro_position"],
    ])


def without(row: Record, key: str) -> Record:
    return {name: value for name, value in row.items() if name != key}


def relation_id(row: Record, rule_version: str, result_id: str | None = None) -> str:
    """为规范化关系计算标识。派生关系使用已提交的基础结果作为命名空间。"""
    return stable_id("relation", [result_id, rule_version, without(row, "relation_id")])


def evidence_id(row: Record) -> str:
    return stable_id("evidence", without(row, "evidence_id"))


def module_id(profile: str, module_key: str, mapping_digest: str) -> str:
    return stable_id("module", [profile, module_key, mapping_digest])


def claim_id(row: Record, evidence_set_id: str | None) -> str:
    """为规范化结论及其固定证据集计算标识。"""
    return stable_id("claim", [row["result_id"], evidence_set_id, without(row, "claim_id")])


def bundle_id(kind: str, manifest: Record, id_field: str) -> str:
    return stable_id(kind, without(manifest, id_field))
