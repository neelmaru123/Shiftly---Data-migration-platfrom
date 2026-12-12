"""
Migration Plans Engine — Deterministic Migration Feasibility Validator (Open/Closed Principle).

Validates TransformationPlanAST blueprints against actual introspected MetadataSnapshots
using an extensible, stage-based validation pipeline.
Detects missing tables/columns, illegal type conversions, broken PK/FK links, and deduplication flaws.
Allows injecting new validation stages and enterprise rules without modifying the validator core.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import logging
import re
from typing import Any, Dict, List, Optional, Set
from pydantic import BaseModel

from app.modules.metadata.metadata_models import MetadataSnapshot
from app.modules.migration_plans.migration_plans_schemas import TransformationPlanAST

logger = logging.getLogger(__name__)


class PlanValidationResult(BaseModel):
    """Output of the deterministic schema feasibility check."""
    is_valid: bool
    errors: List[str]
    warnings: List[str]
    explanation: str


@dataclass
class PlanValidationContext:
    """Encapsulates the AST, metadata snapshots, lookup tables, and diagnostics."""
    ast: TransformationPlanAST
    snapshots: List[MetadataSnapshot]
    alias_map: Optional[Dict[str, str]] = None
    lookup: Dict[str, Dict[str, Dict[str, str]]] = field(default_factory=dict)
    target_tables: Set[str] = field(default_factory=set)
    pk_type_by_table: Dict[str, str] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# =============================================================================
# Open/Closed Validation Stages Architecture
# =============================================================================

class BaseValidationStage(ABC):
    """
    Abstract Base Class for migration plan validation stages.
    Adheres to Single Responsibility Principle (SRP) and Open/Closed Principle (OCP).
    """
    stage_code: str
    priority: int = 100

    @abstractmethod
    def validate(self, ctx: PlanValidationContext) -> None:
        """Executes stage validation logic and appends errors/warnings to ctx."""
        pass


class EmptyMappingsValidationStage(BaseValidationStage):
    """Stage 0: Validates that transformation plan contains at least 1 table mapping."""
    stage_code = "STAGE_0_EMPTY_MAPPINGS"
    priority = 10

    def validate(self, ctx: PlanValidationContext) -> None:
        if len(ctx.ast.table_mappings) == 0:
            ctx.errors.append("Transformation plan contains 0 target table mappings. At least 1 target table mapping is required.")


class PreMigrationDDLResolutionStage(BaseValidationStage):
    """Parses pre_migration_ddl, registers created target tables, and synchronizes FK/PK data types."""
    stage_code = "STAGE_PRE_DDL_RESOLUTION"
    priority = 20

    def validate(self, ctx: PlanValidationContext) -> None:
        create_tbl_pattern = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_\"\.]+)", re.IGNORECASE)
        for ddl in ctx.ast.pre_migration_ddl:
            matches = create_tbl_pattern.findall(ddl)
            for tbl in matches:
                clean_tbl = tbl.strip('"').split(".")[-1].lower()
                ctx.target_tables.add(clean_tbl)

        # Synchronize Foreign Key & Primary Key Data Types
        for tm in ctx.ast.table_mappings:
            for cm in tm.column_mappings:
                if cm.is_primary_key or cm.target_column_name in ("id", "_id"):
                    ctx.pk_type_by_table[tm.target_table_name.lower()] = (cm.target_data_type or "uuid").lower()

        for tm in ctx.ast.table_mappings:
            for cm in tm.column_mappings:
                cname = (cm.target_column_name or "").lower()
                if cname.endswith("_id") and not cm.is_primary_key and cname not in ("id", "_id"):
                    base_name = cname[:-3]
                    candidates = [
                        base_name,
                        f"{base_name}s",
                        f"{base_name}es",
                        f"{base_name[:-1]}ies" if base_name.endswith("y") else "",
                    ]
                    ref_table = next(
                        (cand for cand in candidates if cand and cand in ctx.pk_type_by_table and cand != tm.target_table_name.lower()),
                        None,
                    )
                    if ref_table and "uuid" in ctx.pk_type_by_table[ref_table]:
                        cur_dtype = (cm.target_data_type or "").lower()
                        if "uuid" not in cur_dtype:
                            cm.target_data_type = "uuid"
                            if cm.transformation_type == "direct_copy":
                                cm.transformation_type = "type_cast"
                                cm.ui_badge_type = "type_cast"
                            ctx.warnings.append(
                                f"Relational Consistency: Foreign key column '{cm.target_column_name}' in table "
                                f"'{tm.target_table_name}' was synchronized to target type 'uuid' to match parent table "
                                f"'{ref_table}' primary key."
                            )

        # Synchronize pre_migration_ddl column types with column_mappings target_data_type
        if ctx.ast.pre_migration_ddl:
            col_types_by_table: Dict[str, Dict[str, str]] = {}
            for tm in ctx.ast.table_mappings:
                tbl_key = tm.target_table_name.lower()
                col_types_by_table[tbl_key] = {}
                for cm in tm.column_mappings:
                    col_name = (cm.target_column_name or "").lower()
                    col_dtype = (cm.target_data_type or "").lower()
                    if col_name and col_dtype:
                        col_types_by_table[tbl_key][col_name] = col_dtype

            synced_ddl = []
            for ddl_stmt in ctx.ast.pre_migration_ddl:
                match = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_\"\.]+)", ddl_stmt, re.IGNORECASE)
                if match:
                    raw_tbl = match.group(1).strip('"').split(".")[-1].lower()
                    if raw_tbl in col_types_by_table:
                        tbl_cols = col_types_by_table[raw_tbl]
                        for c_name, c_dtype in tbl_cols.items():
                            if "uuid" in c_dtype:
                                pattern = re.compile(rf"\b({re.escape(c_name)})\s+(?:INT|INTEGER|BIGINT)\b", re.IGNORECASE)
                                ddl_stmt = pattern.sub(r"\1 UUID", ddl_stmt)
                            elif any(i_kw == c_dtype or c_dtype.startswith(i_kw) for i_kw in ("int", "bigint", "smallint", "integer")):
                                pattern = re.compile(rf"\b({re.escape(c_name)})\s+UUID\b", re.IGNORECASE)
                                ddl_stmt = pattern.sub(rf"\1 {c_dtype.upper()}", ddl_stmt)
                synced_ddl.append(ddl_stmt)
            ctx.ast.pre_migration_ddl = synced_ddl


class SourceTableExistenceStage(BaseValidationStage):
    """Stage A: Source Table and Database Alias Existence Check."""
    stage_code = "STAGE_A_SOURCE_TABLE_EXISTENCE"
    priority = 30

    def validate(self, ctx: PlanValidationContext) -> None:
        for table_map in ctx.ast.table_mappings:
            target_table_name = table_map.target_table_name
            ctx.target_tables.add(target_table_name.lower())

            for src_ref in table_map.source_tables:
                src_alias = src_ref.identifier
                src_tbl = src_ref.table_name.lower()

                if src_alias not in ctx.lookup:
                    matching_aliases = [a for a in ctx.lookup.keys() if src_alias in a or a in src_alias]
                    if not matching_aliases:
                        ctx.errors.append(
                            f"Table mapping '{target_table_name}': Referenced source database alias '{src_alias}' "
                            f"does not exist in metadata snapshots."
                        )
                        continue
                    src_alias = matching_aliases[0]

                if src_tbl not in ctx.lookup[src_alias]:
                    ctx.errors.append(
                        f"Table mapping '{target_table_name}': Referenced source table '{src_ref.table_name}' "
                        f"does not exist in source database '{src_alias}'."
                    )


class ColumnTypeCompatibilityStage(BaseValidationStage):
    """Stage B: Source Column Existence, Target Column Collisions, and Type Compatibility."""
    stage_code = "STAGE_B_COLUMN_COMPATIBILITY"
    priority = 40

    def validate(self, ctx: PlanValidationContext) -> None:
        for table_map in ctx.ast.table_mappings:
            target_table_name = table_map.target_table_name
            target_cols: Set[str] = set()

            for col_map in table_map.column_mappings:
                if col_map.target_column_name:
                    lower_tgt = col_map.target_column_name.lower()
                    if lower_tgt in target_cols:
                        ctx.errors.append(
                            f"Table mapping '{target_table_name}': Duplicate target column name '{col_map.target_column_name}' "
                            f"defined across multiple column mappings."
                        )
                    else:
                        target_cols.add(lower_tgt)

                if col_map.transformation_type == "merge_concat" and col_map.target_column_name:
                    combined_source_length = len(col_map.source_columns) * 255
                    target_max_len = getattr(col_map, "max_length", None)
                    if not target_max_len and col_map.target_data_type:
                        match = re.search(r"varchar\((\d+)\)", col_map.target_data_type.lower())
                        if match:
                            target_max_len = int(match.group(1))

                    if target_max_len and combined_source_length > target_max_len:
                        ctx.warnings.append(
                            f"Column '{col_map.target_column_name}' in '{target_table_name}': "
                            f"Concatenation of source columns (combined length estimate {combined_source_length}) "
                            f"may exceed target column max length constraint ({target_max_len})."
                        )

                for src_col in col_map.source_columns:
                    src_alias = src_col.identifier
                    src_tbl = src_col.table_name.lower()
                    src_cname = src_col.column_name.lower()

                    if src_alias in ctx.lookup and src_tbl in ctx.lookup[src_alias]:
                        tbl_cols = ctx.lookup[src_alias][src_tbl]
                        if src_cname not in tbl_cols:
                            ctx.errors.append(
                                f"Column mapping in '{target_table_name}': Source column '{src_col.column_name}' "
                                f"does not exist in table '{src_col.table_name}' in source '{src_alias}'."
                            )
                        else:
                            src_type = tbl_cols[src_cname]
                            tgt_type = (col_map.target_data_type or "").lower()

                            if (
                                col_map.transformation_type in ["direct_copy", "type_cast"]
                                and not col_map.expression_template
                            ):
                                if "text" in src_type or "char" in src_type or "varchar" in src_type:
                                    if any(t in tgt_type for t in ["int", "numeric", "float", "decimal", "double"]) and "cast" not in col_map.transformation_type:
                                        ctx.warnings.append(
                                            f"Column '{col_map.target_column_name}' in '{target_table_name}': "
                                            f"Casting string type '{src_type}' to numeric type '{tgt_type}' "
                                            f"without explicit conversion expression template."
                                        )


class MultiSourceColumnCompletenessStage(BaseValidationStage):
    """Stage B2: Multi-source column binding completeness for MERGE tables."""
    stage_code = "STAGE_B2_MERGE_COMPLETENESS"
    priority = 50

    def validate(self, ctx: PlanValidationContext) -> None:
        for table_map in ctx.ast.table_mappings:
            if table_map.transformation_type == "merge" and len(table_map.source_tables) > 1:
                source_identifiers = {st.identifier for st in table_map.source_tables}
                skip_types = {"new_column_added", "default_constant", "drop_column"}
                for col_map in table_map.column_mappings:
                    if col_map.transformation_type in skip_types:
                        continue
                    if not col_map.target_column_name:
                        continue
                    declared_identifiers = {sc.identifier for sc in col_map.source_columns}
                    missing = source_identifiers - declared_identifiers
                    if missing:
                        ctx.warnings.append(
                            f"MERGE Table '{table_map.target_table_name}': Target column '{col_map.target_column_name}' "
                            f"is missing source_columns entries for source(s): {sorted(missing)}. "
                            f"Rows from these sources will produce NULL values for this column, "
                            f"which may violate NOT NULL constraints. Add the correct column_name "
                            f"from each source database to source_columns."
                        )


class CrossTableScopeBindingStage(BaseValidationStage):
    """Stage B3: Cross-table column scope binding check for MERGE tables."""
    stage_code = "STAGE_B3_MERGE_SCOPE_BINDING"
    priority = 60

    def validate(self, ctx: PlanValidationContext) -> None:
        for table_map in ctx.ast.table_mappings:
            if table_map.transformation_type == "merge":
                declared_src_pairs = {
                    (st.identifier, st.table_name.lower()) for st in table_map.source_tables
                }
                skip_types = {"new_column_added", "default_constant", "lookup_join"}
                for col_map in table_map.column_mappings:
                    if col_map.transformation_type in skip_types:
                        continue
                    for src_col in col_map.source_columns:
                        pair = (src_col.identifier, src_col.table_name.lower())
                        if pair not in declared_src_pairs:
                            ctx.errors.append(
                                f"CRITICAL Cross-Table Column Binding Error in MERGE table '{table_map.target_table_name}': "
                                f"Target column '{col_map.target_column_name}' references source column "
                                f"'{src_col.column_name}' from '{src_col.identifier}.{src_col.table_name}', "
                                f"but that table is NOT declared as a source_table for this merge. "
                                f"Declared source tables: {[(s.identifier, s.table_name) for s in table_map.source_tables]}. "
                                f"This indicates the AI incorrectly borrowed a column from an unrelated table. "
                                f"Remove this source_column entry or add '{src_col.table_name}' to source_tables."
                            )


class DeduplicationKeyValidityStage(BaseValidationStage):
    """Stage C: Deduplication Key and Primary Key Strategy Validity."""
    stage_code = "STAGE_C_DEDUP_KEY_VALIDITY"
    priority = 70

    def validate(self, ctx: PlanValidationContext) -> None:
        for table_map in ctx.ast.table_mappings:
            target_cols = {cm.target_column_name.lower() for cm in table_map.column_mappings if cm.target_column_name}
            if table_map.conflict_resolution and table_map.conflict_resolution.deduplication_key:
                dedup_key = table_map.conflict_resolution.deduplication_key.lower()
                if dedup_key not in target_cols:
                    ctx.errors.append(
                        f"Table mapping '{table_map.target_table_name}': Deduplication key '{table_map.conflict_resolution.deduplication_key}' "
                        f"is not mapped as a target column."
                    )


class ForeignKeyHygieneStage(BaseValidationStage):
    """Stage D: Foreign Key & DDL Two-Phase Hygiene Check."""
    stage_code = "STAGE_D_FK_DDL_HYGIENE"
    priority = 80

    def validate(self, ctx: PlanValidationContext) -> None:
        fk_pattern = re.compile(r"REFERENCES\s+([a-zA-Z0-9_\"\.]+)", re.IGNORECASE)

        for ddl in ctx.ast.pre_migration_ddl:
            if "FOREIGN KEY" in ddl.upper() or "REFERENCES " in ddl.upper():
                ctx.errors.append(
                    f"Pre-migration DDL Hygiene Error: Statement '{ddl[:60]}...' contains a FOREIGN KEY constraint. "
                    f"All foreign keys must be executed in post_migration_ddl after data streaming is complete."
                )

        for ddl in ctx.ast.post_migration_ddl:
            matches = fk_pattern.findall(ddl)
            for ref_tbl in matches:
                clean_tbl = ref_tbl.strip('"').split(".")[-1].lower()
                if clean_tbl not in ctx.target_tables:
                    exists_in_source = any(clean_tbl in ctx.lookup[alias] for alias in ctx.lookup)
                    if not exists_in_source:
                        ctx.errors.append(
                            f"Post-migration DDL FK constraint references non-existent target table '{clean_tbl}'."
                        )


class CircularForeignKeyDetectionStage(BaseValidationStage):
    """Stage D2: Circular Foreign Key Cycle Detection."""
    stage_code = "STAGE_D2_CIRCULAR_FK_DETECTION"
    priority = 90

    def validate(self, ctx: PlanValidationContext) -> None:
        fk_graph: Dict[str, Set[str]] = {}
        fk_pattern = re.compile(r"REFERENCES\s+([a-zA-Z0-9_\"\.]+)", re.IGNORECASE)
        alter_tbl_pattern = re.compile(r"ALTER\s+TABLE\s+([a-zA-Z0-9_\"\.]+)", re.IGNORECASE)

        for ddl in ctx.ast.post_migration_ddl:
            source_tbl_match = alter_tbl_pattern.search(ddl)
            if not source_tbl_match:
                source_tbl_match = re.search(r"CREATE\s+TABLE\s+([a-zA-Z0-9_\"\.]+)", ddl, re.IGNORECASE)

            if source_tbl_match:
                src_t = source_tbl_match.group(1).strip('"').split(".")[-1].lower()
                fk_targets = fk_pattern.findall(ddl)
                if src_t not in fk_graph:
                    fk_graph[src_t] = set()
                for target_t in fk_targets:
                    clean_target = target_t.strip('"').split(".")[-1].lower()
                    if clean_target != src_t:
                        fk_graph[src_t].add(clean_target)

        visited: Set[str] = set()
        rec_stack: Set[str] = set()

        def dfs_has_cycle(node: str) -> bool:
            visited.add(node)
            rec_stack.add(node)
            for neighbor in fk_graph.get(node, set()):
                if neighbor not in visited:
                    if dfs_has_cycle(neighbor):
                        return True
                elif neighbor in rec_stack:
                    return True
            rec_stack.remove(node)
            return False

        for node in fk_graph:
            if node not in visited:
                if dfs_has_cycle(node):
                    ctx.warnings.append(
                        f"Circular Foreign Key Dependency Notice: Post-migration DDL contains cyclic foreign key constraints "
                        f"involving target table '{node}'. Verify that constraints allow deferrable execution or order independence."
                    )
                    break


class ArchitectureStandardsStage(BaseValidationStage):
    """Stage E: Industry Database Architecture Standards Validation."""
    stage_code = "STAGE_E_ARCHITECTURE_STANDARDS"
    priority = 100

    def validate(self, ctx: PlanValidationContext) -> None:
        snake_case_pattern = re.compile(r"^[a-z0-9_]+$")
        for table_map in ctx.ast.table_mappings:
            tgt_tbl = table_map.target_table_name
            if table_map.conflict_resolution and table_map.conflict_resolution.primary_key_strategy:
                pk_strat = table_map.conflict_resolution.primary_key_strategy
                if pk_strat in ["uuid_v4_rekey", "prefix_id", "autoincrement_offset"] and len(table_map.source_tables) > 1:
                    ctx.warnings.append(
                        f"Table Architecture Notice: Target table '{tgt_tbl}' merges multiple sources using primary key strategy '{pk_strat}'. "
                        f"Dependent tables referencing '{tgt_tbl}' via foreign keys may require FK reconciliation."
                    )

            if not snake_case_pattern.match(tgt_tbl):
                ctx.warnings.append(
                    f"Table Architecture Standard Notice: Target table '{tgt_tbl}' is not in standard lowercase snake_case."
                )

            col_names = [col.target_column_name for col in table_map.column_mappings if col.target_column_name]
            has_id = any(c.lower() == "id" for c in col_names)
            if not has_id:
                ctx.warnings.append(
                    f"Table Architecture Standard Notice: Target table '{tgt_tbl}' lacks a standard 'id' primary key column."
                )

            for col in table_map.column_mappings:
                if col.target_column_name and not snake_case_pattern.match(col.target_column_name):
                    ctx.warnings.append(
                        f"Column Architecture Standard Notice: Target column '{col.target_column_name}' in table '{tgt_tbl}' is not in standard lowercase snake_case."
                    )


# =============================================================================
# ValidationPipeline (Open/Closed Orchestrator)
# =============================================================================

class ValidationPipeline:
    """Manages ordered validation stages. Open for extension, closed for modification."""

    def __init__(self, stages: Optional[List[BaseValidationStage]] = None):
        self._stages: List[BaseValidationStage] = stages if stages is not None else [
            EmptyMappingsValidationStage(),
            PreMigrationDDLResolutionStage(),
            SourceTableExistenceStage(),
            ColumnTypeCompatibilityStage(),
            MultiSourceColumnCompletenessStage(),
            CrossTableScopeBindingStage(),
            DeduplicationKeyValidityStage(),
            ForeignKeyHygieneStage(),
            CircularForeignKeyDetectionStage(),
            ArchitectureStandardsStage(),
        ]
        self._stages.sort(key=lambda s: s.priority)

    def register_stage(self, stage: BaseValidationStage) -> None:
        """Register a new custom validation stage."""
        self._stages.append(stage)
        self._stages.sort(key=lambda s: s.priority)

    def execute(self, ctx: PlanValidationContext) -> None:
        """Executes all registered validation stages in priority order."""
        for stage in self._stages:
            stage.validate(ctx)


# =============================================================================
# MigrationPlanValidator (Public Facade)
# =============================================================================

class MigrationPlanValidator:
    """Performs deterministic feasibility checks on TransformationPlanAST blueprints."""

    pipeline = ValidationPipeline()

    @classmethod
    def validate(
        cls,
        plan_ast_data: Dict[str, Any] | TransformationPlanAST,
        snapshots: List[MetadataSnapshot],
        alias_map: Optional[Dict[str, str]] = None,
    ) -> PlanValidationResult:
        """
        Validates an AST dictionary or model against a list of MetadataSnapshot objects.
        """
        if isinstance(plan_ast_data, dict):
            try:
                ast = TransformationPlanAST.model_validate(plan_ast_data)
            except Exception as exc:
                return PlanValidationResult(
                    is_valid=False,
                    errors=[f"Invalid AST structure: {str(exc)}"],
                    warnings=[],
                    explanation=f"The migration plan AST could not be parsed: {exc}",
                )
        else:
            ast = plan_ast_data

        # Build source database metadata lookup map
        lookup: Dict[str, Dict[str, Dict[str, str]]] = {}
        for snap in snapshots:
            alias = None
            if alias_map and str(snap.data_source_id) in alias_map:
                alias = alias_map[str(snap.data_source_id)]
            elif hasattr(snap, "data_source") and snap.data_source and snap.data_source.identifier:
                alias = snap.data_source.identifier

            if not alias:
                alias = f"source_db_{snap.id}"

            lookup[alias] = {}
            for schema in snap.schemas:
                for table in schema.tables:
                    column_type_map: Dict[str, str] = {}
                    for col in table.columns:
                        column_type_map[col.column_name.lower()] = col.data_type.lower()
                    lookup[alias][table.table_name.lower()] = column_type_map

        ctx = PlanValidationContext(
            ast=ast,
            snapshots=snapshots,
            alias_map=alias_map,
            lookup=lookup,
        )

        cls.pipeline.execute(ctx)

        is_valid = len(ctx.errors) == 0
        if is_valid:
            if ctx.warnings:
                explanation = (
                    f"Plan feasibility check PASSED with {len(ctx.warnings)} warning(s). "
                    f"All {len(ast.table_mappings)} target table mappings are valid against source schemas."
                )
            else:
                explanation = (
                    f"Plan feasibility check PASSED. All {len(ast.table_mappings)} target table mappings "
                    f"and column mappings are 100% structurally valid against source schemas."
                )
        else:
            explanation = (
                f"Plan feasibility check FAILED with {len(ctx.errors)} error(s). "
                f"The database cannot be migrated with these settings: "
                + "; ".join(ctx.errors[:3])
                + (f" (...and {len(ctx.errors)-3} more errors)" if len(ctx.errors) > 3 else "")
            )

        if isinstance(plan_ast_data, dict):
            plan_ast_data.clear()
            plan_ast_data.update(ast.model_dump(mode="json"))

        return PlanValidationResult(
            is_valid=is_valid,
            errors=ctx.errors,
            warnings=ctx.warnings,
            explanation=explanation,
        )


__all__ = [
    "PlanValidationResult",
    "PlanValidationContext",
    "BaseValidationStage",
    "ValidationPipeline",
    "MigrationPlanValidator",
    "EmptyMappingsValidationStage",
    "PreMigrationDDLResolutionStage",
    "SourceTableExistenceStage",
    "ColumnTypeCompatibilityStage",
    "MultiSourceColumnCompletenessStage",
    "CrossTableScopeBindingStage",
    "DeduplicationKeyValidityStage",
    "ForeignKeyHygieneStage",
    "CircularForeignKeyDetectionStage",
    "ArchitectureStandardsStage",
]
