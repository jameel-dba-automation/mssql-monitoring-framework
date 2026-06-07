"""
utilities/connection_manager.py
================================
Manages pyodbc connections to SQL Server instances.

Includes login tracing: every connection captures the SQL Server-reported
login name, host name, and app name via SUSER_SNAME() so the dashboard
shows exactly which account ran the collection.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Generator, Optional

try:
    import pyodbc
    PYODBC_AVAILABLE = True
except ImportError:
    PYODBC_AVAILABLE = False

from utilities.config_loader import ServerConfig

logger = logging.getLogger(__name__)

_PREFERRED_DRIVERS = [
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server",
]


# =============================================================================
# LOGIN CONTEXT — captured once per connection
# =============================================================================

@dataclass
class LoginContext:
    """
    SQL Server identity information captured at connection time.
    Populated by ConnectionManager.get_login_context().
    """
    sql_login:   str = ""   # SUSER_SNAME()  — the login SQL Server sees
    host_name:   str = ""   # HOST_NAME()    — client machine name
    app_name:    str = ""   # APP_NAME()     — ODBC application name
    server_name: str = ""   # @@SERVERNAME   — target instance name
    spid:        int = 0    # @@SPID         — session ID for this connection

    def as_display(self) -> str:
        """One-line summary for logging and dashboard display."""
        return (
            f"Login={self.sql_login}  "
            f"Host={self.host_name}  "
            f"App={self.app_name}  "
            f"Server={self.server_name}  "
            f"SPID={self.spid}"
        )

    def as_dict(self) -> dict:
        return {
            "sql_login":   self.sql_login,
            "host_name":   self.host_name,
            "app_name":    self.app_name,
            "server_name": self.server_name,
            "spid":        self.spid,
        }


_LOGIN_CONTEXT_SQL = """
SELECT
    SUSER_SNAME()                               AS sql_login,
    HOST_NAME()                                 AS host_name,
    APP_NAME()                                  AS app_name,
    CAST(@@SERVERNAME  AS NVARCHAR(256))        AS server_name,
    @@SPID                                      AS spid;
"""


# =============================================================================
# ODBC DRIVER
# =============================================================================

def get_best_odbc_driver() -> str:
    if not PYODBC_AVAILABLE:
        raise RuntimeError("pyodbc is not installed. Run: pip install pyodbc")
    available = [d for d in pyodbc.drivers() if "SQL Server" in d or "SQL" in d]
    for preferred in _PREFERRED_DRIVERS:
        if preferred in available:
            logger.debug("Selected ODBC driver: %s", preferred)
            return preferred
    if available:
        logger.warning("No preferred driver found, falling back to: %s", available[0])
        return available[0]
    raise RuntimeError(
        "No SQL Server ODBC driver found. "
        "Install 'ODBC Driver 17 for SQL Server' from Microsoft."
    )


# =============================================================================
# CONNECTION STRING
# =============================================================================

def build_connection_string(
    server: ServerConfig,
    driver: Optional[str] = None,
    connection_timeout: int = 15,
    app_name: str = "SQLMonitorFramework",
) -> str:
    if driver is None:
        driver = get_best_odbc_driver()

    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={server.connection_string_host},{server.port}",
        "DATABASE=master",
        f"APP={app_name}",
        f"Connection Timeout={connection_timeout}",
        "Encrypt=Optional",
        "TrustServerCertificate=yes",
    ]

    if server.auth == "windows":
        parts.append("Trusted_Connection=yes")
    elif server.auth == "sql":
        parts.append(f"UID={server.username}")
        parts.append(f"PWD={server.password}")
    else:
        raise ValueError(
            f"Unknown auth type '{server.auth}' for server '{server.name}'. "
            "Expected 'windows' or 'sql'."
        )

    conn_str = ";".join(parts)
    safe_str = conn_str.replace(f"PWD={server.password}", "PWD=***") if server.auth == "sql" else conn_str
    logger.debug("[%s] Connection string: %s", server.name, safe_str)
    return conn_str


# =============================================================================
# CONNECTION MANAGER
# =============================================================================

class ConnectionManager:

    def __init__(
        self,
        server: ServerConfig,
        query_timeout: int = 60,
        connection_timeout: int = 15,
        retries: int = 2,
        retry_delay: float = 5.0,
    ):
        self.server = server
        self.query_timeout = query_timeout
        self.connection_timeout = connection_timeout
        self.retries = retries
        self.retry_delay = retry_delay
        self._driver: Optional[str] = None

    def _get_driver(self) -> str:
        if self._driver is None:
            self._driver = get_best_odbc_driver()
        return self._driver

    def connect(self) -> "pyodbc.Connection":
        conn_str = build_connection_string(
            server=self.server,
            driver=self._get_driver(),
            connection_timeout=self.connection_timeout,
        )
        last_error: Optional[Exception] = None
        for attempt in range(1, self.retries + 2):
            try:
                logger.debug("[%s] Connection attempt %d/%d",
                             self.server.name, attempt, self.retries + 1)
                conn = pyodbc.connect(conn_str, timeout=self.connection_timeout)
                conn.timeout = self.query_timeout
                logger.debug("[%s] Connected", self.server.name)
                return conn
            except Exception as exc:
                last_error = exc
                logger.warning("[%s] Attempt %d failed: %s", self.server.name, attempt, exc)
                if attempt <= self.retries:
                    time.sleep(self.retry_delay)
        logger.error("[%s] All connection attempts exhausted: %s", self.server.name, last_error)
        raise last_error  # type: ignore[misc]

    @contextmanager
    def get_connection(self) -> Generator["pyodbc.Connection", None, None]:
        conn = self.connect()
        try:
            yield conn
        except Exception:
            logger.exception("[%s] Exception during connection use", self.server.name)
            raise
        finally:
            try:
                conn.close()
                logger.debug("[%s] Connection closed", self.server.name)
            except Exception:
                pass

    def get_login_context(self) -> LoginContext:
        """
        Open a connection, run SUSER_SNAME() / HOST_NAME() / APP_NAME(),
        and return a populated LoginContext. Never raises — returns empty
        LoginContext on failure.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(_LOGIN_CONTEXT_SQL)
                row = cursor.fetchone()
                if row:
                    ctx = LoginContext(
                        sql_login=str(row[0] or ""),
                        host_name=str(row[1] or ""),
                        app_name=str(row[2] or ""),
                        server_name=str(row[3] or ""),
                        spid=int(row[4] or 0),
                    )
                    logger.info("[%s] Login context: %s", self.server.name, ctx.as_display())
                    return ctx
        except Exception as exc:
            logger.warning("[%s] Could not retrieve login context: %s", self.server.name, exc)
        return LoginContext()

    def test_connection(self) -> tuple[bool, str]:
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT 1 AS test_val, @@SERVERNAME AS server_name")
                row = cursor.fetchone()
                server_name = row[1] if row else "unknown"
                logger.info("[%s] Connection test passed. @@SERVERNAME=%s",
                            self.server.name, server_name)
                return True, f"OK — @@SERVERNAME={server_name}"
        except Exception as exc:
            logger.error("[%s] Connection test FAILED: %s", self.server.name, exc)
            return False, str(exc)

    def execute_query(self, sql: str) -> list[dict]:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]


# =============================================================================
# FACTORY
# =============================================================================

def create_connection_manager(
    server: ServerConfig,
    query_timeout: int = 60,
    connection_timeout: int = 15,
    retries: int = 2,
    retry_delay: float = 5.0,
) -> ConnectionManager:
    return ConnectionManager(
        server=server,
        query_timeout=query_timeout,
        connection_timeout=connection_timeout,
        retries=retries,
        retry_delay=retry_delay,
    )
