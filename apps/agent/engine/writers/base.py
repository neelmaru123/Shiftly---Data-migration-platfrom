"""
Base Target Writer and Registry module (Open/Closed Principle).
Allows registering new database target writers without modifying existing writer code.
"""

from abc import ABC, abstractmethod
import logging
from typing import Any, Dict, List, Optional, Tuple, Type, Union
import polars as pl

logger = logging.getLogger("docker-agent-execution")


class BaseTargetWriter(ABC):
    """
    Abstract Base Class defining the contract for destination database chunk loaders.
    Adheres to Liskov Substitution Principle (LSP) and Interface Segregation Principle (ISP).
    """

    @abstractmethod
    def write_rows(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        rows: List[Dict[str, Any]],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        """
        Loads pre-sanitized row dictionaries into the target database.
        Returns:
            Tuple[successful_rows, failed_rows, skipped_rows]
        """
        pass

    def bulk_load(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        df: Union[pl.DataFrame, List[Dict[str, Any]], Any],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        """
        Standard entry point converting DataFrame or list to dictionary rows and writing.
        """
        if hasattr(df, "is_empty"):
            if df.is_empty():
                return 0, 0, 0
            rows = df.to_dicts()
        elif isinstance(df, list):
            if not df:
                return 0, 0, 0
            rows = df
        else:
            rows = list(df)
        if not rows:
            return 0, 0, 0

        return self.write_rows(
            db_url=db_url,
            engine_type=engine_type,
            table_name=table_name,
            rows=rows,
            abort_threshold_percent=abort_threshold_percent,
        )


class TargetWriterRegistry:
    """
    Registry for target database writers. Open for extension, closed for modification.
    New target writers register themselves via `@TargetWriterRegistry.register(...)`.
    """

    _registry: Dict[str, BaseTargetWriter] = {}

    @classmethod
    def register(cls, dialects: Union[str, List[str]]):
        """Decorator to register a target writer class under one or more dialect aliases."""
        dialect_list = [dialects] if isinstance(dialects, str) else dialects

        def decorator(subclass: Type[BaseTargetWriter]):
            instance = subclass()
            for dialect in dialect_list:
                clean_dialect = dialect.lower().strip()
                cls._registry[clean_dialect] = instance
            return subclass

        return decorator

    @classmethod
    def register_instance(cls, dialects: Union[str, List[str]], writer: BaseTargetWriter) -> None:
        """Manually registers an initialized writer instance for given dialects."""
        dialect_list = [dialects] if isinstance(dialects, str) else dialects
        for dialect in dialect_list:
            clean_dialect = dialect.lower().strip()
            cls._registry[clean_dialect] = writer

    @classmethod
    def get_writer(cls, engine_type: str) -> BaseTargetWriter:
        """Resolves the target writer for the requested engine dialect."""
        clean_engine = (engine_type or "").lower().strip()
        writer = cls._registry.get(clean_engine)
        if not writer:
            # Fallback to general SQL writer if dialect looks relational
            if any(sql_hint in clean_engine for sql_hint in ["sql", "postgres", "mysql", "maria", "mssql", "oracle"]):
                for key in ["postgresql", "mysql", "sqlite", "mssql", "oracle"]:
                    if key in cls._registry:
                        return cls._registry[key]
            supported = ", ".join(sorted(set(cls._registry.keys())))
            raise ValueError(
                f"Unsupported target database engine dialect '{engine_type}'. "
                f"Supported target dialects: {supported}."
            )
        return writer

    @classmethod
    def is_supported(cls, engine_type: str) -> bool:
        """Returns True if the engine dialect is registered."""
        return (engine_type or "").lower().strip() in cls._registry

    @classmethod
    def get_supported_dialects(cls) -> List[str]:
        """Returns list of registered target dialects."""
        return sorted(list(cls._registry.keys()))
