"""
SQL Relational Target Writer (PostgreSQL, MySQL, SQLite, MariaDB) with Bulk Insert and Per-Row Fallback.
"""

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Tuple
from sqlalchemy import text

from ..db import _get_engine, _quote_identifier
from .base import BaseTargetWriter, TargetWriterRegistry
from .sanitizer import sanitize_rows_for_target

logger = logging.getLogger("docker-agent-execution")


@TargetWriterRegistry.register(["postgresql", "postgres", "mysql", "mariadb", "sqlite"])
class SQLTargetWriter(BaseTargetWriter):
    """Bulk-inserts transformed rows into PostgreSQL, MySQL, and SQLite target databases."""

    def write_rows(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        rows: List[Dict[str, Any]],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        from . import target_writer
        _get_engine = target_writer._get_engine
        _quote_identifier = target_writer._quote_identifier

        rows = sanitize_rows_for_target(rows, engine_type)
        if not rows:
            return 0, 0, 0

        engine_type_clean = (engine_type or "").lower().strip()
        engine = _get_engine(db_url)

        # 1. Fast connectivity check: distinguish "target DB unreachable" from per-row error
        try:
            with engine.connect() as _test_conn:
                pass
        except Exception as conn_exc:
            logger.error(f"Cannot connect to target database for table '{table_name}': {conn_exc}")
            raise RuntimeError(
                f"Target database connection failed for table '{table_name}': {conn_exc}. "
                f"Verify the target DB URL, credentials, and network reachability."
            ) from conn_exc

        columns = list(rows[0].keys())

        # Sanitize literal timestamp function strings to valid ISO datetime strings
        now_iso = datetime.now(timezone.utc).isoformat()
        for r in rows:
            for k, v in r.items():
                if isinstance(v, str) and v.strip().upper() in ("CURRENT_TIMESTAMP", "NOW()", "NOW", "CURRENT_TIMESTAMP()"):
                    r[k] = now_iso

        quoted_table = _quote_identifier(table_name, engine_type_clean)

        # 2. Auto-align missing target columns
        for col in columns:
            q_col = _quote_identifier(col, engine_type_clean)
            try:
                if "postgres" in engine_type_clean:
                    with engine.begin() as col_conn:
                        col_conn.execute(text(f"ALTER TABLE {quoted_table} ADD COLUMN IF NOT EXISTS {q_col} TEXT;"))
                elif "mysql" in engine_type_clean:
                    with engine.begin() as col_conn:
                        col_conn.execute(text(f"ALTER TABLE {quoted_table} ADD COLUMN {q_col} TEXT;"))
            except Exception:
                pass

            if "_source_origin" not in columns:
                try:
                    if "postgres" in engine_type_clean:
                        with engine.begin() as col_conn:
                            col_conn.execute(text(f"ALTER TABLE {quoted_table} ALTER COLUMN _source_origin DROP NOT NULL;"))
                            col_conn.execute(text(f"ALTER TABLE {quoted_table} ALTER COLUMN _source_origin SET DEFAULT 'unknown';"))
                except Exception:
                    pass

        quoted_cols = [_quote_identifier(c, engine_type_clean) for c in columns]
        col_names = ", ".join(quoted_cols)
        placeholders = ", ".join([f":{c}" for c in columns])

        if "mysql" in engine_type_clean:
            insert_sql = f"INSERT IGNORE INTO {quoted_table} ({col_names}) VALUES ({placeholders});"
        elif "sqlite" in engine_type_clean:
            insert_sql = f"INSERT OR IGNORE INTO {quoted_table} ({col_names}) VALUES ({placeholders});"
        else:
            insert_sql = f"INSERT INTO {quoted_table} ({col_names}) VALUES ({placeholders}) ON CONFLICT DO NOTHING;"

        successful_rows = 0
        failed_rows = 0
        skipped_rows = 0

        # 3. Batch bulk insert attempt
        try:
            with engine.begin() as conn:
                if "postgres" in engine_type_clean:
                    try:
                        conn.execute(text("SET session_replication_role = 'replica';"))
                    except Exception:
                        pass
                try:
                    # SQLite has a 999 parameter limit in legacy/standard builds
                    sqlite_batch_size = max(1, min(1000, 900 // max(1, len(columns)))) if "sqlite" in engine_type_clean else len(rows)
                    for i in range(0, len(rows), sqlite_batch_size):
                        batch = rows[i : i + sqlite_batch_size]
                        result = conn.execute(text(insert_sql), batch)
                        raw_rowcount = getattr(result, "rowcount", -1)
                        if raw_rowcount >= 0:
                            successful_rows += raw_rowcount
                            skipped_rows += max(0, len(batch) - raw_rowcount)
                        else:
                            successful_rows += len(batch)
                finally:
                    if "postgres" in engine_type_clean:
                        try:
                            conn.execute(text("SET session_replication_role = 'origin';"))
                        except Exception:
                            pass

            logger.info(
                f"Bulk-inserted {successful_rows} rows into target table '{table_name}' "
                f"(Skipped due to conflict: {skipped_rows})."
            )
            return successful_rows, 0, skipped_rows

        except Exception as exc:
            logger.warning(f"Batch bulk insert notice for table '{table_name}': {exc}. Retrying per-row insertion...")
            # Fallback to per-row insertion with sample error capping and dynamic abort threshold
            MAX_SAMPLE_ERRORS = 100
            abort_threshold = float(abort_threshold_percent if abort_threshold_percent is not None else 0.50)
            threshold_sample_size = min(1000, max(5, len(rows) // 2))

            last_sample_error = None
            successful_rows = 0
            failed_rows = 0
            skipped_rows = 0

            for idx, row in enumerate(rows):
                try:
                    with engine.begin() as conn:
                        if "postgres" in engine_type_clean:
                            try:
                                conn.execute(text("SET session_replication_role = 'replica';"))
                            except Exception:
                                pass
                        try:
                            res_row = conn.execute(text(insert_sql), [row])
                            r_cnt = getattr(res_row, "rowcount", -1)
                            if r_cnt == 0:
                                skipped_rows += 1
                            else:
                                successful_rows += 1
                        finally:
                            if "postgres" in engine_type_clean:
                                try:
                                    conn.execute(text("SET session_replication_role = 'origin';"))
                                except Exception:
                                    pass
                except Exception as row_exc:
                    failed_rows += 1
                    last_sample_error = str(row_exc)
                    if failed_rows <= MAX_SAMPLE_ERRORS:
                        logger.warning(f"Row insertion notice in table '{table_name}' (Row #{idx}): {row_exc}")

                    if (idx + 1) >= threshold_sample_size and (failed_rows / (idx + 1)) > abort_threshold:
                        err_detail = f" Cause: {last_sample_error}" if last_sample_error else ""
                        raise RuntimeError(
                            f"Migration aborted for table '{table_name}': Error rate exceeded {abort_threshold*100:.1f}% "
                            f"({failed_rows}/{idx+1} rows failed).{err_detail}"
                        )

            return successful_rows, failed_rows, skipped_rows


@TargetWriterRegistry.register(["mssql", "sqlserver"])
class MSSQLTargetWriter(BaseTargetWriter):
    """Bulk-inserts transformed rows into Microsoft SQL Server / Azure SQL target databases."""

    def write_rows(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        rows: List[Dict[str, Any]],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        rows = sanitize_rows_for_target(rows, "mssql")
        if not rows:
            return 0, 0, 0

        engine = _get_engine(db_url)

        # 1. Fast connectivity check
        try:
            with engine.connect() as _test_conn:
                pass
        except Exception as conn_exc:
            logger.error(f"Cannot connect to MSSQL target database for table '{table_name}': {conn_exc}")
            raise RuntimeError(
                f"MSSQL target database connection failed for table '{table_name}': {conn_exc}. "
                f"Verify the target DB URL, credentials, and network reachability."
            ) from conn_exc

        columns = list(rows[0].keys())

        # Handle schema-qualified tables like "dbo.users"
        parts = table_name.split(".")
        quoted_table = ".".join(_quote_identifier(p, "mssql") for p in parts)

        # 2. Auto-align missing target columns
        for col in columns:
            q_col = _quote_identifier(col, "mssql")
            try:
                with engine.begin() as col_conn:
                    col_conn.execute(text(f"ALTER TABLE {quoted_table} ADD {q_col} NVARCHAR(MAX) NULL;"))
            except Exception:
                pass

        quoted_cols = [_quote_identifier(c, "mssql") for c in columns]
        col_names = ", ".join(quoted_cols)
        placeholders = ", ".join([f":{c}" for c in columns])
        insert_sql = f"INSERT INTO {quoted_table} ({col_names}) VALUES ({placeholders});"

        # Check if table has an IDENTITY column
        has_identity = False
        try:
            with engine.connect() as chk_conn:
                t_pure = parts[-1].replace("[", "").replace("]", "")
                id_res = chk_conn.execute(text("SELECT OBJECTPROPERTY(OBJECT_ID(:t), 'TableHasIdentity')"), {"t": t_pure})
                has_identity = bool(id_res.scalar() == 1)
        except Exception:
            has_identity = False

        successful_rows = 0
        failed_rows = 0
        skipped_rows = 0

        # 3. Batch bulk insert attempt with 2100 parameter safety chunking
        batch_size = max(1, min(1000, 2000 // max(1, len(columns))))
        try:
            with engine.begin() as conn:
                if has_identity:
                    conn.execute(text(f"SET IDENTITY_INSERT {quoted_table} ON;"))
                try:
                    for i in range(0, len(rows), batch_size):
                        batch = rows[i : i + batch_size]
                        result = conn.execute(text(insert_sql), batch)
                        raw_rowcount = getattr(result, "rowcount", -1)
                        if raw_rowcount >= 0:
                            successful_rows += raw_rowcount
                        else:
                            successful_rows += len(batch)
                finally:
                    if has_identity:
                        try:
                            conn.execute(text(f"SET IDENTITY_INSERT {quoted_table} OFF;"))
                        except Exception:
                            pass

            logger.info(f"Bulk-inserted {successful_rows} rows into MSSQL target table '{table_name}'.")
            return successful_rows, 0, 0

        except Exception as exc:
            logger.warning(f"MSSQL batch bulk insert notice for table '{table_name}': {exc}. Retrying per-row insertion...")
            MAX_SAMPLE_ERRORS = 100
            abort_threshold = float(abort_threshold_percent if abort_threshold_percent is not None else 0.50)
            threshold_sample_size = min(1000, max(5, len(rows) // 2))

            last_sample_error = None
            successful_rows = 0
            failed_rows = 0
            skipped_rows = 0

            for idx, row in enumerate(rows):
                try:
                    with engine.begin() as conn:
                        if has_identity:
                            try:
                                conn.execute(text(f"SET IDENTITY_INSERT {quoted_table} ON;"))
                            except Exception:
                                pass
                        try:
                            conn.execute(text(insert_sql), [row])
                            successful_rows += 1
                        finally:
                            if has_identity:
                                try:
                                    conn.execute(text(f"SET IDENTITY_INSERT {quoted_table} OFF;"))
                                except Exception:
                                    pass
                except Exception as row_exc:
                    exc_msg = str(row_exc).lower()
                    # MSSQL error 2627: Violation of PRIMARY KEY / UNIQUE KEY constraint
                    # MSSQL error 2601: Cannot insert duplicate key row in object with unique index
                    if "2627" in exc_msg or "2601" in exc_msg or "violation of primary key constraint" in exc_msg or "duplicate key" in exc_msg:
                        skipped_rows += 1
                    else:
                        failed_rows += 1
                        last_sample_error = str(row_exc)
                        if failed_rows <= MAX_SAMPLE_ERRORS:
                            logger.warning(f"MSSQL row insertion notice in table '{table_name}' (Row #{idx}): {row_exc}")

                    if (idx + 1) >= threshold_sample_size and (failed_rows / (idx + 1)) > abort_threshold:
                        err_detail = f" Cause: {last_sample_error}" if last_sample_error else ""
                        raise RuntimeError(
                            f"Migration aborted for MSSQL table '{table_name}': Error rate exceeded {abort_threshold*100:.1f}% "
                            f"({failed_rows}/{idx+1} rows failed).{err_detail}"
                        )

            return successful_rows, failed_rows, skipped_rows


@TargetWriterRegistry.register(["oracle", "oracledb"])
class OracleTargetWriter(BaseTargetWriter):
    """Bulk-inserts transformed rows into Oracle Database (12c through 23ai) target databases."""

    def write_rows(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        rows: List[Dict[str, Any]],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        rows = sanitize_rows_for_target(rows, "oracle")
        if not rows:
            return 0, 0, 0

        engine = _get_engine(db_url)

        # 1. Fast connectivity check
        try:
            with engine.connect() as _test_conn:
                pass
        except Exception as conn_exc:
            logger.error(f"Cannot connect to Oracle target database for table '{table_name}': {conn_exc}")
            raise RuntimeError(
                f"Oracle target database connection failed for table '{table_name}': {conn_exc}. "
                f"Verify the target DB URL, credentials, and network reachability."
            ) from conn_exc

        columns = list(rows[0].keys())

        # Handle schema-qualified tables like "HR.EMPLOYEES"
        parts = table_name.split(".")
        quoted_table = ".".join(_quote_identifier(p, "oracle") for p in parts)

        # 2. Auto-align missing target columns
        for col in columns:
            q_col = _quote_identifier(col, "oracle")
            try:
                with engine.begin() as col_conn:
                    col_conn.execute(text(f"ALTER TABLE {quoted_table} ADD ({q_col} CLOB NULL)"))
            except Exception:
                pass

        quoted_cols = [_quote_identifier(c, "oracle") for c in columns]
        col_names = ", ".join(quoted_cols)
        placeholders = ", ".join([f":{c}" for c in columns])
        insert_sql = f"INSERT INTO {quoted_table} ({col_names}) VALUES ({placeholders})"

        successful_rows = 0
        failed_rows = 0
        skipped_rows = 0

        # 3. Batch bulk insert attempt
        try:
            with engine.begin() as conn:
                result = conn.execute(text(insert_sql), rows)
                raw_rowcount = getattr(result, "rowcount", -1)
                if raw_rowcount >= 0:
                    successful_rows = raw_rowcount
                else:
                    successful_rows = len(rows)

            logger.info(f"Bulk-inserted {successful_rows} rows into Oracle target table '{table_name}'.")
            return successful_rows, 0, 0

        except Exception as exc:
            logger.warning(f"Oracle batch bulk insert notice for table '{table_name}': {exc}. Retrying per-row insertion...")
            MAX_SAMPLE_ERRORS = 100
            abort_threshold = float(abort_threshold_percent if abort_threshold_percent is not None else 0.50)
            threshold_sample_size = min(1000, max(5, len(rows) // 2))

            last_sample_error = None
            successful_rows = 0
            failed_rows = 0
            skipped_rows = 0

            for idx, row in enumerate(rows):
                try:
                    with engine.begin() as conn:
                        conn.execute(text(insert_sql), [row])
                        successful_rows += 1
                except Exception as row_exc:
                    exc_msg = str(row_exc).lower()
                    # Oracle ORA-00001: unique constraint (SCHEMA.PK_NAME) violated
                    if "ora-00001" in exc_msg or "unique constraint" in exc_msg:
                        skipped_rows += 1
                    else:
                        failed_rows += 1
                        last_sample_error = str(row_exc)
                        if failed_rows <= MAX_SAMPLE_ERRORS:
                            logger.warning(f"Oracle row insertion notice in table '{table_name}' (Row #{idx}): {row_exc}")

                    if (idx + 1) >= threshold_sample_size and (failed_rows / (idx + 1)) > abort_threshold:
                        err_detail = f" Cause: {last_sample_error}" if last_sample_error else ""
                        raise RuntimeError(
                            f"Migration aborted for Oracle table '{table_name}': Error rate exceeded {abort_threshold*100:.1f}% "
                            f"({failed_rows}/{idx+1} rows failed).{err_detail}"
                        )

            return successful_rows, failed_rows, skipped_rows

