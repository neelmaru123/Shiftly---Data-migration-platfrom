"""
Base Metadata Introspector and Registry.
Adheres to the Open/Closed Principle (OCP):
New database dialects (e.g. Snowflake, Cassandra, Oracle, BigQuery) can be added
by creating a subclass of BaseMetadataIntrospector and registering it with
MetadataIntrospectorRegistry without modifying existing introspection code.
"""

from abc import ABC, abstractmethod
import logging
from typing import Any, Dict, List, Optional, Type

logger = logging.getLogger("docker-agent-metadata")


class BaseMetadataIntrospector(ABC):
    """Abstract base class for database metadata introspectors."""

    @classmethod
    @abstractmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        """Determines whether this introspector supports the database scheme or URL."""
        pass

    @abstractmethod
    def introspect(
        self,
        identifier: str,
        sync_url: str,
        db_name: str,
        scheme: str,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Executes native introspection for the given database.
        Returns a structured schema snapshot dictionary or a structured error dictionary.
        """
        pass


class MetadataIntrospectorRegistry:
    """Registry for pluggable database introspectors."""

    _introspectors: List[Type[BaseMetadataIntrospector]] = []

    @classmethod
    def register(cls, introspector_cls: Type[BaseMetadataIntrospector]) -> None:
        """Registers a new metadata introspector class."""
        if introspector_cls not in cls._introspectors:
            cls._introspectors.append(introspector_cls)

    @classmethod
    def get_introspector(cls, scheme: str, url: str) -> BaseMetadataIntrospector:
        """Resolves the appropriate metadata introspector for the given scheme and URL."""
        for introspector_cls in cls._introspectors:
            if introspector_cls.can_handle(scheme, url):
                return introspector_cls()
        raise ValueError(f"No metadata introspector registered for scheme '{scheme}' and url '{url}'.")

    @classmethod
    def clear(cls) -> None:
        """Clears the registry (useful for testing isolation)."""
        cls._introspectors.clear()
