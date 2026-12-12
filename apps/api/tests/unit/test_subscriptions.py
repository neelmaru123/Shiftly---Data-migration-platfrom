"""
Unit & Integration Tests for Subscriptions & Entitlements Domain
Verifies:
1. Automatic Free tier provisioning on user registration
2. Dimension 1: Source count quota enforcement (1:1 vs 2:1 vs 3:1)
3. Dimension 2: Database engine type gating (Postgres/MySQL vs MongoDB)
4. Self-serve plan switching (/subscriptions/me/select-plan)
5. Standalone data source quota protection
"""

import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base, get_db
from app.main import app
from app.modules.subscriptions.subscriptions_services import SubscriptionService


@pytest.mark.asyncio
async def test_subscriptions_end_to_end_flow():
    test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestSession = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with TestSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. Register User (should auto-provision Free plan)
        reg_payload = {
            "email": "developer@migraflow.io",
            "password": "SecurePassword123!",
            "name": "Alex Entitlements",
        }
        reg_resp = await client.post("/api/v1/auth/register", json=reg_payload)
        assert reg_resp.status_code == 201, reg_resp.text

        # 2. Query /subscriptions/me
        sub_resp = await client.get("/api/v1/subscriptions/me")
        assert sub_resp.status_code == 200, sub_resp.text
        sub_data = sub_resp.json()
        assert sub_data["plan"]["slug"] == "free"
        assert sub_data["max_sources_per_agent"] == 1
        assert "postgresql" in sub_data["allowed_source_types"]
        assert "mysql" in sub_data["allowed_source_types"]
        assert "mongodb" not in sub_data["allowed_source_types"]
        assert sub_data["current_sources_count"] == 0

        # 3. Dimension 1 Violation: Attempt to create agent with 2 sources on Free plan
        agent_2sources_payload = {
            "name": "Dual Source Agent",
            "agent_identifier": "agent_dual_001",
            "data_sources": [
                {
                    "name": "Source 1",
                    "type": "postgresql",
                    "role": "source",
                    "identifier": "src_1",
                },
                {
                    "name": "Source 2",
                    "type": "mysql",
                    "role": "source",
                    "identifier": "src_2",
                },
                {
                    "name": "Target DB",
                    "type": "postgresql",
                    "role": "target",
                    "identifier": "tgt_1",
                },
            ],
        }
        agent_resp1 = await client.post("/api/v1/agents", json=agent_2sources_payload)
        assert agent_resp1.status_code == 403, agent_resp1.text
        err_detail1 = agent_resp1.json()["detail"]
        assert err_detail1["error_code"] == "PLAN_SOURCE_LIMIT_EXCEEDED"
        assert err_detail1["max_allowed"] == 1
        assert err_detail1["requested_count"] == 2

        # 4. Dimension 2 Violation: Attempt to create agent with 1 MongoDB source on Free plan
        agent_mongo_payload = {
            "name": "Mongo Source Agent",
            "agent_identifier": "agent_mongo_001",
            "data_sources": [
                {
                    "name": "Source Mongo",
                    "type": "mongodb",
                    "role": "source",
                    "identifier": "src_mongo",
                },
                {
                    "name": "Target DB",
                    "type": "postgresql",
                    "role": "target",
                    "identifier": "tgt_1",
                },
            ],
        }
        agent_resp2 = await client.post("/api/v1/agents", json=agent_mongo_payload)
        assert agent_resp2.status_code == 403, agent_resp2.text
        err_detail2 = agent_resp2.json()["detail"]
        assert err_detail2["error_code"] == "SOURCE_TYPE_NOT_PERMITTED"
        assert err_detail2["disallowed_type"] == "mongodb"

        # 5. Valid Agent Creation on Free Plan: 1 PostgreSQL source
        agent_valid_payload = {
            "name": "Single Source Agent",
            "agent_identifier": "agent_single_001",
            "data_sources": [
                {
                    "name": "Source Postgres",
                    "type": "postgresql",
                    "role": "source",
                    "identifier": "src_pg",
                },
                {
                    "name": "Target DB",
                    "type": "postgresql",
                    "role": "target",
                    "identifier": "tgt_1",
                },
            ],
        }
        agent_resp3 = await client.post("/api/v1/agents", json=agent_valid_payload)
        assert agent_resp3.status_code == 201, agent_resp3.text
        created_agent = agent_resp3.json()
        agent_id = created_agent["id"]

        # 6. Verify quota consumed in /subscriptions/me
        sub_resp_after = await client.get("/api/v1/subscriptions/me")
        assert sub_resp_after.status_code == 200
        assert sub_resp_after.json()["current_sources_count"] == 1

        # 7. Quota Violation on existing agent via /data-sources
        add_source_payload = {
            "agent_id": agent_id,
            "name": "Source Extra",
            "type": "mysql",
            "role": "source",
            "identifier": "src_extra",
        }
        ds_resp = await client.post("/api/v1/data-sources", json=add_source_payload)
        assert ds_resp.status_code == 403, ds_resp.text
        assert ds_resp.json()["detail"]["error_code"] == "PLAN_SOURCE_LIMIT_EXCEEDED"

        # 8. Switch Plan to Pro Tier
        switch_resp = await client.put(
            "/api/v1/subscriptions/me/select-plan",
            json={"plan_slug": "pro"},
        )
        assert switch_resp.status_code == 200, switch_resp.text
        switched_data = switch_resp.json()
        assert switched_data["plan"]["slug"] == "pro"
        assert switched_data["max_sources_per_agent"] == 3
        assert "mongodb" in switched_data["allowed_source_types"]

        # 9. Now adding MongoDB to the agent succeeds on Pro Plan!
        add_mongo_payload = {
            "agent_id": agent_id,
            "name": "Source Mongo Pro",
            "type": "mongodb",
            "role": "source",
            "identifier": "src_mongo_pro",
        }
        ds_resp_mongo = await client.post("/api/v1/data-sources", json=add_mongo_payload)
        assert ds_resp_mongo.status_code == 201, ds_resp_mongo.text
        assert ds_resp_mongo.json()["type"] == "mongodb"

        # 10. Check updated /subscriptions/me reflects 2 active sources
        sub_resp_pro = await client.get("/api/v1/subscriptions/me")
        assert sub_resp_pro.json()["current_sources_count"] == 2

    app.dependency_overrides.clear()

