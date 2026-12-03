"""M8: Paint-shop urgent multi-level substitution recall and deadline/workstation adjudication.

Public entry points:

- :class:`PaintUrgentDispatchService` — data-driven issuance service (CLI/HTTP/tests).
- :class:`SubstitutionRuleRegistry` — versioned factory-substitution + bidirectional-swap snapshots.
- :func:`run_paint_urgent_drill` — scripted acceptance drill for the prompt's four scenarios.
- :func:`load_scenario_document` — load the shipped canonical scenario JSON.
"""

from .allocator import adjudicate_batch, edf_ordering
from .drill import run_paint_urgent_drill
from .facade import PaintUrgentDispatchService, load_scenario_document
from .models import (
    BatchIssueResult,
    BatchStatus,
    OrderReceipt,
    OrderStatus,
    PathAudit,
    RejectCode,
    ResourceClaim,
    RouteCandidate,
    RuleGraphCycleError,
    RuleKind,
    RuleRecord,
    RuleSnapshot,
    RuleVersionConflictError,
    StockAllocation,
    StockLot,
    Timeline,
    UrgentOrder,
    Workstation,
    WorkstationPromise,
)
from .resolver import MultiLevelPathResolver, OrderEvaluation
from .rules import SubstitutionRuleRegistry, verify_factory_substitution_dag

__all__ = [
    "BatchIssueResult",
    "BatchStatus",
    "MultiLevelPathResolver",
    "OrderEvaluation",
    "OrderReceipt",
    "OrderStatus",
    "PaintUrgentDispatchService",
    "PathAudit",
    "RejectCode",
    "ResourceClaim",
    "RouteCandidate",
    "RuleGraphCycleError",
    "RuleKind",
    "RuleRecord",
    "RuleSnapshot",
    "RuleVersionConflictError",
    "StockAllocation",
    "StockLot",
    "SubstitutionRuleRegistry",
    "Timeline",
    "UrgentOrder",
    "Workstation",
    "WorkstationPromise",
    "adjudicate_batch",
    "edf_ordering",
    "load_scenario_document",
    "run_paint_urgent_drill",
    "verify_factory_substitution_dag",
]
