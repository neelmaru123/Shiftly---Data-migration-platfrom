"""
Centralized Domain Event Bus for asynchronous lifecycle decoupling (Open/Closed Principle).
Allows external plugins, notification systems (Slack/PagerDuty), telemetry sinks, and audit loggers
to observe migration events without modifying execution or verification services.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import logging
from typing import Any, Callable, Dict, List, Union

logger = logging.getLogger(__name__)


# Standard Migration Lifecycle Event Types
class MigrationEvents:
    JOB_STARTED = "migration.job.started"
    JOB_COMPLETED = "migration.job.completed"
    JOB_FAILED = "migration.job.failed"
    STEP_STARTED = "migration.step.started"
    STEP_COMPLETED = "migration.step.completed"
    STEP_FAILED = "migration.step.failed"
    VERIFICATION_COMPLETED = "migration.verification.completed"
    PLAN_APPROVED = "migration.plan.approved"
    PLAN_REPLANNED = "migration.plan.replanned"


@dataclass
class DomainEvent:
    """Standardized event envelope passed to event subscribers."""
    event_type: str
    payload: Dict[str, Any]
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class EventBus:
    """
    Decoupled Pub/Sub Event Bus.
    Supports both synchronous and asynchronous event handlers.
    Adheres to Open/Closed Principle: subscribers can attach dynamically without touching publishers.
    """

    _subscribers: Dict[str, List[Callable]] = {}

    @classmethod
    def subscribe(cls, event_type: str, handler: Callable) -> None:
        """Register a subscriber callback for a specific event type or wildcard '*'."""
        if event_type not in cls._subscribers:
            cls._subscribers[event_type] = []
        if handler not in cls._subscribers[event_type]:
            cls._subscribers[event_type].append(handler)

    @classmethod
    def unsubscribe(cls, event_type: str, handler: Callable) -> None:
        """Remove a subscriber callback."""
        if event_type in cls._subscribers and handler in cls._subscribers[event_type]:
            cls._subscribers[event_type].remove(handler)

    @classmethod
    def clear(cls) -> None:
        """Clears all registered subscribers (useful for testing)."""
        cls._subscribers.clear()

    @classmethod
    async def publish(cls, event: Union[DomainEvent, str], payload: Optional[Dict[str, Any]] = None) -> None:
        """
        Publishes an event to all registered subscribers.
        Executes async handlers via await and sync handlers directly.
        """
        if isinstance(event, str):
            domain_event = DomainEvent(event_type=event, payload=payload or {})
        else:
            domain_event = event

        handlers = list(cls._subscribers.get(domain_event.event_type, []))
        wildcard_handlers = list(cls._subscribers.get("*", []))
        all_handlers = handlers + wildcard_handlers

        for handler in all_handlers:
            try:
                if inspect.iscoroutinefunction(handler):
                    await handler(domain_event)
                else:
                    handler(domain_event)
            except Exception as exc:
                logger.warning(
                    f"[EventBus] Error in subscriber '{getattr(handler, '__name__', str(handler))}' "
                    f"handling event '{domain_event.event_type}': {exc}",
                    exc_info=True,
                )

