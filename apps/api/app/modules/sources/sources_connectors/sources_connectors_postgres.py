"""
PostgreSQL Database Connector Implementation
"""

import time
from typing import Any, AsyncGenerator, AsyncIterator, Dict, List
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.modules.sources.sources_connectors.sources_connectors_base import (
    BaseConnector,
    ColumnMetadata,
    ConnectionHealthResult,
    DatabaseMetadata,
    TableMetadata,
)
from app.modules.sources.sources_connectors.sources_connectors_factory import ConnectorFactory


@ConnectorFactory.register("postgresql")
@ConnectorFactory.register("postgres")
class PostgreSQLConnector(BaseConnector):
    """PostgreSQL Database Connector powered by SQLAlchemy asyncpg."""

    def _build_connection_string(self) -> str:
        """Construct PostgreSQL asyncpg connection URI."""
        if "connection_string" in self.config and self.config["connection_string"]:
            return self.config["connection_string"]

        user = self.config.get("username", "postgres")
        password = self.config.get("password", "")
        host = self.config.get("host", "localhost")
        port = self.config.get("port", 5432)
        database = self.config.get("database_name", "postgres")

        return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{database}"

    def _get_engine(self):
        """
        Create a SQLAlchemy async engine for this connector config.
        Note: Engines are created per-call because connectors are stateless by design.
        For high-throughput scenarios, consider caching this at the service layer.
        pool_pre_ping=True ensures stale connections are discarded automatically.
        """
        return create_async_engine(
            self._build_connection_string(),
            echo=False,
            pool_pre_ping=True,
        )

    async def test_connection(self) -> ConnectionHealthResult:
        start_time = time.perf_counter()
        engine = self._get_engine()

        try:
            async with engine.connect() as conn:
                res = await conn.execute(text("SELECT version();"))
                version_str = res.scalar() or "PostgreSQL"
                latency = (time.perf_counter() - start_time) * 1000

                return ConnectionHealthResult(
                    is_healthy=True,
                    latency_ms=round(latency, 2),
                    server_version=str(version_str),
                    database_name=self.config.get("database_name"),
                )
        except Exception as e:
            latency = (time.perf_counter() - start_time) * 1000
            return ConnectionHealthResult(
                is_healthy=False,
                latency_ms=round(latency, 2),
                error_message=str(e),
            )
        finally:
            await engine.dispose()

    async def introspect_schema(self) -> DatabaseMetadata:
        engine = self._get_engine()

        try:
            async with engine.connect() as conn:
                ver_res = await conn.execute(text("SELECT version();"))
                server_ver = ver_res.scalar() or "PostgreSQL"

                schema_query = text("""
                    SELECT schema_name FROM information_schema.schemata
                    WHERE schema_name NOT IN ('pg_catalog', 'information_schema')
                    ORDER BY schema_name;
                """)
                schema_res = await conn.execute(schema_query)
                schemas = [row[0] for row in schema_res.fetchall()]

                table_query = text("""
                    SELECT t.table_schema, t.table_name, t.table_type,
                           COALESCE(c.reltuples::bigint, 0) AS estimated_rows
                    FROM information_schema.tables t
                    LEFT JOIN pg_class c
                        ON c.relname = t.table_name
                    LEFT JOIN pg_namespace n
                        ON n.oid = c.relnamespace AND n.nspname = t.table_schema
                    WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema')
                    ORDER BY t.table_schema, t.table_name;
                """)
                table_res = await conn.execute(table_query)
                table_rows = table_res.fetchall()

                column_query = text("""
                    SELECT table_schema, table_name, column_name, data_type, udt_name, is_nullable,
                           character_maximum_length, numeric_precision, numeric_scale, ordinal_position
                    FROM information_schema.columns
                    WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
                    ORDER BY table_schema, table_name, ordinal_position;
                """)
                column_res = await conn.execute(column_query)
                col_rows = column_res.fetchall()

                cols_by_table: Dict[tuple, List[ColumnMetadata]] = {}
                total_columns = 0
                for c in col_rows:
                    key = (c[0], c[1])
                    if key not in cols_by_table:
                        cols_by_table[key] = []

                    cols_by_table[key].append(
                        ColumnMetadata(
                            name=c[2],
                            data_type=c[3],
                            native_type=c[4],
                            nullable=(c[5].upper() == "YES"),
                            max_length=c[6],
                            numeric_precision=c[7],
                            numeric_scale=c[8],
                        )
                    )
                    total_columns += 1

                tables: List[TableMetadata] = []
                for t in table_rows:
                    s_name, t_name, t_type = t[0], t[1], t[2]
                    # estimated_rows comes from pg_class.reltuples (planner stats) — no N+1 COUNT(*)
                    row_cnt = max(0, t[3])
                    col_list = cols_by_table.get((s_name, t_name), [])

                    tables.append(
                        TableMetadata(
                            schema_name=s_name,
                            table_name=t_name,
                            table_type=t_type.lower(),
                            estimated_rows=row_cnt,
                            columns=col_list,
                        )
                    )

                return DatabaseMetadata(
                    database_name=self.config.get("database_name", "postgres"),
                    server_version=str(server_ver),
                    schemas=schemas,
                    tables=tables,
                    total_tables=len(tables),
                    total_columns=total_columns,
                )
        finally:
            await engine.dispose()

    async def get_table_sample(
        self, table_name: str, schema_name: str = "public", limit: int = 10
    ) -> List[Dict[str, Any]]:
        engine = self._get_engine()

        try:
            async with engine.connect() as conn:
                stmt = text(f'SELECT * FROM "{schema_name}"."{table_name}" LIMIT :limit')
                res = await conn.execute(stmt, {"limit": limit})
                keys = res.keys()
                rows = res.fetchall()
                return [dict(zip(keys, row)) for row in rows]
        finally:
            await engine.dispose()

    async def stream_table_data(
        self, table_name: str, schema_name: str = "public", chunk_size: int = 10000
    ) -> AsyncIterator[List[Dict[str, Any]]]:
        engine = self._get_engine()

        try:
            async with engine.connect() as conn:
                result_stream = await conn.stream(
                    text(f'SELECT * FROM "{schema_name}"."{table_name}"')
                )
                keys = result_stream.keys()

                batch: List[Dict[str, Any]] = []
                async for row in result_stream:
                    batch.append(dict(zip(keys, row)))
                    if len(batch) >= chunk_size:
                        yield batch
                        batch = []

                if batch:
                    yield batch
        finally:
            await engine.dispose()
