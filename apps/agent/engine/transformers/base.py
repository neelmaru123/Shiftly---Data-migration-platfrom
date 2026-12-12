"""
Base Column Transformation Strategy and Registry module (Open/Closed Principle).
Allows registering new column transformation operators without modifying the core transformer.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import logging
from typing import Any, Callable, Dict, List, Optional, Type, Union
import polars as pl

logger = logging.getLogger("docker-agent-execution")


@dataclass
class ColumnTransformationContext:
    """Encapsulates context and helper functions required for column transformation strategies."""
    df: pl.DataFrame
    col_spec: Dict[str, Any]
    target_col: str
    source_cols: List[Dict[str, Any]]
    src_name: Optional[str]
    expr_tmpl: Optional[str]
    const_val: Any
    retry_seed_prefix: str
    row_offset: int
    source_origin: Optional[str]
    primary_key_strategy: Optional[str]
    active_src_ident: Optional[str]
    resolve_src_col_fn: Callable[[List[Dict], str], Optional[str]]
    resolve_src_ident_fn: Callable[[List[Dict]], str]
    unresolved_expr_fn: Callable[[str, Dict], pl.Expr]


class BaseColumnTransformation(ABC):
    """
    Abstract Base Class defining the contract for column transformation strategies.
    Adheres to the Open/Closed Principle (OCP) and Single Responsibility Principle (SRP).
    """

    @abstractmethod
    def build_expression(
        self,
        ctx: ColumnTransformationContext,
    ) -> Optional[Union[pl.Expr, pl.Series]]:
        """
        Builds and returns a Polars Expression or Series for the target column,
        or None if the column is dropped.
        """
        pass


class TransformationRegistry:
    """
    Registry for column transformation strategies. Open for extension, closed for modification.
    New transformation operators register themselves via `@TransformationRegistry.register(...)`.
    """

    _registry: Dict[str, BaseColumnTransformation] = {}

    @classmethod
    def register(cls, trans_types: Union[str, List[str]]):
        """Decorator to register a transformation strategy class for one or more transformation types."""
        def decorator(strategy_cls: Type[BaseColumnTransformation]):
            instance = strategy_cls()
            type_list = [trans_types] if isinstance(trans_types, str) else trans_types
            for t in type_list:
                clean_type = t.lower().strip()
                cls._registry[clean_type] = instance
            return strategy_cls
        return decorator

    @classmethod
    def register_instance(cls, trans_types: Union[str, List[str]], strategy: BaseColumnTransformation) -> None:
        """Manually registers an initialized transformation strategy instance."""
        type_list = [trans_types] if isinstance(trans_types, str) else trans_types
        for t in type_list:
            clean_type = t.lower().strip()
            cls._registry[clean_type] = strategy

    @classmethod
    def get_strategy(cls, trans_type: Optional[str]) -> Optional[BaseColumnTransformation]:
        """Resolves the transformation strategy for the requested transformation type."""
        clean_type = (trans_type or "").lower().strip()
        return cls._registry.get(clean_type)

    @classmethod
    def is_supported(cls, trans_type: str) -> bool:
        """Returns True if the transformation type is registered."""
        return (trans_type or "").lower().strip() in cls._registry

    @classmethod
    def get_supported_types(cls) -> List[str]:
        """Returns a sorted list of registered transformation types."""
        return sorted(list(cls._registry.keys()))

