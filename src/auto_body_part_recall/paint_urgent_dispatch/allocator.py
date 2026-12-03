"""Deadline-aware simultaneous-order adjudication with exclusive paint booth promise."""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .models import (
    RejectCode,
    RouteCandidate,
    StockAllocation,
    UrgentOrder,
    WorkstationPromise,
)
from .resolver import OrderEvaluation
from .timeutil import parse_utc

INF_HOURS = 10**6
ENUMERATION_LEAF_CAP = 200_000


@dataclass(slots=True)
class AllocationResult:
    selection: dict[str, RouteCandidate | None]
    edf_order: tuple[UrgentOrder, ...]
    workstation_promises: tuple[WorkstationPromise, ...]
    stock_allocations: tuple[StockAllocation, ...]
    decision_log: tuple[dict[str, Any], ...]
    considered_assignments: int
    search_mode: str
    optimal_key: tuple[Any, ...]

    def selected_for(self, order_id: str) -> RouteCandidate | None:
        return self.selection.get(order_id)


def edf_ordering(orders: Sequence[UrgentOrder]) -> tuple[UrgentOrder, ...]:
    """Earliest delivery deadline first; ties broken by submit time then order id."""
    return tuple(
        sorted(
            orders,
            key=lambda order: (
                parse_utc(order.delivery_deadline_utc),
                parse_utc(order.submitted_utc),
                order.order_id,
            ),
        )
    )


def _resource_capacity_maps(evaluations: Sequence[OrderEvaluation]) -> tuple[
    dict[str, int],  # workstation_id -> capacity
    dict[str, int],  # stock resource_id -> available qty
    dict[str, Any],  # workstation_id -> Workstation
]:
    ws_capacity: dict[str, int] = {}
    ws_by_id: dict[str, Any] = {}
    stock_capacity: dict[str, int] = {}
    for evaluation in evaluations:
        for route in evaluation.feasible_routes:
            if route.workstation is not None:
                ws_capacity[route.workstation.workstation_id] = route.workstation.capacity
                ws_by_id[route.workstation.workstation_id] = route.workstation
            for claim in route.resource_claims:
                if claim.kind == "STOCK_LOT":
                    stock_capacity[claim.resource_id] = max(
                        stock_capacity.get(claim.resource_id, 0),
                        int(route.lot.available_qty),
                    )
    return ws_capacity, stock_capacity, ws_by_id


def _assignment_resources(
    selection: dict[str, RouteCandidate | None],
) -> tuple[dict[str, int], dict[str, int]]:
    ws_usage: dict[str, int] = {}
    stock_usage: dict[str, int] = {}
    for route in selection.values():
        if route is None:
            continue
        for claim in route.resource_claims:
            if claim.kind == "WORKSTATION":
                ws_usage[claim.resource_id] = ws_usage.get(claim.resource_id, 0) + claim.qty
            elif claim.kind == "STOCK_LOT":
                stock_usage[claim.resource_id] = stock_usage.get(claim.resource_id, 0) + claim.qty
    return ws_usage, stock_usage


def _feasible_assignment(
    selection: dict[str, RouteCandidate | None],
    ws_capacity: dict[str, int],
    stock_capacity: dict[str, int],
    exclusive_promise: bool,
) -> bool:
    ws_usage, stock_usage = _assignment_resources(selection)
    for ws_id, used in ws_usage.items():
        capacity = 1 if exclusive_promise else int(ws_capacity.get(ws_id, 1))
        if used > capacity:
            return False
    for resource_id, used in stock_usage.items():
        if used > int(stock_capacity.get(resource_id, 0)):
            return False
    return True


def _objective_key(
    selection: dict[str, RouteCandidate | None],
    edf: tuple[UrgentOrder, ...],
) -> tuple[Any, ...]:
    """Lexicographic EDF objective.

    1. maximize number of issued orders;
    2. walk orders by ascending delivery deadline and prefer an issued, earlier-ready
       route for the earliest-deadline order first (deadline adjudication);
    3. deterministic hop/route-id tie-breaks.
    """
    issued = sum(1 for route in selection.values() if route is not None)
    key: list[Any] = [-issued]
    for order in edf:
        route = selection.get(order.order_id)
        if route is None:
            key.append((1, INF_HOURS, 99, "~"))
        else:
            key.append(
                (
                    0,
                    float(route.timeline.total_offset_hours),
                    int(route.hop_count),
                    route.route_id,
                )
            )
    return tuple(key)


def _greedy_edf_fallback(
    evaluations_by_id: dict[str, OrderEvaluation],
    edf: tuple[UrgentOrder, ...],
    ws_capacity: dict[str, int],
    stock_capacity: dict[str, int],
    exclusive_promise: bool,
) -> dict[str, RouteCandidate | None]:
    """Large-batch fallback: EDF orders claim their best ranked route that still fits."""
    selection: dict[str, RouteCandidate | None] = {}
    for order in edf:
        chosen: RouteCandidate | None = None
        for candidate in evaluations_by_id[order.order_id].feasible_routes:
            trial = dict(selection)
            trial[order.order_id] = candidate
            if _feasible_assignment(trial, ws_capacity, stock_capacity, exclusive_promise):
                chosen = candidate
                break
        selection[order.order_id] = chosen
    return selection


def adjudicate_batch(
    evaluations: Sequence[OrderEvaluation],
    *,
    exclusive_workstation_promise: bool = True,
) -> AllocationResult:
    """Find the deadline-aware optimal feasible route assignment for all simultaneous orders."""
    if not evaluations:
        return AllocationResult((), (), (), (), 0, "EMPTY", ())

    orders = [evaluation.order for evaluation in evaluations]
    edf = edf_ordering(orders)
    evaluations_by_id = {evaluation.order.order_id: evaluation for evaluation in evaluations}
    ws_capacity, stock_capacity, _ws_by_id = _resource_capacity_maps(evaluations)

    option_lists: list[list[RouteCandidate | None]] = [
        [None, *evaluations_by_id[order.order_id].feasible_routes] for order in edf
    ]
    total_combinations = 1
    for options in option_lists:
        total_combinations *= max(1, len(options))

    search_mode = "exhaustive_edf"
    best_selection: dict[str, RouteCandidate | None] | None = None
    best_key: tuple[Any, ...] | None = None
    considered = 0

    if total_combinations <= ENUMERATION_LEAF_CAP:
        for combo in itertools.product(*option_lists):
            considered += 1
            selection = {order.order_id: candidate for order, candidate in zip(edf, combo)}
            if not _feasible_assignment(
                selection, ws_capacity, stock_capacity, exclusive_workstation_promise
            ):
                continue
            key = _objective_key(selection, edf)
            if best_key is None or key < best_key:
                best_key = key
                best_selection = selection
    else:
        search_mode = "greedy_edf_fallback"
        best_selection = _greedy_edf_fallback(
            evaluations_by_id, edf, ws_capacity, stock_capacity, exclusive_workstation_promise
        )
        best_key = _objective_key(best_selection, edf)
        considered = total_combinations

    assert best_selection is not None and best_key is not None

    promises: list[WorkstationPromise] = []
    allocations: list[StockAllocation] = []
    for order in edf:
        route = best_selection[order.order_id]
        if route is None:
            continue
        if route.workstation is not None and route.timeline.paint_start_utc and route.timeline.paint_end_utc:
            promises.append(
                WorkstationPromise(
                    workstation_id=route.workstation.workstation_id,
                    workstation_name=route.workstation.name,
                    order_id=order.order_id,
                    route_id=route.route_id,
                    paint_start_utc=route.timeline.paint_start_utc,
                    paint_end_utc=route.timeline.paint_end_utc,
                    paint_hours=route.timeline.paint_hours,
                )
            )
        for claim in route.resource_claims:
            if claim.kind != "STOCK_LOT":
                continue
            allocations.append(
                StockAllocation(
                    warehouse_id=claim.warehouse_id,
                    part_no=claim.part_no,
                    lot_code=claim.lot_code,
                    order_id=order.order_id,
                    route_id=route.route_id,
                    qty=claim.qty,
                    available_qty_before=int(stock_capacity.get(claim.resource_id, 0)),
                )
            )

    log: list[dict[str, Any]] = []
    awarded_ws: dict[str, str] = {promise.workstation_id: promise.order_id for promise in promises}
    consumed_stock: dict[str, int] = {}
    for allocation in allocations:
        resource_id = f"{allocation.warehouse_id}|{allocation.part_no}|{allocation.lot_code}"
        consumed_stock[resource_id] = consumed_stock.get(resource_id, 0) + allocation.qty

    for rank, order in enumerate(edf):
        route = best_selection[order.order_id]
        entry: dict[str, Any] = {
            "deadline_rank_edf": rank + 1,
            "order_id": order.order_id,
            "delivery_deadline_utc": order.delivery_deadline_utc,
            "submitted_utc": order.submitted_utc,
            "decision": "ISSUED" if route is not None else "UNFULFILLABLE",
            "selected_route_id": route.route_id if route else None,
            "selected_path_part_nos": list(route.path_part_nos) if route else None,
            "ready_utc": route.timeline.ready_utc if route else None,
            "meets_deadline": route.timeline.meets_deadline if route else False,
            "workstation_id": route.workstation.workstation_id if route and route.workstation else None,
            "workstation_awarded_to": awarded_ws.get(
                route.workstation.workstation_id, ""
            )
            if route and route.workstation
            else "",
            "resource_contention": [],
        }
        if route is None:
            entry["reason"] = "NO_FEASIBLE_ROUTE_AFTER_RESOURCE_ADJUDICATION"

        contention: list[dict[str, Any]] = []
        for candidate in evaluations_by_id[order.order_id].feasible_routes:
            if route is not None and candidate.route_id == route.route_id:
                continue
            notes = _contention_notes(
                candidate, best_selection, awarded_ws, consumed_stock, stock_capacity,
                exclusive_workstation_promise,
            )
            if notes:
                contention.append({"route_id": candidate.route_id, "notes": notes})
                candidate.selection_notes = tuple(
                    {
                        "code": note["code"],
                        "detail": note["detail"],
                        "competing_order_id": note.get("competing_order_id", ""),
                    }
                    for note in notes
                )
        entry["resource_contention"] = contention
        log.append(entry)

    return AllocationResult(
        selection=best_selection,
        edf_order=edf,
        workstation_promises=tuple(promises),
        stock_allocations=tuple(allocations),
        decision_log=tuple(log),
        considered_assignments=considered,
        search_mode=search_mode,
        optimal_key=best_key,
    )


def _contention_notes(
    candidate: RouteCandidate,
    selection: dict[str, RouteCandidate | None],
    awarded_ws: dict[str, str],
    consumed_stock: dict[str, int],
    stock_capacity: dict[str, int],
    exclusive_promise: bool,
) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    selected_by_order = {oid: route for oid, route in selection.items() if route is not None}

    for claim in candidate.resource_claims:
        if claim.kind == "WORKSTATION":
            winner = awarded_ws.get(claim.resource_id)
            if winner and winner != candidate.order_id:
                code = (
                    RejectCode.WORKSTATION_EXCLUSIVE.value
                    if exclusive_promise
                    else RejectCode.WORKSTATION_EXCLUSIVE.value
                )
                notes.append(
                    {
                        "code": code,
                        "resource_id": claim.resource_id,
                        "competing_order_id": winner,
                        "detail": (
                            f"补漆工位 {claim.resource_id} 本批按交车时限裁定仅许诺给单 "
                            f"{winner}，本单候选路线 {candidate.route_id} 不能重复占用"
                        ),
                    }
                )
        elif claim.kind == "STOCK_LOT":
            resource_id = claim.resource_id
            consumers = [
                oid
                for oid, route in selected_by_order.items()
                if route is not None
                and any(c.resource_id == resource_id and c.kind == "STOCK_LOT" for c in route.resource_claims)
            ]
            used = consumed_stock.get(resource_id, 0)
            capacity = int(stock_capacity.get(resource_id, 0))
            if resource_id in {
                c.resource_id
                for route in selected_by_order.values()
                if route is not None
                for c in route.resource_claims
                if c.kind == "STOCK_LOT"
            } and used + claim.qty > capacity:
                notes.append(
                    {
                        "code": RejectCode.STOCK_LOT_CAPACITY.value,
                        "resource_id": resource_id,
                        "competing_order_id": ",".join(consumers),
                        "detail": (
                            f"批次 {resource_id} 可用 {capacity} 件，已许给 {consumers}，"
                            f"本单还需 {claim.qty} 件，超容量不可重复承诺"
                        ),
                    }
                )
    if not notes:
        notes.append(
            {
                "code": "OUTRANKED_BY_DEADLINE_OPTIMAL_SELECTION",
                "resource_id": "",
                "competing_order_id": "",
                "detail": (
                    f"候选 {candidate.route_id} 单独可行（最早可交付 {candidate.timeline.ready_utc}），"
                    "但在全批交车时限 EDF 最优裁定中被本单更优路线取代"
                ),
            }
        )
    return notes
