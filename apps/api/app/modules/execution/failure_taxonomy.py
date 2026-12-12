"""
Centralized Failure Taxonomy and Classification Engine (Open/Closed Principle).
Defines unified error classifications, severity levels, error domains, and deterministic
pluggable rule-based failure parsing for LLM infrastructure, LLM outputs, database operations, and agent execution.
"""

from abc import ABC, abstractmethod
from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Optional, Type, Union
from pydantic import BaseModel, ConfigDict, Field

from app.core.state import (
    FailureCategory,
    FailureDomain,
    FailureSeverity,
    RecoveryDecisionType,
)

logger = logging.getLogger(__name__)


class ClassifiedFailure(BaseModel):
    """
    Structured, standardized failure representation containing actionable metadata.
    Avoids ad-hoc string matching across control-plane and agent components.
    """
    model_config = ConfigDict(from_attributes=True)

    category: FailureCategory
    code: str
    message: str
    retryable: bool
    recoverable: bool
    requires_replan: bool
    requires_user: bool
    severity: FailureSeverity
    domain: FailureDomain
    context: Dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category.value,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "recoverable": self.recoverable,
            "requires_replan": self.requires_replan,
            "requires_user": self.requires_user,
            "severity": self.severity.value,
            "domain": self.domain.value,
            "context": self.context,
            "timestamp": self.timestamp.isoformat(),
        }


class RecoveryDecision(BaseModel):
    """
    Deterministic decision outcome computed by RecoveryRouter.
    """
    model_config = ConfigDict(from_attributes=True)

    action: RecoveryDecisionType
    classified_failure: ClassifiedFailure
    delay_seconds: float = 0.0
    replan_context: Optional[Dict[str, Any]] = None
    user_prompt: Optional[Dict[str, Any]] = None
    reason: str


# =============================================================================
# Open/Closed Failure Classification Rules Architecture
# =============================================================================

class BaseFailureClassificationRule(ABC):
    """
    Abstract Base Class for pluggable failure classification rules.
    Open for extension: new error categories or dialect exceptions can be added
    by registering a new rule without modifying the core classifier.
    """
    priority: int = 100

    @abstractmethod
    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        """Determines if this rule applies to the given exception."""
        pass

    @abstractmethod
    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        """Transforms the matched exception into a structured ClassifiedFailure."""
        pass


class LLMInfraClassificationRule(BaseFailureClassificationRule):
    priority = 10

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        t_lower = exc_type.lower()
        m_lower = exc_msg.lower()
        llm_infra_types = ["ratelimiterror", "apiconnectionerror", "apitimeouterror", "serviceunavailableerror", "resourceexhausted"]
        if any(k in t_lower for k in llm_infra_types):
            return True
        if "openai" in t_lower or "anthropic" in t_lower or "google.api" in t_lower:
            if "rate limit" in m_lower or "503" in m_lower or "504" in m_lower or "quota exceeded" in m_lower:
                return True
        return False

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        m_lower = exc_msg.lower()
        if "rate limit" in m_lower or "quota" in m_lower or "429" in m_lower:
            return ClassifiedFailure(
                category=FailureCategory.RESOURCE_EXHAUSTION,
                code="ERR_LLM_RATE_LIMIT",
                message="LLM API rate limit or quota exceeded. Retry with backoff.",
                retryable=True,
                recoverable=False,
                requires_replan=False,
                requires_user=False,
                severity=FailureSeverity.MEDIUM,
                domain=FailureDomain.LLM_INFRASTRUCTURE,
                context=ctx,
            )
        return ClassifiedFailure(
            category=FailureCategory.TRANSIENT_NETWORK,
            code="ERR_LLM_SERVICE_UNAVAILABLE",
            message=f"LLM infrastructure connection failure: {exc_msg}",
            retryable=True,
            recoverable=False,
            requires_replan=False,
            requires_user=False,
            severity=FailureSeverity.HIGH,
            domain=FailureDomain.LLM_INFRASTRUCTURE,
            context=ctx,
        )


class LLMOutputClassificationRule(BaseFailureClassificationRule):
    priority = 20

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        t_lower = exc_type.lower()
        m_lower = exc_msg.lower()
        if ctx.get("domain") == "llm_output":
            return True
        output_err_types = ["outputparserexception", "jsondecodeerror", "validationerror"]
        if any(k in t_lower for k in output_err_types) and ("ast" in m_lower or "plan" in m_lower or "transformation" in m_lower or "schema" in m_lower):
            return True
        if "invalid plan ast" in m_lower or "missing required field in plan" in m_lower or "plan infeasible" in m_lower:
            return True
        return False

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        if "infeasible" in exc_msg.lower():
            return ClassifiedFailure(
                category=FailureCategory.PLAN_INFEASIBLE,
                code="ERR_LLM_PLAN_INFEASIBLE",
                message=f"Plan generated by LLM was determined to be structurally infeasible: {exc_msg}",
                retryable=False,
                recoverable=False,
                requires_replan=True,
                requires_user=True,
                severity=FailureSeverity.HIGH,
                domain=FailureDomain.LLM_OUTPUT_VALIDATION,
                context=ctx,
            )
        return ClassifiedFailure(
            category=FailureCategory.PLAN_INVALID,
            code="ERR_LLM_INVALID_AST",
            message=f"LLM generated invalid AST blueprint: {exc_msg}",
            retryable=False,
            recoverable=False,
            requires_replan=True,
            requires_user=False,
            severity=FailureSeverity.MEDIUM,
            domain=FailureDomain.LLM_OUTPUT_VALIDATION,
            context=ctx,
        )


class AuthSecurityClassificationRule(BaseFailureClassificationRule):
    priority = 30

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        t_lower = exc_type.lower()
        m_lower = exc_msg.lower()
        auth_keywords = ["authenticationerror", "permissionerror", "invalidpassword", "accessdenied", "access denied", "password authentication failed", "auth_failed", "unauthorized", "401", "403"]
        return any(k in t_lower or k in m_lower for k in auth_keywords)

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        is_authz = "permission" in exc_msg.lower() or "access denied" in exc_msg.lower() or "403" in exc_msg.lower()
        category = FailureCategory.AUTHORIZATION if is_authz else FailureCategory.AUTHENTICATION
        code = "ERR_DB_AUTHORIZATION_DENIED" if is_authz else "ERR_DB_AUTHENTICATION_FAILED"
        return ClassifiedFailure(
            category=category,
            code=code,
            message=f"Database authentication or permission denied: {exc_msg}",
            retryable=False,
            recoverable=False,
            requires_replan=False,
            requires_user=True,
            severity=FailureSeverity.CRITICAL,
            domain=FailureDomain.SECURITY_AUTH,
            context=ctx,
        )


class SchemaMismatchClassificationRule(BaseFailureClassificationRule):
    priority = 40

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        schema_patterns = [
            "42p01", "42703", "undefinedtable", "undefinedcolumn",
            "table does not exist", "column does not exist", "unknown table", "unknown column",
            "schema_mismatch", "schema drift", "source column dropped", "no such table", "no such column",
            "invalid column name", "has no column", "does not have a column", "undefined table", "undefined column"
        ]
        if any(p in m_lower or p in t_lower for p in schema_patterns):
            return True
        if "does not exist" in m_lower and any(k in m_lower for k in ("column", "table", "relation", "schema")):
            return True
        if "not found" in m_lower and any(k in m_lower for k in ("column", "table", "schema", "relation")):
            return True
        return False

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        m_lower = exc_msg.lower()
        if "source" in m_lower:
            category = FailureCategory.SOURCE_SCHEMA_MISMATCH
            code = "ERR_SOURCE_SCHEMA_MISMATCH"
        elif "target" in m_lower:
            category = FailureCategory.TARGET_SCHEMA_MISMATCH
            code = "ERR_TARGET_SCHEMA_MISMATCH"
        else:
            category = FailureCategory.SCHEMA_CHANGED
            code = "ERR_SCHEMA_DRIFT_DETECTED"

        return ClassifiedFailure(
            category=category,
            code=code,
            message=f"Database schema discrepancy detected: {exc_msg}",
            retryable=False,
            recoverable=False,
            requires_replan=True,
            requires_user=False,
            severity=FailureSeverity.HIGH,
            domain=FailureDomain.MIGRATION_EXECUTION,
            context=ctx,
        )


class ConstraintViolationClassificationRule(BaseFailureClassificationRule):
    priority = 50

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        constraint_patterns = [
            "23505", "23503", "23502", "22001", "22p02",
            "uniqueviolation", "foreignkeyviolation", "notnullviolation", "integrityerror",
            "duplicate key", "violates foreign key", "null value in column", "string data right truncation",
            "invalid input syntax for type", "conversion failed", "type mismatch"
        ]
        return any(p in m_lower or p in t_lower for p in constraint_patterns)

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        m_lower = exc_msg.lower()
        if "syntax for type" in m_lower or "conversion failed" in m_lower or "type mismatch" in m_lower:
            category = FailureCategory.TRANSFORMATION_ERROR
            code = "ERR_DATA_TRANSFORMATION_TYPE_CAST"
            requires_replan = True
        elif "null value" in m_lower or "notnullviolation" in m_lower or "23502" in m_lower:
            category = FailureCategory.DATA_VALIDATION
            code = "ERR_NOT_NULL_CONSTRAINT"
            requires_replan = True
        else:
            category = FailureCategory.CONSTRAINT_VIOLATION
            code = "ERR_TARGET_CONSTRAINT_VIOLATION"
            requires_replan = True

        return ClassifiedFailure(
            category=category,
            code=code,
            message=f"Target constraint or data validation failed: {exc_msg}",
            retryable=False,
            recoverable=False,
            requires_replan=requires_replan,
            requires_user=False,
            severity=FailureSeverity.HIGH,
            domain=FailureDomain.DATABASE_ENGINE,
            context=ctx,
        )


class NetworkTimeoutClassificationRule(BaseFailureClassificationRule):
    priority = 60

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        net_patterns = [
            "timeouterror", "connectionerror", "connectionrefused", "connecttimeout", "readtimeout",
            "connectionreseterror", "connectionreset", "econnreset",
            "could not connect", "connection timed out", "connection reset", "network is unreachable",
            "name or service not known", "getaddrinfofailed", "failed to connect", "08006", "08001",
            "57014", "statement timeout", "lock timeout", "deadlock detected", "operationalerror"
        ]
        return any(p in m_lower or p in t_lower for p in net_patterns)

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        if "timeout" in m_lower or "timeout" in t_lower or "57014" in m_lower:
            category = FailureCategory.TIMEOUT
            code = "ERR_OPERATION_TIMEOUT"
        elif "deadlock" in m_lower or "lock" in m_lower:
            category = FailureCategory.TRANSIENT_DATABASE
            code = "ERR_DB_LOCK_CONTENTION"
        elif "source" in m_lower and ("connect" in m_lower or "unreachable" in m_lower or "refused" in m_lower or "unavailable" in m_lower):
            category = FailureCategory.SOURCE_UNAVAILABLE
            code = "ERR_SOURCE_DB_UNAVAILABLE"
        elif "target" in m_lower and ("connect" in m_lower or "unreachable" in m_lower or "refused" in m_lower or "unavailable" in m_lower):
            category = FailureCategory.TARGET_UNAVAILABLE
            code = "ERR_TARGET_DB_UNAVAILABLE"
        else:
            category = FailureCategory.TRANSIENT_NETWORK
            code = "ERR_NETWORK_CONNECTION_DROPPED"

        return ClassifiedFailure(
            category=category,
            code=code,
            message=f"Transient connection or timeout failure: {exc_msg}",
            retryable=True,
            recoverable=False,
            requires_replan=False,
            requires_user=False,
            severity=FailureSeverity.MEDIUM,
            domain=FailureDomain.MIGRATION_EXECUTION,
            context=ctx,
        )


class ResourceExhaustionClassificationRule(BaseFailureClassificationRule):
    priority = 70

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        res_patterns = ["outofmemory", "memoryerror", "disk full", "no space left on device", "resourceexhausted"]
        return any(p in m_lower or p in t_lower for p in res_patterns)

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        return ClassifiedFailure(
            category=FailureCategory.RESOURCE_EXHAUSTION,
            code="ERR_RESOURCE_EXHAUSTION",
            message=f"System resource exhaustion: {exc_msg}",
            retryable=False,
            recoverable=False,
            requires_replan=False,
            requires_user=True,
            severity=FailureSeverity.CRITICAL,
            domain=FailureDomain.DATABASE_ENGINE,
            context=ctx,
        )


class AgentCrashClassificationRule(BaseFailureClassificationRule):
    priority = 80

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        m_lower = exc_msg.lower()
        t_lower = exc_type.lower()
        crash_patterns = [
            "agent lost", "agent crash", "agent heartbeat", "heartbeat ceased", "heartbeat timed out", "heartbeat missed",
            "agent disconnected", "container terminated", "agentheartbeattimeout"
        ]
        return any(p in m_lower or p in t_lower for p in crash_patterns)

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        is_lost = "lost" in exc_msg.lower() or "heartbeat" in exc_msg.lower()
        category = FailureCategory.AGENT_LOST if is_lost else FailureCategory.AGENT_CRASH
        code = "ERR_AGENT_HEARTBEAT_LOST" if is_lost else "ERR_AGENT_PROCESS_CRASHED"
        return ClassifiedFailure(
            category=category,
            code=code,
            message=f"Docker execution agent failure: {exc_msg}",
            retryable=False,
            recoverable=True,
            requires_replan=False,
            requires_user=False,
            severity=FailureSeverity.HIGH,
            domain=FailureDomain.SYSTEM_ORCHESTRATION,
            context=ctx,
        )


class UserCancelledClassificationRule(BaseFailureClassificationRule):
    priority = 90

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        return "cancel" in exc_type.lower() or "cancelled" in exc_msg.lower()

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        return ClassifiedFailure(
            category=FailureCategory.USER_CANCELLED,
            code="ERR_USER_CANCELLED",
            message=exc_msg or "Execution was cancelled by user.",
            retryable=False,
            recoverable=False,
            requires_replan=False,
            requires_user=False,
            severity=FailureSeverity.LOW,
            domain=FailureDomain.SYSTEM_ORCHESTRATION,
            context=ctx,
        )


class DefaultUnknownClassificationRule(BaseFailureClassificationRule):
    priority = 999

    def matches(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> bool:
        return True

    def classify(self, exc: Exception, exc_type: str, exc_msg: str, ctx: Dict[str, Any]) -> ClassifiedFailure:
        return ClassifiedFailure(
            category=FailureCategory.UNKNOWN,
            code="ERR_UNKNOWN_EXECUTION_FAILURE",
            message=exc_msg or f"Unhandled {exc_type} error.",
            retryable=False,
            recoverable=False,
            requires_replan=False,
            requires_user=False,
            severity=FailureSeverity.HIGH,
            domain=FailureDomain.MIGRATION_EXECUTION,
            context=ctx,
        )


# =============================================================================
# FailureClassifier (Open/Closed Orchestrator)
# =============================================================================

class FailureClassifier:
    """
    Deterministic rule-based failure classifier.
    Open for extension, closed for modification via pluggable rule pipeline.
    """

    _rules: List[BaseFailureClassificationRule] = [
        LLMInfraClassificationRule(),
        LLMOutputClassificationRule(),
        AuthSecurityClassificationRule(),
        SchemaMismatchClassificationRule(),
        ConstraintViolationClassificationRule(),
        NetworkTimeoutClassificationRule(),
        ResourceExhaustionClassificationRule(),
        AgentCrashClassificationRule(),
        UserCancelledClassificationRule(),
        DefaultUnknownClassificationRule(),
    ]

    @classmethod
    def register_rule(cls, rule: BaseFailureClassificationRule) -> None:
        """Register a new classification rule at its defined priority."""
        cls._rules.append(rule)
        cls._rules.sort(key=lambda r: r.priority)

    @classmethod
    def classify(
        cls,
        error: Any,
        step_type: Optional[str] = None,
        step_key: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> ClassifiedFailure:
        """Convenience method that accepts Exception or string and classifies it."""
        ctx = dict(context or {})
        if step_type:
            ctx["step_type"] = step_type
        if step_key:
            ctx["step_key"] = step_key

        if isinstance(error, Exception):
            return cls.classify_exception(error, context=ctx)
        return cls.classify_error_payload(error_type="MigrationExecutionError", error_message=str(error), context=ctx)

    @classmethod
    def classify_exception(
        cls,
        exc: Exception,
        context: Optional[Dict[str, Any]] = None,
    ) -> ClassifiedFailure:
        """Classifies a Python exception instance through the ordered rule pipeline."""
        ctx = dict(context or {})
        exc_type = type(exc).__name__
        exc_msg = str(exc)
        ctx["exception_type"] = exc_type

        for rule in cls._rules:
            if rule.matches(exc, exc_type, exc_msg, ctx):
                return rule.classify(exc, exc_type, exc_msg, ctx)

        # Defensive fallback if no rules matched
        return DefaultUnknownClassificationRule().classify(exc, exc_type, exc_msg, ctx)

    @classmethod
    def classify_error_payload(
        cls,
        error_type: Optional[str],
        error_message: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> ClassifiedFailure:
        """Classifies an error reported as error_type and error_message strings."""
        ctx = dict(context or {})
        err_type_str = str(error_type or "UnknownError").strip()
        err_msg = str(error_message or "").strip()
        ctx["reported_error_type"] = err_type_str

        class SyntheticError(Exception):
            pass
        SyntheticError.__name__ = err_type_str

        return cls.classify_exception(SyntheticError(err_msg), context=ctx)
