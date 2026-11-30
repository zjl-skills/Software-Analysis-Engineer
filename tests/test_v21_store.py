"""在实际目录与 V1 运行记录上验收结构发布和历史读取。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from typing import cast

from test_v1 import CLIHarness, SKILL
from test_v21_models import ContractFixture, RULE, SOURCES, for_shard, reference, runtime_evidence

from analysis_engine.structure import (
    BundleData, BundleRef, ContractError, MigrationOutput, RequestBinding, ResultStore, Shard, VerifiedBundle,
)
from analysis_engine.structure import identity as keys
from analysis_engine.structure.identity import Record
from analysis_engine.structure.models import coverage


def bundle_folder(run: Path, ref: BundleRef) -> Path:
    buckets = {"result": "results", "evidence-set": "evidence", "claim-set": "claims"}
    parent = run / "structure" / buckets[ref.kind]
    if ref.kind != "result":
        parent /= ref.result_id.replace(":", "-", 1)
    return parent / ref.bundle_id.replace(":", "-", 1)


def snapshot(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


def revise_schema(source: BundleData) -> MigrationOutput:
    manifest = {**source.manifest, "schema_version": "1.1"}
    return MigrationOutput(manifest, source.shards, {})


def shared_header() -> bytes:
    return b"struct shared { int value; };\n"


class ResultStoreTests(CLIHarness, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for path, data in SOURCES.items():
            self.write(path, data)
        self.write("src/shared.h", shared_header())
        self.scan()
        self.confirm()
        self.store = ResultStore(self.run_dir)
        self.sample = ContractFixture()
        self.request = self.store.prepare_request(self.sample.profile, ["src"], {})

    def manifest(self, *, sample: ContractFixture | None = None, version: str = "1.0",
                 reproducible: bool = True) -> Record:
        return (sample or self.sample).manifest(self.request.request_digest, self.request.plan_digest,
                                               self.request.decision_id, version=version, reproducible=reproducible)

    def submit(self) -> VerifiedBundle:
        self.store.confirm_request(self.request)
        return self.store.publish(self.store.stage(self.manifest(), self.sample.shards()))

    @staticmethod
    def set_manifest(base: VerifiedBundle, kind: str, previous: str | None = None,
                     evidence_set_id: str | None = None) -> Record:
        row: Record = {
            "bundle_kind": kind, "schema_version": "1.0", "profile_id": base.data.manifest["profile_id"],
            "decision_id": base.data.manifest["decision_id"], "rule_version": RULE, "required_features": [],
            "result_id": base.ref.result_id,
        }
        if kind == "evidence-set":
            row["previous_evidence_set_id"] = previous
        else:
            row["previous_claim_set_id"] = previous
            row["evidence_set_id"] = evidence_set_id
        return row

    def add_evidence(self, base: VerifiedBundle, rows: list[Record], previous: str | None = None) -> VerifiedBundle:
        return self.store.publish(self.store.stage(self.set_manifest(base, "evidence-set", previous),
                                                   [for_shard("evidence", rows)]))

    def claim(self, base: VerifiedBundle, evidence: VerifiedBundle, entry: Record, *,
              claim_type: str = "unknown", event_key: str = "fixture event") -> Record:
        row: Record = {
            "result_id": base.ref.result_id, "profile_id": base.data.manifest["profile_id"], "claim_type": claim_type,
            "statement": "固定输入中的事件核对", "relation_refs": [], "evidence_ids": [entry["evidence_id"]],
            "limit_codes": ["fixture_only"], "reason_code": "missing_run" if claim_type == "unknown" else None,
        }
        if claim_type == "runtime_fact":
            row["event_key"] = event_key
        row["claim_id"] = keys.claim_id(row, evidence.ref.bundle_id)
        return row

    def add_claims(self, base: VerifiedBundle, evidence: VerifiedBundle, rows: list[Record],
                   previous: str | None = None) -> VerifiedBundle:
        manifest = self.set_manifest(base, "claim-set", previous, evidence.ref.bundle_id)
        return self.store.publish(self.store.stage(manifest, [for_shard("claims", rows)]))

    def test_unconfirmed_request_rejected_then_identical_publication_reuses_exact_id(self) -> None:
        stage = self.store.stage(self.manifest(), self.sample.shards())
        with self.assertRaisesRegex(ContractError, "尚未确认"):
            self.store.publish(stage)
        self.assertFalse(bundle_folder(self.run_dir, stage.ref).exists())
        self.store.confirm_request(self.request)
        first = self.store.publish(stage)
        initial = snapshot(bundle_folder(self.run_dir, first.ref))
        repeated = self.store.publish(self.store.stage(self.manifest(), reversed(self.sample.shards())))
        self.assertEqual(first.ref, repeated.ref)
        self.assertEqual(first.manifest_sha256, repeated.manifest_sha256)
        self.assertEqual(initial, snapshot(bundle_folder(self.run_dir, first.ref)))
        self.assertEqual(keys.sha256(initial["manifest.json"]), first.manifest_sha256)
        receipt = cast(Record, keys.read_json(initial["receipt.json"]))
        self.assertEqual(receipt["manifest_sha256"], first.manifest_sha256)
        for raw in cast(list[Record], first.data.manifest["shards"]):
            self.assertEqual(raw["sha256"], keys.sha256(initial[str(raw["name"])]))

    def test_canonical_order_is_stable_across_input_lists_and_shard_order(self) -> None:
        stage = self.store.stage(self.manifest(), self.sample.shards())
        changed = deepcopy(self.sample)
        changed.entries.reverse()
        changed.files.reverse()
        changed.symbols.reverse()
        changed.profile["tu_ids"] = list(reversed(cast(list[str], changed.profile["tu_ids"])))
        changed.inputs["files"] = list(reversed(cast(list[str], changed.inputs["files"])))
        changed.inputs["candidate_paths"] = list(reversed(cast(list[str], changed.inputs["candidate_paths"])))
        other = self.store.stage(self.manifest(sample=changed), reversed(changed.shards()))
        self.assertEqual(other.ref, stage.ref)
        self.assertEqual(other.files, stage.files)

    def test_shared_header_symbols_and_local_identities_survive_multiple_shards(self) -> None:
        sample = self.sample
        shared = sample._file("src/shared.h", shared_header())
        sample.files.append(shared)
        for unit in sample.units:
            cast(list[str], unit["input_refs"]).append(str(shared["file_id"]))
        cast(list[str], sample.inputs["files"]).append(str(shared["file_id"]))
        cast(list[str], sample.inputs["candidate_paths"]).append("src/shared.h")
        named = [sample.symbol(name, kind) for name, kind in (
            ("shared", "struct"), ("f(int)", "function"), ("f(double)", "function"),
            ("Box<T>", "template"), ("Box<int>", "specialization"),
        )]
        local = [sample.symbol("helper", unit=unit, local=True) for unit in range(2)]
        anonymous = sample.symbol("匿名", "struct", unit=1, local=True)
        anonymous["identity_kind"] = "anonymous"
        sample.symbols.extend([*named, *local, anonymous])
        for unit in range(2):
            location = sample.occurrence(unit, named[0], start=0, role="definition")
            location["file_id"] = shared["file_id"]
            location["occurrence_id"] = keys.occurrence_id(location)
            sample.locations.append(location)
        edges = [sample.edge(index=0), sample.edge(index=1)]
        shards = [shard for shard in sample.shards(edges) if shard.kind != "symbols"]
        shards.extend((Shard("symbols-global.json", "symbols", tuple(sample.symbols[:-3])),
                       Shard("symbols-local.json", "symbols", tuple(sample.symbols[-3:]))))
        self.store.confirm_request(self.request)
        result = self.store.publish(self.store.stage(self.manifest(), shards))
        view = self.store.open_view(sample.profile_id, result.ref.result_id)
        self.assertEqual(len(list(view.query("symbol", name="helper"))), 2)
        seen = list(view.query("occurrence", file_id=shared["file_id"], symbol_id=named[0]["symbol_id"]))
        self.assertEqual({row["tu_id"] for row in seen}, {row["tu_id"] for row in sample.units})
        self.assertEqual(len(list(view.query("symbol", kind="specialization"))), 1)
        self.assertEqual(len(list(view.query("symbol", identity_kind="anonymous"))), 1)

    def test_derived_module_and_rule_relationships_keep_base_scope(self) -> None:
        base = self.submit()
        base_relation = next(base.data.records("relations"))
        groups: list[Record] = []
        mapping = keys.sha256(b"confirmed module grouping")
        for tag in ("source", "target"):
            groups.append({"profile_id": self.sample.profile_id, "module_key": tag, "label": tag,
                           "mapping_digest": mapping, "module_id": keys.module_id(self.sample.profile_id, tag, mapping)})
        edge: Record = {
            "profile_id": self.sample.profile_id, "kind": "module_depends_on",
            "source": reference("module", groups[0]["module_id"]), "target": reference("module", groups[1]["module_id"]),
            "site_ids": base_relation["site_ids"], "resolution": "resolved", "candidate_set": None, "reason_code": None,
            "basis": {"kind": "static_inference", "rule_id": "fixture-derived", "rule_version": RULE,
                      "occurrence_ids": [], "relation_refs": [{"origin": "base", "relation_id": base_relation["relation_id"]}],
                      "limit_codes": []},
        }
        edge["relation_id"] = keys.relation_id(edge, RULE, base.ref.result_id)
        manifest = self.set_manifest(base, "claim-set")
        derived = self.store.publish(self.store.stage(manifest, [for_shard("modules", groups), for_shard("relations", [edge])]))
        self.assertEqual(len(list(self.store.open_view(self.sample.profile_id, base.ref.result_id).iter_relations())), 2)
        view = self.store.open_view(self.sample.profile_id, base.ref.result_id, claim_set_id=derived.ref.bundle_id)
        self.assertEqual(list(view.iter_relations(kind="module_depends_on")), [edge])
        self.assertEqual(view.get("module", str(groups[0]["module_id"])), groups[0])

    def test_analysis_is_complete_with_all_indirect_calls_unresolved_and_missing_evidence(self) -> None:
        base = self.submit()
        entry = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="missing")
        evidence = self.add_evidence(base, [entry])
        view = self.store.open_view(self.sample.profile_id, base.ref.result_id, evidence_set_id=evidence.ref.bundle_id)
        edges = list(view.iter_relations(kind="calls"))
        self.assertEqual(len(edges), 2)
        self.assertEqual(coverage(base.data.manifest["coverage"]), "complete")
        self.assertTrue(all(row["resolution"] == "unresolved" and row["dispatch"] == "indirect" for row in edges))
        self.assertEqual(view.get("evidence", str(entry["evidence_id"])), entry)
        self.assertEqual(entry["evidence_status"], "missing")

    def test_partial_result_can_have_resolved_relation_and_verified_source(self) -> None:
        sample = ContractFixture(states=("complete", "skipped"))
        edges = [sample.edge(dispatch="direct", target=sample.symbols[1])]
        self.store.confirm_request(self.request)
        base = self.store.publish(self.store.stage(self.manifest(sample=sample), sample.shards(edges)))
        observation = self.read("src/main.c")
        entry: Record = {
            "result_id": base.ref.result_id, "decision_id": "D001", "profile_id": sample.profile_id,
            "occurrence_id": sample.locations[0]["occurrence_id"], "evidence_type": "source_excerpt",
            "purpose": "source_fact", "evidence_status": "verified", "raw_sha256": observation["sha256"],
            "observation": observation["id"], "locator": "line:1", "quote": "return b();",
            "authorization_ref": self.request.request_digest,
        }
        entry["evidence_id"] = keys.evidence_id(entry)
        proof = self.add_evidence(base, [entry])
        claim = self.claim(base, proof, entry, claim_type="confirmed_fact")
        self.assertEqual(self.add_claims(base, proof, [claim]).data.shards[0].records[0]["claim_type"], "confirmed_fact")
        view = self.store.open_view(sample.profile_id, base.ref.result_id, evidence_set_id=proof.ref.bundle_id)
        self.assertEqual(coverage(base.data.manifest["coverage"]), "partial")
        self.assertEqual([row["resolution"] for row in view.iter_relations()], ["resolved"])
        self.assertEqual(cast(Record, view.get("evidence", str(entry["evidence_id"])))["evidence_status"], "verified")
        wrong = {**entry, "raw_sha256": keys.sha256(b"other source version")}
        wrong["evidence_id"] = keys.evidence_id(wrong)
        with self.assertRaisesRegex(ContractError, "文件版本不一致"):
            self.add_evidence(base, [wrong], proof.ref.bundle_id)

    def test_mutual_calls_are_not_hash_cycles(self) -> None:
        self.store.confirm_request(self.request)
        edges = [self.sample.edge(index=0, dispatch="direct", target=self.sample.symbols[1]),
                 self.sample.edge(index=1, dispatch="direct", target=self.sample.symbols[0])]
        base = self.store.publish(self.store.stage(self.manifest(), self.sample.shards(edges)))
        view = self.store.open_view(self.sample.profile_id, base.ref.result_id)
        stored = list(view.iter_relations(kind="calls", resolution="resolved"))
        endpoints = {(cast(Record, edge["source"])["id"], cast(Record, edge["static_target"])["id"]) for edge in stored}
        symbol_a, symbol_b = (row["symbol_id"] for row in self.sample.symbols[:2])
        self.assertEqual(endpoints, {(symbol_a, symbol_b), (symbol_b, symbol_a)})

    def test_self_reference_and_dependency_cycle_rejected_before_hashing_result(self) -> None:
        edges = [self.sample.edge(dispatch="direct", target=self.sample.symbols[1]),
                 self.sample.edge(index=1, dispatch="direct", target=self.sample.symbols[0])]
        rows: list[Record] = []
        for index, edge in enumerate(edges):
            row: Record = {key: value for key, value in edge.items()
                           if key not in {"dispatch", "static_target", "dynamic_candidates"}}
            row.update({
                "kind": "references", "target": edge["static_target"], "candidate_set": None,
                "basis": {"kind": "static_inference", "rule_id": "fixture", "rule_version": RULE,
                          "occurrence_ids": [], "limit_codes": [],
                          "relation_refs": [{"origin": "base", "relation_id": edges[1 - index]["relation_id"]}]},
            })
            rows.append(row)
        with self.assertRaisesRegex(ContractError, "循环哈希"):
            self.store.stage(self.manifest(), self.sample.shards(rows))
        cast(Record, rows[0]["basis"])["relation_refs"] = [{"origin": "base", "relation_id": rows[0]["relation_id"]}]
        with self.assertRaisesRegex(ContractError, "自引用"):
            self.store.stage(self.manifest(), self.sample.shards(rows))

    def test_dangling_reference_and_cross_profile_record_are_rejected(self) -> None:
        edge = self.sample.edge(dispatch="direct", target=self.sample.symbols[1])
        edge["static_target"] = reference("symbol", keys.stable_id("symbol", ["unknown"]))
        with self.assertRaisesRegex(ContractError, "引用不存在"):
            self.store.stage(self.manifest(), self.sample.shards([edge]))
        self.sample.symbols[0]["profile_id"] = ContractFixture(variant="alternate").profile_id
        with self.assertRaisesRegex(ContractError, "跨配置"):
            self.store.stage(self.manifest(), self.sample.shards())

    def test_append_evidence_preserves_base_bytes_and_fixed_historical_reads(self) -> None:
        base = self.submit()
        base_path = bundle_folder(self.run_dir, base.ref)
        before = snapshot(base_path)
        first_record = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="missing")
        e1 = self.add_evidence(base, [first_record])
        c1_row = self.claim(base, e1, first_record)
        c1 = self.add_claims(base, e1, [c1_row])
        old_evidence = snapshot(bundle_folder(self.run_dir, e1.ref))
        old_claims = snapshot(bundle_folder(self.run_dir, c1.ref))
        v1 = self.store.open_view(self.sample.profile_id, base.ref.result_id, claim_set_id=c1.ref.bundle_id)

        second = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="verified", provenance="controlled_capture")
        e2 = self.add_evidence(base, [first_record, second], e1.ref.bundle_id)
        c2_row = self.claim(base, e2, second, claim_type="runtime_fact")
        c2 = self.add_claims(base, e2, [c2_row], c1.ref.bundle_id)
        self.assertNotEqual(e1.ref, e2.ref)
        self.assertNotEqual(c1.ref, c2.ref)
        self.assertEqual(self.add_claims(base, e2, [c2_row], c1.ref.bundle_id).ref, c2.ref)
        self.assertEqual(self.add_evidence(base, [second, first_record], e1.ref.bundle_id).ref, e2.ref)
        self.assertEqual(before, snapshot(base_path))
        self.assertEqual(old_evidence, snapshot(bundle_folder(self.run_dir, e1.ref)))
        self.assertEqual(old_claims, snapshot(bundle_folder(self.run_dir, c1.ref)))
        self.assertEqual(v1.get("claim", str(c1_row["claim_id"])), c1_row)
        self.assertEqual(v1.evidence, e1.ref)
        historical = self.store.open_view(self.sample.profile_id, base.ref.result_id, claim_set_id=c1.ref.bundle_id)
        self.assertIsNone(historical.get("claim", str(c2_row["claim_id"])))
        self.assertEqual(historical.evidence, e1.ref)
        v2 = self.store.open_view(self.sample.profile_id, base.ref.result_id, claim_set_id=c2.ref.bundle_id)
        self.assertEqual(v2.get("claim", str(c2_row["claim_id"])), c2_row)
        with self.assertRaisesRegex(ContractError, "其他证据版本"):
            self.store.open_view(self.sample.profile_id, base.ref.result_id,
                                 claim_set_id=c1.ref.bundle_id, evidence_set_id=e2.ref.bundle_id)

    def test_predecessor_versions_are_pinned_and_uncommitted_sets_rejected(self) -> None:
        base = self.submit()
        missing = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="missing")
        statement = runtime_evidence(self.sample.profile_id, base.ref.result_id, purpose="record_statement")
        a = self.add_evidence(base, [missing])
        b = self.add_evidence(base, [statement])
        c = self.add_evidence(base, [missing, statement], a.ref.bundle_id)
        d = self.add_evidence(base, [missing, statement], b.ref.bundle_id)
        self.assertNotEqual(c.ref, d.ref)
        self.assertEqual(c.data.manifest["previous_evidence_set_id"], a.ref.bundle_id)
        draft = self.store.stage(self.set_manifest(base, "evidence-set", d.ref.bundle_id), [for_shard("evidence", [])])
        with self.assertRaisesRegex(ContractError, "未提交"):
            self.add_evidence(base, [missing], draft.ref.bundle_id)
        self.assertEqual(self.store.verify(b.ref).ref, b.ref)

    def test_runtime_claim_requires_verified_source_and_exact_event(self) -> None:
        base = self.submit()
        unverified = runtime_evidence(self.sample.profile_id, base.ref.result_id)
        proof = self.add_evidence(base, [unverified])
        with self.assertRaisesRegex(ContractError, "已核验运行证据"):
            self.add_claims(base, proof, [self.claim(base, proof, unverified, claim_type="runtime_fact")])
        clear = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="verified", provenance="user_supplied")
        evidence = self.add_evidence(base, [clear], proof.ref.bundle_id)
        with self.assertRaisesRegex(ContractError, "同一事件"):
            self.add_claims(base, evidence, [self.claim(base, evidence, clear, claim_type="runtime_fact",
                                                      event_key="different fixture event")])

    def test_index_view_is_read_only_and_disjoint_across_configurations(self) -> None:
        base = self.submit()
        view = self.store.open_view(self.sample.profile_id, base.ref.result_id)
        symbol_id = str(self.sample.symbols[0]["symbol_id"])
        found = cast(Record, view.lookup(symbol_id))
        found["name"] = "changed view copy"
        self.assertEqual(cast(Record, view.lookup(symbol_id))["name"], "a")
        self.assertEqual(len(list(view.query("symbol", kind="method"))), 1)
        other = ContractFixture(variant="another")
        with self.assertRaisesRegex(ContractError, "其他配置"):
            self.store.open_view(other.profile_id, base.ref.result_id)

    def test_history_is_readable_with_source_offline_and_cannot_publish_new_evidence(self) -> None:
        base = self.submit()
        observation = self.add_evidence(base, [runtime_evidence(self.sample.profile_id, base.ref.result_id, status="missing")])
        self.root.rename(self.base / "不在线的工程")
        self.assertEqual(self.store.verify(observation.ref).ref, observation.ref)
        entry = runtime_evidence(self.sample.profile_id, base.ref.result_id)
        with self.assertRaisesRegex(ContractError, "原工程输入无法复核"):
            self.add_evidence(base, [entry], observation.ref.bundle_id)
        self.assertEqual(self.store.verify(base.ref).ref, base.ref)

    def test_existing_decision_cannot_publish_after_hold_and_history_survives(self) -> None:
        base = self.submit()
        later = self.store.stage(self.manifest(reproducible=False), self.sample.shards())
        self.command("hold", "--reason", "测试暂停后续发布")
        with self.assertRaisesRegex(ValueError, "确认 Decision Gate"):
            self.store.publish(later)
        self.assertFalse(bundle_folder(self.run_dir, later.ref).exists())
        self.assertEqual(self.store.verify(base.ref).ref, base.ref)

    def test_bound_source_and_selection_are_rechecked_on_publish(self) -> None:
        self.store.confirm_request(self.request)
        candidate = self.store.stage(self.manifest(), self.sample.shards())
        self.write("src/main.c", b"changed")
        with self.assertRaisesRegex(ContractError, "输入字节已变化"):
            self.store.publish(candidate)
        self.assertFalse(bundle_folder(self.run_dir, candidate.ref).exists())
        other = ContractFixture(variant="not confirmed")
        staged = self.store.stage(self.manifest(sample=other), other.shards())
        with self.assertRaisesRegex(ContractError, "不在确认请求"):
            self.store.publish(staged)
        with self.assertRaisesRegex(ContractError, "确认范围"):
            self.store.prepare_request(self.sample.profile, ["."], {})

    def test_foreign_scope_evidence_and_result_back_reference_are_rejected(self) -> None:
        foreign = keys.stable_id("result", ["other fixture"])
        base = self.submit()
        row = runtime_evidence(self.sample.profile_id, foreign)
        with self.assertRaisesRegex(ContractError, "其他结果"):
            self.add_evidence(base, [row])
        injected = [Shard(shard.name, shard.kind, tuple({**entry, "result_id": base.ref.result_id}
                                                       for entry in shard.records))
                    if shard.kind == "symbols" else shard for shard in self.sample.shards()]
        with self.assertRaisesRegex(ContractError, "未知字段 result_id"):
            self.store.stage(self.manifest(), injected)

    def test_new_evidence_revision_does_not_change_verified_historical_state(self) -> None:
        base = self.submit()
        old = runtime_evidence(self.sample.profile_id, base.ref.result_id, status="verified", provenance="user_supplied")
        previous = self.add_evidence(base, [old])
        original = snapshot(bundle_folder(self.run_dir, previous.ref))
        stale = {**old, "evidence_status": "stale", "event_support": "insufficient"}
        stale["evidence_id"] = keys.evidence_id(stale)
        newer = self.add_evidence(base, [stale], previous.ref.bundle_id)
        self.assertNotEqual(previous.ref, newer.ref)
        self.assertEqual(snapshot(bundle_folder(self.run_dir, previous.ref)), original)
        stored = self.store.verify(previous.ref)
        self.assertEqual(next(stored.data.records("evidence"))["evidence_status"], "verified")
        self.assertEqual(next(newer.data.records("evidence"))["evidence_status"], "stale")

    def test_unproven_non_file_inputs_can_be_retained_without_proving_coverage(self) -> None:
        self.store.confirm_request(self.request)
        self.sample.inputs["non_file_inputs"] = {"clock": "unproven"}
        bad = self.store.stage(self.manifest(), self.sample.shards())
        with self.assertRaisesRegex(ContractError, "复核器"):
            self.store.publish(bad)
        accepted = self.store.publish(self.store.stage(self.manifest(reproducible=False), self.sample.shards()))
        self.assertEqual(coverage(accepted.data.manifest["coverage"]), "complete")
        self.assertEqual(cast(Record, accepted.data.manifest["reproducibility"])["status"], "unproven")

    def test_corruption_missing_receipt_extra_data_and_bad_shard_are_rejected(self) -> None:
        base = self.submit()
        path = bundle_folder(self.run_dir, base.ref)
        before = snapshot(path)
        cases = [
            ("receipt.json", b"{}"), ("symbols.json", b"[" + b" " * (len(before["symbols.json"]) - 2) + b"]"),
            ("receipt.json", None), ("unexpected.json", b"[]"),
        ]
        for name, data in cases:
            with self.subTest(name=name, data=data is None):
                target = path / name
                if data is None:
                    target.unlink()
                else:
                    target.write_bytes(data)
                try:
                    with self.assertRaises(ContractError):
                        self.store.verify(base.ref)
                finally:
                    if name in before:
                        target.write_bytes(before[name])
                    else:
                        target.unlink()
        self.assertEqual(snapshot(path), before)
        self.assertEqual(self.store.verify(base.ref).ref, base.ref)

    def test_manifest_shard_index_and_field_constraints(self) -> None:
        manifest = self.manifest()
        with self.assertRaisesRegex(ContractError, "实际分片"):
            self.store.stage({**manifest, "shards": []}, self.sample.shards())
        with self.assertRaisesRegex(ContractError, "未知字段"):
            self.store.stage({**manifest, "new_critical_field": True}, self.sample.shards())
        with self.assertRaisesRegex(ContractError, "缺少字段"):
            self.store.stage({field: value for field, value in manifest.items() if field != "coverage"}, self.sample.shards())
        with self.assertRaisesRegex(ContractError, "分片名称"):
            self.store.stage(manifest, [Shard("../symbols.json", "symbols", tuple(self.sample.symbols))])

    def test_v1_observations_and_report_still_use_the_same_run(self) -> None:
        base = self.submit()
        observation = self.read("docs/requirements.md")
        finding = self.finding(observation["id"], quote="启动时执行初始化。")
        report = self.publish([finding])
        published = Path(report["files"][0])
        self.assertIn("软件架构文档", published.read_text(encoding="utf-8"))
        self.assertEqual(self.store.verify(base.ref).ref, base.ref)
        self.assertEqual(self.command("status")["gate"]["status"], "confirmed")

    def test_future_minor_can_be_historical_only_and_unknown_major_is_rejected(self) -> None:
        self.store.confirm_request(self.request)
        newer = ResultStore(self.run_dir, write_version="1.1", known_features=["new_feature"])
        manifest = {**self.manifest(version="1.1"), "extensions": {"vendor.pending": {"value": ["原样"]}}}
        artifact_stage = newer.stage(manifest, self.sample.shards())
        artifact = newer.publish(artifact_stage)
        loaded = self.store.verify(artifact.ref)
        self.assertTrue(loaded.history_only)
        self.assertEqual(loaded.uninterpreted_extensions, ("vendor.pending",))
        self.assertEqual(loaded.data.manifest["extensions"], manifest["extensions"])
        with self.assertRaisesRegex(ContractError, "只可历史"):
            self.store.publish(artifact_stage)
        with self.assertRaisesRegex(ContractError, "较新只读"):
            self.add_evidence(artifact, [])
        required = newer.publish(newer.stage({**manifest, "required_features": ["new_feature"]}, self.sample.shards()))
        with self.assertRaisesRegex(ContractError, "缺少必需能力"):
            self.store.verify(required.ref)
        major = ResultStore(self.run_dir, write_version="2.0")
        another = major.publish(major.stage(self.manifest(version="2.0"), self.sample.shards()))
        with self.assertRaisesRegex(ContractError, "不兼容主版本"):
            self.store.verify(another.ref)

    def test_registered_history_and_explicit_migration_preserve_old_bytes(self) -> None:
        base = self.submit()
        original = snapshot(bundle_folder(self.run_dir, base.ref))
        current = ResultStore(self.run_dir, write_version="1.1")
        with self.assertRaisesRegex(ContractError, "未登记"):
            current.verify(base.ref)
        seen: list[str] = []

        def verify_old(bundle: BundleData) -> None:
            seen.append(str(bundle.manifest["schema_version"]))
            self.assertEqual(bundle.ref, base.ref)

        current = ResultStore(self.run_dir, write_version="1.1", older_readers={"1.0": verify_old},
                              migrations={("1.0", "1.1"): revise_schema})
        migrated = current.migrate(base.ref)
        self.assertNotEqual(migrated.ref, base.ref)
        self.assertEqual(current.migrate(base.ref).ref, migrated.ref)
        self.assertTrue(seen)
        self.assertEqual(current.verify(migrated.ref).data.manifest["schema_version"], "1.1")
        self.assertEqual(snapshot(bundle_folder(self.run_dir, base.ref)), original)

    def test_migration_refuses_unmapped_records_and_preserves_history(self) -> None:
        source = self.submit()
        initial = snapshot(bundle_folder(self.run_dir, source.ref))

        def missing_rows(data: BundleData) -> MigrationOutput:
            return MigrationOutput({**data.manifest, "schema_version": "1.1"},
                                   tuple(shard for shard in data.shards if shard.kind != "relations"), {})

        current = ResultStore(self.run_dir, write_version="1.1", older_readers={"1.0": lambda _: None},
                              migrations={("1.0", "1.1"): missing_rows})
        with self.assertRaisesRegex(ContractError, "记录丢失"):
            current.migrate(source.ref)
        self.assertEqual(snapshot(bundle_folder(self.run_dir, source.ref)), initial)
        self.assertEqual(len(list(bundle_folder(self.run_dir, source.ref).parent.iterdir())), 1)

    def test_migration_recovers_after_process_interruptions_on_real_storage(self) -> None:
        base = self.submit()
        original = snapshot(bundle_folder(self.run_dir, base.ref))
        current = ResultStore(self.run_dir, write_version="1.1", older_readers={"1.0": lambda _: None},
                              migrations={("1.0", "1.1"): revise_schema})
        output = revise_schema(base.data)
        draft = {key: value for key, value in output.manifest.items() if key not in ("result_id", "shards")}
        draft["migration"] = {"source_version": "1.0", "source_result_id": base.ref.result_id,
                              "source_id": base.ref.bundle_id, "id_map": {}}
        target = current.stage(draft, output.shards).ref
        script = r"""
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from analysis_engine.filesystem import SafeDirectory
from analysis_engine.structure import BundleRef, MigrationOutput, ResultStore
from analysis_engine.structure import store
point, source_id = sys.argv[3:]
def migrate(bundle):
    return MigrationOutput({**bundle.manifest, "schema_version": "1.1"}, bundle.shards, {})
actual_write = store._new_file
def write(directory, name, data):
    if name == point:
        os._exit(71)
    actual_write(directory, name, data)
store._new_file = write
if point == "rename":
    def stop(self, staging, final):
        os._exit(71)
    SafeDirectory.rename_exclusive = stop
destination = ResultStore(Path(sys.argv[2]), write_version="1.1", older_readers={"1.0": lambda _: None},
                          migrations={("1.0", "1.1"): migrate})
destination.migrate(BundleRef("result", source_id, source_id))
"""
        for point in ("manifest.json", "receipt.json", "rename"):
            with self.subTest(point=point):
                child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", script,
                                          str(SKILL / "scripts"), str(self.run_dir), point, base.ref.result_id],
                                         cwd=self.base, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
                try:
                    _, errors = child.communicate(timeout=20)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
                self.assertEqual(child.returncode, 71, errors)
                self.assertEqual(snapshot(bundle_folder(self.run_dir, base.ref)), original)
                with self.assertRaisesRegex(ContractError, "未提交"):
                    current.verify(target)
                if point == "rename":
                    lock = self.run_dir / ".run.lock"
                    # 沿用 V1 恢复约定，只移除已等待退出的测试子进程留下的锁。
                    self.assertEqual(int(lock.read_text(encoding="ascii")), child.pid)
                    lock.unlink()
                else:
                    self.assertFalse((self.run_dir / ".run.lock").exists())
        recovered = current.migrate(base.ref)
        self.assertEqual(recovered.ref, target)
        self.assertEqual(snapshot(bundle_folder(self.run_dir, base.ref)), original)

    def test_concurrent_publish_retries_without_overwriting_existing_bundle(self) -> None:
        self.store.confirm_request(self.request)
        self.sample.inputs["non_file_inputs"] = {"fixture_clock": 0}
        entered, resume = threading.Event(), threading.Event()

        def recheck(data: BundleData, request: RequestBinding) -> None:
            self.assertEqual(data.manifest["input_digest"], keys.input_digest(self.sample.profile_id, self.sample.inputs))
            self.assertEqual(request.request_digest, self.request.request_digest)
            entered.set()
            self.assertTrue(resume.wait(timeout=10))

        store = ResultStore(self.run_dir, verify_inputs=recheck)
        artifact = store.stage(self.manifest(), self.sample.shards())
        with ThreadPoolExecutor(max_workers=1) as pool:
            starting = pool.submit(store.publish, artifact)
            try:
                self.assertTrue(entered.wait(timeout=10))
                with self.assertRaisesRegex(ValueError, "存在写锁"):
                    store.publish(artifact)
            finally:
                resume.set()
            first = starting.result(timeout=10)
        before = snapshot(bundle_folder(self.run_dir, first.ref))
        self.assertEqual(store.publish(artifact).ref, first.ref)
        self.assertEqual(snapshot(bundle_folder(self.run_dir, first.ref)), before)
