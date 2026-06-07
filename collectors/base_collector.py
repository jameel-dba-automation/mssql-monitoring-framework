"""
collectors/base_collector.py
=============================
Abstract base class for all monitoring collectors.

Responsibilities:
- Shared execute_query() wrapper with per-query error isolation
- Consistent logging using ServerLogAdapter
- CollectionResult envelope every collector must return
- Timing instrumentation on every query

Design decisions:
- BaseCollector is NOT aware of HTML or DataFrames — pure data layer
- Each concrete collector returns domain-specific result dataclasses
- Query errors are CAUGHT and flagged, never propagated — a single bad
  query must never abort the entire collection run for that server
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from utilities.config_loader import AppConfig, ServerConfig
from utilities.connection_manager import create_connection_manager
from utilities.logger import get_server_logger

logger = logging.getLogger(__name__)


# =============================================================================
# COLLECTION RESULT ENVELOPE
# =============================================================================

@dataclass
class CollectionResult:
    """
    Wraps the output of any collector run for a single server.

    Attributes:
        server_name:   Name from ServerConfig
        domain:        Collector domain ('backup', 'disk', 'checkdb', ...)
        success:       False if connection or query completely failed
        error_message: Human-readable failure reason (empty on success)
        data:          Domain-specific result object (None on failure)
        duration_ms:   Collection wall-clock time in milliseconds
    """
    server_name: str
    domain: str
    success: bool
    error_message: str = ""
    data: Any = None
    duration_ms: float = 0.0

    @property
    def failed(self) -> bool:
        return not self.success


@dataclass
class QueryResult:
    """
    Result of a single SQL query execution.

    Attributes:
        rows:          List of row dicts (column name → value)
        success:       False if the query raised an exception
        error_message: Exception message on failure
        duration_ms:   Query wall-clock time
    """
    rows: List[Dict[str, Any]] = field(default_factory=list)
    success: bool = True
    error_message: str = ""
    duration_ms: float = 0.0

    @property
    def empty(self) -> bool:
        return len(self.rows) == 0

    @property
    def first(self) -> Optional[Dict[str, Any]]:
        """Return first row or None."""
        return self.rows[0] if self.rows else None


# =============================================================================
# BASE COLLECTOR
# =============================================================================

class BaseCollector(ABC):
    """
    Abstract base for all domain collectors.

    Concrete collectors must implement:
        domain (property) → str
        collect(server, config) → CollectionResult

    Concrete collectors should call:
        self.execute_query(conn, sql, label) → QueryResult
    """

    def __init__(self):
        # Logger set per-collect() call with server context
        self._log: Optional[logging.LoggerAdapter] = None

    @property
    @abstractmethod
    def domain(self) -> str:
        """Short domain name used in logs and result keys, e.g. 'backup'."""
        ...

    @abstractmethod
    def _collect(self, conn: Any, server: ServerConfig, config: AppConfig) -> Any:
        """
        Domain-specific collection logic.

        Args:
            conn:   Open pyodbc connection (do NOT close it here)
            server: ServerConfig for the target instance
            config: Full AppConfig for threshold access

        Returns:
            Domain result object (dataclass defined by the concrete collector)

        Raises:
            Exception: Any unhandled error — BaseCollector.collect() wraps this.
        """
        ...

    def collect(self, server: ServerConfig, config: AppConfig) -> CollectionResult:
        """
        Public entry point — called by the orchestrator for each server.

        Handles:
        - Connection lifecycle
        - Timing
        - Top-level exception catching
        - CollectionResult construction

        Returns:
            CollectionResult — never raises.
        """
        self._log = get_server_logger(__name__, server.name)
        start = time.perf_counter()

        self._log.info("Starting %s collection", self.domain)

        try:
            cm = create_connection_manager(
                server=server,
                query_timeout=config.framework.query_timeout_seconds,
                connection_timeout=config.framework.connection_timeout_seconds,
                retries=config.framework.connection_retries,
                retry_delay=float(config.framework.retry_delay_seconds),
            )

            with cm.get_connection() as conn:
                domain_data = self._collect(conn, server, config)

            elapsed_ms = (time.perf_counter() - start) * 1000
            self._log.info(
                "%s collection complete (%.0fms)", self.domain, elapsed_ms
            )

            return CollectionResult(
                server_name=server.name,
                domain=self.domain,
                success=True,
                data=domain_data,
                duration_ms=elapsed_ms,
            )

        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000
            self._log.error(
                "%s collection FAILED after %.0fms: %s",
                self.domain, elapsed_ms, exc, exc_info=True
            )
            return CollectionResult(
                server_name=server.name,
                domain=self.domain,
                success=False,
                error_message=str(exc),
                duration_ms=elapsed_ms,
            )

    def execute_query(
        self,
        conn: Any,
        sql: str,
        label: str = "query",
    ) -> QueryResult:
        """
        Execute a single SQL statement on an open connection.

        Exceptions are CAUGHT and returned in QueryResult.success=False.
        This isolates individual query failures from the broader collection.

        Args:
            conn:  Open pyodbc connection
            sql:   T-SQL statement
            label: Human-readable label for logging

        Returns:
            QueryResult — never raises.
        """
        start = time.perf_counter()
        log = self._log or logger

        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            columns = [col[0] for col in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
            elapsed_ms = (time.perf_counter() - start) * 1000

            log.debug(
                "Query [%s] returned %d row(s) in %.0fms",
                label, len(rows), elapsed_ms
            )

            return QueryResult(rows=rows, success=True, duration_ms=elapsed_ms)

        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000
            log.warning(
                "Query [%s] failed after %.0fms: %s",
                label, elapsed_ms, exc
            )
            return QueryResult(
                rows=[],
                success=False,
                error_message=str(exc),
                duration_ms=elapsed_ms,
            )
