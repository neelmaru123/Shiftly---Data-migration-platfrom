"""
Default concrete execution pipeline steps for agent ETL engine (Open/Closed Principle).
Deconstructs procedural execution into isolated, maintainable pipeline stages.
"""

import logging
import os
import re
from typing import Any
import duckdb

from ..checkpoint import CheckpointManager
from ..connectors.source_factory import SourceConnectorFactory
from ..ddl_executor import DDLExecutor
from ..progress_reporter import ProgressReporter
from ..staging.duckdb_staging import TableMerger
from ..transformers.ast_transformer import ASTTransformer
from ..writers.target_writer import TargetWriterFactory
from .base import BasePipelineStep, PipelineContext

logger = logging.getLogger("docker-agent-execution")


class JobCancelledException(Exception):
    """Raised when the backend signals that the user cancelled the execution job."""
    pass


def _report_progress(backend_url: str, agent_token: str, job_id: str, *args, **kwargs) -> Any:
    """Helper that reports progress and raises JobCancelledException if job was cancelled."""
    res = ProgressReporter.report(backend_url, agent_token, job_id, *args, **kwargs)
    if res and isinstance(res, dict) and res.get("status") == "cancelled":
        raise JobCancelledException(f"Execution job '{job_id}' was cancelled by user.")
    return res


# =============================================================================
# Step 0: Target Verification & Clean Wipe
# =============================================================================

class TargetEnsureAndCleanStep(BasePipelineStep):
    """Step 0: Ensures target database exists, checks existing tables, and executes clean wipe if requested."""
    name = "TargetEnsureAndClean"
    priority = 10

    def execute(self, ctx: PipelineContext) -> None:
        if not ctx.is_dry_run and ctx.target_db_url:
            DDLExecutor._ensure_database_exists(ctx.target_db_url)
            existing_tables = DDLExecutor.get_existing_tables_and_counts(ctx.target_db_url, ctx.target_engine_type)
            if existing_tables:
                existing_summary = ", ".join(f"{t['table_name']} ({t['row_count']} rows)" for t in existing_tables)
                if ctx.truncate_target:
                    logger.warning(
                        f"=== CLEAN WIPE TARGET DATABASE REQUESTED ===\n"
                        f"Dropping all {len(existing_tables)} existing table(s) in target database: {existing_summary}"
                    )
                    _report_progress(
                        ctx.backend_url, ctx.agent_token, ctx.job_id, "running", 5.0, 0, 0, 0, 0,
                        total_rows=ctx.total_estimated_rows, current_stage="target_clean_wipe"
                    )
                    dropped = DDLExecutor.clean_wipe_target_database(ctx.target_db_url, ctx.target_engine_type)
                    logger.info(f"Clean wipe complete. Dropped target tables: {dropped}")
                else:
                    logger.warning(
                        f"=== TARGET DATABASE CONTAINS EXISTING DATA ===\n"
                        f"Existing tables detected: {existing_summary}\n"
                        f"User did not select Clean Wipe. Proceeding with APPEND mode (ON CONFLICT DO NOTHING)."
                    )


# =============================================================================
# Step 1: Pre-Migration DDL
# =============================================================================

class PreMigrationDDLStep(BasePipelineStep):
    """Step 1: Executes pre-migration DDL statements (schemas, tables) or runs dry-run schema validation."""
    name = "PreMigrationDDL"
    priority = 20

    def execute(self, ctx: PipelineContext) -> None:
        _report_progress(
            ctx.backend_url, ctx.agent_token, ctx.job_id, "running", 10.0, 0, 0, 0, 0,
            total_rows=ctx.total_estimated_rows, current_stage="pre_ddl"
        )
        if not ctx.is_dry_run:
            DDLExecutor.execute_ddl_list(ctx.target_db_url, ctx.pre_ddl, "Pre-Migration DDL")
        else:
            logger.info(f"[DRY RUN] Pre-Migration DDL skipped ({len(ctx.pre_ddl)} statements).")
            logger.info("[DRY RUN] Performing non-destructive target database preflight schema validation...")
            schema_warnings = DDLExecutor.validate_target_schema_compatibility(
                ctx.target_db_url, ctx.target_engine_type, ctx.table_mappings
            )
            if schema_warnings:
                logger.warning(
                    f"=== [DRY RUN SCHEMA COMPATIBILITY WARNINGS] ===\n"
                    f"Found {len(schema_warnings)} potential database constraint conflict(s) in destination tables:\n"
                    + "\n".join(f"  • {w}" for w in schema_warnings)
                )
            else:
                logger.info("[DRY RUN] Preflight schema validation passed! Target tables match migration plan specifications.")


# =============================================================================
# Step 2: Chunked Data Extraction, AST Transform, Staging, & Target Loading
# =============================================================================

class DataStreamingAndMergeStep(BasePipelineStep):
    """Step 2: Streams data from sources, applies AST transformations, stages multi-source merges, and writes to target."""
    name = "DataStreamingAndMerge"
    priority = 30

    def execute(self, ctx: PipelineContext) -> None:
        total_tables = ctx.total_tables

        for idx, table_spec in enumerate(ctx.table_mappings, start=1):
            target_table_raw = table_spec.get("target_table_name")
            if not target_table_raw:
                continue
            target_table: str = str(target_table_raw)
            source_tables = table_spec.get("source_tables", [])
            column_mappings = table_spec.get("column_mappings", [])
            conflict_res = table_spec.get("conflict_resolution")

            logger.info(f"Processing table [{idx}/{total_tables}]: '{target_table}'...")
            pct = 10.0 + (float(idx) / float(total_tables) * 80.0)
            _report_progress(
                ctx.backend_url, ctx.agent_token, ctx.job_id, "running", pct,
                ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
                total_rows=ctx.total_estimated_rows if ctx.total_estimated_rows > 0 else (ctx.total_processed if ctx.total_processed > 0 else 0),
                current_table=target_table, current_stage="data_streaming"
            )

            staging_conn: Any = None
            staging_db_file = None
            staging_table_name = "staging_data"
            start_seq = 0

            if len(source_tables) > 1:
                staging_dir = os.getenv("CHECKPOINT_DIR", "/tmp")
                os.makedirs(staging_dir, exist_ok=True)
                staging_db_file = os.path.join(staging_dir, f"staging_{ctx.job_id}_{target_table}.duckdb")
                if os.path.exists(staging_db_file):
                    logger.warning(
                        f"Found leftover staging file for table '{target_table}' from a previous "
                        f"crashed run. Resetting per-source checkpoints for this table and re-staging "
                        f"from scratch to avoid silent data loss."
                    )
                    CheckpointManager.clear_table_checkpoints(ctx.job_id, target_table)
                    try:
                        os.remove(staging_db_file)
                    except Exception:
                        pass
                staging_conn = duckdb.connect(staging_db_file)

            try:
                for src_ref in source_tables:
                    src_ident = src_ref.get("identifier")
                    src_table_raw = src_ref.get("table_name")
                    if not src_table_raw:
                        continue
                    src_table: str = str(src_table_raw)

                    # Match source DB URL and engine type
                    db_url = None
                    if src_ident:
                        clean_id = str(src_ident).lower().strip()
                        norm_id = re.sub(r'^(src_|dest_|source_|target_)', '', clean_id)

                        # 1. Exact or normalized match
                        for k, v in ctx.source_db_urls.items():
                            k_norm = re.sub(r'^(src_|dest_|source_|target_)', '', str(k).lower().strip())
                            if str(k).lower().strip() == clean_id or k_norm == norm_id:
                                db_url = v
                                break

                        # 2. Numbered suffix match
                        if not db_url:
                            id_numbers = re.findall(r'\d+', norm_id)
                            if id_numbers:
                                target_num = id_numbers[-1]
                                for k, v in ctx.source_db_urls.items():
                                    k_numbers = re.findall(r'\d+', str(k))
                                    if k_numbers and k_numbers[-1] == target_num:
                                        db_url = v
                                        break

                    if not db_url:
                        clean_target_table = str(src_table).lower().strip()
                        for k, v in ctx.source_db_urls.items():
                            k_clean = str(k).lower().strip()
                            if clean_target_table in k_clean:
                                db_url = v
                                break

                    if not db_url and len(ctx.source_db_urls) == 1:
                        db_url = list(ctx.source_db_urls.values())[0]

                    if not db_url:
                        available_keys = list(ctx.source_db_urls.keys())
                        raise RuntimeError(
                            f"Could not resolve connection URL for source '{src_ident}' (table '{src_table}'). "
                            f"Configured sources: {available_keys}. Please check agent environment configuration."
                        )

                    src_engine = "postgresql"
                    if db_url:
                        db_url_lower = db_url.lower()
                        if db_url_lower.startswith(("mysql://", "mysql+", "mariadb://", "mariadb+")):
                            src_engine = "mysql"
                        elif db_url_lower.startswith(("mssql://", "mssql+", "sqlserver://")):
                            src_engine = "mssql"
                        elif db_url_lower.startswith(("mongodb://", "mongodb+srv://")):
                            src_engine = "mongodb"
                        elif db_url_lower.startswith("sqlite"):
                            src_engine = "sqlite"
                        elif db_url_lower.startswith(("oracle://", "oracle+", "oracledb://")):
                            src_engine = "oracle"
                        elif db_url_lower.startswith(("postgresql://", "postgres://", "postgresql+")):
                            src_engine = "postgresql"

                    # Detect primary key column if available for keyset pagination
                    pk_col = None
                    for col in column_mappings:
                        if col.get("is_primary_key"):
                            src_cols = col.get("source_columns", [])
                            for sc in src_cols:
                                sc_tbl = sc.get("table_name")
                                sc_ident = sc.get("identifier")
                                if (sc_tbl and sc_tbl == src_table) or (sc_ident and (sc_ident == src_ident or sc_ident in str(src_ident))):
                                    pk_col = sc.get("column_name")
                                    break
                            if not pk_col:
                                for sc in src_cols:
                                    if sc.get("table_name") == src_table:
                                        pk_col = sc.get("column_name")
                                        break
                            if pk_col:
                                break

                    if src_engine == "mongodb" and not pk_col:
                        pk_col = "_id"

                    src_ident_str: str = str(src_ident) if src_ident is not None else "default"

                    # Resumable Checkpoint offset & cursor
                    offset = CheckpointManager.get_last_offset(ctx.job_id, target_table, source_identifier=src_ident_str, source_table=src_table)
                    last_pk_val = None
                    has_more = True

                    while has_more:
                        df_raw, has_more, next_pk = SourceConnectorFactory.read_source_chunk(
                            db_url=db_url,
                            engine_type=src_engine,
                            table_or_file_name=src_table,
                            offset=offset,
                            chunk_size=50000,
                            pk_col=pk_col,
                            last_pk_val=last_pk_val,
                        )
                        if next_pk is not None:
                            last_pk_val = next_pk

                        if df_raw.is_empty():
                            break

                        logger.info(f"Extracted chunk of {len(df_raw)} rows from source '{src_ident}.{src_table}' (Offset: {offset}).")
                        retry_seed_prefix = f"{ctx.job_id}:{target_table}:{src_ident}:{src_table}"
                        src_origin_tag = f"{src_ident}.{src_table}" if src_ident else str(src_table)
                        df_trans, trans_errors = ASTTransformer.transform_chunk(
                            df_raw,
                            column_mappings,
                            retry_seed_prefix=retry_seed_prefix,
                            row_offset=offset,
                            source_origin=src_origin_tag,
                        )
                        ctx.total_failed += trans_errors

                        abort_threshold = (float(ctx.max_data_loss_percent) if hasattr(ctx, "max_data_loss_percent") and ctx.max_data_loss_percent is not None else 50.0) / 100.0

                        # If single source table, load directly to target (OOM-free streaming)
                        if len(source_tables) == 1:
                            if not ctx.is_dry_run:
                                succ, fail, skip = TargetWriterFactory.bulk_load(
                                    ctx.target_db_url,
                                    ctx.target_engine_type,
                                    target_table,
                                    df_trans,
                                    abort_threshold_percent=abort_threshold,
                                )
                                ctx.total_processed += (succ + fail + skip)
                                ctx.total_successful += succ
                                ctx.total_failed += fail
                                ctx.total_skipped += skip
                            else:
                                succ = len(df_trans)
                                ctx.total_processed += (succ + trans_errors)
                                ctx.total_successful += succ
                        else:
                            if staging_conn is not None:
                                start_seq = TableMerger.append_to_duckdb_staging(staging_conn, staging_table_name, df_trans, start_seq)

                        # Progressive early abort check if data loss rate exceeds user threshold
                        if ctx.total_processed >= 100:
                            current_loss_rate = ctx.total_failed / ctx.total_processed
                            if current_loss_rate > abort_threshold:
                                raise RuntimeError(
                                    f"Migration job '{ctx.job_id}' aborted during streaming on table '{target_table}': "
                                    f"{ctx.total_failed}/{ctx.total_processed} rows failed ({current_loss_rate*100:.1f}%), "
                                    f"exceeding the configured tolerable data loss threshold of {abort_threshold*100:.1f}%."
                                )

                        offset += len(df_raw)
                        CheckpointManager.save_checkpoint(ctx.job_id, target_table, offset, ctx.total_processed, source_identifier=src_ident_str, source_table=src_table)

                        pct = min(99.0, round((ctx.total_processed / ctx.total_estimated_rows * 100.0), 1)) if ctx.total_estimated_rows > 0 else 50.0
                        _report_progress(
                            ctx.backend_url, ctx.agent_token, ctx.job_id, "running", pct,
                            ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
                            total_rows=ctx.total_estimated_rows, current_stage="data_streaming", current_table=target_table
                        )

                # Multi-source merges: stream deduplicated results from DuckDB
                if len(source_tables) > 1 and staging_conn is not None:
                    abort_threshold = (float(ctx.max_data_loss_percent) if hasattr(ctx, "max_data_loss_percent") and ctx.max_data_loss_percent is not None else 50.0) / 100.0
                    for chunk_df in TableMerger.stream_deduplicated_chunks(staging_conn, staging_table_name, conflict_res, chunk_size=50000):
                        if not ctx.is_dry_run:
                            succ, fail, skip = TargetWriterFactory.bulk_load(
                                ctx.target_db_url,
                                ctx.target_engine_type,
                                target_table,
                                chunk_df,
                                abort_threshold_percent=abort_threshold,
                            )
                            ctx.total_processed += (succ + fail + skip)
                            ctx.total_successful += succ
                            ctx.total_failed += fail
                            ctx.total_skipped += skip
                        else:
                            succ = len(chunk_df)
                            ctx.total_processed += succ
                            ctx.total_successful += succ

                        if ctx.total_processed >= 100:
                            current_loss_rate = ctx.total_failed / ctx.total_processed
                            if current_loss_rate > abort_threshold:
                                raise RuntimeError(
                                    f"Migration job '{ctx.job_id}' aborted during multi-source merge streaming on table '{target_table}': "
                                    f"{ctx.total_failed}/{ctx.total_processed} rows failed ({current_loss_rate*100:.1f}%), "
                                    f"exceeding the configured tolerable data loss threshold of {abort_threshold*100:.1f}%."
                                )

                        pct = min(99.0, round((ctx.total_processed / ctx.total_estimated_rows * 100.0), 1)) if ctx.total_estimated_rows > 0 else 50.0
                        _report_progress(
                            ctx.backend_url, ctx.agent_token, ctx.job_id, "running", pct,
                            ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
                            total_rows=ctx.total_estimated_rows, current_stage="data_streaming", current_table=target_table
                        )

            finally:
                if staging_conn:
                    try:
                        staging_conn.close()
                    except Exception:
                        pass
                if staging_db_file and os.path.exists(staging_db_file):
                    try:
                        os.remove(staging_db_file)
                    except Exception:
                        pass


# =============================================================================
# Step 3: Post-Migration DDL (Foreign Keys & Secondary Indexes)
# =============================================================================

class PostMigrationDDLStep(BasePipelineStep):
    """Step 3: Executes post-migration DDL statements (Foreign Keys, Constraints)."""
    name = "PostMigrationDDL"
    priority = 40

    def execute(self, ctx: PipelineContext) -> None:
        _report_progress(
            ctx.backend_url, ctx.agent_token, ctx.job_id, "running", 95.0,
            ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
            total_rows=ctx.total_estimated_rows, current_stage="post_ddl"
        )
        if not ctx.is_dry_run:
            DDLExecutor.execute_ddl_list(ctx.target_db_url, ctx.post_ddl, "Post-Migration DDL")
            DDLExecutor.resync_all_sequences(ctx.target_db_url, ctx.target_engine_type, ctx.table_mappings)
        else:
            logger.info(f"[DRY RUN] Post-Migration DDL skipped ({len(ctx.post_ddl)} statements).")


# =============================================================================
# Step 4: Verification Gate & Job Completion
# =============================================================================

class JobCompletionStep(BasePipelineStep):
    """Step 4: Evaluates the dynamic data loss failure threshold and finalizes job state."""
    name = "JobCompletion"
    priority = 50

    def execute(self, ctx: PipelineContext) -> None:
        if ctx.total_processed > 0:
            threshold_ratio = (float(ctx.max_data_loss_percent) if hasattr(ctx, "max_data_loss_percent") and ctx.max_data_loss_percent is not None else 50.0) / 100.0
            failure_rate = ctx.total_failed / ctx.total_processed
            if failure_rate > threshold_ratio:
                raise RuntimeError(
                    f"Migration job '{ctx.job_id}' aborted at completion check: "
                    f"{ctx.total_failed}/{ctx.total_processed} rows failed ({failure_rate*100:.1f}%), "
                    f"exceeding the configured tolerable data loss threshold of {threshold_ratio*100:.1f}%. Target database may be unreachable "
                    f"or schema/mapping may be misconfigured."
                )

        if not ctx.is_dry_run:
            CheckpointManager.clear_job_checkpoints(ctx.job_id)
            final_status = "completed"
        else:
            logger.info(f"[DRY RUN] Preserving checkpoints (no-op) for dry run job '{ctx.job_id}'.")
            final_status = "dry_run_completed"

        final_total_rows = max(ctx.total_estimated_rows, ctx.total_successful, ctx.total_processed)
        _report_progress(
            ctx.backend_url, ctx.agent_token, ctx.job_id, final_status, 100.0,
            ctx.total_processed, ctx.total_successful, ctx.total_failed, ctx.total_skipped,
            total_rows=final_total_rows, current_stage=final_status
        )
        logger.info(
            f"=== MIGRATION JOB '{ctx.job_id}' ({final_status.upper()})! "
            f"(Processed: {ctx.total_processed}, Would Write: {ctx.total_successful}, "
            f"Failed: {ctx.total_failed}, Skipped: {ctx.total_skipped}) ==="
        )

