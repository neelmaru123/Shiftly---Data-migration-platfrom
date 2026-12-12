"""
Deterministic Recovery Decision Router (Open/Closed Principle).
Evaluates classified failures and execution context through a prioritized chain of recovery rules:
RETRY, RECOVER, REPLAN, ASK_USER, or FAIL.
Enforces hard bounds on agentic loops to prevent infinite replan/retry cycles.
Allows registering custom recovery policies without modifying the router engine.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import logging
from typing import Any, Dict, List, Optional

from app.core.state import (
    FailureCategory,
    FailureDomain,
    FailureSeverity,
    RecoveryDecisionType,
)
from app.modules.execution.failure_taxonomy import (
    ClassifiedFailure,
    RecoveryDecision,
)
from app.modules.execution.retry_policy import DEFAULT_RETRY_POLICY, RetryPolicy

logger = logging.getLogger(__name__)

# Hard Operational Bounds to Prevent Infinite Loops
MAX_RETRIES_PER_STEP = 3
MAX_RECOVERIES_PER_STEP = 2
MAX_REPLANS_PER_JOB = 3
MAX_LLM_CALLS = 5
MAX_TOTAL_RETRY_DURATION_SECONDS = 300.0


@dataclass
class ExecutionRecoveryContext:
    """Encapsulates execution metrics and operational state for recovery decision rules."""
    failure: ClassifiedFailure
    step_type: Optional[str] = None
    step_key: Optional[str] = None
    attempt_count: int = 1
    replan_count: int = 0
    recovery_count: int = 0
    llm_call_count: int = 0
    total_retry_duration: float = 0.0
    is_destructive: bool = False
    table_name: Optional[str] = None
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY


def _build_replan_decision(
    failure: ClassifiedFailure,
    step_key: Optional[str],
    replan_count: int,
    table_name: Optional[str],
) -> RecoveryDecision:
    """Helper to construct standardized agentic replan recovery payload."""
    replan_payload = {
        "step_key": step_key,
        "table_name": table_name,
        "current_replan_count": replan_count,
        "next_replan_count": replan_count + 1,
        "error_category": failure.category.value,
        "error_code": failure.code,
        "error_message": failure.message,
        "context": failure.context,
    }
    return RecoveryDecision(
        action=RecoveryDecisionType.REPLAN,
        classified_failure=failure,
        replan_context=replan_payload,
        reason=f"Failure '{failure.code}' in step '{step_key}' requires autonomous agentic replanning (Attempt {replan_count + 1}/{MAX_REPLANS_PER_JOB}).",
    )


# =============================================================================
# Open/Closed Recovery Rules Architecture
# =============================================================================

class BaseRecoveryRule(ABC):
    """
    Contract for deterministic recovery decision rules.
    Adheres to Single Responsibility Principle (SRP) and Open/Closed Principle (OCP).
    """
    priority: int = 100

    @abstractmethod
    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        """Determines if this rule applies to the given failure and context."""
        pass

    @abstractmethod
    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        """Evaluates the context and returns the authoritative RecoveryDecision."""
        pass


class UserCancellationRecoveryRule(BaseRecoveryRule):
    """Handles immediate execution cancellation requests."""
    priority = 10

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.failure.category == FailureCategory.USER_CANCELLED

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        return RecoveryDecision(
            action=RecoveryDecisionType.FAIL,
            classified_failure=ctx.failure,
            reason="Execution cancelled by user request.",
        )


class OperationalBoundsRecoveryRule(BaseRecoveryRule):
    """Enforces hard loop bounds and circuit breakers to prevent infinite retries/replans."""
    priority = 20

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return (
            ctx.replan_count >= MAX_REPLANS_PER_JOB
            or ctx.llm_call_count >= MAX_LLM_CALLS
            or ctx.recovery_count >= MAX_RECOVERIES_PER_STEP
            or ctx.total_retry_duration >= MAX_TOTAL_RETRY_DURATION_SECONDS
        )

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        if ctx.replan_count >= MAX_REPLANS_PER_JOB or ctx.llm_call_count >= MAX_LLM_CALLS:
            return RecoveryDecision(
                action=RecoveryDecisionType.ASK_USER if ctx.failure.requires_user else RecoveryDecisionType.FAIL,
                classified_failure=ctx.failure,
                user_prompt={
                    "title": "Maximum Replans Reached",
                    "question": f"Automated AI replanning failed after {ctx.replan_count} attempts. Please review the schema error manually.",
                    "suggested_action": "manual_review",
                    "options": [
                        {"id": "abort", "label": "Abort Migration", "action": "fail"},
                        {"id": "retry_manual", "label": "Edit Plan Manually & Retry", "action": "manual_edit"},
                    ],
                },
                reason=f"Max automated replan limit ({MAX_REPLANS_PER_JOB}) or LLM limit ({MAX_LLM_CALLS}) reached.",
            )

        if ctx.recovery_count >= MAX_RECOVERIES_PER_STEP:
            return RecoveryDecision(
                action=RecoveryDecisionType.FAIL,
                classified_failure=ctx.failure,
                reason=f"Max agent failover/recovery attempts ({MAX_RECOVERIES_PER_STEP}) exceeded for step '{ctx.step_key}'.",
            )

        return RecoveryDecision(
            action=RecoveryDecisionType.FAIL,
            classified_failure=ctx.failure,
            reason=f"Cumulative retry duration exceeded limit of {MAX_TOTAL_RETRY_DURATION_SECONDS}s.",
        )


class DestructiveSafetyRecoveryRule(BaseRecoveryRule):
    """Guards against automated retries on destructive operations without explicit confirmation."""
    priority = 30

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.is_destructive or ctx.retry_policy.is_destructive_operation(ctx.failure.message, ctx.step_type or "")

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        return RecoveryDecision(
            action=RecoveryDecisionType.ASK_USER,
            classified_failure=ctx.failure,
            user_prompt={
                "title": "Destructive Action Requires Confirmation",
                "question": f"A failure occurred during a destructive operation on table '{ctx.table_name or 'target'}'. Blind retry is disabled.",
                "suggested_action": "user_confirmation",
                "options": [
                    {"id": "truncate_and_proceed", "label": "Clean Target & Retry", "action": "retry"},
                    {"id": "abort", "label": "Abort Execution", "action": "fail"},
                ],
            },
            reason="Destructive operation safety guard requires explicit user confirmation.",
        )


class HumanInterventionRecoveryRule(BaseRecoveryRule):
    """Handles errors that strictly require human intervention (auth, invalid credentials, infeasible plan)."""
    priority = 40

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.failure.requires_user or ctx.failure.category in {
            FailureCategory.AUTHENTICATION,
            FailureCategory.AUTHORIZATION,
            FailureCategory.PLAN_INFEASIBLE,
        }

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        prompt_data = {
            "title": f"User Input Required: {ctx.failure.category.value.replace('_', ' ').title()}",
            "question": ctx.failure.message,
            "suggested_action": "user_intervention",
            "options": [
                {"id": "replan", "label": "Replan Migration", "action": "replan"},
                {"id": "retry", "label": "Retry with Updated Config", "action": "retry"},
                {"id": "abort", "label": "Abort Job", "action": "fail"},
            ],
        }
        return RecoveryDecision(
            action=RecoveryDecisionType.ASK_USER,
            classified_failure=ctx.failure,
            user_prompt=prompt_data,
            reason=f"Category '{ctx.failure.category.value}' requires user intervention.",
        )


class AgentFailoverRecoveryRule(BaseRecoveryRule):
    """Handles agent crash or disconnect with safe checkpoint resumption."""
    priority = 50

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.failure.category in {FailureCategory.AGENT_LOST, FailureCategory.AGENT_CRASH} or ctx.failure.recoverable

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        return RecoveryDecision(
            action=RecoveryDecisionType.RECOVER,
            classified_failure=ctx.failure,
            reason="Agent disconnect/crash detected; eligible for safe step reassignment and checkpoint resume.",
        )


class TransientRetryRecoveryRule(BaseRecoveryRule):
    """Handles transient retryable failures with exponential backoff calculation."""
    priority = 60

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.failure.retryable

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        if ctx.attempt_count < MAX_RETRIES_PER_STEP:
            delay = ctx.retry_policy.compute_backoff_delay(ctx.attempt_count)
            return RecoveryDecision(
                action=RecoveryDecisionType.RETRY,
                classified_failure=ctx.failure,
                delay_seconds=delay,
                reason=f"Transient failure '{ctx.failure.category.value}' eligible for retry with backoff {delay}s (Attempt {ctx.attempt_count + 1}/{MAX_RETRIES_PER_STEP}).",
            )
        else:
            # If retries exhausted but requires replan, fallback to replan
            if ctx.failure.requires_replan and ctx.replan_count < MAX_REPLANS_PER_JOB:
                return _build_replan_decision(ctx.failure, ctx.step_key, ctx.replan_count, ctx.table_name)
            return RecoveryDecision(
                action=RecoveryDecisionType.FAIL,
                classified_failure=ctx.failure,
                reason=f"Max retry attempts ({MAX_RETRIES_PER_STEP}) exhausted for '{ctx.failure.code}'.",
            )


class AgenticReplanningRecoveryRule(BaseRecoveryRule):
    """Handles schema drift, type cast mismatch, constraint violations, and AST errors via LLM replan."""
    priority = 70

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return ctx.failure.requires_replan or ctx.failure.category in {
            FailureCategory.SCHEMA_CHANGED,
            FailureCategory.SOURCE_SCHEMA_MISMATCH,
            FailureCategory.TARGET_SCHEMA_MISMATCH,
            FailureCategory.PLAN_INVALID,
            FailureCategory.TRANSFORMATION_ERROR,
            FailureCategory.CONSTRAINT_VIOLATION,
            FailureCategory.DATA_VALIDATION,
        }

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        if ctx.replan_count < MAX_REPLANS_PER_JOB:
            return _build_replan_decision(ctx.failure, ctx.step_key, ctx.replan_count, ctx.table_name)
        else:
            return RecoveryDecision(
                action=RecoveryDecisionType.FAIL,
                classified_failure=ctx.failure,
                reason=f"Replan attempt limit ({MAX_REPLANS_PER_JOB}) reached for schema/plan failure.",
            )


class DefaultFailureRecoveryRule(BaseRecoveryRule):
    """Default fallback when no other recovery strategy applies."""
    priority = 999

    def can_handle(self, ctx: ExecutionRecoveryContext) -> bool:
        return True

    def evaluate(self, ctx: ExecutionRecoveryContext) -> RecoveryDecision:
        return RecoveryDecision(
            action=RecoveryDecisionType.FAIL,
            classified_failure=ctx.failure,
            reason=f"Unrecoverable error in step '{ctx.step_key}': {ctx.failure.message}",
        )


# =============================================================================
# RecoveryRouter (Open/Closed Orchestrator)
# =============================================================================

class RecoveryRouter:
    """
    Deterministic decision layer for execution errors.
    Open for extension, closed for modification via prioritized recovery rules.
    """

    def __init__(
        self,
        retry_policy: Optional[RetryPolicy] = None,
        rules: Optional[List[BaseRecoveryRule]] = None,
    ):
        self.retry_policy = retry_policy or DEFAULT_RETRY_POLICY
        self._rules: List[BaseRecoveryRule] = rules if rules is not None else [
            UserCancellationRecoveryRule(),
            OperationalBoundsRecoveryRule(),
            DestructiveSafetyRecoveryRule(),
            HumanInterventionRecoveryRule(),
            AgentFailoverRecoveryRule(),
            TransientRetryRecoveryRule(),
            AgenticReplanningRecoveryRule(),
            DefaultFailureRecoveryRule(),
        ]
        self._rules.sort(key=lambda r: r.priority)

    def register_rule(self, rule: BaseRecoveryRule) -> None:
        """Register a custom recovery rule into the decision pipeline."""
        self._rules.append(rule)
        self._rules.sort(key=lambda r: r.priority)

    def _build_replan_decision(
        self,
        failure: ClassifiedFailure,
        step_key: Optional[str],
        replan_count: int,
        table_name: Optional[str],
    ) -> RecoveryDecision:
        """Backward-compatible helper method."""
        return _build_replan_decision(failure, step_key, replan_count, table_name)

    def evaluate(
        self,
        failure: ClassifiedFailure,
        step_type: Optional[str] = None,
        step_key: Optional[str] = None,
        attempt_count: int = 1,
        replan_count: int = 0,
        recovery_count: int = 0,
        llm_call_count: int = 0,
        total_retry_duration: float = 0.0,
        is_destructive: bool = False,
        table_name: Optional[str] = None,
    ) -> RecoveryDecision:
        """
        Determines the single authoritative recovery action by delegating
        to the prioritized recovery rules pipeline.
        """
        logger.info(
            f"[RecoveryRouter] Evaluating failure category='{failure.category.value}', code='{failure.code}', "
            f"step='{step_key}', attempt={attempt_count}/{MAX_RETRIES_PER_STEP}, "
            f"replan={replan_count}/{MAX_REPLANS_PER_JOB}, recovery={recovery_count}/{MAX_RECOVERIES_PER_STEP}"
        )

        ctx = ExecutionRecoveryContext(
            failure=failure,
            step_type=step_type,
            step_key=step_key,
            attempt_count=attempt_count,
            replan_count=replan_count,
            recovery_count=recovery_count,
            llm_call_count=llm_call_count,
            total_retry_duration=total_retry_duration,
            is_destructive=is_destructive,
            table_name=table_name,
            retry_policy=self.retry_policy,
        )

        for rule in self._rules:
            if rule.can_handle(ctx):
                return rule.evaluate(ctx)

        return DefaultFailureRecoveryRule().evaluate(ctx)


recovery_router = RecoveryRouter()

__all__ = [
    "RecoveryRouter",
    "recovery_router",
    "BaseRecoveryRule",
    "ExecutionRecoveryContext",
    "UserCancellationRecoveryRule",
    "OperationalBoundsRecoveryRule",
    "DestructiveSafetyRecoveryRule",
    "HumanInterventionRecoveryRule",
    "AgentFailoverRecoveryRule",
    "TransientRetryRecoveryRule",
    "AgenticReplanningRecoveryRule",
    "DefaultFailureRecoveryRule",
    "MAX_RETRIES_PER_STEP",
    "MAX_RECOVERIES_PER_STEP",
    "MAX_REPLANS_PER_JOB",
    "MAX_LLM_CALLS",
    "MAX_TOTAL_RETRY_DURATION_SECONDS",
]
