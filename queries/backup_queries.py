"""
queries/backup_queries.py
==========================
T-SQL queries for full backup monitoring.

Scope: Full (type='D') backups only. No differential, no log.

Fix notes:
  - ORDER BY uses a subquery alias trick to avoid aggregate in ORDER BY
  - NULLS LAST replaced with CASE sort (T-SQL has no NULLS LAST syntax)
"""

# =============================================================================
# FULL BACKUP STATUS — ALL DATABASES ON THIS INSTANCE
# =============================================================================

FULL_BACKUP_STATUS = """
SELECT
    database_name,
    db_state,
    recovery_model,
    last_full_backup,
    backup_age_hours,
    CASE
        WHEN last_full_backup IS NULL                          THEN 'NEVER'
        WHEN backup_age_hours <= {max_age_hours}              THEN 'OK'
        ELSE 'OVERDUE'
    END AS backup_status
FROM (
    SELECT
        d.name                                      AS database_name,
        d.state_desc                                AS db_state,
        d.recovery_model_desc                       AS recovery_model,
        MAX(b.backup_finish_date)                   AS last_full_backup,
        DATEDIFF(HOUR, MAX(b.backup_finish_date), GETDATE()) AS backup_age_hours
    FROM
        sys.databases d
        LEFT JOIN msdb.dbo.backupset b
               ON b.database_name = d.name
              AND b.type = 'D'
    WHERE
        d.name <> 'tempdb'
        AND d.state_desc NOT IN (
            'RESTORING','OFFLINE','EMERGENCY','SUSPECT','RECOVERING'
        )
        AND d.source_database_id IS NULL
    GROUP BY
        d.name,
        d.state_desc,
        d.recovery_model_desc
) AS base_data
ORDER BY
    CASE WHEN last_full_backup IS NULL THEN 1 ELSE 0 END DESC,
    backup_age_hours DESC,
    database_name;
"""


# =============================================================================
# BACKUP SUMMARY — server-level compliance counts
# =============================================================================

BACKUP_SUMMARY = """
SELECT
    COUNT(*)                                        AS total_databases,
    SUM(
        CASE
            WHEN b.last_full_backup IS NOT NULL
             AND DATEDIFF(HOUR, b.last_full_backup, GETDATE()) <= {max_age_hours}
            THEN 1 ELSE 0
        END
    )                                               AS compliant_count,
    SUM(
        CASE
            WHEN b.last_full_backup IS NULL
              OR DATEDIFF(HOUR, b.last_full_backup, GETDATE()) > {max_age_hours}
            THEN 1 ELSE 0
        END
    )                                               AS non_compliant_count
FROM
    sys.databases d
    LEFT JOIN (
        SELECT
            database_name,
            MAX(backup_finish_date) AS last_full_backup
        FROM msdb.dbo.backupset
        WHERE type = 'D'
        GROUP BY database_name
    ) b ON b.database_name = d.name
WHERE
    d.name <> 'tempdb'
    AND d.state_desc NOT IN (
        'RESTORING','OFFLINE','EMERGENCY','SUSPECT','RECOVERING'
    )
    AND d.source_database_id IS NULL;
"""
