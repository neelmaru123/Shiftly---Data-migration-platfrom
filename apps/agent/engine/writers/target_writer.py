"""
Target database loader module for PostgreSQL, MySQL, SQLite, and MongoDB.
Now adheres to the Open/Closed Principle (OCP) via TargetWriterRegistry and BaseTargetWriter abstractions.
"""

import logging
from typing import Any, Dict, List, Tuple, Union
import polars as pl

from ..db import _get_engine, _quote_identifier
from .base import BaseTargetWriter, TargetWriterRegistry
from .sanitizer import sanitize_rows_for_target

# Backward-compatible alias for legacy callers and unit tests
_sanitize_rows_for_target = sanitize_rows_for_target

logger = logging.getLogger("docker-agent-execution")


class TargetWriterFactory:
    """
    Bulk-inserts transformed Polars DataFrames into PostgreSQL, MySQL, SQLite, or MongoDB target databases.
    Maintains 100% backward compatibility with existing callers while delegating to pluggable writer strategies.
    """

    @staticmethod
    def bulk_load(
        db_url: str,
        engine_type: str,
        table_name: str,
        df: Union[pl.DataFrame, List[Dict[str, Any]], Any],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        """
        Bulk loads a DataFrame or rows into target DB.
        Returns a tuple of (successful_rows, failed_rows, skipped_rows).
        """
        writer = TargetWriterRegistry.get_writer(engine_type)
        return writer.bulk_load(
            db_url=db_url,
            engine_type=engine_type,
            table_name=table_name,
            df=df,
            abort_threshold_percent=abort_threshold_percent,
        )


# Import concrete writers to trigger registration in TargetWriterRegistry
from . import mongo_writer
from . import sql_writer

__all__ = [
    "TargetWriterFactory",
    "BaseTargetWriter",
    "TargetWriterRegistry",
    "sanitize_rows_for_target",
    "_sanitize_rows_for_target",
    "_get_engine",
    "_quote_identifier",
]
