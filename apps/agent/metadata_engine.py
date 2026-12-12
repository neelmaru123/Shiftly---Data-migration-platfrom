"""
Core Database Metadata Introspection Engine for Migraflow Docker Agent.
Follows the Open/Closed Principle (OCP): delegates catalog introspection
to registered BaseMetadataIntrospector strategies while preserving 100% backward compatibility.
"""

import logging
import re
import urllib.parse
from typing import Any, Dict, Optional

from sqlalchemy import create_engine, text

from engine.introspectors import (
    BaseMetadataIntrospector,
    MetadataIntrospectorRegistry,
    MongoMetadataIntrospector,
)

logger = logging.getLogger("docker-agent-metadata")


class AgentMetadataEngine:
    """
    Introspection facade for scanning database schemas, tables, columns,
    constraints, and foreign key relationships across heterogeneous databases.
    Delegates introspection to pluggable BaseMetadataIntrospector strategies.
    """

    @staticmethod
    def _clean_url_for_sync_engine(url_val: str) -> str:
        """Converts async drivers (e.g. postgresql+asyncpg) to sync drivers, unquotes encoded database names, and fixes accidental spaces."""
        cleaned = urllib.parse.unquote(url_val.strip())
        # Strip accidental whitespace before port or after host (e.g. host.docker.internal :3306 -> host.docker.internal:3306)
        cleaned = re.sub(r'([a-zA-Z0-9_.-]+)\s+:\s*([0-9]+)', r'\1:\2', cleaned)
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

    @classmethod
    def introspect_database(cls, identifier: str, url_val: str) -> Optional[Dict[str, Any]]:
        """
        Executes local schema introspection on a target database URL.
        Returns a structured MetadataSnapshotSyncPayload dictionary, or structured error dict on failure.
        """
        if not url_val or not url_val.strip() or ("<" in url_val and ">" in url_val):
            logger.warning(
                f"Skipping metadata introspection for '{identifier}': "
                f"connection URL is invalid or contains unfilled placeholders."
            )
            return {
                "__introspection_error__": True,
                "identifier": identifier,
                "error_message": "Connection URL is invalid or contains unfilled credential placeholders.",
            }

        sync_url = cls._clean_url_for_sync_engine(url_val)
        parsed = urllib.parse.urlparse(sync_url)
        db_name = urllib.parse.unquote(parsed.path.lstrip("/")) if parsed.path else "database"
        scheme = parsed.scheme.lower() if parsed.scheme else "postgresql"

        # Special case: MongoDB fast path / mock compatibility
        if "mongo" in scheme or sync_url.startswith("mongodb"):
            return cls._introspect_mongodb(identifier, sync_url)

        # For target/destination databases, ensure database exists before connecting
        if any(tag in identifier.lower() for tag in ["dest", "dst", "target"]):
            try:
                from engine.ddl_executor import DDLExecutor
                DDLExecutor._ensure_database_exists(sync_url)
            except Exception as ensure_exc:
                logger.warning(f"Notice during target database auto-creation check for '{identifier}': {ensure_exc}")

        try:
            introspector = MetadataIntrospectorRegistry.get_introspector(scheme, sync_url)
            # Resolve create_engine dynamically from this module so unit test patches on create_engine are honored
            create_engine_func = getattr(cls, "_create_engine_override", create_engine)
            return introspector.introspect(
                identifier=identifier,
                sync_url=sync_url,
                db_name=db_name,
                scheme=scheme,
                create_engine_func=create_engine_func,
            )
        except Exception as exc:
            err_msg = str(exc)
            logger.error(f"Error resolving or executing introspector for '{identifier}': {err_msg}")
            return {
                "__introspection_error__": True,
                "identifier": identifier,
                "error_message": err_msg,
            }

    @classmethod
    def _introspect_mongodb(cls, identifier: str, url_val: str) -> Optional[Dict[str, Any]]:
        """
        Executes MongoDB document sampling introspection.
        Samples up to 1,000 documents per collection to discover all unique field paths up to Depth = 3.
        Delegates to MongoMetadataIntrospector while preserving the method contract for testing and callers.
        """
        introspector = MongoMetadataIntrospector()
        return introspector.introspect(identifier=identifier, sync_url=url_val)
