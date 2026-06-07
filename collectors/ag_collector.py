"""
collectors/ag_collector.py
===========================
Monitors Always On Availability Group replica synchronisation health and lag.

Version handling:
  SQL Server 2019+ has secondary_lag_seconds in dm_hadr_database_replica_states.
  2016/2017 do not. The collector checks the server version first and picks
  the correct query variant automatically.

Result structure:
  AGServerResult
    └── server_name, environment, summary (AGSummary)
        └── replicas: List[AGReplicaResult]
            └── databases: List[AGDatabaseResult]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector
from queries.ag_queries import (
    AG_DATABASE_DETAIL_2019,
    AG_DATABASE_DETAIL_COMPAT,
    AG_REPLICA_STATUS_2019,
    AG_REPLICA_STATUS_COMPAT,
    AG_SUMMARY,
    AG_VERSION_CHECK,
)
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import (
    RAGStatus,
    StatusResult,
    make_status,
    get_ag_lag_status,
    get_ag_redo_queue_status,
)

logger = logging.getLogger(__name__)

# SQL Server 2019 = major version 15
_SQL2019_MAJOR = 15


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class AGDatabaseResult:
    """AG sync state for one database on one replica."""
    ag_name: str
    replica_name: str
    database_name: str
    sync_state: str
    sync_health: str
    is_suspended: bool
    suspend_reason: str
    send_queue_kb: Optional[int]
    redo_queue_kb: Optional[int]
    lag_seconds: Optional[float]
    lag_minutes: Optional[float]

    @property
    def redo_queue_mb(self) -> Optional[float]:
        if self.redo_queue_kb is None:
            return None
        return self.redo_queue_kb / 1024.0

    @property
    def lag_display(self) -> str:
        if self.lag_minutes is None:
            return "—"
        if self.lag_minutes < 1:
            return f"{self.lag_minutes * 60:.0f}s"
        return f"{self.lag_minutes:.1f}m"

    @property
    def is_healthy(self) -> bool:
        return (
            self.sync_health == "HEALTHY"
            and not self.is_suspended
            and self.sync_state in ("SYNCHRONIZED", "SYNCHRONIZING")
        )


def _sync_health_status(sync_health: str, connected_state: str) -> StatusResult:
    """Convert AG synchronization_health_desc to RAG StatusResult."""
    if sync_health == "HEALTHY" and connected_state == "CONNECTED":
        return make_status(RAGStatus.GREEN, "Healthy", "Healthy")
    if sync_health == "PARTIALLY_HEALTHY":
        return make_status(RAGStatus.AMBER, "Partially healthy", "Warning")
    if sync_health == "NOT_HEALTHY" or connected_state != "CONNECTED":
        return make_status(RAGStatus.RED, f"{sync_health} / {connected_state}", "Critical")
    return make_status(RAGStatus.UNKNOWN, f"{sync_health}", "Unknown")


@dataclass
class AGReplicaResult:
    """AG health for one replica."""
    ag_name: str
    replica_name: str
    availability_mode: str
    failover_mode: str
    replica_role: str
    operational_state: str
    connected_state: str
    sync_health: str
    last_error: str
    send_queue_mb: Optional[float]
    redo_queue_mb: Optional[float]
    lag_minutes: Optional[float]
    database_count: int
    synced_db_count: int
    not_synced_db_count: int
    sync_health_status: StatusResult
    lag_status: StatusResult
    redo_queue_status: StatusResult
    databases: List[AGDatabaseResult] = field(default_factory=list)

    @property
    def is_primary(self) -> bool:
        return self.replica_role == "PRIMARY"

    @property
    def send_queue_display(self) -> str:
        if self.send_queue_mb is None:
            return "—"
        return f"{self.send_queue_mb:.1f} MB"

    @property
    def redo_queue_display(self) -> str:
        if self.redo_queue_mb is None:
            return "—"
        return f"{self.redo_queue_mb:.1f} MB"

    @property
    def lag_display(self) -> str:
        if self.lag_minutes is None:
            return "—"
        if self.lag_minutes < 1:
            return f"{self.lag_minutes * 60:.0f}s"
        return f"{self.lag_minutes:.1f}m"

    @property
    def worst_status(self) -> StatusResult:
        candidates = [self.sync_health_status, self.lag_status, self.redo_queue_status]
        for p in [RAGStatus.RED, RAGStatus.AMBER, RAGStatus.UNKNOWN, RAGStatus.GREEN]:
            match = next((s for s in candidates if s.status == p), None)
            if match:
                return match
        return self.sync_health_status


@dataclass
class AGSummary:
    """Server-level AG summary counts."""
    total_ags: int
    total_replicas: int
    healthy_replicas: int
    unhealthy_replicas: int

    @property
    def worst_status(self) -> str:
        return "RED" if self.unhealthy_replicas > 0 else "GREEN"

    @property
    def all_healthy(self) -> bool:
        return self.unhealthy_replicas == 0


@dataclass
class AGServerResult:
    """All AG data for one SQL Server instance."""
    server_name: str
    environment: str
    collection_time: datetime
    replicas: List[AGReplicaResult] = field(default_factory=list)
    summary: Optional[AGSummary] = None
    query_error: str = ""
    not_configured: bool = False

    @property
    def unhealthy_replicas(self) -> List[AGReplicaResult]:
        return [r for r in self.replicas if r.worst_status.is_critical]

    @property
    def secondary_replicas(self) -> List[AGReplicaResult]:
        return [r for r in self.replicas if not r.is_primary]


# =============================================================================
# COLLECTOR
# =============================================================================

class AGCollector(BaseCollector):
    """
    Collects AG replica health from sys.dm_hadr_* DMVs.
    Automatically selects the correct query variant based on SQL Server version.
    Returns not_configured=True if no AGs detected (not an error).
    """

    @property
    def domain(self) -> str:
        return "ag"

    def _get_sql_major_version(self, conn: Any) -> int:
        """Return SQL Server major version integer. Defaults to 0 on failure."""
        qr = self.execute_query(conn, AG_VERSION_CHECK, label="version_check")
        if qr.success and qr.first:
            try:
                return int(qr.first.get("major_version", 0))
            except (TypeError, ValueError):
                pass
        return 0

    def _collect(
        self,
        conn: Any,
        server: ServerConfig,
        config: AppConfig,
    ) -> AGServerResult:

        thresholds = config.thresholds

        result = AGServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        # ── Version check: pick correct query variant ───────────────────────
        major_version = self._get_sql_major_version(conn)
        self._log.debug("SQL Server major version: %d", major_version)

        replica_sql   = AG_REPLICA_STATUS_2019   if major_version >= _SQL2019_MAJOR else AG_REPLICA_STATUS_COMPAT
        db_detail_sql = AG_DATABASE_DETAIL_2019  if major_version >= _SQL2019_MAJOR else AG_DATABASE_DETAIL_COMPAT

        # ── Query 1: Replica-level status ───────────────────────────────────
        qr = self.execute_query(conn, replica_sql, label="ag_replica_status")

        if not qr.success:
            result.query_error = qr.error_message
            return result

        if qr.empty:
            result.not_configured = True
            self._log.info("AG: Not configured on this server")
            result.summary = AGSummary(
                total_ags=0, total_replicas=0,
                healthy_replicas=0, unhealthy_replicas=0,
            )
            return result

        replica_map: dict = {}

        for row in qr.rows:
            redo_mb_raw = row.get("redo_queue_mb")
            send_mb_raw = row.get("send_queue_mb")
            lag_min_raw = row.get("lag_minutes")

            redo_mb = float(redo_mb_raw) if redo_mb_raw is not None else None
            send_mb = float(send_mb_raw) if send_mb_raw is not None else None
            lag_min = float(lag_min_raw) if lag_min_raw is not None else None

            sync_health = row.get("sync_health", "")
            connected   = row.get("connected_state", "")

            replica = AGReplicaResult(
                ag_name=row.get("ag_name", ""),
                replica_name=row.get("replica_name", ""),
                availability_mode=row.get("availability_mode", ""),
                failover_mode=row.get("failover_mode", ""),
                replica_role=row.get("replica_role", ""),
                operational_state=row.get("operational_state", ""),
                connected_state=connected,
                sync_health=sync_health,
                last_error=row.get("last_error", "") or "",
                send_queue_mb=send_mb,
                redo_queue_mb=redo_mb,
                lag_minutes=lag_min,
                database_count=int(row.get("database_count") or 0),
                synced_db_count=int(row.get("synced_db_count") or 0),
                not_synced_db_count=int(row.get("not_synced_db_count") or 0),
                sync_health_status=_sync_health_status(sync_health, connected),
                lag_status=get_ag_lag_status(lag_min, thresholds),
                redo_queue_status=get_ag_redo_queue_status(redo_mb, thresholds),
            )

            key = f"{replica.ag_name}::{replica.replica_name}"
            replica_map[key] = replica
            result.replicas.append(replica)

        # ── Query 2: Database-level detail ──────────────────────────────────
        qr_db = self.execute_query(conn, db_detail_sql, label="ag_db_detail")

        if qr_db.success:
            for row in qr_db.rows:
                key = f"{row.get('ag_name', '')}::{row.get('replica_name', '')}"
                lag_s = row.get("lag_seconds")
                lag_m = float(lag_s) / 60.0 if lag_s is not None else None

                db_result = AGDatabaseResult(
                    ag_name=row.get("ag_name", ""),
                    replica_name=row.get("replica_name", ""),
                    database_name=row.get("database_name", ""),
                    sync_state=row.get("sync_state", ""),
                    sync_health=row.get("sync_health", ""),
                    is_suspended=bool(row.get("is_suspended", False)),
                    suspend_reason=row.get("suspend_reason_desc", "") or "",
                    send_queue_kb=row.get("send_queue_kb"),
                    redo_queue_kb=row.get("redo_queue_kb"),
                    lag_seconds=float(lag_s) if lag_s is not None else None,
                    lag_minutes=lag_m,
                )
                if key in replica_map:
                    replica_map[key].databases.append(db_result)

        # ── Query 3: Summary ────────────────────────────────────────────────
        qr_sum = self.execute_query(conn, AG_SUMMARY, label="ag_summary")

        if qr_sum.success and qr_sum.first:
            row = qr_sum.first
            result.summary = AGSummary(
                total_ags=int(row.get("total_ags") or 0),
                total_replicas=len(result.replicas),
                healthy_replicas=int(row.get("healthy_replica_count") or 0),
                unhealthy_replicas=int(row.get("unhealthy_replica_count") or 0),
            )
        else:
            healthy = sum(1 for r in result.replicas if r.sync_health_status.is_healthy)
            result.summary = AGSummary(
                total_ags=len({r.ag_name for r in result.replicas}),
                total_replicas=len(result.replicas),
                healthy_replicas=healthy,
                unhealthy_replicas=len(result.replicas) - healthy,
            )

        self._log.info(
            "AG: %d AG(s), %d replica(s) — %d healthy, %d unhealthy",
            result.summary.total_ags, result.summary.total_replicas,
            result.summary.healthy_replicas, result.summary.unhealthy_replicas,
        )

        return result
