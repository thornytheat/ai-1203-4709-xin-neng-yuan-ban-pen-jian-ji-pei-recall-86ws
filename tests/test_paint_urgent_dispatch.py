"""Acceptance tests for M8 paint-shop urgent multi-level substitution issuance.

Covers the prompt's hard guarantees:

* multi-level substitution recall wired into urgent order issuance with fulfillable receipts;
* concurrent factory-substitution / bidirectional-swap updates invalidate old relations and a
  single order/batch never mixes rule versions (snapshot pinning + CAS);
* node-wise platform/year fitment gates reject paths even when the terminal has stock;
* primer-arrives-first vs repaint-vs-transfer original-paint timing is computed honestly;
* two simultaneous orders are adjudicated by delivery deadline and the single paint booth is
  promised to exactly one order, with an explicit basis in every receipt;
* engine / CLI / HTTP integration and error mapping.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from auto_body_part_recall.api_gateway import start_http_server
from auto_body_part_recall.main_cli import run_cli
from auto_body_part_recall.paint_urgent_dispatch import (
    PaintUrgentDispatchService,
    RuleGraphCycleError,
    RuleVersionConflictError,
    SubstitutionRuleRegistry,
    load_scenario_document,
    run_paint_urgent_drill,
)
from auto_body_part_recall.recall_engine import AutoBodyPartRecallEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"
SCENARIO_PATH = SEED_DIR / "paint_urgent_scenario.json"
NOW = "2026-12-03T08:00:00Z"


def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if raw is not None else {}
    req = urllib.request.Request(url, data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _part(part_no: str, platform: str = "EV-P1-SEDAN", years: list[int] | None = None, paint: str = "PEARL_WHITE") -> dict[str, Any]:
    return {
        "oem_part_no": part_no,
        "part_name": part_no,
        "platform_code": platform,
        "fitment_years": years or [2024, 2025, 2026],
        "paint_group": paint,
    }


def _lot(wh: str, part: str, lot: str, qty: int = 5, lead: float = 2.0, status: str = "ACTIVE") -> dict[str, Any]:
    return {
        "warehouse_id": wh,
        "oem_part_no": part,
        "lot_code": lot,
        "available_qty": qty,
        "stock_status": status,
        "lead_time_hours": lead,
    }


def _order(order_id: str, deadline: str, *, demand: str = "T-FB-W", year: int = 2025, vin: str = "LNBSCU3H9ST104822", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "order_id": order_id,
        "claim_id": order_id,
        "vin": vin,
        "platform_code": "EV-P1-SEDAN",
        "model_year": year,
        "serving_warehouse_id": "WH-SH-01",
        "demand_part_no": demand,
        "paint_code": "PEARL_WHITE",
        "submitted_utc": NOW,
        "delivery_deadline_utc": deadline,
        "qty": 1,
    }
    payload.update(extra)
    return payload


def _service(**kwargs: Any) -> PaintUrgentDispatchService:
    return PaintUrgentDispatchService(**kwargs)


class TestCanonicalScenarioDrill(unittest.TestCase):
    """The shipped scenario encodes the exact prompt narrative; all drill checks must pass."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.document = load_scenario_document(SCENARIO_PATH)
        cls.report = run_paint_urgent_drill(cls.document)

    def test_drill_all_checks_pass(self) -> None:
        failed = [name for name, ok in self.report["checks"].items() if not ok]
        self.assertEqual(failed, [])
        self.assertTrue(self.report["all_checks_passed"])

    def test_act1_deadline_edf_gives_tight_order_the_exclusive_booth(self) -> None:
        act1 = self.report["acts"]["act1_two_orders_deadline_workstation"]
        self.assertEqual(act1["batch_status"], "ISSUED")
        self.assertEqual(act1["edf_deadline_order"], ["CLM-PS-A-001", "CLM-PS-B-002"])
        self.assertEqual(len(act1["workstation_promises"]), 1)
        promise = act1["workstation_promises"][0]
        self.assertEqual(promise["order_id"], "CLM-PS-A-001")
        self.assertEqual(promise["workstation_id"], "PT-BOOTH-01")
        self.assertEqual(promise["paint_start_utc"], "2026-12-03T09:00:00Z")
        self.assertEqual(promise["paint_end_utc"], "2026-12-03T13:00:00Z")

        decisions = {item["order_id"]: item for item in act1["decisions"]}
        a = decisions["CLM-PS-A-001"]
        b = decisions["CLM-PS-B-002"]
        self.assertEqual(a["status"], "ISSUED")
        self.assertEqual(a["selected_path"], ["PS-FB-WHITE-01", "PS-FB-PRIMER-01"])
        self.assertEqual(a["ready_utc"], "2026-12-03T13:00:00Z")
        self.assertEqual(a["workstation"], "PT-BOOTH-01")
        self.assertEqual(b["status"], "ISSUED")
        self.assertEqual(b["selected_path"], ["PS-FB-WHITE-01"])
        self.assertEqual(b["ready_utc"], "2026-12-03T16:00:00Z")
        self.assertIsNone(b["workstation"])

        alloc = {(item["order_id"], item["lot_code"]) for item in act1["stock_allocations"]}
        self.assertIn(("CLM-PS-A-001", "LOT-PS-PRIMER-HZ"), alloc)
        self.assertIn(("CLM-PS-B-002", "LOT-PS-ORIG-NJ"), alloc)

    def test_act1_receipts_explain_basis_and_record_rule_pin(self) -> None:
        act1 = self.report["acts"]["act1_two_orders_deadline_workstation"]
        full = act1["full_batch_receipt"]
        for receipt in full["receipts"]:
            self.assertGreaterEqual(len(receipt["decision_basis"]), 6)
            joined = "\n".join(receipt["decision_basis"])
            self.assertIn("交车时限", joined)
            self.assertIn("规则快照 v1", joined)
            self.assertIn("可兑现", joined)
        b_receipt = next(r for r in full["receipts"] if r["order_id"] == "CLM-PS-B-002")
        contention_text = "\n".join(b_receipt["decision_basis"])
        self.assertIn("PT-BOOTH-01", contention_text)
        self.assertIn("CLM-PS-A-001", contention_text)

    def test_act2_rule_update_invalidation_and_no_version_mix(self) -> None:
        act2 = self.report["acts"]["act2_rule_version_concurrency"]
        evidence = act2["no_mix_evidence"]
        self.assertTrue(act2["checks"] if "checks" in act2 else True)
        self.assertFalse(act2["active_old_edge_present_after_update"])
        self.assertTrue(act2["cas_stale_publish_rejected"])
        self.assertEqual(evidence["v2_fresh_pin_version"], 2)
        self.assertEqual(evidence["held_after_pin_version"], 1)
        self.assertTrue(evidence["held_after_all_edges_v1"])
        self.assertTrue(evidence["v1_route_uses_old_target"])
        self.assertTrue(evidence["v2_route_uses_new_target"])
        self.assertTrue(evidence["held_route_unchanged_after_publish"])

    def test_act3_fitment_traps_block_stocked_terminals(self) -> None:
        act3 = self.report["acts"]["act3_node_fitment_gate"]
        self.assertEqual(act3["batch_status"], "NO_FULFILLABLE")
        self.assertEqual(act3["receipt"]["status"], "UNFULFILLABLE")
        self.assertIn("FITMENT_PLATFORM_MISMATCH", act3["rejected_path_codes"])
        self.assertIn("FITMENT_YEAR_MISMATCH", act3["rejected_path_codes"])
        self.assertGreaterEqual(len(act3["paths_with_stocked_terminal_still_blocked"]), 2)

    def test_act4_primer_arrival_first_but_paint_slower_picks_transfer(self) -> None:
        act4 = self.report["acts"]["act4_primer_arrives_first_but_paint_is_slower"]
        self.assertTrue(act4["inversion_detected_and_transfer_selected"])
        timing = act4["primer_arrival_vs_transfer"]
        self.assertLessEqual(timing["primer_part_arrival_utc"], timing["transfer_part_arrival_utc"])
        self.assertGreater(timing["primer_ready_utc"], timing["transfer_ready_utc"])
        self.assertEqual(act4["selected"]["selected_path"], ["INV-FB-W"])


class TestMultiLevelPathResolution(unittest.TestCase):
    def test_two_hop_factory_then_interchange_chain_is_resolved_and_pinned(self) -> None:
        doc = {
            "now_utc": NOW,
            "options": {"max_hops": 4},
            "parts": [
                _part("ML-P0"),
                _part("ML-P1"),
                _part("ML-P2"),
            ],
            "stock": [_lot("WH-WX-04", "ML-P2", "LOT-ML-P2", qty=3, lead=2)],
            "workstations": [],
            "rules": [
                {"rule_id": "R-F", "rule_type": "FACTORY_SUBSTITUTION", "source_part": "ML-P0", "target_part": "ML-P1"},
                {"rule_id": "R-I", "rule_type": "INTERCHANGE", "source_part": "ML-P1", "target_part": "ML-P2"},
            ],
            "orders": [_order("ML-O1", "2026-12-03T20:00:00Z", demand="ML-P0", vin="LNBSCU3H9ST104861")],
        }
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["status"], "ISSUED")
        receipt = result["receipts"][0]
        selected = receipt["selected_route"]
        self.assertEqual(selected["path_part_nos"], ["ML-P0", "ML-P1", "ML-P2"])
        self.assertEqual(selected["path_hops"], 2)
        self.assertEqual(selected["rule_pin"]["rule_snapshot_version"], 1)
        kinds = [(edge["kind"], edge["source_part"], edge["target_part"], edge["rule_version"]) for edge in selected["path_edges"]]
        self.assertIn(("FACTORY_SUBSTITUTION", "ML-P0", "ML-P1", 1), kinds)
        self.assertIn(("INTERCHANGE", "ML-P1", "ML-P2", 1), kinds)
        # Every edge in the issued route belongs to the pinned snapshot version.
        self.assertTrue(all(edge["rule_version"] == 1 for edge in selected["path_edges"]))

    def test_interchange_rule_expands_reverse_traversal_edge(self) -> None:
        registry = SubstitutionRuleRegistry()
        snapshot = registry.publish(
            [{"rule_id": "SWAP-1", "rule_type": "BIDIRECTIONAL_SWAP", "source_part": "A-PART", "target_part": "B-PART"}]
        )
        directions = {(edge.source, edge.target, edge.direction.value) for edge in snapshot.directed_edges}
        self.assertIn(("A-PART", "B-PART", "FORWARD"), directions)
        self.assertIn(("B-PART", "A-PART", "REVERSE"), directions)

    def test_factory_cycle_is_rejected_at_publish(self) -> None:
        registry = SubstitutionRuleRegistry()
        with self.assertRaises(RuleGraphCycleError) as ctx:
            registry.publish(
                [
                    {"rule_type": "FACTORY_SUBSTITUTION", "source_part": "C1", "target_part": "C2"},
                    {"rule_type": "FACTORY_SUBSTITUTION", "source_part": "C2", "target_part": "C1"},
                ]
            )
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])
        # Failed publish must not advance the active version.
        self.assertEqual(registry.stats()["active_version"], 0)


class TestRuleVersionConcurrency(unittest.TestCase):
    def test_publish_swaps_active_graph_and_pinned_snapshot_never_mixes(self) -> None:
        registry = SubstitutionRuleRegistry()
        snap_v1 = registry.publish(
            [{"rule_id": "OLD", "rule_type": "FACTORY_SUBSTITUTION", "source_part": "RV-FB", "target_part": "RV-OLD"}]
        )
        service = PaintUrgentDispatchService(rule_registry=registry)
        parts = [_part("RV-FB"), _part("RV-OLD"), _part("RV-NEW")]
        stock = [
            _lot("WH-SH-01", "RV-FB", "LOT-RV-LOCAL", qty=0, status="DEPLETED"),
            _lot("WH-SH-01", "RV-OLD", "LOT-RV-OLD", qty=4, lead=3),
            _lot("WH-SH-01", "RV-NEW", "LOT-RV-NEW", qty=4, lead=3),
        ]
        order = _order("RV-O1", "2026-12-03T12:00:00Z", demand="RV-FB", vin="LNBSCU3H9ST104871")

        v1_before = service.issue_batch([order], rules_snapshot=snap_v1, parts=parts, stock=stock, workstations=[])
        self.assertEqual(v1_before["receipts"][0]["selected_route"]["path_part_nos"], ["RV-FB", "RV-OLD"])

        snap_v2 = registry.publish(
            [{"rule_id": "NEW", "rule_type": "FACTORY_SUBSTITUTION", "source_part": "RV-FB", "target_part": "RV-NEW"}],
            expected_version=1,
        )
        self.assertEqual(snap_v2.version, 2)
        active = registry.active()
        self.assertFalse(any(e.source == "RV-FB" and e.target == "RV-OLD" for e in active.directed_edges))

        v2_fresh = service.issue_batch([order], parts=parts, stock=stock, workstations=[])
        self.assertEqual(v2_fresh["rule_snapshot"]["rule_snapshot_version"], 2)
        self.assertEqual(v2_fresh["receipts"][0]["selected_route"]["path_part_nos"], ["RV-FB", "RV-NEW"])

        # An order bound to v1 before the update still resolves entirely on v1 after the swap.
        v1_held = service.issue_batch([order], rules_snapshot=snap_v1, parts=parts, stock=stock, workstations=[])
        held = v1_held["receipts"][0]
        self.assertEqual(held["rule_pin"]["rule_snapshot_version"], 1)
        self.assertEqual(held["selected_route"]["path_part_nos"], ["RV-FB", "RV-OLD"])
        self.assertTrue(all(e["rule_version"] == 1 for e in held["selected_route"]["path_edges"]))

    def test_stale_cas_publish_conflicts(self) -> None:
        registry = SubstitutionRuleRegistry()
        registry.publish([{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "X1", "target_part": "X2"}])
        with self.assertRaises(RuleVersionConflictError) as ctx:
            registry.publish(
                [{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "X1", "target_part": "X3"}],
                expected_version=0,
            )
        self.assertEqual(ctx.exception.expected_version, 0)
        self.assertEqual(ctx.exception.actual_version, 1)
        self.assertEqual(registry.active().rules[0].target_part, "X2")

    def test_concurrent_publish_and_issue_always_keeps_one_snapshot_per_receipt(self) -> None:
        registry = SubstitutionRuleRegistry()
        registry.publish([{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "CC-FB", "target_part": "CC-P1"}])
        service = PaintUrgentDispatchService(rule_registry=registry)
        parts = [_part("CC-FB"), _part("CC-P1")]
        stock = [_lot("WH-SH-01", "CC-P1", "LOT-CC-P1", qty=9, lead=1)]
        order = _order("CC-O1", "2026-12-04T08:00:00Z", demand="CC-FB", vin="LNBSCU3H9ST104881")
        errors: list[str] = []

        def worker() -> None:
            try:
                for _ in range(25):
                    result = service.issue_batch([order], parts=parts, stock=stock, workstations=[])
                    receipt = result["receipts"][0]
                    pin = receipt["rule_pin"]["rule_snapshot_version"]
                    selected = receipt["selected_route"]
                    self.assertEqual(result["rule_snapshot"]["rule_snapshot_version"], pin)
                    if selected is not None:
                        for edge in selected["path_edges"]:
                            if edge["rule_version"] != pin:
                                errors.append(f"mixed versions pin={pin} edge={edge}")
            except Exception as exc:  # pragma: no cover - surfaced via errors
                errors.append(repr(exc))

        def publisher() -> None:
            for _ in range(10):
                registry.publish(
                    [{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "CC-FB", "target_part": "CC-P1"}]
                )

        threads = [threading.Thread(target=worker) for _ in range(4)]
        pub = threading.Thread(target=publisher)
        for thread in threads:
            thread.start()
        pub.start()
        for thread in threads:
            thread.join(timeout=10)
        pub.join(timeout=10)
        self.assertEqual(errors, [])


class TestFitmentGates(unittest.TestCase):
    def _trap_document(self) -> dict[str, Any]:
        return {
            "now_utc": NOW,
            "options": {"max_hops": 4, "strict_fitment": True},
            "parts": [
                _part("FT-FB"),
                _part("FT-SUV", platform="EV-P2-SUV", years=[2025, 2026], paint="PRIMER_E_COAT"),
                _part("FT-Y26", years=[2026]),
            ],
            "stock": [
                _lot("WH-GZ-01", "FT-SUV", "LOT-FT-SUV", qty=10, lead=8),
                _lot("WH-SH-01", "FT-Y26", "LOT-FT-Y26", qty=2, lead=2),
            ],
            "workstations": [],
            "rules": [
                {"rule_type": "INTERCHANGE", "source_part": "FT-FB", "target_part": "FT-SUV"},
                {"rule_type": "FACTORY_SUBSTITUTION", "source_part": "FT-FB", "target_part": "FT-Y26"},
            ],
            "orders": [_order("FT-O1", "2026-12-04T08:00:00Z", demand="FT-FB", vin="LNBSCU3H9ST104891")],
        }

    def test_platform_and_year_mismatch_paths_blocked_despite_stock(self) -> None:
        doc = self._trap_document()
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["status"], "NO_FULFILLABLE")
        receipt = result["receipts"][0]
        self.assertEqual(receipt["status"], "UNFULFILLABLE")
        codes = [reason["code"] for audit in receipt["rejected_paths"] for reason in audit["reasons"]]
        self.assertIn("FITMENT_PLATFORM_MISMATCH", codes)
        self.assertIn("FITMENT_YEAR_MISMATCH", codes)
        stocked_blocked = [
            audit for audit in receipt["rejected_paths"]
            if any(ev["available_qty"] > 0 for ev in audit["terminal_lot_evidence"])
        ]
        self.assertEqual(len(stocked_blocked), 2)
        self.assertIsNone(receipt["selected_route"])

    def test_year_range_fitment_accepts_model_year(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [
                {"oem_part_no": "YR-FB", "platform_code": "EV-P1-SEDAN", "year_ranges": [[2024, 2026]], "paint_group": "PEARL_WHITE"},
                {"oem_part_no": "YR-P2", "platform_code": "EV-P1-SEDAN", "year_ranges": [[2024, 2026]], "paint_group": "PEARL_WHITE"},
            ],
            "stock": [_lot("WH-SH-01", "YR-P2", "LOT-YR", qty=2, lead=1)],
            "workstations": [],
            "rules": [{"rule_type": "INTERCHANGE", "source_part": "YR-FB", "target_part": "YR-P2"}],
            "orders": [_order("YR-O1", "2026-12-03T20:00:00Z", demand="YR-FB", year=2025, vin="LNBSCU3H9ST104801")],
        }
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["receipts"][0]["status"], "ISSUED")


class TestTimingTradeoff(unittest.TestCase):
    def test_primer_arrives_first_but_long_paint_makes_transfer_faster(self) -> None:
        doc = {
            "now_utc": NOW,
            "options": {"default_paint_hours": 10.0},
            "parts": [_part("TM-W"), _part("TM-P", paint="PRIMER_E_COAT")],
            "stock": [
                _lot("WH-NJ-03", "TM-W", "LOT-TM-W", qty=2, lead=6),
                _lot("WH-HZ-02", "TM-P", "LOT-TM-P", qty=3, lead=1),
            ],
            "workstations": [
                {"workstation_id": "PT-TM", "warehouse_id": "WH-SH-01", "default_paint_hours": 10.0, "available_at_utc": NOW}
            ],
            "rules": [{"rule_type": "INTERCHANGE", "source_part": "TM-W", "target_part": "TM-P"}],
            "orders": [_order("TM-O1", "2026-12-03T20:00:00Z", demand="TM-W", vin="LNBSCU3H9ST104802")],
        }
        receipt = PaintUrgentDispatchService.from_document(doc).issue_document(doc)["receipts"][0]
        self.assertEqual(receipt["selected_route"]["path_part_nos"], ["TM-W"])
        primer = next(r for r in receipt["candidate_routes"] if r["timeline"]["paint_required"])
        transfer = receipt["selected_route"]
        self.assertEqual(primer["timeline"]["part_arrival_utc"], "2026-12-03T09:00:00Z")
        self.assertEqual(transfer["timeline"]["part_arrival_utc"], "2026-12-03T14:00:00Z")
        self.assertGreater(primer["timeline"]["ready_utc"], transfer["timeline"]["ready_utc"])

    def test_short_paint_makes_primer_route_the_earliest_option(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [_part("SP-W"), _part("SP-P", paint="PRIMER_E_COAT")],
            "stock": [
                _lot("WH-NJ-03", "SP-W", "LOT-SP-W", qty=2, lead=8),
                _lot("WH-HZ-02", "SP-P", "LOT-SP-P", qty=3, lead=1),
            ],
            "workstations": [
                {"workstation_id": "PT-SP", "warehouse_id": "WH-SH-01", "default_paint_hours": 4.0, "available_at_utc": NOW}
            ],
            "rules": [{"rule_type": "INTERCHANGE", "source_part": "SP-W", "target_part": "SP-P"}],
            "orders": [_order("SP-O1", "2026-12-03T15:00:00Z", demand="SP-W", vin="LNBSCU3H9ST104803")],
        }
        receipt = PaintUrgentDispatchService.from_document(doc).issue_document(doc)["receipts"][0]
        self.assertEqual(receipt["selected_route"]["path_part_nos"], ["SP-W", "SP-P"])
        self.assertEqual(receipt["selected_route"]["timeline"]["ready_utc"], "2026-12-03T13:00:00Z")
        self.assertEqual(receipt["workstation_assignment"]["workstation_id"], "PT-SP")


class TestWorkstationAndStockAdjudication(unittest.TestCase):
    def _contention_doc(self) -> dict[str, Any]:
        return {
            "now_utc": NOW,
            "options": {"workstation_exclusive_promise": True},
            "parts": [_part("WS-W"), _part("WS-P", paint="PRIMER_E_COAT")],
            "stock": [
                _lot("WH-SH-01", "WS-W", "LOT-WS-LOCAL", qty=0, status="DEPLETED"),
                _lot("WH-NJ-03", "WS-W", "LOT-WS-NJ", qty=5, lead=4),
                _lot("WH-HZ-02", "WS-P", "LOT-WS-PRIMER", qty=4, lead=1),
            ],
            "workstations": [
                {"workstation_id": "PT-FIGHT", "name": "唯一补漆工位", "warehouse_id": "WH-SH-01",
                 "capacity": 1, "default_paint_hours": 2.0, "available_at_utc": NOW, "exclusive_promise": True}
            ],
            "rules": [{"rule_type": "INTERCHANGE", "source_part": "WS-W", "target_part": "WS-P"}],
            "orders": [
                _order("WS-A", "2026-12-03T12:00:00Z", demand="WS-W", vin="LNBSCU3H9ST104811"),
                _order("WS-B", "2026-12-03T17:00:00Z", demand="WS-W", vin="LNBSCU3H9ST104812"),
            ],
        }

    def test_edf_awards_exclusive_booth_to_earlier_deadline_order(self) -> None:
        result = PaintUrgentDispatchService.from_document(self._contention_doc()).issue_document(self._contention_doc())
        self.assertEqual(result["status"], "ISSUED")
        self.assertEqual(result["edf_deadline_order"], ["WS-A", "WS-B"])
        self.assertEqual(len(result["workstation_promises"]), 1)
        promise = result["workstation_promises"][0]
        self.assertEqual(promise["order_id"], "WS-A")
        self.assertEqual(promise["workstation_id"], "PT-FIGHT")
        self.assertEqual(promise["paint_start_utc"], "2026-12-03T09:00:00Z")
        self.assertEqual(promise["paint_end_utc"], "2026-12-03T11:00:00Z")

        receipts = {r["order_id"]: r for r in result["receipts"]}
        self.assertEqual(receipts["WS-A"]["selected_route"]["path_part_nos"], ["WS-W", "WS-P"])
        self.assertEqual(receipts["WS-B"]["selected_route"]["path_part_nos"], ["WS-W"])
        self.assertEqual(receipts["WS-B"]["selected_route"]["terminal_lot"]["lot_code"], "LOT-WS-NJ")

        b_primer = next(r for r in receipts["WS-B"]["candidate_routes"] if r["timeline"]["paint_required"])
        note_codes = [note["code"] for note in b_primer["selection_notes"]]
        self.assertIn("WORKSTATION_EXCLUSIVE_PROMISE", note_codes)
        basis = "\n".join(receipts["WS-B"]["decision_basis"])
        self.assertIn("PT-FIGHT", basis)
        self.assertIn("WS-A", basis)

    def test_single_lot_qty_one_is_allocated_to_earlier_deadline_order(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [_part("SQ-W")],
            "stock": [_lot("WH-NJ-03", "SQ-W", "LOT-SQ-ONE", qty=1, lead=2)],
            "workstations": [],
            "rules": [],
            "orders": [
                _order("SQ-A", "2026-12-03T11:00:00Z", demand="SQ-W", vin="LNBSCU3H9ST104821"),
                _order("SQ-B", "2026-12-03T18:00:00Z", demand="SQ-W", vin="LNBSCU3H9ST104823"),
            ],
        }
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["status"], "PARTIAL")
        receipts = {r["order_id"]: r for r in result["receipts"]}
        self.assertEqual(receipts["SQ-A"]["status"], "ISSUED")
        self.assertEqual(receipts["SQ-B"]["status"], "UNFULFILLABLE")
        self.assertEqual(len(result["stock_allocations"]), 1)
        self.assertEqual(result["stock_allocations"][0]["order_id"], "SQ-A")
        self.assertEqual(result["stock_allocations"][0]["allocated_qty"], 1)
        b_basis = "\n".join(receipts["SQ-B"]["decision_basis"])
        self.assertIn("STOCK_LOT_QTY_CAPACITY", b_basis)
        self.assertIn("SQ-A", b_basis)

    def test_sufficient_lot_qty_serves_both_orders(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [_part("MQ-W")],
            "stock": [_lot("WH-NJ-03", "MQ-W", "LOT-MQ-MANY", qty=5, lead=2)],
            "workstations": [],
            "rules": [],
            "orders": [
                _order("MQ-A", "2026-12-03T11:00:00Z", demand="MQ-W", vin="LNBSCU3H9ST104831"),
                _order("MQ-B", "2026-12-03T18:00:00Z", demand="MQ-W", vin="LNBSCU3H9ST104832"),
            ],
        }
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["status"], "ISSUED")
        self.assertEqual(len(result["stock_allocations"]), 2)
        self.assertEqual({a["order_id"] for a in result["stock_allocations"]}, {"MQ-A", "MQ-B"})


class TestLotGatesAndUnfulfillableReceipt(unittest.TestCase):
    def test_recalled_and_halted_terminal_lots_are_never_selected(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [_part("LG-W"), _part("LG-R")],
            "stock": [
                _lot("WH-SH-01", "LG-W", "LOT-LG-RECALLED", qty=3, lead=1),
                _lot("WH-BJ-01", "LG-R", "LOT-LG-HALTED", qty=3, lead=1, status="HALTED"),
            ],
            "blocked_lots": [
                {"bulletin_id": "BUL-LG-1", "oem_part_no": "LG-W", "lot_code": "LOT-LG-RECALLED",
                 "defect_reason": "焊点虚焊召回"}
            ],
            "workstations": [],
            "rules": [{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "LG-W", "target_part": "LG-R"}],
            "orders": [_order("LG-O1", "2026-12-03T20:00:00Z", demand="LG-W", vin="LNBSCU3H9ST104841")],
        }
        result = PaintUrgentDispatchService.from_document(doc).issue_document(doc)
        self.assertEqual(result["status"], "NO_FULFILLABLE")
        receipt = result["receipts"][0]
        rejected_codes = {
            reason["code"]
            for route in receipt["rejected_routes"]
            for reason in route["rejection_reasons"]
        }
        self.assertIn("LOT_RECALL_BLACKLIST", rejected_codes)
        self.assertIn("LOT_WAREHOUSE_HALTED", rejected_codes)
        self.assertIsNone(receipt["selected_route"])

    def test_deadline_miss_is_honest_not_recommended(self) -> None:
        doc = {
            "now_utc": NOW,
            "parts": [_part("DL-W")],
            "stock": [_lot("WH-NJ-03", "DL-W", "LOT-DL-SLOW", qty=2, lead=12)],
            "workstations": [],
            "rules": [],
            "orders": [_order("DL-O1", "2026-12-03T10:00:00Z", demand="DL-W", vin="LNBSCU3H9ST104851")],
        }
        receipt = PaintUrgentDispatchService.from_document(doc).issue_document(doc)["receipts"][0]
        self.assertEqual(receipt["status"], "UNFULFILLABLE")
        codes = [r["code"] for route in receipt["rejected_routes"] for r in route["rejection_reasons"]]
        self.assertIn("DEADLINE_MISSED", codes)


class TestEngineHttpCliIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "m8.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR,
            seed_dir=SEED_DIR,
            runtime_dir=self.runtime_dir,
            db_path=self.db_path,
        )
        self.document = load_scenario_document(SCENARIO_PATH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_engine_drill_and_full_document_issue(self) -> None:
        report = self.engine.run_paint_urgent_drill()
        self.assertTrue(report["all_checks_passed"])
        self.assertTrue(Path(report["export_path"]).is_file())
        self.assertTrue(Path(report["headline_receipt_export_path"]).is_file())

        result = self.engine.issue_paint_urgent_orders(self.document)
        self.assertEqual(result["status"], "ISSUED")
        promises = result["workstation_promises"]
        self.assertEqual([p["order_id"] for p in promises], ["CLM-PS-A-001"])

        # Thin orders against the engine's seeded scenario registry/reference data.
        thin = {"orders": self.document["orders"]}
        thin_result = self.engine.issue_paint_urgent_orders(thin)
        self.assertEqual(thin_result["status"], "ISSUED")
        self.assertEqual(len(thin_result["workstation_promises"]), 1)

    def test_http_routes_issue_publish_conflict_and_drill(self) -> None:
        server = start_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            status, routes = _http_json(f"{base}/routes")
            self.assertEqual(status, 200)
            paths = {route["path"] for route in routes["routes"]}
            self.assertIn("/api/v1/paint/urgent-orders/issue", paths)
            self.assertIn("/api/v1/substitution-rules/publish", paths)
            self.assertIn("/api/v1/substitution-rules/active", paths)
            self.assertIn("/api/v1/paint/drill", paths)

            status, active = _http_json(f"{base}/api/v1/substitution-rules/active")
            self.assertEqual(status, 200)
            self.assertEqual(active["active"]["rule_snapshot_version"], 1)

            status, issued = _http_json(
                f"{base}/api/v1/paint/urgent-orders/issue", method="POST", body=self.document
            )
            self.assertEqual(status, 200, msg=json.dumps(issued, ensure_ascii=False)[:500])
            self.assertEqual(issued["status"], "ISSUED")
            self.assertEqual(issued["workstation_promises"][0]["order_id"], "CLM-PS-A-001")

            status, published = _http_json(
                f"{base}/api/v1/substitution-rules/publish",
                method="POST",
                body={"rules": [{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "HTTP-X", "target_part": "HTTP-Y"}],
                      "expected_version": 1},
            )
            self.assertEqual(status, 200)
            self.assertEqual(published["rule_version"], 2)
            self.assertEqual(published["rule_snapshot"]["rule_snapshot_version"], 2)

            status, conflict = _http_json(
                f"{base}/api/v1/substitution-rules/publish",
                method="POST",
                body={"rules": [{"rule_type": "FACTORY_SUBSTITUTION", "source_part": "HTTP-X", "target_part": "HTTP-Z"}],
                      "expected_version": 1},
            )
            self.assertEqual(status, 409)
            self.assertEqual(conflict["error"], "RULE_VERSION_CONFLICT")

            status, cycle = _http_json(
                f"{base}/api/v1/substitution-rules/publish",
                method="POST",
                body={"rules": [
                    {"rule_type": "FACTORY_SUBSTITUTION", "source_part": "CYC-A", "target_part": "CYC-B"},
                    {"rule_type": "FACTORY_SUBSTITUTION", "source_part": "CYC-B", "target_part": "CYC-A"},
                ]},
            )
            self.assertEqual(status, 422)
            self.assertEqual(cycle["error"], "SUBSTITUTION_RULE_GRAPH_CYCLE")

            status, drill = _http_json(f"{base}/api/v1/paint/drill", method="POST", body={})
            self.assertEqual(status, 200)
            self.assertTrue(drill["all_checks_passed"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_paint_drill_and_paint_issue(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(
                [
                    "--config-dir", str(CONFIG_DIR),
                    "--seed-dir", str(SEED_DIR),
                    "--runtime-dir", str(self.runtime_dir),
                    "--db-path", str(self.db_path),
                    "paint-drill",
                ]
            )
        self.assertEqual(code, 0)
        drill = json.loads(buf.getvalue())
        self.assertTrue(drill["all_checks_passed"])
        self.assertEqual([k for k, ok in drill["checks"].items() if not ok], [])

        issue_buf = io.StringIO()
        with redirect_stdout(issue_buf):
            code_issue = run_cli(
                [
                    "--config-dir", str(CONFIG_DIR),
                    "--seed-dir", str(SEED_DIR),
                    "--runtime-dir", str(self.runtime_dir),
                    "--db-path", str(self.db_path),
                    "paint-issue",
                    "--input-file", str(SCENARIO_PATH),
                    "--export",
                ]
            )
        self.assertEqual(code_issue, 0)
        issued = json.loads(issue_buf.getvalue())
        self.assertEqual(issued["status"], "ISSUED")
        self.assertTrue(Path(issued["_export_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
