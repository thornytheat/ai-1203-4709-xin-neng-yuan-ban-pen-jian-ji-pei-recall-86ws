"""Typed contracts for M8 paint-shop urgent multi-level substitution issuance.

The module turns stockout parts into *fulfillable* urgent order receipts by:

1. pinning one versioned rule snapshot (factory substitution + bidirectional swap);
2. enumerating multi-level simple paths and gating **every** node on platform/year fitment;
3. verifying terminal lot stock / recall / halt status and computing honest ETAs
   (primer arrival + repaint vs direct transfer of original-paint parts);
4. adjudicating simultaneous orders against delivery deadlines and the exclusive
   single paint workstation, with a fully auditable decision basis.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RuleKind(StrEnum):
    """Two concurrency-updatable relationship families named by the business prompt."""

    FACTORY_SUBSTITUTION = "FACTORY_SUBSTITUTION"  # 厂端替代：有向厂方 Supersession
    INTERCHANGE = "INTERCHANGE"  # 双向互换：A<->B 对称互换规则

    @classmethod
    def normalize(cls, raw: str) -> "RuleKind":
        token = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
        aliases = {
            "FACTORY": cls.FACTORY_SUBSTITUTION,
            "FACTORY_REPLACEMENT": cls.FACTORY_SUBSTITUTION,
            "FACTORY_SUBSTITUTION": cls.FACTORY_SUBSTITUTION,
            "FACTORY_SUPERSESSION": cls.FACTORY_SUBSTITUTION,
            "SUPERSESSION": cls.FACTORY_SUBSTITUTION,
            "OEM_SUBSTITUTION": cls.FACTORY_SUBSTITUTION,
            "SUBSTITUTION": cls.FACTORY_SUBSTITUTION,
            "INTERCHANGE": cls.INTERCHANGE,
            "SWAP": cls.INTERCHANGE,
            "BIDIRECTIONAL_SWAP": cls.INTERCHANGE,
            "BIDIRECTIONAL_INTERCHANGE": cls.INTERCHANGE,
            "MUTUAL_INTERCHANGE": cls.INTERCHANGE,
            "KIT_COMPANION": cls.INTERCHANGE,
        }
        if token in aliases:
            return aliases[token]
        # Chinese labels may arrive directly in fixtures.
        if "厂端" in str(raw) or "替代" in str(raw) and "互换" not in str(raw):
            return cls.FACTORY_SUBSTITUTION
        if "互换" in str(raw) or "双向" in str(raw):
            return cls.INTERCHANGE
        raise ValueError(f"Unknown substitution rule kind: {raw!r}")


class TraversalDirection(StrEnum):
    FORWARD = "FORWARD"  # 沿规则声明方向
    REVERSE = "REVERSE"  # 沿双向互换的反向边


class OrderStatus(StrEnum):
    ISSUED = "ISSUED"  # 存在通过全部硬闸门且资源可承诺的推荐路线
    UNFULFILLABLE = "UNFULFILLABLE"  # 无任何能兑现的路线（回执如实说明）


class BatchStatus(StrEnum):
    ISSUED = "ISSUED"  # 全部订单出单
    PARTIAL = "PARTIAL"  # 部分出单
    NO_FULFILLABLE = "NO_FULFILLABLE"  # 全部无法兑现


class RejectCode(StrEnum):
    """Stable machine-readable rejection/attribution codes used in receipts."""

    PART_CATALOG_MISSING = "PART_CATALOG_MISSING"
    FITMENT_PLATFORM_MISMATCH = "FITMENT_PLATFORM_MISMATCH"
    FITMENT_YEAR_MISMATCH = "FITMENT_YEAR_MISMATCH"
    FITMENT_DATA_MISSING = "FITMENT_DATA_MISSING"
    TERMINAL_NO_STOCK = "TERMINAL_NO_DISPATCHABLE_STOCK"
    LOT_RECALL_BLACKLIST = "LOT_RECALL_BLACKLIST"
    LOT_WAREHOUSE_HALTED = "LOT_WAREHOUSE_HALTED"
    LOT_ZERO_QTY = "LOT_ZERO_QTY"
    DEADLINE_MISSED = "DEADLINE_MISSED"
    WORKSTATION_EXCLUSIVE = "WORKSTATION_EXCLUSIVE_PROMISE"
    STOCK_LOT_CAPACITY = "STOCK_LOT_QTY_CAPACITY"
    RULE_SNAPSHOT_MIX = "RULE_SNAPSHOT_MIX"
    MAX_HOPS_EXCEEDED = "MAX_HOPS_EXCEEDED"
    NO_PATH = "NO_SUBSTITUTION_PATH"


class RuleVersionConflictError(RuntimeError):
    """Raised when a rule publish carries a stale expected version (concurrent update CAS)."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Substitution rule version conflict: expected={expected_version}, actual={actual_version}"
        )


class RuleGraphCycleError(ValueError):
    """Raised when directed factory substitution rules contain a cycle."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        super().__init__(f"Cyclic factory substitution graph: {' -> '.join(cycle_path)}")


@dataclass(slots=True, frozen=True)
class RuleRecord:
    """One normalized relationship rule as published by the factory or swap desk."""

    rule_id: str
    source_part: str
    target_part: str
    kind: RuleKind
    bidirectional: bool
    published_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "source_part": self.source_part,
            "target_part": self.target_part,
            "kind": self.kind.value,
            "bidirectional": self.bidirectional,
            "published_version": self.published_version,
        }


@dataclass(slots=True, frozen=True)
class DirectedEdge:
    """A single traversable directed edge inside one pinned rule snapshot."""

    rule_id: str
    rule_version: int
    kind: RuleKind
    source: str
    target: str
    direction: TraversalDirection

    @property
    def edge_key(self) -> tuple[str, str, str]:
        return (self.source, self.target, self.kind.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "kind": self.kind.value,
            "source_part": self.source,
            "target_part": self.target,
            "traversal_direction": self.direction.value,
        }


@dataclass(slots=True, frozen=True)
class RuleSnapshot:
    """Immutable, version-pinned rule graph.

    An order/batch resolution binds exactly one snapshot; every traversed edge carries
    the snapshot version, so a concurrent publish can never mix old and new relations
    inside one receipt.
    """

    version: int
    digest: str
    published_utc: str
    rules: tuple[RuleRecord, ...]
    directed_edges: tuple[DirectedEdge, ...]
    adjacency: dict[str, tuple[DirectedEdge, ...]] = field(default_factory=dict)

    def meta_dict(self) -> dict[str, Any]:
        return {
            "rule_snapshot_version": self.version,
            "rule_snapshot_digest": self.digest,
            "published_utc": self.published_utc,
            "rule_count": len(self.rules),
            "directed_edge_count": len(self.directed_edges),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.meta_dict(),
            "rules": [rule.to_dict() for rule in self.rules],
            "directed_edges": [edge.to_dict() for edge in self.directed_edges],
        }


@dataclass(slots=True)
class PartInfo:
    """Catalog fitment record for a part node on a substitution path."""

    part_no: str
    name: str
    platform_codes: tuple[str, ...]
    model_years: tuple[int, ...]
    year_ranges: tuple[tuple[int, int], ...]
    paint_group: str
    paint_required_override: bool | None
    paint_hours: float | None
    raw: dict[str, Any]

    def platform_fits(self, platform_code: str) -> bool:
        wanted = str(platform_code or "").strip().upper()
        if not wanted:
            return False
        if any(code in {"*", "ALL", "ANY", "EV-GENERIC"} for code in self.platform_codes):
            return True
        return wanted in self.platform_codes

    def year_fits(self, model_year: int | None) -> bool:
        if model_year is None:
            return False
        year = int(model_year)
        if year in self.model_years:
            return True
        return any(low <= year <= high for low, high in self.year_ranges)

    def fitment_status(self, platform_code: str, model_year: int | None) -> tuple[str, str | None]:
        """Return ``(ok, reject_code)`` with the first failing gate code."""
        if not self.platform_codes:
            return False, RejectCode.FITMENT_DATA_MISSING.value
        if not self.platform_fits(platform_code):
            return False, RejectCode.FITMENT_PLATFORM_MISMATCH.value
        if not self.model_years and not self.year_ranges:
            return False, RejectCode.FITMENT_DATA_MISSING.value
        if not self.year_fits(model_year):
            return False, RejectCode.FITMENT_YEAR_MISMATCH.value
        return True, None

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.part_no,
            "part_name": self.name,
            "platform_code": self.platform_codes[0] if len(self.platform_codes) == 1 else "",
            "compatible_platforms": list(self.platform_codes),
            "fitment_years": list(self.model_years),
            "year_ranges": [list(pair) for pair in self.year_ranges],
            "paint_group": self.paint_group,
            "paint_required": self.paint_required_override,
            "paint_hours": self.paint_hours,
        }


@dataclass(slots=True)
class StockLot:
    """A dispatchable (or blocked) warehouse lot that can terminate a path."""

    warehouse_id: str
    part_no: str
    lot_code: str
    available_qty: int
    stock_status: str
    lead_time_hours: float
    region_code: str = ""
    arrival_offset_hours: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_lead_hours(self) -> float:
        if self.arrival_offset_hours is not None:
            return float(self.arrival_offset_hours)
        return float(self.lead_time_hours)

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouse_id": self.warehouse_id,
            "region_code": self.region_code,
            "oem_part_no": self.part_no,
            "lot_code": self.lot_code,
            "available_qty": self.available_qty,
            "stock_status": self.stock_status,
            "lead_time_hours": self.lead_time_hours,
            "arrival_offset_hours": self.arrival_offset_hours,
        }


@dataclass(slots=True)
class Workstation:
    """Shared paint booth / 补漆工位 with exclusive-promise capacity for one urgent batch."""

    workstation_id: str
    name: str
    warehouse_id: str
    capacity: int
    default_paint_hours: float
    available_at_utc: str
    exclusive_promise: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workstation_id": self.workstation_id,
            "name": self.name,
            "warehouse_id": self.warehouse_id,
            "capacity": self.capacity,
            "default_paint_hours": self.default_paint_hours,
            "available_at_utc": self.available_at_utc,
            "exclusive_promise": self.exclusive_promise,
        }


@dataclass(slots=True)
class UrgentOrder:
    """One simultaneously-submitted body-paint urgent order."""

    order_id: str
    claim_id: str
    vin: str
    platform_code: str
    model_year: int | None
    serving_warehouse_id: str
    demand_part_no: str
    submitted_utc: str
    delivery_deadline_utc: str
    paint_code: str
    qty: int
    urgency_tier: str
    paint_duration_hours: float | None
    installation_hours: float
    preferred_workstation_id: str
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "claim_id": self.claim_id,
            "vin": self.vin,
            "platform_code": self.platform_code,
            "model_year": self.model_year,
            "serving_warehouse_id": self.serving_warehouse_id,
            "demand_part_no": self.demand_part_no,
            "submitted_utc": self.submitted_utc,
            "delivery_deadline_utc": self.delivery_deadline_utc,
            "paint_code": self.paint_code,
            "qty": self.qty,
            "urgency_tier": self.urgency_tier,
            "paint_duration_hours": self.paint_duration_hours,
            "installation_hours": self.installation_hours,
            "preferred_workstation_id": self.preferred_workstation_id,
        }


@dataclass(slots=True)
class Timeline:
    """Honest end-to-end timing breakdown for a route."""

    submitted_utc: str
    part_arrival_utc: str
    transport_hours: float
    paint_required: bool
    paint_hours: float
    paint_start_utc: str | None
    paint_end_utc: str | None
    installation_hours: float
    ready_utc: str
    total_offset_hours: float
    deadline_utc: str
    slack_hours: float
    meets_deadline: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "submitted_utc": self.submitted_utc,
            "part_arrival_utc": self.part_arrival_utc,
            "transport_hours": self.transport_hours,
            "paint_required": self.paint_required,
            "paint_hours": self.paint_hours,
            "paint_start_utc": self.paint_start_utc,
            "paint_end_utc": self.paint_end_utc,
            "installation_hours": self.installation_hours,
            "ready_utc": self.ready_utc,
            "total_offset_hours": round(self.total_offset_hours, 3),
            "delivery_deadline_utc": self.deadline_utc,
            "slack_hours_vs_deadline": round(self.slack_hours, 3),
            "meets_deadline": self.meets_deadline,
        }


@dataclass(slots=True)
class ResourceClaim:
    """A resource reservation required by a route (lot quantity or exclusive booth)."""

    kind: str  # STOCK_LOT | WORKSTATION
    resource_id: str
    part_no: str
    lot_code: str
    warehouse_id: str
    qty: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_kind": self.kind,
            "resource_id": self.resource_id,
            "warehouse_id": self.warehouse_id,
            "oem_part_no": self.part_no,
            "lot_code": self.lot_code,
            "qty": self.qty,
        }


@dataclass(slots=True)
class RouteCandidate:
    """One evaluated multi-level path + terminal lot combination."""

    route_id: str
    order_id: str
    path_part_nos: tuple[str, ...]
    path_edges: tuple[DirectedEdge, ...]
    hop_count: int
    terminal_part_no: str
    terminal_part_name: str
    terminal_paint_group: str
    lot: StockLot
    workstation: Workstation | None
    timeline: Timeline
    resource_claims: tuple[ResourceClaim, ...]
    rule_pin: dict[str, Any]
    fitment_checks: tuple[dict[str, Any], ...]
    feasible: bool
    rejection_reasons: tuple[dict[str, Any], ...]
    rank_key: tuple[Any, ...] = field(default=(), repr=False)
    selection_notes: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "order_id": self.order_id,
            "path_part_nos": list(self.path_part_nos),
            "path_hops": self.hop_count,
            "path_edges": [edge.to_dict() for edge in self.path_edges],
            "terminal_part_no": self.terminal_part_no,
            "terminal_part_name": self.terminal_part_name,
            "terminal_paint_group": self.terminal_paint_group,
            "terminal_lot": self.lot.to_dict(),
            "workstation": self.workstation.to_dict() if self.workstation else None,
            "timeline": self.timeline.to_dict(),
            "resource_claims": [claim.to_dict() for claim in self.resource_claims],
            "rule_pin": self.rule_pin,
            "fitment_checks": list(self.fitment_checks),
            "feasible": self.feasible,
            "rejection_reasons": [dict(item) for item in self.rejection_reasons],
            "selection_notes": [dict(item) for item in self.selection_notes],
        }


@dataclass(slots=True)
class PathAudit:
    """Audit record for a path that never became a fulfillable candidate."""

    order_id: str
    path_part_nos: tuple[str, ...]
    path_edges: tuple[DirectedEdge, ...]
    hop_count: int
    blocking_node: str
    reasons: tuple[dict[str, Any], ...]
    terminal_lot_evidence: tuple[dict[str, Any], ...]
    rule_pin: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "path_part_nos": list(self.path_part_nos),
            "path_hops": self.hop_count,
            "path_edges": [edge.to_dict() for edge in self.path_edges],
            "blocking_node": self.blocking_node,
            "reasons": [dict(item) for item in self.reasons],
            "terminal_lot_evidence": [dict(item) for item in self.terminal_lot_evidence],
            "rule_pin": self.rule_pin,
        }


@dataclass(slots=True)
class WorkstationPromise:
    """Exclusive booth promise issued to exactly one order in the batch."""

    workstation_id: str
    workstation_name: str
    order_id: str
    route_id: str
    paint_start_utc: str
    paint_end_utc: str
    paint_hours: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "workstation_id": self.workstation_id,
            "workstation_name": self.workstation_name,
            "order_id": self.order_id,
            "route_id": self.route_id,
            "paint_start_utc": self.paint_start_utc,
            "paint_end_utc": self.paint_end_utc,
            "paint_hours": self.paint_hours,
            "exclusive": True,
        }


@dataclass(slots=True)
class StockAllocation:
    """Lot quantity committed to an issued route."""

    warehouse_id: str
    part_no: str
    lot_code: str
    order_id: str
    route_id: str
    qty: int
    available_qty_before: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouse_id": self.warehouse_id,
            "oem_part_no": self.part_no,
            "lot_code": self.lot_code,
            "order_id": self.order_id,
            "route_id": self.route_id,
            "allocated_qty": self.qty,
            "available_qty_before": self.available_qty_before,
        }


@dataclass(slots=True)
class OrderReceipt:
    """Per-order fulfillment receipt: the recommendable result plus its full basis."""

    receipt_id: str
    order: UrgentOrder
    status: OrderStatus
    selected_route: RouteCandidate | None
    workstation_promise: WorkstationPromise | None
    stock_allocation: StockAllocation | None
    decision_basis: tuple[str, ...]
    candidate_routes: tuple[RouteCandidate, ...]
    rejected_paths: tuple[PathAudit, ...]
    rejected_routes: tuple[RouteCandidate, ...]
    rule_pin: dict[str, Any]
    recorded_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order.order_id,
            "claim_id": self.order.claim_id,
            "status": self.status.value,
            "vehicle": {
                "vin": self.order.vin,
                "platform_code": self.order.platform_code,
                "model_year": self.order.model_year,
            },
            "serving_warehouse_id": self.order.serving_warehouse_id,
            "demand_part_no": self.order.demand_part_no,
            "submitted_utc": self.order.submitted_utc,
            "delivery_deadline_utc": self.order.delivery_deadline_utc,
            "urgency_tier": self.order.urgency_tier,
            "selected_route": self.selected_route.to_dict() if self.selected_route else None,
            "workstation_assignment": self.workstation_promise.to_dict() if self.workstation_promise else None,
            "stock_allocation": self.stock_allocation.to_dict() if self.stock_allocation else None,
            "decision_basis": list(self.decision_basis),
            "candidate_routes": [route.to_dict() for route in self.candidate_routes],
            "rejected_routes": [route.to_dict() for route in self.rejected_routes],
            "rejected_paths": [audit.to_dict() for audit in self.rejected_paths],
            "rule_pin": self.rule_pin,
            "recorded_utc": self.recorded_utc,
        }


@dataclass(slots=True)
class BatchIssueResult:
    """Batch adjudication receipt for simultaneously submitted urgent orders."""

    batch_id: str
    status: BatchStatus
    submitted_utc: str
    generated_utc: str
    rule_snapshot: RuleSnapshot
    options: dict[str, Any]
    edf_order: tuple[str, ...]
    workstation_promises: tuple[WorkstationPromise, ...]
    stock_allocations: tuple[StockAllocation, ...]
    adjudication_log: tuple[dict[str, Any], ...]
    receipts: tuple[OrderReceipt, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "status": self.status.value,
            "submitted_utc": self.submitted_utc,
            "generated_utc": self.generated_utc,
            "rule_snapshot": self.rule_snapshot.meta_dict(),
            "options": self.options,
            "edf_deadline_order": list(self.edf_order),
            "workstation_promises": [item.to_dict() for item in self.workstation_promises],
            "stock_allocations": [item.to_dict() for item in self.stock_allocations],
            "adjudication_log": list(self.adjudication_log),
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "summary": self.summary,
        }
