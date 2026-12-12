"""
ETL Execution Pipeline Package (Open/Closed Principle).
Provides a composable Chain of Responsibility for migration execution stages.
"""

from .base import BasePipelineStep, ETLPipeline, PipelineContext
from .steps import (
    DataStreamingAndMergeStep,
    JobCancelledException,
    JobCompletionStep,
    PostMigrationDDLStep,
    PreMigrationDDLStep,
    TargetEnsureAndCleanStep,
)

__all__ = [
    "BasePipelineStep",
    "ETLPipeline",
    "PipelineContext",
    "TargetEnsureAndCleanStep",
    "PreMigrationDDLStep",
    "DataStreamingAndMergeStep",
    "PostMigrationDDLStep",
    "JobCompletionStep",
    "JobCancelledException",
]

