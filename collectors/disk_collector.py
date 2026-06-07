"""
collectors/disk_collector.py
=============================
Collects disk volume utilisation for all volumes used by this SQL instance.

Uses sys.dm_os_volume_stats — no xp_cmdshell, no PowerShell, no linked servers.
Requires: VIEW SERVER STATE permission on the monitoring account.

Result structure:
  DiskServerResult
    └── server_name, environment, summary (DiskSummary)
        └── volumes: List[VolumeResult]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from collectors.base_collector import BaseCollector
from queries.disk_queries import DISK_ALERT_SUMMARY, VOLUME_SPACE
from utilities.config_loader import AppConfig, ServerConfig
from utilities.rag_helper import StatusResult, get_disk_status

logger = logging.getLogger(__name__)


# =============================================================================
# RESULT DATACLASSES
# =============================================================================

@dataclass
class VolumeResult:
    """Disk space metrics for one volume/drive."""
    volume_mount_point: str          # e.g. "C:\", "D:\", "/mnt/data"
    total_gb: float
    used_gb: float
    free_gb: float
    free_pct: float
    status: StatusResult             # RAG status object

    @property
    def used_pct(self) -> float:
        return 100.0 - self.free_pct

    @property
    def free_pct_display(self) -> str:
        return f"{self.free_pct:.1f}%"

    @property
    def total_gb_display(self) -> str:
        return f"{self.total_gb:.1f} GB"

    @property
    def free_gb_display(self) -> str:
        return f"{self.free_gb:.1f} GB"

    @property
    def drive_label(self) -> str:
        """Normalise mount point for display (strip trailing backslash)."""
        return self.volume_mount_point.rstrip("\\").rstrip("/") or self.volume_mount_point


@dataclass
class DiskSummary:
    """Server-level disk alert counts."""
    total_volumes: int
    critical_count: int     # RED: free < amber threshold
    warning_count: int      # AMBER: free between amber and green thresholds
    healthy_count: int      # GREEN: free > green threshold

    @property
    def has_critical(self) -> bool:
        return self.critical_count > 0

    @property
    def has_warning(self) -> bool:
        return self.warning_count > 0

    @property
    def worst_status_label(self) -> str:
        if self.critical_count > 0:
            return "RED"
        if self.warning_count > 0:
            return "AMBER"
        return "GREEN"


@dataclass
class DiskServerResult:
    """All disk data for one SQL Server instance."""
    server_name: str
    environment: str
    collection_time: datetime
    volumes: List[VolumeResult] = field(default_factory=list)
    summary: Optional[DiskSummary] = None
    query_error: str = ""

    @property
    def critical_volumes(self) -> List[VolumeResult]:
        return [v for v in self.volumes if v.status.is_critical]

    @property
    def warning_volumes(self) -> List[VolumeResult]:
        return [v for v in self.volumes if v.status.is_warning]

    @property
    def worst_status(self) -> str:
        if any(v.status.is_critical for v in self.volumes):
            return "RED"
        if any(v.status.is_warning for v in self.volumes):
            return "AMBER"
        return "GREEN"


# =============================================================================
# COLLECTOR
# =============================================================================

class DiskCollector(BaseCollector):
    """
    Collects volume utilisation from sys.dm_os_volume_stats.
    Deduplicated by volume_mount_point (multiple DBs on same volume = 1 row).
    """

    @property
    def domain(self) -> str:
        return "disk"

    def _collect(
        self,
        conn: Any,
        server: ServerConfig,
        config: AppConfig,
    ) -> DiskServerResult:

        thresholds = config.thresholds

        result = DiskServerResult(
            server_name=server.name,
            environment=server.environment,
            collection_time=datetime.now(),
        )

        # ---------------------------------------------------------------
        # Query 1: Per-volume space
        # ---------------------------------------------------------------
        qr = self.execute_query(conn, VOLUME_SPACE, label="volume_space")

        if not qr.success:
            result.query_error = qr.error_message
            return result

        seen_mount_points: set = set()

        for row in qr.rows:
            mount_point = row.get("volume_mount_point", "")

            # Deduplicate — CROSS APPLY can return same volume multiple times
            if mount_point in seen_mount_points:
                continue
            seen_mount_points.add(mount_point)

            free_pct_raw = row.get("free_pct")
            free_pct = float(free_pct_raw) if free_pct_raw is not None else None

            volume = VolumeResult(
                volume_mount_point=mount_point,
                total_gb=float(row.get("total_gb") or 0),
                used_gb=float(row.get("used_gb") or 0),
                free_gb=float(row.get("free_gb") or 0),
                free_pct=free_pct or 0.0,
                status=get_disk_status(free_pct, thresholds),
            )
            result.volumes.append(volume)

        # ---------------------------------------------------------------
        # Query 2: Alert summary
        # ---------------------------------------------------------------
        sql_summary = DISK_ALERT_SUMMARY.format(
            red_threshold=thresholds.disk.amber_min_free_pct,    # <amber = RED
            amber_threshold=thresholds.disk.green_min_free_pct,  # <green = AMBER
        )
        qr_summary = self.execute_query(conn, sql_summary, label="disk_summary")

        if qr_summary.success and qr_summary.first:
            row = qr_summary.first
            result.summary = DiskSummary(
                total_volumes=int(row.get("total_volumes") or 0),
                critical_count=int(row.get("critical_count") or 0),
                warning_count=int(row.get("warning_count") or 0),
                healthy_count=int(row.get("healthy_count") or 0),
            )
        else:
            # Fallback: compute from volume list
            result.summary = self._compute_summary_from_volumes(
                result.volumes, thresholds
            )

        self._log.info(
            "Disk: %d volume(s) — %d critical, %d warning, %d healthy",
            result.summary.total_volumes,
            result.summary.critical_count,
            result.summary.warning_count,
            result.summary.healthy_count,
        )

        return result

    @staticmethod
    def _compute_summary_from_volumes(volumes, thresholds) -> DiskSummary:
        """Derive summary from per-volume results."""
        green_th = thresholds.disk.green_min_free_pct
        amber_th = thresholds.disk.amber_min_free_pct
        critical = sum(1 for v in volumes if v.free_pct < amber_th)
        warning  = sum(1 for v in volumes if amber_th <= v.free_pct < green_th)
        healthy  = sum(1 for v in volumes if v.free_pct >= green_th)
        return DiskSummary(
            total_volumes=len(volumes),
            critical_count=critical,
            warning_count=warning,
            healthy_count=healthy,
        )
