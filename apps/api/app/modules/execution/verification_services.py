"""
Deterministic Verification Subsystem and Verification Engine (Open/Closed Principle).
Implements standardized post-migration verification checks as pluggable strategies,
configurable verification policies, durable VerificationResult records,
and feeds verification failures directly into Phase 3 RecoveryRouter.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional, Set, Tuple, Type, Union
import uuid
from pydantic import BaseModel, ConfigDict, Field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.state import (
    ExecutionEventType,
    ExecutionLifecycle,
    ExecutionPlanLifecycle,
    ExecutionStepLifecycle,
    FailureCategory,
    FailureDomain,
    FailureSeverity,
    RecoveryDecisionType,
    VerificationCheckType,
    VerificationStatus,
)
from app.modules.execution.execution_models import (
    ExecutionEvent,
    MigrationExecutionPlan,
    MigrationExecutionStep,
    MigrationJob,
    VerificationResult,
)
from app.modules.execution.failure_taxonomy import ClassifiedFailure
from app.modules.execution.recovery_router import recovery_router

logger = logging.getLogger(__name__)


class VerificationPolicy(BaseModel):
    """
    Configurable verification policy defining required checks, tolerances, and warning thresholds.
    """
    model_config = ConfigDict(from_attributes=True)

    allow_warnings: bool = True
    row_count_tolerance_pct: float = 0.0  # e.g. 0.0 = exact match required
    max_failed_rows_allowed: int = 0
    sample_comparison_limit: int = 50
    strict_fk_enforcement: bool = True
    strict_nullability_enforcement: bool = True
    enabled_checks: List[Union[VerificationCheckType, str]] = Field(
        default_factory=lambda: [
            VerificationCheckType.ROW_COUNT,
            VerificationCheckType.ROWS_PROCESSED,
            VerificationCheckType.FAILED_ROWS,
            VerificationCheckType.DUPLICATE_DETECTION,
            VerificationCheckType.PRIMARY_KEY_INTEGRITY,
            VerificationCheckType.FOREIGN_KEY_INTEGRITY,
            VerificationCheckType.NULLABILITY,
            VerificationCheckType.TABLE_EXISTENCE,
            VerificationCheckType.SCHEMA_COMPATIBILITY,
            VerificationCheckType.TRANSFORMATION_SANITY,
            VerificationCheckType.SAMPLE_DATA_COMPARISON,
        ]
    )


DEFAULT_VERIFICATION_POLICY = VerificationPolicy()


@dataclass
class VerificationContext:
    """Encapsulates execution metrics, table schemas, and job data for check strategies."""
    job: MigrationJob
    exec_plan: Optional[MigrationExecutionPlan]
    step_id: Optional[uuid.UUID]
    policy: VerificationPolicy
    verification_data: Dict[str, Any]
    now: datetime


# =============================================================================
# Open/Closed Verification Check Strategies
# =============================================================================

class BaseVerificationCheck(ABC):
    """
    Abstract Base Class for post-migration verification checks.
    Adheres to the Open/Closed Principle: new checks (e.g. data checksum, GDPR token)
    can be added without altering the coordinator or existing checks.
    """
    check_type: VerificationCheckType
    priority: int = 100

    @abstractmethod
    def execute(
        self,
        ctx: VerificationContext,
    ) -> Optional[Tuple[VerificationStatus, Dict[str, Any], Optional[Dict[str, Any]], Optional[Dict[str, Any]], float, Optional[str]]]:
        """
        Executes the check against the given context.
        Returns:
            Tuple[status, details, expected, actual, tolerance, error_message] or None if skipped.
        """
        pass


class RowCountCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.ROW_COUNT
    priority = 10

    @staticmethod
    def evaluate(source_count: int, target_count: int, tolerance_pct: float = 0.0) -> Tuple[VerificationStatus, Dict[str, Any]]:
        diff = abs(source_count - target_count)
        allowed_diff = int(source_count * (tolerance_pct / 100.0))
        details = {
            "source_rows": source_count,
            "target_rows": target_count,
            "discrepancy": diff,
            "tolerance_pct": tolerance_pct,
            "allowed_discrepancy": allowed_diff,
        }
        if diff == 0:
            return VerificationStatus.PASSED, details
        elif diff <= allowed_diff:
            return VerificationStatus.WARNING, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        s_count = ctx.verification_data.get("source_row_count", ctx.job.total_rows or 0)
        t_count = ctx.verification_data.get("target_row_count", ctx.job.successful_rows or 0)
        status, details = self.evaluate(s_count, t_count, ctx.policy.row_count_tolerance_pct)
        expected = {"source_rows": s_count}
        actual = {"target_rows": t_count}
        err_msg = None if status != VerificationStatus.FAILED else f"Row count discrepancy: source={s_count}, target={t_count}"
        return status, details, expected, actual, ctx.policy.row_count_tolerance_pct, err_msg


class RowsProcessedCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.ROWS_PROCESSED
    priority = 20

    @staticmethod
    def evaluate(source_count: int, rows_processed: int) -> Tuple[VerificationStatus, Dict[str, Any]]:
        diff = abs(source_count - rows_processed)
        details = {
            "source_rows": source_count,
            "processed_rows": rows_processed,
            "unprocessed_rows": max(0, source_count - rows_processed),
        }
        if diff == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        s_count = ctx.verification_data.get("source_row_count", ctx.job.total_rows or 0)
        proc_count = ctx.verification_data.get("processed_rows", ctx.job.processed_rows or 0)
        status, details = self.evaluate(s_count, proc_count)
        expected = {"source_rows": s_count}
        actual = {"processed_rows": proc_count}
        err_msg = None if status != VerificationStatus.FAILED else f"Unprocessed rows detected: expected={s_count}, processed={proc_count}"
        return status, details, expected, actual, 0.0, err_msg


class FailedRowsCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.FAILED_ROWS
    priority = 30

    @staticmethod
    def evaluate(failed_rows: int, max_allowed: int = 0) -> Tuple[VerificationStatus, Dict[str, Any]]:
        details = {
            "failed_rows": failed_rows,
            "max_allowed_failures": max_allowed,
        }
        if failed_rows <= max_allowed:
            return VerificationStatus.PASSED, details
        elif failed_rows > max_allowed and max_allowed > 0:
            return VerificationStatus.WARNING, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        f_count = ctx.verification_data.get("failed_rows", ctx.job.failed_rows or 0)
        status, details = self.evaluate(f_count, ctx.policy.max_failed_rows_allowed)
        expected = {"max_failed_rows": ctx.policy.max_failed_rows_allowed}
        actual = {"failed_rows": f_count}
        err_msg = None if status != VerificationStatus.FAILED else f"Failed rows threshold exceeded: failed={f_count}, max={ctx.policy.max_failed_rows_allowed}"
        return status, details, expected, actual, float(ctx.policy.max_failed_rows_allowed), err_msg


class DuplicateDetectionCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.DUPLICATE_DETECTION
    priority = 40

    @staticmethod
    def evaluate(target_rows: List[Dict[str, Any]], pk_columns: List[str]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not pk_columns or not target_rows:
            return VerificationStatus.PASSED, {"total_rows": len(target_rows) if target_rows else 0, "duplicates_found": 0}
        seen = set()
        duplicates = 0
        duplicate_samples: List[Dict[str, Any]] = []
        for row in target_rows:
            pk_tuple = tuple(row.get(col) for col in pk_columns)
            if pk_tuple in seen:
                duplicates += 1
                if len(duplicate_samples) < 5:
                    duplicate_samples.append({col: row.get(col) for col in pk_columns})
            else:
                seen.add(pk_tuple)
        details = {
            "total_rows": len(target_rows),
            "duplicates_count": duplicates,
            "duplicates_found": duplicates,
            "duplicate_samples": duplicate_samples,
        }
        if duplicates == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "target_rows" not in ctx.verification_data:
            return None
        pk_cols = ctx.verification_data.get("pk_columns", ["id"])
        status, details = self.evaluate(ctx.verification_data["target_rows"], pk_cols)
        expected = {"duplicates": 0}
        actual = {"duplicates_count": details.get("duplicates_found", 0)}
        err_msg = None if status != VerificationStatus.FAILED else f"Duplicate primary keys found in target: count={details.get('duplicates_found')}"
        return status, details, expected, actual, 0.0, err_msg


class PrimaryKeyIntegrityCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.PRIMARY_KEY_INTEGRITY
    priority = 50

    @staticmethod
    def evaluate(target_rows: List[Dict[str, Any]], pk_columns: List[str]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not pk_columns or not target_rows:
            return VerificationStatus.PASSED, {"total_rows": len(target_rows) if target_rows else 0, "null_pks_count": 0}
        null_pks = 0
        for row in target_rows:
            if any(row.get(col) is None for col in pk_columns):
                null_pks += 1
        details = {
            "total_rows": len(target_rows),
            "null_pks_count": null_pks,
        }
        if null_pks == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "target_rows" not in ctx.verification_data:
            return None
        pk_cols = ctx.verification_data.get("pk_columns", ["id"])
        status, details = self.evaluate(ctx.verification_data["target_rows"], pk_cols)
        expected = {"null_pks": 0}
        actual = {"null_pks_count": details.get("null_pks_count", 0)}
        err_msg = None if status != VerificationStatus.FAILED else f"Null values detected in target primary keys: count={details.get('null_pks_count')}"
        return status, details, expected, actual, 0.0, err_msg


class ForeignKeyIntegrityCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.FOREIGN_KEY_INTEGRITY
    priority = 60

    @staticmethod
    def evaluate(target_rows: List[Dict[str, Any]], fk_column: str, parent_valid_keys: Set[Any]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not target_rows:
            return VerificationStatus.PASSED, {"total_rows": 0, "orphaned_records_count": 0}
        orphans = 0
        orphan_samples: List[Any] = []
        for row in target_rows:
            val = row.get(fk_column)
            if val is not None and val not in parent_valid_keys:
                orphans += 1
                if len(orphan_samples) < 5:
                    orphan_samples.append(val)
        details = {
            "total_rows": len(target_rows),
            "orphaned_records_count": orphans,
            "orphan_samples": orphan_samples,
        }
        if orphans == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        parent_keys = ctx.verification_data.get("parent_valid_keys") or ctx.verification_data.get("parent_keys")
        if parent_keys is None:
            return None
        fk_col = ctx.verification_data.get("fk_column", "")
        status, details = self.evaluate(
            ctx.verification_data.get("target_rows", []),
            fk_col,
            parent_keys,
        )
        expected = {"orphans": 0}
        actual = {"orphaned_count": details.get("orphaned_records_count", 0)}
        err_msg = None if status != VerificationStatus.FAILED else f"Orphaned foreign keys detected: count={details.get('orphaned_records_count')}"
        return status, details, expected, actual, 0.0, err_msg


class NullabilityCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.NULLABILITY
    priority = 70

    @staticmethod
    def evaluate(target_rows: List[Dict[str, Any]], non_nullable_columns: List[str]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not target_rows or not non_nullable_columns:
            return VerificationStatus.PASSED, {"total_rows": len(target_rows), "violations_count": 0}
        violations = 0
        violated_cols = set()
        for row in target_rows:
            for col in non_nullable_columns:
                if row.get(col) is None:
                    violations += 1
                    violated_cols.add(col)
        details = {
            "total_rows": len(target_rows),
            "violations_count": violations,
            "violated_columns": list(violated_cols),
        }
        if violations == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "non_nullable_columns" not in ctx.verification_data:
            return None
        status, details = self.evaluate(
            ctx.verification_data.get("target_rows", []),
            ctx.verification_data.get("non_nullable_columns", []),
        )
        expected = {"nullability_violations": 0}
        actual = {"violations_count": details.get("violations_count", 0)}
        err_msg = None if status != VerificationStatus.FAILED else f"Nullability constraint violations found: count={details.get('violations_count')}"
        return status, details, expected, actual, 0.0, err_msg


class TableExistenceCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.TABLE_EXISTENCE
    priority = 80

    @staticmethod
    def evaluate(existing_tables: List[str], target_table_name: str) -> Tuple[VerificationStatus, Dict[str, Any]]:
        exists = target_table_name.lower() in [t.lower() for t in existing_tables]
        details = {
            "target_table": target_table_name,
            "exists": exists,
        }
        if exists:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "existing_tables" not in ctx.verification_data:
            return None
        tbl_name = ctx.verification_data.get("target_table", "")
        status, details = self.evaluate(ctx.verification_data["existing_tables"], tbl_name)
        expected = {"table_exists": True}
        actual = {"table_exists": details.get("exists", False)}
        err_msg = None if status != VerificationStatus.FAILED else f"Target table '{tbl_name}' does not exist in destination catalog"
        return status, details, expected, actual, 0.0, err_msg


class SchemaCompatibilityCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.SCHEMA_COMPATIBILITY
    priority = 90

    @staticmethod
    def evaluate(target_existing_columns: Dict[str, str], expected_columns: Dict[str, str]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        missing_cols: List[str] = []
        type_mismatches: List[Dict[str, Any]] = []
        for col, exp_type in expected_columns.items():
            if col.lower() not in {c.lower() for c in target_existing_columns.keys()}:
                missing_cols.append(col)
        details = {
            "missing_columns": missing_cols,
            "type_mismatches": type_mismatches,
        }
        if not missing_cols and not type_mismatches:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "expected_columns" not in ctx.verification_data:
            return None
        tgt_cols = ctx.verification_data.get("target_columns", {})
        exp_cols = ctx.verification_data.get("expected_columns", {})
        status, details = self.evaluate(tgt_cols, exp_cols)
        err_msg = None if status != VerificationStatus.FAILED else f"Target schema incompatible. Missing columns: {details.get('missing_columns')}"
        return status, details, exp_cols, tgt_cols, 0.0, err_msg


class TransformationSanityCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.TRANSFORMATION_SANITY
    priority = 100

    @staticmethod
    def evaluate(sample_transformed_rows: List[Dict[str, Any]], expected_fields: List[str]) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not sample_transformed_rows:
            return VerificationStatus.PASSED, {"note": "No rows to check"}
        empty_keys = []
        for row in sample_transformed_rows[:20]:
            for field in expected_fields:
                if field not in row:
                    empty_keys.append(field)
        details = {
            "sample_size": len(sample_transformed_rows),
            "missing_fields": list(set(empty_keys)),
        }
        if not empty_keys:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "sample_transformed_rows" not in ctx.verification_data:
            return None
        status, details = self.evaluate(
            ctx.verification_data["sample_transformed_rows"],
            ctx.verification_data.get("expected_fields", []),
        )
        expected = {"sanity_pass": True}
        actual = {"missing_fields": details.get("missing_fields", [])}
        err_msg = None if status != VerificationStatus.FAILED else f"Transformation sanity failed. Missing expected fields: {details.get('missing_fields')}"
        return status, details, expected, actual, 0.0, err_msg


class SampleDataComparisonCheck(BaseVerificationCheck):
    check_type = VerificationCheckType.SAMPLE_DATA_COMPARISON
    priority = 110

    @staticmethod
    def evaluate(
        source_sample: List[Dict[str, Any]],
        target_sample: List[Dict[str, Any]],
        pk_column: str,
        mapped_fields: Dict[str, str],
    ) -> Tuple[VerificationStatus, Dict[str, Any]]:
        if not source_sample or not target_sample:
            return VerificationStatus.PASSED, {"note": "Empty sample sets"}
        target_map = {str(row.get(pk_column)): row for row in target_sample if row.get(pk_column) is not None}
        mismatched_records = 0
        for src_row in source_sample:
            pk_val = str(src_row.get(pk_column))
            tgt_row = target_map.get(pk_val)
            if not tgt_row:
                continue
            for src_col, tgt_col in mapped_fields.items():
                s_val = src_row.get(src_col)
                t_val = tgt_row.get(tgt_col)
                if s_val is not None and t_val is not None:
                    if str(s_val).strip() != str(t_val).strip():
                        mismatched_records += 1
                        break
        details = {
            "compared_records": min(len(source_sample), len(target_sample)),
            "mismatched_sample_rows": mismatched_records,
        }
        if mismatched_records == 0:
            return VerificationStatus.PASSED, details
        return VerificationStatus.FAILED, details

    def execute(self, ctx: VerificationContext):
        if "source_sample" not in ctx.verification_data or "target_sample" not in ctx.verification_data:
            return None
        status, details = self.evaluate(
            ctx.verification_data["source_sample"],
            ctx.verification_data["target_sample"],
            ctx.verification_data.get("pk_column", "id"),
            ctx.verification_data.get("mapped_fields", {}),
        )
        expected = {"sample_matches": True}
        actual = {"mismatches": details.get("mismatched_sample_rows", 0)}
        err_msg = None if status != VerificationStatus.FAILED else f"Sample data value mismatch detected: count={details.get('mismatched_sample_rows')}"
        return status, details, expected, actual, 0.0, err_msg


class VerificationCheckRegistry:
    """Registry maintaining active verification checks. Open for extension."""
    _checks: List[BaseVerificationCheck] = [
        RowCountCheck(),
        RowsProcessedCheck(),
        FailedRowsCheck(),
        DuplicateDetectionCheck(),
        PrimaryKeyIntegrityCheck(),
        ForeignKeyIntegrityCheck(),
        NullabilityCheck(),
        TableExistenceCheck(),
        SchemaCompatibilityCheck(),
        TransformationSanityCheck(),
        SampleDataComparisonCheck(),
    ]

    @classmethod
    def register(cls, check: BaseVerificationCheck) -> None:
        """Register a new verification check strategy."""
        cls._checks.append(check)
        cls._checks.sort(key=lambda c: c.priority)

    @classmethod
    def get_checks(cls) -> List[BaseVerificationCheck]:
        return list(cls._checks)


# =============================================================================
# VerificationEngine (Open/Closed Orchestrator)
# =============================================================================

class VerificationEngine:
    """
    Executes post-migration verification checks across source, target, and ETL metrics.
    Open for extension, closed for modification via VerificationCheckRegistry.
    Maintains 100% backward compatibility for all static check methods.
    """

    # Backward-compatible static delegation facades
    check_row_counts = staticmethod(RowCountCheck.evaluate)
    check_rows_processed = staticmethod(RowsProcessedCheck.evaluate)
    check_failed_rows = staticmethod(FailedRowsCheck.evaluate)
    check_duplicate_detection = staticmethod(DuplicateDetectionCheck.evaluate)
    check_duplicate_records = staticmethod(DuplicateDetectionCheck.evaluate)
    check_primary_key_integrity = staticmethod(PrimaryKeyIntegrityCheck.evaluate)
    check_foreign_key_integrity = staticmethod(ForeignKeyIntegrityCheck.evaluate)
    check_nullability = staticmethod(NullabilityCheck.evaluate)
    check_target_table_existence = staticmethod(TableExistenceCheck.evaluate)
    check_schema_compatibility = staticmethod(SchemaCompatibilityCheck.evaluate)
    check_transformation_sanity = staticmethod(TransformationSanityCheck.evaluate)
    check_sample_data_comparison = staticmethod(SampleDataComparisonCheck.evaluate)

    @classmethod
    async def run_plan_verification(
        cls,
        session: AsyncSession,
        job_id: uuid.UUID,
        step_id: Optional[uuid.UUID] = None,
        policy: Optional[VerificationPolicy] = None,
        verification_data: Optional[Dict[str, Any]] = None,
    ) -> Tuple[VerificationStatus, List[VerificationResult]]:
        """
        Executes configured verification policy against verification metrics and persists results.
        Returns:
            (overall_verdict: VerificationStatus, results: List[VerificationResult])
        """
        pol = policy or DEFAULT_VERIFICATION_POLICY
        v_data = verification_data or {}

        # 1. Fetch job and execution plan
        stmt = (
            select(MigrationJob)
            .where(MigrationJob.id == job_id)
            .options(selectinload(MigrationJob.execution_plan))
        )
        res = await session.execute(stmt)
        job = res.scalar_one_or_none()
        if not job:
            raise ValueError(f"Job '{job_id}' not found for verification.")

        plan_id = job.migration_plan_id
        exec_plan = job.execution_plan

        # Transition job to VERIFYING state if currently RUNNING
        if job.status == ExecutionLifecycle.RUNNING.value:
            job.status = ExecutionLifecycle.VERIFYING.value
            await session.flush()

        results: List[VerificationResult] = []
        now = datetime.now(timezone.utc)

        ctx = VerificationContext(
            job=job,
            exec_plan=exec_plan,
            step_id=step_id,
            policy=pol,
            verification_data=v_data,
            now=now,
        )

        # Iterate over all registered verification checks in priority order (OCP)
        for check in VerificationCheckRegistry.get_checks():
            if check.check_type in pol.enabled_checks:
                check_res = check.execute(ctx)
                if check_res is not None:
                    status, details, exp, act, tol, err_msg = check_res
                    r = VerificationResult(
                        id=uuid.uuid4(),
                        migration_job_id=job.id,
                        execution_plan_id=exec_plan.id if exec_plan else uuid.uuid4(),
                        execution_step_id=step_id,
                        check_type=check.check_type.value,
                        status=status.value,
                        target_table=v_data.get("target_table"),
                        expected=exp,
                        actual=act,
                        tolerance=tol,
                        details=details,
                        error_message=err_msg,
                        created_at=now,
                    )
                    results.append(r)

        # Persist all verification records
        session.add_all(results)
        await session.flush()

        # Compute overall verdict
        has_failed = any(r.status == VerificationStatus.FAILED.value for r in results)
        has_warning = any(r.status == VerificationStatus.WARNING.value for r in results)

        if has_failed:
            overall = VerificationStatus.FAILED
        elif has_warning:
            overall = VerificationStatus.WARNING if pol.allow_warnings else VerificationStatus.FAILED
        else:
            overall = VerificationStatus.PASSED

        # Determine job / plan state based on verification verdict
        if overall == VerificationStatus.PASSED:
            job.status = ExecutionLifecycle.COMPLETED.value
            job.progress = 100.0
            if exec_plan:
                exec_plan.status = ExecutionPlanLifecycle.COMPLETED.value
        elif overall == VerificationStatus.WARNING:
            if pol.allow_warnings:
                job.status = ExecutionLifecycle.COMPLETED.value
                job.progress = 100.0
                if exec_plan:
                    exec_plan.status = ExecutionPlanLifecycle.COMPLETED.value
            else:
                job.status = ExecutionLifecycle.NEEDS_REVIEW.value
                if exec_plan:
                    exec_plan.status = ExecutionPlanLifecycle.NEEDS_REVIEW.value
        else:  # FAILED
            job.status = ExecutionLifecycle.FAILED.value
            if exec_plan:
                exec_plan.status = ExecutionPlanLifecycle.FAILED.value

            # Feed failure into Phase 3 RecoveryRouter
            failed_checks = [r.check_type for r in results if r.status == VerificationStatus.FAILED.value]
            failure = ClassifiedFailure(
                category=FailureCategory.DATA_VALIDATION,
                code="ERR_POST_MIGRATION_VERIFICATION_FAILED",
                message=f"Post-migration verification failed on checks: {', '.join(failed_checks)}",
                retryable=False,
                recoverable=False,
                requires_replan=True,
                requires_user=True,
                severity=FailureSeverity.HIGH,
                domain=FailureDomain.DATABASE_ENGINE,
                context={"failed_checks": failed_checks, "job_id": str(job.id)},
            )
            decision = recovery_router.evaluate(
                failure=failure,
                step_key="verify",
                attempt_count=1,
            )
            logger.warning(
                f"[VerificationCoordinator] Verification failed for job '{job.id}'. Decision: action='{decision.action.value}', reason='{decision.reason}'"
            )

        # Emit verification completion event
        event = ExecutionEvent(
            id=uuid.uuid4(),
            event_id=uuid.uuid4(),
            migration_job_id=job.id,
            migration_plan_id=plan_id,
            event_type=ExecutionEventType.VERIFICATION_COMPLETED.value,
            actor_type="system",
            actor_id="VerificationCoordinator",
            timestamp=datetime.now(timezone.utc),
            payload={
                "verdict": overall.value,
                "checks_count": len(results),
                "has_warnings": has_warning,
                "has_failures": has_failed,
            },
            schema_version=1,
        )
        session.add(event)
        await session.commit()

        # Decoupled Domain Event Publication (Open/Closed Principle)
        try:
            from app.core.events import EventBus, MigrationEvents
            await EventBus.publish(
                MigrationEvents.VERIFICATION_COMPLETED,
                {
                    "job_id": str(job.id),
                    "verdict": overall.value,
                    "checks_count": len(results),
                    "has_warnings": has_warning,
                    "has_failures": has_failed,
                },
            )
        except Exception as bus_err:
            logger.warning(f"EventBus publish notice: {bus_err}")

        return overall, results


class VerificationCoordinator:
    """Coordinator executing post-migration verification workflow (delegates to VerificationEngine)."""
    run_plan_verification = staticmethod(VerificationEngine.run_plan_verification)


__all__ = [
    "VerificationPolicy",
    "DEFAULT_VERIFICATION_POLICY",
    "VerificationContext",
    "BaseVerificationCheck",
    "VerificationCheckRegistry",
    "VerificationEngine",
    "VerificationCoordinator",
    "RowCountCheck",
    "RowsProcessedCheck",
    "FailedRowsCheck",
    "DuplicateDetectionCheck",
    "PrimaryKeyIntegrityCheck",
    "ForeignKeyIntegrityCheck",
    "NullabilityCheck",
    "TableExistenceCheck",
    "SchemaCompatibilityCheck",
    "TransformationSanityCheck",
    "SampleDataComparisonCheck",
]
