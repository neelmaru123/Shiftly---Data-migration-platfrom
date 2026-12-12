# Subscription Plan Architecture & System Impact Report (Payment-Free Edition)

**Platform**: Migraflow (AI Data Migration Platform)  
**Author**: Antigravity Architecture Advisory  
**Status**: Revised Specification (Zero External Payment Gateway)  
**Target Version**: Post-019 Control Plane Migration

---

## Executive Summary

This updated architectural specification provides a streamlined, internal-only implementation of the multi-tiered subscription and entitlement system for the **Migraflow** platform.

**Key Design Directives**:

1. **Zero External Payment Gateways**: All third-party billing providers (Stripe, LemonSqueezy, webhooks, customer portals, checkout sessions) are removed.
2. **Internal Plan Management**: Subscriptions are managed directly within the Migraflow Control Plane (assigned on registration, switchable via self-serve tier selection or admin assignment).
3. **Future-Proof Database Schema**: The database schema is cleanly structured so that when payment processing is introduced in the future, it can be added with zero disruptive schema breaking changes.
4. **Dual-Dimension Entitlement Engine**:
   - **Dimension 1 — Quantitative Limits**: Restricting the **number of source databases** (e.g., 1 source DB for direct 1:1 migration vs. 2–3 sources for consolidation vs. $N$ sources for enterprise architectures).
   - **Dimension 2 — Qualitative / Feature Gating**: Restricting the **specific database types / dialects** accessible as sources (e.g., Free tier gets PostgreSQL and MySQL; Pro unlocks MongoDB and Parquet; Enterprise unlocks all engines).

---

## 1. System Overview & Baseline Architecture

Migraflow maintains strict separation between the Control Plane and Data Plane:

- **Control Plane (Cloud / Backend API)**: FastAPI backend (`apps/api`), PostgreSQL database, Redis cache, and LangGraph AI reasoning engine.
- **Data Plane (Customer VPC / On-Premise)**: Containerized Docker Agent daemon (`apps/agent`) executing extraction, DuckDB staging, AST transformation, and bulk insertion locally. Customer data never crosses into the Control Plane.

```mermaid
flowchart TD
    subgraph CP["Control Plane (Backend & UI)"]
        UI["Next.js Web UI<br/>(apps/web)"]
        API["FastAPI Backend<br/>(apps/api)"]
        PG["PostgreSQL DB<br/>(Plans & User Subscriptions)"]
        REDIS["Redis Client<br/>(Entitlement Cache)"]
    end

    subgraph DP["Data Plane (Customer Local VPC / Zero Raw Data)"]
        AGENT["Docker Agent Daemon<br/>(apps/agent)"]
        SRC["Source Databases<br/>(PostgreSQL, MySQL, MongoDB...)"]
        TGT["Target Database<br/>(PostgreSQL...)"]
    end

    UI -->|HTTPS / WSS| API
    API --> PG
    API --> REDIS
    AGENT -->|Heartbeat & Poll Plans (HTTPS)| API
    AGENT -->|Local Introspection & ETL| SRC
    AGENT -->|Local Ingestion| TGT
```

---

## 2. Declarative Capabilities & Entitlement Model

Instead of hardcoding plan names (`if user.plan == 'pro'`), each plan is a row in `subscription_plans` defining concrete operational limits:

```mermaid
classDiagram
    class SubscriptionPlan {
        +UUID id
        +String name
        +String slug
        +String description
        +Int max_sources_per_agent
        +Int max_total_sources
        +List~String~ allowed_source_types
        +Boolean can_use_custom_topology
        +Boolean is_default
        +Boolean is_active
    }

    class UserSubscription {
        +UUID id
        +UUID user_id
        +UUID plan_id
        +String status
        +String assigned_by
        +DateTime expires_at
        +DateTime created_at
    }

    class User {
        +UUID id
        +String email
        +String name
    }

    class Agent {
        +UUID id
        +UUID user_id
        +String name
    }

    class DataSource {
        +UUID id
        +UUID agent_id
        +String type
        +String role
    }

    User "1" --> "1" UserSubscription : has
    SubscriptionPlan "1" --> "0..*" UserSubscription : defines
    User "1" --> "0..*" Agent : owns
    Agent "1" --> "0..*" DataSource : contains
```

### Plan Tier Configuration Matrix

| Plan Slug        | Display Name            | Max Sources per Agent (Dimension 1) | Allowed Source DB Types (Dimension 2)                 | Allowed Topologies              | Assigned To                         |
| :--------------- | :---------------------- | :---------------------------------- | :---------------------------------------------------- | :------------------------------ | :---------------------------------- |
| **`free`**       | **Starter / Community** | **1 Source DB**                     | `["postgresql", "mysql"]`                             | `1:1 Direct` only               | Default on user registration        |
| **`growth`**     | **Growth**              | **2 Sources DB**                    | `["postgresql", "mysql"]`                             | `1:1`, `2:1 Merge`              | Self-serve / Team projects          |
| **`pro`**        | **Pro / Multi-Source**  | **3 Sources DB**                    | `["postgresql", "mysql", "mongodb", "sqlite", "csv"]` | `1:1`, `2:1`, `3:1 Multi-Merge` | Polyglot multi-source projects      |
| **`enterprise`** | **Enterprise**          | **Unlimited ($N$)**                 | `["*"]` _(All supported + future dialects)_           | All + `Custom (N:1)`            | Self-serve toggle or Admin assigned |

---

## 3. Database Schema Specification (Control Plane)

### 3.1. New Database Tables

#### Table 1: `subscription_plans`

Stores the subscription tiers and their operational constraints.

| Column                    | Type         | Constraints                       | Description                                                                       |
| :------------------------ | :----------- | :-------------------------------- | :-------------------------------------------------------------------------------- |
| `id`                      | UUID         | Primary Key, default `uuid.uuid4` | Unique plan identifier                                                            |
| `name`                    | VARCHAR(100) | NOT NULL                          | Display name (e.g. "Pro Multi-Source")                                            |
| `slug`                    | VARCHAR(50)  | NOT NULL, UNIQUE, INDEX           | Machine key (e.g. `free`, `growth`, `pro`, `enterprise`)                          |
| `description`             | TEXT         | NULLABLE                          | Human-readable explanation of features                                            |
| `max_sources_per_agent`   | INTEGER      | NOT NULL, DEFAULT 1               | Quota for source DBs per agent (Dimension 1)                                      |
| `max_total_sources`       | INTEGER      | NOT NULL, DEFAULT 5               | Maximum total source DBs across user account                                      |
| `allowed_source_types`    | JSONB        | NOT NULL                          | List of allowed DB types (Dimension 2), e.g. `["postgresql", "mysql"]` or `["*"]` |
| `can_use_custom_topology` | BOOLEAN      | NOT NULL, DEFAULT FALSE           | Whether "Custom (N:1)" topology option is unlocked                                |
| `is_default`              | BOOLEAN      | NOT NULL, DEFAULT FALSE           | If TRUE, assigned to new users automatically on signup                            |
| `is_active`               | BOOLEAN      | NOT NULL, DEFAULT TRUE            | Whether the plan is visible and selectable                                        |
| `created_at`              | TIMESTAMPTZ  | NOT NULL, default `utc.now`       | Creation timestamp                                                                |
| `updated_at`              | TIMESTAMPTZ  | NOT NULL, default `utc.now`       | Last update timestamp                                                             |

> [!NOTE]
> **Future-Proofing**: We deliberately exclude payment-gateway specific columns (`stripe_price_id`, `stripe_customer_id`). If payment processing is added in the future, it can be attached via a non-breaking nullable migration column.

#### Table 2: `user_subscriptions`

Stores the current active subscription state for each registered user.

| Column        | Type        | Constraints                                                    | Description                                                            |
| :------------ | :---------- | :------------------------------------------------------------- | :--------------------------------------------------------------------- |
| `id`          | UUID        | Primary Key, default `uuid.uuid4`                              | Unique subscription record identifier                                  |
| `user_id`     | UUID        | NOT NULL, UNIQUE, INDEX, FK `users.id` ON DELETE CASCADE       | 1:1 link to User                                                       |
| `plan_id`     | UUID        | NOT NULL, INDEX, FK `subscription_plans.id` ON DELETE RESTRICT | Active plan link                                                       |
| `status`      | VARCHAR(50) | NOT NULL, DEFAULT `"active"`                                   | Internal status: `"active"`, `"suspended"`                             |
| `assigned_by` | VARCHAR(50) | NOT NULL, DEFAULT `"system"`                                   | `"system"`, `"admin"`, or `"user_selection"`                           |
| `expires_at`  | TIMESTAMPTZ | NULLABLE                                                       | Optional expiration (e.g., trial or fixed duration; NULL = indefinite) |
| `created_at`  | TIMESTAMPTZ | NOT NULL, default `utc.now`                                    | Provisioned timestamp                                                  |
| `updated_at`  | TIMESTAMPTZ | NOT NULL, default `utc.now`                                    | Last update timestamp                                                  |

### 3.2. Model Changes

- In `apps/api/app/modules/users/users_models.py`:
  Add relationship:
  ```python
  subscription: Mapped[Optional["UserSubscription"]] = relationship(
      "UserSubscription", back_populates="user", uselist=False, cascade="all, delete-orphan"
  )
  ```

### 3.3. Alembic Migration: `020_add_subscription_plans_and_user_entitlements.py`

This migration handles both schema creation and backward compatibility:

1. Creates `subscription_plans` and `user_subscriptions` tables.
2. Seeds default plan records: `free`, `growth`, `pro`, `enterprise`.
3. Sets `free` as `is_default = True`.
4. Loops through all existing users in the `users` table and creates a `UserSubscription` linking each to the `free` plan.

---

## 4. Backend API Architecture Changes

```mermaid
sequenceDiagram
    autonumber
    actor User as Web Client (Next.js)
    participant Auth as Auth Dependency
    participant AgentService as Agent Service
    participant SubService as Subscription Service
    participant DB as PostgreSQL DB

    User->>Auth: POST /api/v1/agents (3 Sources, 1 MongoDB)
    Auth->>SubService: get_user_entitlements(user_id)
    SubService->>DB: Query User Subscription + Plan Limits
    DB-->>SubService: Plan: Growth (max 2 sources, Postgres/MySQL only)
    SubService-->>Auth: Entitlement Rules

    alt Source Count > Plan Limit (3 > 2)
        Auth-->>User: 403 Forbidden ("PLAN_SOURCE_LIMIT_EXCEEDED")
    else DB Type Not Allowed ("mongodb" not in ["postgresql", "mysql"])
        Auth-->>User: 403 Forbidden ("SOURCE_TYPE_NOT_PERMITTED")
    else Entitlements Valid
        Auth->>AgentService: create_agent(...)
        AgentService->>DB: Persist Agent & DataSources
        DB-->>AgentService: Created
        AgentService-->>User: 201 Created + Docker Run Command
    end
```

### 4.1. New Domain Module: `app/modules/subscriptions/`

- **`subscriptions_models.py`**: Declares `SubscriptionPlan` and `UserSubscription`.
- **`subscriptions_schemas.py`**:

  ```python
  class PlanResponse(BaseModel):
      id: UUID
      name: str
      slug: str
      description: Optional[str]
      max_sources_per_agent: int
      max_total_sources: int
      allowed_source_types: List[str]
      can_use_custom_topology: bool

  class UserSubscriptionResponse(BaseModel):
      plan: PlanResponse
      status: str
      current_source_count: int
      max_sources_per_agent: int
      max_total_sources: int
      allowed_source_types: List[str]

  class PlanSelectRequest(BaseModel):
      plan_slug: str
  ```

- **`subscriptions_services.py`**:
  - `get_user_entitlements(session, user_id)`:
    Returns the user's active plan constraints. Cached in Redis (`cache:entitlements:{user_id}`, TTL 15 min).
  - `validate_source_count_and_types(session, user_id, requested_sources)`:
    Single reusable validation function that checks both dimensions:
    - Verifies `len(sources) <= plan.max_sources_per_agent`.
    - Verifies `total_existing_sources + len(sources) <= plan.max_total_sources`.
    - Verifies each `source.type` is in `plan.allowed_source_types` (or `*`).
  - `select_user_plan(session, user_id, plan_slug)`:
    Allows changing the user's active plan (e.g. user toggles tier in settings or admin upgrades user). Clears Redis cache.

- **`subscriptions_routes.py`**:
  - `GET /api/v1/subscriptions/plans`: Lists all active tiers.
  - `GET /api/v1/subscriptions/me`: Returns current user's plan, limits, and usage counts.
  - `PUT /api/v1/subscriptions/me/select-plan`: Self-serve plan switch endpoint (updates `user_subscriptions.plan_id`).

### 4.2. Automatic Plan Assignment on User Registration

In `apps/api/app/modules/users/users_services.py`:

- In `create_user(db, payload)`: Immediately after creating the `User` record, fetch the default plan (`is_default=True`) and insert a `UserSubscription(user_id=new_user.id, plan_id=default_plan.id, status="active", assigned_by="system")`.
- In `get_or_create_google_user(db, ...)`: Perform the identical provisioning if a new Google OAuth user is created.

### 4.3. API Enforcement Interception Points

The backend strictly enforces limits on all write operations:

1. **Agent Creation (`POST /api/v1/agents`)**:
   In `AgentService.create_agent` (`apps/api/app/modules/agents/agents_services.py`):
   - Filter `data_sources` where `role in ("source", "both")`.
   - Call `SubscriptionService.validate_source_count_and_types(session, user_id, sources)`.
   - If invalid: Return `403 Forbidden` with diagnostic payload.

2. **Standalone Data Source Registration (`POST /api/v1/data-sources`)**:
   In `SourceService.create_data_source` (`apps/api/app/modules/sources/sources_services.py`):
   - Check if adding this source exceeds `max_sources_per_agent` for that agent.
   - Verify `payload.type` is in `allowed_source_types`.

3. **Plan Generation (`POST /api/v1/plans/generate`, `POST /api/v1/plans/generate-async`)**:
   In `MigrationPlanService` (`apps/api/app/modules/migration_plans/migration_plans_services.py`):
   - Pre-flight check before triggering Gemini LLM tokens: ensure the agent's attached sources comply with current plan limits. Prevents running AI workflows on excess sources.

4. **Plan Execution Kick-off (`POST /api/v1/plans/{plan_id}/execute`)**:
   In `ExecutionService.create_execution_job` (`apps/api/app/modules/execution/execution_routes.py`):
   - Ensure subscription status is `"active"`. Block execution if `"suspended"`.

---

## 5. Frontend Web UI Changes (Next.js)

Since no payment gateway is involved, the UI is significantly simpler: instead of credit card forms and Stripe redirects, the user has a plan status display and a direct plan switcher.

```mermaid
flowchart LR
    A["User on /agents/create"] --> B{"Fetch User Entitlements"}
    B --> C["Step 1: Topology Selection"]
    C -->|Option > Plan Max Sources| D["Disable Card + Display 'PRO' Lock Badge"]
    C -->|Option <= Plan Max Sources| E["Enable Card Selection"]
    D -->|Click| F["Open PlanSwitchModal"]
    E --> G["Step 2: Database Config"]
    G -->|Engine in Allowed Types| H["Selectable Engine Card"]
    G -->|Engine NOT in Allowed Types| I["Greyed Out + Lock Badge + Tooltip"]
```

### 5.1. Topology Selection Component

In `apps/web/components/agents/TopologySelector.tsx`:

- Receive `userEntitlements` via `useSubscription` hook.
- For each topology option (`1:1`, `2:1`, `3:1`, `custom`):
  - If `option.sourceCount > userEntitlements.max_sources_per_agent`:
    - Display card as locked with a styled badge: `PRO PLAN REQUIRED` or `GROWTH PLAN REQUIRED`.
    - Clicking the locked card triggers `<PlanSwitchModal />` instead of selecting.
  - If `option.id === 'custom'` and `!userEntitlements.can_use_custom_topology`:
    - Lock the custom slider with an `ENTERPRISE ONLY` badge.

### 5.2. Database Config Form Component

In `apps/web/components/agents/DatabaseConfigForm.tsx`:

- For each engine in `SUPPORTED_ENGINES` (PostgreSQL, MySQL, MongoDB):
  - Check `userEntitlements.allowed_source_types.includes(engine.type)`.
  - For locked engines (e.g. MongoDB when on Free plan):
    - Render with translucent opacity and lock icon.
    - Clicking displays popover: _"MongoDB is available on the Pro plan. Switch your plan in Settings to unlock NoSQL migrations."_

### 5.3. Plan Management & Settings Page

In `apps/web/app/settings/page.tsx`:

- Add a **Subscription & Plan Quotas** card:
  - **Active Plan Badge**: e.g., `STARTER (FREE)`, `PRO`, `ENTERPRISE`.
  - **Quota Progress Bars**:
    - Source Databases: e.g., `1 / 2 source databases configured`.
    - Total Account Sources: e.g., `1 / 5 sources used`.
  - **Allowed Engines List**: Badges for each enabled database engine.
  - **"Change Plan" Button**: Opens `<PlanSwitchModal />` allowing user to select any available tier (Free / Growth / Pro / Enterprise) and immediately applies the change via `PUT /api/v1/subscriptions/me/select-plan`.

---

## 6. Data Plane / Docker Agent Considerations

The on-premise Docker Agent daemon (`apps/agent`) requires **zero modifications**:

1. **Zero Knowledge of Subscriptions**: The agent container runs in the customer's VPC. It has no awareness of subscription plans, tiers, or quotas.
2. **Deterministic Execution**: The agent only introspects and migrates databases explicitly authorized in the `TransformationPlanAST` dispatched by the Control Plane.
3. **No Local Bypass Possible**: Even if a customer manually edits their local Docker command with additional environment variables, the Control Plane will reject unpermitted sources during registration and execution scheduling.

---

## 7. Implementation Roadmap (Payment-Free)

Without payment gateway integrations, implementation complexity is reduced by over 60%:

| Phase | Milestone                                           | Tasks                                                                                                                                                                                          | Files Involved                                                                                                                                                                         |
| :---: | :-------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **1** | **Database Schema & Models**                        | • Define `SubscriptionPlan` & `UserSubscription` models<br>• Create Alembic migration `020`<br>• Seed plans (`free`, `growth`, `pro`, `enterprise`)<br>• Link `User` relationship              | • `apps/api/app/modules/subscriptions/subscriptions_models.py`<br>• `apps/api/app/modules/users/users_models.py`<br>• `apps/api/alembic/versions/020_*.py`                             |
| **2** | **Backend Entitlement Service & Registration Hook** | • Build `SubscriptionService` with Redis caching<br>• Add auto-assignment of Free plan in `users_services.create_user`<br>• Create `/subscriptions/plans`, `/me`, and `/select-plan` endpoints | • `apps/api/app/modules/subscriptions/subscriptions_services.py`<br>• `apps/api/app/modules/subscriptions/subscriptions_routes.py`<br>• `apps/api/app/modules/users/users_services.py` |
| **3** | **API Enforcement Guards**                          | • Add validation in `AgentService.create_agent`<br>• Add validation in `SourceService.create_data_source`<br>• Add pre-flight checks in `MigrationPlanService` & `ExecutionService`            | • `apps/api/app/modules/agents/agents_services.py`<br>• `apps/api/app/modules/sources/sources_services.py`<br>• `apps/api/app/modules/migration_plans/migration_plans_services.py`     |
| **4** | **Frontend UI Gating & Plan Switcher**              | • Build `useSubscription` hook<br>• Lock topologies in `TopologySelector`<br>• Lock unpermitted engine cards in `DatabaseConfigForm`<br>• Add Plan Quota overview & switcher in `/settings`    | • `apps/web/components/agents/TopologySelector.tsx`<br>• `apps/web/components/agents/DatabaseConfigForm.tsx`<br>• `apps/web/app/settings/page.tsx`                                     |
| **5** | **Testing & Verification**                          | • Unit tests for source count limit checks<br>• Unit tests for engine type restrictions<br>• End-to-end test of plan switching and instant UI adaptation                                       | • `apps/api/tests/test_subscriptions.py`                                                                                                                                               |

---

## 8. Summary of Changes Compared to Previous Proposal

| Area                         | Previous (With Payment Gateway)                           | Updated (Payment-Free Internal Engine)                                                                                         |
| :--------------------------- | :-------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------- |
| **Payment SDKs**             | Stripe Python SDK + Stripe.js + Webhook listeners         | **None**. Fully native FastAPI & PostgreSQL.                                                                                   |
| **Plan Assignment**          | Triggered by Stripe Checkout & Webhook callbacks          | **Automatic on signup** (Free) + self-serve tier switcher or admin assignment.                                                 |
| **Database Schema**          | Included Stripe price IDs, customer IDs, subscription IDs | Clean, minimalist schema with zero external billing dependencies.                                                              |
| **Implementation Scope**     | Required sandbox bypass for Stripe APIs, webhooks, portal | **100% self-contained** within existing Migraflow database and API boundaries.                                                 |
| **Future Billing Readiness** | Ready immediately                                         | **Preserved**. Adding Stripe in the future simply involves adding a stripe module without altering the core entitlement logic. |
