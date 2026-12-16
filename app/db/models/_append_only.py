"""Append-only guard for the business history tables (plan 4.2).

``business_verification_events``, ``business_risk_rating_events`` and
``business_ledger_entries`` refuse UPDATE, DELETE and TRUNCATE for every role on
Postgres, the same way ``admin_audit_log`` does. The SQL lives here so the test
metadata (``create_all``) and the migration (which keeps its own frozen copy)
agree. SQLite has no trigger parity; the services only ever insert.
"""

from sqlalchemy import DDL, Table, event

APPEND_ONLY_FUNCTION = "business_append_only_block"

APPEND_ONLY_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {APPEND_ONLY_FUNCTION}() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = TG_TABLE_NAME || ' is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""


def append_only_trigger_sql(table: str) -> tuple[str, str]:
    """The row trigger and the TRUNCATE trigger for ``table``."""
    row = (
        f"CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {APPEND_ONLY_FUNCTION}();"
    )
    truncate = (
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {APPEND_ONLY_FUNCTION}();"
    )
    return row, truncate


# Every table guarded here, so test harnesses that reset the schema between
# tests (``tests/pg/conftest.py``) can lift the guard for their own TRUNCATE.
APPEND_ONLY_TABLES: list[str] = []


def make_append_only(table: Table) -> None:
    """Install the guard whenever ``table`` is created from metadata (Postgres)."""
    APPEND_ONLY_TABLES.append(table.name)
    for ddl in (APPEND_ONLY_FUNCTION_SQL, *append_only_trigger_sql(table.name)):
        event.listen(table, "after_create", DDL(ddl).execute_if(dialect="postgresql"))
