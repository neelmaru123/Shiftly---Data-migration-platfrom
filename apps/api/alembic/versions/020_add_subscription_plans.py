"""add_subscription_plans_and_user_entitlements

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-10-29 11:00:00.000000

"""
import json
import uuid
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e8f9a0b1c2d3'
down_revision: Union[str, None] = 'd7e8f9a0b1c2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    # 1. Create subscription_plans table
    subscription_plans_table = op.create_table(
        'subscription_plans',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('slug', sa.String(length=50), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('max_sources_per_agent', sa.Integer(), server_default='1', nullable=False),
        sa.Column('max_total_sources', sa.Integer(), server_default='5', nullable=False),
        sa.Column('allowed_source_types', json_type, nullable=False),
        sa.Column('can_use_custom_topology', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('is_default', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_subscription_plans_slug', 'subscription_plans', ['slug'], unique=True)

    # 2. Create user_subscriptions table
    op.create_table(
        'user_subscriptions',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('plan_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('subscription_plans.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('status', sa.String(length=50), server_default='active', nullable=False),
        sa.Column('assigned_by', sa.String(length=50), server_default='system', nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_user_subscriptions_user_id', 'user_subscriptions', ['user_id'], unique=True)
    op.create_index('ix_user_subscriptions_plan_id', 'user_subscriptions', ['plan_id'])

    # 3. Seed built-in subscription tiers
    free_plan_id = uuid.uuid4()
    growth_plan_id = uuid.uuid4()
    pro_plan_id = uuid.uuid4()
    enterprise_plan_id = uuid.uuid4()

    op.bulk_insert(
        subscription_plans_table,
        [
            {
                'id': free_plan_id,
                'name': 'Starter / Free',
                'slug': 'free',
                'description': 'Essential migration capabilities for single-database upgrades and evaluation.',
                'max_sources_per_agent': 1,
                'max_total_sources': 3,
                'allowed_source_types': ["postgresql", "mysql"],
                'can_use_custom_topology': False,
                'is_default': True,
                'is_active': True,
            },
            {
                'id': growth_plan_id,
                'name': 'Growth / Standard',
                'slug': 'growth',
                'description': 'Dual-source consolidation for synchronizing two relational databases into one target.',
                'max_sources_per_agent': 2,
                'max_total_sources': 6,
                'allowed_source_types': ["postgresql", "mysql"],
                'can_use_custom_topology': False,
                'is_default': False,
                'is_active': True,
            },
            {
                'id': pro_plan_id,
                'name': 'Pro / Multi-Source',
                'slug': 'pro',
                'description': 'Advanced multi-database consolidation with support for MongoDB, SQLite, and analytical file types.',
                'max_sources_per_agent': 3,
                'max_total_sources': 15,
                'allowed_source_types': ["postgresql", "mysql", "mongodb", "csv", "excel", "parquet"],
                'can_use_custom_topology': False,
                'is_default': False,
                'is_active': True,
            },
            {
                'id': enterprise_plan_id,
                'name': 'Enterprise Custom',
                'slug': 'enterprise',
                'description': 'Unlimited source aggregation topology and full access to all supported database dialects.',
                'max_sources_per_agent': 100,
                'max_total_sources': 100,
                'allowed_source_types': ["*"],
                'can_use_custom_topology': True,
                'is_default': False,
                'is_active': True,
            },
        ],
    )


def downgrade() -> None:
    op.drop_index('ix_user_subscriptions_plan_id', table_name='user_subscriptions')
    op.drop_index('ix_user_subscriptions_user_id', table_name='user_subscriptions')
    op.drop_table('user_subscriptions')
    op.drop_index('ix_subscription_plans_slug', table_name='subscription_plans')
    op.drop_table('subscription_plans')

