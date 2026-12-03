"""Versioned substitution-rule registry.

Factory substitution rules (directed supersession) and bidirectional interchange
rules are published as immutable snapshots. A publish atomically swaps the active
graph and immediately invalidates every old relationship for *new* resolutions;
an in-flight batch that already pinned a snapshot keeps using exactly that snapshot
(no mixing old/new edges inside one order or batch).
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Sequence

from .models import (
    DirectedEdge,
    RuleGraphCycleError,
    RuleKind,
    RuleRecord,
    RuleSnapshot,
    RuleVersionConflictError,
    TraversalDirection,
)
from .timeutil import format_utc, parse_utc


def _now_iso() -> str:
    return format_utc(parse_utc(None))


def normalize_rule_row(row: dict[str, Any], version: int, index: int) -> RuleRecord:
    """Normalize one rule payload accepting the project's many field-name aliases."""
    source = str(
        row.get("source_part")
        or row.get("source")
        or row.get("from_part")
        or row.get("from")
        or row.get("oem_part_no")
        or row.get("part_no")
        or ""
    ).strip().upper()
    target = str(
        row.get("target_part")
        or row.get("target")
        or row.get("to_part")
        or row.get("to")
        or row.get("replacement_part_no")
        or row.get("replacement_part")
        or ""
    ).strip().upper()
    if not source or not target:
        raise ValueError(f"Rule #{index + 1} requires non-empty source and target parts: {row!r}")
    if source == target:
        raise ValueError(f"Rule #{index + 1} self-loop is not allowed: {source}")

    kind_raw = row.get("rule_type") or row.get("kind") or row.get("link_type") or row.get("relation")
    kind = RuleKind.normalize(kind_raw or RuleKind.FACTORY_SUBSTITUTION.value)

    if "bidirectional" in row:
        bidirectional = bool(row["bidirectional"])
    elif "direction" in row:
        bidirectional = str(row["direction"]).strip().upper() in {"BIDIRECTIONAL", "BOTH", "TWO_WAY", "TWO-WAY"}
    else:
        # Interchange/swapped relations are symmetric by business definition;
        # factory supersession is directed unless explicitly marked otherwise.
        bidirectional = kind == RuleKind.INTERCHANGE

    rule_id = str(row.get("rule_id") or row.get("id") or f"RULE-V{version}-{index + 1:03d}").strip().upper()
    return RuleRecord(
        rule_id=rule_id,
        source_part=source,
        target_part=target,
        kind=kind,
        bidirectional=bidirectional,
        published_version=version,
    )


def build_directed_edges(rules: Sequence[RuleRecord]) -> tuple[DirectedEdge, ...]:
    """Expand rules into traversable directed edges (interchange emits both directions)."""
    edges: list[DirectedEdge] = []
    for rule in rules:
        edges.append(
            DirectedEdge(
                rule_id=rule.rule_id,
                rule_version=rule.published_version,
                kind=rule.kind,
                source=rule.source_part,
                target=rule.target_part,
                direction=TraversalDirection.FORWARD,
            )
        )
        if rule.bidirectional:
            edges.append(
                DirectedEdge(
                    rule_id=rule.rule_id,
                    rule_version=rule.published_version,
                    kind=rule.kind,
                    source=rule.target_part,
                    target=rule.source_part,
                    direction=TraversalDirection.REVERSE,
                )
            )
    edges.sort(key=lambda edge: (edge.source, edge.target, edge.kind.value, edge.rule_id, edge.direction.value))
    return tuple(edges)


def build_adjacency(edges: Sequence[DirectedEdge]) -> dict[str, tuple[DirectedEdge, ...]]:
    adjacency: dict[str, list[DirectedEdge]] = {}
    for edge in edges:
        adjacency.setdefault(edge.source, []).append(edge)
    return {node: tuple(node_edges) for node, node_edges in sorted(adjacency.items())}


def compute_snapshot_digest(rules: Sequence[RuleRecord]) -> str:
    """Deterministic SHA-256 fingerprint over the canonical rule table."""
    serial = [
        {
            "rule_id": rule.rule_id,
            "source": rule.source_part,
            "target": rule.target_part,
            "kind": rule.kind.value,
            "bidirectional": int(rule.bidirectional),
        }
        for rule in sorted(rules, key=lambda r: (r.source_part, r.target_part, r.kind.value, r.rule_id))
    ]
    encoded = json.dumps(serial, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def verify_factory_substitution_dag(rules: Sequence[RuleRecord], max_hops: int = 8) -> None:
    """Reject cycles / over-long chains among *directed* factory substitution rules.

    Bidirectional interchange edges form symmetric graphs and are traversed as
    simple paths by the resolver (visited-node guard), so they are not DAG-validated.
    """
    forward: dict[str, str] = {}
    for rule in rules:
        if rule.kind == RuleKind.FACTORY_SUBSTITUTION and not rule.bidirectional:
            # A later rule in the same publish replaces the earlier mapping deterministically.
            forward[rule.source_part] = rule.target_part

    for start in sorted(forward):
        order = [start]
        seen = {start}
        cursor = forward.get(start, "")
        hops = 0
        while cursor:
            hops += 1
            if cursor in seen:
                cycle_start = order.index(cursor)
                raise RuleGraphCycleError(tuple(order[cycle_start:] + [cursor]))
            if hops > max_hops:
                raise ValueError(f"Factory substitution chain exceeds max_hops={max_hops} starting at {start}")
            order.append(cursor)
            seen.add(cursor)
            cursor = forward.get(cursor, "")


class SubstitutionRuleRegistry:
    """Thread-safe versioned registry of rule snapshots with immediate active swap."""

    def __init__(self, max_factory_hops: int = 8) -> None:
        self._lock = threading.RLock()
        self._active: RuleSnapshot | None = None
        self._history: dict[int, RuleSnapshot] = {}
        self._max_factory_hops = max(1, int(max_factory_hops))
        self.publish_count = 0

    def active(self) -> RuleSnapshot:
        """Return the current immutable active snapshot (raises before first publish)."""
        with self._lock:
            if self._active is None:
                raise RuntimeError("No substitution rule snapshot has been published yet")
            return self._active

    def active_or_none(self) -> RuleSnapshot | None:
        with self._lock:
            return self._active

    def get_snapshot(self, version: int) -> RuleSnapshot | None:
        with self._lock:
            return self._history.get(int(version))

    def history_versions(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(sorted(self._history))

    def publish(
        self,
        rules: Sequence[dict[str, Any] | RuleRecord],
        *,
        issued_utc: str = "",
        expected_version: int | None = None,
        validate_dag: bool = True,
    ) -> RuleSnapshot:
        """Publish a complete new rule table as the next version.

        ``expected_version`` implements compare-and-swap for concurrent publishers:
        a stale caller receives :class:`RuleVersionConflictError` and nothing changes.
        The new snapshot is frozen before swap; the old snapshot remains reachable via
        :meth:`get_snapshot` for pinned receipts but is no longer the active graph.
        """
        with self._lock:
            actual_version = self._active.version if self._active else 0
            if expected_version is not None and int(expected_version) != actual_version:
                raise RuleVersionConflictError(int(expected_version), actual_version)

            next_version = actual_version + 1
            normalized: list[RuleRecord] = []
            for index, row in enumerate(rules):
                if isinstance(row, RuleRecord):
                    normalized.append(
                        RuleRecord(
                            rule_id=row.rule_id,
                            source_part=row.source_part,
                            target_part=row.target_part,
                            kind=row.kind,
                            bidirectional=row.bidirectional,
                            published_version=next_version,
                        )
                    )
                else:
                    normalized.append(normalize_rule_row(row, next_version, index))
            rule_tuple = tuple(normalized)
            if validate_dag:
                verify_factory_substitution_dag(rule_tuple, max_hops=self._max_factory_hops)

            edges = build_directed_edges(rule_tuple)
            snapshot = RuleSnapshot(
                version=next_version,
                digest=compute_snapshot_digest(rule_tuple),
                published_utc=issued_utc.strip() or _now_iso(),
                rules=rule_tuple,
                directed_edges=edges,
                adjacency=build_adjacency(edges),
            )
            self._history[next_version] = snapshot
            self._active = snapshot
            self.publish_count += 1
            return snapshot

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_version": self._active.version if self._active else 0,
                "active_digest": self._active.digest if self._active else "",
                "published_versions": list(sorted(self._history)),
                "publish_count": self.publish_count,
            }
