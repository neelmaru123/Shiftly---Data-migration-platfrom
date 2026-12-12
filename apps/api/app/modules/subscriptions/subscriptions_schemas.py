"""
Subscription Domain Pydantic Schemas
"""

import uuid
from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field


class PlanResponse(BaseModel):
    """Public representation of a Subscription Plan."""
    id: uuid.UUID
    name: str
    slug: str
    description: Optional[str] = None
    max_sources_per_agent: int = Field(..., description="Max source DBs per agent (Dimension 1)")
    max_total_sources: int = Field(..., description="Max total source DBs across account")
    allowed_source_types: List[str] = Field(..., description="Allowed database engines (Dimension 2)")
    can_use_custom_topology: bool = Field(..., description="Whether custom N:1 topology is unlocked")
    is_default: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserSubscriptionResponse(BaseModel):
    """Current user subscription and effective entitlement status."""
    id: uuid.UUID
    user_id: uuid.UUID
    status: str
    assigned_by: str
    expires_at: Optional[datetime] = None
    plan: PlanResponse

    # Live usage metrics
    current_sources_count: int = Field(0, description="Total active source DBs configured across all agents")
    current_agents_count: int = Field(0, description="Total agents created by user")

    # Effective quick-access limits
    max_sources_per_agent: int
    max_total_sources: int
    allowed_source_types: List[str]
    can_use_custom_topology: bool

    model_config = ConfigDict(from_attributes=True)


class PlanSelectRequest(BaseModel):
    """Request payload to switch user's active subscription plan."""
    plan_slug: str = Field(..., min_length=1, max_length=50, examples=["pro"])


class AdminAssignPlanRequest(BaseModel):
    """Admin payload to assign a plan to a specific user."""
    user_id: uuid.UUID
    plan_slug: str = Field(..., min_length=1, max_length=50, examples=["enterprise"])

