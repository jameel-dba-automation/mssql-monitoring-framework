"""
queries/disk_queries.py
========================
T-SQL for disk space monitoring via sys.dm_os_volume_stats.
No xp_cmdshell, no PowerShell required. Needs VIEW SERVER STATE.

Fix notes:
  - Replaced SELECT DISTINCT with GROUP BY + MIN/MAX to deduplicate volumes
    correctly (DISTINCT on floats is unreliable).
"""

# =============================================================================
# VOLUME SPACE — all volumes used by this SQL instance, deduplicated
# =============================================================================

VOLUME_SPACE = """
SELECT
    vs.volume_mount_point,
    MIN(vs.total_bytes)                                     AS total_bytes,
    MIN(vs.available_bytes)                                 AS available_bytes,
    CAST(
        MIN(vs.available_bytes) * 100.0 / MIN(vs.total_bytes)
        AS DECIMAL(5,2)
    )                                                       AS free_pct,
    CAST(MIN(vs.total_bytes)     / 1073741824.0 AS DECIMAL(10,2)) AS total_gb,
    CAST(MIN(vs.available_bytes) / 1073741824.0 AS DECIMAL(10,2)) AS free_gb,
    CAST(
        (MIN(vs.total_bytes) - MIN(vs.available_bytes)) / 1073741824.0
        AS DECIMAL(10,2)
    )                                                       AS used_gb
FROM
    sys.master_files mf
    CROSS APPLY sys.dm_os_volume_stats(mf.database_id, mf.file_id) vs
GROUP BY
    vs.volume_mount_point
ORDER BY
    free_pct ASC;
"""


# =============================================================================
# DISK ALERT SUMMARY — management card counts
# {red_threshold} and {amber_threshold} replaced by Python at runtime
# =============================================================================

DISK_ALERT_SUMMARY = """
SELECT
    COUNT(*)                                        AS total_volumes,
    SUM(CASE WHEN free_pct < {red_threshold}   THEN 1 ELSE 0 END) AS critical_count,
    SUM(CASE WHEN free_pct >= {red_threshold}
              AND free_pct <  {amber_threshold} THEN 1 ELSE 0 END) AS warning_count,
    SUM(CASE WHEN free_pct >= {amber_threshold} THEN 1 ELSE 0 END) AS healthy_count
FROM (
    SELECT
        vs.volume_mount_point,
        CAST(
            MIN(vs.available_bytes) * 100.0 / MIN(vs.total_bytes)
            AS DECIMAL(5,2)
        ) AS free_pct
    FROM
        sys.master_files mf
        CROSS APPLY sys.dm_os_volume_stats(mf.database_id, mf.file_id) vs
    GROUP BY
        vs.volume_mount_point
) AS volumes;
"""
