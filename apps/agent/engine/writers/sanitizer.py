"""
Target Data Sanitization Engine.
Sanitizes Python object types in row dicts before database insertion (PostgreSQL, MySQL, SQLite, MongoDB).
"""

from datetime import date, datetime, timezone
from decimal import Decimal
import json
import logging
import re
from typing import Any, Dict, List
import uuid

logger = logging.getLogger("docker-agent-execution")

SQL_NOW_LITERALS = frozenset({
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


def _pg_array_literal(lst: list) -> str:
    """Format a Python list as a PostgreSQL array literal: {"a","b","c"}."""
    def _escape(elem):
        s = str(elem).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{s}"'
    return "{" + ",".join(_escape(e) for e in lst) + "}"


def _sanitize_value_for_mongo(val: Any) -> Any:
    """Recursively parses JSON and sanitizes values into native BSON types."""
    if val is None:
        return None
    if isinstance(val, str):
        v_str = val.strip()
        v_upper = v_str.upper()
        if v_upper in SQL_NOW_LITERALS:
            return datetime.now(timezone.utc)
        if v_str in ("0000-00-00 00:00:00", "0000-00-00"):
            return None
        # Check if it is a JSON object or array (from PostgreSQL JSONB, MySQL JSON, or SQLite JSON)
        if (v_str.startswith("{") and v_str.endswith("}")) or (v_str.startswith("[") and v_str.endswith("]")):
            try:
                parsed = json.loads(v_str)
                return _sanitize_value_for_mongo(parsed)
            except Exception:
                pass
        # Check ISO-8601 datetime pattern
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", v_str):
            try:
                return datetime.fromisoformat(v_str.replace("Z", "+00:00"))
            except Exception:
                pass
        # Check decimal/float string
        if re.match(r"^-?\d+\.\d+$", v_str):
            try:
                from bson import Decimal128
                return Decimal128(v_str)
            except Exception:
                pass
        return val
    elif isinstance(val, dict):
        return {k: _sanitize_value_for_mongo(v) for k, v in val.items()}
    elif isinstance(val, list):
        return [_sanitize_value_for_mongo(elem) for elem in val]
    elif isinstance(val, (Decimal, float)):
        try:
            from bson import Decimal128
            return Decimal128(str(val))
        except Exception:
            return float(val)
    elif isinstance(val, uuid.UUID):
        return str(val)
    elif isinstance(val, (bytes, bytearray)):
        try:
            return val.decode("utf-8")
        except Exception:
            return val.hex()
    return val


def sanitize_rows_for_target(rows: List[Dict[str, Any]], engine_type: str) -> List[Dict[str, Any]]:
    """
    Sanitizes Python object types in row dicts before DB binding.
    Handles every Python type that SQLAlchemy or MongoDB cannot natively adapt.
    """
    if not rows:
        return rows

    engine_type_clean = (engine_type or "").lower().strip()
    is_mongo = engine_type_clean in ("mongodb", "mongo")
    is_postgres = "postgres" in engine_type_clean
    is_mssql = "mssql" in engine_type_clean or "sqlserver" in engine_type_clean
    is_oracle = "oracle" in engine_type_clean or "oracledb" in engine_type_clean

    sanitized = []
    for r in rows:
        if not isinstance(r, dict):
            continue

        if is_mongo:
            # -----------------------------------------------------------------
            # MongoDB Document Unpacking & Transformation
            # -----------------------------------------------------------------
            clean_doc = {}
            for k, v in r.items():
                if k == "id" and "_id" not in r:
                    clean_doc["_id"] = str(v)
                elif k in ("extra_attributes", "unmapped_fields") and isinstance(v, (str, dict)):
                    # Unpack residual JSON containers directly onto document root
                    payload = v
                    if isinstance(v, str) and v.strip().startswith("{"):
                        try:
                            payload = json.loads(v)
                        except Exception:
                            payload = {}
                    if isinstance(payload, dict):
                        for sub_k, sub_v in payload.items():
                            if sub_k not in clean_doc:
                                clean_doc[sub_k] = _sanitize_value_for_mongo(sub_v)
                else:
                    clean_doc[k] = _sanitize_value_for_mongo(v)
            sanitized.append(clean_doc)
            continue

        # -----------------------------------------------------------------
        # Relational SQL Row Sanitization (PostgreSQL, MySQL, SQLite)
        # -----------------------------------------------------------------
        clean_row = {}
        for k, v in r.items():
            if v is None:
                clean_row[k] = None
            elif isinstance(v, bool) and (is_mssql or is_oracle):
                clean_row[k] = 1 if v else 0
            elif isinstance(v, str):
                v_str = v.strip()
                if (is_mssql or is_oracle) and v_str.lower() in ("true", "false"):
                    clean_row[k] = 1 if v_str.lower() == "true" else 0
                elif v_str.upper() in SQL_NOW_LITERALS:
                    clean_row[k] = datetime.now(timezone.utc) if is_oracle else datetime.now(timezone.utc).isoformat()
                elif v_str in ("0000-00-00 00:00:00", "0000-00-00"):
                    clean_row[k] = None
                elif is_oracle and ("T" in v_str or (len(v_str) >= 10 and v_str[4] == "-" and v_str[7] == "-")):
                    try:
                        clean_row[k] = datetime.fromisoformat(v_str)
                    except Exception:
                        clean_row[k] = v
                elif is_oracle and v == "":
                    # Oracle treats '' as NULL. Convert to single space ' ' to prevent ORA-01400 on NOT NULL columns
                    clean_row[k] = " "
                else:
                    clean_row[k] = v
            elif isinstance(v, uuid.UUID):
                clean_row[k] = str(v)
            elif isinstance(v, (datetime, date)):
                clean_row[k] = v if is_oracle else v.isoformat()
            elif isinstance(v, Decimal):
                clean_row[k] = str(v)
            elif isinstance(v, (bytes, bytearray)):
                try:
                    clean_row[k] = v.decode("utf-8")
                except Exception:
                    clean_row[k] = v.hex()
            elif isinstance(v, (set, frozenset)):
                lst = sorted(list(v))
                if is_postgres:
                    clean_row[k] = _pg_array_literal(lst)
                else:
                    clean_row[k] = json.dumps(lst, ensure_ascii=False, default=str)
            elif isinstance(v, list):
                if is_postgres:
                    clean_row[k] = _pg_array_literal(v)
                else:
                    clean_row[k] = json.dumps(v, ensure_ascii=False, default=str)
            elif isinstance(v, dict):
                clean_row[k] = json.dumps(v, ensure_ascii=False, default=str)
            else:
                clean_row[k] = v

        sanitized.append(clean_row)
    return sanitized
