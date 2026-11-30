"""解析和隔离工作进程的接口。A 阶段不加载工具或启动进程。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeAlias

from ..identity import Record, project_path, require_digest, require_id, sha256
from ..models import (
    MODES, Mode, check, choice, coverage, integer, text, validate_diagnostic,
    validate_occurrence, validate_relation, validate_symbol,
)


IsolationState: TypeAlias = Literal["verified", "unverified", "failed", "unavailable"]
ISOLATION_DOMAINS = frozenset({
    "project_read", "write", "network", "process", "cpu", "memory", "disk", "output", "deadline", "cleanup",
})


@dataclass(frozen=True)
class ResourceBudget:
    """单次请求的墙钟、CPU、内存、磁盘、输出和进程额度。"""

    wall_seconds: int
    cpu_seconds: int
    memory_bytes: int
    disk_bytes: int
    output_bytes: int
    max_processes: int
    max_files: int | None = None

    def __post_init__(self) -> None:
        for field in ("wall_seconds", "cpu_seconds", "memory_bytes", "output_bytes", "max_processes"):
            integer(getattr(self, field), f"budget.{field}", 1)
        integer(self.disk_bytes, "budget.disk_bytes")
        if self.max_files is not None:
            integer(self.max_files, "budget.max_files", 1)


@dataclass(frozen=True)
class InputView:
    """已授权输入的清单，可附受控快照目录或内存字节。

    仅含标识的视图也可用于尚未执行的请求。后续工作进程负责将对应输入
    放入受控环境，构造此对象不会授予目录访问权限。
    """

    input_digest: str
    view_id: str
    files: tuple[tuple[str, str], ...]
    snapshot_root: Path | None = None
    source_bytes: tuple[tuple[str, bytes], ...] | None = None

    def __post_init__(self) -> None:
        require_digest(self.input_digest, "view.input_digest")
        text(self.view_id, "view.view_id")
        paths = set()
        for path, digest in self.files:
            project_path(path, "view.path")
            require_digest(digest, "view.file.sha256")
            check(path.casefold() not in paths, "view.files", "路径重复或拼写冲突")
            paths.add(path.casefold())
        check(self.snapshot_root is None or self.source_bytes is None, "view", "快照与内存输入须择一")
        if self.snapshot_root is not None:
            check(isinstance(self.snapshot_root, Path) and self.snapshot_root.is_absolute() and ".." not in self.snapshot_root.parts,
                  "view.snapshot_root", "须为受控环境中的规范绝对目录")
        if self.source_bytes is not None:
            digests = {}
            for path, data in self.source_bytes:
                check(isinstance(data, bytes) and path not in digests, "view.source_bytes", "须为唯一文件字节")
                digests[path] = sha256(data)
            check(digests == dict(self.files), "view.source_bytes", "文件集合或内容摘要不匹配")


@dataclass(frozen=True)
class ParseRequest:
    """单个翻译单元的已规范化分析请求。"""

    language: str
    tu_id: str
    profile_id: str
    mode: Mode
    argv: tuple[str, ...]
    view: InputView
    budget: ResourceBudget

    def __post_init__(self) -> None:
        text(self.language, "request.language")
        require_id(self.tu_id, "tu", "request.tu_id")
        require_id(self.profile_id, "profile", "request.profile_id")
        choice(self.mode, MODES, "request.mode")
        check(all(isinstance(argument, str) and "\0" not in argument for argument in self.argv),
              "request.argv", "须为已规范化字符串序列")


@dataclass(frozen=True)
class ParseResult:
    """单个翻译单元的输出。配置归并和跨记录校验由结构存储负责。"""

    tu_id: str
    profile_id: str
    backend: str
    mode: Mode
    coverage: Record
    symbols: tuple[Record, ...] = ()
    occurrences: tuple[Record, ...] = ()
    relations: tuple[Record, ...] = ()
    input_refs: tuple[str, ...] = ()
    diagnostics: tuple[Record, ...] = ()

    def __post_init__(self) -> None:
        require_id(self.tu_id, "tu", "parse.tu_id")
        require_id(self.profile_id, "profile", "parse.profile_id")
        text(self.backend, "parse.backend")
        choice(self.mode, MODES, "parse.mode")
        status = coverage(self.coverage, "parse.coverage")
        check(status not in {"skipped", "failed"} or not (self.symbols or self.occurrences or self.relations),
              "parse.coverage", "无可用分析时只能提供输入、覆盖与诊断")
        for file_id in self.input_refs:
            require_id(file_id, "file", "parse.input_refs")
        for row in self.symbols:
            validate_symbol(row)
        for row in self.occurrences:
            validate_occurrence(row)
            check(row["file_id"] in self.input_refs, "parse.occurrences", "位置不在翻译单元输入中")
        for row in self.relations:
            validate_relation(row, self.mode)
        for row in self.diagnostics:
            validate_diagnostic(row)
        check(all(row["profile_id"] == self.profile_id and row.get("tu_id") in (None, self.tu_id)
                  for group in (self.symbols, self.occurrences, self.relations, self.diagnostics) for row in group),
              "parse output", "跨配置或翻译单元的输出")

    def validate_for(self, request: ParseRequest) -> None:
        """校对输出与调用方请求的配置、翻译单元和模式。"""
        check((self.profile_id, self.tu_id, self.mode) == (request.profile_id, request.tu_id, request.mode),
              "parse output", "结果不属于指定请求")


@dataclass(frozen=True)
class IsolationCheck:
    """一个具体隔离边界的声明及其独立验证记录。"""

    domain: str
    mechanism: str
    status: IsolationState
    permissions: str
    verification_ref: str | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        choice(self.domain, ISOLATION_DOMAINS, "isolation.domain")
        text(self.mechanism, "isolation.mechanism")
        text(self.permissions, "isolation.permissions")
        choice(self.status, ("verified", "unverified", "failed", "unavailable"), "isolation.status")
        if self.status == "verified":
            text(self.verification_ref, "isolation.verification_ref")
        else:
            text(self.reason_code, "isolation.reason_code")


@dataclass(frozen=True)
class IsolationCapability:
    """按实际平台、架构及适用范围记录各项隔离的证据。"""

    platform: str
    architecture: str
    scope: str
    checks: tuple[IsolationCheck, ...]

    def __post_init__(self) -> None:
        for field in ("platform", "architecture", "scope"):
            text(getattr(self, field), f"isolation.{field}")
        check(len(self.checks) == len({item.domain for item in self.checks}), "isolation.checks", "隔离边界重复")

    @property
    def all_verified(self) -> bool:
        """仅判断声明是否齐全，验证行为由后续平台实现完成。"""
        return {item.domain for item in self.checks if item.status == "verified"} == ISOLATION_DOMAINS


@dataclass(frozen=True)
class ParserCapability:
    """解析后端的可用性、版本、语言与声明支持的操作。"""

    backend: str
    version: str | None
    languages: tuple[str, ...]
    operations: tuple[str, ...]
    isolation: IsolationCapability | None
    diagnostics: tuple[str, ...]
    availability: Literal["verified", "unverified", "unavailable"] = "unverified"
    verification_ref: str | None = None

    def __post_init__(self) -> None:
        text(self.backend, "parser.backend")
        if self.version is not None:
            text(self.version, "parser.version")
        for field in ("languages", "operations", "diagnostics"):
            for value in getattr(self, field):
                text(value, f"parser.{field}")
        choice(self.availability, ("verified", "unverified", "unavailable"), "parser.availability")
        if self.availability == "verified":
            check(self.version is not None and self.languages and self.operations,
                  "parser.availability", "已验证能力须声明版本、语言和操作")
            text(self.verification_ref, "parser.verification_ref")


@dataclass(frozen=True)
class WorkerReceipt:
    """工作进程的回执，独立于 ResultStore 的完整性收据。"""

    tu_id: str
    profile_id: str
    input_digest: str
    coverage: Record
    output_digest: str | None
    diagnostics: tuple[str, ...]

    def __post_init__(self) -> None:
        require_id(self.tu_id, "tu", "worker.tu_id")
        require_id(self.profile_id, "profile", "worker.profile_id")
        require_digest(self.input_digest, "worker.input_digest")
        status = coverage(self.coverage, "worker.coverage")
        if status in {"complete", "partial"}:
            require_digest(self.output_digest, "worker.output_digest")
        else:
            check(self.output_digest is None, "worker.output_digest", "无可用产物时须为 null")
        for message in self.diagnostics:
            text(message, "worker.diagnostics")

    def validate_for(self, request: ParseRequest) -> None:
        """拒绝属于其他请求或其他输入视图的回执。"""
        check((self.profile_id, self.tu_id, self.input_digest) ==
              (request.profile_id, request.tu_id, request.view.input_digest),
              "worker receipt", "回执未绑定指定请求")


class ParserAdapter(Protocol):
    """由真实后端实现探测和单翻译单元分析。"""

    def probe(self) -> ParserCapability: ...

    def parse(self, request: ParseRequest) -> ParseResult: ...


class Worker(Protocol):
    """由平台实现提供隔离探测、有界执行和回执。"""

    def probe(self, policy: Record) -> IsolationCapability: ...

    def run(self, request: ParseRequest, view: InputView, budget: ResourceBudget) -> WorkerReceipt: ...
