"""
Source connector drivers package for agent execution engine.
Adheres to SOLID principles with pluggable connector strategies.
"""
from .base import BaseSourceConnector, SourceConnectorRegistry, SourceReadError
from .source_factory import SourceConnectorFactory

__all__ = [
    "SourceConnectorFactory",
    "BaseSourceConnector",
    "SourceConnectorRegistry",
    "SourceReadError",
]
