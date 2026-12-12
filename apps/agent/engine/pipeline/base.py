"""
Base Pipeline Step and Pipeline Runner module for agent execution engine (Open/Closed Principle).
Allows composing, extending, and intercepting ETL execution steps without altering the orchestrator core.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("docker-agent-execution")


@dataclass
class PipelineContext:
    """Encapsulates state, configuration, and runtime counters for an execution job across pipeline steps."""
    backend_url: str
    agent_token: str
    job_id: str
    plan_ast: Dict[str, Any]
    source_db_urls: Dict[str, str]
    target_db_url: str
    target_engine_type: str = "postgresql"
    is_dry_run: bool = False
    truncate_target: bool = False
    max_data_loss_percent: float = 50.0

    # Derived plan configuration
    plan_data: Dict[str, Any] = field(default_factory=dict)
    pre_ddl: List[str] = field(default_factory=list)
    post_ddl: List[str] = field(default_factory=list)
    table_mappings: List[Dict[str, Any]] = field(default_factory=list)

    # Runtime metrics
    total_tables: int = 0
    total_estimated_rows: int = 0
    total_processed: int = 0
    total_successful: int = 0
    total_failed: int = 0
    total_skipped: int = 0

    # User metadata and extensible stage state
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if not self.total_tables and self.table_mappings:
            self.total_tables = len(self.table_mappings)


class BasePipelineStep(ABC):
    """
    Abstract Base Class for an executable ETL pipeline step.
    Adheres to Open/Closed Principle (OCP) and Single Responsibility Principle (SRP).
    """
    name: str = "BaseStep"
    priority: int = 100

    @abstractmethod
    def execute(self, ctx: PipelineContext) -> None:
        """Executes the step logic against the pipeline context."""
        pass


class ETLPipeline:
    """
    Composable ETL Pipeline runner. Open for extension, closed for modification.
    New lifecycle steps (e.g. S3 Archival, CDC Catch-up, Preflight Sanity) can be registered
    into the pipeline without altering existing step implementations.
    """

    def __init__(self, steps: Optional[List[BasePipelineStep]] = None):
        self._steps: List[BasePipelineStep] = list(steps) if steps is not None else []
        self._steps.sort(key=lambda s: s.priority)

    def register_step(self, step: BasePipelineStep) -> None:
        """Register a new pipeline step into the pipeline at its defined priority."""
        self._steps.append(step)
        self._steps.sort(key=lambda s: s.priority)

    def get_steps(self) -> List[BasePipelineStep]:
        """Returns ordered list of configured pipeline steps."""
        return list(self._steps)

    def execute(self, ctx: PipelineContext) -> None:
        """Executes all registered pipeline steps in priority order."""
        for step in self._steps:
            logger.info(f"[ETLPipeline] Executing step '{step.name}' (Priority {step.priority})...")
            step.execute(ctx)

    @classmethod
    def default_pipeline(cls) -> "ETLPipeline":
        """Factory creating the default standard 5-step ETL pipeline."""
        from .steps import (
            TargetEnsureAndCleanStep,
            PreMigrationDDLStep,
            DataStreamingAndMergeStep,
            PostMigrationDDLStep,
            JobCompletionStep,
        )
        return cls([
            TargetEnsureAndCleanStep(),
            PreMigrationDDLStep(),
            DataStreamingAndMergeStep(),
            PostMigrationDDLStep(),
            JobCompletionStep(),
        ])

