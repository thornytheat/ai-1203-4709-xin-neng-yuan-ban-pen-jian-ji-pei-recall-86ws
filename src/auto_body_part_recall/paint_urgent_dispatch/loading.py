"""Normalize scenario/request JSON documents into M8 domain objects."""

from __future__ import annotations

from typing import Any, Sequence

from ..vin_damage_parser import VinDamageParser
from .models import PartInfo, StockLot, UrgentOrder, Workstation
from .timeutil import coerce_hours, parse_utc

_VIN_PARSER = VinDamageParser(default_region="EAST_CN", default_cutoff_utc="2026-12-03T00:00:00Z")


def _upper_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item.strip().upper() for item in value.replace("，", ",").split(",") if item.strip())
    if isinstance(value, Sequence):
        out: list[str] = []
        for item in value:
            token = str(item).strip().upper()
            if token and token not in out:
                out.append(token)
        return tuple(out)
    return ()


def _year_list(value: Any) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, int):
        return (value,)
    out: list[int] = []
    for item in value if isinstance(value, (list, tuple)) else [value]:
        try:
            year = int(item)
        except (TypeError, ValueError):
            continue
        if 1990 <= year <= 2100 and year not in out:
            out.append(year)
    return tuple(sorted(out))


def _year_ranges(value: Any) -> tuple[tuple[int, int], ...]:
    ranges: list[tuple[int, int]] = []
    if isinstance(value, dict):
        low = value.get("start") or value.get("min") or value.get("from")
        high = value.get("end") or value.get("max") or value.get("to")
        if low is not None and high is not None:
            ranges.append((int(low), int(high)))
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                ranges.append((int(item[0]), int(item[1])))
            elif isinstance(item, dict):
                parsed = _year_ranges(item)
                ranges.extend(parsed)
    return tuple(sorted(ranges))


def parse_part(row: dict[str, Any]) -> PartInfo:
    """Build a fitment catalog node from catalog/scenario part payload."""
    part_no = str(row.get("oem_part_no") or row.get("part_no") or row.get("part_code") or "").strip().upper()
    if not part_no:
        raise ValueError(f"Part row missing part number: {row!r}")
    platforms = _upper_list(
        row.get("compatible_platforms")
        or row.get("platforms")
        or row.get("platform_codes")
        or row.get("platform_code")
        or row.get("platform")
    )
    years = _year_list(row.get("fitment_years") or row.get("model_years") or row.get("years"))
    year_ranges = _year_ranges(row.get("year_ranges") or row.get("year_range"))
    paint_group = str(row.get("paint_group") or row.get("paint_type") or "UNPAINTED").strip().upper() or "UNPAINTED"

    paint_required = row.get("paint_required", row.get("requires_paint"))
    if paint_required is not None:
        paint_required = bool(paint_required)
    paint_hours = row.get("paint_hours")
    paint_hours = coerce_hours(paint_hours, default=0.0) if paint_hours is not None else None

    return PartInfo(
        part_no=part_no,
        name=str(row.get("part_name") or row.get("name") or part_no).strip(),
        platform_codes=platforms,
        model_years=years,
        year_ranges=year_ranges,
        paint_group=paint_group,
        paint_required_override=paint_required,
        paint_hours=paint_hours,
        raw=dict(row),
    )


def parse_parts(rows: Sequence[dict[str, Any]] | None) -> dict[str, PartInfo]:
    catalog: dict[str, PartInfo] = {}
    for index, row in enumerate(rows or []):
        if not isinstance(row, dict):
            raise ValueError(f"parts[{index}] must be an object")
        part = parse_part(row)
        catalog[part.part_no] = part
    return catalog


def parse_stock_lot(row: dict[str, Any]) -> StockLot:
    part_no = str(row.get("oem_part_no") or row.get("part_no") or "").strip().upper()
    warehouse_id = str(row.get("warehouse_id") or row.get("wh_id") or "").strip().upper()
    lot_code = str(row.get("lot_code") or row.get("lot") or f"LOT-{warehouse_id}-{part_no}").strip().upper()
    if not part_no or not warehouse_id:
        raise ValueError(f"Stock row requires warehouse_id and part number: {row!r}")
    status = str(row.get("stock_status") or row.get("status") or "ACTIVE").strip().upper()
    return StockLot(
        warehouse_id=warehouse_id,
        part_no=part_no,
        lot_code=lot_code,
        available_qty=max(0, int(row.get("available_qty", row.get("qty", 0)) or 0)),
        stock_status=status,
        lead_time_hours=coerce_hours(row.get("lead_time_hours", row.get("lead_hours", 12)), default=12.0),
        region_code=str(row.get("region_code") or "").strip().upper(),
        arrival_offset_hours=(
            coerce_hours(row.get("arrival_offset_hours"), default=0.0)
            if row.get("arrival_offset_hours") is not None
            else None
        ),
        raw=dict(row),
    )


def parse_stock(rows: Sequence[dict[str, Any]] | None) -> dict[str, list[StockLot]]:
    index: dict[str, list[StockLot]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            raise ValueError("stock entries must be objects")
        lot = parse_stock_lot(row)
        index.setdefault(lot.part_no, []).append(lot)
    for lots in index.values():
        lots.sort(key=lambda lot: (lot.effective_lead_hours, lot.warehouse_id, lot.lot_code))
    return index


def parse_workstation(row: dict[str, Any], default_paint_hours: float = 4.0, now_utc: str = "") -> Workstation:
    ws_id = str(row.get("workstation_id") or row.get("id") or row.get("station_id") or "PT-WS-01").strip().upper()
    return Workstation(
        workstation_id=ws_id,
        name=str(row.get("name") or row.get("workstation_name") or f"补漆工位 {ws_id}").strip(),
        warehouse_id=str(row.get("warehouse_id") or row.get("serving_warehouse_id") or row.get("shop_id") or "").strip().upper(),
        capacity=max(1, int(row.get("capacity", 1) or 1)),
        default_paint_hours=coerce_hours(
            row.get("default_paint_hours", row.get("paint_duration_hours", default_paint_hours)),
            default=default_paint_hours,
        ),
        available_at_utc=str(row.get("available_at_utc") or row.get("available_from_utc") or now_utc).strip(),
        exclusive_promise=bool(row.get("exclusive_promise", row.get("exclusive", True))),
    )


def parse_workstations(rows: Sequence[dict[str, Any]] | None, default_paint_hours: float, now_utc: str) -> tuple[Workstation, ...]:
    if not rows:
        # A single implicit booth keeps the feature usable for minimal request payloads.
        return (
            Workstation(
                workstation_id="PT-BOOTH-01",
                name="默认钣喷补漆工位",
                warehouse_id="",
                capacity=1,
                default_paint_hours=default_paint_hours,
                available_at_utc=now_utc,
                exclusive_promise=True,
            ),
        )
    return tuple(parse_workstation(row, default_paint_hours, now_utc) for row in rows if isinstance(row, dict))


def parse_order(row: dict[str, Any], batch_now_utc: str) -> UrgentOrder:
    """Normalize one urgent order; VIN-derived platform/year fill explicit gaps."""
    order_id = str(row.get("order_id") or row.get("claim_id") or row.get("id") or "CLM-URGENT").strip()
    claim_id = str(row.get("claim_id") or order_id).strip()
    vin = str(row.get("vin") or "").strip().upper()
    explicit_platform = str(
        row.get("platform_code") or row.get("platform") or row.get("vehicle_platform") or ""
    ).strip().upper()
    explicit_year = row.get("model_year") or row.get("vehicle_model_year") or row.get("year")
    model_year: int | None = None
    if explicit_year not in (None, ""):
        try:
            model_year = int(explicit_year)
        except (TypeError, ValueError):
            model_year = None
    platform = explicit_platform
    if vin and (not platform or model_year is None):
        vin_meta = _VIN_PARSER.parse_vin(vin, explicit_platform=platform)
        platform = platform or vin_meta.platform_code
        model_year = model_year if model_year is not None else vin_meta.model_year
    if not platform:
        platform = "EV-GENERIC"

    submitted = str(row.get("submitted_utc") or row.get("submitted_at") or row.get("now_utc") or batch_now_utc).strip()
    deadline = str(
        row.get("delivery_deadline_utc")
        or row.get("deadline_utc")
        or row.get("due_utc")
        or row.get("promised_delivery_utc")
        or row.get("delivery_due_utc")
        or ""
    ).strip()
    if not deadline:
        raise ValueError(f"Order {order_id} requires a delivery deadline (delivery_deadline_utc)")

    demand = str(
        row.get("demand_part_no")
        or row.get("oem_part_no")
        or row.get("part_no")
        or row.get("required_part_no")
        or ""
    ).strip().upper()
    if not demand:
        raise ValueError(f"Order {order_id} requires demand_part_no")

    serving_wh = str(
        row.get("serving_warehouse_id")
        or row.get("home_warehouse_id")
        or row.get("shop_warehouse_id")
        or row.get("warehouse_id")
        or ""
    ).strip().upper()

    paint_hours = row.get("paint_duration_hours") or row.get("paint_hours")
    return UrgentOrder(
        order_id=order_id,
        claim_id=claim_id,
        vin=vin,
        platform_code=platform,
        model_year=model_year,
        serving_warehouse_id=serving_wh,
        demand_part_no=demand,
        submitted_utc=submitted,
        delivery_deadline_utc=deadline,
        paint_code=str(row.get("paint_code") or row.get("finish_code") or row.get("paint_group") or "").strip().upper(),
        qty=max(1, int(row.get("qty", row.get("required_qty", 1)) or 1)),
        urgency_tier=str(row.get("urgency_tier") or "EXPRESS_48H").strip().upper(),
        paint_duration_hours=coerce_hours(paint_hours, default=0.0) if paint_hours not in (None, "") else None,
        installation_hours=coerce_hours(row.get("installation_hours"), default=0.0),
        preferred_workstation_id=str(row.get("workstation_id") or row.get("preferred_workstation_id") or "").strip().upper(),
        raw=dict(row),
    )


def parse_orders(rows: Sequence[dict[str, Any]] | None, batch_now_utc: str) -> tuple[UrgentOrder, ...]:
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or not rows:
        raise ValueError("Scenario document requires a non-empty 'orders' array")
    return tuple(parse_order(row, batch_now_utc) for row in rows if isinstance(row, dict))


def parse_blocked_lots(rows: Sequence[dict[str, Any]] | None) -> frozenset[tuple[str, str]]:
    """Build the recall-blacklist key set ``(oem_part_no, lot_code)``."""
    blocked: set[tuple[str, str]] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        part = str(row.get("oem_part_no") or row.get("part_no") or "").strip().upper()
        lot = str(row.get("lot_code") or "").strip().upper()
        if part and lot:
            blocked.add((part, lot))
    return frozenset(blocked)


def parse_blocked_lot_details(rows: Sequence[dict[str, Any]] | None) -> dict[tuple[str, str], dict[str, Any]]:
    details: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        part = str(row.get("oem_part_no") or row.get("part_no") or "").strip().upper()
        lot = str(row.get("lot_code") or "").strip().upper()
        if part and lot:
            details[(part, lot)] = dict(row)
    return details


def resolve_batch_now(document: dict[str, Any]) -> str:
    now = document.get("now_utc") or document.get("submitted_utc") or ""
    return str(now).strip() or parse_utc(None).strftime("%Y-%m-%dT%H:%M:%SZ")
