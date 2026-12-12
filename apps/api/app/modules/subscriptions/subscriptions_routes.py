"""
FastAPI Router for Subscriptions & Entitlements
"""

from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.modules.subscriptions.subscriptions_schemas import (
    AdminAssignPlanRequest,
    PlanResponse,
    PlanSelectRequest,
    UserSubscriptionResponse,
)
from app.modules.subscriptions.subscriptions_services import SubscriptionService
from app.modules.users.users_dependencies import get_current_active_user
from app.modules.users.users_models import User

router = APIRouter(prefix="/subscriptions", tags=["Subscriptions & Entitlements"])


@router.get("/plans", response_model=List[PlanResponse])
async def list_subscription_plans(
    session: AsyncSession = Depends(get_db),
):
    """
    List all available subscription plans with their quota limits and allowed database types.
    """
    plans = await SubscriptionService.list_active_plans(session)
    return plans


@router.get("/me", response_model=UserSubscriptionResponse)
async def get_my_subscription(
    current_user: User = Depends(get_current_active_user),
    session: AsyncSession = Depends(get_db),
):
    """
    Get the authenticated user's current subscription, plan limits, and active database usage metrics.
    """
    sub = await SubscriptionService.get_user_subscription(session, current_user.id)
    entitlements = await SubscriptionService.get_user_entitlements(session, current_user.id)

    return UserSubscriptionResponse(
        id=sub.id,
        user_id=sub.user_id,
        status=sub.status,
        assigned_by=sub.assigned_by,
        expires_at=sub.expires_at,
        plan=PlanResponse.model_validate(sub.plan),
        current_sources_count=entitlements["current_sources_count"],
        current_agents_count=entitlements["current_agents_count"],
        max_sources_per_agent=entitlements["max_sources_per_agent"],
        max_total_sources=entitlements["max_total_sources"],
        allowed_source_types=entitlements["allowed_source_types"],
        can_use_custom_topology=entitlements["can_use_custom_topology"],
    )


@router.put("/me/select-plan", response_model=UserSubscriptionResponse)
async def select_plan(
    payload: PlanSelectRequest,
    current_user: User = Depends(get_current_active_user),
    session: AsyncSession = Depends(get_db),
):
    """
    Switch user's current plan to another available tier (e.g., Free -> Growth -> Pro -> Enterprise).
    """
    sub = await SubscriptionService.select_user_plan(
        session=session,
        user_id=current_user.id,
        plan_slug=payload.plan_slug,
        assigned_by="user_selection",
    )
    entitlements = await SubscriptionService.get_user_entitlements(session, current_user.id)

    return UserSubscriptionResponse(
        id=sub.id,
        user_id=sub.user_id,
        status=sub.status,
        assigned_by=sub.assigned_by,
        expires_at=sub.expires_at,
        plan=PlanResponse.model_validate(sub.plan),
        current_sources_count=entitlements["current_sources_count"],
        current_agents_count=entitlements["current_agents_count"],
        max_sources_per_agent=entitlements["max_sources_per_agent"],
        max_total_sources=entitlements["max_total_sources"],
        allowed_source_types=entitlements["allowed_source_types"],
        can_use_custom_topology=entitlements["can_use_custom_topology"],
    )


@router.post("/admin/assign-plan", response_model=UserSubscriptionResponse)
async def admin_assign_plan(
    payload: AdminAssignPlanRequest,
    current_user: User = Depends(get_current_active_user),
    session: AsyncSession = Depends(get_db),
):
    """
    Admin-only endpoint to assign a subscription plan to any user.
    """
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can assign plans to other users.",
        )

    sub = await SubscriptionService.select_user_plan(
        session=session,
        user_id=payload.user_id,
        plan_slug=payload.plan_slug,
        assigned_by="admin",
    )
    entitlements = await SubscriptionService.get_user_entitlements(session, payload.user_id)

    return UserSubscriptionResponse(
        id=sub.id,
        user_id=sub.user_id,
        status=sub.status,
        assigned_by=sub.assigned_by,
        expires_at=sub.expires_at,
        plan=PlanResponse.model_validate(sub.plan),
        current_sources_count=entitlements["current_sources_count"],
        current_agents_count=entitlements["current_agents_count"],
        max_sources_per_agent=entitlements["max_sources_per_agent"],
        max_total_sources=entitlements["max_total_sources"],
        allowed_source_types=entitlements["allowed_source_types"],
        can_use_custom_topology=entitlements["can_use_custom_topology"],
    )

