"""
utilities/logger.py
===================
Centralised logging configuration for the monitoring framework.

Design decisions:
- Single setup call from main.py wires up all handlers
- RotatingFileHandler prevents runaway log growth
- All modules use logging.getLogger(__name__) - no imports of this module needed
- Log format includes milliseconds for timing analysis
- Separate log file per run-date for easy archiving
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Optional


# Module-level logger for this utility itself
_logger = logging.getLogger(__name__)


def setup_logging(
    level: str = "INFO",
    log_to_file: bool = True,
    log_to_console: bool = True,
    max_log_size_mb: int = 50,
    backup_log_count: int = 7,
    log_dir: Optional[Path] = None,
    run_date: Optional[str] = None,
) -> Path:
    """
    Configure root logger with rotating file and/or console handlers.

    Args:
        level:              Log level string (DEBUG/INFO/WARNING/ERROR/CRITICAL)
        log_to_file:        Write logs to rotating file
        log_to_console:     Write logs to stdout
        max_log_size_mb:    Max size per log file before rotation
        backup_log_count:   Number of rotated files to retain
        log_dir:            Override log directory (default: <project_root>/logs)
        run_date:           Date string for log filename (default: today, YYYY-MM-DD)

    Returns:
        Path to active log file (useful for embedding in reports).
    """
    import datetime

    if run_date is None:
        run_date = datetime.date.today().isoformat()

    if log_dir is None:
        log_dir = Path(__file__).parent.parent / "logs"

    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"monitor_{run_date}.log"

    # Numeric level
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    # Root logger
    root = logging.getLogger()
    root.setLevel(numeric_level)

    # Prevent duplicate handlers if setup_logging called more than once
    if root.handlers:
        root.handlers.clear()

    # ------------------------------------------------------------------
    # Formatter
    # ------------------------------------------------------------------
    fmt = (
        "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(name)-35s | %(message)s"
    )
    date_fmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt=fmt, datefmt=date_fmt)

    # ------------------------------------------------------------------
    # File handler  — RotatingFileHandler
    # ------------------------------------------------------------------
    if log_to_file:
        max_bytes = max_log_size_mb * 1024 * 1024
        file_handler = logging.handlers.RotatingFileHandler(
            filename=log_file,
            maxBytes=max_bytes,
            backupCount=backup_log_count,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # ------------------------------------------------------------------
    # Console handler
    # ------------------------------------------------------------------
    if log_to_console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(numeric_level)
        # Slightly more compact for console
        console_fmt = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
        console_handler.setFormatter(
            logging.Formatter(fmt=console_fmt, datefmt=date_fmt)
        )
        root.addHandler(console_handler)

    # Silence noisy third-party loggers
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("pyodbc").setLevel(logging.WARNING)

    _logger.info("=" * 70)
    _logger.info("SQL Server Monitoring Framework — Logging Initialised")
    _logger.info("Log level : %s", level.upper())
    if log_to_file:
        _logger.info("Log file  : %s", log_file)
    _logger.info("=" * 70)

    return log_file


class ServerLogAdapter(logging.LoggerAdapter):
    """
    Logging adapter that prepends the server name to every log message.

    Usage:
        logger = ServerLogAdapter(logging.getLogger(__name__), server_name="SQLPROD01")
        logger.info("Connected successfully")
        # Emits: ... | collectors.backup | [SQLPROD01] Connected successfully
    """

    def __init__(self, logger: logging.Logger, server_name: str):
        super().__init__(logger, {"server": server_name})
        self.server_name = server_name

    def process(self, msg: str, kwargs: dict) -> tuple:
        return f"[{self.server_name}] {msg}", kwargs


def get_server_logger(module_name: str, server_name: str) -> ServerLogAdapter:
    """
    Convenience factory for server-scoped log adapters.

    Args:
        module_name:  Pass __name__ from the calling module
        server_name:  SQL Server instance name for context

    Returns:
        ServerLogAdapter wrapping a standard logger
    """
    return ServerLogAdapter(logging.getLogger(module_name), server_name)
