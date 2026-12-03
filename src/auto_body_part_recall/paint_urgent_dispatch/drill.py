"""Scripted acceptance drill for the M8 paint-urgent feature.

Four acts mirror the business prompt:

1. headline two simultaneous orders adjudicated by delivery deadline with one
   exclusive paint booth;
2. concurrent factory/interchange rule update: old relations expire immediately and
   a batch pinned to the old snapshot never mixes versions;
3. node-wise platform/year fitment gates block paths even when the terminal has stock;
4. primer-arrives-first but repaint is slower than transferring original paint.
"""

from __future__ import annotations

import uuid
from typing import Any

from .facade import PaintUrgentDispatchService
from .models import RuleVersionConflictError
from .rules import SubstitutionRuleRegistry
from .timeutil import format_utc, parse_utc


def _slim_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    selected = receipt.get("selected_route") or {}
    return {
        "order_id": receipt["order_id"],
        "status": receipt["status"],
        "rule_pin": receipt["rule_pin"],
        "selected_route_id": selected.get("route_id"),
        "selected_path": selected.get("path_part_nos"),
        "ready_utc": (selected.get("timeline") or {}).get("ready_utc"),
        "deadline_utc": receipt["delivery_deadline_utc"],
        "paint_required": (selected.get("timeline") or {}).get("paint_required"),
        "workstation": (selected.get("workstation") or {}).get("workstation_id") if selected.get("workstation") else None,
        "terminal_lot": selected.get("terminal_lot"),
        "decision_basis": receipt["decision_basis"],
        "rejected_path_codes": [
            reason.get("code")
            for audit in receipt["rejected_paths"]
            for reason in audit.get("reasons", [])
        ],
    }


def run_paint_urgent_drill(document: dict[str, Any]) -> dict[str, Any]:
    """Execute every drill act and return a structured, self-checking report."""
    generated_utc = format_utc(parse_utc(None))
    acts: dict[str, Any] = {}
    checks: dict[str, bool] = {}

    # ------------------------------------------------------------- Act 1
    headline_service = PaintUrgentDispatchService.from_document(document)
    headline = headline_service.issue_document(document)
    headline_receipts = {item["order_id"]: item for item in headline["receipts"]}
    acts["act1_two_orders_deadline_workstation"] = {
        "title": "两张单同时提交：按交车时限裁定路径，唯一补漆工位只许一张单",
        "batch_status": headline["status"],
        "edf_deadline_order": headline["edf_deadline_order"],
        "rule_snapshot": headline["rule_snapshot"],
        "workstation_promises": headline["workstation_promises"],
        "stock_allocations": headline["stock_allocations"],
        "decisions": [_slim_receipt(item) for item in headline["receipts"]],
        "full_batch_receipt": headline,
    }
    promise_orders = [item["order_id"] for item in headline["workstation_promises"]]
    checks["act1_both_orders_issued"] = headline["summary"]["issued_count"] == 2
    checks["act1_workstation_promised_exactly_one_order"] = len(headline["workstation_promises"]) == 1
    if len(headline["receipts"]) == 2:
        edf_first = headline["edf_deadline_order"][0]
        first_receipt = headline_receipts.get(edf_first)
        checks["act1_edf_first_order_gets_paint_route_or_its_only_path"] = (
            first_receipt is not None
            and first_receipt["status"] == "ISSUED"
            and (first_receipt["selected_route"] or {}).get("timeline", {}).get("meets_deadline") is True
        )
    checks["act1_every_selected_route_meets_deadline"] = all(
        (receipt["selected_route"] or {}).get("timeline", {}).get("meets_deadline") is True
        for receipt in headline["receipts"]
        if receipt["status"] == "ISSUED"
    )
    checks["act1_receipt_has_basis"] = all(
        len(receipt["decision_basis"]) >= 4 for receipt in headline["receipts"]
    )

    # ------------------------------------------------------------- Act 2
    conc = document["rule_concurrency_drill"]
    registry = SubstitutionRuleRegistry()
    snap_v1 = registry.publish(
        conc["initial_rules"],
        issued_utc=str(conc.get("v1_published_utc", "2026-12-03T07:00:00Z")),
    )
    conc_service = PaintUrgentDispatchService(rule_registry=registry)
    common_kwargs: dict[str, Any] = {
        "now_utc": conc["now_utc"],
        "parts": conc["parts"],
        "stock": conc["stock"],
        "workstations": conc.get("workstations"),
        "blocked_lots": conc.get("blocked_lots"),
        "options": conc.get("options") or {},
    }
    probe_order = conc["probe_order"]

    v1_before = conc_service.issue_batch([probe_order], rules_snapshot=snap_v1, **common_kwargs)
    v1_before_receipt = v1_before["receipts"][0]

    snap_v2 = registry.publish(
        conc["update_rules"],
        issued_utc=str(conc.get("v2_published_utc", "2026-12-03T08:05:00Z")),
        expected_version=1,
    )
    active_snapshot = registry.active()
    v2_fresh = conc_service.issue_batch([probe_order], **common_kwargs)
    v2_receipt = v2_fresh["receipts"][0]
    v1_held_after = conc_service.issue_batch([probe_order], rules_snapshot=snap_v1, **common_kwargs)
    v1_held_receipt = v1_held_after["receipts"][0]

    cas_rejected = False
    cas_detail = ""
    try:
        registry.publish(conc["update_rules"], expected_version=1)
    except RuleVersionConflictError as err:
        cas_rejected = True
        cas_detail = str(err)

    old_target = str(conc.get("old_relation_target", "PC-CONC-OLD")).upper()
    demand = str(probe_order["demand_part_no"]).upper()
    old_edge_still_active = any(
        edge["source_part"] == demand and edge["target_part"] == old_target
        for edge in active_snapshot.to_dict()["directed_edges"]
    )
    v1_selected = v1_before_receipt.get("selected_route") or {}
    v2_selected = v2_receipt.get("selected_route") or {}
    held_selected = v1_held_receipt.get("selected_route") or {}

    def _edges_all_version(route: dict[str, Any], version: int) -> bool:
        return all(edge["rule_version"] == version for edge in route.get("path_edges", []))

    act2 = {
        "title": "厂端替代/双向互换规则并发更新：旧关系立即失效，单不混用新旧关系",
        "snapshot_v1": snap_v1.meta_dict(),
        "snapshot_v2": snap_v2.meta_dict(),
        "v1_resolution_before_update": _slim_receipt(v1_before_receipt),
        "v2_resolution_after_update": _slim_receipt(v2_receipt),
        "v1_pinned_resolution_after_update": _slim_receipt(v1_held_receipt),
        "active_old_edge_present_after_update": old_edge_still_active,
        "cas_stale_publish_rejected": cas_rejected,
        "cas_detail": cas_detail,
        "no_mix_evidence": {
            "v1_before_pin_version": v1_before_receipt["rule_pin"]["rule_snapshot_version"],
            "v2_fresh_pin_version": v2_receipt["rule_pin"]["rule_snapshot_version"],
            "held_after_pin_version": v1_held_receipt["rule_pin"]["rule_snapshot_version"],
            "held_after_all_edges_v1": _edges_all_version(held_selected, 1),
            "v1_route_uses_old_target": old_target in (v1_selected.get("path_part_nos") or []),
            "v2_route_uses_new_target": bool(v2_selected) and old_target not in (v2_selected.get("path_part_nos") or []),
            "held_route_unchanged_after_publish": (
                held_selected.get("path_part_nos") == v1_selected.get("path_part_nos")
            ),
        },
    }
    acts["act2_rule_version_concurrency"] = act2
    checks["act2_old_relations_invalidated_immediately"] = (
        active_snapshot.version == 2 and not old_edge_still_active
    )
    checks["act2_v2_uses_new_relation"] = bool(v2_selected) and old_target not in (
        v2_selected.get("path_part_nos") or []
    )
    checks["act2_pinned_v1_never_mixes_versions"] = (
        v1_held_receipt["rule_pin"]["rule_snapshot_version"] == 1
        and _edges_all_version(held_selected, 1)
        and held_selected.get("path_part_nos") == v1_selected.get("path_part_nos")
    )
    checks["act2_cas_stale_update_rejected"] = cas_rejected

    # ------------------------------------------------------------- Act 3
    trap_doc = document["fitment_trap_drill"]
    trap_service = PaintUrgentDispatchService.from_document(trap_doc)
    trap_result = trap_service.issue_document(trap_doc)
    trap_receipt = trap_result["receipts"][0]
    trap_codes = [
        reason.get("code")
        for audit in trap_receipt["rejected_paths"]
        for reason in audit.get("reasons", [])
    ]
    trap_evidence_stocked = [
        audit["path_part_nos"]
        for audit in trap_receipt["rejected_paths"]
        if any(item.get("available_qty", 0) > 0 for item in audit.get("terminal_lot_evidence", []))
    ]
    acts["act3_node_fitment_gate"] = {
        "title": "替代路上节点不适配平台/年款：末端有货也不放行",
        "batch_status": trap_result["status"],
        "receipt": _slim_receipt(trap_receipt),
        "rejected_path_codes": trap_codes,
        "paths_with_stocked_terminal_still_blocked": trap_evidence_stocked,
        "full_receipt": trap_receipt,
    }
    checks["act3_platform_mismatch_blocked"] = "FITMENT_PLATFORM_MISMATCH" in trap_codes
    checks["act3_year_mismatch_blocked"] = "FITMENT_YEAR_MISMATCH" in trap_codes
    checks["act3_stocked_terminal_not_released"] = (
        trap_receipt["status"] == "UNFULFILLABLE" and len(trap_evidence_stocked) >= 2
    )

    # ------------------------------------------------------------- Act 4
    inv_doc = document["timing_inversion_drill"]
    inv_service = PaintUrgentDispatchService.from_document(inv_doc)
    inv_result = inv_service.issue_document(inv_doc)
    inv_receipt = inv_result["receipts"][0]
    inv_selected = inv_receipt.get("selected_route") or {}
    inv_timeline = inv_selected.get("timeline") or {}
    inv_candidates = [
        {
            "route_id": route["route_id"],
            "path": route["path_part_nos"],
            "ready_utc": route["timeline"]["ready_utc"],
            "transport_hours": route["timeline"]["transport_hours"],
            "paint_hours": route["timeline"]["paint_hours"],
            "paint_required": route["timeline"]["paint_required"],
            "feasible": route["feasible"],
        }
        for route in inv_receipt["candidate_routes"]
    ]
    primer_route = next(
        (route for route in inv_receipt["candidate_routes"] if route["timeline"]["paint_required"]),
        None,
    )
    transfer_route = next(
        (
            route
            for route in inv_receipt["candidate_routes"]
            if not route["timeline"]["paint_required"]
            and route["terminal_part_no"] == inv_doc["orders"][0]["demand_part_no"]
        ),
        None,
    )
    inversion_holds = bool(
        primer_route and transfer_route
        and primer_route["timeline"]["part_arrival_utc"] <= transfer_route["timeline"]["part_arrival_utc"]
        and primer_route["timeline"]["ready_utc"] > transfer_route["timeline"]["ready_utc"]
    )
    acts["act4_primer_arrives_first_but_paint_is_slower"] = {
        "title": "底漆先到仓，但补漆总时长可能晚于调拨原漆件",
        "batch_status": inv_result["status"],
        "selected": _slim_receipt(inv_receipt),
        "candidate_timings": inv_candidates,
        "primer_arrival_vs_transfer": {
            "primer_part_arrival_utc": (primer_route or {}).get("timeline", {}).get("part_arrival_utc"),
            "transfer_part_arrival_utc": (transfer_route or {}).get("timeline", {}).get("part_arrival_utc"),
            "primer_ready_utc": (primer_route or {}).get("timeline", {}).get("ready_utc"),
            "transfer_ready_utc": (transfer_route or {}).get("timeline", {}).get("ready_utc"),
        },
        "inversion_detected_and_transfer_selected": inversion_holds
        and inv_selected.get("route_id") == (transfer_route or {}).get("route_id"),
        "full_receipt": inv_receipt,
    }
    checks["act4_timing_inversion_computed"] = inversion_holds
    checks["act4_faster_transfer_original_selected"] = (
        inv_receipt["status"] == "ISSUED"
        and inv_selected.get("route_id") == (transfer_route or {}).get("route_id")
    )

    all_passed = all(checks.values())
    return {
        "drill_id": f"PAINT-DRILL-{uuid.uuid4().hex[:10].upper()}",
        "generated_utc": generated_utc,
        "scenario_id": document.get("scenario_id", ""),
        "checks": checks,
        "all_checks_passed": all_passed,
        "acts": acts,
    }
