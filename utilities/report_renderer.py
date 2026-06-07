"""
utilities/report_renderer.py
=============================
Jinja2-based HTML report renderer.

Responsibilities:
- Build template context dicts from collected domain results
- Render management_dashboard.html and dba_dashboard.html
- Write output files to the dated reports directory
- Compute cross-domain aggregate metrics (banner stats, critical alerts)

Design decisions:
- Context builders are pure functions: (collected_data, config) → dict
  No Jinja2 awareness. Testable without rendering.
- Renderer never raises on missing domain data — absent collectors
  yield empty lists / zero counts, not crashes
- All per-server row building happens here, not in templates
"""

from __future__ import annotations

import datetime
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from utilities.config_loader import AppConfig
from utilities.inventory_loader import InventorySummary
from utilities.path_manager import PathManager

logger = logging.getLogger(__name__)


# =============================================================================
# ERROR STUB — shown in DBA dashboard when a collector fails entirely
# =============================================================================

class _CollectionErrorStub:
    """
    Placeholder data object for a server whose collector completely failed.
    Templates check .query_error to render an error message row instead of data.
    """
    def __init__(self, server_name: str, error_message: str):
        self.server_name    = server_name
        self.environment    = "?"
        self.collection_time = datetime.datetime.now()
        self.query_error    = error_message
        self.databases      = []
        self.volumes        = []
        self.jobs           = []
        self.pairs          = []
        self.replicas       = []
        self.summary        = None
        self.not_configured = False
        self.no_jobs_found  = False


# =============================================================================
# CONTEXT BUILDERS
# =============================================================================

def _fmt_lag(minutes: Optional[float]) -> str:
    if minutes is None:
        return "—"
    if minutes < 60:
        return f"{minutes:.0f}m"
    return f"{minutes / 60:.1f}h"


def build_management_context(
    collected: Dict[str, Any],
    inventory: InventorySummary,
    config: AppConfig,
    generated_at: str,
) -> dict:
    """Build the template context for the management dashboard."""

    # ---------------------------------------------------------------
    # Backup aggregates
    # ---------------------------------------------------------------
    backup_total = 0
    backup_compliant = 0
    backup_non_compliant = 0

    for cr in collected.get("backup", []):
        if cr.success and cr.data and cr.data.summary:
            s = cr.data.summary
            backup_total        += s.total_databases
            backup_compliant    += s.compliant_count
            backup_non_compliant += s.non_compliant_count

    backup_compliant_pct = (
        (backup_compliant / backup_total * 100) if backup_total > 0 else 100.0
    )

    # ---------------------------------------------------------------
    # Disk aggregates
    # ---------------------------------------------------------------
    disk_total   = 0
    disk_critical = 0
    disk_warning  = 0
    disk_healthy  = 0

    for cr in collected.get("disk", []):
        if cr.success and cr.data and cr.data.summary:
            s = cr.data.summary
            disk_total    += s.total_volumes
            disk_critical += s.critical_count
            disk_warning  += s.warning_count
            disk_healthy  += s.healthy_count

    # ---------------------------------------------------------------
    # CHECKDB aggregates
    # ---------------------------------------------------------------
    checkdb_total    = 0
    checkdb_compliant = 0
    checkdb_warning   = 0
    checkdb_overdue   = 0
    checkdb_never     = 0

    for cr in collected.get("checkdb", []):
        if cr.success and cr.data and cr.data.summary:
            s = cr.data.summary
            checkdb_total    += s.total_databases
            checkdb_compliant += s.compliant_count
            checkdb_warning   += s.warning_count
            checkdb_overdue   += s.overdue_count
            checkdb_never     += s.never_run_count

    # ---------------------------------------------------------------
    # Job aggregates
    # ---------------------------------------------------------------
    total_jobs    = 0
    succeeded_jobs = 0
    failed_jobs   = 0
    warning_jobs  = 0

    for cr in collected.get("index_maintenance", []):
        if cr.success and cr.data and cr.data.summary:
            s = cr.data.summary
            total_jobs    += s.total_jobs
            succeeded_jobs += s.succeeded_count
            failed_jobs   += s.failed_count
            warning_jobs  += s.warning_count

    # ---------------------------------------------------------------
    # Log shipping aggregates
    # ---------------------------------------------------------------
    ls_total   = 0
    ls_healthy = 0
    ls_warning = 0
    ls_critical = 0
    ls_max_lag_min: Optional[float] = None

    for cr in collected.get("log_shipping", []):
        if cr.success and cr.data and not cr.data.not_configured and cr.data.summary:
            s = cr.data.summary
            ls_total   += s.total_pairs
            ls_healthy += s.healthy_count
            ls_warning += s.warning_count
            ls_critical += s.critical_count
            if s.max_lag_minutes is not None:
                ls_max_lag_min = max(ls_max_lag_min or 0, s.max_lag_minutes)

    ls_max_lag = _fmt_lag(ls_max_lag_min) if ls_max_lag_min is not None else None

    # ---------------------------------------------------------------
    # AG aggregates
    # ---------------------------------------------------------------
    ag_total     = 0
    ag_healthy   = 0
    ag_unhealthy = 0

    for cr in collected.get("ag", []):
        if cr.success and cr.data and not cr.data.not_configured and cr.data.summary:
            s = cr.data.summary
            ag_total     += s.total_ags
            ag_healthy   += s.healthy_replicas
            ag_unhealthy += s.unhealthy_replicas

    # ---------------------------------------------------------------
    # Critical alerts list
    # ---------------------------------------------------------------
    critical_alerts = []

    if inventory.unreachable_count > 0:
        names = ", ".join(r.server.name for r in inventory.unreachable)
        critical_alerts.append({
            "severity": "red",
            "title": f"{inventory.unreachable_count} server(s) unreachable",
            "body": f"Could not connect to: {names}",
        })

    if backup_non_compliant > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{backup_non_compliant} database(s) missing full backup",
            "body": "One or more databases have not been backed up within the 24-hour SLA.",
        })

    if disk_critical > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{disk_critical} volume(s) critically low on disk space",
            "body": f"Free space below {config.thresholds.disk.amber_min_free_pct}% threshold on one or more drives.",
        })
    elif disk_warning > 0:
        critical_alerts.append({
            "severity": "amber",
            "title": f"{disk_warning} volume(s) approaching capacity",
            "body": f"Free space between {config.thresholds.disk.amber_min_free_pct}% and {config.thresholds.disk.green_min_free_pct}%.",
        })

    if failed_jobs > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{failed_jobs} index maintenance job(s) failed",
            "body": "Review the DBA dashboard Jobs tab for failure details.",
        })

    if checkdb_overdue + checkdb_never > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{checkdb_overdue + checkdb_never} database(s) with CHECKDB SLA breach",
            "body": f"{checkdb_never} never run, {checkdb_overdue} overdue beyond {config.thresholds.checkdb.amber_max_age_days}-day threshold.",
        })

    if ls_critical > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{ls_critical} log shipping pair(s) with critical lag",
            "body": f"Lag exceeds {config.thresholds.log_shipping.amber_max_lag_minutes} minutes. Immediate DBA review required.",
        })

    if ag_unhealthy > 0:
        critical_alerts.append({
            "severity": "red",
            "title": f"{ag_unhealthy} AG replica(s) not healthy",
            "body": "One or more AG replicas are in a non-HEALTHY synchronisation state.",
        })

    # ---------------------------------------------------------------
    # Per-server status rows
    # ---------------------------------------------------------------
    # Build quick-lookup maps: server_name → CollectionResult.data
    def _result_map(domain: str) -> dict:
        return {
            cr.server_name: cr
            for cr in collected.get(domain, [])
            if cr.success and cr.data
        }

    bk_map  = _result_map("backup")
    dk_map  = _result_map("disk")
    cd_map  = _result_map("checkdb")
    ls_map  = _result_map("log_shipping")
    ag_map  = _result_map("ag")

    server_status_rows = []
    for inv_result in inventory.results:
        s = inv_result.server

        # Backup
        bk = bk_map.get(s.name)
        if not inv_result.reachable:
            bk_cls, bk_lbl = "status-unknown", "Unreachable"
        elif bk and bk.data.summary:
            nc = bk.data.summary.non_compliant_count
            bk_cls = "status-red" if nc > 0 else "status-green"
            bk_lbl = f"{nc} Missing" if nc > 0 else "OK"
        else:
            bk_cls, bk_lbl = "status-unknown", "No Data"

        # Disk
        dk = dk_map.get(s.name)
        if not inv_result.reachable:
            dk_cls, dk_lbl = "status-unknown", "Unreachable"
        elif dk and dk.data.summary:
            sm = dk.data.summary
            if sm.critical_count > 0:
                dk_cls, dk_lbl = "status-red", f"{sm.critical_count} Critical"
            elif sm.warning_count > 0:
                dk_cls, dk_lbl = "status-amber", f"{sm.warning_count} Warning"
            else:
                dk_cls, dk_lbl = "status-green", "OK"
        else:
            dk_cls, dk_lbl = "status-unknown", "No Data"

        # CHECKDB
        cd = cd_map.get(s.name)
        if not inv_result.reachable:
            cd_cls, cd_lbl = "status-unknown", "Unreachable"
        elif cd and cd.data.summary:
            sm = cd.data.summary
            if sm.non_compliant_count > 0:
                cd_cls, cd_lbl = "status-red", f"{sm.non_compliant_count} Overdue"
            elif sm.warning_count > 0:
                cd_cls, cd_lbl = "status-amber", f"{sm.warning_count} Warning"
            else:
                cd_cls, cd_lbl = "status-green", "Compliant"
        else:
            cd_cls, cd_lbl = "status-unknown", "No Data"

        # HA status (AG or Log Shipping)
        ha_cls, ha_lbl = "status-unknown", "N/A"
        if s.is_ag_member:
            ag = ag_map.get(s.name)
            if ag and not ag.data.not_configured and ag.data.summary:
                sm = ag.data.summary
                ha_cls = "status-red" if sm.unhealthy_replicas > 0 else "status-green"
                ha_lbl = f"{sm.unhealthy_replicas} Unhealthy" if sm.unhealthy_replicas > 0 else "AG Healthy"
            else:
                ha_cls, ha_lbl = "status-unknown", "AG"
        elif s.is_log_shipping:
            ls = ls_map.get(s.name)
            if ls and not ls.data.not_configured and ls.data.summary:
                sm = ls.data.summary
                if sm.critical_count > 0:
                    ha_cls, ha_lbl = "status-red", f"{sm.critical_count} Critical Lag"
                elif sm.warning_count > 0:
                    ha_cls, ha_lbl = "status-amber", "Elevated Lag"
                else:
                    ha_cls, ha_lbl = "status-green", "LS OK"
            else:
                ha_cls, ha_lbl = "status-unknown", "Log Ship"

        lc = inv_result.login_context
        server_status_rows.append({
            "server_name": s.name,
            "environment": s.environment,
            "server_type": s.server_type.replace("_", " ").title(),
            "reachable": inv_result.reachable,
            "backup_status_class": bk_cls,   "backup_status_label": bk_lbl,
            "disk_status_class":   dk_cls,   "disk_status_label":   dk_lbl,
            "checkdb_status_class": cd_cls,  "checkdb_status_label": cd_lbl,
            "ha_status_class":     ha_cls,   "ha_status_label":     ha_lbl,
            "sql_login":   lc.sql_login,
            "host_name":   lc.host_name,
            "app_name":    lc.app_name,
            "sql_version": inv_result.sql_server_version,
            "spid":        lc.spid,
        })

    # Unique login identities across all servers (for dashboard header)
    login_identities = sorted({
        r.login_context.sql_login
        for r in inventory.results
        if r.reachable and r.login_context.sql_login
    })

    return {
        "company_name":         config.reports.company_name,
        "logo_text":            config.reports.logo_text,
        "generated_at":         generated_at,
        "inventory":            inventory,
        # Backup
        "backup_total":         backup_total,
        "backup_compliant":     backup_compliant,
        "backup_non_compliant": backup_non_compliant,
        "backup_compliant_pct": backup_compliant_pct,
        # Disk
        "disk_total":           disk_total,
        "disk_critical":        disk_critical,
        "disk_warning":         disk_warning,
        "disk_healthy":         disk_healthy,
        "disk_red_threshold":   config.thresholds.disk.amber_min_free_pct,
        "disk_amber_threshold": config.thresholds.disk.green_min_free_pct,
        # CHECKDB
        "checkdb_total":        checkdb_total,
        "checkdb_compliant":    checkdb_compliant,
        "checkdb_warning":      checkdb_warning,
        "checkdb_overdue":      checkdb_overdue,
        "checkdb_never":        checkdb_never,
        # Jobs
        "total_jobs":           total_jobs,
        "succeeded_jobs":       succeeded_jobs,
        "failed_jobs":          failed_jobs,
        "warning_jobs":         warning_jobs,
        # Log Shipping
        "ls_total":             ls_total,
        "ls_healthy":           ls_healthy,
        "ls_warning":           ls_warning,
        "ls_critical":          ls_critical,
        "ls_max_lag":           ls_max_lag,
        # AG
        "ag_total":             ag_total,
        "ag_healthy":           ag_healthy,
        "ag_unhealthy":         ag_unhealthy,
        # UI
        "critical_alerts":      critical_alerts,
        "server_status_rows":   server_status_rows,
        # Login tracing
        "login_identities":     login_identities,
    }


def build_dba_context(
    collected: Dict[str, Any],
    inventory: InventorySummary,
    config: AppConfig,
    generated_at: str,
) -> dict:
    """Build the template context for the DBA dashboard."""

    def _data_list(domain: str) -> List[Any]:
        """Return list of domain data objects; failed collectors become error stubs."""
        results = []
        for cr in collected.get(domain, []):
            if cr.success and cr.data:
                results.append(cr.data)
            else:
                results.append(_CollectionErrorStub(cr.server_name, cr.error_message))
        return results

    # Build per-server login rows for the DBA login-trace panel
    login_rows = []
    for r in inventory.results:
        lc = r.login_context
        login_rows.append({
            "server_name":  r.server.name,
            "environment":  r.server.environment,
            "reachable":    r.reachable,
            "sql_login":    lc.sql_login   or ("N/A" if not r.reachable else ""),
            "host_name":    lc.host_name   or "",
            "app_name":     lc.app_name    or "",
            "server_name_": lc.server_name or "",
            "spid":         lc.spid        or "",
            "sql_version":  r.sql_server_version,
        })

    return {
        "company_name":    config.reports.company_name,
        "logo_text":       config.reports.logo_text,
        "generated_at":    generated_at,
        "inventory":       inventory,
        "backup_results":  _data_list("backup"),
        "disk_results":    _data_list("disk"),
        "checkdb_results": _data_list("checkdb"),
        "job_results":     _data_list("index_maintenance"),
        "ls_results":      _data_list("log_shipping"),
        "ag_results":      _data_list("ag"),
        "login_rows":      login_rows,
    }


# =============================================================================
# RENDERER
# =============================================================================

class ReportRenderer:
    """
    Renders Jinja2 HTML templates and writes output files.

    Usage:
        renderer = ReportRenderer(template_dir, config)
        renderer.render_management(collected, inventory, paths)
        renderer.render_dba(collected, inventory, paths)
    """

    def __init__(self, template_dir: Path, config: AppConfig):
        self.config = config
        self._env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            autoescape=select_autoescape(["html"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        # Register custom filters
        self._env.filters["round"] = round

    def render_management(
        self,
        collected: Dict[str, Any],
        inventory: InventorySummary,
        paths: PathManager,
    ) -> Path:
        """Render and write management dashboard. Returns output path."""
        generated_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        context = build_management_context(
            collected, inventory, self.config, generated_at
        )

        output_path = paths.management_dashboard_path(
            self.config.reports.management_filename
        )
        self._render_to_file("management_dashboard.html", context, output_path)
        logger.info("Management dashboard written: %s", output_path)
        return output_path

    def render_dba(
        self,
        collected: Dict[str, Any],
        inventory: InventorySummary,
        paths: PathManager,
    ) -> Path:
        """Render and write DBA dashboard. Returns output path."""
        generated_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        context = build_dba_context(
            collected, inventory, self.config, generated_at
        )

        output_path = paths.dba_dashboard_path(
            self.config.reports.dba_filename
        )
        self._render_to_file("dba_dashboard.html", context, output_path)
        logger.info("DBA dashboard written: %s", output_path)
        return output_path

    def _render_to_file(
        self,
        template_name: str,
        context: dict,
        output_path: Path,
    ) -> None:
        """Load template, render with context, write to file."""
        try:
            template = self._env.get_template(template_name)
            html = template.render(**context)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(html, encoding="utf-8")
        except Exception as exc:
            logger.error(
                "Failed to render template '%s' to '%s': %s",
                template_name, output_path, exc, exc_info=True
            )
            raise
