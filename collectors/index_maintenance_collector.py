"""
collectors/index_maintenance_collector.py
==========================================
Monitors SQL Agent index maintenance jobs — last run status only.
No job execution. Read-only from msdb system tables.

Result structure:
  IndexMaintenanceServerResult
    └── server_name, environment, summary (IndexMaintenanceSummary)
        └── jobs: List[IndexJobResult]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector
from queries.index_maintenance_queries import INDEX_JOB_STATUS, INDEX_JOB_SUMMARY
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import StatusResult, get_job_status

logger = logging.getLogger(__name__)


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class IndexJobResult:
    """Last run status for one index maintenance job."""
    job_name: str
    job_enabled: bool
    last_run_datetime: Optional[datetime]
    last_run_outcome: Optional[int]      # 0=Failed, 1=Success, 2=Retry, 3=Cancelled
    outcome_label: str
    duration_minutes: Optional[float]
    outcome_message: str
    status: StatusResult

    @property
    def last_run_display(self) -> str:
        if self.last_run_datetime is None:
            return "Never"
        return self.last_run_datetime.strftime("%Y-%m-%d %H:%M")

    @property
    def duration_display(self) -> str:
        if self.duration_minutes is None:
            return "—"
        if self.duration_minutes < 1:
            return f"{self.duration_minutes * 60:.0f}s"
        return f"{self.duration_minutes:.0f}m"

    @property
    def short_message(self) -> str:
        """Truncate long outcome messages for table display."""
        if not self.outcome_message:
            return ""
        return self.outcome_message[:200] + ("…" if len(self.outcome_message) > 200 else "")


@dataclass
class IndexMaintenanceSummary:
    """Server-level index maintenance job summary."""
    total_jobs: int
    succeeded_count: int
    failed_count: int
    warning_count: int        # Retry or Cancelled
    never_run_count: int

    @property
    def has_failures(self) -> bool:
        return self.failed_count > 0

    @property
    def worst_status(self) -> str:
        if self.failed_count > 0:
            return "RED"
        if self.warning_count > 0 or self.never_run_count > 0:
            return "AMBER"
        return "GREEN"


@dataclass
class IndexMaintenanceServerResult:
    """All index maintenance data for one SQL Server instance."""
    server_name: str
    environment: str
    collection_time: datetime
    jobs: List[IndexJobResult] = field(default_factory=list)
    summary: Optional[IndexMaintenanceSummary] = None
    query_error: str = ""

    @property
    def failed_jobs(self) -> List[IndexJobResult]:
        return [j for j in self.jobs if j.status.is_critical]

    @property
    def no_jobs_found(self) -> bool:
        return len(self.jobs) == 0


# =============================================================================
# COLLECTOR
# =============================================================================

class IndexMaintenanceCollector(BaseCollector):
    """
    Reads SQL Agent job history for index maintenance jobs.
    Pattern matching in SQL identifies jobs without requiring exact names.
    """

    @property
    def domain(self) -> str:
        return "index_maintenance"

    def _collect(
        self,
        conn: Any,
        server: ServerConfig,
        config: AppConfig,
    ) -> IndexMaintenanceServerResult:

        result = IndexMaintenanceServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        # ---------------------------------------------------------------
        # Query 1: Per-job status
        # ---------------------------------------------------------------
        qr = self.execute_query(conn, INDEX_JOB_STATUS, label="index_job_status")

        if not qr.success:
            result.query_error = qr.error_message
            return result

        for row in qr.rows:
            outcome_raw = row.get("last_run_outcome")
            outcome = int(outcome_raw) if outcome_raw is not None else None

            duration_raw = row.get("duration_minutes")
            duration = float(duration_raw) if duration_raw is not None else None

            last_run_dt = row.get("last_run_datetime")

            job = IndexJobResult(
                job_name=row.get("job_name", ""),
                job_enabled=bool(row.get("job_enabled", True)),
                last_run_datetime=last_run_dt,
                last_run_outcome=outcome,
                outcome_label=row.get("outcome_label", "Unknown"),
                duration_minutes=duration,
                outcome_message=row.get("outcome_message", "") or "",
                status=get_job_status(outcome),
            )
            result.jobs.append(job)

        # ---------------------------------------------------------------
        # Query 2: Summary
        # ---------------------------------------------------------------
        qr_sum = self.execute_query(conn, INDEX_JOB_SUMMARY, label="index_job_summary")

        if qr_sum.success and qr_sum.first:
            row = qr_sum.first
            result.summary = IndexMaintenanceSummary(
                total_jobs=int(row.get("total_index_jobs") or 0),
                succeeded_count=int(row.get("succeeded_count") or 0),
                failed_count=int(row.get("failed_count") or 0),
                warning_count=int(row.get("warning_count") or 0),
                never_run_count=int(row.get("never_run_count") or 0),
            )
        else:
            result.summary = self._compute_summary(result.jobs)

        self._log.info(
            "IndexMaint: %d job(s) found — %d succeeded, %d failed, %d warning",
            result.summary.total_jobs,
            result.summary.succeeded_count,
            result.summary.failed_count,
            result.summary.warning_count,
        )

        return result

    @staticmethod
    def _compute_summary(jobs: List[IndexJobResult]) -> IndexMaintenanceSummary:
        succeeded = sum(1 for j in jobs if j.last_run_outcome == 1)
        failed    = sum(1 for j in jobs if j.last_run_outcome == 0)
        warning   = sum(1 for j in jobs if j.last_run_outcome in (2, 3))
        never_run = sum(1 for j in jobs if j.last_run_outcome is None)
        return IndexMaintenanceSummary(
            total_jobs=len(jobs),
            succeeded_count=succeeded,
            failed_count=failed,
            warning_count=warning,
            never_run_count=never_run,
        )
