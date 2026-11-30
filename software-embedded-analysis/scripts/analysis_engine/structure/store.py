"""C1 目录存储、Decision Gate 绑定及不可变提交。"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from ..filesystem import AnalysisError, SafeDirectory, atomic_write, identity, is_link, open_directory
from ..project import MAX_TEXT_BYTES, in_scope, read_source
from ..session import active_decision, load_run, run_lock
from . import identity as keys
from .bundles import (
    BundleData, BundleRef, Shard, migration_source, normalized_shards, record_tables,
    shard_descriptors, validate_manifest, validate_records,
)
from .identity import ContractError, JSONValue, Record
from .models import (
    BUNDLE_ID_FIELDS, BundleKind, array, check, compile_entry, local_decision, normalize_state,
    obj, schema_number, strings, validate_profile,
)

if TYPE_CHECKING:
    from .index import IndexView


SCHEMA_VERSION = "1.0"
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
MANIFEST = "manifest.json"
RECEIPT = "receipt.json"
BUCKETS = {"result": "results", "evidence-set": "evidence", "claim-set": "claims"}


@dataclass(frozen=True)
class RequestBinding:
    """展示给调用方并经真实用户确认的请求材料。路径是稳定的运行绑定。"""

    run_binding: tuple[str, str]
    decision_id: str
    plan_digest: str
    selection: Record
    scope: tuple[str, ...]
    resource_policy: Record

    @property
    def request_digest(self) -> str:
        return keys.request_digest(self.run_binding, self.decision_id, self.plan_digest,
                                   self.selection, list(self.scope), self.resource_policy)

    def payload(self) -> Record:
        return {
            "run_binding": list(self.run_binding), "decision_id": self.decision_id, "plan_digest": self.plan_digest,
            "selection": self.selection, "scope": keys.ordered_set(self.scope), "resource_policy": self.resource_policy,
        }


@dataclass(frozen=True)
class StagedBundle:
    """规范化后待发布的字节快照，尚没有可见提交。"""

    ref: BundleRef
    files: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True)
class VerifiedBundle:
    """已验证的固定版本，保留未解释的扩展名称和只读历史标记。"""

    data: BundleData
    manifest_sha256: str
    history_only: bool
    uninterpreted_extensions: tuple[str, ...]

    @property
    def ref(self) -> BundleRef:
        return self.data.ref


@dataclass(frozen=True)
class MigrationOutput:
    """迁移后的模型及变更记录 ID 映射。旧记录须完整映射到新记录。"""

    manifest: Record
    shards: tuple[Shard, ...]
    id_map: Mapping[str, str]


Reader = Callable[[BundleData], None]
Migration = Callable[[BundleData], MigrationOutput]
InputVerifier = Callable[[BundleData, RequestBinding], None]


@contextmanager
def _descend(folder: SafeDirectory, parts: Iterable[str], *, create: bool = False) -> Iterator[SafeDirectory]:
    with ExitStack() as stack:
        for part in parts:
            if create and folder.stat_if_present(part) is None:
                try:
                    folder.mkdir(part)
                except FileExistsError:
                    pass
                folder.sync()
            folder = stack.enter_context(folder.child(part))
        yield folder


def _storage_name(record_id: str) -> str:
    # 冒号保留在引用与清单内，目录名使用 Windows 也支持的一一映射。
    return record_id.replace(":", "-", 1)


def _bundle_path(ref: BundleRef) -> tuple[str, ...]:
    bucket = ("structure", BUCKETS[ref.kind])
    return bucket if ref.kind == "result" else (*bucket, _storage_name(ref.result_id))


def _selection(profile: Record) -> Record:
    validate_profile(profile)
    entries = sorted(compile_entry(entry) for entry in array(profile["entries"], "profile.entries"))
    return {"profile_id": profile["profile_id"], "entries": [list(entry) for entry in entries]}


def _canonical_object(data: bytes, field: str) -> Record:
    value = obj(keys.read_json(data), field, open_keys=True)
    check(keys.canonical_json(value) == data, field, "须为原始规范 JSON 字节")
    return value


def _new_file(folder: SafeDirectory, name: str, data: bytes) -> None:
    folder.verify_binding()
    with folder.create(name) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _clear_stage(parent: SafeDirectory, name: str, expected: tuple[int, int], files: Iterable[str]) -> None:
    current = parent.stat_if_present(name)
    if current is None or is_link(current) or identity(current) != expected:
        return
    with parent.child(name) as folder:
        if folder.identity != expected:
            return
        for file in files:
            present = folder.stat_if_present(file)
            if present is not None:
                folder.unlink(file)
    parent.rmdir(name)


class ResultStore:
    """按固定引用读写独立运行目录中的结构结果。

    受信调用方在实际用户确认后调用 confirm_request。发布前重核真实 V1
    决定、确认材料及项目输入。读取历史不要求源工程仍在线。

    历史读取器在原始清单、分片和核心契约验证后校验已登记的旧版本。
    迁移器负责版本间的语义转换。存储验证记录映射、引用和提交边界。
    """

    def __init__(self, run_directory: Path, *, write_version: str = SCHEMA_VERSION,
                 known_features: Iterable[str] = (), older_readers: Mapping[str, Reader] | None = None,
                 migrations: Mapping[tuple[str, str], Migration] | None = None,
                 verify_inputs: InputVerifier | None = None) -> None:
        self.run_directory = Path(os.path.abspath(run_directory))
        self.write_version = write_version
        self._version = schema_number(write_version)
        self._features = frozenset(known_features)
        self._older_readers = dict(older_readers or {})
        self._migrations = dict(migrations or {})
        self._verify_extra_inputs = verify_inputs
        for version in self._older_readers:
            check(schema_number(version) < self._version, "schema_version", "历史读取器须早于当前版本")

    def prepare_request(self, profile: Record, scope: Iterable[str], resource_policy: Record) -> RequestBinding:
        """用当前 V1 决定准备确认材料，准备动作不写确认收据。"""
        keys.canonical_json(profile)
        keys.canonical_json(resource_policy)
        with open_directory(self.run_directory) as folder:
            run, root, _ = load_run(folder)
            decision = active_decision(run)
            binding = RequestBinding(
                (str(folder.path), str(root)), decision["id"], keys.plan_digest(decision["plan"]),
                _selection(profile), tuple(scope), deepcopy(resource_policy),
            )
            self._check_request(binding, run, root, folder, decision)
        return binding

    def confirm_request(self, request: RequestBinding) -> str:
        """由受信工作流在用户确认后保存与决定、范围及配置绑定的收据。"""
        with open_directory(self.run_directory) as folder, run_lock(folder):
            run, root, _ = load_run(folder)
            self._check_request(request, run, root, folder, active_decision(run))
            request_id = request.request_digest
            data = keys.canonical_json({"request_digest": request_id, "request": request.payload()})
            with _descend(folder, ("structure", "requests"), create=True) as requests:
                name = request_id + ".json"
                previous = requests.stat_if_present(name)
                if previous is None:
                    # 复用 V1 的原子文件写入，确认收据不会半写可见。
                    atomic_write(requests, name, data)
                else:
                    check(requests.read(name, MAX_FILE_BYTES)[0] == data, "request", "已有确认收据不同")
            return request_id

    def _check_request(self, request: RequestBinding, run: Record, root: Path, folder: SafeDirectory,
                       decision: Record) -> None:
        local_decision(request.decision_id)
        plan = obj(decision["plan"], "V1 plan", open_keys=True)
        check(request.run_binding == (str(folder.path), str(root)) and request.decision_id == decision["id"]
              and request.plan_digest == keys.plan_digest(plan), "request", "当前决定或运行绑定已变化")
        inventory = obj(run["inventory"], "V1 inventory", open_keys=True)
        files = set(strings(inventory["files"], "inventory.files"))
        known = files | set(strings(inventory["directories"], "inventory.directories")) | {"."}
        allowed = strings(plan["scope"], "plan.scope")
        scope = [keys.project_path(value, "request.scope", directory=True) for value in request.scope]
        check(scope and all(path in known and in_scope(path, allowed) for path in scope),
              "request.scope", "超出 V1 确认范围或清单")
        selection = obj(request.selection, "request.selection", "profile_id entries")
        keys.require_id(selection["profile_id"], "profile", "request.selection.profile_id")
        seen = set()
        for value in array(selection["entries"], "request.selection.entries"):
            entry = array(value, "request.selection.entry")
            check(len(entry) == 2, "request.selection.entry", "应有主文件和条目摘要")
            path = keys.project_path(entry[0], "request.selection.entry")
            keys.require_digest(entry[1], "request.selection.entry")
            check(path in files and in_scope(path, scope) and path not in seen,
                  "request.selection.entry", f"主文件重复、未登记或超出确认范围：{path}")
            seen.add(path)
        obj(request.resource_policy, "request.resource_policy", open_keys=True)
        keys.canonical_json(request.resource_policy)
        for origin in strings(request.resource_policy.get("tool_origins", []), "request.tool_origins"):
            check(origin.startswith("tool:") and origin[5:].strip(), "request.tool_origins", "工具命名空间无效")

    def _confirmed(self, folder: SafeDirectory, request_digest: str) -> RequestBinding:
        keys.require_digest(request_digest, "request_digest")
        try:
            with _descend(folder, ("structure", "requests")) as receipts:
                data, _ = receipts.read(request_digest + ".json", MAX_FILE_BYTES)
        except FileNotFoundError as exc:
            raise ContractError("结构请求尚未确认") from exc
        raw = obj(_canonical_object(data, "request receipt"), "request receipt", "request_digest request")
        row = obj(raw["request"], "request", "run_binding decision_id plan_digest selection scope resource_policy")
        binding = strings(row["run_binding"], "request.run_binding")
        check(len(binding) == 2, "request.run_binding", "须绑定运行目录与工程根")
        request = RequestBinding(
            (binding[0], binding[1]), local_decision(row["decision_id"]),
            keys.require_digest(row["plan_digest"], "request.plan_digest"),
            obj(row["selection"], "request.selection", "profile_id entries"),
            tuple(strings(row["scope"], "request.scope")),
            obj(row["resource_policy"], "request.resource_policy", open_keys=True),
        )
        check(raw["request_digest"] == request.request_digest == request_digest
              and row == request.payload(), "request_digest", "确认材料与摘要不一致")
        return request

    def _version_policy(self, manifest: Record, *, writing: bool = False) -> bool:
        version = schema_number(manifest["schema_version"])
        required = set(strings(manifest["required_features"], "required_features"))
        check(required <= self._features, "required_features", f"缺少必需能力：{', '.join(sorted(required - self._features))}")
        if writing:
            check(version == self._version, "schema_version", "该版本只可历史读取或不受支持")
            return False
        if version == self._version or manifest["schema_version"] in self._older_readers:
            return False
        check(version[0] == self._version[0] and version > self._version,
              "schema_version", "未登记的历史版本或不兼容主版本")
        return True

    @staticmethod
    def _normalize_manifest(manifest: Record) -> Record:
        row = deepcopy(manifest)
        if isinstance(row.get("required_features"), list):
            row["required_features"] = keys.ordered_set(cast(list[JSONValue], row["required_features"]))
        if row.get("bundle_kind") == "result":
            for field in ("coverage", "reproducibility"):
                if field in row:
                    row[field] = normalize_state(row[field])
            inputs = row.get("input")
            if isinstance(inputs, dict):
                for field in ("files", "candidate_paths", "tool_resources"):
                    if isinstance(inputs.get(field), list):
                        inputs[field] = keys.ordered_set(cast(list[JSONValue], inputs[field]))
        return row

    def stage(self, manifest: Record, shards: Iterable[Shard]) -> StagedBundle:
        """组装规范字节并校验引用。此步骤不创建已发布目录。"""
        keys.canonical_json(manifest)
        row = self._normalize_manifest(manifest)
        kind = validate_manifest(row, draft=True)
        self._version_policy(row, writing=True)
        normalized = normalized_shards(shards, kind)
        body = BundleData(row, normalized)
        with open_directory(self.run_directory) as folder:
            dependencies = self._dependencies(folder, row, {})
            self._validate_bundle(body, dependencies, writing=True)

        content: dict[str, bytes] = {}
        descriptors: list[JSONValue] = []
        for shard in normalized:
            data = keys.canonical_json(list(shard.records))
            descriptors.append({"name": shard.name, "kind": shard.kind, "bytes": len(data),
                                "count": len(shard.records), "sha256": keys.sha256(data)})
            content[shard.name] = data
        check("shards" not in row or row["shards"] == descriptors, "shards", "输入清单与实际分片不一致")
        row["shards"] = descriptors
        field = BUNDLE_ID_FIELDS[kind]
        identifier = keys.bundle_id(kind, row, field)
        check(field not in row or row[field] == identifier, field, "与规范清单不一致")
        row[field] = identifier
        validate_manifest(row)
        manifest_data = keys.canonical_json(row)
        content[MANIFEST] = manifest_data
        content[RECEIPT] = keys.canonical_json({
            "bundle_kind": kind, "bundle_id": identifier, "manifest_sha256": keys.sha256(manifest_data),
        })
        self._limits(content)
        return StagedBundle(body.ref, tuple(content.items()))

    @staticmethod
    def _limits(content: Mapping[str, bytes]) -> None:
        check(all(isinstance(data, bytes) for data in content.values()), "bundle", "文件内容须为字节")
        check(all(len(data) <= MAX_FILE_BYTES for data in content.values())
              and sum(map(len, content.values())) <= MAX_BUNDLE_BYTES, "bundle", "产物超过单文件或整体字节上限")

    def _decode(self, ref: BundleRef, files: Mapping[str, bytes], *, writing: bool = False) -> VerifiedBundle:
        self._limits(files)
        check(MANIFEST in files and RECEIPT in files, "receipt", "结果没有有效提交收据或清单")
        row = _canonical_object(files[MANIFEST], MANIFEST)
        kind = validate_manifest(row)
        history_only = self._version_policy(row, writing=writing)
        check(row == self._normalize_manifest(row), "manifest", "无序字段没有规范化")
        check(BundleRef.from_manifest(row) == ref, "bundle reference", "清单与固定引用不一致")
        digest = keys.sha256(files[MANIFEST])
        receipt = obj(_canonical_object(files[RECEIPT], RECEIPT), "receipt", "bundle_kind bundle_id manifest_sha256")
        check(receipt == {"bundle_kind": kind, "bundle_id": ref.bundle_id, "manifest_sha256": digest},
              "receipt", "收据与清单摘要不一致")
        check(ref.bundle_id == keys.bundle_id(kind, row, BUNDLE_ID_FIELDS[kind]), "bundle ID", "清单内容摘要不匹配")
        descriptors = shard_descriptors(row)
        names = {cast(str, entry["name"]) for entry in descriptors}
        check(files.keys() == (names | {MANIFEST, RECEIPT}), "shards", "清单与实际分片集合不一致")
        shards = []
        for entry in descriptors:
            name = cast(str, entry["name"])
            content = files[name]
            check(len(content) == entry["bytes"] and keys.sha256(content) == entry["sha256"],
                  name, "分片字节数或 SHA-256 摘要不一致")
            rows = array(keys.read_json(content), name)
            check(len(rows) == entry["count"] and keys.canonical_json(rows) == content,
                  name, "分片条数或规范字节不一致")
            shards.append(Shard(name, cast(str, entry["kind"]), tuple(obj(item, name, open_keys=True) for item in rows)))
        check(tuple(shards) == normalized_shards(shards, kind), "shards", "记录未按契约规范化")
        extensions = tuple(sorted(obj(row.get("extensions", {}), "extensions", open_keys=True)))
        return VerifiedBundle(BundleData(row, tuple(shards)), digest, history_only, extensions)

    def _read_directory(self, ref: BundleRef, directory: SafeDirectory, *, writing: bool = False) -> VerifiedBundle:
        manifest, _ = directory.read(MANIFEST, MAX_FILE_BYTES)
        meta = _canonical_object(manifest, MANIFEST)
        validate_manifest(meta)
        self._version_policy(meta, writing=writing)
        descriptors = shard_descriptors(meta)
        size = len(manifest) + sum(cast(int, row["bytes"]) for row in descriptors)
        check(size <= MAX_BUNDLE_BYTES, "bundle", "分片超出整体上限")
        with directory.entries() as entries:
            names = {entry.name for entry in entries}
        expected = {cast(str, row["name"]) for row in descriptors} | {MANIFEST, RECEIPT}
        check(names == expected, "shards", "清单与实际文件集合不一致")
        files = {MANIFEST: manifest, RECEIPT: directory.read(RECEIPT, MAX_FILE_BYTES)[0]}
        for entry in descriptors:
            name = cast(str, entry["name"])
            files[name] = directory.read(name, min(MAX_FILE_BYTES, cast(int, entry["bytes"])))[0]
        return self._decode(ref, files, writing=writing)

    def _read_bundle(self, folder: SafeDirectory, ref: BundleRef) -> VerifiedBundle:
        try:
            with _descend(folder, (*_bundle_path(ref), _storage_name(ref.bundle_id))) as directory:
                return self._read_directory(ref, directory)
        except FileNotFoundError as exc:
            raise ContractError(f"结果未提交、收据缺失或文件不完整：{ref.bundle_id}") from exc

    @staticmethod
    def _refs(row: Record) -> tuple[BundleRef, ...]:
        kind = cast(BundleKind, row["bundle_kind"])
        refs = []
        if kind != "result":
            result = cast(str, row["result_id"])
            refs.append(BundleRef("result", result, result))
            if kind == "claim-set" and row["evidence_set_id"] is not None:
                refs.append(BundleRef("evidence-set", result, cast(str, row["evidence_set_id"])))
            previous = row["previous_evidence_set_id" if kind == "evidence-set" else "previous_claim_set_id"]
            if previous is not None:
                refs.append(BundleRef(kind, result, cast(str, previous)))
        source = migration_source(row)
        if source is not None:
            refs.append(source)
        return tuple(dict.fromkeys(refs))

    def _load(self, folder: SafeDirectory, ref: BundleRef, cache: dict[BundleRef, VerifiedBundle]) -> VerifiedBundle:
        pending: list[tuple[BundleRef, VerifiedBundle | None]] = [(ref, None)]
        visiting: set[BundleRef] = set()
        while pending:
            current, bundle = pending.pop()
            if bundle is None:
                if current in cache:
                    continue
                check(current not in visiting, "bundle lineage", "存在自引用或前序循环")
                visiting.add(current)
                bundle = self._read_bundle(folder, current)
                pending.append((current, bundle))
                pending.extend((dependency, None) for dependency in reversed(self._refs(bundle.data.manifest)))
            else:
                self._validate_bundle(bundle.data, cache)
                reader = self._older_readers.get(cast(str, bundle.data.manifest["schema_version"]))
                if reader is not None:
                    reader(deepcopy(bundle.data))
                if not bundle.history_only and any(cache[link].history_only for link in self._refs(bundle.data.manifest)):
                    bundle = replace(bundle, history_only=True)
                cache[current] = bundle
                visiting.remove(current)
        return cache[ref]

    def _dependencies(self, folder: SafeDirectory, manifest: Record,
                      cache: dict[BundleRef, VerifiedBundle]) -> dict[BundleRef, VerifiedBundle]:
        return {ref: self._load(folder, ref, cache) for ref in self._refs(manifest)}

    def _validate_bundle(self, bundle: BundleData, loaded: Mapping[BundleRef, VerifiedBundle],
                         *, writing: bool = False) -> None:
        row = bundle.manifest
        kind = row["bundle_kind"]
        source = migration_source(row)
        base = evidence = None
        for ref in self._refs(row):
            dependency = loaded[ref]
            other = dependency.data.manifest
            check(not writing or not dependency.history_only, "bundle lineage", "较新只读历史不能用于当前发布")
            if ref == source:
                migration = cast(Record, row["migration"])
                check(other["schema_version"] == migration["source_version"], "migration", "来源版本不一致")
                if writing:
                    versions = (cast(str, other["schema_version"]), cast(str, row["schema_version"]))
                    check(versions in self._migrations, "migration", "未登记迁移路径")
                self._migration_map(dependency.data, bundle, cast(Record, migration["id_map"]))
            else:
                check(other["profile_id"] == row["profile_id"] and other["decision_id"] == row["decision_id"],
                      "bundle lineage", "前序或依赖产物属于其他配置或决定")
                if kind != "result" and ref.kind == "result":
                    base = dependency.data
                if kind == "claim-set" and ref.kind == "evidence-set":
                    evidence = dependency.data
        validate_records(bundle, base, evidence)

    def verify(self, ref: BundleRef) -> VerifiedBundle:
        """读取并核验精确指定的历史版本及其依赖。"""
        with open_directory(self.run_directory) as folder:
            return self._load(folder, ref, {})

    def _authorize_publication(self, folder: SafeDirectory, base: BundleData, *, recheck_input: bool) -> None:
        manifest = base.manifest
        run, root, _ = load_run(folder)
        live = active_decision(run)
        request = self._confirmed(folder, cast(str, manifest["request_digest"]))
        self._check_request(request, run, root, folder, live)
        check(live["id"] == manifest["decision_id"] and request.plan_digest == manifest["plan_digest"],
              "publication", "结果与当前已确认决定不一致")
        profile = next(base.records("profiles"))
        check(request.selection == _selection(profile), "publication", "结果配置不在确认请求中")
        inventory = cast(Record, run["inventory"])
        files = set(strings(inventory["files"], "inventory.files"))
        tool_origins = set(strings(request.resource_policy.get("tool_origins", []), "request.tool_origins"))
        project_files = []
        has_tools = False
        for file in base.records("files"):
            if file["origin"] == "project":
                path = cast(str, file["path"])
                check(path in files and in_scope(path, request.scope), "publication", f"文件不在确认范围：{path}")
                project_files.append(file)
            else:
                check(file["origin"] in tool_origins, "publication", "外部工具资源未授权")
                has_tools = True
        inputs = cast(Record, manifest["input"])
        check(all(in_scope(path, request.scope) for path in strings(inputs["candidate_paths"], "input.candidate_paths")),
              "publication", "候选路径超出确认范围")
        if not recheck_input:
            return
        try:
            with open_directory(root, allow_traverse_only=True) as source:
                check(run.get("source_identity", list(source.identity)) == list(source.identity),
                      "publication", "原工程目录已被替换")
                for file in project_files:
                    path = cast(str, file["path"])
                    _, actual = read_source(source, path, MAX_TEXT_BYTES)
                    check(actual == file["sha256"], "publication", f"输入字节已变化：{path}")
                source.verify_binding()
        except OSError as exc:
            raise ContractError(f"原工程输入无法复核：{exc}") from exc
        state = cast(Record, manifest["reproducibility"])["status"]
        needs_verifier = has_tools or bool(inputs["tool_resources"]) or (
            state == "verified" and bool(inputs["non_file_inputs"])
        )
        check(not needs_verifier or self._verify_extra_inputs is not None,
              "publication", "外部或非文件有效输入缺少受信复核器")
        if needs_verifier:
            cast(InputVerifier, self._verify_extra_inputs)(deepcopy(base), request)

    @staticmethod
    def _base(bundle: BundleData, dependencies: Mapping[BundleRef, VerifiedBundle]) -> BundleData:
        if bundle.manifest["bundle_kind"] == "result":
            return bundle
        result = cast(str, bundle.manifest["result_id"])
        return dependencies[BundleRef("result", result, result)].data

    def publish(self, staged: StagedBundle) -> VerifiedBundle:
        """按唯一收据原子发布，同一内容重试返回原提交。"""
        files = dict(staged.files)
        check(len(files) == len(staged.files), "shards", "暂存文件名称重复")
        record = self._decode(staged.ref, files, writing=True)
        with open_directory(self.run_directory) as folder:
            dependencies = self._dependencies(folder, record.data.manifest, {})
            self._validate_bundle(record.data, dependencies, writing=True)
            self._authorize_publication(folder, self._base(record.data, dependencies), recheck_input=False)
            with _descend(folder, _bundle_path(staged.ref), create=True) as parent:
                return self._commit(folder, parent, staged.ref, record, files)

    def _commit(self, folder: SafeDirectory, parent: SafeDirectory, ref: BundleRef, record: VerifiedBundle,
                files: Mapping[str, bytes]) -> VerifiedBundle:
        name = f".structure-{uuid4().hex}"
        destination = _storage_name(ref.bundle_id)
        parent.mkdir(name)
        expected = identity(parent.stat(name))
        try:
            with parent.child(name) as directory:
                check(directory.identity == expected, "staging", "暂存目录身份已变化")
                for filename, data in files.items():
                    _new_file(directory, filename, data)
                directory.sync()
            with run_lock(folder):
                with parent.child(name) as directory:
                    check(directory.identity == expected, "staging", "暂存目录身份已变化")
                    persisted = self._read_directory(ref, directory, writing=True)
                    check(persisted.manifest_sha256 == record.manifest_sha256, "staging", "暂存字节与原请求不同")
                dependencies = self._dependencies(folder, persisted.data.manifest, {})
                self._validate_bundle(persisted.data, dependencies, writing=True)
                self._authorize_publication(folder, self._base(persisted.data, dependencies), recheck_input=True)
                if parent.stat_if_present(destination) is not None:
                    with parent.child(destination) as directory:
                        existing = self._read_directory(ref, directory)
                    check(existing.manifest_sha256 == persisted.manifest_sha256, "publication", "已提交内容冲突")
                    return existing
                check(identity(parent.stat(name)) == expected, "staging", "发布前暂存目录已变化")
                parent.rename_exclusive(name, destination)
                parent.sync()
                return persisted
        finally:
            _clear_stage(parent, name, expected, files)

    def open_view(self, profile_id: str, result_id: str, *, claim_set_id: str | None = None,
                  evidence_set_id: str | None = None) -> IndexView:
        """为固定配置及版本组合创建只读查询快照。"""
        from .index import IndexView

        with open_directory(self.run_directory) as folder:
            cache: dict[BundleRef, VerifiedBundle] = {}
            result = self._load(folder, BundleRef("result", result_id, result_id), cache)
            check(result.data.manifest["profile_id"] == profile_id, "profile_id", "结果属于其他配置")
            claims = None if claim_set_id is None else self._load(folder, BundleRef("claim-set", result_id, claim_set_id), cache)
            if claims is not None:
                pinned = cast(str | None, claims.data.manifest["evidence_set_id"])
                check(evidence_set_id is None or evidence_set_id == pinned, "evidence_set_id", "结论已固定其他证据版本")
                evidence_set_id = pinned
            evidence = None if evidence_set_id is None else self._load(
                folder, BundleRef("evidence-set", result_id, evidence_set_id), cache)
            return IndexView(result, evidence, claims)

    @staticmethod
    def _migration_map(old: BundleData, new: BundleData, id_map: Record) -> None:
        old_tables, new_tables = record_tables(old), record_tables(new)
        ids_before = {identifier for table in old_tables.values() for identifier in table}
        check(set(id_map) <= ids_before, "migration.id_map", "含有非来源记录 ID")
        for kind, rows in old_tables.items():
            destinations = set()
            for identifier in rows:
                mapped = id_map.get(identifier, identifier)
                check(isinstance(mapped, str) and mapped in new_tables[kind] and mapped not in destinations,
                      "migration.id_map", f"记录丢失、类型变化或合并：{identifier}")
                destinations.add(mapped)
        previous = obj(old.manifest.get("extensions", {}), "extensions", open_keys=True)
        current = obj(new.manifest.get("extensions", {}), "extensions", open_keys=True)
        check(all(name in current and current[name] == value for name, value in previous.items()),
              "migration.extensions", "迁移不能丢失未解释的可选数据")

    def migrate(self, ref: BundleRef) -> VerifiedBundle:
        """按已登记的直接版本路径创建新提交，保留原清单、收据和引用。"""
        source = self.verify(ref)
        version = cast(str, source.data.manifest["schema_version"])
        migration = self._migrations.get((version, self.write_version))
        check(not source.history_only and migration is not None, "migration", "没有受支持的显式迁移路径")
        output = cast(Migration, migration)(deepcopy(source.data))
        manifest = deepcopy(output.manifest)
        check(manifest.get("schema_version") == self.write_version and manifest.get("bundle_kind") == ref.kind,
              "migration", "目标版本或产物类型不匹配")
        manifest.pop(BUNDLE_ID_FIELDS[ref.kind], None)
        manifest.pop("shards", None)
        manifest["migration"] = {
            "source_version": version, "source_result_id": ref.result_id,
            "source_id": ref.bundle_id, "id_map": dict(output.id_map),
        }
        return self.publish(self.stage(manifest, output.shards))
