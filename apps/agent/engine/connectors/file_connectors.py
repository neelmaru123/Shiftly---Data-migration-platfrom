"""
File-based Source Connectors (CSV, Excel) supporting chunked streaming.
"""

import logging
import os
from typing import Any, Optional, Tuple
import polars as pl

from .base import BaseSourceConnector, SourceConnectorRegistry, SourceReadError

logger = logging.getLogger("docker-agent-execution")


@SourceConnectorRegistry.register(["csv"])
class CSVSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for CSV files."""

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
        try:
            if os.path.exists(table_or_file_name):
                df = pl.read_csv(table_or_file_name, n_rows=chunk_size, skip_rows=offset)
                has_more = len(df) == chunk_size
                return df, has_more, None
            return pl.DataFrame(), False, None
        except Exception as exc:
            logger.error(f"Error reading CSV file '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading CSV file '{table_or_file_name}': {exc}") from exc


@SourceConnectorRegistry.register(["excel", "xlsx"])
class ExcelSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for Excel spreadsheets (.xlsx, .xls)."""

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
        try:
            if os.path.exists(table_or_file_name):
                df = pl.read_excel(table_or_file_name)
                df_chunk = df.slice(offset, chunk_size)
                has_more = (offset + chunk_size) < len(df)
                return df_chunk, has_more, None
            return pl.DataFrame(), False, None
        except Exception as exc:
            logger.error(f"Error reading Excel file '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading Excel file '{table_or_file_name}': {exc}") from exc
