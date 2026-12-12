"""
Base Source Connector and Registry module (Open/Closed Principle).
Allows registering new database/file source connectors without modifying existing connector code.
"""

from abc import ABC, abstractmethod
import logging
from typing import Any, Dict, List, Optional, Tuple, Type, Union
import polars as pl

logger = logging.getLogger("docker-agent-execution")


class SourceReadError(Exception):
    """Raised when a source chunk genuinely cannot be read."""
    pass


class BaseSourceConnector(ABC):
    """
    Abstract Base Class defining the contract for source chunk readers.
    Adheres to Liskov Substitution Principle (LSP) and Interface Segregation Principle (ISP).
    """

    @abstractmethod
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
        """
        Reads a chunk of rows from the source data store.
        Returns:
            Tuple[DataFrame, has_more_rows, next_last_pk_val]
        """
        pass


class SourceConnectorRegistry:
    """
    Registry for source connectors. Open for extension, closed for modification.
    New database connectors register themselves via `@SourceConnectorRegistry.register(...)`.
    """

    _registry: Dict[str, BaseSourceConnector] = {}

    @classmethod
    def register(cls, dialects: Union[str, List[str]]):
        """Decorator to register a connector instance or class for one or more engine dialects."""
        def decorator(connector_cls: Type[BaseSourceConnector]):
            instance = connector_cls()
            dialect_list = [dialects] if isinstance(dialects, str) else dialects
            for dialect in dialect_list:
                clean_dialect = dialect.lower().strip()
                cls._registry[clean_dialect] = instance
            return connector_cls
        return decorator

    @classmethod
    def register_instance(cls, dialects: Union[str, List[str]], connector: BaseSourceConnector) -> None:
        """Manually registers an initialized connector instance for given dialects."""
        dialect_list = [dialects] if isinstance(dialects, str) else dialects
        for dialect in dialect_list:
            clean_dialect = dialect.lower().strip()
            cls._registry[clean_dialect] = connector

    @classmethod
    def get_connector(cls, engine_type: str) -> BaseSourceConnector:
        """Resolves the connector for the requested engine dialect."""
        clean_engine = engine_type.lower().strip()
        connector = cls._registry.get(clean_engine)
        if not connector:
            supported = ", ".join(sorted(set(cls._registry.keys())))
            raise ValueError(
                f"Unsupported database engine dialect '{engine_type}'. "
                f"Supported dialects: {supported}."
            )
        return connector

    @classmethod
    def is_supported(cls, engine_type: str) -> bool:
        """Returns True if the engine dialect is registered."""
        return engine_type.lower().strip() in cls._registry

    @classmethod
    def get_supported_dialects(cls) -> List[str]:
        """Returns list of registered dialects."""
        return sorted(list(cls._registry.keys()))
