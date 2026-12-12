"""
AST column transformation engine applying Polars in-memory batch transformations,
PK resolution strategies, and residual field capture.

Robustness principles:
- _resolve_src_col is the SINGLE source-column resolver used by ALL transformation types.
  It checks, in priority order:
    1. Exact match from AST source_columns list (for the current DF columns)
    2. Exact match using target column name itself
    3. Dynamic fuzzy similarity matching against all actual DF column names
  Any fuzzy resolution is logged so it is fully traceable.
- Primary key / 'id' columns that are still unresolved generate fresh UUIDs instead of NULL.
- Datetime parsing is timezone-aware using explicit format with Utf8 fallback.
"""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import polars as pl
from .base import (
    BaseColumnTransformation,
    ColumnTransformationContext,
    TransformationRegistry,
)
from .strategies import (
    DefaultPassthroughStrategy,
    _deterministic_fallback_uuid as _strat_deterministic_fallback_uuid,
    _is_sql_datetime_expr as _strat_is_sql_datetime_expr,
)

logger = logging.getLogger("docker-agent-execution")

_SQL_DATETIME_LITERALS = frozenset({
    "CURRENT_TIMESTAMP",
    "CURRENT_TIMESTAMP()",
    "NOW()",
    "NOW",
    "CURRENT_DATE",
    "CURRENT_DATE()",
    "CURRENT_TIME",
    "CURRENT_TIME()",
    "LOCALTIMESTAMP",
    "LOCALTIME",
    "GETDATE()",
    "GETDATE",
    "SYSDATE",
    "SYSDATETIME()",
    "UTC_TIMESTAMP",
    "UTC_TIMESTAMP()",
})


def _is_sql_datetime_expr(val: Any) -> bool:
    if val is None:
        return False
    return str(val).strip().upper() in _SQL_DATETIME_LITERALS


def _deterministic_fallback_uuid(seed_prefix: str, row_index: int) -> str:
    """
    Generates a stable UUID for rows that have no usable natural key to
    hash on. seed_prefix must already uniquely identify
    (job_id, target_table, source_identifier, source_table) so that two
    DIFFERENT source rows merging into the SAME target table never
    collide, even if they share the same row_index. This makes retries
    of a failed/partial migration safe against the target's
    ON CONFLICT DO NOTHING / INSERT IGNORE dedup logic, since the same
    source row always produces the same UUID across retries.
    """
    seed = f"{seed_prefix}:{row_index}"
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))


# ---------------------------------------------------------------------------
# Semantic synonym groups — each group is a set of column-name tokens that
# represent the same business concept. Used by the dynamic fuzzy resolver.
# ---------------------------------------------------------------------------
_SEMANTIC_SYNONYM_GROUPS: List[set] = [
    {"email", "email_address", "contact_email", "mail", "user_email", "reviewer_email", "emailaddress"},
    {"first_name", "fname", "given_name", "firstname", "givenname"},
    {"last_name", "lname", "family_name", "surname", "lastname", "familyname"},
    {"full_name", "fullname", "display_name", "name", "displayname"},
    {"phone", "mobile", "telephone", "phone_number", "contact_number", "phonenumber", "tel"},
    {"created_at", "created_time", "creation_date", "registration_date", "created_date", "createdat", "createdtime"},
    {"updated_at", "updated_time", "last_modified", "modified_at", "updatedat"},
    {"customer_id", "account_id", "user_id", "client_id", "member_id", "customerid", "accountid", "userid"},
    {"product_id", "item_id", "sku_id", "productid", "itemid"},
    {"order_id", "transaction_id", "orderid", "transactionid"},
    {"price", "unit_price", "cost", "amount", "rate", "fee"},
    {"quantity", "qty", "count", "stock", "inventory_count"},
    {"address", "street_address", "billing_address", "shipping_address", "location"},
    {"city", "town", "locality"},
    {"country", "country_code", "nation"},
    {"status", "state", "account_status", "order_status", "is_active"},
    {"description", "desc", "details", "notes", "comment", "remarks"},
    {"category", "category_name", "type", "group", "classification"},
    {"sku", "item_code", "product_code", "part_number"},
    {"tags", "labels", "keywords", "categories"},
]


def _normalize_col(name: str) -> str:
    """Normalize a column name: lowercase, strip underscores and common suffixes."""
    return re.sub(r"[_\-\s]+", "", name.lower())


def _synonym_group_for(name: str) -> Optional[set]:
    """Return the synonym group containing `name`, or None."""
    norm = _normalize_col(name)
    for group in _SEMANTIC_SYNONYM_GROUPS:
        if any(_normalize_col(g) == norm for g in group):
            return group
    return None


class ASTTransformer:
    """Applies all AST column transformation types to a Polars DataFrame in-memory."""

    @staticmethod
    def transform_chunk(
        df: pl.DataFrame,
        column_mappings: List[Dict[str, Any]],
        primary_key_strategy: Optional[str] = None,
        retry_seed_prefix: str = "default_seed",
        row_offset: int = 0,
        source_origin: Optional[str] = None,
    ) -> Tuple[pl.DataFrame, int]:
        if df.is_empty():
            return df, 0

        # Sanitize any Polars Object dtypes (e.g. UUID objects from psycopg2, custom Python objects)
        # to Utf8 strings so that .cast(pl.Utf8), expressions, and downstream mappings operate seamlessly.
        if any(dt == pl.Object for dt in df.schema.values()):
            for c, dt in df.schema.items():
                if dt == pl.Object:
                    vals = [str(x) if x is not None else None for x in df[c].to_list()]
                    df = df.with_columns(pl.Series(c, vals, dtype=pl.Utf8))

        exprs = []
        keep_columns = []
        row_errors = 0

        # ---------------------------------------------------------------
        # Core column resolver — used by EVERY transformation type.
        # Priority:
        #   1. First AST source_columns entry whose column_name exists in df
        #   2. Target column name itself (direct name match)
        #   3. Any AST source_columns entry after stripping table prefix
        #   4. Synonym-group fuzzy match against all actual df columns
        # ---------------------------------------------------------------
        # Core source resolver — dynamically aligns with the active chunk's source
        # ---------------------------------------------------------------
        active_src_ident = None
        if source_origin:
            active_src_ident = source_origin.split(".")[0] if "." in source_origin else source_origin

        def _resolve_src_ident(source_cols_list: List[Dict]) -> str:
            """Resolve the database source identifier for the active chunk being transformed."""
            if active_src_ident:
                for sc in source_cols_list:
                    if sc.get("identifier") == active_src_ident:
                        return active_src_ident
                return active_src_ident
            if source_cols_list:
                return source_cols_list[0].get("identifier", "source")
            return "source"

        def _resolve_src_col(
            source_cols_list: List[Dict],
            target_name: str,
        ) -> Optional[str]:
            # Priority 0: Source column specifically matching active_src_ident present in df
            if active_src_ident:
                for sc in source_cols_list:
                    if sc.get("identifier") == active_src_ident:
                        cname = sc.get("column_name")
                        if cname and cname in df.columns:
                            return cname

            # Priority 1: First configured source column actually present in df
            for sc in source_cols_list:
                cname = sc.get("column_name")
                if cname and cname in df.columns:
                    return cname

            # Priority 2: Direct target column name match in df
            if target_name in df.columns:
                return target_name

            # Priority 3: Strip table prefix from configured column names
            for sc in source_cols_list:
                cname = sc.get("column_name", "")
                stripped = cname.split(".")[-1]
                if stripped in df.columns:
                    return stripped

            # Priority 4: Synonym fuzzy match
            synonyms = _synonym_group_for(target_name)
            if synonyms:
                for candidate in df.columns:
                    if _normalize_col(candidate) in synonyms:
                        logger.info(
                            f"[ASTTransformer] Fuzzy resolved target='{target_name}' "
                            f"to df column '{candidate}' via semantic synonym group."
                        )
                        return candidate

            # Priority 5: Normalized target match
            norm_target = _normalize_col(target_name)
            for candidate in df.columns:
                if _normalize_col(candidate) == norm_target:
                    logger.info(
                        f"[ASTTransformer] Normalized match target='{target_name}' → source='{candidate}'."
                    )
                    return candidate

            return None

        # ---------------------------------------------------------------
        # Helper: safe fallback expression when column cannot be resolved
        # ---------------------------------------------------------------
        def _unresolved_expr(target_col: str, col_spec: Dict) -> pl.Expr:
            """Return lineage for _source_origin, UUID series for PK/id columns, NULL literal for everything else."""
            if target_col == "_source_origin":
                val = source_origin or col_spec.get("constant_value") or "unknown"
                return pl.lit(str(val)).alias(target_col)
            if col_spec.get("is_primary_key") or target_col in ("id",):
                uuid_list = [_deterministic_fallback_uuid(retry_seed_prefix, row_offset + i) for i in range(len(df))]
                return pl.Series(target_col, uuid_list)
            target_dtype = str(col_spec.get("target_data_type", "")).lower()
            if any(kw in target_dtype for kw in ("timestamp", "datetime", "timestamptz")) or target_col in ("created_at", "updated_at"):
                return pl.lit(datetime.now(timezone.utc).isoformat()).alias(target_col)
            return pl.lit(None).cast(pl.Utf8).alias(target_col)

        # ---------------------------------------------------------------
        # Process each column mapping
        # ---------------------------------------------------------------
        for col_spec in column_mappings:
            target_col = col_spec.get("target_column_name") or col_spec.get("target_column")
            trans_type = col_spec.get("transformation_type", "direct_copy")
            source_cols = col_spec.get("source_columns", [])
            expr_tmpl = col_spec.get("expression_template")
            const_val = col_spec.get("constant_value")

            if not target_col or trans_type == "drop_column":
                continue

            keep_columns.append(target_col)

            # Special handling for platform data lineage column _source_origin
            if target_col == "_source_origin":
                val = source_origin or const_val or "unknown"
                exprs.append(pl.lit(str(val)).alias(target_col))
                continue

            src_name = _resolve_src_col(source_cols, target_col)

            # Dispatch to pluggable transformation strategy (Open/Closed Principle)
            col_ctx = ColumnTransformationContext(
                df=df,
                col_spec=col_spec,
                target_col=target_col,
                source_cols=source_cols,
                src_name=src_name,
                expr_tmpl=expr_tmpl,
                const_val=const_val,
                retry_seed_prefix=retry_seed_prefix,
                row_offset=row_offset,
                source_origin=source_origin,
                primary_key_strategy=primary_key_strategy,
                active_src_ident=active_src_ident,
                resolve_src_col_fn=_resolve_src_col,
                resolve_src_ident_fn=_resolve_src_ident,
                unresolved_expr_fn=_unresolved_expr,
            )

            strategy = TransformationRegistry.get_strategy(trans_type) or DefaultPassthroughStrategy()
            col_expr = strategy.build_expression(col_ctx)
            if col_expr is not None:
                exprs.append(col_expr)

        # ---------------------------------------------------------------
        # Residual / unmapped field capture → extra_attributes JSONB
        # ---------------------------------------------------------------
        mapped_src_cols: set = set()
        explicit_extra_attr_cols: list = []
        for col_spec in column_mappings:
            target_col = col_spec.get("target_column_name") or col_spec.get("target_column")
            if target_col and col_spec.get("transformation_type") != "drop_column":
                for sc in col_spec.get("source_columns", []):
                    c_name = sc.get("column_name") or sc.get("column") or ""
                    mapped_src_cols.add(c_name)
                    if "." in c_name:
                        mapped_src_cols.add(c_name.split(".")[0])
                    if target_col == "extra_attributes" and c_name in df.columns:
                        explicit_extra_attr_cols.append(c_name)

        unmapped_cols = [c for c in df.columns if c not in mapped_src_cols and c not in ("_seq_id",)]
        all_residual_cols = list(dict.fromkeys(explicit_extra_attr_cols + unmapped_cols))
        all_residual_cols = [c for c in all_residual_cols if c in df.columns and c not in ("_seq_id",)]

        if all_residual_cols:
            if "extra_attributes" not in keep_columns:
                keep_columns.append("extra_attributes")

            # CRITICAL: Remove any prior expression for 'extra_attributes' to prevent Polars DuplicateError
            def _get_expr_name(item):
                if isinstance(item, pl.Series):
                    return item.name
                if isinstance(item, pl.Expr):
                    try:
                        return item.meta.output_name()
                    except Exception:
                        return None
                return None

            exprs = [e for e in exprs if _get_expr_name(e) != "extra_attributes"]

            def _serialize_residual(struct_val):
                res_dict = {}
                if isinstance(struct_val, dict):
                    for k, v in struct_val.items():
                        if v is not None:
                            if hasattr(v, "to_dict"):
                                v = v.to_dict()
                            elif hasattr(v, "to_list"):
                                v = v.to_list()
                            elif isinstance(v, str) and (v.startswith("{") or v.startswith("[")):
                                try:
                                    v = json.loads(v)
                                except Exception:
                                    pass
                            if k in ("extra_attributes", "_extra_attributes", "residual_fields", "unmapped_attributes") and isinstance(v, dict):
                                res_dict.update(v)
                            else:
                                res_dict[k] = v
                return json.dumps(res_dict, default=str) if res_dict else "{}"

            try:
                extra_attr_expr = pl.struct(
                    [pl.col(c) for c in all_residual_cols]
                ).map_elements(_serialize_residual, return_dtype=pl.Utf8)
                exprs.append(extra_attr_expr.alias("extra_attributes"))
            except Exception as exc:
                logger.warning(f"Residual field capture warning: {exc}")


        # ---------------------------------------------------------------
        # Apply all expressions to df
        # ---------------------------------------------------------------
        if exprs:
            try:
                transformed_df = df.with_columns(exprs)

                # Auto-generate UUID primary key 'id' if still missing
                if "id" in keep_columns and "id" not in transformed_df.columns:
                    uuid_list = [_deterministic_fallback_uuid(retry_seed_prefix, row_offset + i) for i in range(len(transformed_df))]
                    transformed_df = transformed_df.with_columns(pl.Series("id", uuid_list))

                def _clean_objects(dframe: pl.DataFrame) -> pl.DataFrame:
                    for col_n, dt in dframe.schema.items():
                        if dt == pl.Object:
                            vals = [str(x) if x is not None else None for x in dframe[col_n].to_list()]
                            dframe = dframe.with_columns(pl.Series(col_n, vals, dtype=pl.Utf8))
                    return dframe

                available_targets = [c for c in keep_columns if c in transformed_df.columns]
                res_df = transformed_df.select(available_targets) if available_targets else transformed_df
                return _clean_objects(res_df), row_errors

            except Exception as exc:
                logger.warning(
                    f"Vectorized transformation warning, falling back with row error tracking: {exc}"
                )
                row_errors += 1

                if "id" in keep_columns and "id" not in df.columns:
                    uuid_list = [_deterministic_fallback_uuid(retry_seed_prefix, row_offset + i) for i in range(len(df))]
                    df = df.with_columns(pl.Series("id", uuid_list))

                available_targets = [c for c in keep_columns if c in df.columns]
                fallback_df = df.select(available_targets) if available_targets else df
                for col_n, dt in fallback_df.schema.items():
                    if dt == pl.Object:
                        vals = [str(x) if x is not None else None for x in fallback_df[col_n].to_list()]
                        fallback_df = fallback_df.with_columns(pl.Series(col_n, vals, dtype=pl.Utf8))
                return fallback_df, row_errors

        # Passthrough: ensure 'id' exists even with no expressions
        if "id" in keep_columns and "id" not in df.columns:
            uuid_list = [_deterministic_fallback_uuid(retry_seed_prefix, row_offset + i) for i in range(len(df))]
            df = df.with_columns(pl.Series("id", uuid_list))

        available_targets = [c for c in keep_columns if c in df.columns]
        pass_df = df.select(available_targets) if available_targets else df
        for col_n, dt in pass_df.schema.items():
            if dt == pl.Object:
                vals = [str(x) if x is not None else None for x in pass_df[col_n].to_list()]
                pass_df = pass_df.with_columns(pl.Series(col_n, vals, dtype=pl.Utf8))
        return pass_df, row_errors
