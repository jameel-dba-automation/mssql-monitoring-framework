"""
main.py
=======
SQL Server Monitoring Framework — Complete Entry Point

Phases implemented:
    Phase 1 : Config, Logging, Path Management, Inventory Check
    Phase 2 : Backup, Disk, CHECKDB collectors
    Phase 3 : Index Maintenance, Log Shipping, AG collectors
    Phase 4 : HTML rendering (Management + DBA dashboards)
    Phase 5 : Parallel execution, error isolation, report pruning

Usage:
    python main.py
    python main.py --dry-run               # Inventory only — no collection
    python main.py --config /path/to/settings.yaml
    python main.py --log-level DEBUG
    python main.py --date 2026-06-01       # Re-run for a specific date
    python main.py --skip-domains disk,ag  # Skip specific collectors
"""

from __future__ import annotations

import argparse
import datetime
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List

# ── Project root on sys.path ──────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ── Framework utilities ───────────────────────────────────────────────────────
from utilities.config_loader import AppConfig, ConfigLoader, ServerConfig
from utilities.inventory_loader import InventoryLoader, InventorySummary, ServerInventoryResult
from utilities.logger import setup_logging
from utilities.path_manager import PathManager
from utilities.report_renderer import ReportRenderer

# ── Collectors ────────────────────────────────────────────────────────────────
from collectors.ag_collector import AGCollector
from collectors.backup_collector import BackupCollector
from collectors.base_collector import BaseCollector, CollectionResult
from collectors.checkdb_collector import CheckdbCollector
from collectors.disk_collector import DiskCollector
from collectors.index_maintenance_collector import IndexMaintenanceCollector
from collectors.log_shipping_collector import LogShippingCollector

logger = logging.getLogger(__name__)

# ── All collector domains in execution order ──────────────────────────────────
ALL_DOMAINS = ["backup", "disk", "checkdb", "index_maintenance", "log_shipping", "ag"]


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SQL Server Monitoring Framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py
  python main.py --dry-run
  python main.py --log-level DEBUG
  python main.py --config /opt/sqlmonitor/config/settings.yaml
  python main.py --skip-domains log_shipping,ag
  python main.py --date 2026-06-01
        """,
    )
    parser.add_argument("--config", type=Path, default=None,
                        help="Path to settings.yaml")
    parser.add_argument("--dry-run", action="store_true",
                        help="Inventory check only — no data collection or reports")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        default=None, help="Override log level from config")
    parser.add_argument("--date", type=lambda s: datetime.date.fromisoformat(s),
                        default=None, help="Override run date YYYY-MM-DD")
    parser.add_argument("--skip-domains", type=str, default="",
                        help="Comma-separated collector domains to skip "
                             f"(choices: {', '.join(ALL_DOMAINS)})")
    parser.add_argument("--no-report", action="store_true",
                        help="Collect data but skip HTML report generation")
    return parser.parse_args()


# =============================================================================
# BOOTSTRAP
# =============================================================================

def bootstrap(args: argparse.Namespace):
    """Load config, wire logging, resolve paths. Returns (config, paths, run_date)."""
    config   = ConfigLoader.load(config_path=args.config)
    run_date = args.date or datetime.date.today()
    log_level = args.log_level or config.logging.level

    paths = PathManager(
        project_root=_PROJECT_ROOT,
        run_date=run_date,
        reports_subdir=config.reports.output_base_dir,
    )
    paths.ensure_all_dirs()

    setup_logging(
        level=log_level,
        log_to_file=config.logging.log_to_file,
        log_to_console=config.logging.log_to_console,
        max_log_size_mb=config.logging.max_log_size_mb,
        backup_log_count=config.logging.backup_log_count,
        log_dir=paths.logs_dir,
        run_date=run_date.isoformat(),
    )

    logger.info("=" * 70)
    logger.info("SQL Server Monitoring Framework  v%s", config.framework.version)
    logger.info("Run date      : %s", run_date.isoformat())
    logger.info("Servers       : %d enabled", len(config.enabled_servers))
    logger.info("Report output : %s", paths.today_report_dir)
    logger.info("=" * 70)

    pruned = paths.prune_old_reports(config.framework.report_retention_days)
    if pruned:
        logger.info("Pruned %d old report director(ies)", pruned)

    return config, paths, run_date


# =============================================================================
# COLLECTOR FACTORY
# =============================================================================

def _build_collectors(skip_domains: List[str]) -> Dict[str, BaseCollector]:
    """
    Instantiate all collectors, skipping any in skip_domains.
    Returns dict keyed by domain name.
    """
    registry = {
        "backup":            BackupCollector(),
        "disk":              DiskCollector(),
        "checkdb":           CheckdbCollector(),
        "index_maintenance": IndexMaintenanceCollector(),
        "log_shipping":      LogShippingCollector(),
        "ag":                AGCollector(),
    }
    for domain in skip_domains:
        if domain in registry:
            logger.info("Skipping domain: %s (--skip-domains)", domain)
            del registry[domain]
        else:
            logger.warning("Unknown domain in --skip-domains: '%s' (ignored)", domain)
    return registry


# =============================================================================
# COLLECTION — parallel per server, sequential per domain per server
# =============================================================================

def _collect_server(
    inv_result: ServerInventoryResult,
    collectors: Dict[str, BaseCollector],
    config: AppConfig,
) -> Dict[str, CollectionResult]:
    """
    Run all collectors against one server.
    Called from a thread — returns domain → CollectionResult.
    Never raises.
    """
    server = inv_result.server
    results: Dict[str, CollectionResult] = {}

    for domain, collector in collectors.items():
        cr = collector.collect(server, config)
        results[domain] = cr

    return results


def run_collection(
    config: AppConfig,
    inventory: InventorySummary,
    collectors: Dict[str, BaseCollector],
) -> Dict[str, List[CollectionResult]]:
    """
    Parallel collection across all reachable servers.

    Returns:
        dict[domain] = [CollectionResult, ...] — one per server
    """
    reachable = inventory.reachable

    if not reachable:
        logger.error("No reachable servers — skipping collection.")
        return {domain: [] for domain in collectors}

    logger.info(
        "Collecting from %d server(s) across %d domain(s) with %d worker(s)…",
        len(reachable), len(collectors), config.framework.parallel_workers,
    )

    # domain → list of results, one per server
    aggregated: Dict[str, List[CollectionResult]] = {d: [] for d in collectors}

    t0 = time.perf_counter()

    with ThreadPoolExecutor(
        max_workers=config.framework.parallel_workers,
        thread_name_prefix="collector",
    ) as executor:
        future_map = {
            executor.submit(_collect_server, inv, collectors, config): inv
            for inv in reachable
        }

        for future in as_completed(future_map):
            inv_result = future_map[future]
            try:
                server_results = future.result()
                for domain, cr in server_results.items():
                    aggregated[domain].append(cr)
            except Exception as exc:
                # Shouldn't happen — _collect_server never raises — but just in case
                logger.error(
                    "[%s] Unexpected error in collection future: %s",
                    inv_result.server.name, exc, exc_info=True,
                )
                for domain in collectors:
                    aggregated[domain].append(CollectionResult(
                        server_name=inv_result.server.name,
                        domain=domain,
                        success=False,
                        error_message=f"Unexpected orchestration error: {exc}",
                    ))

    elapsed = time.perf_counter() - t0
    _log_collection_summary(aggregated, elapsed)
    return aggregated


def _log_collection_summary(
    aggregated: Dict[str, List[CollectionResult]],
    elapsed_sec: float,
) -> None:
    """Log per-domain success/failure counts."""
    logger.info("─" * 60)
    logger.info("Collection complete in %.1fs", elapsed_sec)
    for domain, results in aggregated.items():
        ok  = sum(1 for r in results if r.success)
        bad = sum(1 for r in results if not r.success)
        logger.info("  %-20s  %d OK  %d failed", domain, ok, bad)
        for r in results:
            if not r.success:
                logger.warning("    ✗ [%s] %s", r.server_name, r.error_message)
    logger.info("─" * 60)


# =============================================================================
# REPORT GENERATION
# =============================================================================

def run_report_generation(
    config: AppConfig,
    paths: PathManager,
    collected: Dict[str, List[CollectionResult]],
    inventory: InventorySummary,
) -> tuple:
    """
    Render management and DBA HTML dashboards.
    Returns (management_path, dba_path).
    """
    renderer = ReportRenderer(
        template_dir=paths.templates_dir,
        config=config,
    )

    logger.info("Rendering management dashboard…")
    mgmt_path = renderer.render_management(collected, inventory, paths)

    logger.info("Rendering DBA dashboard…")
    dba_path = renderer.render_dba(collected, inventory, paths)

    return mgmt_path, dba_path


# =============================================================================
# MAIN
# =============================================================================

def main() -> int:
    """
    Full framework execution.

    Exit codes:
        0  All servers reachable, all collectors succeeded
        1  Partial success (some servers unreachable or collectors failed)
        2  Fatal error (config invalid, zero reachable servers, render failed)
    """
    args = parse_args()

    # ── Bootstrap ────────────────────────────────────────────────────────────
    try:
        config, paths, run_date = bootstrap(args)
    except FileNotFoundError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"FATAL during bootstrap: {exc}", file=sys.stderr)
        return 2

    # ── Parse skip-domains ───────────────────────────────────────────────────
    skip_domains = [d.strip() for d in args.skip_domains.split(",") if d.strip()]

    # ── Phase 1: Inventory ───────────────────────────────────────────────────
    logger.info("PHASE 1 — INVENTORY CHECK")
    inventory = InventoryLoader(config).run()

    if args.dry_run:
        logger.info("--dry-run: stopping after inventory check.")
        return 0 if inventory.unreachable_count == 0 else 1

    if inventory.reachable_count == 0:
        logger.error("Zero servers reachable. Cannot collect data.")
        return 2

    # ── Phase 2-3: Data collection ───────────────────────────────────────────
    logger.info("PHASE 2-3 — DATA COLLECTION")
    collectors = _build_collectors(skip_domains)
    collected  = run_collection(config, inventory, collectors)

    if args.no_report:
        logger.info("--no-report: skipping HTML generation.")
        return 0

    # ── Phase 4: Report generation ───────────────────────────────────────────
    logger.info("PHASE 4 — REPORT GENERATION")
    try:
        mgmt_path, dba_path = run_report_generation(config, paths, collected, inventory)
    except Exception as exc:
        logger.error("Report generation failed: %s", exc, exc_info=True)
        return 2

    # ── Final summary ────────────────────────────────────────────────────────
    logger.info("=" * 70)
    logger.info("RUN COMPLETE")
    logger.info("  Servers  : %d total  |  %d reachable  |  %d unreachable",
                inventory.total, inventory.reachable_count, inventory.unreachable_count)
    logger.info("  Reports  : %s", paths.today_report_dir)
    logger.info("    Management : %s", mgmt_path.name)
    logger.info("    DBA        : %s", dba_path.name)
    logger.info("=" * 70)

    any_failure = (
        inventory.unreachable_count > 0
        or any(
            not cr.success
            for results in collected.values()
            for cr in results
        )
    )
    return 1 if any_failure else 0


if __name__ == "__main__":
    sys.exit(main())
