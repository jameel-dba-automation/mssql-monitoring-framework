"""
collectors/backup_collector.py
================================
Collects full backup status for all databases on a SQL Server instance.

Scope:
  - Full (type='D') backups only
  - Last backup per database
  - Age in hours
  - RAG status per database
  - Server-level summary counts

Result structure:
  BackupServerResult
    └── server_name, environment, summary (BackupSummary)
        └── databases: List[DatabaseBackupResult]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector, CollectionResult
from queries.backup_queries import BACKUP_SUMMARY, FULL_BACKUP_STATUS
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import StatusResult, get_backup_status

logger = logging.getLogger(__name__)


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class DatabaseBackupResult:
    """Backup status for one database."""
    database_name: str
    db_state: str
    recovery_model: str
    last_full_backup: Optional[datetime]     # None = never backed up
    backup_age_hours: Optional[float]        # None = never backed up
    status: StatusResult                     # RAG status object

    @property
    def last_backup_display(self) -> str:
        """Human-readable last backup datetime."""
        if self.last_full_backup is None:
            return "Never"
        return self.last_full_backup.strftime("%Y-%m-%d %H:%M")

    @property
    def age_display(self) -> str:
        """Human-readable age string."""
        if self.backup_age_hours is None:
            return "—"
        if self.backup_age_hours < 24:
            return f"{self.backup_age_hours:.1f}h"
        days = self.backup_age_hours / 24
        return f"{days:.1f}d"


@dataclass
class BackupSummary:
    """Server-level backup compliance summary."""
    total_databases: int
    compliant_count: int        # Backed up within SLA
    non_compliant_count: int    # Overdue or never backed up

    @property
    def compliance_pct(self) -> float:
        if self.total_databases == 0:
            return 100.0
        return (self.compliant_count / self.total_databases) * 100

    @property
    def is_fully_compliant(self) -> bool:
        return self.non_compliant_count == 0


@dataclass
class BackupServerResult:
    """All backup data for one SQL Server instance."""
    server_name: str
    environment: str
    collection_time: datetime
    databases: List[DatabaseBackupResult] = field(default_factory=list)
    summary: Optional[BackupSummary] = None
    query_error: str = ""               # Set if the backup query itself failed

    @property
    def critical_databases(self) -> List[DatabaseBackupResult]:
        """Databases with RED status (missing/overdue backup)."""
        return [d for d in self.databases if d.status.is_critical]

    @property
    def healthy_databases(self) -> List[DatabaseBackupResult]:
        return [d for d in self.databases if d.status.is_healthy]

    @property
    def worst_status(self) -> str:
        """'RED' if any database is critical, else 'GREEN'."""
        if any(d.status.is_critical for d in self.databases):
            return "RED"
        return "GREEN"


# =============================================================================
# COLLECTOR
# =============================================================================

class BackupCollector(BaseCollector):
    """
    Collects full backup status from msdb.dbo.backupset.

    One instance is created per framework run; collect() is called once
    per server from the ThreadPoolExecutor in main.py.
    """

    @property
    def domain(self) -> str:
        return "backup"

    def _collect(
        self,
        conn: Any,
        server: ServerConfig,
        config: AppConfig,
    ) -> BackupServerResult:
        """
        Execute backup queries and build BackupServerResult.
        """
        thresholds = config.thresholds
        max_age_hours = thresholds.backup.full_backup_max_age_hours

        result = BackupServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        # ---------------------------------------------------------------
        # Query 1: Per-database backup status
        # ---------------------------------------------------------------
        sql = FULL_BACKUP_STATUS.format(max_age_hours=max_age_hours)
        qr = self.execute_query(conn, sql, label="full_backup_status")

        if not qr.success:
            result.query_error = qr.error_message
            # Return partial result — summary will be skipped
            return result

        for row in qr.rows:
            last_backup = row.get("last_full_backup")
            age_hours_raw = row.get("backup_age_hours")

            # age_hours comes back as int from DATEDIFF; None if never backed up
            age_hours: Optional[float] = (
                float(age_hours_raw) if age_hours_raw is not None else None
            )

            db_result = DatabaseBackupResult(
                database_name=row["database_name"],
                db_state=row.get("db_state", "ONLINE"),
                recovery_model=row.get("recovery_model", ""),
                last_full_backup=last_backup,
                backup_age_hours=age_hours,
                status=get_backup_status(age_hours, thresholds),
            )
            result.databases.append(db_result)

        # ---------------------------------------------------------------
        # Query 2: Summary counts
        # ---------------------------------------------------------------
        sql_summary = BACKUP_SUMMARY.format(max_age_hours=max_age_hours)
        qr_summary = self.execute_query(conn, sql_summary, label="backup_summary")

        if qr_summary.success and qr_summary.first:
            row = qr_summary.first
            result.summary = BackupSummary(
                total_databases=int(row.get("total_databases", 0)),
                compliant_count=int(row.get("compliant_count", 0)),
                non_compliant_count=int(row.get("non_compliant_count", 0)),
            )
        else:
            # Build summary from per-database results as fallback
            result.summary = self._compute_summary_from_databases(result.databases)

        self._log.info(
            "Backup: %d databases — %d compliant, %d non-compliant",
            result.summary.total_databases,
            result.summary.compliant_count,
            result.summary.non_compliant_count,
        )

        return result

    @staticmethod
    def _compute_summary_from_databases(
        databases: List[DatabaseBackupResult],
    ) -> BackupSummary:
        """Fallback: derive summary from per-db result list."""
        compliant = sum(1 for d in databases if d.status.is_healthy)
        return BackupSummary(
            total_databases=len(databases),
            compliant_count=compliant,
            non_compliant_count=len(databases) - compliant,
        )
