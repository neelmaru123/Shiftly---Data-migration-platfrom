"""
Database connection pooling and identifier quoting utilities for agent execution engine.
"""

import logging
import threading
import urllib.parse
from sqlalchemy import create_engine

logger = logging.getLogger("docker-agent-execution")


def _clean_url_for_engine(db_url: str) -> str:
    cleaned = urllib.parse.unquote(db_url.strip())
    if cleaned.startswith("postgresql+asyncpg://"):
        cleaned = "postgresql+psycopg2://" + cleaned[len("postgresql+asyncpg://") :]
    elif cleaned.startswith("postgresql://"):
        cleaned = "postgresql+psycopg2://" + cleaned[len("postgresql://") :]
    elif cleaned.startswith("mysql+aiomysql://"):
        cleaned = "mysql+pymysql://" + cleaned[len("mysql+aiomysql://") :]
    elif cleaned.startswith("mysql://"):
        cleaned = "mysql+pymysql://" + cleaned[len("mysql://") :]
    elif cleaned.startswith("mssql://"):
        cleaned = "mssql+pymssql://" + cleaned[len("mssql://") :]
    elif cleaned.startswith("sqlserver://"):
        cleaned = "mssql+pymssql://" + cleaned[len("sqlserver://") :]
    elif cleaned.startswith("oracle://"):
        cleaned = "oracle+oracledb://" + cleaned[len("oracle://") :]

    if "oracle" in cleaned.lower():
        p = urllib.parse.urlparse(cleaned)
        if p.path and p.path.lstrip("/") and "service_name" not in p.query and "sid" not in p.query:
            service = p.path.lstrip("/")
            q = f"service_name={service}" if not p.query else f"{p.query}&service_name={service}"
            cleaned = urllib.parse.urlunparse((p.scheme, p.netloc, "", p.params, q, p.fragment))
    return cleaned


_ENGINE_CACHE = {}
_ENGINE_CACHE_LOCK = threading.Lock()


def _get_engine(db_url: str):
    """Creates (or reuses a cached) SQLAlchemy engine with connection pooling, recycle limits, and active TCP keepalives."""
    clean_url = _clean_url_for_engine(db_url)

    with _ENGINE_CACHE_LOCK:
        if clean_url in _ENGINE_CACHE:
            return _ENGINE_CACHE[clean_url]

        connect_args = {}
        # Check the URL *scheme/dialect* prefix — NOT a plain substring match, because
        # a MySQL URL like mysql+pymysql://postgres:pass@host/db also contains "postgres"
        # in the username and would incorrectly receive psycopg2-only keepalive args.
        is_postgres = clean_url.startswith("postgresql") or clean_url.startswith("postgres+")
        if is_postgres:
            connect_args = {
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            }
        kwargs = {
            "pool_pre_ping": True,
            "pool_recycle": 300,
            "connect_args": connect_args,
        }
        if "sqlite" not in clean_url:
            kwargs["pool_timeout"] = 30

        engine = create_engine(clean_url, **kwargs)
        _ENGINE_CACHE[clean_url] = engine
        return engine


def dispose_all_engines():
    """Disposes and clears all cached engines. Call this once at the end of a job (success or failure)."""
    with _ENGINE_CACHE_LOCK:
        for engine in _ENGINE_CACHE.values():
            try:
                engine.dispose()
            except Exception:
                pass
        _ENGINE_CACHE.clear()


def _quote_identifier(name: str, engine_type: str = "postgresql") -> str:
    """Safely quotes table and column identifiers based on database dialect."""
    if not name:
        return ""
    engine_type = engine_type.lower()
    clean_name = name.replace("`", "").replace('"', '').replace('[', '').replace(']', '')
    if "mysql" in engine_type or "mariadb" in engine_type:
        return f"`{clean_name}`"
    if "mssql" in engine_type or "sqlserver" in engine_type:
        return f"[{clean_name}]"
    if "oracle" in engine_type or "oracledb" in engine_type:
        return f'"{clean_name}"'
    return f'"{clean_name}"'
