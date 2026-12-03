"""Multi-level substitution path enumeration with node-wise fitment and lot gates."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Sequence

from .models import (
    PathAudit,
    RejectCode,
    RouteCandidate,
    RuleSnapshot,
    StockLot,
    Timeline,
    UrgentOrder,
    Workstation,
    ResourceClaim,
)
from .timeutil import add_hours, format_utc, hours_between, parse_utc, round_hours


@dataclass(slots=True)
class OrderEvaluation:
    """All resolved options for one order under one pinned rule snapshot."""

    order: UrgentOrder
    feasible_routes: tuple[RouteCandidate, ...] = ()
    rejected_routes: tuple[RouteCandidate, ...] = ()
    rejected_paths: tuple[PathAudit, ...] = ()
    path_count: int = 0

    def route_by_id(self, route_id: str) -> RouteCandidate | None:
        for route in (*self.feasible_routes, *self.rejected_routes):
            if route.route_id == route_id:
                return route
        return None


def _route_id(order_id: str, path_nodes: Sequence[str], lot: StockLot) -> str:
    raw = "|".join([order_id, ">".join(path_nodes), lot.warehouse_id, lot.part_no, lot.lot_code])
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10].upper()
    return f"RTE-{digest}"


def enumerate_simple_paths(
    snapshot: RuleSnapshot,
    start_part: str,
    max_hops: int,
) -> list[tuple[tuple[str, ...], tuple[Any, ...]]]:
    """Enumerate every simple path (including the zero-hop demand path) up to ``max_hops``.

    Interchange graphs contain symmetric edges and therefore cycles; the visited-node
    guard makes traversal terminate while still revealing multi-level chains.
    """
    paths: list[tuple[tuple[str, ...], tuple[Any, ...]]] = []

    def dfs(node: str, nodes: list[str], edges: list[Any], visited: set[str]) -> None:
        paths.append((tuple(nodes), tuple(edges)))
        if len(edges) >= max_hops:
            return
        for edge in snapshot.adjacency.get(node, ()):
            nxt = edge.target
            if nxt in visited:
                continue
            visited.add(nxt)
            nodes.append(nxt)
            edges.append(edge)
            dfs(nxt, nodes, edges, visited)
            edges.pop()
            nodes.pop()
            visited.remove(nxt)

    dfs(start_part, [start_part], [], {start_part})
    paths.sort(key=lambda item: (len(item[0]), item[0]))
    return paths


def resolve_paint_process(
    part: Any,
    order: UrgentOrder,
    workstation: Workstation | None,
    default_paint_hours: float,
) -> tuple[bool, float]:
    """Decide whether the terminal part needs repaint and how many booth hours it consumes."""
    if part is not None and part.paint_required_override is not None:
        required = bool(part.paint_required_override)
    else:
        paint_group = str(getattr(part, "paint_group", "UNPAINTED") or "UNPAINTED").strip().upper()
        primer_groups = {"PRIMER_E_COAT", "PRIMER", "E_COAT", "PRIMER_COAT", "E-COAT"}
        if paint_group in primer_groups:
            required = True
        elif paint_group in {"UNPAINTED", "NONE", "NA", ""}:
            required = False
        elif order.paint_code and paint_group and paint_group != order.paint_code:
            # A differently finished painted panel still has to be repainted to the car color.
            required = True
        else:
            required = False

    if not required:
        return False, 0.0

    if order.paint_duration_hours is not None and order.paint_duration_hours > 0:
        hours = float(order.paint_duration_hours)
    elif part is not None and part.paint_hours is not None and part.paint_hours > 0:
        hours = float(part.paint_hours)
    elif workstation is not None and workstation.default_paint_hours > 0:
        hours = float(workstation.default_paint_hours)
    else:
        hours = float(default_paint_hours)
    return True, hours


def select_workstation(order: UrgentOrder, workstations: Sequence[Workstation]) -> Workstation | None:
    if not workstations:
        return None
    if order.preferred_workstation_id:
        for ws in workstations:
            if ws.workstation_id == order.preferred_workstation_id:
                return ws
    if order.serving_warehouse_id:
        matched = [ws for ws in workstations if ws.warehouse_id == order.serving_warehouse_id]
        if matched:
            return sorted(matched, key=lambda ws: (ws.workstation_id, parse_utc(ws.available_at_utc)))[0]
    if len(workstations) == 1:
        return workstations[0]
    return sorted(workstations, key=lambda ws: (parse_utc(ws.available_at_utc), ws.workstation_id))[0]


class MultiLevelPathResolver:
    """Resolve one order against a pinned rule snapshot with full path gating."""

    def __init__(
        self,
        max_hops: int = 4,
        strict_fitment: bool = True,
        default_paint_hours: float = 4.0,
    ) -> None:
        self.max_hops = max(1, int(max_hops))
        self.strict_fitment = bool(strict_fitment)
        self.default_paint_hours = float(default_paint_hours)

    def evaluate_order(
        self,
        order: UrgentOrder,
        snapshot: RuleSnapshot,
        catalog: dict[str, Any],
        stock_index: dict[str, list[StockLot]],
        workstations: Sequence[Workstation],
        blocked_keys: frozenset[tuple[str, str]],
        blocked_details: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> OrderEvaluation:
        blocked_details = blocked_details or {}
        pin = snapshot.meta_dict()
        ws = select_workstation(order, workstations)
        paths = enumerate_simple_paths(snapshot, order.demand_part_no, self.max_hops)

        feasible: list[RouteCandidate] = []
        rejected_routes: list[RouteCandidate] = []
        rejected_paths: list[PathAudit] = []

        for path_nodes, path_edges in paths:
            fitment_checks: list[dict[str, Any]] = []
            path_block_reasons: list[dict[str, Any]] = []
            blocking_node = ""

            for node_no in path_nodes:
                part = catalog.get(node_no)
                if part is None:
                    code = RejectCode.PART_CATALOG_MISSING.value
                    fitment_checks.append(
                        {"part_no": node_no, "ok": False, "reject_code": code, "detail": "件号不在适配目录中"}
                    )
                    if not blocking_node:
                        blocking_node = node_no
                        path_block_reasons.append(
                            {"code": code, "node": node_no, "detail": f"替代路径节点 {node_no} 缺少平台/年款适配目录"}
                        )
                    continue

                ok, reject_code = part.fitment_status(order.platform_code, order.model_year)
                check = {
                    "part_no": node_no,
                    "part_name": part.name,
                    "platform_required": order.platform_code,
                    "vehicle_model_year": order.model_year,
                    "platform_codes": list(part.platform_codes),
                    "fitment_years": list(part.model_years),
                    "year_ranges": [list(pair) for pair in part.year_ranges],
                    "ok": ok,
                }
                if not ok and reject_code is not None:
                    check["reject_code"] = reject_code
                    if reject_code == RejectCode.FITMENT_PLATFORM_MISMATCH.value:
                        check["detail"] = (
                            f"节点 {node_no} 适配平台 {list(part.platform_codes)} 与车辆平台 "
                            f"{order.platform_code} 不一致"
                        )
                    elif reject_code == RejectCode.FITMENT_YEAR_MISMATCH.value:
                        check["detail"] = (
                            f"节点 {node_no} 适配年款 {list(part.model_years) + [list(r) for r in part.year_ranges]} "
                            f"不含车辆年款 {order.model_year}"
                        )
                    else:
                        check["detail"] = f"节点 {node_no} 缺少平台/年款适配数据，严格模式下不得放行"
                    if self.strict_fitment:
                        if not blocking_node:
                            blocking_node = node_no
                            path_block_reasons.append({"code": reject_code, "node": node_no, "detail": check["detail"]})
                else:
                    check["detail"] = "平台与年款均适配"
                fitment_checks.append(check)

            if blocking_node:
                # Hard path-level gate: even a stocked terminal cannot be released
                # when ANY node on the substitution path is incompatible/unknown.
                terminal_no = path_nodes[-1]
                evidence = self._terminal_evidence(terminal_no, stock_index, blocked_keys, blocked_details)
                rejected_paths.append(
                    PathAudit(
                        order_id=order.order_id,
                        path_part_nos=path_nodes,
                        path_edges=path_edges,
                        hop_count=len(path_edges),
                        blocking_node=blocking_node,
                        reasons=tuple(path_block_reasons),
                        terminal_lot_evidence=tuple(evidence),
                        rule_pin=pin,
                    )
                )
                continue

            terminal_no = path_nodes[-1]
            terminal_part = catalog.get(terminal_no)
            lots = stock_index.get(terminal_no, [])
            if not lots:
                reasons = [
                    {
                        "code": RejectCode.TERMINAL_NO_STOCK.value,
                        "node": terminal_no,
                        "detail": f"路径末端 {terminal_no} 在全部仓配节点均无库存批次",
                    }
                ]
                rejected_paths.append(
                    PathAudit(
                        order_id=order.order_id,
                        path_part_nos=path_nodes,
                        path_edges=path_edges,
                        hop_count=len(path_edges),
                        blocking_node=terminal_no,
                        reasons=tuple(reasons),
                        terminal_lot_evidence=(),
                        rule_pin=pin,
                    )
                )
                continue

            for lot in lots:
                lot_reasons = self._lot_gate_reasons(lot, blocked_keys, blocked_details)
                timeline, paint_required, paint_hours = self._build_timeline(
                    order, lot, terminal_part, ws
                )
                claims = self._build_claims(order, lot, paint_required, ws)
                candidate = RouteCandidate(
                    route_id=_route_id(order.order_id, path_nodes, lot),
                    order_id=order.order_id,
                    path_part_nos=path_nodes,
                    path_edges=path_edges,
                    hop_count=len(path_edges),
                    terminal_part_no=terminal_no,
                    terminal_part_name=terminal_part.name if terminal_part else terminal_no,
                    terminal_paint_group=(terminal_part.paint_group if terminal_part else ""),
                    lot=lot,
                    workstation=ws if paint_required else None,
                    timeline=timeline,
                    resource_claims=claims,
                    rule_pin=pin,
                    fitment_checks=tuple(fitment_checks),
                    feasible=not lot_reasons and timeline.meets_deadline,
                    rejection_reasons=tuple(lot_reasons
                        + ([{"code": RejectCode.DEADLINE_MISSED.value,
                             "node": terminal_no,
                             "detail": (
                                 f"最早可交付 {timeline.ready_utc} 晚于交车时限 "
                                 f"{timeline.deadline_utc}（缺口 {abs(round_hours(timeline.slack_hours))}h）"
                             )}]
                        if not timeline.meets_deadline else [])),
                )
                candidate.rank_key = (
                    timeline.ready_utc,
                    int(candidate.hop_count),
                    round_hours(timeline.transport_hours + timeline.paint_hours),
                    candidate.route_id,
                )
                if candidate.feasible:
                    feasible.append(candidate)
                else:
                    rejected_routes.append(candidate)

        feasible.sort(key=lambda route: route.rank_key)
        rejected_routes.sort(
            key=lambda route: (
                0 if any(r["code"] == RejectCode.DEADLINE_MISSED.value for r in route.rejection_reasons) else 1,
                route.timeline.ready_utc,
                route.route_id,
            )
        )
        rejected_paths.sort(key=lambda audit: (audit.blocking_node != order.demand_part_no, audit.path_part_nos))
        return OrderEvaluation(
            order=order,
            feasible_routes=tuple(feasible),
            rejected_routes=tuple(rejected_routes),
            rejected_paths=tuple(rejected_paths),
            path_count=len(paths),
        )

    def _terminal_evidence(
        self,
        terminal_no: str,
        stock_index: dict[str, list[StockLot]],
        blocked_keys: frozenset[tuple[str, str]],
        blocked_details: dict[tuple[str, str], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        for lot in stock_index.get(terminal_no, []):
            reasons = self._lot_gate_reasons(lot, blocked_keys, blocked_details)
            evidence.append(
                {
                    "warehouse_id": lot.warehouse_id,
                    "lot_code": lot.lot_code,
                    "available_qty": lot.available_qty,
                    "stock_status": lot.stock_status,
                    "gate_reasons": [item["code"] for item in reasons],
                }
            )
        return evidence

    @staticmethod
    def _lot_gate_reasons(
        lot: StockLot,
        blocked_keys: frozenset[tuple[str, str]],
        blocked_details: dict[tuple[str, str], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        reasons: list[dict[str, Any]] = []
        bl = blocked_details.get((lot.part_no, lot.lot_code))
        if (lot.part_no, lot.lot_code) in blocked_keys:
            reasons.append(
                {
                    "code": RejectCode.LOT_RECALL_BLACKLIST.value,
                    "node": lot.part_no,
                    "warehouse_id": lot.warehouse_id,
                    "lot_code": lot.lot_code,
                    "bulletin_id": str((bl or {}).get("bulletin_id", "")),
                    "detail": str((bl or {}).get("defect_reason", "该批次命中厂端缺陷召回黑名单，禁止放行")),
                }
            )
        if lot.stock_status == "HALTED":
            reasons.append(
                {
                    "code": RejectCode.LOT_WAREHOUSE_HALTED.value,
                    "node": lot.part_no,
                    "warehouse_id": lot.warehouse_id,
                    "lot_code": lot.lot_code,
                    "detail": f"仓 {lot.warehouse_id} 对批次 {lot.lot_code} 停发",
                }
            )
        if lot.available_qty <= 0 or lot.stock_status == "DEPLETED":
            reasons.append(
                {
                    "code": RejectCode.LOT_ZERO_QTY.value,
                    "node": lot.part_no,
                    "warehouse_id": lot.warehouse_id,
                    "lot_code": lot.lot_code,
                    "detail": f"批次 {lot.lot_code} 在 {lot.warehouse_id} 可承诺数量为 0（{lot.stock_status}）",
                }
            )
        return reasons

    def _build_timeline(
        self,
        order: UrgentOrder,
        lot: StockLot,
        part: Any,
        workstation: Workstation | None,
    ) -> tuple[Timeline, bool, float]:
        submitted = parse_utc(order.submitted_utc)
        arrival = add_hours(submitted, lot.effective_lead_hours)
        paint_required, paint_hours = resolve_paint_process(part, order, workstation, self.default_paint_hours)

        paint_start = None
        paint_end = None
        if paint_required and workstation is not None:
            ws_ready = parse_utc(workstation.available_at_utc, default=submitted)
            paint_start = max(arrival, ws_ready)
            paint_end = add_hours(paint_start, paint_hours)
            process_finish = paint_end
        else:
            process_finish = arrival

        ready = add_hours(process_finish, order.installation_hours)
        deadline = parse_utc(order.delivery_deadline_utc)
        slack = hours_between(deadline, ready)
        return (
            Timeline(
                submitted_utc=format_utc(submitted),
                part_arrival_utc=format_utc(arrival),
                transport_hours=round_hours(lot.effective_lead_hours),
                paint_required=paint_required,
                paint_hours=round_hours(paint_hours),
                paint_start_utc=format_utc(paint_start) if paint_start else None,
                paint_end_utc=format_utc(paint_end) if paint_end else None,
                installation_hours=round_hours(order.installation_hours),
                ready_utc=format_utc(ready),
                total_offset_hours=round_hours(hours_between(ready, submitted)),
                deadline_utc=format_utc(deadline),
                slack_hours=round_hours(slack),
                meets_deadline=slack >= -_EPS,
            ),
            paint_required,
            paint_hours,
        )

    @staticmethod
    def _build_claims(
        order: UrgentOrder,
        lot: StockLot,
        paint_required: bool,
        workstation: Workstation | None,
    ) -> tuple[ResourceClaim, ...]:
        claims = [
            ResourceClaim(
                kind="STOCK_LOT",
                resource_id=f"{lot.warehouse_id}|{lot.part_no}|{lot.lot_code}",
                part_no=lot.part_no,
                lot_code=lot.lot_code,
                warehouse_id=lot.warehouse_id,
                qty=order.qty,
            )
        ]
        if paint_required and workstation is not None:
            claims.append(
                ResourceClaim(
                    kind="WORKSTATION",
                    resource_id=workstation.workstation_id,
                    part_no=lot.part_no,
                    lot_code="",
                    warehouse_id=workstation.warehouse_id,
                    qty=1,
                )
            )
        return tuple(claims)


# Tolerance for float-hour boundary comparisons (e.g. exactly on deadline).
_EPS = 1e-9
