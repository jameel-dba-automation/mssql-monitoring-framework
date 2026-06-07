"""
queries/ag_queries.py
======================
T-SQL for Always On Availability Group monitoring.

Source DMVs:
  sys.availability_groups                 — AG names and IDs
  sys.availability_replicas               — Replica configuration
  sys.dm_hadr_availability_replica_states — Live replica health
  sys.dm_hadr_database_replica_states     — Per-DB replica state + queue sizes

Permissions: VIEW SERVER STATE

secondary_lag_seconds compatibility:
  - SQL Server 2019+ : column exists in sys.dm_hadr_database_replica_states
  - SQL Server 2016/2017 : column does NOT exist — lag estimated from
    redo_queue_size / redo_rate (KB / KB/sec = seconds).
  Both queries use a version-safe approach via a pre-check on SQL version,
  executed as two separate statements by the collector:
    1. AG_VERSION_CHECK  — returns major version number
    2. AG_REPLICA_STATUS_2019 or AG_REPLICA_STATUS_COMPAT depending on version
  The collector picks the correct query. AG_REPLICA_STATUS is the 2019+ variant
  and AG_REPLICA_STATUS_COMPAT is the 2016/2017 safe version.
"""

# =============================================================================
# VERSION CHECK — run first; collector picks correct replica query from result
# =============================================================================

AG_VERSION_CHECK = """
SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS INT) AS major_version;
"""

# =============================================================================
# AG REPLICA STATUS — SQL Server 2019+ (has secondary_lag_seconds)
# =============================================================================

AG_REPLICA_STATUS_2019 = """
SELECT
    ag.name                                         AS ag_name,
    ar.replica_server_name                          AS replica_name,
    ar.availability_mode_desc                       AS availability_mode,
    ar.failover_mode_desc                           AS failover_mode,
    ars.role_desc                                   AS replica_role,
    ars.operational_state_desc                      AS operational_state,
    ars.connected_state_desc                        AS connected_state,
    ars.synchronization_health_desc                 AS sync_health,
    ars.last_connect_error_description              AS last_error,
    SUM(drs.log_send_queue_size)                    AS send_queue_kb,
    SUM(drs.redo_queue_size)                        AS redo_queue_kb,
    CAST(SUM(drs.log_send_queue_size) / 1024.0 AS DECIMAL(10,2)) AS send_queue_mb,
    CAST(SUM(drs.redo_queue_size)     / 1024.0 AS DECIMAL(10,2)) AS redo_queue_mb,
    MAX(drs.secondary_lag_seconds)                  AS lag_seconds,
    CAST(MAX(drs.secondary_lag_seconds) / 60.0 AS DECIMAL(10,2)) AS lag_minutes,
    COUNT(drs.database_id)                          AS database_count,
    SUM(CASE WHEN drs.synchronization_state_desc = 'SYNCHRONIZED' THEN 1 ELSE 0 END) AS synced_db_count,
    SUM(CASE WHEN drs.synchronization_state_desc != 'SYNCHRONIZED' THEN 1 ELSE 0 END) AS not_synced_db_count
FROM
    sys.availability_groups ag
    JOIN sys.availability_replicas ar
         ON ar.group_id = ag.group_id
    JOIN sys.dm_hadr_availability_replica_states ars
         ON ars.replica_id = ar.replica_id
    LEFT JOIN sys.dm_hadr_database_replica_states drs
         ON drs.replica_id = ar.replica_id
        AND drs.is_local   = 0
GROUP BY
    ag.name, ar.replica_server_name, ar.availability_mode_desc,
    ar.failover_mode_desc, ars.role_desc, ars.operational_state_desc,
    ars.connected_state_desc, ars.synchronization_health_desc,
    ars.last_connect_error_description
ORDER BY ag.name, ars.role_desc, ar.replica_server_name;
"""

# =============================================================================
# AG REPLICA STATUS — SQL Server 2016/2017 compatible (no secondary_lag_seconds)
# Lag estimated: redo_queue_size_kb / NULLIF(redo_rate, 0) = seconds
# =============================================================================

AG_REPLICA_STATUS_COMPAT = """
SELECT
    ag.name                                         AS ag_name,
    ar.replica_server_name                          AS replica_name,
    ar.availability_mode_desc                       AS availability_mode,
    ar.failover_mode_desc                           AS failover_mode,
    ars.role_desc                                   AS replica_role,
    ars.operational_state_desc                      AS operational_state,
    ars.connected_state_desc                        AS connected_state,
    ars.synchronization_health_desc                 AS sync_health,
    ars.last_connect_error_description              AS last_error,
    SUM(drs.log_send_queue_size)                    AS send_queue_kb,
    SUM(drs.redo_queue_size)                        AS redo_queue_kb,
    CAST(SUM(drs.log_send_queue_size) / 1024.0 AS DECIMAL(10,2)) AS send_queue_mb,
    CAST(SUM(drs.redo_queue_size)     / 1024.0 AS DECIMAL(10,2)) AS redo_queue_mb,
    -- Estimated lag in seconds = redo_queue_kb / redo_rate_kb_per_sec
    -- SUM because we aggregate across DBs; AVG redo_rate as denominator
    CASE
        WHEN SUM(NULLIF(drs.redo_rate, 0)) > 0
        THEN CAST(
                SUM(drs.redo_queue_size) * 1.0
                / NULLIF(SUM(NULLIF(drs.redo_rate, 0)), 0)
             AS DECIMAL(10,2))
        ELSE NULL
    END                                             AS lag_seconds,
    CASE
        WHEN SUM(NULLIF(drs.redo_rate, 0)) > 0
        THEN CAST(
                SUM(drs.redo_queue_size) * 1.0
                / NULLIF(SUM(NULLIF(drs.redo_rate, 0)), 0)
                / 60.0
             AS DECIMAL(10,2))
        ELSE NULL
    END                                             AS lag_minutes,
    COUNT(drs.database_id)                          AS database_count,
    SUM(CASE WHEN drs.synchronization_state_desc = 'SYNCHRONIZED' THEN 1 ELSE 0 END) AS synced_db_count,
    SUM(CASE WHEN drs.synchronization_state_desc != 'SYNCHRONIZED' THEN 1 ELSE 0 END) AS not_synced_db_count
FROM
    sys.availability_groups ag
    JOIN sys.availability_replicas ar
         ON ar.group_id = ag.group_id
    JOIN sys.dm_hadr_availability_replica_states ars
         ON ars.replica_id = ar.replica_id
    LEFT JOIN sys.dm_hadr_database_replica_states drs
         ON drs.replica_id = ar.replica_id
        AND drs.is_local   = 0
GROUP BY
    ag.name, ar.replica_server_name, ar.availability_mode_desc,
    ar.failover_mode_desc, ars.role_desc, ars.operational_state_desc,
    ars.connected_state_desc, ars.synchronization_health_desc,
    ars.last_connect_error_description
ORDER BY ag.name, ars.role_desc, ar.replica_server_name;
"""

# Alias used by collector — always points to compat version as the safe default.
# Collector will upgrade to 2019 version after checking version.
AG_REPLICA_STATUS = AG_REPLICA_STATUS_COMPAT


# =============================================================================
# AG DATABASE DETAIL — SQL Server 2019+ (secondary_lag_seconds available)
# =============================================================================

AG_DATABASE_DETAIL_2019 = """
SELECT
    ag.name                                         AS ag_name,
    ar.replica_server_name                          AS replica_name,
    DB_NAME(drs.database_id)                        AS database_name,
    drs.synchronization_state_desc                  AS sync_state,
    drs.synchronization_health_desc                 AS sync_health,
    drs.is_suspended,
    drs.suspend_reason_desc,
    drs.log_send_queue_size                         AS send_queue_kb,
    drs.redo_queue_size                             AS redo_queue_kb,
    drs.log_send_rate,
    drs.redo_rate,
    drs.secondary_lag_seconds                       AS lag_seconds,
    CAST(drs.secondary_lag_seconds / 60.0 AS DECIMAL(10,2)) AS lag_minutes,
    drs.last_received_time,
    drs.last_redone_time
FROM
    sys.availability_groups ag
    JOIN sys.availability_replicas ar
         ON ar.group_id = ag.group_id
    JOIN sys.dm_hadr_database_replica_states drs
         ON drs.replica_id = ar.replica_id
WHERE
    drs.is_local = 0
ORDER BY ag.name, ar.replica_server_name, DB_NAME(drs.database_id);
"""

# =============================================================================
# AG DATABASE DETAIL — SQL Server 2016/2017 compatible
# =============================================================================

AG_DATABASE_DETAIL_COMPAT = """
SELECT
    ag.name                                         AS ag_name,
    ar.replica_server_name                          AS replica_name,
    DB_NAME(drs.database_id)                        AS database_name,
    drs.synchronization_state_desc                  AS sync_state,
    drs.synchronization_health_desc                 AS sync_health,
    drs.is_suspended,
    drs.suspend_reason_desc,
    drs.log_send_queue_size                         AS send_queue_kb,
    drs.redo_queue_size                             AS redo_queue_kb,
    drs.log_send_rate,
    drs.redo_rate,
    -- Estimated lag: redo_queue_kb / redo_rate_kb_per_sec
    CASE
        WHEN NULLIF(drs.redo_rate, 0) IS NOT NULL
        THEN CAST(drs.redo_queue_size * 1.0 / NULLIF(drs.redo_rate, 0) AS DECIMAL(10,2))
        ELSE NULL
    END                                             AS lag_seconds,
    CASE
        WHEN NULLIF(drs.redo_rate, 0) IS NOT NULL
        THEN CAST(drs.redo_queue_size * 1.0 / NULLIF(drs.redo_rate, 0) / 60.0 AS DECIMAL(10,2))
        ELSE NULL
    END                                             AS lag_minutes,
    drs.last_received_time,
    drs.last_redone_time
FROM
    sys.availability_groups ag
    JOIN sys.availability_replicas ar
         ON ar.group_id = ag.group_id
    JOIN sys.dm_hadr_database_replica_states drs
         ON drs.replica_id = ar.replica_id
WHERE
    drs.is_local = 0
ORDER BY ag.name, ar.replica_server_name, DB_NAME(drs.database_id);
"""

AG_DATABASE_DETAIL = AG_DATABASE_DETAIL_COMPAT


# =============================================================================
# AG SUMMARY — For management dashboard card
# =============================================================================

AG_SUMMARY = """
SELECT
    COUNT(DISTINCT ag.name)                         AS total_ags,
    SUM(
        CASE WHEN ars.synchronization_health_desc = 'HEALTHY' THEN 1 ELSE 0 END
    )                                               AS healthy_replica_count,
    SUM(
        CASE WHEN ars.synchronization_health_desc != 'HEALTHY' THEN 1 ELSE 0 END
    )                                               AS unhealthy_replica_count
FROM
    sys.availability_groups ag
    JOIN sys.availability_replicas ar
         ON ar.group_id = ag.group_id
    JOIN sys.dm_hadr_availability_replica_states ars
         ON ars.replica_id = ar.replica_id;
"""
