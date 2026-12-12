"""
SQL Relational Source Connector (PostgreSQL, MySQL, SQLite, MariaDB) with Keyset Pagination.
"""

import json
import logging
from typing import Any, Optional, Tuple
import uuid
import polars as pl
from sqlalchemy import text

from ..db import _get_engine, _quote_identifier
from .base import BaseSourceConnector, SourceConnectorRegistry, SourceReadError

logger = logging.getLogger("docker-agent-execution")


@SourceConnectorRegistry.register(["postgresql", "postgres", "mysql", "mariadb", "sqlite"])
class SQLSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for SQL relational databases supporting Keyset Pagination."""

    def read_chunk(
        self,
        db_url: str,
        engine_type: str,
        table_or_file_name: str,
        offset: int = 0,
        chunk_size: int = 50000,
        pk_col: Optional[str] = None,
        last_pk_val: Optional[Any] = None,
    ) -> Tuple[pl.DataFrame, bool, Optional[Any]]:
        engine_type = engine_type.lower()
        quoted_table = _quote_identifier(table_or_file_name, engine_type)

        try:
            engine = _get_engine(db_url)
            if not pk_col and offset == 0:
                logger.warning(
                    f"Source table '{table_or_file_name}' does not specify a primary key column. "
                    f"Falling back to OFFSET pagination which may suffer from offset drift if source table undergoes concurrent writes."
                )

            def _execute_sql_to_polars(query_str: str, query_params: dict) -> pl.DataFrame:
                with engine.connect() as conn:
                    res = conn.execute(text(query_str), query_params)
                    cols = list(res.keys())
                    rows = res.fetchall()
                    if not rows:
                        return pl.DataFrame(schema={c: pl.Utf8 for c in cols})
                    cleaned_rows = []
                    for r in rows:
                        row_dict = {}
                        for col, val in zip(cols, r):
                            if isinstance(val, (dict, list)):
                                row_dict[col] = json.dumps(val, default=str)
                            elif isinstance(val, uuid.UUID):
                                row_dict[col] = str(val)
                            elif isinstance(val, (bytes, bytearray)):
                                try:
                                    row_dict[col] = val.decode("utf-8")
                                except Exception:
                                    row_dict[col] = val.hex()
                            else:
                                row_dict[col] = val
                        cleaned_rows.append(row_dict)
                    try:
                        df_sql = pl.DataFrame(cleaned_rows, strict=False)
                    except TypeError:
                        df_sql = pl.DataFrame(cleaned_rows)
                    if not df_sql.is_empty() and any(dt == pl.Object for dt in df_sql.schema.values()):
                        for c, dt in df_sql.schema.items():
                            if dt == pl.Object:
                                vals = [str(x) if x is not None else None for x in df_sql[c].to_list()]
                                df_sql = df_sql.with_columns(pl.Series(c, vals, dtype=pl.Utf8))
                    return df_sql

            if pk_col and last_pk_val is not None:
                quoted_pk = _quote_identifier(pk_col, engine_type)
                query = f"SELECT * FROM {quoted_table} WHERE {quoted_pk} > :last_pk ORDER BY {quoted_pk} ASC LIMIT {chunk_size}"
                try:
                    df = _execute_sql_to_polars(query, {"last_pk": last_pk_val})
                except Exception as pk_err:
                    logger.warning(f"Keyset pagination error on '{quoted_table}': {pk_err}. Falling back to OFFSET.")
                    query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC LIMIT {chunk_size} OFFSET {offset}"
                    df = _execute_sql_to_polars(query, {})
            elif pk_col:
                quoted_pk = _quote_identifier(pk_col, engine_type)
                query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC LIMIT {chunk_size} OFFSET {offset}"
                df = _execute_sql_to_polars(query, {})
            else:
                query = f"SELECT * FROM {quoted_table} LIMIT {chunk_size} OFFSET {offset}"
                df = _execute_sql_to_polars(query, {})

            has_more = len(df) == chunk_size
            next_pk = None
            if pk_col and not df.is_empty() and pk_col in df.columns:
                next_pk = df[pk_col][-1]

            return df, has_more, next_pk
        except Exception as exc:
            logger.error(f"Error reading source chunk from '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading source chunk from '{table_or_file_name}': {exc}") from exc


@SourceConnectorRegistry.register(["mssql", "sqlserver"])
class MSSQLSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for Microsoft SQL Server / Azure SQL with T-SQL TOP & OFFSET-FETCH pagination."""

    def read_chunk(
        self,
        db_url: str,
        engine_type: str,
        table_or_file_name: str,
        offset: int = 0,
        chunk_size: int = 50000,
        pk_col: Optional[str] = None,
        last_pk_val: Optional[Any] = None,
    ) -> Tuple[pl.DataFrame, bool, Optional[Any]]:
        parts = table_or_file_name.split(".")
        quoted_table = ".".join(_quote_identifier(p, "mssql") for p in parts)

        try:
            engine = _get_engine(db_url)
            if not pk_col and offset == 0:
                logger.warning(
                    f"MSSQL source table '{table_or_file_name}' does not specify a primary key column. "
                    f"Falling back to (SELECT NULL) OFFSET pagination."
                )

            def _execute_sql_to_polars(query_str: str, query_params: dict) -> pl.DataFrame:
                with engine.connect() as conn:
                    res = conn.execute(text(query_str), query_params)
                    cols = list(res.keys())
                    rows = res.fetchall()
                    if not rows:
                        return pl.DataFrame(schema={c: pl.Utf8 for c in cols})
                    cleaned_rows = []
                    for r in rows:
                        row_dict = {}
                        for col, val in zip(cols, r):
                            if isinstance(val, (dict, list)):
                                row_dict[col] = json.dumps(val, default=str)
                            elif isinstance(val, uuid.UUID):
                                row_dict[col] = str(val)
                            elif isinstance(val, (bytes, bytearray)):
                                try:
                                    row_dict[col] = val.decode("utf-8")
                                except Exception:
                                    row_dict[col] = val.hex()
                            else:
                                row_dict[col] = val
                        cleaned_rows.append(row_dict)
                    try:
                        df_sql = pl.DataFrame(cleaned_rows, strict=False)
                    except TypeError:
                        df_sql = pl.DataFrame(cleaned_rows)
                    if not df_sql.is_empty() and any(dt == pl.Object for dt in df_sql.schema.values()):
                        for c, dt in df_sql.schema.items():
                            if dt == pl.Object:
                                vals = [str(x) if x is not None else None for x in df_sql[c].to_list()]
                                df_sql = df_sql.with_columns(pl.Series(c, vals, dtype=pl.Utf8))
                    return df_sql

            if pk_col and last_pk_val is not None:
                quoted_pk = _quote_identifier(pk_col, "mssql")
                # Keyset query using TOP
                query = f"SELECT TOP {chunk_size} * FROM {quoted_table} WHERE {quoted_pk} > :last_pk ORDER BY {quoted_pk} ASC"
                try:
                    df = _execute_sql_to_polars(query, {"last_pk": last_pk_val})
                except Exception as pk_err:
                    logger.warning(f"Keyset pagination error on '{quoted_table}': {pk_err}. Falling back to OFFSET FETCH.")
                    query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                    df = _execute_sql_to_polars(query, {})
            elif pk_col:
                quoted_pk = _quote_identifier(pk_col, "mssql")
                query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                df = _execute_sql_to_polars(query, {})
            else:
                query = f"SELECT * FROM {quoted_table} ORDER BY (SELECT NULL) OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                df = _execute_sql_to_polars(query, {})

            has_more = len(df) == chunk_size
            next_pk = None
            if pk_col and not df.is_empty() and pk_col in df.columns:
                next_pk = df[pk_col][-1]

            return df, has_more, next_pk
        except Exception as exc:
            logger.error(f"Error reading source chunk from MSSQL table '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading source chunk from MSSQL table '{table_or_file_name}': {exc}") from exc


@SourceConnectorRegistry.register(["oracle", "oracledb"])
class OracleSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for Oracle Database (12c through 23ai) with FETCH FIRST and OFFSET-FETCH pagination."""

    def read_chunk(
        self,
        db_url: str,
        engine_type: str,
        table_or_file_name: str,
        offset: int = 0,
        chunk_size: int = 50000,
        pk_col: Optional[str] = None,
        last_pk_val: Optional[Any] = None,
    ) -> Tuple[pl.DataFrame, bool, Optional[Any]]:
        parts = table_or_file_name.split(".")
        quoted_table = ".".join(_quote_identifier(p, "oracle") for p in parts)

        try:
            engine = _get_engine(db_url)
            if not pk_col and offset == 0:
                logger.warning(
                    f"Oracle source table '{table_or_file_name}' does not specify a primary key column. "
                    f"Falling back to un-ordered OFFSET FETCH pagination."
                )

            def _execute_sql_to_polars(query_str: str, query_params: dict) -> pl.DataFrame:
                with engine.connect() as conn:
                    res = conn.execute(text(query_str), query_params)
                    cols = list(res.keys())
                    rows = res.fetchall()
                    if not rows:
                        return pl.DataFrame(schema={c: pl.Utf8 for c in cols})
                    cleaned_rows = []
                    for r in rows:
                        row_dict = {}
                        for col, val in zip(cols, r):
                            if isinstance(val, (dict, list)):
                                row_dict[col] = json.dumps(val, default=str)
                            elif isinstance(val, uuid.UUID):
                                row_dict[col] = str(val)
                            elif isinstance(val, (bytes, bytearray)):
                                try:
                                    row_dict[col] = val.decode("utf-8")
                                except Exception:
                                    row_dict[col] = val.hex()
                            else:
                                row_dict[col] = val
                        cleaned_rows.append(row_dict)
                    try:
                        df_sql = pl.DataFrame(cleaned_rows, strict=False)
                    except TypeError:
                        df_sql = pl.DataFrame(cleaned_rows)
                    if not df_sql.is_empty() and any(dt == pl.Object for dt in df_sql.schema.values()):
                        for c, dt in df_sql.schema.items():
                            if dt == pl.Object:
                                vals = [str(x) if x is not None else None for x in df_sql[c].to_list()]
                                df_sql = df_sql.with_columns(pl.Series(c, vals, dtype=pl.Utf8))
                    return df_sql

            if pk_col and last_pk_val is not None:
                quoted_pk = _quote_identifier(pk_col, "oracle")
                query = f"SELECT * FROM {quoted_table} WHERE {quoted_pk} > :last_pk ORDER BY {quoted_pk} ASC FETCH FIRST {chunk_size} ROWS ONLY"
                try:
                    df = _execute_sql_to_polars(query, {"last_pk": last_pk_val})
                except Exception as pk_err:
                    logger.warning(f"Oracle Keyset pagination notice on '{quoted_table}': {pk_err}. Falling back to OFFSET FETCH.")
                    query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                    df = _execute_sql_to_polars(query, {})
            elif pk_col:
                quoted_pk = _quote_identifier(pk_col, "oracle")
                query = f"SELECT * FROM {quoted_table} ORDER BY {quoted_pk} ASC OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                df = _execute_sql_to_polars(query, {})
            else:
                query = f"SELECT * FROM {quoted_table} OFFSET {offset} ROWS FETCH NEXT {chunk_size} ROWS ONLY"
                df = _execute_sql_to_polars(query, {})

            has_more = len(df) == chunk_size
            next_pk = None
            if pk_col and not df.is_empty() and pk_col in df.columns:
                next_pk = df[pk_col][-1]

            return df, has_more, next_pk
        except Exception as exc:
            logger.error(f"Error reading source chunk from Oracle table '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading source chunk from Oracle table '{table_or_file_name}': {exc}") from exc

