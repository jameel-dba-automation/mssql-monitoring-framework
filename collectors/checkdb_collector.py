"""
collectors/checkdb_collector.py
=================================
Reads last successful DBCC CHECKDB timestamp via DBCC DBINFO().

Execution model (all on one connection to share temp table scope):
  1. Drop + create #dbcc_results temp table (two separate execute() calls)
  2. For each database: INSERT INTO #dbcc_results EXEC DBCC DBINFO(...)
  3. Read dbi_dbccLastKnownGood from temp table
  4. Drop temp table
  5. Compute age and RAG status per database
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector
from queries.checkdb_queries import (
    CHECKDB_CAPTURE_ONE_DB,
    CHECKDB_CLEANUP,
    CHECKDB_CREATE_TEMP,
    CHECKDB_DATABASE_LIST,
    CHECKDB_DROP_TEMP,
    CHECKDB_READ_RESULTS,
)
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import StatusResult, get_checkdb_status

logger = logging.getLogger(__name__)


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class DatabaseCheckdbResult:
    """CHECKDB history for one database."""
    database_name: str
    db_state: str
    recovery_model: str
    last_checkdb: Optional[datetime]
    checkdb_age_days: Optional[float]
    status: StatusResult

    @property
    def last_checkdb_display(self) -> str:
        return "Never" if self.last_checkdb is None else self.last_checkdb.strftime("%Y-%m-%d %H:%M")

    @property
    def age_display(self) -> str:
        if self.checkdb_age_days is None:
            return "—"
        if self.checkdb_age_days < 1:
            return f"{self.checkdb_age_days * 24:.0f}h"
        return f"{self.checkdb_age_days:.1f}d"


@dataclass
class CheckdbSummary:
    total_databases: int
    compliant_count: int
    warning_count: int
    overdue_count: int
    never_run_count: int

    @property
    def non_compliant_count(self) -> int:
        return self.overdue_count + self.never_run_count

    @property
    def is_fully_compliant(self) -> bool:
        return self.non_compliant_count == 0

    @property
    def worst_status(self) -> str:
        if self.overdue_count > 0 or self.never_run_count > 0:
            return "RED"
        if self.warning_count > 0:
            return "AMBER"
        return "GREEN"


@dataclass
class CheckdbServerResult:
    server_name: str
    environment: str
    collection_time: datetime
    databases: List[DatabaseCheckdbResult] = field(default_factory=list)
    summary: Optional[CheckdbSummary] = None
    query_error: str = ""

    @property
    def critical_databases(self) -> List[DatabaseCheckdbResult]:
        return [d for d in self.databases if d.status.is_critical]

    @property
    def warning_databases(self) -> List[DatabaseCheckdbResult]:
        return [d for d in self.databases if d.status.is_warning]


# =============================================================================
# COLLECTOR
# =============================================================================

class CheckdbCollector(BaseCollector):

    @property
    def domain(self) -> str:
        return "checkdb"

    def _collect(self, conn: Any, server: ServerConfig, config: AppConfig) -> CheckdbServerResult:
        thresholds = config.thresholds
        result = CheckdbServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        # Step 1: Get database list
        qr_dbs = self.execute_query(conn, CHECKDB_DATABASE_LIST, label="db_list")
        if not qr_dbs.success:
            result.query_error = qr_dbs.error_message
            return result

        databases = qr_dbs.rows
        if not databases:
            result.summary = CheckdbSummary(0, 0, 0, 0, 0)
            return result

        self._log.debug("CHECKDB: %d databases to inspect", len(databases))

        # Step 2: Create temp table — DROP first, then CREATE (two separate batches)
        cursor = conn.cursor()
        try:
            cursor.execute(CHECKDB_DROP_TEMP)
            cursor.execute(CHECKDB_CREATE_TEMP)
            conn.commit()
        except Exception as exc:
            result.query_error = f"Temp table setup failed: {exc}"
            self._log.error("CHECKDB temp table error: %s", exc)
            return result

        # Step 3: Per-database DBCC DBINFO capture
        db_checkdb_map: dict = {}

        for db_row in databases:
            db_name = db_row["database_name"]
            safe_name = db_name.replace("]", "]]")

            # Clear previous rows
            try:
                cursor.execute("DELETE FROM #dbcc_results")
            except Exception:
                pass

            # Capture DBCC DBINFO for this DB
            try:
                cursor.execute(CHECKDB_CAPTURE_ONE_DB.format(db_name=safe_name))
            except Exception as exc:
                self._log.warning("DBCC DBINFO failed [%s]: %s", db_name, exc)
                db_checkdb_map[db_name] = None
                continue

            # Read result — field_value column (index 0, only column selected)
            try:
                cursor.execute(CHECKDB_READ_RESULTS)
                rows = cursor.fetchall()
                val_str = str(rows[0][0]).strip() if rows else ""
                db_checkdb_map[db_name] = self._parse_checkdb_date(val_str)
            except Exception as exc:
                self._log.warning("Read CHECKDB result failed [%s]: %s", db_name, exc)
                db_checkdb_map[db_name] = None

        # Step 4: Cleanup
        try:
            cursor.execute(CHECKDB_CLEANUP)
            conn.commit()
        except Exception:
            pass

        # Step 5: Build result objects
        now = datetime.now()
        for db_row in databases:
            db_name = db_row["database_name"]
            last_checkdb = db_checkdb_map.get(db_name)
            age_days: Optional[float] = None
            if last_checkdb is not None:
                age_days = (now - last_checkdb).total_seconds() / 86400.0

            result.databases.append(DatabaseCheckdbResult(
                database_name=db_name,
                db_state=db_row.get("db_state", "ONLINE"),
                recovery_model=db_row.get("recovery_model", ""),
                last_checkdb=last_checkdb,
                checkdb_age_days=age_days,
                status=get_checkdb_status(age_days, thresholds),
            ))

        result.summary = self._compute_summary(result.databases, thresholds)
        self._log.info(
            "CHECKDB: %d DBs — %d compliant, %d warning, %d overdue, %d never run",
            result.summary.total_databases, result.summary.compliant_count,
            result.summary.warning_count, result.summary.overdue_count,
            result.summary.never_run_count,
        )
        return result

    @staticmethod
    def _parse_checkdb_date(value: str) -> Optional[datetime]:
        if not value or not value.strip():
            return None
        formats = [
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%b %d %Y %I:%M%p",
            "%b  %d %Y %I:%M%p",   # double-space for single-digit days
        ]
        for fmt in formats:
            try:
                dt = datetime.strptime(value.strip(), fmt)
                if dt.year == 1900:
                    return None
                return dt
            except ValueError:
                continue
        logger.warning("Could not parse CHECKDB date: '%s'", value)
        return None

    @staticmethod
    def _compute_summary(databases: List[DatabaseCheckdbResult], thresholds) -> CheckdbSummary:
        green_th = thresholds.checkdb.green_max_age_days
        amber_th = thresholds.checkdb.amber_max_age_days
        compliant = warning = overdue = never_run = 0
        for db in databases:
            if db.checkdb_age_days is None:
                never_run += 1
            elif db.checkdb_age_days <= green_th:
                compliant += 1
            elif db.checkdb_age_days <= amber_th:
                warning += 1
            else:
                overdue += 1
        return CheckdbSummary(len(databases), compliant, warning, overdue, never_run)
