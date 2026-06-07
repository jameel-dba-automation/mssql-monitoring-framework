"""
queries/log_shipping_queries.py
================================
T-SQL for log shipping lag monitoring.

Source tables (all in msdb):
  log_shipping_primary_databases    — primary DB registration
  log_shipping_monitor_primary      — primary backup timing
  log_shipping_monitor_secondary    — secondary copy/restore timing
  log_shipping_secondary_databases  — secondary DB registration

T-SQL UNION ORDER BY rule:
  When using UNION ALL the ORDER BY clause cannot reference column aliases
  by name inside expressions (e.g. CASE WHEN lag_minutes IS NULL...).
  SQL Server error 207: "Invalid column name 'lag_minutes'".
  Fix: wrap the UNION ALL in a derived table and ORDER BY the outer SELECT.
"""

# =============================================================================
# ALL_LOG_SHIP_STATUS — collector uses this on every server type
# UNION covers both primary-side and secondary-side rows.
# Outer wrapper handles ORDER BY safely after the UNION is resolved.
# =============================================================================

ALL_LOG_SHIP_STATUS = """
SELECT
    role,
    database_name,
    primary_server,
    secondary_server,
    secondary_database,
    last_backup_date,
    last_restored_date,
    lag_minutes
FROM (
    -- ── Primary side ──────────────────────────────────────────────────────────
    SELECT
        'PRIMARY'                                   AS role,
        lsp.primary_database                        AS database_name,
        lsm_p.primary_server                       AS primary_server,
        ISNULL(lsm_s.secondary_server,  '')        AS secondary_server,
        ISNULL(lsm_s.secondary_database,'')        AS secondary_database,
        lsm_p.last_backup_date                     AS last_backup_date,
        lsm_s.last_restored_date                   AS last_restored_date,
        DATEDIFF(
            MINUTE,
            lsm_s.last_restored_date,
            lsm_p.last_backup_date
        )                                          AS lag_minutes
    FROM
        msdb.dbo.log_shipping_primary_databases lsp
        JOIN msdb.dbo.log_shipping_monitor_primary lsm_p
             ON lsm_p.primary_id = lsp.primary_id
        LEFT JOIN msdb.dbo.log_shipping_monitor_secondary lsm_s
             ON  lsm_s.primary_server   = lsm_p.primary_server
             AND lsm_s.primary_database = lsp.primary_database

    UNION ALL

    -- ── Secondary side ────────────────────────────────────────────────────────
    SELECT
        'SECONDARY'                                AS role,
        lss.secondary_database                     AS database_name,
        lsm_s.primary_server                      AS primary_server,
        CAST(@@SERVERNAME AS NVARCHAR(128))        AS secondary_server,
        lss.secondary_database                     AS secondary_database,
        lsm_s.last_copied_date                    AS last_backup_date,
        lsm_s.last_restored_date                  AS last_restored_date,
        DATEDIFF(
            MINUTE,
            lsm_s.last_restored_date,
            GETDATE()
        )                                         AS lag_minutes
    FROM
        msdb.dbo.log_shipping_secondary_databases lss
        JOIN msdb.dbo.log_shipping_monitor_secondary lsm_s
             ON lsm_s.secondary_database = lss.secondary_database
) AS combined
ORDER BY
    CASE WHEN lag_minutes IS NULL THEN 1 ELSE 0 END DESC,
    lag_minutes DESC,
    database_name;
"""


# =============================================================================
# PRIMARY_LOG_SHIP_STATUS — standalone primary-only query (not used by
# default collector but available for targeted use)
# =============================================================================

PRIMARY_LOG_SHIP_STATUS = """
SELECT
    lsp.primary_database                            AS primary_database,
    lsm_p.primary_server                           AS primary_server,
    ISNULL(lsm_s.secondary_server,  '')            AS secondary_server,
    ISNULL(lsm_s.secondary_database,'')            AS secondary_database,
    lsm_p.last_backup_date                         AS last_backup_date,
    lsm_s.last_copied_date                         AS last_copied_date,
    lsm_s.last_restored_date                       AS last_restored_date,
    DATEDIFF(
        MINUTE,
        lsm_s.last_restored_date,
        lsm_p.last_backup_date
    )                                              AS lag_minutes
FROM
    msdb.dbo.log_shipping_primary_databases lsp
    JOIN msdb.dbo.log_shipping_monitor_primary lsm_p
         ON lsm_p.primary_id = lsp.primary_id
    LEFT JOIN msdb.dbo.log_shipping_monitor_secondary lsm_s
         ON  lsm_s.primary_server   = lsm_p.primary_server
         AND lsm_s.primary_database = lsp.primary_database
ORDER BY
    CASE WHEN lsm_s.last_restored_date IS NULL THEN 1 ELSE 0 END DESC,
    DATEDIFF(MINUTE, lsm_s.last_restored_date, lsm_p.last_backup_date) DESC,
    lsp.primary_database;
"""


# =============================================================================
# SECONDARY_LOG_SHIP_STATUS — standalone secondary-only query
# =============================================================================

SECONDARY_LOG_SHIP_STATUS = """
SELECT
    lss.secondary_database                         AS secondary_database,
    lsm_s.primary_server                          AS primary_server,
    lsm_s.primary_database                        AS primary_database,
    lsm_s.last_copied_date                        AS last_copied_date,
    lsm_s.last_restored_date                      AS last_restored_date,
    DATEDIFF(MINUTE, lsm_s.last_restored_date, GETDATE()) AS minutes_since_restore
FROM
    msdb.dbo.log_shipping_secondary_databases lss
    JOIN msdb.dbo.log_shipping_monitor_secondary lsm_s
         ON lsm_s.secondary_database = lss.secondary_database
ORDER BY
    CASE WHEN lsm_s.last_restored_date IS NULL THEN 1 ELSE 0 END DESC,
    DATEDIFF(MINUTE, lsm_s.last_restored_date, GETDATE()) DESC,
    lss.secondary_database;
"""
