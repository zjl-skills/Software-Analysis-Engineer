"""用固定输入验证 V2.1-A 的模型契约和稳定 ID。"""

from __future__ import annotations

import sys
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import cast

from test_v1 import SKILL

sys.path.insert(0, str(SKILL / "scripts"))

from analysis_engine.structure import ContractError, Shard, tu_output_digests
from analysis_engine.structure import identity as keys
from analysis_engine.structure.adapters import (
    InputView, IsolationCapability, IsolationCheck, ParseRequest, ParseResult,
    ParserCapability, ResourceBudget, WorkerReceipt,
)
from analysis_engine.structure.identity import JSONValue, Record
from analysis_engine.structure.models import (
    aggregate_coverage, coverage, normalize_record, reproducibility, validate_evidence, validate_relation,
)


RULE = "fixture-rules-1"
SOURCES = {
    "src/main.c": b"int a(void) { return b(); }\n",
    "src/worker.c": b"int b(void) { return a(); }\n",
}


def state(status: str) -> Record:
    return {"status": status, "reason_codes": [] if status == "complete" else ["fixture_gap"]}


def reference(kind: str, identifier: JSONValue) -> Record:
    return {"kind": kind, "id": identifier}


def for_shard(kind: str, rows: list[Record]) -> Shard:
    return Shard(kind + ".json", kind, tuple(rows))


class ContractFixture:
    """人工整理的契约输入，仅用于模型和存储测试。"""

    def __init__(self, *, states: tuple[str, str] = ("complete", "complete"), mode: str = "semantic",
                 variant: str = "base", arguments: tuple[str, ...] = ("-std=c11",)) -> None:
        self.mode = mode
        self.parser: Record = {"backend": "fixed-contract-input", "version": "fixture-1"}
        self.files = [self._file(path, raw) for path, raw in SOURCES.items()]
        self.entries = [self._entry(path, arguments) for path in SOURCES]
        semantic_entries = [(str(row["path"]), str(row["entry_digest"])) for row in self.entries]
        configuration = keys.config_digest("app", variant, mode, "test-target", {}, semantic_entries)
        self.profile_id = keys.profile_id(configuration)
        self.units = [self._unit(file, entry, status) for file, entry, status in zip(self.files, self.entries, states)]
        self.profile: Record = {
            "profile_id": self.profile_id, "target_id": "app", "variant_id": variant,
            "mode": mode, "target_triple": "test-target", "toolchain_config": {},
            "entries": self.entries, "config_digest": configuration, "tu_ids": [row["tu_id"] for row in self.units],
        }
        self.symbols = [self.symbol("a", unit=0), self.symbol("b", unit=1), self.symbol("Base::invoke", "method", unit=0)]
        self.locations = []
        for index, unit in enumerate(self.units):
            if coverage(unit["coverage"]) in {"complete", "partial"}:
                self.locations.append(self.occurrence(index, self.symbols[index]))
        if not self.locations:
            self.symbols = []
        elif mode == "syntax":
            usable = {row["tu_id"] for row in self.locations}
            self.symbols = [row for row in self.symbols if row["tu_id"] in usable]
        self.inputs: Record = {
            "files": [row["file_id"] for row in self.files], "candidate_paths": list(SOURCES),
            "tool_resources": [], "include_context": [], "non_file_inputs": {},
        }
        self.coverage = state(aggregate_coverage(states))

    @staticmethod
    def _file(path: str, raw: bytes) -> Record:
        content = keys.sha256(raw)
        return {"file_id": keys.file_id("project", path, content), "path": path, "origin": "project", "sha256": content}

    @staticmethod
    def _entry(path: str, arguments: tuple[str, ...]) -> Record:
        argv: list[JSONValue] = list(arguments)
        digest = keys.argv_digest(argv)
        return {"path": path, "cwd": ".", "tool_mode": "c", "argv": argv, "argv_digest": digest,
                "entry_digest": keys.entry_digest(".", path, "c", digest)}

    def _unit(self, file: Record, entry: Record, status: str) -> Record:
        return {
            "tu_id": keys.tu_id(self.profile_id, str(entry["path"]), str(entry["entry_digest"])),
            "profile_id": self.profile_id, "file_id": file["file_id"], "argv_digest": entry["argv_digest"],
            "entry_digest": entry["entry_digest"], "input_refs": [file["file_id"]], "artifact_digest": None,
            "mode": self.mode, "backend": self.parser["backend"], "coverage": state(status),
        }

    def symbol(self, name: str, kind: str = "function", *, unit: int = 0, local: bool = False) -> Record:
        tu = self.units[unit]["tu_id"]
        scoped = local or self.mode == "syntax"
        entity: JSONValue = [tu, name, "anchor"] if scoped else ["usr", name]
        row: Record = {
            "symbol_id": keys.symbol_id(self.profile_id, self.mode, "c", self.parser, entity),
            "profile_id": self.profile_id, "language": "c", "kind": kind, "name": name,
            "qualified_name": name, "signature": "int (void)", "linkage": "internal" if local else "external",
            "identity_kind": "syntax" if self.mode == "syntax" else ("internal" if local else "usr"),
            "entity_key": entity,
        }
        if scoped:
            row["tu_id"] = tu
        return row

    def occurrence(self, unit: int, symbol: Record, *, start: int = 12, role: str = "call_site") -> Record:
        row: Record = {
            "profile_id": self.profile_id, "tu_id": self.units[unit]["tu_id"], "file_id": self.files[unit]["file_id"],
            "symbol_id": symbol["symbol_id"], "role": role, "macro_position": "none",
            "range": {"start": start, "end": start + 1, "line": 1, "column": start + 1},
        }
        row["occurrence_id"] = keys.occurrence_id(row)
        return row

    def edge(self, *, index: int = 0, dispatch: str = "indirect", target: Record | None = None,
             candidate: Record | None = None) -> Record:
        site = self.locations[index]["occurrence_id"]
        caller = self.locations[index]["symbol_id"]
        static = None if target is None else reference("symbol", target["symbol_id"])
        basis: Record = {"kind": "unknown", "occurrence_ids": [site], "reason_code": "no_dynamic_target"}
        resolution = "unresolved"
        reason: JSONValue = "no_dynamic_target"
        dynamic: Record | None = None
        if dispatch in {"virtual", "indirect"}:
            if candidate is None:
                dynamic = {"items": [], "completeness": "unknown", "scope": "本翻译单元",
                           "limit_codes": ["unknown_target"]}
                if static is not None:
                    basis = {"kind": "direct_observation", "method": "ast", "occurrence_ids": [site]}
            else:
                resolution, reason = "candidate", None
                dynamic = {"items": [{"ref": reference("symbol", candidate["symbol_id"]), "occurrence_ids": [site]}],
                           "completeness": "complete", "scope": "局部常量初始化", "limit_codes": []}
                basis = {"kind": "static_inference", "occurrence_ids": [site], "rule_id": "local",
                         "rule_version": RULE, "relation_refs": [], "limit_codes": []}
        elif dispatch == "direct" and static is not None:
            basis = {"kind": "direct_observation", "method": "ast", "occurrence_ids": [site]}
            resolution, reason = "resolved", None
        row: Record = {
            "profile_id": self.profile_id, "kind": "calls", "source": reference("symbol", caller),
            "site_ids": [site], "resolution": resolution, "reason_code": reason,
            "basis": basis, "dispatch": dispatch, "static_target": static, "dynamic_candidates": dynamic,
        }
        row = normalize_record("relations", row)
        row["relation_id"] = keys.relation_id(row, RULE)
        return row

    def manifest(self, request: str, plan: str, decision: str = "D001", *, version: str = "1.0",
                 reproducible: bool = True) -> Record:
        return {
            "bundle_kind": "result", "schema_version": version, "producer_version": "fixture-a",
            "parser_version": self.parser, "rule_version": RULE, "profile_id": self.profile_id,
            "decision_id": decision, "request_digest": request, "plan_digest": plan, "required_features": [],
            "input": self.inputs, "input_digest": keys.input_digest(self.profile_id, self.inputs),
            "coverage": self.coverage, "reproducibility": {
                "status": "verified" if reproducible else "unproven",
                "reason_codes": [] if reproducible else ["non_file_inputs_unproven"],
            },
        }

    def shards(self, edges: list[Record] | None = None) -> tuple[Shard, ...]:
        if edges is None:
            edges = [self.edge(index=index, dispatch="indirect" if self.mode == "semantic" else "unknown")
                     for index in range(len(self.locations))]
        units = deepcopy(self.units)
        output = (
            for_shard("profiles", [self.profile]), for_shard("files", self.files), for_shard("translation_units", units),
            for_shard("symbols", self.symbols), for_shard("occurrences", self.locations), for_shard("relations", edges),
        )
        digests = tu_output_digests(output)
        for unit in units:
            if coverage(unit["coverage"]) in {"complete", "partial"}:
                unit["artifact_digest"] = digests[str(unit["tu_id"])]
        return output


def runtime_evidence(profile_id: str, result_id: str, *, status: str = "unverified",
                     provenance: str = "unknown_origin", purpose: str = "runtime_fact") -> Record:
    """固定信任状态输入，不代表实际采集或来源验证。"""
    proven = provenance != "unknown_origin"
    row: Record = {
        "result_id": result_id, "profile_id": profile_id, "decision_id": "D001", "occurrence_id": None,
        "evidence_type": "runtime_log", "purpose": purpose, "evidence_status": status,
        "authorization_ref": "fixture authorization" if status == "verified" else None,
        "raw_sha256": None if status == "missing" else keys.sha256(b"fixture log"),
        "byte_integrity": "missing" if status == "missing" else "match", "provenance_kind": provenance,
        "provenance_status": "verified" if proven else "unverified",
        "event_support": "supported" if proven else "unassessed",
        "runtime_context": None if status == "missing" else {
            "record_ref": "fixture log", "locator": "line:1", "observation_source": "fixture",
            "run_id": "fixture run", "environment_id": "fixture env", "build_id": "fixture build",
            "profile_id": profile_id, "test_conditions": "fixture", "observed_at": "2026-01-01T00:00:00Z",
            "provenance_ref": "fixture provenance" if proven else None, "event_key": "fixture event",
        },
    }
    row["evidence_id"] = keys.evidence_id(row)
    return row


class IdentityTests(unittest.TestCase):
    def test_fixed_file_vector(self) -> None:
        fixture = Path(__file__).with_name("fixtures") / "v21/contracts/identity-v1.json"
        vector = keys.read_json(fixture.read_bytes())
        expected = cast(Record, cast(Record, vector)["file"])
        content = keys.sha256(bytes.fromhex(str(expected["bytes_hex"])))
        self.assertEqual(content, expected["sha256"])
        self.assertEqual(keys.file_id(str(expected["origin"]), str(expected["path"]), content), expected["file_id"])

    def test_canonical_json_round_trip_and_key_order(self) -> None:
        row: Record = {"例": [True, None, -1], "a": "\n"}
        encoded = keys.canonical_json(row)
        self.assertEqual(encoded.decode("utf-8"), '{"a":"\\n","例":[true,null,-1]}')
        self.assertEqual(keys.canonical_json(keys.read_json(encoded)), encoded)
        self.assertEqual(keys.canonical_json(dict(reversed(list(row.items())))), encoded)

    def test_canonical_json_rejects_invalid_numbers_keys_and_unicode(self) -> None:
        for raw in (b'{"a":1,"a":2}', b"1.5", b"NaN", b'"\\ud800"', b"\xef\xbb\xbf{}"):
            with self.subTest(raw=raw), self.assertRaises(ContractError):
                keys.read_json(raw)
        for value in ({1: "numeric key"}, {"value": 1.5}, {"value": "\ud800"}):
            with self.subTest(value=value), self.assertRaises(ContractError):
                keys.canonical_json(value)

    def test_ids_capture_changes_and_preserve_semantic_order(self) -> None:
        old = ContractFixture(arguments=("-DVALUE=1", "-DVALUE=2"))
        new = ContractFixture(arguments=("-DVALUE=2", "-DVALUE=1"))
        self.assertNotEqual(old.profile_id, new.profile_id)
        self.assertNotEqual(old.units[0]["tu_id"], new.units[0]["tu_id"])
        self.assertNotEqual(old.symbols[0]["symbol_id"], new.symbols[0]["symbol_id"])
        raw = keys.sha256(b"unchanged")
        self.assertNotEqual(keys.file_id("project", "a.c", raw), keys.file_id("project", "b.c", raw))
        local_a, local_b = old.symbol("helper", unit=0, local=True), old.symbol("helper", unit=1, local=True)
        self.assertNotEqual(local_a["symbol_id"], local_b["symbol_id"])
        self.assertNotEqual(
            keys.symbol_id(old.profile_id, old.mode, "c", old.parser, ["usr", "f(int)"]),
            keys.symbol_id(old.profile_id, old.mode, "c", old.parser, ["usr", "f(double)"]),
        )


class RelationModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sample = ContractFixture()

    def test_direct_and_virtual_static_targets_are_independent(self) -> None:
        direct = self.sample.edge(dispatch="direct", target=self.sample.symbols[1])
        virtual = self.sample.edge(dispatch="virtual", target=self.sample.symbols[2])
        validate_relation(direct, "semantic")
        validate_relation(virtual, "semantic")
        self.assertEqual(direct["resolution"], "resolved")
        self.assertEqual(virtual["resolution"], "unresolved")
        self.assertIsNotNone(virtual["static_target"])
        self.assertEqual(cast(Record, virtual["dynamic_candidates"])["items"], [])

    def test_single_dynamic_candidate_stays_candidate(self) -> None:
        edge = self.sample.edge(candidate=self.sample.symbols[1])
        validate_relation(edge, "semantic")
        self.assertEqual(edge["resolution"], "candidate")
        self.assertIsNone(edge["static_target"])
        self.assertEqual(cast(Record, edge["dynamic_candidates"])["completeness"], "complete")
        edge["resolution"] = "resolved"
        with self.assertRaisesRegex(ContractError, "动态候选"):
            validate_relation(edge, "semantic")

    def test_invalid_call_alternatives_are_rejected(self) -> None:
        source = self.sample.edge(dispatch="direct", target=self.sample.symbols[1])
        for overrides in (
            {"dynamic_candidates": cast(Record, self.sample.edge()["dynamic_candidates"])},
            {"static_target": None}, {"resolution": "certain"}, {"basis": "ast"},
            {"site_ids": []}, {"target": None}, {"unexpected": True},
            {"basis": {"kind": "direct_observation", "method": "ast", "occurrence_ids": [],
                       "rule_version": RULE}},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ContractError):
                validate_relation({**source, **overrides}, "semantic")
        with self.assertRaisesRegex(ContractError, "语法"):
            validate_relation(source, "syntax")

    def test_partial_and_unknown_candidate_fields_are_strict(self) -> None:
        source = self.sample.edge(candidate=self.sample.symbols[1])
        choices = cast(Record, source["dynamic_candidates"])
        for overrides in ({"items": []}, {"completeness": "unknown"}, {"completeness": "partial"},
                          {"items": cast(list[JSONValue], choices["items"]) * 2}):
            with self.subTest(overrides=overrides), self.assertRaises(ContractError):
                validate_relation({**source, "dynamic_candidates": {**choices, **overrides}}, "semantic")
        choices.update({"completeness": "partial", "limit_codes": ["incomplete_aliases"]})
        validate_relation(source, "semantic")
        unresolved = self.sample.edge()
        unresolved["reason_code"] = None
        with self.assertRaisesRegex(ContractError, "reason_code"):
            validate_relation(unresolved, "semantic")

    def test_non_call_requires_typed_endpoint_and_no_dispatch(self) -> None:
        call = self.sample.edge(dispatch="direct", target=self.sample.symbols[1])
        relation = {key: value for key, value in call.items()
                    if key not in {"dispatch", "static_target", "dynamic_candidates"}}
        relation.update({"kind": "references", "target": call["static_target"], "candidate_set": None})
        validate_relation(relation, "semantic")
        with self.assertRaisesRegex(ContractError, "未知字段"):
            validate_relation({**relation, "dispatch": "direct"}, "semantic")
        with self.assertRaisesRegex(ContractError, "file ID"):
            validate_relation({**relation, "target": reference("file", self.sample.symbols[0]["symbol_id"])}, "semantic")

    def test_semantic_coverage_independent_of_dynamic_binding_and_reproducibility(self) -> None:
        self.assertEqual(coverage(self.sample.coverage), "complete")
        self.assertEqual(self.sample.edge()["resolution"], "unresolved")
        self.assertEqual(reproducibility({"status": "unproven", "reason_codes": ["clock"]}), "unproven")
        for states, expected in (((), "skipped"), (("skipped", "skipped"), "skipped"),
                                 (("failed", "skipped"), "failed"), (("complete", "failed"), "partial"),
                                 (("partial", "skipped"), "partial"), (("complete", "complete"), "complete")):
            with self.subTest(states=states):
                self.assertEqual(aggregate_coverage(states), expected)


class EvidenceModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = ContractFixture().profile_id
        self.result_id = keys.stable_id("result", ["fixture only"])

    def test_unknown_source_with_matching_bytes_cannot_be_runtime_fact(self) -> None:
        row = runtime_evidence(self.profile, self.result_id)
        validate_evidence(row)
        self.assertEqual(row["byte_integrity"], "match")
        with self.assertRaisesRegex(ContractError, "来源"):
            validate_evidence({**row, "evidence_status": "verified", "authorization_ref": "fixture"})

    def test_missing_unverified_verified_and_stale_remain_separate(self) -> None:
        for status in ("missing", "unverified", "stale"):
            validate_evidence(runtime_evidence(self.profile, self.result_id, status=status))
        for provenance in ("controlled_capture", "user_supplied"):
            verified = runtime_evidence(self.profile, self.result_id, status="verified", provenance=provenance)
            validate_evidence(verified)
            for delta in ({"event_support": "contradicted"}, {"provenance_status": "unverified"},
                          {"byte_integrity": "mismatch"}, {"authorization_ref": None},
                          {"runtime_context": {**cast(Record, verified["runtime_context"]),
                                               "profile_id": ContractFixture(variant="other").profile_id}}):
                with self.subTest(delta=delta), self.assertRaises(ContractError):
                    validate_evidence({**verified, **delta})

    def test_runtime_document_statement_does_not_claim_event_truth(self) -> None:
        row = runtime_evidence(self.profile, self.result_id, status="verified", purpose="record_statement")
        validate_evidence(row)
        self.assertEqual(row["provenance_kind"], "unknown_origin")
        self.assertEqual(row["event_support"], "unassessed")


class AdapterContractTests(unittest.TestCase):
    def test_requests_receipts_and_unverified_platform_description(self) -> None:
        sample = ContractFixture()
        view = InputView(keys.input_digest(sample.profile_id, sample.inputs), "fixture only",
                         tuple((str(row["path"]), str(row["sha256"])) for row in sample.files))
        budget = ResourceBudget(1, 1, 1024, 0, 512, 1)
        request = ParseRequest("c", str(sample.units[0]["tu_id"]), sample.profile_id, "semantic", ("-std=c11",), view, budget)
        self.assertEqual(request.view, view)
        isolate = IsolationCapability("fixture", "fixture", "无执行", (
            IsolationCheck("network", "待检验", "unverified", "待检验", reason_code="not_executed"),
        ))
        parser = ParserCapability("fixture", None, ("c",), (), isolate, ("没有探测",))
        self.assertIsNone(parser.version)
        self.assertFalse(isolate.all_verified)
        receipt = WorkerReceipt(request.tu_id, request.profile_id, view.input_digest, state("skipped"), None, ("没有执行",))
        self.assertEqual(coverage(receipt.coverage), "skipped")
        result = ParseResult(request.tu_id, request.profile_id, parser.backend, request.mode, state("skipped"))
        receipt.validate_for(request)
        result.validate_for(request)
        self.assertEqual(result.relations, ())

    def test_budget_proof_and_failed_output_reject_invalid_combinations(self) -> None:
        sample = ContractFixture()
        unit = str(sample.units[0]["tu_id"])
        with self.assertRaises(ContractError):
            ResourceBudget(0, 1, 1, 0, 1, 1)
        with self.assertRaises(ContractError):
            IsolationCheck("network", "fixture", "verified", "fixture")
        with self.assertRaises(ContractError):
            WorkerReceipt(unit, sample.profile_id, keys.sha256(b"fixture"), state("partial"), None, ())
        with self.assertRaises(ContractError):
            ParseResult(unit, sample.profile_id, "fixture", "semantic", state("failed"), relations=(sample.edge(),))
        with self.assertRaisesRegex(ContractError, "verification_ref"):
            ParserCapability("fixture", "1", ("c",), ("symbols",), None, (), availability="verified")

    def test_adapter_input_bytes_and_receipt_binding_are_verified(self) -> None:
        sample = ContractFixture()
        files = tuple((str(row["path"]), str(row["sha256"])) for row in sample.files)
        view = InputView(keys.input_digest(sample.profile_id, sample.inputs), "fixture", files,
                         source_bytes=tuple(SOURCES.items()))
        budget = ResourceBudget(1, 1, 1024, 0, 512, 1, max_files=2)
        request = ParseRequest("c", str(sample.units[0]["tu_id"]), sample.profile_id, "semantic", ("-std=c11",), view, budget)
        with self.assertRaisesRegex(ContractError, "内容摘要"):
            replace(view, source_bytes=(("src/main.c", b"wrong bytes"),))
        wrong = WorkerReceipt(request.tu_id, sample.profile_id, keys.sha256(b"other inputs"), state("skipped"), None, ())
        with self.assertRaisesRegex(ContractError, "未绑定"):
            wrong.validate_for(request)
        result = ParseResult(request.tu_id, sample.profile_id, "fixture", "semantic", state("complete"),
                             symbols=(sample.symbols[0],), occurrences=(sample.locations[0],),
                             relations=(sample.edge(),), input_refs=(str(sample.files[0]["file_id"]),))
        result.validate_for(request)
        with self.assertRaisesRegex(ContractError, "跨配置"):
            replace(result, profile_id=ContractFixture(variant="other").profile_id)
