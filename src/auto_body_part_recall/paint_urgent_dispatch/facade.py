"""Facade for M8 paint-shop urgent multi-level substitution issuance."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .allocator import adjudicate_batch
from .loading import (
    parse_blocked_lot_details,
    parse_blocked_lots,
    parse_orders,
    parse_parts,
    parse_stock,
    parse_workstations,
)
from .models import (
    BatchIssueResult,
    BatchStatus,
    OrderReceipt,
    OrderStatus,
    RouteCandidate,
    RuleSnapshot,
)
from .resolver import MultiLevelPathResolver, OrderEvaluation
from .rules import SubstitutionRuleRegistry
from .timeutil import format_utc, hours_between, parse_utc


def _now_iso() -> str:
    return format_utc(datetime.now(timezone.utc))


class PaintUrgentDispatchService:
    """Issue fulfillable paint-shop urgent orders from version-pinned substitution paths.

    The service is intentionally data-driven: all catalog fitment, stock lots, rule
    tables, booths, and orders arrive as JSON-style dictionaries so the same entry
    point backs the CLI, the HTTP API, and unit/acceptance tests.
    """

    def __init__(
        self,
        rule_registry: SubstitutionRuleRegistry | None = None,
        *,
        max_hops: int = 4,
        strict_fitment: bool = True,
        default_paint_hours: float = 4.0,
        exclusive_workstation_promise: bool = True,
    ) -> None:
        self.registry = rule_registry or SubstitutionRuleRegistry(max_factory_hops=max(8, max_hops * 2))
        self.max_hops = max(1, int(max_hops))
        self.strict_fitment = bool(strict_fitment)
        self.default_paint_hours = float(default_paint_hours)
        self.exclusive_workstation_promise = bool(exclusive_workstation_promise)
        self.resolver = MultiLevelPathResolver(
            max_hops=self.max_hops,
            strict_fitment=self.strict_fitment,
            default_paint_hours=self.default_paint_hours,
        )

    # ------------------------------------------------------------------ rules
    def publish_rules(
        self,
        rules: Sequence[dict[str, Any]],
        *,
        issued_utc: str = "",
        expected_version: int | None = None,
    ) -> RuleSnapshot:
        """Atomically publish a new rule snapshot; old active relations expire immediately."""
        return self.registry.publish(rules, issued_utc=issued_utc, expected_version=expected_version)

    def active_rule_snapshot(self) -> RuleSnapshot:
        return self.registry.active()

    # ------------------------------------------------------------------ batch
    def issue_batch(
        self,
        orders: Sequence[dict[str, Any]],
        *,
        now_utc: str = "",
        rules_snapshot: RuleSnapshot | None = None,
        parts: Sequence[dict[str, Any]] | None = None,
        stock: Sequence[dict[str, Any]] | None = None,
        blocked_lots: Sequence[dict[str, Any]] | None = None,
        workstations: Sequence[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve and adjudicate a simultaneously submitted urgent batch; return receipt dict."""
        result = self.adjudicate_batch(
            orders,
            now_utc=now_utc,
            rules_snapshot=rules_snapshot,
            parts=parts,
            stock=stock,
            blocked_lots=blocked_lots,
            workstations=workstations,
            options=options,
        )
        return result.to_dict()

    def adjudicate_batch(
        self,
        orders: Sequence[dict[str, Any]],
        *,
        now_utc: str = "",
        rules_snapshot: RuleSnapshot | None = None,
        parts: Sequence[dict[str, Any]] | None = None,
        stock: Sequence[dict[str, Any]] | None = None,
        blocked_lots: Sequence[dict[str, Any]] | None = None,
        workstations: Sequence[dict[str, Any]] | None = None,
        options: dict[str, Any] | None = None,
    ) -> BatchIssueResult:
        opts = dict(options or {})
        max_hops = int(opts.get("max_hops", self.max_hops))
        strict_fitment = bool(opts.get("strict_fitment", self.strict_fitment))
        default_paint_hours = float(opts.get("default_paint_hours", self.default_paint_hours))
        exclusive_promise = bool(
            opts.get("workstation_exclusive_promise", self.exclusive_workstation_promise)
        )

        batch_now = now_utc or (parse_utc(None).strftime("%Y-%m-%dT%H:%M:%SZ"))
        catalog = parse_parts(parts)
        stock_index = parse_stock(stock)
        blocked_keys = parse_blocked_lots(blocked_lots)
        blocked_details = parse_blocked_lot_details(blocked_lots)
        ws_tuple = parse_workstations(workstations, default_paint_hours, batch_now)
        order_tuple = parse_orders(orders, batch_now)

        snapshot = rules_snapshot or self.registry.active()
        resolver = (
            self.resolver
            if max_hops == self.max_hops and strict_fitment == self.strict_fitment
            else MultiLevelPathResolver(
                max_hops=max_hops,
                strict_fitment=strict_fitment,
                default_paint_hours=default_paint_hours,
            )
        )

        evaluations: list[OrderEvaluation] = [
            resolver.evaluate_order(
                order,
                snapshot=snapshot,
                catalog=catalog,
                stock_index=stock_index,
                workstations=ws_tuple,
                blocked_keys=blocked_keys,
                blocked_details=blocked_details,
            )
            for order in order_tuple
        ]
        allocation = adjudicate_batch(
            evaluations,
            exclusive_workstation_promise=exclusive_promise,
        )
        eval_by_id = {evaluation.order.order_id: evaluation for evaluation in evaluations}

        batch_id = f"PUB-{uuid.uuid4().hex[:12].upper()}"
        recorded_utc = _now_iso()
        receipts: list[OrderReceipt] = []
        for order in allocation.edf_order:
            evaluation = eval_by_id[order.order_id]
            selected = allocation.selection.get(order.order_id)
            promise = next(
                (item for item in allocation.workstation_promises if item.order_id == order.order_id),
                None,
            )
            allocation_record = next(
                (item for item in allocation.stock_allocations if item.order_id == order.order_id),
                None,
            )
            basis = self._build_basis(
                order=order,
                evaluation=evaluation,
                selected=selected,
                promise=promise,
                allocation_record=allocation_record,
                allocation=allocation,
                snapshot=snapshot,
            )
            receipts.append(
                OrderReceipt(
                    receipt_id=f"PUR-{uuid.uuid4().hex[:12].upper()}",
                    order=order,
                    status=OrderStatus.ISSUED if selected is not None else OrderStatus.UNFULFILLABLE,
                    selected_route=selected,
                    workstation_promise=promise,
                    stock_allocation=allocation_record,
                    decision_basis=tuple(basis),
                    candidate_routes=evaluation.feasible_routes,
                    rejected_paths=evaluation.rejected_paths,
                    rejected_routes=evaluation.rejected_routes,
                    rule_pin=snapshot.meta_dict(),
                    recorded_utc=recorded_utc,
                )
            )

        issued_count = sum(1 for receipt in receipts if receipt.status == OrderStatus.ISSUED)
        if issued_count == len(receipts):
            batch_status = BatchStatus.ISSUED
        elif issued_count == 0:
            batch_status = BatchStatus.NO_FULFILLABLE
        else:
            batch_status = BatchStatus.PARTIAL

        summary = {
            "order_count": len(receipts),
            "issued_count": issued_count,
            "unfulfillable_count": len(receipts) - issued_count,
            "feasible_route_count": sum(len(item.feasible_routes) for item in evaluations),
            "rejected_route_count": sum(len(item.rejected_routes) for item in evaluations),
            "rejected_path_count": sum(len(item.rejected_paths) for item in evaluations),
            "workstation_promised_count": len(allocation.workstation_promises),
            "stock_allocation_count": len(allocation.stock_allocations),
            "search_mode": allocation.search_mode,
            "considered_assignment_count": allocation.considered_assignments,
            "rule_snapshot_version": snapshot.version,
            "rule_snapshot_digest": snapshot.digest,
        }
        return BatchIssueResult(
            batch_id=batch_id,
            status=batch_status,
            submitted_utc=format_utc(parse_utc(batch_now)),
            generated_utc=recorded_utc,
            rule_snapshot=snapshot,
            options={
                "max_hops": max_hops,
                "strict_fitment": strict_fitment,
                "default_paint_hours": default_paint_hours,
                "workstation_exclusive_promise": exclusive_promise,
            },
            edf_order=tuple(order.order_id for order in allocation.edf_order),
            workstation_promises=allocation.workstation_promises,
            stock_allocations=allocation.stock_allocations,
            adjudication_log=allocation.decision_log,
            receipts=tuple(receipts),
            summary=summary,
        )

    # ------------------------------------------------------------- documents
    def issue_document(self, document: dict[str, Any]) -> dict[str, Any]:
        """Run a self-contained scenario/request document (orders + reference tables)."""
        return self.issue_batch(
            document.get("orders", []),
            now_utc=str(document.get("now_utc") or document.get("submitted_utc") or ""),
            parts=document.get("parts"),
            stock=document.get("stock"),
            blocked_lots=document.get("blocked_lots") or document.get("recall_blacklist"),
            workstations=document.get("workstations"),
            options=document.get("options") or {},
        )

    @classmethod
    def from_document(cls, document: dict[str, Any], **kwargs: Any) -> "PaintUrgentDispatchService":
        """Build a service and publish the document's rule table as snapshot v1."""
        options = document.get("options") or {}
        service = cls(
            max_hops=int(options.get("max_hops", 4)),
            strict_fitment=bool(options.get("strict_fitment", True)),
            default_paint_hours=float(options.get("default_paint_hours", 4.0)),
            exclusive_workstation_promise=bool(
                options.get("workstation_exclusive_promise", True)
            ),
            **kwargs,
        )
        # Always publish the document rule table — an empty table is an explicit v1
        # snapshot (only zero-hop direct/transfer paths), so resolution never runs unpinned.
        rules = document.get("rules") or []
        service.publish_rules(
            rules,
            issued_utc=str(document.get("rules_published_utc") or document.get("now_utc") or ""),
        )
        return service

    # --------------------------------------------------------------- basis
    def _build_basis(
        self,
        *,
        order: Any,
        evaluation: OrderEvaluation,
        selected: RouteCandidate | None,
        promise: Any,
        allocation_record: Any,
        allocation: Any,
        snapshot: RuleSnapshot,
    ) -> list[str]:
        basis: list[str] = []
        submitted = parse_utc(order.submitted_utc)
        deadline = parse_utc(order.delivery_deadline_utc)
        deadline_hours = hours_between(deadline, submitted)
        rank = next(
            (entry["deadline_rank_edf"] for entry in allocation.decision_log if entry["order_id"] == order.order_id),
            "-",
        )
        log_entry = next(
            (entry for entry in allocation.decision_log if entry["order_id"] == order.order_id),
            {},
        )
        basis.append(
            f"订单 {order.order_id} 于 {order.submitted_utc} 与同批订单同时提交，"
            f"交车时限 {order.delivery_deadline_utc}（提交后 {round(deadline_hours, 2)}h），"
            f"按交车时限 EDF 排序为第 {rank} 位裁定。"
        )
        basis.append(
            f"车辆平台 {order.platform_code}、年款 {order.model_year or '未知'}；"
            f"本仓 {order.serving_warehouse_id or '未指定'} 需求件 {order.demand_part_no}，"
            f"回执仅采用规则快照 v{snapshot.version}（digest {snapshot.digest}）内的关系，"
            "同一张单的整条替代路不混用并发更新前后的新旧关系。"
        )

        local_demand_blocked = [
            reason
            for route in evaluation.rejected_routes
            if route.path_part_nos == (order.demand_part_no,)
            and route.lot.warehouse_id == order.serving_warehouse_id
            for reason in route.rejection_reasons
        ]
        if local_demand_blocked:
            codes = sorted({item["code"] for item in local_demand_blocked})
            basis.append(
                f"本仓需求件 {order.demand_part_no} 不可直发：{', '.join(codes)}"
                "（原漆件断供/批次不可用），因此启动多级替代召回与跨仓调拨测算。"
            )

        fitment_blocks = [audit for audit in evaluation.rejected_paths if audit.blocking_node]
        if fitment_blocks:
            shown = fitment_blocks[:3]
            details = "；".join(
                f"路径 {'→'.join(audit.path_part_nos)} 在节点 {audit.blocking_node} 被"
                f"{audit.reasons[0]['code'] if audit.reasons else 'FITMENT_GATE'} 拦截"
                for audit in shown
            )
            basis.append(
                f"逐节点适配闸门拦截 {len(fitment_blocks)} 条路径（即使末端有货也不放行）：{details}。"
            )

        if selected is None:
            reasons = []
            for audit in evaluation.rejected_paths:
                for reason in audit.reasons:
                    reasons.append(reason["code"])
            for route in evaluation.rejected_routes:
                reasons.extend(item["code"] for item in route.rejection_reasons)
            for contention in log_entry.get("resource_contention", ()):
                for note in contention.get("notes", ()):
                    reasons.append(note["code"])
                    basis.append(f"资源裁定归因：{note['detail']}。")
            unique_codes = sorted(set(reasons))
            basis.append(
                "裁定结论：不存在同时满足『规则快照一致 + 全程平台/年款适配 + 末端批次可承诺 + "
                "交车时限 + 工位/库存容量』的路线，本单不予出单（回执不给出无法兑现的推荐）；"
                f"主要阻断码：{', '.join(unique_codes) or 'NO_FEASIBLE_ROUTE'}。"
            )
            return basis

        path_text = " → ".join(selected.path_part_nos)
        hop_text = "直供/调拨" if selected.hop_count == 0 else f"{selected.hop_count} 级替代"
        edge_desc = "、".join(
            f"{edge.kind.value}:{edge.source}→{edge.target}"
            f"（{edge.direction.value}，规则 v{edge.rule_version}）"
            for edge in selected.path_edges
        ) or "零跳需求件自身节点（无规则边，按末端批次跨仓调拨/直发）"
        basis.append(
            f"选中路线 [{selected.route_id}]：{path_text}（{hop_text}）；采用边 {edge_desc}。"
        )
        lot = selected.lot
        basis.append(
            f"末端兑现：{selected.terminal_part_no}（{selected.terminal_part_name}，漆面组 "
            f"{selected.terminal_paint_group or 'UNKNOWN'}）在仓 {lot.warehouse_id} 批次 {lot.lot_code} "
            f"可承诺 {order.qty} 件，在途/到仓时效 {selected.timeline.transport_hours}h，"
            f"预计 {selected.timeline.part_arrival_utc} 到仓。"
        )
        timeline = selected.timeline
        if timeline.paint_required and promise is not None:
            basis.append(
                f"工艺裁决：末端为底漆/需补漆件，补漆工时 {timeline.paint_hours}h；"
                f"唯一补漆工位 {promise.workstation_id}（{promise.workstation_name}）按本批裁定仅许诺给本单，"
                f"占用区间 {timeline.paint_start_utc} ~ {timeline.paint_end_utc}，"
                f"预计 {timeline.ready_utc} 完工可交车，较时限 {timeline.deadline_utc} "
                f"余量 {timeline.slack_hours}h（{'满足' if timeline.meets_deadline else '不满足'}）。"
            )
        else:
            basis.append(
                f"工艺裁决：末端为原漆/免补漆件，调拨到仓即可交付，无需占用补漆工位；"
                f"预计 {timeline.ready_utc} 可交车，较时限 {timeline.deadline_utc} "
                f"余量 {timeline.slack_hours}h（{'满足' if timeline.meets_deadline else '不满足'}）。"
            )

        for contention in log_entry.get("resource_contention", ()):
            for note in contention.get("notes", ()):
                if note.get("code") in {
                    "WORKSTATION_EXCLUSIVE_PROMISE",
                    "STOCK_LOT_QTY_CAPACITY",
                }:
                    basis.append(f"资源竞争归因：{note['detail']}。")
        if allocation.workstation_promises and promise is None and selected.workstation is None:
            other_ws = [item for item in allocation.workstation_promises]
            if other_ws:
                basis.append(
                    f"本单未占用补漆工位；工位 {other_ws[0].workstation_id} 已按 EDF 时限优先许诺给 "
                    f"{other_ws[0].order_id}，本单选择不依赖工位的可兑现路线。"
                )
        basis.append(
            f"回执结论：推荐结果 [{selected.route_id}] 可兑现——全部硬闸门通过且资源已在本批分配台账中承诺，"
            "可直接据此出单。"
        )
        return basis


def load_scenario_document(path: str | Path) -> dict[str, Any]:
    """Load a paint-urgent scenario JSON document."""
    import json

    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Paint urgent scenario file missing: {target}")
    document = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("Paint urgent scenario document must be a JSON object")
    return document
