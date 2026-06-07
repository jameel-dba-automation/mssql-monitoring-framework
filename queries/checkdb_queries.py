"""
queries/checkdb_queries.py
===========================
T-SQL for DBCC CHECKDB monitoring via DBCC DBINFO().

IMPORTANT — multi-statement execution:
  CHECKDB_CREATE_TEMP_DROP and CHECKDB_CREATE_TEMP_CREATE are intentionally
  TWO separate strings. pyodbc cursor.execute() processes one T-SQL batch at
  a time. The collector calls them sequentially on the same cursor.

  DO NOT combine them into one string — the IF...DROP / CREATE pattern as a
  single batch requires SET NOCOUNT ON and can behave unexpectedly with
  pyodbc result sets. Keep them split.
"""

# =============================================================================
# Step 1a — Drop temp table if it already exists
# =============================================================================
CHECKDB_DROP_TEMP = """
IF OBJECT_ID('tempdb..#dbcc_results') IS NOT NULL
    DROP TABLE #dbcc_results;
"""

# =============================================================================
# Step 1b — Create temp table for DBCC DBINFO capture
# =============================================================================
CHECKDB_CREATE_TEMP = """
CREATE TABLE #dbcc_results (
    ParentObject    VARCHAR(255),
    Object          VARCHAR(255),
    Field           VARCHAR(255),
    Value           VARCHAR(255)
);
"""

# =============================================================================
# Step 2 — Capture DBCC DBINFO for ONE database
# {db_name} replaced with sanitised (]-escaped) database name by collector
# =============================================================================
CHECKDB_CAPTURE_ONE_DB = """
INSERT INTO #dbcc_results
EXEC ('DBCC DBINFO ([{db_name}]) WITH TABLERESULTS, NO_INFOMSGS');
"""

# =============================================================================
# Step 3 — Read dbi_dbccLastKnownGood from temp table
# =============================================================================
CHECKDB_READ_RESULTS = """
SELECT Value AS field_value
FROM   #dbcc_results
WHERE  Field = 'dbi_dbccLastKnownGood';
"""

# =============================================================================
# Step 4 — Cleanup
# =============================================================================
CHECKDB_CLEANUP = """
IF OBJECT_ID('tempdb..#dbcc_results') IS NOT NULL
    DROP TABLE #dbcc_results;
"""

# =============================================================================
# Database list — all ONLINE non-snapshot databases
# =============================================================================
CHECKDB_DATABASE_LIST = """
SELECT
    d.name              AS database_name,
    d.state_desc        AS db_state,
    d.recovery_model_desc AS recovery_model
FROM
    sys.databases d
WHERE
    d.name NOT IN ('tempdb')
    AND d.state_desc = 'ONLINE'
    AND d.source_database_id IS NULL
ORDER BY
    d.name;
"""
