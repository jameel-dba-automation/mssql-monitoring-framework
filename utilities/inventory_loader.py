"""
utilities/inventory_loader.py
==============================
Pre-flight inventory validation — tests connectivity to all enabled servers
and captures the login context (which account is being used) for each.

Login context (SUSER_SNAME, HOST_NAME, APP_NAME) is logged at INFO level
and stored in ServerInventoryResult so it can appear in dashboards.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import List, Optional

from utilities.config_loader import AppConfig, ServerConfig
from utilities.connection_manager import LoginContext, create_connection_manager

logger = logging.getLogger(__name__)


@dataclass
class ServerInventoryResult:
    """Connectivity test result + login context for a single server."""
    server:             ServerConfig
    reachable:          bool
    error_message:      str          = ""
    sql_server_version: str          = ""
    login_context:      LoginContext = field(default_factory=LoginContext)

    @property
    def display_name(self) -> str:
        return self.server.name

    @property
    def environment(self) -> str:
        return self.server.environment

    @property
    def server_type(self) -> str:
        return self.server.server_type

    @property
    def login_display(self) -> str:
        """Short login string for dashboard display."""
        lc = self.login_context
        if not lc.sql_login:
            return "Unknown"
        return f"{lc.sql_login} @ {lc.host_name}"


@dataclass
class InventorySummary:
    results: List[ServerInventoryResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def reachable(self) -> List[ServerInventoryResult]:
        return [r for r in self.results if r.reachable]

    @property
    def unreachable(self) -> List[ServerInventoryResult]:
        return [r for r in self.results if not r.reachable]

    @property
    def reachable_count(self) -> int:
        return len(self.reachable)

    @property
    def unreachable_count(self) -> int:
        return len(self.unreachable)

    def get_result(self, server_name: str) -> Optional[ServerInventoryResult]:
        return next((r for r in self.results if r.server.name == server_name), None)

    def log_summary(self) -> None:
        logger.info("=" * 60)
        logger.info("Inventory Check Summary")
        logger.info("  Total     : %d", self.total)
        logger.info("  Reachable : %d", self.reachable_count)
        logger.info("  Unreachable : %d", self.unreachable_count)
        for r in self.reachable:
            logger.info("  ✓ %-25s  version=%-12s  login=%s",
                        r.server.name,
                        r.sql_server_version,
                        r.login_display)
        for r in self.unreachable:
            logger.warning("  ✗ %-25s  %s", r.server.name, r.error_message)
        logger.info("=" * 60)


class InventoryLoader:

    def __init__(self, config: AppConfig):
        self.config = config

    def run(self, max_workers: Optional[int] = None) -> InventorySummary:
        servers = self.config.enabled_servers
        if not servers:
            logger.warning("No enabled servers in configuration.")
            return InventorySummary()

        workers = max_workers or self.config.framework.parallel_workers
        logger.info("Testing connectivity to %d server(s) with %d workers…",
                    len(servers), workers)

        summary = InventorySummary()

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inv") as executor:
            future_map = {
                executor.submit(self._test_server, s): s for s in servers
            }
            for future in as_completed(future_map):
                server = future_map[future]
                try:
                    summary.results.append(future.result())
                except Exception as exc:
                    logger.error("[%s] Unexpected inventory error: %s", server.name, exc)
                    summary.results.append(ServerInventoryResult(
                        server=server, reachable=False,
                        error_message=f"Unexpected error: {exc}",
                    ))

        summary.results.sort(key=lambda r: r.server.name)
        summary.log_summary()
        return summary

    def _test_server(self, server: ServerConfig) -> ServerInventoryResult:
        """Test one server. Always returns — never raises."""
        logger.debug("[%s] Testing connectivity…", server.name)
        cm = create_connection_manager(
            server=server,
            connection_timeout=self.config.framework.connection_timeout_seconds,
            retries=self.config.framework.connection_retries,
            retry_delay=float(self.config.framework.retry_delay_seconds),
        )
        try:
            with cm.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT
                        CAST(SERVERPROPERTY('ProductVersion') AS VARCHAR(50)) AS version,
                        SUSER_SNAME()                                         AS sql_login,
                        HOST_NAME()                                           AS host_name,
                        APP_NAME()                                            AS app_name,
                        CAST(@@SERVERNAME AS NVARCHAR(256))                   AS server_name,
                        @@SPID                                                AS spid
                """)
                row = cursor.fetchone()
                version   = str(row[0] or "") if row else ""
                lc = LoginContext(
                    sql_login=str(row[1] or ""),
                    host_name=str(row[2] or ""),
                    app_name=str(row[3] or ""),
                    server_name=str(row[4] or ""),
                    spid=int(row[5] or 0),
                ) if row else LoginContext()

                logger.info("[%s] ✓ Reachable  version=%-12s  %s",
                            server.name, version, lc.as_display())

                return ServerInventoryResult(
                    server=server,
                    reachable=True,
                    sql_server_version=version,
                    login_context=lc,
                )
        except Exception as exc:
            logger.error("[%s] ✗ Unreachable: %s", server.name, exc)
            return ServerInventoryResult(
                server=server, reachable=False, error_message=str(exc),
            )
