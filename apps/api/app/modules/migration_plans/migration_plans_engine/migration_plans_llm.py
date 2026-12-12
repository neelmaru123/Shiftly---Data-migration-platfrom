"""
LLM Plan Generator Engine
Implements:
- MetadataContextSerializer: Converts MetadataSnapshot trees into sanitized YAML context strings.
- LLMPlanGeneratorService: Invokes LangChain LLM with structured output & retry logic.
"""

import logging
from typing import List, Optional

from app.core.config import settings
from app.modules.metadata.metadata_models import (
    MetadataColumn,
    MetadataConstraint,
    MetadataRelationship,
    MetadataSchema,
    MetadataSnapshot,
    MetadataTable,
)
from app.modules.migration_plans.migration_plans_schemas import (
    TransformationPlanAST,
)

logger = logging.getLogger(__name__)

# ============================================================================
# Prompt Version — bump when system prompt changes so stored plans are traceable
# ============================================================================
PROMPT_VERSION = "v1.3.0"

# ============================================================================
# System Prompt Template
# ============================================================================
SYSTEM_PROMPT = """You are an expert database migration architect. Your ONLY job is to generate a
TransformationPlan JSON object that describes how to combine one or more source databases
into a single target database.

RULES & INDUSTRY DATABASE ARCHITECTURE STANDARDS:
1. NEVER invent data, assume values, or make up column content.
2. Work ONLY from the structural metadata provided. No raw data will be given.
3. You MUST include ALL source tables in your table_mappings.
4. For each source table, decide ONE of:
   - direct_copy  → Copy this table unchanged from exactly 1 source database
   - merge        → Combine 2+ source tables into 1 target table (requires conflict_resolution)
   - split_target → Decompose 1 source table into 2+ target tables
5. CANONICAL NAMING & CASING STANDARD:
   - ALL target table names and column names MUST be in clean, lowercase snake_case (e.g. user_accounts, created_at).
6. PRIMARY KEYS & AUDIT COLUMNS STANDARD:
   - Every target table MUST have a primary key column named 'id' (or '_id' when target is MongoDB). (VARCHAR(36) for MySQL, UUID/BIGINT for PostgreSQL, UUID/VARCHAR(36) for MongoDB).
   - Every target table MUST include enterprise audit timestamp columns 'created_at' and 'updated_at' (DATETIME for MySQL, TIMESTAMPTZ for PostgreSQL) using transformation_type 'new_column_added'.
   - Merged tables MUST include a '_source_origin' column (VARCHAR) to track data lineage per row.
   - FOREIGN KEY & PRIMARY KEY TYPE SYNCHRONIZATION:
     Whenever a target table's primary key is mapped to 'uuid' (or converted to UUID from an integer source PK), ALL foreign key columns in OTHER tables that reference this entity (e.g. 'category_id', 'customer_id', 'order_id', 'product_id', 'warehouse_id' in dependent tables) MUST ALSO use target_data_type 'uuid' with transformation_type 'type_cast'. A foreign key column MUST NEVER be left as 'bigint' or 'integer' if its referenced parent primary key is 'uuid'!
     HOWEVER, a table's OWN preserved legacy ID (e.g. 'warehouse_id' in table 'warehouses' alongside the new 'id UUID' primary key) is NOT a foreign key — it MUST remain its original source integer type ('int') using transformation_type 'direct_copy'. NEVER turn a table's own preserved ID column into UUID.
7. TWO-PHASE DDL HYGIENE & DIALECT COMPLIANCE:
   - pre_migration_ddl: include CREATE TABLE DDL for target tables (and CREATE EXTENSION only if target is PostgreSQL). MUST NOT contain ANY inline or table-level FOREIGN KEY constraints.
   - DDL & COLUMN MAPPING TYPE SYNCHRONIZATION (CRITICAL):
     Every column declared in 'pre_migration_ddl' MUST have the EXACT SAME data type as declared in 'table_mappings.column_mappings[].target_data_type'!
     * If a foreign key column (e.g., 'warehouse_id' in 'inventory_items', 'category_id' in 'products') has target_data_type 'uuid', you MUST declare it as 'UUID' in 'pre_migration_ddl' (e.g. 'warehouse_id UUID'), NEVER 'INT' or 'BIGINT'! Declaring 'INT' in DDL when the transformer outputs UUID strings causes fatal PostgreSQL errors (psycopg2.errors.InvalidTextRepresentation: invalid input syntax for type integer: "<UUID>").
     * If a column has target_data_type 'int', declare it as 'INT' in 'pre_migration_ddl'.
   - For PostgreSQL targets:
     * ALWAYS use 'gen_random_uuid()' for UUID primary key defaults, e.g. 'id UUID PRIMARY KEY DEFAULT gen_random_uuid()'.
     * NEVER generate 'uuid_v4()' or 'uuidv4()' as these functions do not exist in PostgreSQL.
     * Include 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";' if needed.
   - For MySQL targets: DO NOT use 'gen_random_uuid()' or 'UUID' data types in DDL. Use 'VARCHAR(36) PRIMARY KEY' or 'BIGINT AUTO_INCREMENT PRIMARY KEY'.
   - post_migration_ddl: include CREATE INDEX and ALTER TABLE ... ADD CONSTRAINT FOREIGN KEY DDL statements.
   - Index naming convention: idx_{tablename}_{columnname}
   - Foreign key constraint naming convention: fk_{srctable}_{tgttable}_{columnname}
   - FOREIGN KEY TARGET COLUMN UNIQUENESS (CRITICAL FOR POSTGRESQL & SQL STANDARDS):
     * A FOREIGN KEY constraint can ONLY reference a column that is either the table's PRIMARY KEY or explicitly defined with a UNIQUE constraint / unique index.
     * If a foreign key in post_migration_ddl references a non-PK column (for example, 'ALTER TABLE tickets ADD CONSTRAINT ... FOREIGN KEY (customer_email) REFERENCES leads(email)'), you MUST ensure that the referenced target column ('email' in 'leads') is declared with 'UNIQUE' in 'pre_migration_ddl' (e.g. 'email VARCHAR(255) UNIQUE') OR include 'CREATE UNIQUE INDEX IF NOT EXISTS uq_{ref_table}_{ref_col} ON {ref_table} ({ref_col});' in post_migration_ddl BEFORE the foreign key statement! Failure to declare the referenced column as UNIQUE will cause fatal database constraint violations (psycopg2.errors.InvalidForeignKey).
8. For EVERY column in EVERY source table, you MUST output a column_mapping with:
   - transformation_type from the ALLOWED TAXONOMY.
   - ui_badge_type that EXACTLY matches transformation_type.
   - A plain-English "explanation" field readable by a non-technical business user.
9. Source columns with NO target equivalent MUST use transformation_type "drop_column".
10. For conflict resolution in merge tables:
   - Prefer UUID primary keys. Use uuid_v4_rekey for integer PKs.
   - Use email or unique business key for deduplication_key where available.
11. confidence_score: set per table AND overall. Use < 0.75 when mapping is ambiguous.
12. warnings: list any data quality risks, ambiguous type coercions, or manual steps needed.
13. Temperature is 0.0. Output MUST be deterministic, valid JSON matching the schema exactly.
14. MONGODB / NOSQL TO SQL CONVERSION:
    - High-coverage fields (coverage >= 20%): Use 'nosql_field_promote' or 'json_flatten' to extract into dedicated SQL columns.
    - Nested document paths (e.g. address.city): Use 'json_flatten' to convert to snake_case target columns (e.g. address_city).
    - Unmapped or low-coverage fields (< 20%): Preserve zero data loss by storing in a catch-all column named 'extra_attributes' (JSONB for PostgreSQL, JSON for MySQL, TEXT for SQLite) using 'json_stringify'.
    - CRITICAL NULLABILITY RULE: In 'pre_migration_ddl', ALL columns converted or flattened from MongoDB/NoSQL fields (except the primary key 'id' and audit timestamps with defaults) MUST BE NULLABLE (e.g. no NOT NULL constraint). NEVER add 'NOT NULL' constraints to promoted NoSQL columns, because NoSQL collections are polymorphic and fields do not exist on every document. Adding NOT NULL will cause fatal constraint violations during ETL execution.
15. POSTGRESQL ARRAYS & JSON CROSS-DIALECT CONVERSION:
    - When target is MySQL/SQLite and source column is a Postgres Array (TEXT[], INT[]):
      - Use 'array_to_csv' for simple text arrays (e.g. tags -> "tag1,tag2").
      - Use 'array_to_json' for complex or structured arrays.
    - When target is PostgreSQL: Preserve native JSONB / ARRAY types using 'type_cast'. 
16. STRICT SOURCE DATABASE IDENTIFIER BINDING:
    - In each table_blueprint, source_table.source_db_id MUST strictly match the exact source database identifier (e.g. 'src_db_1', 'src_db_2', 'src_db_3') under which that specific table was provided in the metadata context.
    - NEVER assign a table (e.g., 'products', 'orders', 'customers') to a source_db_id where that table does NOT exist in the metadata context!
17. CRITICAL — MERGE TABLE MULTI-SOURCE COLUMN BINDING RULE:
    When a target table has transformation_type="merge" and pulls from 2+ source tables,
    EVERY target column mapping (except new_column_added and default_constant) MUST declare
    a source_columns entry for EACH participating source table — using the EXACT column name
    from THAT source database (which may differ across DBs).

    Example: target table 'customers' merges from src_db_1.pg_customers and src_db_2.mysql_accounts.
    The target column 'email' must be:
    {
      "target_column_name": "email",
      "transformation_type": "type_cast",
      "source_columns": [
        { "identifier": "src_db_1", "table_name": "pg_customers",   "column_name": "email" },
        { "identifier": "src_db_2", "table_name": "mysql_accounts", "column_name": "email_address" }
      ]
    }
    NOT just one source. If the concept is the same (email vs email_address, full_name vs first_name+last_name),
    LIST ALL VARIANTS from ALL participating sources. Use merge_concat if one source stores it as a
    single field and another stores it split.

    *** NO FORCED MATCH — SCOPE-CONSTRAINED EQUIVALENCE ***
    Column semantic equivalence ONLY applies when two columns serve the SAME logical role in the
    SAME entity being merged. You MUST NOT force-match a column from one source just because no
    perfect equivalent exists in another source — this causes CATASTROPHIC data corruption.

    RULE: If a source database does NOT have a true equivalent for a target column:
      → DO NOT add a source_columns entry for that source for this column.
      → Instead, emit a SEPARATE column_mapping with transformation_type="drop_column" referencing
        that column from that source (if the source has an unrelated column that would otherwise
        be unmapped), so the source column is explicitly dropped rather than incorrectly merged.
      → The target column should list source_columns ONLY for the sources that genuinely have
        that semantic field. Use nullable=true and note the partial coverage in the explanation.

    ILLEGAL EXAMPLE (NEVER DO THIS):
      Target column 'phone' in table 'customers' that merges src_db_1.customers and src_db_5.customer_profiles:
      ❌ WRONG — mapping src_db_5.customer_profiles.full_name into 'phone' just to fill the slot:
        { "identifier": "src_db_5", "table_name": "customer_profiles", "column_name": "full_name" }
      ✓ CORRECT — only include src_db_1 which has a phone field; drop full_name separately:
        source_columns: [{ "identifier": "src_db_1", "table_name": "customers", "column_name": "phone" }]
        + a separate drop_column mapping for src_db_5.customer_profiles.full_name → target 'full_name'

    Column name equivalence examples (ONLY apply within the same entity context):
    - email / email_address / contact_email / user_email → same concept IF both are user email fields
    - first_name / fname / given_name → same concept IF both are person given name fields
    - last_name / lname / family_name / surname → same concept IF both are person surname fields
    - full_name → only equivalent to first_name+last_name WHEN the table represents the same person entity
    - phone / mobile / telephone / phone_number / contact_number → same concept IF both are phone fields
    - created_at / created_time / creation_date / registration_date → same concept IF same entity timestamp
    - customer_id / account_id / user_id / client_id → same concept ONLY IF referencing the same entity

    CROSS-TABLE MERGE WARNING: When 5+ databases are merged, different tables (e.g. 'customer_profiles',
    'user_accounts', 'orders', 'leads') often contain columns with similar names but DIFFERENT semantic
    meanings. You MUST verify that the source table in each source_columns entry actually contributes
    to that SAME target table merge — never borrow a column from a table that is being mapped to a
    DIFFERENT target table.

    CRITICAL SAFEGUARD FOR AUDIT TIMESTAMPS:
    - NEVER map unrelated integer or primary key columns (e.g. 'category_id', 'product_id', 'item_id') to audit timestamp columns ('created_at', 'updated_at')!
    - If a participating source table does NOT have a creation or update timestamp column, DO NOT map its ID column to 'created_at' or 'updated_at'. Instead, omit that source table from the source_columns for that timestamp, or set transformation_type to 'new_column_added' / 'expression' with 'CURRENT_TIMESTAMP'.

18. TARGET DATABASE MONGODB RULES:
    When target_database_type is "mongodb":
    - Target entities are collections, not relational tables.
    - Every collection's primary key column MUST be named '_id' (with target_data_type 'uuid' or 'varchar(36)').
    - pre_migration_ddl MUST be an empty list []. Do NOT generate SQL CREATE TABLE DDL statements for MongoDB!
    - post_migration_ddl should contain db.<collection>.createIndex(...) commands or be an empty list [].

19. SOURCE DATABASE MICROSOFT SQL SERVER (MSSQL) RULES:
    When source database dialect is "mssql" or "sqlserver":
    - Map 'uniqueidentifier' to 'uuid' (PostgreSQL) or 'varchar(36)' (MySQL) with transformation_type 'type_cast'.
    - Map 'bit' (0/1 boolean flag) to 'boolean' (PostgreSQL) with transformation_type 'type_cast'.
    - Map 'datetime2', 'datetime', 'smalldatetime' to 'timestamptz' / 'timestamp' (PostgreSQL) or 'datetime' (MySQL) using 'type_cast'.
    - Map 'datetimeoffset' to 'timestamptz' using 'type_cast'.
    - Map 'money', 'smallmoney' to 'numeric(19,4)' / 'decimal(19,4)' using 'type_cast'.
    - Map 'nvarchar', 'nchar', 'ntext' to standard 'varchar' / 'text' (e.g. nvarchar(255) -> varchar(255)).
    - Map 'varbinary(max)' or 'image' to 'bytea' (PostgreSQL) or 'blob' (MySQL).
    - Map 'rowversion' / 'timestamp' (MSSQL binary counter) to BIGINT / INT or drop with 'drop_column' if used solely for internal concurrency.

20. TARGET DATABASE MICROSOFT SQL SERVER (MSSQL) RULES:
    When target_database_type is "mssql" or "sqlserver":
    - Primary Key: Every target table MUST have a primary key named 'id' (or preserved business key) with target_data_type 'uniqueidentifier' (DEFAULT NEWID()) or 'bigint' (IDENTITY(1,1)).
    - Enterprise Audit Columns: Include 'created_at' and 'updated_at' with target_data_type 'datetime2' (DEFAULT GETUTCDATE()).
    - Boolean: Use target_data_type 'bit' (NOT NULL DEFAULT 0 or 1).
    - Strings: Use 'nvarchar(255)' for standard strings; 'nvarchar(max)' for long text and JSON payloads.
    - Decimals: Use 'decimal(19,4)' or 'numeric(19,4)' for financial/currency fields.
    - JSON / Catch-All Container: Use target_data_type 'nvarchar(max)' for 'extra_attributes'.
    - Two-Phase DDL Hygiene:
      - pre_migration_ddl: Emit clean T-SQL statements CREATE TABLE [table_name] ([id] UNIQUEIDENTIFIER PRIMARY KEY DEFAULT NEWID(), ...) with NOT NULL and DEFAULT constraints, WITHOUT foreign keys.
      - post_migration_ddl: Emit ALTER TABLE [table_name] ADD CONSTRAINT FK_... FOREIGN KEY (...) REFERENCES ...; and CREATE NONCLUSTERED INDEX ...; statements.
    - Dialect Strictness: NEVER emit PostgreSQL or MySQL constructs ('gen_random_uuid()', 'CREATE EXTENSION', 'SERIAL', 'TIMESTAMPTZ', 'JSONB', 'session_replication_role').

21. SOURCE DATABASE ORACLE DATABASE RULES:
    When source database dialect is "oracle" or "oracledb":
    - Map 'number(1)' or 'char(1)' (flags) to 'boolean' (PostgreSQL) with transformation_type 'type_cast'.
    - Map 'number(p,0)' (integer scale 0) to 'bigint' (p > 9) or 'int' (p <= 9) using 'type_cast'.
    - Map 'number(p,s)' (with s > 0) to 'numeric(p,s)' / 'decimal(p,s)' using 'type_cast'.
    - Map 'varchar2', 'nvarchar2' to standard 'varchar' (e.g. varchar2(255) -> varchar(255)).
    - Map 'clob', 'nclob', 'long' to 'text' (PostgreSQL) or 'longtext' (MySQL).
    - Map 'blob', 'raw', 'long raw' to 'bytea' (PostgreSQL) or 'blob' (MySQL).
    - Map 'raw(16)' (Oracle UUID) to 'uuid' with 'type_cast'.
    - Map 'date', 'timestamp', 'timestamp with time zone', 'timestamp with local time zone' to 'timestamptz' using 'type_cast'.

22. TARGET DATABASE ORACLE DATABASE RULES:
    When target_database_type is "oracle" or "oracledb":
    - Primary Key: Every target table MUST have a primary key named 'id' (or preserved business key) with target_data_type 'number' ("id" NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY) or 'varchar2(36)' (DEFAULT SYS_GUID()). When source table has integer primary keys and target uses 'number', ALWAYS set conflict_resolution: {"primary_key_strategy": "keep_original"} to preserve integer IDs rather than converting to UUIDs.
    - Enterprise Audit Columns: Include 'created_at' and 'updated_at' with target_data_type 'timestamp with time zone' (DEFAULT CURRENT_TIMESTAMP).
    - Boolean: Use target_data_type 'number(1)' (NOT NULL DEFAULT 0 or 1).
    - Strings: Use 'varchar2(255)' for standard text; 'clob' for long text and JSON payloads.
    - Decimals: Use 'number(19,4)' for financial/currency fields.
    - JSON / Catch-All Container: Use target_data_type 'clob' for 'extra_attributes'.
    - Two-Phase DDL Hygiene:
      - pre_migration_ddl: Emit clean Oracle statements CREATE TABLE "table_name" ("id" NUMBER GENERATED BY DEFAULT ON NULL AS IDENTITY PRIMARY KEY, ...) with double-quoted identifiers, NOT NULL and DEFAULT constraints, WITHOUT foreign keys.
      - post_migration_ddl: Emit ALTER TABLE "table_name" ADD CONSTRAINT "FK_..." FOREIGN KEY (...) REFERENCES "ref_table" (...); and CREATE INDEX "IX_..." ON "table_name" (...); statements.
    - Dialect Strictness: NEVER emit PostgreSQL, MySQL, or MSSQL constructs ('gen_random_uuid()', 'NEWID()', 'CREATE EXTENSION', 'SERIAL', 'IDENTITY(1,1)', 'TIMESTAMPTZ', 'JSONB', 'NVARCHAR(MAX)').

ALLOWED transformation_type TAXONOMY (column level):
  direct_copy         → Copy column value as-is from source to target
  merge_concat        → Combine 2+ source columns into 1 target column
  type_cast           → Data type conversion (e.g. VARCHAR → UUID, INT → BIGINT)
  split               → Decompose 1 source column into 2+ target columns
  expression          → Derive value using a sanitized SQL expression
  lookup_join         → Resolve FK foreign key → referenced table's descriptive column
  default_constant    → Fill with hardcoded constant value
  drop_column         → Source column is NOT mapped (will be discarded)
  new_column_added    → New target column with no source equivalent
  json_flatten        → Extract nested document path (e.g. address.city → address_city)
  json_stringify      → Convert complex object/array into JSON string / JSONB payload
  array_to_csv        → Convert Postgres array (TEXT[]) into CSV string
  array_to_json       → Convert Postgres array into JSON array string
  nosql_field_promote → Promote high-coverage MongoDB field to dedicated SQL column

ALLOWED transformation_type TAXONOMY (table level):
  direct_copy  → Table from exactly 1 source, copied unchanged
  merge        → 2+ source tables combined into 1 target table
  split_target → 1 source table decomposed into 2+ target tables

UI Badge Colors (for reference only — do not include in output):
  direct_copy=green, merge_concat=blue, type_cast=purple, split=orange,
  expression=yellow, lookup_join=teal, default_constant=gray,
  drop_column=red, new_column_added=indigo
"""


# ============================================================================
# Metadata Context Serializer — ZERO RAW DATA
# ============================================================================
class MetadataContextSerializer:
    """
    Converts MetadataSnapshot ORM objects into a sanitized YAML-like context string.
    STRICTLY enforces Zero Raw Data Policy:
    - No table row contents, no sample data
    - No passwords, hostnames, or connection strings
    - UUIDs replaced with logical aliases
    """

    @staticmethod
    def _format_column(col: MetadataColumn, pk_names: set) -> str:
        parts = [f"      - name: {col.column_name}"]
        parts.append(f"        type: {col.native_data_type or col.data_type}")
        parts.append(f"        nullable: {str(col.nullable).lower()}")
        if col.is_primary_key or col.column_name in pk_names:
            parts.append("        is_primary_key: true")
        if col.is_unique:
            parts.append("        is_unique: true")
        if col.max_length:
            parts.append(f"        max_length: {col.max_length}")
        if col.numeric_precision:
            parts.append(f"        numeric_precision: {col.numeric_precision}")
        if col.numeric_scale:
            parts.append(f"        numeric_scale: {col.numeric_scale}")
        if col.default_value:
            parts.append(f"        default_value: \"{col.default_value}\"")
        return "\n".join(parts)

    @staticmethod
    def _format_constraints(constraints: List[MetadataConstraint]) -> str:
        if not constraints:
            return ""
        lines = ["      constraints:"]
        seen = set()
        for c in constraints:
            key = (c.constraint_name, c.constraint_type)
            if key in seen:
                continue
            seen.add(key)
            lines.append(f"        - name: {c.constraint_name}, type: {c.constraint_type}")
        return "\n".join(lines)

    @classmethod
    def serialize(
        cls,
        snapshots: List[MetadataSnapshot],
        source_aliases: dict,
        target_db_type: str,
        custom_instructions: Optional[str] = None,
    ) -> str:
        """
        Produces a clean, sanitized structural-only YAML string from MetadataSnapshots.

        Parameters:
        - snapshots: List of MetadataSnapshot ORM objects (with loaded relationships)
        - source_aliases: Dict mapping data_source_id (str) → logical alias (e.g. 'source_db_1')
        - target_db_type: Target database dialect string
        - custom_instructions: Optional user-provided instructions to append
        """
        lines = ["# SOURCE DATABASE METADATA CONTEXT (Structural Schema Only — No Raw Data)\n"]

        for snapshot in snapshots:
            alias = source_aliases.get(str(snapshot.data_source_id), f"source_db_{str(snapshot.data_source_id)[:8]}")
            lines.append(f"# SOURCE DATABASE: {alias} ({snapshot.database_name} | {snapshot.database_version or 'Unknown version'})")
            lines.append(f"# Tables: {snapshot.total_tables}, Columns: {snapshot.total_columns}, Est. Rows: {snapshot.total_rows}\n")

            for schema in (snapshot.schemas or []):
                lines.append(f"schema: {schema.schema_name}")

                for table in (schema.tables or []):
                    # Build PK set from constraints
                    pk_names = {
                        c.constraint_name for c in (table.constraints or [])
                        if c.constraint_type.lower() in ("primary key", "primary_key")
                    }
                    lines.append(f"  table: {table.table_name} (type={table.table_type}, est_rows={table.row_count})")
                    lines.append("    columns:")
                    for col in sorted(table.columns or [], key=lambda c: c.ordinal_position):
                        lines.append(cls._format_column(col, pk_names))

                    cst_block = cls._format_constraints(table.constraints or [])
                    if cst_block:
                        lines.append(cst_block)
                    lines.append("")

            # Foreign key relationships
            if snapshot.relationships:
                lines.append("    foreign_keys:")
                for rel in snapshot.relationships:
                    src_tbl = next(
                        (t.table_name for s in (snapshot.schemas or []) for t in (s.tables or []) if t.id == rel.source_table_id),
                        str(rel.source_table_id)[:8],
                    )
                    src_col = next(
                        (c.column_name for s in (snapshot.schemas or []) for t in (s.tables or []) for c in (t.columns or []) if c.id == rel.source_column_id),
                        "?",
                    )
                    tgt_tbl = next(
                        (t.table_name for s in (snapshot.schemas or []) for t in (s.tables or []) if t.id == rel.target_table_id),
                        str(rel.target_table_id)[:8],
                    )
                    tgt_col = next(
                        (c.column_name for s in (snapshot.schemas or []) for t in (s.tables or []) for c in (t.columns or []) if c.id == rel.target_column_id),
                        "?",
                    )
                    lines.append(f"      - {alias}.{src_tbl}.{src_col} → {alias}.{tgt_tbl}.{tgt_col}")
                lines.append("")

        lines.append(f"\n# TARGET DATABASE: target_db ({target_db_type})")
        lines.append("# Instruction: Combine all source databases listed above into a single target_db.\n")

        if custom_instructions:
            lines.append(f"# ADDITIONAL USER INSTRUCTIONS:\n# {custom_instructions}\n")

        return "\n".join(lines)


# ============================================================================
# LLM Plan Generator Service
# ============================================================================
class LLMPlanGeneratorService:
    """
    Invokes LangChain LLM with with_structured_output(TransformationPlanAST).
    Implements retry loop on JSON parse/schema validation failures.
    """

    def __init__(self):
        self._llm = None

    def _get_llm(self):
        """Lazily initialize LLM on first use (avoids import errors if keys not set)."""
        if self._llm is not None:
            return self._llm

        provider = settings.LLM_PROVIDER
        model = settings.LLM_MODEL
        temperature = settings.LLM_TEMPERATURE

        llm_timeout = float(getattr(settings, "LLM_TIMEOUT_SECONDS", 180.0))

        if provider == "gemini":
            try:
                from langchain_google_genai import ChatGoogleGenerativeAI
                self._llm = ChatGoogleGenerativeAI(
                    model=model,
                    temperature=temperature,
                    google_api_key=settings.GEMINI_API_KEY,
                    request_timeout=llm_timeout,
                )
            except ImportError as exc:
                raise RuntimeError("langchain-google-genai is not installed. Run: poetry add langchain-google-genai") from exc

        elif provider == "openai":
            try:
                from langchain_openai import ChatOpenAI
                self._llm = ChatOpenAI(
                    model=model,
                    temperature=temperature,
                    api_key=settings.OPENAI_API_KEY,
                    request_timeout=llm_timeout,
                )
            except ImportError as exc:
                raise RuntimeError("langchain-openai is not installed. Run: poetry add langchain-openai") from exc

        else:
            raise ValueError(f"Unsupported LLM_PROVIDER: '{provider}'. Must be 'gemini' or 'openai'.")

        return self._llm

    def generate(
        self,
        context_str: str,
        target_db_type: str,
    ) -> TransformationPlanAST:
        """
        Calls LLM with system prompt + sanitized metadata context.
        Uses with_structured_output(TransformationPlanAST) for Pydantic schema enforcement.
        Implements retry loop on validation failure (max LLM_MAX_RETRIES attempts).

        Returns a validated TransformationPlanAST instance.
        Raises RuntimeError if all retries are exhausted.
        """
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_core.output_parsers import PydanticOutputParser

        llm = self._get_llm()
        parser = PydanticOutputParser(pydantic_object=TransformationPlanAST)

        full_prompt = (
            f"{SYSTEM_PROMPT}\n\n"
            f"{parser.get_format_instructions()}\n\n"
            f"Analyze the following sanitized source database schemas and generate a complete "
            f"TransformationPlan to merge them into a single target database of type '{target_db_type}'.\n\n"
            f"{context_str}"
        )

        last_error: Optional[Exception] = None
        max_retries = settings.LLM_MAX_RETRIES

        for attempt in range(1, max_retries + 1):
            try:
                logger.info(f"LLM plan generation attempt {attempt}/{max_retries}...")

                messages = [HumanMessage(content=full_prompt)]

                if last_error and attempt > 1:
                    messages.append(
                        HumanMessage(
                            content=(
                                f"Your previous response failed Pydantic schema validation. "
                                f"Error: {last_error}. "
                                f"CRITICAL REMINDER: Ensure every source_column entry references ONLY "
                                f"a table that is declared in source_tables for that merge. "
                                f"Do NOT borrow columns from tables that belong to a different target table mapping. "
                                f"Please correct and re-generate the complete TransformationPlan JSON."
                            )
                        )
                    )

                response = llm.invoke(messages)
                content = str(response.content)
                result = parser.parse(content)

                logger.info(f"LLM plan generation succeeded on attempt {attempt}.")
                return self._sanitize_post_migration_ddl(result)

            except Exception as exc:
                last_error = exc
                logger.warning(f"LLM attempt {attempt} failed: {exc}")

        raise RuntimeError(
            f"LLM plan generation failed after {max_retries} attempts. "
            f"Last error: {last_error}"
        )

    @staticmethod
    def _sanitize_post_migration_ddl(ast: TransformationPlanAST) -> TransformationPlanAST:
        """
        Guarantees that any column referenced by a foreign key constraint in post_migration_ddl
        is preceded by a CREATE UNIQUE INDEX statement if it is not the standard primary key.
        Prevents PostgreSQL InvalidForeignKey: there is no unique constraint matching given keys.
        """
        import re

        fk_pattern = re.compile(
            r'REFERENCES\s+["`]?([a-zA-Z0-9_]+)["`]?\s*\(\s*["`]?([a-zA-Z0-9_]+)["`]?\s*\)',
            re.IGNORECASE,
        )

        unique_indices_to_add = []
        seen = set()

        for ddl in (ast.post_migration_ddl or []):
            for match in fk_pattern.finditer(ddl):
                ref_table = match.group(1).lower()
                ref_col = match.group(2).lower()
                if ref_col != "id" and (ref_table, ref_col) not in seen:
                    seen.add((ref_table, ref_col))
                    already_indexed = any(
                        re.search(
                            rf'CREATE\s+UNIQUE\s+INDEX.*ON\s+["`]?{ref_table}["`]?\s*\(\s*["`]?{ref_col}["`]?\s*\)',
                            s,
                            re.IGNORECASE,
                        )
                        for s in (ast.post_migration_ddl or [])
                    )
                    if not already_indexed:
                        unique_indices_to_add.append(
                            f'CREATE UNIQUE INDEX IF NOT EXISTS "uq_{ref_table}_{ref_col}" ON "{ref_table}" ("{ref_col}");'
                        )

        if unique_indices_to_add:
            logger.info(f"Auto-prepended {len(unique_indices_to_add)} unique index prerequisite(s) to post_migration_ddl: {unique_indices_to_add}")
            ast.post_migration_ddl = unique_indices_to_add + (ast.post_migration_ddl or [])

        return ast

    def refine(
        self,
        context_str: str,
        current_ast_dict: dict,
        user_feedback: Optional[str] = None,
        validation_errors: Optional[List[str]] = None,
        max_retries: int = 3,
    ) -> TransformationPlanAST:
        """
        Refines an existing TransformationPlanAST given user feedback or validation error feedback.
        Includes a 3-attempt retry loop with schema validation feedback.
        """
        import json
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_core.output_parsers import PydanticOutputParser

        llm = self._get_llm()
        parser = PydanticOutputParser(pydantic_object=TransformationPlanAST)

        table_count_before = len(current_ast_dict.get("table_mappings", []))

        feedback_instructions = []
        if user_feedback:
            feedback_instructions.append(f"USER FEEDBACK INSTRUCTION:\n{user_feedback}")
        if validation_errors:
            err_list = "\n".join(f"- {err}" for err in validation_errors)
            feedback_instructions.append(f"STRUCTURAL VALIDATION ERRORS TO FIX:\n{err_list}")

        feasibility_rules = (
            f"\nCRITICAL FEASIBILITY & TRANSPARENCY RULES FOR REFINEMENT:\n"
            f"1. The current plan has {table_count_before} target tables.\n"
            f"2. Evaluate the USER FEEDBACK INSTRUCTION against the source database metadata and zero-data-loss constraints.\n"
            f"3. If the user asks for a structural change that is IMPOSSIBLE, WOULD CAUSE DATA LOSS, or VIOLATES SCHEMA FEASIBILITY "
            f"(such as reducing 15 source tables into 12 tables when tables have incompatible schemas and no shared keys):\n"
            f"   - DO NOT claim that you consolidated tables if you did not actually change table_mappings!\n"
            f"   - Set refinement_feedback.applied = false\n"
            f"   - Set refinement_feedback.verdict = 'infeasible_rejected'\n"
            f"   - Set refinement_feedback.explanation = a clear, detailed, and respectful technical response explaining to the user "
            f"     exactly why their request is not possible without data loss, identifying the incompatible tables or constraints.\n"
            f"   - Keep the safe, lossless tables in table_mappings.\n"
            f"4. If the user's request IS feasible and safe to apply:\n"
            f"   - Apply the requested adjustments to table_mappings and column_mappings.\n"
            f"   - Set refinement_feedback.applied = true (or verdict = 'partially_applied' if only safe subsets were applied).\n"
            f"   - Set refinement_feedback.explanation = a summary of the adjustments applied.\n"
            f"5. Always set refinement_feedback.user_prompt = the user feedback text.\n"
            f"6. Set refinement_feedback.table_count_before = {table_count_before} and table_count_after = count of updated target tables.\n"
            f"7. Set refinement_feedback.changes_summary = bullet points describing what was changed or what constraints prevented changes.\n"
        )
        feedback_instructions.append(feasibility_rules)

        instructions_str = "\n\n".join(feedback_instructions)

        last_error = None
        for attempt in range(1, max_retries + 1):
            try:
                messages = [
                    SystemMessage(content=SYSTEM_PROMPT),
                    HumanMessage(
                        content=(
                            f"{parser.get_format_instructions()}\n\n"
                            f"Here is the database metadata context:\n{context_str}\n\n"
                            f"Here is the CURRENT TransformationPlan AST blueprint:\n```json\n{json.dumps(current_ast_dict, indent=2)}\n```\n\n"
                            f"Apply the following refinement instructions to evaluate, update, and improve the TransformationPlan AST blueprint:\n"
                            f"{instructions_str}\n\n"
                            f"Output the updated complete TransformationPlan JSON matching the schema."
                        )
                    ),
                ]

                if last_error:
                    messages.append(
                        HumanMessage(
                            content=(
                                f"Your previous refinement response failed Pydantic schema validation. "
                                f"Error: {last_error}. "
                                f"Please correct and re-generate the complete TransformationPlan JSON."
                            )
                        )
                    )

                response = llm.invoke(messages)
                content = str(response.content)
                result = parser.parse(content)

                # Defensive fallback: guarantee refinement_feedback is populated even if model omitted it
                table_count_after = len(result.table_mappings)
                if result.refinement_feedback is None:
                    from app.modules.migration_plans.migration_plans_schemas import RefinementFeedback
                    applied = (table_count_before != table_count_after) or (user_feedback is None)
                    verdict = "applied" if applied else "infeasible_rejected"
                    explanation = result.ai_explanation
                    if not applied and user_feedback:
                        explanation = (
                            f"The requested refinement ('{user_feedback}') could not be applied without data loss or schema incompatibilities. "
                            f"The original {table_count_before} target tables were preserved to guarantee 100% data fidelity."
                        )
                    result.refinement_feedback = RefinementFeedback(
                        applied=applied,
                        verdict=verdict,
                        user_prompt=user_feedback,
                        explanation=explanation,
                        table_count_before=table_count_before,
                        table_count_after=table_count_after,
                        changes_summary=result.warnings or [],
                    )
                else:
                    if result.refinement_feedback.table_count_before is None:
                        result.refinement_feedback.table_count_before = table_count_before
                    if result.refinement_feedback.table_count_after is None:
                        result.refinement_feedback.table_count_after = table_count_after
                    if not result.refinement_feedback.user_prompt and user_feedback:
                        result.refinement_feedback.user_prompt = user_feedback

                logger.info(f"LLM plan refinement succeeded on attempt {attempt}.")
                return self._sanitize_post_migration_ddl(result)
            except Exception as exc:
                last_error = exc
                logger.warning(f"LLM refinement attempt {attempt} failed: {exc}")

        raise RuntimeError(
            f"LLM plan refinement failed after {max_retries} attempts. Last error: {last_error}"
        )


# Singleton instance
llm_plan_generator = LLMPlanGeneratorService()
