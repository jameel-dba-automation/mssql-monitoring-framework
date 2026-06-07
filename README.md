# SQL Server Monitoring Framework

Lightweight Python-based monitoring framework for enterprise SQL Server estates.
Generates professional HTML dashboards — no central database required.

---

## Architecture

```
sql_monitor/
├── config/
│   └── settings.yaml          ← All thresholds, server inventory, behaviour
├── collectors/                ← One collector per monitoring domain
│   ├── base_collector.py
│   ├── backup_collector.py
│   ├── disk_collector.py
│   ├── checkdb_collector.py
│   ├── index_maintenance_collector.py
│   ├── log_shipping_collector.py
│   └── ag_collector.py
├── queries/                   ← Pure T-SQL constants (no Python logic)
│   ├── backup_queries.py
│   ├── disk_queries.py
│   ├── checkdb_queries.py
│   ├── index_maintenance_queries.py
│   ├── log_shipping_queries.py
│   └── ag_queries.py
├── html_templates/            ← Jinja2 HTML templates
│   ├── management_dashboard.html
│   └── dba_dashboard.html
├── utilities/
│   ├── config_loader.py       ← YAML → typed dataclasses
│   ├── logger.py              ← Rotating file + console logging
│   ├── path_manager.py        ← All file I/O paths
│   ├── connection_manager.py  ← pyodbc, Windows/SQL auth, retry
│   ├── rag_helper.py          ← All RAG threshold logic
│   ├── inventory_loader.py    ← Pre-flight connectivity check
│   └── report_renderer.py     ← Jinja2 rendering engine
├── reports/                   ← Generated HTML (auto-created)
│   └── YYYY-MM-DD/
│       ├── management_dashboard.html
│       └── dba_dashboard.html
├── logs/                      ← Rotating log files (auto-created)
├── main.py                    ← Entry point
└── requirements.txt
```

---

## Monitoring Scope

| Domain | Source | Management View | DBA View |
|---|---|---|---|
| **Full Backup** | `msdb.dbo.backupset` | Compliance % | Per-DB last backup + age |
| **Disk Space** | `sys.dm_os_volume_stats` | Critical volumes | Per-drive free % + usage bar |
| **DBCC CHECKDB** | `DBCC DBINFO()` | Compliant/overdue count | Per-DB last run + age |
| **Index Maint Jobs** | `msdb.dbo.sysjobs` | Failed job count | Job name, last run, duration, message |
| **Log Shipping** | `msdb.dbo.log_shipping_monitor_*` | Servers with lag | Primary/secondary lag in minutes |
| **Always On AG** | `sys.dm_hadr_*` | Healthy/unhealthy AGs | Replica role, sync health, queue size, lag |

---

## Requirements

### Python
- Python 3.10+
- Packages: see `requirements.txt`

### SQL Server ODBC Driver
Install on the monitoring server (where Python runs):

```
Microsoft ODBC Driver 17 for SQL Server  (recommended)
Microsoft ODBC Driver 18 for SQL Server  (also supported)
```

Download: https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server

### SQL Server Permissions
The monitoring account (service account running Python) needs:

```sql
-- On each monitored instance:
USE master;
CREATE LOGIN [DOMAIN\svc_sqlmonitor] FROM WINDOWS;
-- Or for SQL auth:
-- CREATE LOGIN [sqlmonitor] WITH PASSWORD = 'YourPassword';

CREATE USER [DOMAIN\svc_sqlmonitor] FOR LOGIN [DOMAIN\svc_sqlmonitor];

-- Required permissions:
GRANT VIEW SERVER STATE TO [DOMAIN\svc_sqlmonitor];  -- disk, AG DMVs
GRANT VIEW ANY DATABASE TO [DOMAIN\svc_sqlmonitor];  -- database list
EXEC msdb.dbo.sp_addrolemember 'SQLAgentReaderRole', 'DOMAIN\svc_sqlmonitor';  -- job history
-- CHECKDB via DBCC DBINFO() requires db-level VIEW DATABASE STATE:
EXEC sp_msforeachdb 'USE [?]; GRANT VIEW DATABASE STATE TO [DOMAIN\svc_sqlmonitor]';
```

---

## Installation

```bash
# 1. Clone / extract the framework to the monitoring server
cd C:\SQLMonitor        # or /opt/sqlmonitor on Linux

# 2. Create virtual environment (recommended)
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure servers and thresholds
notepad config\settings.yaml

# 5. Test connectivity
python main.py --dry-run

# 6. Run full collection and generate reports
python main.py
```

---

## Configuration

Edit `config/settings.yaml`:

### Adding a server

```yaml
servers:
  - name: "SQLPROD01"           # Display name (used in dashboards)
    host: "SQLPROD01"           # Hostname or IP
    port: 1433
    instance: ""                # Leave blank for default instance
    server_type: "standalone"   # standalone | ag_primary | ag_secondary | log_shipping
    environment: "PROD"         # PROD | UAT | DR | DEV
    auth: "windows"             # windows | sql
    username: ""                # SQL auth only
    password: ""                # SQL auth only
    enabled: true

  - name: "SQLPROD02\\INST1"    # Named instance
    host: "SQLPROD02"
    port: 1433
    instance: "INST1"
    server_type: "ag_primary"
    environment: "PROD"
    auth: "windows"
    enabled: true
    ag_name: "AG_PROD"          # AG name (informational)
```

### Adjusting thresholds

```yaml
thresholds:
  backup:
    full_backup_max_age_hours: 24    # RED if older

  disk:
    green_min_free_pct: 20           # >20% = GREEN
    amber_min_free_pct: 10           # 10-20% = AMBER, <10% = RED

  checkdb:
    green_max_age_days: 7
    amber_max_age_days: 14

  log_shipping:
    green_max_lag_minutes: 60
    amber_max_lag_minutes: 120

  ag:
    green_max_lag_minutes: 5
    amber_max_lag_minutes: 15
```

---

## Usage

```bash
# Standard daily run
python main.py

# Pre-flight connectivity check only (no SQL queries, no reports)
python main.py --dry-run

# Debug mode — verbose logging
python main.py --log-level DEBUG

# Skip specific collectors
python main.py --skip-domains log_shipping,ag

# Collect data but do not write HTML reports
python main.py --no-report

# Use alternate config file
python main.py --config /path/to/other_settings.yaml

# Re-generate reports for a past date
python main.py --date 2026-05-31
```

### Exit codes (for scheduler integration)

| Code | Meaning |
|---|---|
| `0` | All servers reachable, all collectors succeeded |
| `1` | Partial success (some servers unreachable or collectors failed) |
| `2` | Fatal error (config invalid, zero reachable, render failed) |

---

## Scheduling — Windows Task Scheduler

```
Program:  C:\SQLMonitor\.venv\Scripts\python.exe
Args:     C:\SQLMonitor\main.py
Start in: C:\SQLMonitor
Schedule: Daily at 06:00
```

Or create `run_monitor.bat`:

```bat
@echo off
cd /d C:\SQLMonitor
call .venv\Scripts\activate
python main.py >> logs\scheduler.log 2>&1
```

---

## Reports

Reports are written to `reports/YYYY-MM-DD/`:

| File | Audience | Content |
|---|---|---|
| `management_dashboard.html` | Management | Summary cards, RAG indicators, server status table |
| `dba_dashboard.html` | DBA team | Collapsible per-server technical detail, all domains |

Open in any modern browser. No web server required.
Reports older than `report_retention_days` (config) are pruned automatically.

---

## Troubleshooting

### Connection failures
```bash
# Test connectivity manually
python -c "
import sys; sys.path.insert(0,'.')
from utilities.config_loader import ConfigLoader
from utilities.connection_manager import ConnectionManager
cfg = ConfigLoader.load()
for s in cfg.enabled_servers:
    cm = ConnectionManager(s)
    ok, msg = cm.test_connection()
    print(f'{s.name}: {\"OK\" if ok else \"FAIL\"} — {msg}')
"
```

### ODBC driver not found
```bash
python -c "import pyodbc; print(pyodbc.drivers())"
```
Install the correct ODBC driver for your SQL Server version.

### DBCC DBINFO permission error
Grant `VIEW DATABASE STATE` on each database or use a sysadmin account for monitoring.

### Index maintenance jobs not found
The framework matches jobs by name pattern. Ensure your jobs include one of:
`IndexOptimize`, `IndexRebuild`, `Index Maintenance`, `IndexDefrag`, `Reindex`, `DatabaseIntegrity`

---

## Project Information

- **Framework version**: 1.0.0
- **Python**: 3.10+
- **Dependencies**: pyodbc, pandas, Jinja2, PyYAML
- **Architecture**: Modular collectors, parallel execution, config-driven thresholds
- **No central database**: All data collected live from SQL Server system tables/DMVs
