"""
Concrete column transformation strategies for ASTTransformer (Open/Closed Principle).
Each strategy is an isolated, self-registering operator with a single responsibility.
"""

from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, List, Optional, Union
import uuid
import duckdb
import polars as pl

from .base import (
    BaseColumnTransformation,
    ColumnTransformationContext,
    TransformationRegistry,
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
    seed = f"{seed_prefix}:{row_index}"
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))


# =============================================================================
# Concrete Strategy Implementations
# =============================================================================

@TransformationRegistry.register("drop_column")
class DropColumnStrategy(BaseColumnTransformation):
    """Drops the column from the target schema."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        return None


@TransformationRegistry.register("direct_copy")
class DirectCopyStrategy(BaseColumnTransformation):
    """1:1 direct column copy with optional UUID or boolean coercion."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        target_dtype = str(ctx.col_spec.get("target_data_type", "")).lower()

        if "uuid" in target_dtype and ctx.src_name:
            src_ident = ctx.resolve_src_ident_fn(ctx.source_cols)
            _sid = src_ident
            return pl.col(ctx.src_name).cast(pl.Utf8).map_elements(
                lambda v, s=_sid: (
                    str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{s}_{v}"))
                    if v not in (None, "") and not (len(str(v)) == 36 and "-" in str(v))
                    else (str(v) if (v not in (None, "") and len(str(v)) == 36 and "-" in str(v)) else None)
                ),
                return_dtype=pl.Utf8,
            ).alias(ctx.target_col)

        if any(kw in target_dtype for kw in ("bool", "boolean")) and ctx.src_name:
            is_nullable = bool(ctx.col_spec.get("nullable", True))

            def _parse_bool(v, nullable=is_nullable):
                if v is None:
                    return None if nullable else False
                if isinstance(v, bool):
                    return v
                if isinstance(v, (int, float)):
                    return bool(v)
                s = str(v).strip().lower()
                if s in ("true", "t", "1", "yes", "y", "enabled", "clear", "cleared", "approved", "pass"):
                    return True
                if s in ("false", "f", "0", "no", "n", "disabled", "rejected", "failed"):
                    return False
                return None if nullable else False

            bool_expr = pl.col(ctx.src_name).map_elements(_parse_bool, return_dtype=pl.Boolean)
            if not is_nullable:
                bool_expr = bool_expr.fill_null(False)
            return bool_expr.alias(ctx.target_col)

        if ctx.src_name:
            return pl.col(ctx.src_name).alias(ctx.target_col)

        return ctx.unresolved_expr_fn(ctx.target_col, ctx.col_spec)


@TransformationRegistry.register("type_cast")
class TypeCastStrategy(BaseColumnTransformation):
    """Data type conversion (e.g. VARCHAR -> UUID, INT -> BIGINT, PK strategies)."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        src_ident = ctx.resolve_src_ident_fn(ctx.source_cols)
        target_dtype = str(ctx.col_spec.get("target_data_type", "varchar")).lower()
        is_numeric_target = any(t in target_dtype for t in ("number", "int", "bigint", "smallint", "numeric", "decimal"))
        pk_strategy = ctx.primary_key_strategy or ctx.col_spec.get("primary_key_strategy", "uuid_v5")
        if is_numeric_target and pk_strategy in ("uuid_v5", "uuid_v4_rekey"):
            pk_strategy = "keep_original"

        if ctx.src_name:
            if ctx.col_spec.get("is_primary_key"):
                if pk_strategy == "keep_original":
                    pk_expr = (
                        pl.col(ctx.src_name).cast(pl.Int64, strict=False)
                        if is_numeric_target
                        else pl.col(ctx.src_name).cast(pl.Utf8)
                    )
                elif pk_strategy == "autoincrement_offset":
                    src_idx = ctx.col_spec.get("source_index", 0)
                    if not src_idx and src_ident:
                        nums = re.findall(r'\d+', str(src_ident))
                        if nums:
                            src_idx = max(0, int(nums[-1]) - 1)
                    offset_val = 1_000_000_000 * int(src_idx)
                    pk_expr = (
                        pl.col(ctx.src_name).cast(pl.Int64, strict=False) + offset_val
                    ).cast(pl.Int64)
                elif pk_strategy == "uuid_v4_rekey":
                    pk_list = [_deterministic_fallback_uuid(ctx.retry_seed_prefix, ctx.row_offset + i) for i in range(ctx.df.height)]
                    pk_expr = pl.Series(pk_list)
                elif pk_strategy == "prefix_id":
                    _sid = src_ident
                    _col_vals = [str(v) if v is not None else None for v in ctx.df[ctx.src_name].to_list()]
                    pk_list = [
                        f"{_sid}_{v}" if v not in (None, "") else _deterministic_fallback_uuid(ctx.retry_seed_prefix, ctx.row_offset + i)
                        for i, v in enumerate(_col_vals)
                    ]
                    pk_expr = pl.Series(pk_list)
                else:
                    _sid = src_ident
                    _col_vals = [str(v) if v is not None else None for v in ctx.df[ctx.src_name].to_list()]
                    pk_list = [
                        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{_sid}_{v}")) if v not in (None, "")
                        else _deterministic_fallback_uuid(ctx.retry_seed_prefix, ctx.row_offset + i)
                        for i, v in enumerate(_col_vals)
                    ]
                    pk_expr = pl.Series(pk_list)
                return pk_expr.alias(ctx.target_col)

            if ("uuid" in target_dtype or ctx.col_spec.get("is_foreign_key_to_uuid")) and not is_numeric_target:
                _sid = src_ident
                return pl.col(ctx.src_name).cast(pl.Utf8).map_elements(
                    lambda v, s=_sid: (
                        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{s}_{v}"))
                        if v not in (None, "") and not (len(str(v)) == 36 and "-" in str(v))
                        else (str(v) if (v not in (None, "") and len(str(v)) == 36 and "-" in str(v)) else None)
                    ),
                    return_dtype=pl.Utf8,
                ).alias(ctx.target_col)

            if any(kw in target_dtype for kw in ("bool", "boolean")):
                is_nullable = bool(ctx.col_spec.get("nullable", True))

                def _parse_bool(v, nullable=is_nullable):
                    if v is None:
                        return None if nullable else False
                    if isinstance(v, bool):
                        return v
                    if isinstance(v, (int, float)):
                        return bool(v)
                    s = str(v).strip().lower()
                    if s in ("true", "t", "1", "yes", "y", "enabled", "clear", "cleared", "approved", "pass"):
                        return True
                    if s in ("false", "f", "0", "no", "n", "disabled", "rejected", "failed"):
                        return False
                    return None if nullable else False

                bool_expr = pl.col(ctx.src_name).map_elements(_parse_bool, return_dtype=pl.Boolean)
                if not is_nullable:
                    bool_expr = bool_expr.fill_null(False)
                return bool_expr.alias(ctx.target_col)

            if any(kw in target_dtype for kw in ("timestamp", "datetime", "timestamptz")):
                is_nullable = bool(ctx.col_spec.get("nullable", True))
                is_audit = ctx.target_col in ("created_at", "updated_at")

                def _parse_dt(v):
                    if v is None or str(v).strip() in ("", "None", "null", "0000-00-00 00:00:00", "0000-00-00", "0"):
                        return None if (is_nullable and not is_audit) else datetime.now(timezone.utc).isoformat()
                    s = str(v).strip()
                    if _is_sql_datetime_expr(s):
                        return datetime.now(timezone.utc).isoformat()
                    s = s.replace(" ", "T")
                    for fmt in (
                        "%Y-%m-%dT%H:%M:%S%.f%z",
                        "%Y-%m-%dT%H:%M:%S%z",
                        "%Y-%m-%dT%H:%M:%S%.f",
                        "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%d",
                    ):
                        try:
                            from datetime import datetime as _dt
                            return _dt.strptime(s[:len(fmt)+5], fmt).isoformat()
                        except Exception:
                            pass
                    # If parsing fails (e.g. non-date string "1"), fallback to current UTC timestamp
                    return datetime.now(timezone.utc).isoformat()

                return pl.col(ctx.src_name).cast(pl.Utf8).map_elements(_parse_dt, return_dtype=pl.Utf8).alias(ctx.target_col)

            if any(kw in target_dtype for kw in ("float", "double", "decimal", "numeric")):
                return pl.col(ctx.src_name).cast(pl.Float64, strict=False).alias(ctx.target_col)

            if any(kw in target_dtype for kw in ("int", "bigint", "smallint", "integer")):
                return pl.col(ctx.src_name).cast(pl.Int64, strict=False).alias(ctx.target_col)

            return pl.col(ctx.src_name).cast(pl.Utf8).alias(ctx.target_col)

        return ctx.unresolved_expr_fn(ctx.target_col, ctx.col_spec)


@TransformationRegistry.register("merge_concat")
class MergeConcatStrategy(BaseColumnTransformation):
    """Combines 2+ source columns into 1 target column with space separation."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        resolved = []
        for sc in ctx.source_cols:
            c = sc.get("column_name")
            r = ctx.resolve_src_col_fn([sc], c or ctx.target_col)
            if r:
                resolved.append(r)
        seen = set()
        resolved = [c for c in resolved if not (c in seen or seen.add(c))]
        if resolved:
            return pl.concat_str(
                [pl.col(c).cast(pl.Utf8).fill_null("") for c in resolved],
                separator=" ",
            ).alias(ctx.target_col)

        return pl.lit(None).cast(pl.Utf8).alias(ctx.target_col)


@TransformationRegistry.register("split")
class SplitStrategy(BaseColumnTransformation):
    """Decomposes 1 source column into target columns (first comma token)."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            return pl.col(ctx.src_name).cast(pl.Utf8).str.split(",").list.get(0).alias(ctx.target_col)
        return pl.lit(None).cast(pl.Utf8).alias(ctx.target_col)


@TransformationRegistry.register("default_constant")
class DefaultConstantStrategy(BaseColumnTransformation):
    """Fills column with hardcoded constant value or current timestamp."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        target_dtype = ctx.col_spec.get("target_data_type", "").lower()
        is_dt_target = (
            any(dt_kw in target_dtype for dt_kw in ("time", "date", "timestamp", "datetime"))
            or any(k in ctx.target_col.lower() for k in ("_at", "created_at", "updated_at", "timestamp", "datetime"))
        )
        if _is_sql_datetime_expr(ctx.const_val) or (is_dt_target and _is_sql_datetime_expr(ctx.const_val)):
            return pl.lit(datetime.now(timezone.utc).isoformat()).alias(ctx.target_col)
        val = ctx.const_val if ctx.const_val is not None else ""
        return pl.lit(str(val)).alias(ctx.target_col)


@TransformationRegistry.register("new_column_added")
class NewColumnAddedStrategy(BaseColumnTransformation):
    """New target column with no source equivalent."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        target_dtype = ctx.col_spec.get("target_data_type", "").lower()
        is_dt_target = (
            any(dt_kw in target_dtype for dt_kw in ("time", "date", "timestamp", "datetime"))
            or any(k in ctx.target_col.lower() for k in ("_at", "created_at", "updated_at", "timestamp", "datetime"))
        )

        if ctx.col_spec.get("is_primary_key") or (ctx.target_col == "id" and not ctx.const_val):
            if any(t in target_dtype for t in ("number", "int", "bigint", "smallint", "numeric", "decimal")):
                offset = ctx.row_offset + 1
                return pl.Series(ctx.target_col, list(range(offset, offset + ctx.df.height)), dtype=pl.Int64)
            pk_list = [_deterministic_fallback_uuid(ctx.retry_seed_prefix, ctx.row_offset + i) for i in range(ctx.df.height)]
            return pl.Series(ctx.target_col, pk_list)
        if _is_sql_datetime_expr(ctx.const_val) or (is_dt_target and (_is_sql_datetime_expr(ctx.const_val) or ctx.const_val is None or str(ctx.const_val).strip() == "")):
            return pl.lit(datetime.now(timezone.utc).isoformat()).alias(ctx.target_col)
        if ctx.const_val is not None and str(ctx.const_val) != "":
            return pl.lit(str(ctx.const_val)).alias(ctx.target_col)
        if "uuid" in target_dtype or ctx.target_col.endswith("_id"):
            return pl.lit(None).cast(pl.Utf8).alias(ctx.target_col)
        if is_dt_target:
            return pl.lit(datetime.now(timezone.utc).isoformat()).alias(ctx.target_col)
        return pl.lit(None).cast(pl.Utf8).alias(ctx.target_col)


@TransformationRegistry.register("expression")
class ExpressionStrategy(BaseColumnTransformation):
    """Derives target column value using in-memory DuckDB SQL expressions with keyword safeguards."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if not ctx.expr_tmpl:
            return pl.col(ctx.src_name).alias(ctx.target_col) if ctx.src_name else None

        forbidden_sql = [
            r"\bdrop\b", r"\bdelete\b", r"\bupdate\b", r"\binsert\b",
            r"\battach\b", r"\bcopy\b", r"\btruncate\b", r"\balter\b", r"\bexecute\b",
        ]
        if any(re.search(pat, ctx.expr_tmpl, re.IGNORECASE) for pat in forbidden_sql):
            logger.warning(
                f"Expression template '{ctx.expr_tmpl}' contained restricted SQL keywords "
                f"and was safely skipped for '{ctx.target_col}'."
            )
            return pl.col(ctx.src_name).alias(ctx.target_col) if ctx.src_name else None

        try:
            df = ctx.df
            calc_df = duckdb.sql(f'SELECT ({ctx.expr_tmpl}) AS "{ctx.target_col}" FROM df').pl()
            if ctx.target_col in calc_df.columns:
                return calc_df[ctx.target_col]
        except Exception as expr_err:
            logger.warning(f"Expression calculation notice for '{ctx.target_col}' ({ctx.expr_tmpl}): {expr_err}")

        return pl.col(ctx.src_name).alias(ctx.target_col) if ctx.src_name else None


@TransformationRegistry.register("json_flatten")
class JsonFlattenStrategy(BaseColumnTransformation):
    """Flattens nested JSON or dictionary field paths into target column."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            return pl.col(ctx.src_name).cast(pl.Utf8).alias(ctx.target_col)

        if ctx.source_cols and "." in (ctx.source_cols[0].get("column_name") or ""):
            full_path = ctx.source_cols[0]["column_name"]
            parts = full_path.split(".")
            root_col = parts[0]
            sub_paths = parts[1:]
            if root_col in ctx.df.columns:
                def _extract_nested(val, paths=sub_paths):
                    curr = val
                    if hasattr(curr, "to_dict"):
                        curr = curr.to_dict()
                    for p in paths:
                        if isinstance(curr, dict):
                            curr = curr.get(p, "")
                        elif isinstance(curr, str) and curr.startswith("{"):
                            try:
                                curr = json.loads(curr).get(p, "")
                            except Exception:
                                return ""
                        else:
                            return ""
                    return str(curr) if curr is not None else ""

                return pl.col(root_col).map_elements(_extract_nested, return_dtype=pl.Utf8).alias(ctx.target_col)

        return None


@TransformationRegistry.register("json_stringify")
class JsonStringifyStrategy(BaseColumnTransformation):
    """Converts complex dictionary or array into JSON string."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            def _safe_json_dumps(val):
                if hasattr(val, "to_dict"):
                    val = val.to_dict()
                elif hasattr(val, "to_list"):
                    val = val.to_list()
                if isinstance(val, (dict, list)):
                    return json.dumps(val, default=str)
                if isinstance(val, str) and (val.startswith("{") or val.startswith("[")):
                    return val
                if val is not None:
                    return json.dumps(val, default=str)
                return "{}"

            return pl.col(ctx.src_name).map_elements(_safe_json_dumps, return_dtype=pl.Utf8).alias(ctx.target_col)
        return None


@TransformationRegistry.register("array_to_csv")
class ArrayToCsvStrategy(BaseColumnTransformation):
    """Converts array/list/set collection into CSV string."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            def _safe_array_to_csv(val):
                if hasattr(val, "to_list"):
                    val = val.to_list()
                if isinstance(val, (list, tuple, set, frozenset)):
                    return ",".join(map(str, val))
                return str(val or "")

            return pl.col(ctx.src_name).map_elements(_safe_array_to_csv, return_dtype=pl.Utf8).alias(ctx.target_col)
        return None


@TransformationRegistry.register("array_to_json")
class ArrayToJsonStrategy(BaseColumnTransformation):
    """Converts array/list/set collection into JSON array string."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            def _safe_array_to_json(val):
                if hasattr(val, "to_list"):
                    val = val.to_list()
                if isinstance(val, (list, tuple, set, frozenset)):
                    return json.dumps(list(val), default=str)
                if val is not None:
                    return json.dumps([val], default=str)
                return "[]"

            return pl.col(ctx.src_name).map_elements(_safe_array_to_json, return_dtype=pl.Utf8).alias(ctx.target_col)
        return None


@TransformationRegistry.register("nosql_field_promote")
class NoSqlFieldPromoteStrategy(BaseColumnTransformation):
    """Promotes nested or high-coverage MongoDB field to dedicated relational column."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            target_dtype = str(ctx.col_spec.get("target_data_type", "")).lower()
            if any(kw in target_dtype for kw in ("bool", "boolean")):
                is_nullable = bool(ctx.col_spec.get("nullable", True))

                def _parse_bool(v, nullable=is_nullable):
                    if v is None:
                        return None if nullable else False
                    if isinstance(v, bool):
                        return v
                    if isinstance(v, (int, float)):
                        return bool(v)
                    s = str(v).strip().lower()
                    if s in ("true", "t", "1", "yes", "y", "enabled", "clear", "cleared", "approved", "pass"):
                        return True
                    if s in ("false", "f", "0", "no", "n", "disabled", "rejected", "failed"):
                        return False
                    return None if nullable else False

                bool_expr = pl.col(ctx.src_name).map_elements(_parse_bool, return_dtype=pl.Boolean)
                if not is_nullable:
                    bool_expr = bool_expr.fill_null(False)
                return bool_expr.alias(ctx.target_col)

            return pl.col(ctx.src_name).cast(pl.Utf8).alias(ctx.target_col)

        if ctx.source_cols and "." in (ctx.source_cols[0].get("column_name") or ""):
            full_path = ctx.source_cols[0]["column_name"]
            parts = full_path.split(".")
            root_col = parts[0]
            sub_paths = parts[1:]
            if root_col in ctx.df.columns:
                is_nullable = bool(ctx.col_spec.get("nullable", True))
                default_fallback = ctx.col_spec.get("constant_value") or "UNKNOWN"

                def _extract_nested_promote(val, paths=sub_paths, nullable=is_nullable, fallback=default_fallback):
                    curr = val
                    if hasattr(curr, "to_dict"):
                        curr = curr.to_dict()
                    for p in paths:
                        if isinstance(curr, dict):
                            curr = curr.get(p, "")
                        elif isinstance(curr, str) and curr.startswith("{"):
                            try:
                                curr = json.loads(curr).get(p, "")
                            except Exception:
                                curr = ""
                        else:
                            curr = ""
                    res = str(curr) if curr not in (None, "") else ""
                    if not res and not nullable:
                        return fallback
                    return res if res else (None if nullable else fallback)

                return pl.col(root_col).map_elements(_extract_nested_promote, return_dtype=pl.Utf8).alias(ctx.target_col)

            return ctx.unresolved_expr_fn(ctx.target_col, ctx.col_spec)

        return ctx.unresolved_expr_fn(ctx.target_col, ctx.col_spec)


@TransformationRegistry.register(["lookup_join", "default", "fallback"])
class DefaultPassthroughStrategy(BaseColumnTransformation):
    """Fallback strategy for unknown or lookup_join transformation types."""

    def build_expression(self, ctx: ColumnTransformationContext) -> Optional[Union[pl.Expr, pl.Series]]:
        if ctx.src_name:
            return pl.col(ctx.src_name).alias(ctx.target_col)
        return ctx.unresolved_expr_fn(ctx.target_col, ctx.col_spec)
