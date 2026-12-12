"""
Subscription Domain Application Services (Open/Closed Principle)
Handles entitlement evaluation, quota validation, default provisioning, and plan switching.
"""

from abc import ABC, abstractmethod
import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional
import uuid
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.redis_client import get_redis_client
from app.modules.agents.agents_models import Agent
from app.modules.sources.sources_models import DataSource
from app.modules.subscriptions.subscriptions_models import SubscriptionPlan, UserSubscription

logger = logging.getLogger(__name__)

# Fast in-process memory cache fallback to avoid blocking when Redis is unavailable/offline
_memory_entitlements_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

DEFAULT_PLANS = [
    {
        "name": "Starter / Free",
        "slug": "free",
        "description": "Essential migration capabilities for single-database upgrades and evaluation.",
        "max_sources_per_agent": 1,
        "max_total_sources": 3,
        "allowed_source_types": ["postgresql", "mysql"],
        "can_use_custom_topology": False,
        "is_default": True,
        "is_active": True,
    },
    {
        "name": "Growth / Standard",
        "slug": "growth",
        "description": "Dual-source consolidation for synchronizing two relational databases into one target.",
        "max_sources_per_agent": 2,
        "max_total_sources": 6,
        "allowed_source_types": ["postgresql", "mysql", "mssql", "oracle"],
        "can_use_custom_topology": False,
        "is_default": False,
        "is_active": True,
    },
    {
        "name": "Pro / Multi-Source",
        "slug": "pro",
        "description": "Advanced multi-database consolidation with support for MongoDB, SQLite, and analytical file types.",
        "max_sources_per_agent": 3,
        "max_total_sources": 15,
        "allowed_source_types": ["postgresql", "mysql", "mssql", "oracle", "mongodb", "csv", "excel", "parquet"],
        "can_use_custom_topology": False,
        "is_default": False,
        "is_active": True,
    },
    {
        "name": "Enterprise Custom",
        "slug": "enterprise",
        "description": "Unlimited source aggregation topology and full access to all supported database dialects.",
        "max_sources_per_agent": 100,
        "max_total_sources": 100,
        "allowed_source_types": ["*"],
        "can_use_custom_topology": True,
        "is_default": False,
        "is_active": True,
    },
]


# =============================================================================
# Open/Closed Subscription Entitlement Rules
# =============================================================================

class BaseEntitlementRule(ABC):
    """Abstract Base Class for entitlement quota evaluation rules (OCP)."""
    priority: int = 100

    @abstractmethod
    async def evaluate(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        pass


class SubscriptionActiveRule(BaseEntitlementRule):
    """Verifies that the user's subscription is currently active."""
    priority = 10

    async def evaluate(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        if entitlements["status"] != "active":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "SUBSCRIPTION_INACTIVE",
                    "message": f"Your subscription status is '{entitlements['status']}'. Please reactivate to configure databases.",
                },
            )


class AgentSourceLimitRule(BaseEntitlementRule):
    """Enforces Dimension 1: max source databases permitted per agent."""
    priority = 20

    async def evaluate(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        max_per_agent = entitlements["max_sources_per_agent"]
        source_count = len(source_items)

        if existing_agent_id is not None:
            stmt_existing = (
                select(func.count(DataSource.id))
                .where(
                    DataSource.agent_id == existing_agent_id,
                    DataSource.role.in_(["source", "both"]),
                )
            )
            res_existing = await session.execute(stmt_existing)
            agent_existing_count = res_existing.scalar() or 0
            if agent_existing_count + source_count > max_per_agent:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error_code": "PLAN_SOURCE_LIMIT_EXCEEDED",
                        "message": (
                            f"Your active plan ({entitlements['plan_name']}) allows at most {max_per_agent} "
                            f"source database(s) per agent. This agent already has {agent_existing_count}."
                        ),
                        "max_allowed": max_per_agent,
                        "current_count": agent_existing_count,
                        "requested_addition": source_count,
                        "plan": entitlements["plan_slug"],
                    },
                )
        else:
            if source_count > max_per_agent:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error_code": "PLAN_SOURCE_LIMIT_EXCEEDED",
                        "message": (
                            f"Your active plan ({entitlements['plan_name']}) allows at most {max_per_agent} "
                            f"source database(s) per agent. You selected {source_count}."
                        ),
                        "max_allowed": max_per_agent,
                        "requested_count": source_count,
                        "plan": entitlements["plan_slug"],
                    },
                )


class EngineTypeGatingRule(BaseEntitlementRule):
    """Enforces Dimension 2: source database engine dialects permitted on active plan."""
    priority = 30

    async def evaluate(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        allowed_types = [t.lower().strip() for t in entitlements["allowed_source_types"]]
        is_wildcard = "*" in allowed_types
        for s in source_items:
            stype = getattr(s, "type", "").lower().strip()
            if not is_wildcard and stype not in allowed_types:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "error_code": "SOURCE_TYPE_NOT_PERMITTED",
                        "message": (
                            f"Database engine '{stype}' is not permitted under your current plan ({entitlements['plan_name']}). "
                            f"Allowed engines: {', '.join(allowed_types)}."
                        ),
                        "disallowed_type": stype,
                        "allowed_types": allowed_types,
                        "plan": entitlements["plan_slug"],
                    },
                )


class AccountTotalSourceLimitRule(BaseEntitlementRule):
    """Enforces Dimension 1 account-wide total source databases quota."""
    priority = 40

    async def evaluate(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        max_total = entitlements["max_total_sources"]
        source_count = len(source_items)
        current_total = entitlements["current_sources_count"]
        if current_total + source_count > max_total:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "ACCOUNT_TOTAL_SOURCE_LIMIT_EXCEEDED",
                    "message": (
                        f"Your account limit of {max_total} total source databases has been reached. "
                        f"Currently using {current_total}. Cannot add {source_count} more."
                    ),
                    "max_total_sources": max_total,
                    "current_sources": current_total,
                    "plan": entitlements["plan_slug"],
                },
            )


class EntitlementQuotaPolicy:
    """Ordered pipeline of entitlement quota checks. Open for extension."""
    _rules: List[BaseEntitlementRule] = [
        SubscriptionActiveRule(),
        AgentSourceLimitRule(),
        EngineTypeGatingRule(),
        AccountTotalSourceLimitRule(),
    ]

    @classmethod
    def register_rule(cls, rule: BaseEntitlementRule) -> None:
        cls._rules.append(rule)
        cls._rules.sort(key=lambda r: r.priority)

    @classmethod
    async def validate(
        cls,
        session: AsyncSession,
        user_id: uuid.UUID,
        entitlements: Dict[str, Any],
        source_items: List[Any],
        existing_agent_id: Optional[uuid.UUID],
    ) -> None:
        for rule in cls._rules:
            await rule.evaluate(session, user_id, entitlements, source_items, existing_agent_id)


class SubscriptionService:
    """Core entitlement engine for validating subscription limits and managing user plans."""

    @staticmethod
    async def seed_default_plans_if_needed(session: AsyncSession) -> None:
        """Ensures the built-in subscription tiers exist in the database."""
        for plan_data in DEFAULT_PLANS:
            stmt = select(SubscriptionPlan).where(SubscriptionPlan.slug == plan_data["slug"])
            res = await session.execute(stmt)
            existing = res.scalar_one_or_none()
            if not existing:
                plan = SubscriptionPlan(
                    name=plan_data["name"],
                    slug=plan_data["slug"],
                    description=plan_data["description"],
                    max_sources_per_agent=plan_data["max_sources_per_agent"],
                    max_total_sources=plan_data["max_total_sources"],
                    allowed_source_types=plan_data["allowed_source_types"],
                    can_use_custom_topology=plan_data["can_use_custom_topology"],
                    is_default=plan_data["is_default"],
                    is_active=plan_data["is_active"],
                )
                session.add(plan)
        await session.commit()

    @staticmethod
    async def get_or_create_default_plan(session: AsyncSession) -> SubscriptionPlan:
        """Fetches the default plan tier, seeding if database is empty."""
        stmt = select(SubscriptionPlan).where(SubscriptionPlan.is_default == True, SubscriptionPlan.is_active == True)
        res = await session.execute(stmt)
        plan = res.scalar_one_or_none()
        if not plan:
            await SubscriptionService.seed_default_plans_if_needed(session)
            stmt = select(SubscriptionPlan).where(SubscriptionPlan.is_default == True)
            res = await session.execute(stmt)
            plan = res.scalar_one_or_none()
            if not plan:
                stmt_first = select(SubscriptionPlan)
                res_first = await session.execute(stmt_first)
                plan = res_first.scalar_one()
        return plan

    @staticmethod
    async def provision_default_subscription(
        session: AsyncSession, user_id: uuid.UUID
    ) -> UserSubscription:
        """Provisions default Free subscription for a new user."""
        default_plan = await SubscriptionService.get_or_create_default_plan(session)
        sub = UserSubscription(
            user_id=user_id,
            plan_id=default_plan.id,
            status="active",
            assigned_by="system",
        )
        session.add(sub)
        await session.commit()
        await session.refresh(sub)
        return sub

    @staticmethod
    async def get_user_subscription(
        session: AsyncSession, user_id: uuid.UUID
    ) -> UserSubscription:
        """Retrieves user's active subscription, automatically creating default if missing."""
        stmt = (
            select(UserSubscription)
            .where(UserSubscription.user_id == user_id)
            .options(selectinload(UserSubscription.plan))
        )
        res = await session.execute(stmt)
        sub = res.scalar_one_or_none()
        if not sub:
            sub = await SubscriptionService.provision_default_subscription(session, user_id)
            stmt_reload = (
                select(UserSubscription)
                .where(UserSubscription.id == sub.id)
                .options(selectinload(UserSubscription.plan))
            )
            res_reload = await session.execute(stmt_reload)
            sub = res_reload.scalar_one()
        return sub

    @staticmethod
    async def get_user_entitlements(
        session: AsyncSession, user_id: uuid.UUID
    ) -> Dict[str, Any]:
        """
        Retrieves user entitlements with fast memory and Redis caching.
        Contains max_sources_per_agent, allowed_source_types, and usage counts.
        """
        user_key = str(user_id)
        now = time.time()
        if user_key in _memory_entitlements_cache:
            exp, cached_data = _memory_entitlements_cache[user_key]
            if now < exp:
                return cached_data

        cache_key = f"cache:entitlements:{user_id}"
        try:
            r = get_redis_client()
            cached = await asyncio.wait_for(r.get(cache_key), timeout=0.2)
            if cached:
                data = json.loads(cached)
                _memory_entitlements_cache[user_key] = (now + 900, data)
                return data
        except Exception as e:
            logger.debug(f"Redis entitlements cache read skip: {e}")

        sub = await SubscriptionService.get_user_subscription(session, user_id)
        plan = sub.plan

        stmt_sources = (
            select(func.count(DataSource.id))
            .join(Agent, DataSource.agent_id == Agent.id)
            .where(
                Agent.user_id == user_id,
                DataSource.role.in_(["source", "both"]),
            )
        )
        res_sources = await session.execute(stmt_sources)
        current_source_count = res_sources.scalar() or 0

        stmt_agents = select(func.count(Agent.id)).where(Agent.user_id == user_id)
        res_agents = await session.execute(stmt_agents)
        current_agent_count = res_agents.scalar() or 0

        entitlements = {
            "subscription_id": str(sub.id),
            "status": sub.status,
            "plan_id": str(plan.id),
            "plan_name": plan.name,
            "plan_slug": plan.slug,
            "max_sources_per_agent": plan.max_sources_per_agent,
            "max_total_sources": plan.max_total_sources,
            "allowed_source_types": plan.allowed_source_types,
            "can_use_custom_topology": plan.can_use_custom_topology,
            "current_sources_count": current_source_count,
            "current_agents_count": current_agent_count,
        }

        _memory_entitlements_cache[user_key] = (now + 900, entitlements)

        try:
            r = get_redis_client()
            await asyncio.wait_for(r.setex(cache_key, 900, json.dumps(entitlements)), timeout=0.2)
        except Exception as e:
            logger.debug(f"Redis entitlements cache write skip: {e}")

        return entitlements

    @staticmethod
    async def invalidate_entitlements_cache(user_id: uuid.UUID) -> None:
        """Clears cached entitlements when a user's subscription or source setup changes."""
        user_key = str(user_id)
        _memory_entitlements_cache.pop(user_key, None)
        try:
            r = get_redis_client()
            await asyncio.wait_for(r.delete(f"cache:entitlements:{user_id}"), timeout=0.2)
        except Exception as e:
            logger.debug(f"Redis cache invalidation note: {e}")

    @staticmethod
    async def validate_source_count_and_types(
        session: AsyncSession,
        user_id: uuid.UUID,
        new_sources: List[Any],
        existing_agent_id: Optional[uuid.UUID] = None,
    ) -> None:
        """
        Core Entitlement Validation Rule (delegates to EntitlementQuotaPolicy).
        """
        entitlements = await SubscriptionService.get_user_entitlements(session, user_id)
        source_items = [
            s for s in new_sources
            if getattr(s, "role", "source").lower().strip() in ("source", "both")
        ]
        await EntitlementQuotaPolicy.validate(
            session=session,
            user_id=user_id,
            entitlements=entitlements,
            source_items=source_items,
            existing_agent_id=existing_agent_id,
        )

    @staticmethod
    async def select_user_plan(
        session: AsyncSession,
        user_id: uuid.UUID,
        plan_slug: str,
        assigned_by: str = "user_selection",
    ) -> UserSubscription:
        """Switches user's plan to the requested tier."""
        stmt_plan = select(SubscriptionPlan).where(
            SubscriptionPlan.slug == plan_slug.strip().lower(),
            SubscriptionPlan.is_active == True,
        )
        res_plan = await session.execute(stmt_plan)
        target_plan = res_plan.scalar_one_or_none()
        if not target_plan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Subscription plan '{plan_slug}' does not exist or is inactive.",
            )

        sub = await SubscriptionService.get_user_subscription(session, user_id)
        sub.plan_id = target_plan.id
        sub.assigned_by = assigned_by
        sub.status = "active"

        await session.commit()
        await session.refresh(sub)
        await SubscriptionService.invalidate_entitlements_cache(user_id)
        return sub

    @staticmethod
    async def list_active_plans(session: AsyncSession) -> List[SubscriptionPlan]:
        """Lists all selectable plans ordered by max_sources_per_agent."""
        stmt = (
            select(SubscriptionPlan)
            .where(SubscriptionPlan.is_active == True)
            .order_by(SubscriptionPlan.max_sources_per_agent.asc())
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())


__all__ = [
    "DEFAULT_PLANS",
    "BaseEntitlementRule",
    "SubscriptionActiveRule",
    "AgentSourceLimitRule",
    "EngineTypeGatingRule",
    "AccountTotalSourceLimitRule",
    "EntitlementQuotaPolicy",
    "SubscriptionService",
]
