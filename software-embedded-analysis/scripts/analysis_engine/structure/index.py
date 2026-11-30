"""结构数据的只读、固定版本查询接口。"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from typing import TYPE_CHECKING, cast

from .bundles import RECORD_KIND, BundleRef, Tables, record_tables
from .identity import JSONValue, Record, require_id
from .models import RELATION_KINDS, RESOLUTIONS, choice

if TYPE_CHECKING:
    from .store import VerifiedBundle


class IndexView:
    """绑定一次已验证的结果及可选证据、派生版本。

    调用方收到记录副本。再次读取始终返回固定版本的数据。
    """

    def __init__(self, result: VerifiedBundle, evidence: VerifiedBundle | None = None,
                 claims: VerifiedBundle | None = None) -> None:
        self._result = result.ref
        self._profile_id = cast(str, result.data.manifest["profile_id"])
        self._evidence = None if evidence is None else evidence.ref
        self._claims = None if claims is None else claims.ref
        versions = (part for part in (result, evidence, claims) if part is not None)
        self._history_only = any(part.history_only for part in versions)
        self._tables: Tables = deepcopy(record_tables(result.data))
        for bundle in (evidence, claims):
            if bundle is not None:
                for name, table in record_tables(bundle.data).items():
                    self._tables[name].update(deepcopy(table))

    @property
    def result(self) -> BundleRef:
        return self._result

    @property
    def profile_id(self) -> str:
        return self._profile_id

    @property
    def evidence(self) -> BundleRef | None:
        return self._evidence

    @property
    def claims(self) -> BundleRef | None:
        return self._claims

    @property
    def history_only(self) -> bool:
        return self._history_only

    def get(self, kind: str, record_id: str) -> Record | None:
        """以类型和稳定 ID 查询记录，缺失时返回 None。"""
        choice(kind, RECORD_KIND, "index.kind")
        require_id(record_id, kind, "index.record_id")
        return deepcopy(self._tables[RECORD_KIND[kind]].get(record_id))

    def lookup(self, symbol_id: str) -> Record | None:
        return self.get("symbol", symbol_id)

    def query(self, record_kind: str, **matches: JSONValue) -> Iterator[Record]:
        """按记录的精确字段值筛选，按 ID 确定性遍历。"""
        choice(record_kind, RECORD_KIND, "index.kind")
        table = self._tables[RECORD_KIND[record_kind]]
        for record_id in sorted(table):
            row = table[record_id]
            if all(field in row and row[field] == value for field, value in matches.items()):
                yield deepcopy(row)

    def iter_relations(self, *, kind: str | None = None, resolution: str | None = None) -> Iterator[Record]:
        """读取该版本的结构与派生关系，可按关系类型和解析状态筛选。"""
        filters: dict[str, JSONValue] = {}
        if kind is not None:
            filters["kind"] = choice(kind, RELATION_KINDS, "relation.kind")
        if resolution is not None:
            filters["resolution"] = choice(resolution, RESOLUTIONS, "relation.resolution")
        return self.query("relation", **filters)
