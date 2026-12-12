"""
High-level ETL migration orchestrator module for agent execution engine.
Refactored to adhere to the Open/Closed Principle (OCP) using a composable ETLPipeline.
Maintains 100% backward compatibility for all callers, parameters, and error handlers.
"""

import logging
import os
from typing import Any, Dict, Optional

from .db import dispose_all_engines
from .pipeline import (
    ETLPipeline,
    JobCancelledException,
    PipelineContext,
)
from .progress_reporter import ProgressReporter

logger = logging.getLogger("docker-agent-execution")


def _report_progress(backend_url: str, agent_token: str, job_id: str, *args, **kwargs) -> Any:
    """Helper that reports progress and raises JobCancelledException if job was cancelled."""
    res = ProgressReporter.report(backend_url, agent_token, job_id, *args, **kwargs)
    if res and isinstance(res, dict) and res.get("status") == "cancelled":
        raise JobCancelledException(f"Execution job '{job_id}' was cancelled by user.")
    return res


class ExecutionOrchestrator:
    """Main orchestrator executing local ETL migration pipeline for an AST plan."""

    pipeline: ETLPipeline = ETLPipeline.default_pipeline()

    @classmethod
    def run_job(
        cls,
        backend_url: str,
        agent_token: str,
        job_id: str,
        plan_ast: Dict[str, Any],
        source_db_urls: Dict[str, str],
        target_db_url: str,
        target_engine_type: str = "postgresql",
        is_dry_run: bool = False,
        truncate_target: bool = False,
        max_data_loss_percent: float = 50.0,
        pipeline_override: Optional[ETLPipeline] = None,
    ):
        plan_data = plan_ast.get("plan_data", {})
        if not is_dry_run:
            is_dry_run = bool(plan_ast.get("is_dry_run", False) or plan_data.get("is_dry_run", False))

        logger.info(f"=== STARTING LOCAL ETL EXECUTION FOR JOB '{job_id}' (Dry Run: {is_dry_run}, Clean Wipe: {truncate_target}) ===")
        pre_ddl = plan_data.get("pre_migration_ddl", [])
        post_ddl = plan_data.get("post_migration_ddl", [])
        table_mappings = plan_data.get("table_mappings", [])

        # Clean up stale DuckDB staging files from OTHER completed/abandoned jobs (EC-20)
        tmp_dir = os.getenv("CHECKPOINT_DIR", "/tmp")
        if os.path.exists(tmp_dir):
            try:
                for fname in os.listdir(tmp_dir):
                    if (
                        fname.startswith("staging_")
                        and not fname.startswith(f"staging_{job_id}_")
                        and fname.endswith(".duckdb")
                    ):
                        try:
                            os.remove(os.path.join(tmp_dir, fname))
                            logger.info(f"Cleaned up stale staging file: {fname}")
                        except Exception:
                            pass
            except Exception:
                pass

        if not table_mappings:
            raise ValueError("Transformation plan contains 0 target table mappings. At least 1 table mapping is required.")

        total_tables = len(table_mappings)
        total_estimated_rows = 0
        for tm in table_mappings:
            for st in tm.get("source_tables", []):
                total_estimated_rows += int(st.get("row_count", 0) or 0)

        # Construct open pipeline execution context
        ctx = PipelineContext(
            backend_url=backend_url,
            agent_token=agent_token,
            job_id=job_id,
            plan_ast=plan_ast,
            source_db_urls=source_db_urls,
            target_db_url=target_db_url,
            target_engine_type=target_engine_type,
            is_dry_run=is_dry_run,
            truncate_target=truncate_target,
            max_data_loss_percent=float(max_data_loss_percent if max_data_loss_percent is not None else 50.0),
            plan_data=plan_data,
            pre_ddl=pre_ddl,
            post_ddl=post_ddl,
            table_mappings=table_mappings,
            total_tables=total_tables,
            total_estimated_rows=total_estimated_rows,
            total_processed=0,
            total_successful=0,
            total_failed=0,
            total_skipped=0,
        )

        active_pipeline = pipeline_override or cls.pipeline

        try:
            # Execute composed pipeline stages (Open/Closed Principle)
            active_pipeline.execute(ctx)

        except JobCancelledException:
            logger.warning(f"=== MIGRATION JOB '{job_id}' WAS CANCELLED BY USER. Halting pipeline. ===")
            return
        except Exception as exc:
            err_msg = f"Migration job '{job_id}' failed: {exc}"
            logger.error(err_msg, exc_info=True)
            ProgressReporter.report(
                backend_url, agent_token, job_id, "failed", 0.0,
                ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
                total_rows=total_estimated_rows, current_stage="failed", error_message=err_msg
            )
            raise
        finally:
            try:
                dispose_all_engines()
            except Exception:
                pass

            # UK GDPR Art. 5(1)(e) Storage Limitation: Purge all local staging files for this job
            try:
                if os.path.exists(tmp_dir):
                    for fname in os.listdir(tmp_dir):
                        if fname.startswith(f"staging_{job_id}_") and fname.endswith(".duckdb"):
                            try:
                                os.remove(os.path.join(tmp_dir, fname))
                                logger.info(f"Cleaned up staging file upon job termination: {fname}")
                            except Exception:
                                pass
            except Exception:
                pass
