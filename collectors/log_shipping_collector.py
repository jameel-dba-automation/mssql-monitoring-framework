"""
collectors/log_shipping_collector.py
======================================
Monitors log shipping lag in minutes.

Query strategy:
  - Runs ALL_LOG_SHIP_STATUS which covers both primary and secondary roles
    via UNION — works on any server participating in log shipping
  - If the server has no log shipping configured, returns 0 rows (not an error)
  - Lag is calculated as: last_backup_date - last_restored_date in minutes

Result structure:
  LogShippingServerResult
    └── server_name, environment, summary (LogShippingSummary)
        └── pairs: List[LogShippingPairResult]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector
from queries.log_shipping_queries import ALL_LOG_SHIP_STATUS
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import StatusResult, get_log_shipping_status

logger = logging.getLogger(__name__)


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class LogShippingPairResult:
    """Lag for one primary→secondary database pairing."""
    role: str                                # PRIMARY or SECONDARY
    database_name: str
    primary_server: str
    secondary_server: str
    secondary_database: str
    last_backup_date: Optional[datetime]
    last_restored_date: Optional[datetime]
    lag_minutes: Optional[float]
    status: StatusResult

    @property
    def last_backup_display(self) -> str:
        if self.last_backup_date is None:
            return "Never"
        return self.last_backup_date.strftime("%Y-%m-%d %H:%M")

    @property
    def last_restore_display(self) -> str:
        if self.last_restored_date is None:
            return "Never"
        return self.last_restored_date.strftime("%Y-%m-%d %H:%M")

    @property
    def lag_display(self) -> str:
        if self.lag_minutes is None:
            return "—"
        if self.lag_minutes < 60:
            return f"{self.lag_minutes:.0f}m"
        hours = self.lag_minutes / 60
        return f"{hours:.1f}h"


@dataclass
class LogShippingSummary:
    """Server-level log shipping lag summary."""
    total_pairs: int
    healthy_count: int
    warning_count: int
    critical_count: int
    max_lag_minutes: Optional[float]

    @property
    def worst_status(self) -> str:
        if self.critical_count > 0:
            return "RED"
        if self.warning_count > 0:
            return "AMBER"
        return "GREEN"

    @property
    def has_issues(self) -> bool:
        return self.critical_count > 0 or self.warning_count > 0


@dataclass
class LogShippingServerResult:
    """All log shipping data for one SQL Server instance."""
    server_name: str
    environment: str
    collection_time: datetime
    pairs: List[LogShippingPairResult] = field(default_factory=list)
    summary: Optional[LogShippingSummary] = None
    query_error: str = ""
    not_configured: bool = False      # True if no log shipping on this server

    @property
    def critical_pairs(self) -> List[LogShippingPairResult]:
        return [p for p in self.pairs if p.status.is_critical]

    @property
    def warning_pairs(self) -> List[LogShippingPairResult]:
        return [p for p in self.pairs if p.status.is_warning]


# =============================================================================
# COLLECTOR
# =============================================================================

class LogShippingCollector(BaseCollector):
    """
    Reads log shipping monitor tables from msdb.
    Runs on both primary and secondary servers (UNION query).
    Returns empty result (not_configured=True) if no log shipping found.
    """

    @property
    def domain(self) -> str:
        return "log_shipping"

    def _collect(
        self,
        conn: Any,
        server: ServerConfig,
        config: AppConfig,
    ) -> LogShippingServerResult:

        thresholds = config.thresholds

        result = LogShippingServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        qr = self.execute_query(conn, ALL_LOG_SHIP_STATUS, label="log_ship_status")

        if not qr.success:
            result.query_error = qr.error_message
            return result

        if qr.empty:
            result.not_configured = True
            self._log.info("Log shipping: not configured on this server")
            result.summary = LogShippingSummary(
                total_pairs=0,
                healthy_count=0,
                warning_count=0,
                critical_count=0,
                max_lag_minutes=None,
            )
            return result

        for row in qr.rows:
            lag_raw = row.get("lag_minutes")
            lag = float(lag_raw) if lag_raw is not None else None
            # Negative lag (secondary ahead of primary) treated as 0
            if lag is not None and lag < 0:
                lag = 0.0

            pair = LogShippingPairResult(
                role=row.get("role", ""),
                database_name=row.get("database_name", ""),
                primary_server=row.get("primary_server", ""),
                secondary_server=row.get("secondary_server", ""),
                secondary_database=row.get("secondary_database", "") or row.get("database_name", ""),
                last_backup_date=row.get("last_backup_date"),
                last_restored_date=row.get("last_restored_date"),
                lag_minutes=lag,
                status=get_log_shipping_status(lag, thresholds),
            )
            result.pairs.append(pair)

        result.summary = self._compute_summary(result.pairs)

        self._log.info(
            "LogShipping: %d pair(s) — %d healthy, %d warning, %d critical. Max lag: %s min",
            result.summary.total_pairs,
            result.summary.healthy_count,
            result.summary.warning_count,
            result.summary.critical_count,
            f"{result.summary.max_lag_minutes:.0f}" if result.summary.max_lag_minutes else "N/A",
        )

        return result

    @staticmethod
    def _compute_summary(pairs: List[LogShippingPairResult]) -> LogShippingSummary:
        healthy  = sum(1 for p in pairs if p.status.is_healthy)
        warning  = sum(1 for p in pairs if p.status.is_warning)
        critical = sum(1 for p in pairs if p.status.is_critical)
        lags = [p.lag_minutes for p in pairs if p.lag_minutes is not None]
        return LogShippingSummary(
            total_pairs=len(pairs),
            healthy_count=healthy,
            warning_count=warning,
            critical_count=critical,
            max_lag_minutes=max(lags) if lags else None,
        )
