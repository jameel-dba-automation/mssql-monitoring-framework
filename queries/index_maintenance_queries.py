"""
queries/index_maintenance_queries.py
=====================================
T-SQL for index maintenance job monitoring.

Matches jobs by name pattern covering Ola Hallengren, native plans, and
common custom naming conventions.

Fix notes:
  - run_duration arithmetic rewritten using explicit modulo to avoid
    integer-division order bugs. SQL Server stores HHMMSS as a single
    integer, e.g. 13045 = 1h 30m 45s.
  - Duration formula: H = run_duration / 10000
                      M = (run_duration % 10000) / 100
                      S = run_duration % 100
                      total_seconds = H*3600 + M*60 + S
"""

INDEX_JOB_STATUS = """
SELECT
    j.job_id,
    j.name                                              AS job_name,
    j.enabled                                           AS job_enabled,
    h.run_date,
    h.run_time,
    h.run_status                                        AS last_run_outcome,
    -- Convert msdb YYYYMMDD integer to a readable datetime string
    CONVERT(
        DATETIME,
        STUFF(STUFF(CAST(h.run_date AS CHAR(8)), 7, 0, '-'), 5, 0, '-')
        + ' '
        + STUFF(STUFF(RIGHT('000000' + CAST(h.run_time AS VARCHAR(6)), 6), 5, 0, ':'), 3, 0, ':'),
        120
    )                                                   AS last_run_datetime,
    -- Duration: HHMMSS integer → total minutes (fixed arithmetic)
    CAST(
        (
            (h.run_duration / 10000) * 3600
          + ((h.run_duration % 10000) / 100) * 60
          + (h.run_duration % 100)
        ) / 60.0
        AS DECIMAL(10,2)
    )                                                   AS duration_minutes,
    h.message                                           AS outcome_message,
    CASE h.run_status
        WHEN 0 THEN 'Failed'
        WHEN 1 THEN 'Succeeded'
        WHEN 2 THEN 'Retry'
        WHEN 3 THEN 'Cancelled'
        WHEN 4 THEN 'In Progress'
        ELSE        'Unknown'
    END                                                 AS outcome_label
FROM
    msdb.dbo.sysjobs j
    OUTER APPLY (
        SELECT TOP 1
            jh.run_date,
            jh.run_time,
            jh.run_duration,
            jh.run_status,
            jh.message
        FROM msdb.dbo.sysjobhistory jh
        WHERE jh.job_id  = j.job_id
          AND jh.step_id = 0
        ORDER BY jh.run_date DESC, jh.run_time DESC
    ) h
WHERE
    j.enabled = 1
    AND (
        j.name LIKE '%IndexOptimize%'
        OR j.name LIKE '%Index Optim%'
        OR j.name LIKE '%Index_Optim%'
        OR j.name LIKE '%IndexRebuild%'
        OR j.name LIKE '%Index Rebuild%'
        OR j.name LIKE '%Index_Rebuild%'
        OR j.name LIKE '%IndexDefrag%'
        OR j.name LIKE '%Index Defrag%'
        OR j.name LIKE '%Index Maintenance%'
        OR j.name LIKE '%Index_Maintenance%'
        OR j.name LIKE '%Maintenance - Index%'
        OR j.name LIKE '%Reindex%'
        OR j.name LIKE '%ReOrganize%'
        OR j.name LIKE '%DatabaseIntegrity%'
    )
ORDER BY h.run_date DESC, h.run_time DESC;
"""


INDEX_JOB_SUMMARY = """
SELECT
    COUNT(*)                                            AS total_index_jobs,
    SUM(CASE WHEN h.run_status = 1 THEN 1 ELSE 0 END)  AS succeeded_count,
    SUM(CASE WHEN h.run_status = 0 THEN 1 ELSE 0 END)  AS failed_count,
    SUM(CASE WHEN h.run_status IN (2,3) THEN 1 ELSE 0 END) AS warning_count,
    SUM(CASE WHEN h.run_status IS NULL  THEN 1 ELSE 0 END) AS never_run_count
FROM
    msdb.dbo.sysjobs j
    OUTER APPLY (
        SELECT TOP 1 jh.run_status
        FROM msdb.dbo.sysjobhistory jh
        WHERE jh.job_id  = j.job_id
          AND jh.step_id = 0
        ORDER BY jh.run_date DESC, jh.run_time DESC
    ) h
WHERE
    j.enabled = 1
    AND (
        j.name LIKE '%IndexOptimize%'
        OR j.name LIKE '%Index Optim%'
        OR j.name LIKE '%Index_Optim%'
        OR j.name LIKE '%IndexRebuild%'
        OR j.name LIKE '%Index Rebuild%'
        OR j.name LIKE '%Index_Rebuild%'
        OR j.name LIKE '%IndexDefrag%'
        OR j.name LIKE '%Index Defrag%'
        OR j.name LIKE '%Index Maintenance%'
        OR j.name LIKE '%Index_Maintenance%'
        OR j.name LIKE '%Maintenance - Index%'
        OR j.name LIKE '%Reindex%'
        OR j.name LIKE '%ReOrganize%'
        OR j.name LIKE '%DatabaseIntegrity%'
    );
"""
