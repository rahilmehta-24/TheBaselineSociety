"""Runtime schema synchronization helper for SQLite/PostgreSQL local boot."""

import logging
from sqlalchemy import inspect, text


def sync_missing_columns(db_instance) -> None:
    """Inspect ORM metadata and add any missing columns safely."""
    inspector = inspect(db_instance.engine)
    db_tables = set(inspector.get_table_names())

    for table_name, table in db_instance.metadata.tables.items():
        if table_name not in db_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
        for col in table.columns:
            if col.name in existing_cols:
                continue
            try:
                col_type_sql = col.type.compile(db_instance.engine.dialect)
                default_sql = _build_default_sql(col)
                sql = f"ALTER TABLE {table_name} ADD COLUMN {col.name} {col_type_sql}{default_sql}"
                with db_instance.engine.begin() as conn:
                    conn.execute(text(sql))
                logging.info(f"[Auto-Migrate] Added missing column {table_name}.{col.name}")
            except Exception as col_err:
                logging.warning(f"Could not auto-add column {table_name}.{col.name}: {col_err}")


def _build_default_sql(col) -> str:
    if col.server_default is not None:
        arg = col.server_default.arg
        default_text = arg.text if hasattr(arg, "text") else str(arg)
        return f" DEFAULT {default_text}"
    if col.default is not None and hasattr(col.default, "arg") and not callable(col.default.arg):
        val = col.default.arg
        if isinstance(val, bool):
            return f" DEFAULT {'TRUE' if val else 'FALSE'}"
        if isinstance(val, (int, float)):
            return f" DEFAULT {val}"
        if isinstance(val, str):
            escaped = val.replace("'", "''")
            return f" DEFAULT '{escaped}'"
    return ""
