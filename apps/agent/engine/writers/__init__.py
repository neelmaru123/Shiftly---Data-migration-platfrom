"""
Target database loader package for agent execution engine.
Adheres to SOLID principles with pluggable target writer strategies.
"""
from .base import BaseTargetWriter, TargetWriterRegistry
from .sanitizer import sanitize_rows_for_target
from .target_writer import TargetWriterFactory

__all__ = [
    "TargetWriterFactory",
    "BaseTargetWriter",
    "TargetWriterRegistry",
    "sanitize_rows_for_target",
]
