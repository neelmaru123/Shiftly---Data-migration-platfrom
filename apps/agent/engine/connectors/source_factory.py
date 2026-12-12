"""
Source connector factory module supporting chunked streaming for SQL databases, MongoDB, CSV, and Excel with Keyset Pagination.
Now adheres to the Open/Closed Principle (OCP) via SourceConnectorRegistry and BaseSourceConnector abstractions.
"""

import logging
from typing import Any, Optional, Tuple
import polars as pl

from .base import BaseSourceConnector, SourceConnectorRegistry, SourceReadError
# Import concrete connectors to ensure they are registered in SourceConnectorRegistry
from . import sql_connector
from . import mongo_connector
from . import file_connectors

logger = logging.getLogger("docker-agent-execution")


class SourceConnectorFactory:
    """
    Factory / Facade creating chunked stream readers for PostgreSQL, MySQL, SQLite, MongoDB, CSV, and Excel.
    Maintains 100% backward compatibility with existing callers while delegating to pluggable connector strategies.
    """

    @staticmethod
    def read_source_chunk(
        db_url: str,
        engine_type: str,
        table_or_file_name: str,
        offset: int = 0,
        chunk_size: int = 50000,
        pk_col: Optional[str] = None,
        last_pk_val: Optional[Any] = None,
    ) -> Tuple[pl.DataFrame, bool, Optional[Any]]:
        """
        Reads a chunk of rows from the source database using pluggable connector strategies.
        Supports Keyset Pagination (WHERE pk > last_pk ORDER BY pk) to eliminate offset drift on live DBs.
        Returns a tuple of (DataFrame, has_more_rows, next_last_pk_val).
        """
        resolved_engine = (engine_type or "").lower().strip()

        # Engine auto-detection based on file extension fallback
        if not resolved_engine or resolved_engine in ("file", "auto"):
            if table_or_file_name.endswith(".csv"):
                resolved_engine = "csv"
            elif table_or_file_name.endswith((".xlsx", ".xls")):
                resolved_engine = "excel"

        connector = SourceConnectorRegistry.get_connector(resolved_engine)
        return connector.read_chunk(
            db_url=db_url,
            engine_type=resolved_engine,
            table_or_file_name=table_or_file_name,
            offset=offset,
            chunk_size=chunk_size,
            pk_col=pk_col,
            last_pk_val=last_pk_val,
        )


__all__ = [
    "SourceConnectorFactory",
    "BaseSourceConnector",
    "SourceConnectorRegistry",
    "SourceReadError",
]
