"""
utilities/path_manager.py
=========================
Single source of truth for all file system paths used by the framework.

Design decisions:
- No module should construct its own paths — always use PathManager
- All paths are absolute (resolved relative to project root at init)
- Report directories are created on demand, never assumed to exist
- Old reports are pruned automatically based on retention config
"""

from __future__ import annotations

import datetime
import logging
import shutil
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class PathManager:
    """
    Resolves and manages all filesystem paths for the monitoring framework.

    Attributes:
        project_root:    Absolute path to sql_monitor/
        config_dir:      config/
        logs_dir:        logs/
        reports_dir:     reports/
        templates_dir:   html_templates/
        static_dir:      static/
        today_report_dir: reports/YYYY-MM-DD/  (created on first access)
    """

    def __init__(
        self,
        project_root: Optional[Path] = None,
        run_date: Optional[datetime.date] = None,
        reports_subdir: str = "reports",
    ):
        """
        Args:
            project_root:   Override project root. Defaults to parent of utilities/
            run_date:       Override run date. Defaults to today.
            reports_subdir: Name of reports base directory (from config)
        """
        if project_root is None:
            # utilities/path_manager.py  →  utilities/  →  project_root/
            project_root = Path(__file__).parent.parent.resolve()

        self.project_root = project_root
        self.run_date = run_date or datetime.date.today()

        # Static directory layout
        self.config_dir = project_root / "config"
        self.logs_dir = project_root / "logs"
        self.templates_dir = project_root / "html_templates"
        self.static_dir = project_root / "static"
        self.inventory_dir = project_root / "inventory"
        self.queries_dir = project_root / "queries"

        # Reports: base + dated subdirectory
        self.reports_base_dir = project_root / reports_subdir
        self.today_report_dir = (
            self.reports_base_dir / self.run_date.isoformat()
        )

    # ------------------------------------------------------------------
    # Report paths
    # ------------------------------------------------------------------

    def management_dashboard_path(self, filename: str = "management_dashboard.html") -> Path:
        """Full path for today's management dashboard HTML."""
        self._ensure_today_report_dir()
        return self.today_report_dir / filename

    def dba_dashboard_path(self, filename: str = "dba_dashboard.html") -> Path:
        """Full path for today's DBA dashboard HTML."""
        self._ensure_today_report_dir()
        return self.today_report_dir / filename

    # ------------------------------------------------------------------
    # Template paths
    # ------------------------------------------------------------------

    def template_path(self, template_name: str) -> Path:
        """Resolve a Jinja2 template by filename."""
        path = self.templates_dir / template_name
        if not path.exists():
            raise FileNotFoundError(
                f"Template not found: {path}\n"
                f"Available templates: {list(self.templates_dir.glob('*.html'))}"
            )
        return path

    # ------------------------------------------------------------------
    # Static asset paths
    # ------------------------------------------------------------------

    def css_path(self, filename: str) -> Path:
        return self.static_dir / "css" / filename

    def js_path(self, filename: str) -> Path:
        return self.static_dir / "js" / filename

    # ------------------------------------------------------------------
    # Lifecycle helpers
    # ------------------------------------------------------------------

    def _ensure_today_report_dir(self) -> None:
        """Create today's dated report directory if it doesn't exist."""
        if not self.today_report_dir.exists():
            self.today_report_dir.mkdir(parents=True, exist_ok=True)
            logger.debug("Created report directory: %s", self.today_report_dir)

    def prune_old_reports(self, retention_days: int) -> int:
        """
        Remove report directories older than retention_days.

        Args:
            retention_days: Number of days of reports to keep

        Returns:
            Number of directories removed
        """
        if not self.reports_base_dir.exists():
            return 0

        cutoff = datetime.date.today() - datetime.timedelta(days=retention_days)
        removed = 0

        for entry in self.reports_base_dir.iterdir():
            if not entry.is_dir():
                continue
            try:
                dir_date = datetime.date.fromisoformat(entry.name)
                if dir_date < cutoff:
                    shutil.rmtree(entry)
                    logger.info("Pruned old report directory: %s", entry)
                    removed += 1
            except ValueError:
                # Directory name is not a date — skip it
                pass

        if removed:
            logger.info("Pruned %d old report director(ies) older than %s", removed, cutoff)

        return removed

    def ensure_all_dirs(self) -> None:
        """Create all required framework directories if they don't exist."""
        dirs = [
            self.config_dir,
            self.logs_dir,
            self.templates_dir,
            self.static_dir / "css",
            self.static_dir / "js",
            self.inventory_dir,
            self.reports_base_dir,
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        logger.debug("Verified all framework directories exist.")

    def __repr__(self) -> str:
        return (
            f"PathManager(root={self.project_root}, "
            f"run_date={self.run_date.isoformat()}, "
            f"report_dir={self.today_report_dir})"
        )
