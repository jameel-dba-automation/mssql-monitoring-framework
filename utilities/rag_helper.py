"""
utilities/rag_helper.py
=======================
Centralised RAG (Red / Amber / Green) status logic.

Design decisions:
- ALL threshold-to-status decisions live here, not in collectors
- Collectors pass raw values; this module returns Status objects
- Status objects carry both the enum value and CSS class name for templates
- Adding a new status type = add one function here, nothing else changes
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from utilities.config_loader import Thresholds


# =============================================================================
# STATUS TYPES
# =============================================================================

class RAGStatus(str, Enum):
    GREEN  = "GREEN"
    AMBER  = "AMBER"
    RED    = "RED"
    UNKNOWN = "UNKNOWN"   # Data unavailable / query failed


@dataclass(frozen=True)
class StatusResult:
    """Carries a RAG status with display metadata for HTML templates."""
    status: RAGStatus
    label: str            # Human-readable status label
    css_class: str        # CSS class for the status badge
    detail: str = ""      # Optional detail text (e.g. "47 hours overdue")

    @property
    def is_healthy(self) -> bool:
        return self.status == RAGStatus.GREEN

    @property
    def is_critical(self) -> bool:
        return self.status == RAGStatus.RED

    @property
    def is_warning(self) -> bool:
        return self.status == RAGStatus.AMBER


# CSS class mapping
_CSS: dict[RAGStatus, str] = {
    RAGStatus.GREEN:   "status-green",
    RAGStatus.AMBER:   "status-amber",
    RAGStatus.RED:     "status-red",
    RAGStatus.UNKNOWN: "status-unknown",
}

_LABELS: dict[RAGStatus, str] = {
    RAGStatus.GREEN:   "Healthy",
    RAGStatus.AMBER:   "Warning",
    RAGStatus.RED:     "Critical",
    RAGStatus.UNKNOWN: "Unknown",
}


def _make(status: RAGStatus, detail: str = "", label_override: Optional[str] = None) -> StatusResult:
    return StatusResult(
        status=status,
        label=label_override or _LABELS[status],
        css_class=_CSS[status],
        detail=detail,
    )


# =============================================================================
# BACKUP STATUS
# =============================================================================

def get_backup_status(
    age_hours: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate full backup age.

    Args:
        age_hours:   Hours since last full backup. None = never backed up.
        thresholds:  Thresholds config object

    Returns:
        StatusResult with GREEN/RED (no AMBER for backup — it's binary)
    """
    if age_hours is None:
        return _make(RAGStatus.RED, "No backup record found", "Never Backed Up")

    max_age = thresholds.backup.full_backup_max_age_hours
    if age_hours <= max_age:
        return _make(
            RAGStatus.GREEN,
            f"{age_hours:.1f}h ago",
            "Backup OK"
        )
    else:
        overdue = age_hours - max_age
        return _make(
            RAGStatus.RED,
            f"{age_hours:.1f}h ago ({overdue:.0f}h overdue)",
            "Backup Overdue"
        )


# =============================================================================
# DISK STATUS
# =============================================================================

def get_disk_status(
    free_pct: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate disk free space percentage.

    Args:
        free_pct:    Free space as percentage (0–100). None = query failed.
        thresholds:  Thresholds config object

    GREEN  = free_pct > green_min_free_pct  (default >20%)
    AMBER  = free_pct between amber and green (default 10-20%)
    RED    = free_pct < amber_min_free_pct  (default <10%)
    """
    if free_pct is None:
        return _make(RAGStatus.UNKNOWN, "Disk data unavailable")

    green_th = thresholds.disk.green_min_free_pct
    amber_th = thresholds.disk.amber_min_free_pct

    if free_pct > green_th:
        return _make(RAGStatus.GREEN, f"{free_pct:.1f}% free")
    elif free_pct >= amber_th:
        return _make(RAGStatus.AMBER, f"{free_pct:.1f}% free — approaching capacity")
    else:
        return _make(RAGStatus.RED, f"{free_pct:.1f}% free — critically low")


# =============================================================================
# CHECKDB STATUS
# =============================================================================

def get_checkdb_status(
    age_days: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate DBCC CHECKDB recency.

    Args:
        age_days:    Days since last successful CHECKDB. None = never run.
        thresholds:  Thresholds config object
    """
    if age_days is None:
        return _make(RAGStatus.RED, "CHECKDB never recorded", "Never Run")

    green_th = thresholds.checkdb.green_max_age_days
    amber_th = thresholds.checkdb.amber_max_age_days

    if age_days <= green_th:
        return _make(RAGStatus.GREEN, f"{age_days:.1f} days ago")
    elif age_days <= amber_th:
        return _make(RAGStatus.AMBER, f"{age_days:.1f} days ago — approaching SLA")
    else:
        return _make(RAGStatus.RED, f"{age_days:.1f} days ago — SLA breached")


# =============================================================================
# LOG SHIPPING STATUS
# =============================================================================

def get_log_shipping_status(
    lag_minutes: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate log shipping restore lag.

    Args:
        lag_minutes: Lag in minutes between last backup and last restore.
                     None = log shipping not active / query failed.
        thresholds:  Thresholds config object
    """
    if lag_minutes is None:
        return _make(RAGStatus.UNKNOWN, "Log shipping data unavailable")

    green_th = thresholds.log_shipping.green_max_lag_minutes
    amber_th = thresholds.log_shipping.amber_max_lag_minutes

    if lag_minutes <= green_th:
        return _make(RAGStatus.GREEN, f"{lag_minutes:.0f} min lag")
    elif lag_minutes <= amber_th:
        return _make(RAGStatus.AMBER, f"{lag_minutes:.0f} min lag — elevated")
    else:
        return _make(RAGStatus.RED, f"{lag_minutes:.0f} min lag — critical")


# =============================================================================
# ALWAYS ON AG STATUS
# =============================================================================

def get_ag_lag_status(
    lag_minutes: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate AG replica synchronisation lag.

    Args:
        lag_minutes: Estimated redo lag in minutes. None = data unavailable.
        thresholds:  Thresholds config object
    """
    if lag_minutes is None:
        return _make(RAGStatus.UNKNOWN, "AG lag data unavailable")

    green_th = thresholds.ag.green_max_lag_minutes
    amber_th = thresholds.ag.amber_max_lag_minutes

    if lag_minutes <= green_th:
        return _make(RAGStatus.GREEN, f"{lag_minutes:.1f} min lag")
    elif lag_minutes <= amber_th:
        return _make(RAGStatus.AMBER, f"{lag_minutes:.1f} min lag — elevated")
    else:
        return _make(RAGStatus.RED, f"{lag_minutes:.1f} min lag — critical")


def get_ag_redo_queue_status(
    redo_queue_mb: Optional[float],
    thresholds: Thresholds,
) -> StatusResult:
    """
    Evaluate AG redo queue size (MB).

    Args:
        redo_queue_mb: Redo queue in MB. None = data unavailable.
        thresholds:    Thresholds config object
    """
    if redo_queue_mb is None:
        return _make(RAGStatus.UNKNOWN, "Redo queue data unavailable")

    green_th = thresholds.ag.green_max_redo_queue_mb
    amber_th = thresholds.ag.amber_max_redo_queue_mb

    if redo_queue_mb <= green_th:
        return _make(RAGStatus.GREEN, f"{redo_queue_mb:.1f} MB queue")
    elif redo_queue_mb <= amber_th:
        return _make(RAGStatus.AMBER, f"{redo_queue_mb:.1f} MB queue — growing")
    else:
        return _make(RAGStatus.RED, f"{redo_queue_mb:.1f} MB queue — critical backlog")


# =============================================================================
# JOB STATUS
# =============================================================================

def get_job_status(last_run_outcome: Optional[int]) -> StatusResult:
    """
    Evaluate SQL Agent job last run outcome.

    SQL Agent outcome codes:
        0 = Failed
        1 = Succeeded
        2 = Retry
        3 = Cancelled
        4 = In Progress
        5 = Unknown

    Args:
        last_run_outcome: Integer outcome code from msdb.dbo.sysjobhistory
    """
    if last_run_outcome is None:
        return _make(RAGStatus.UNKNOWN, "No run history found")

    outcome_map = {
        0: (RAGStatus.RED,   "Failed"),
        1: (RAGStatus.GREEN, "Succeeded"),
        2: (RAGStatus.AMBER, "Retry"),
        3: (RAGStatus.AMBER, "Cancelled"),
        4: (RAGStatus.AMBER, "In Progress"),
        5: (RAGStatus.UNKNOWN, "Unknown"),
    }

    status, label = outcome_map.get(
        last_run_outcome, (RAGStatus.UNKNOWN, f"Outcome {last_run_outcome}")
    )
    return _make(status, label_override=label)


# =============================================================================
# AGGREGATE HELPER
# =============================================================================

def aggregate_status(statuses: list[StatusResult]) -> StatusResult:
    """
    Roll up a list of StatusResults to the worst single status.
    Useful for server-level summary cards.

    Priority: RED > AMBER > UNKNOWN > GREEN
    """
    if not statuses:
        return _make(RAGStatus.UNKNOWN, "No data")

    priority = [RAGStatus.RED, RAGStatus.AMBER, RAGStatus.UNKNOWN, RAGStatus.GREEN]
    for p in priority:
        if any(s.status == p for s in statuses):
            count = sum(1 for s in statuses if s.status == p)
            return _make(p, f"{count} item(s) at {p.value}")

    return _make(RAGStatus.GREEN)
# Public alias — callers should use make_status instead of _make directly
make_status = _make
