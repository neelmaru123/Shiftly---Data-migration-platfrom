"""
SQL Metadata Introspectors.
Executes native SQL catalog introspection across PostgreSQL, MySQL, SQLite, and other SQL dialects.
Follows the Open/Closed Principle: each database dialect encapsulates its specific catalog queries.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from sqlalchemy import text

from engine.introspectors.base import BaseMetadataIntrospector

logger = logging.getLogger("docker-agent-metadata")


class SQLMetadataIntrospector(BaseMetadataIntrospector):
    """Base introspector for SQL databases leveraging database system catalogs."""

    def get_connect_args(self) -> Dict[str, Any]:
        """Returns engine connection arguments (e.g. connection timeout)."""
        return {"connect_timeout": 5}

    def get_version(self, conn: Any) -> str:
        """Fetches server version string."""
        try:
            res_ver = conn.execute(text("SELECT version();"))
            return str(res_ver.scalar() or "Unknown")
        except Exception:
            return "Unknown"

    def get_schemas(self, conn: Any) -> List[str]:
        """Fetches non-system database schema names."""
        try:
            res_sch = conn.execute(text("""
                SELECT schema_name FROM information_schema.schemata
                WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'sys', 'performance_schema', 'mysql')
                ORDER BY schema_name;
            """))
            schemas = [r[0] for r in res_sch.fetchall()]
            return schemas if schemas else ["public"]
        except Exception:
            return ["public"]

    def get_tables(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries table names and estimated row counts."""
        if db_name and db_name != "database":
            res_tbl = conn.execute(text("""
                SELECT table_schema, table_name, table_type, COALESCE(table_rows, 0) AS estimated_rows
                FROM information_schema.tables
                WHERE table_schema = :db_name
                ORDER BY table_schema, table_name;
            """), {"db_name": db_name})
        else:
            res_tbl = conn.execute(text("""
                SELECT table_schema, table_name, table_type, COALESCE(table_rows, 0) AS estimated_rows
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
                ORDER BY table_schema, table_name;
            """))
        return res_tbl.fetchall()

    def get_columns(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries column definitions."""
        if db_name and db_name != "database":
            res_col = conn.execute(text("""
                SELECT table_schema, table_name, column_name, ordinal_position,
                       data_type, data_type AS udt_name, is_nullable, character_maximum_length,
                       numeric_precision, numeric_scale, column_default
                FROM information_schema.columns
                WHERE table_schema = :db_name
                ORDER BY table_schema, table_name, ordinal_position;
            """), {"db_name": db_name})
        else:
            res_col = conn.execute(text("""
                SELECT table_schema, table_name, column_name, ordinal_position,
                       data_type, data_type AS udt_name, is_nullable, character_maximum_length,
                       numeric_precision, numeric_scale, column_default
                FROM information_schema.columns
                WHERE table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
                ORDER BY table_schema, table_name, ordinal_position;
            """))
        return res_col.fetchall()

    def get_constraints(self, conn: Any) -> Tuple[Set[Tuple[str, str, str]], List[Dict[str, Any]]]:
        """Queries primary key columns and general table constraints."""
        pk_columns: Set[Tuple[str, str, str]] = set()
        constraints_raw: List[Dict[str, Any]] = []
        try:
            res_cst = conn.execute(text("""
                SELECT tc.table_schema, tc.table_name, tc.constraint_name, tc.constraint_type, kcu.column_name
                FROM information_schema.table_constraints tc
                LEFT JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                WHERE tc.table_schema NOT IN ('pg_catalog', 'information_schema', 'sys', 'performance_schema', 'mysql');
            """))
            for r in res_cst.fetchall():
                s_name, t_name, c_name, c_type, col_name = r[0], r[1], r[2], r[3], r[4]
                if c_type.upper() == "PRIMARY KEY" and col_name:
                    pk_columns.add((s_name.lower(), t_name.lower(), col_name.lower()))
                constraints_raw.append({
                    "schema_name": s_name,
                    "table_name": t_name,
                    "constraint_name": c_name,
                    "constraint_type": c_type.lower(),
                })
        except Exception:
            pass
        return pk_columns, constraints_raw

    def get_relationships(self, conn: Any) -> List[Dict[str, Any]]:
        """Queries foreign key relationships."""
        return []

    def introspect(
        self,
        identifier: str,
        sync_url: str,
        db_name: str,
        scheme: str,
        create_engine_func: Optional[Callable] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Executes full schema catalog introspection for a SQL database."""
        if create_engine_func is None:
            import metadata_engine
            create_engine_func = getattr(metadata_engine, "create_engine", None)
            if create_engine_func is None:
                from sqlalchemy import create_engine as sa_create_engine
                create_engine_func = sa_create_engine

        try:
            engine = create_engine_func(
                sync_url,
                echo=False,
                pool_pre_ping=True,
                connect_args=self.get_connect_args(),
            )
            with engine.connect() as conn:
                ver_str = self.get_version(conn)
                self.get_schemas(conn)

                tables_raw: List[Tuple] = []
                try:
                    tables_raw = self.get_tables(conn, db_name)
                    if len(tables_raw) > 500:
                        logger.info(
                            f"Database '{identifier}' contains {len(tables_raw)} tables. "
                            f"Truncating metadata introspection to top 500 tables ordered by estimated row count."
                        )
                        tables_raw = sorted(tables_raw, key=lambda r: r[3] or 0, reverse=True)[:500]
                except Exception as tbl_err:
                    logger.warning(f"Could not query tables for '{identifier}': {tbl_err}")

                columns_raw: List[Tuple] = []
                try:
                    columns_raw = self.get_columns(conn, db_name)
                except Exception as col_err:
                    logger.warning(f"Could not query columns for '{identifier}': {col_err}")

                pk_columns, constraints_raw = self.get_constraints(conn)
                relationships_raw = self.get_relationships(conn)

            engine.dispose()

            # Group columns by (schema_name, table_name)
            cols_by_table: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for c in columns_raw:
                s_name, t_name, c_name = c[0], c[1], c[2]
                ord_pos, data_type, udt_name, is_null = c[3], c[4], c[5], c[6]
                max_len, num_prec, num_scale, col_def = c[7], c[8], c[9], c[10]

                key = (s_name.lower(), t_name.lower())
                if key not in cols_by_table:
                    cols_by_table[key] = []

                is_pk = (s_name.lower(), t_name.lower(), c_name.lower()) in pk_columns

                cols_by_table[key].append({
                    "column_name": c_name,
                    "ordinal_position": ord_pos or len(cols_by_table[key]) + 1,
                    "data_type": data_type or udt_name or "varchar",
                    "native_data_type": udt_name or data_type or "varchar",
                    "nullable": (str(is_null).upper() == "YES"),
                    "is_primary_key": is_pk,
                    "is_unique": is_pk,
                    "default_value": str(col_def) if col_def is not None else None,
                    "max_length": max_len,
                    "numeric_precision": num_prec,
                    "numeric_scale": num_scale,
                })

            # Group constraints by (schema_name, table_name)
            csts_by_table: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for cst in constraints_raw:
                key = (cst["schema_name"].lower(), cst["table_name"].lower())
                if key not in csts_by_table:
                    csts_by_table[key] = []
                csts_by_table[key].append({
                    "constraint_name": cst["constraint_name"],
                    "constraint_type": cst["constraint_type"],
                })

            # Assemble structured Tables list
            tables_payload: List[Dict[str, Any]] = []
            total_cols_count = 0
            total_rows_count = 0

            for t in tables_raw:
                s_name, t_name, t_type, est_rows = t[0], t[1], t[2], t[3]
                key = (s_name.lower(), t_name.lower())
                table_cols = cols_by_table.get(key, [])
                table_csts = csts_by_table.get(key, [])
                total_cols_count += len(table_cols)
                total_rows_count += max(0, est_rows or 0)

                tables_payload.append({
                    "schema_name": s_name,
                    "table_name": t_name,
                    "table_type": str(t_type).lower() if t_type else "table",
                    "row_count": max(0, est_rows or 0),
                    "size_bytes": 0,
                    "columns": table_cols,
                    "constraints": table_csts,
                })

            snapshot_payload = {
                "identifier": identifier,
                "database_name": db_name,
                "database_version": ver_str[:250] if ver_str else "Unknown",
                "total_tables": len(tables_payload),
                "total_columns": total_cols_count,
                "total_rows": total_rows_count,
                "tables": tables_payload,
                "relationships": relationships_raw,
            }

            logger.info(
                f"Successfully introspected database '{identifier}' "
                f"(Database: {db_name}, Tables: {len(tables_payload)}, Columns: {total_cols_count})."
            )
            return snapshot_payload

        except Exception as exc:
            err_msg = str(exc)
            logger.error(f"Error during metadata introspection for '{identifier}': {err_msg}")
            return {
                "__introspection_error__": True,
                "identifier": identifier,
                "error_message": err_msg,
            }


class PostgresMetadataIntrospector(SQLMetadataIntrospector):
    """PostgreSQL-specific system catalog introspector."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        return "postgres" in scheme.lower()

    def get_tables(self, conn: Any, db_name: str) -> List[Tuple]:
        res_tbl = conn.execute(text("""
            SELECT t.table_schema, t.table_name, t.table_type,
                   COALESCE(c.reltuples::bigint, 0) AS estimated_rows
            FROM information_schema.tables t
            LEFT JOIN pg_class c ON c.relname = t.table_name
            LEFT JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = t.table_schema
            WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema')
            ORDER BY t.table_schema, t.table_name;
        """))
        return res_tbl.fetchall()

    def get_columns(self, conn: Any, db_name: str) -> List[Tuple]:
        res_col = conn.execute(text("""
            SELECT table_schema, table_name, column_name, ordinal_position,
                   data_type, udt_name, is_nullable, character_maximum_length,
                   numeric_precision, numeric_scale, column_default
            FROM information_schema.columns
            WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
            ORDER BY table_schema, table_name, ordinal_position;
        """))
        return res_col.fetchall()

    def get_relationships(self, conn: Any) -> List[Dict[str, Any]]:
        relationships_raw: List[Dict[str, Any]] = []
        try:
            res_fk = conn.execute(text("""
                SELECT kcu.table_schema AS src_schema,
                       kcu.table_name AS src_table,
                       kcu.column_name AS src_column,
                       ccu.table_schema AS tgt_schema,
                       ccu.table_name AS tgt_table,
                       ccu.column_name AS tgt_column
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                JOIN information_schema.constraint_column_usage ccu
                  ON ccu.constraint_name = tc.constraint_name
                 AND ccu.table_schema = tc.table_schema
                WHERE tc.constraint_type = 'FOREIGN KEY';
            """))
            for r in res_fk.fetchall():
                relationships_raw.append({
                    "source_schema": r[0],
                    "source_table": r[1],
                    "source_column": r[2],
                    "target_schema": r[3],
                    "target_table": r[4],
                    "target_column": r[5],
                    "relationship_type": "foreign_key",
                    "confidence": 1.0,
                })
        except Exception:
            pass
        return relationships_raw


class MySQLMetadataIntrospector(SQLMetadataIntrospector):
    """MySQL and MariaDB-specific system catalog introspector."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        s = scheme.lower()
        return "mysql" in s or "mariadb" in s


class SQLiteMetadataIntrospector(SQLMetadataIntrospector):
    """SQLite-specific introspector."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        return "sqlite" in scheme.lower()

    def get_connect_args(self) -> Dict[str, Any]:
        return {}


class MSSQLMetadataIntrospector(SQLMetadataIntrospector):
    """Microsoft SQL Server and Azure SQL system catalog introspector."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        s = scheme.lower()
        u = url.lower()
        return "mssql" in s or "sqlserver" in s or "mssql" in u or "sqlserver" in u

    def get_connect_args(self) -> Dict[str, Any]:
        return {"login_timeout": 5}

    def get_version(self, conn: Any) -> str:
        try:
            res_ver = conn.execute(text("SELECT @@VERSION;"))
            return str(res_ver.scalar() or "Unknown Microsoft SQL Server")
        except Exception:
            return "Microsoft SQL Server"

    def get_schemas(self, conn: Any) -> List[str]:
        try:
            res_sch = conn.execute(text("""
                SELECT schema_name FROM information_schema.schemata
                WHERE schema_name NOT IN (
                    'guest', 'INFORMATION_SCHEMA', 'sys', 'db_owner', 'db_accessadmin',
                    'db_securityadmin', 'db_ddladmin', 'db_backupoperator', 'db_datareader',
                    'db_datawriter', 'db_denydatareader', 'db_denydatawriter'
                )
                ORDER BY schema_name;
            """))
            schemas = [r[0] for r in res_sch.fetchall()]
            return schemas if schemas else ["dbo"]
        except Exception:
            return ["dbo"]

    def get_tables(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries table names and estimated row counts using fast partition metadata."""
        query = text("""
            SELECT s.name AS table_schema,
                   t.name AS table_name,
                   'BASE TABLE' AS table_type,
                   COALESCE(p.rows, 0) AS estimated_rows
            FROM sys.tables t
            JOIN sys.schemas s ON s.schema_id = t.schema_id
            LEFT JOIN (
                SELECT object_id, SUM(rows) AS rows
                FROM sys.partitions
                WHERE index_id IN (0, 1)
                GROUP BY object_id
            ) p ON p.object_id = t.object_id
            WHERE t.is_ms_shipped = 0
            ORDER BY s.name, t.name;
        """)
        res_tbl = conn.execute(query)
        return res_tbl.fetchall()

    def get_columns(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries columns from MSSQL information schema with schema join."""
        query = text("""
            SELECT c.table_schema, c.table_name, c.column_name, c.ordinal_position,
                   c.data_type, c.data_type AS udt_name, c.is_nullable, c.character_maximum_length,
                   c.numeric_precision, c.numeric_scale, c.column_default
            FROM information_schema.columns c
            JOIN sys.tables t ON t.name = c.table_name
            JOIN sys.schemas s ON s.name = c.table_schema AND s.schema_id = t.schema_id
            WHERE t.is_ms_shipped = 0
            ORDER BY c.table_schema, c.table_name, c.ordinal_position;
        """)
        res_col = conn.execute(query)
        return res_col.fetchall()

    def get_constraints(self, conn: Any) -> Tuple[Set[Tuple[str, str, str]], List[Dict[str, Any]]]:
        """Queries primary key and unique constraints from sys catalogs."""
        pk_columns: Set[Tuple[str, str, str]] = set()
        constraints_raw: List[Dict[str, Any]] = []
        try:
            query = text("""
                SELECT s.name AS table_schema,
                       t.name AS table_name,
                       i.name AS constraint_name,
                       CASE WHEN i.is_primary_key = 1 THEN 'PRIMARY KEY' ELSE 'UNIQUE' END AS constraint_type,
                       col.name AS column_name
                FROM sys.indexes i
                JOIN sys.tables t ON t.object_id = i.object_id
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
                JOIN sys.columns col ON col.object_id = ic.object_id AND col.column_id = ic.column_id
                WHERE (i.is_primary_key = 1 OR i.is_unique_constraint = 1)
                  AND t.is_ms_shipped = 0
                ORDER BY s.name, t.name, ic.key_ordinal;
            """)
            res_cst = conn.execute(query)
            for r in res_cst.fetchall():
                s_name, t_name, c_name, c_type, col_name = r[0], r[1], r[2], r[3], r[4]
                if c_type.upper() == "PRIMARY KEY" and col_name:
                    pk_columns.add((s_name.lower(), t_name.lower(), col_name.lower()))
                constraints_raw.append({
                    "schema_name": s_name,
                    "table_name": t_name,
                    "constraint_name": c_name,
                    "constraint_type": c_type.lower(),
                })
        except Exception as exc:
            logger.warning(f"Error querying MSSQL constraints: {exc}")
        return pk_columns, constraints_raw

    def get_relationships(self, conn: Any) -> List[Dict[str, Any]]:
        """Queries foreign key relationships from sys catalogs."""
        relationships_raw: List[Dict[str, Any]] = []
        try:
            query = text("""
                SELECT s1.name AS src_schema,
                       t1.name AS src_table,
                       c1.name AS src_column,
                       s2.name AS tgt_schema,
                       t2.name AS tgt_table,
                       c2.name AS tgt_column
                FROM sys.foreign_key_columns fkc
                JOIN sys.tables t1 ON t1.object_id = fkc.parent_object_id
                JOIN sys.schemas s1 ON s1.schema_id = t1.schema_id
                JOIN sys.columns c1 ON c1.object_id = fkc.parent_object_id AND c1.column_id = fkc.parent_column_id
                JOIN sys.tables t2 ON t2.object_id = fkc.referenced_object_id
                JOIN sys.schemas s2 ON s2.schema_id = t2.schema_id
                JOIN sys.columns c2 ON c2.object_id = fkc.referenced_object_id AND c2.column_id = fkc.referenced_column_id
                WHERE t1.is_ms_shipped = 0;
            """)
            res_fk = conn.execute(query)
            for r in res_fk.fetchall():
                relationships_raw.append({
                    "source_schema": r[0],
                    "source_table": r[1],
                    "source_column": r[2],
                    "target_schema": r[3],
                    "target_table": r[4],
                    "target_column": r[5],
                    "relationship_type": "foreign_key",
                    "confidence": 1.0,
                })
        except Exception as exc:
            logger.warning(f"Error querying MSSQL foreign keys: {exc}")
        return relationships_raw


_ORACLE_SYSTEM_SCHEMAS = (
    "'SYS', 'SYSTEM', 'OUTLN', 'DBSNMP', 'APPQOSSYS', 'XDB', 'WMSYS', "
    "'CTXSYS', 'MDSYS', 'ORDSYS', 'ORDDATA', 'ANONYMOUS', 'APEX_PUBLIC_USER', "
    "'FLOWS_FILES', 'GSMADMIN_INTERNAL', 'AUDSYS', 'DIP', 'OJVMSYS', 'LBACSYS', 'DVF', 'DVSYS'"
)


class OracleMetadataIntrospector(SQLMetadataIntrospector):
    """Oracle Database system catalog introspector (Oracle 12c through 23ai)."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        s = scheme.lower()
        u = url.lower()
        return "oracle" in s or "oracledb" in s or "oracle" in u or "oracledb" in u

    def get_connect_args(self) -> Dict[str, Any]:
        return {"tcp_connect_timeout": 5.0}

    def get_version(self, conn: Any) -> str:
        try:
            res_ver = conn.execute(text("SELECT banner FROM v$version WHERE ROWNUM = 1"))
            return str(res_ver.scalar() or "Oracle Database")
        except Exception:
            return "Oracle Database"

    def get_schemas(self, conn: Any) -> List[str]:
        try:
            query = text(f"""
                SELECT DISTINCT owner
                FROM all_tables
                WHERE owner NOT IN ({_ORACLE_SYSTEM_SCHEMAS})
                ORDER BY owner
            """)
            res_sch = conn.execute(query)
            schemas = [r[0] for r in res_sch.fetchall()]
            return schemas if schemas else ["SYSTEM"]
        except Exception:
            return ["SYSTEM"]

    def get_tables(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries table names and estimated row counts using ALL_TABLES."""
        query = text(f"""
            SELECT owner AS table_schema,
                   table_name,
                   'BASE TABLE' AS table_type,
                   COALESCE(num_rows, 0) AS estimated_rows
            FROM all_tables
            WHERE owner NOT IN ({_ORACLE_SYSTEM_SCHEMAS})
            ORDER BY owner, table_name
        """)
        res_tbl = conn.execute(query)
        return res_tbl.fetchall()

    def get_columns(self, conn: Any, db_name: str) -> List[Tuple]:
        """Queries columns from ALL_TAB_COLUMNS."""
        query = text(f"""
            SELECT owner AS table_schema,
                   table_name,
                   column_name,
                   column_id AS ordinal_position,
                   data_type,
                   data_type AS udt_name,
                   CASE WHEN nullable = 'Y' THEN 'YES' ELSE 'NO' END AS is_nullable,
                   char_length AS character_maximum_length,
                   data_precision AS numeric_precision,
                   data_scale AS numeric_scale,
                   data_default AS column_default
            FROM all_tab_columns
            WHERE owner NOT IN ({_ORACLE_SYSTEM_SCHEMAS})
            ORDER BY owner, table_name, column_id
        """)
        res_col = conn.execute(query)
        return res_col.fetchall()

    def get_constraints(self, conn: Any) -> Tuple[Set[Tuple[str, str, str]], List[Dict[str, Any]]]:
        """Queries primary key and unique constraints from ALL_CONSTRAINTS & ALL_CONS_COLUMNS."""
        pk_columns: Set[Tuple[str, str, str]] = set()
        constraints_raw: List[Dict[str, Any]] = []
        try:
            query = text(f"""
                SELECT ac.owner AS table_schema,
                       ac.table_name,
                       ac.constraint_name,
                       CASE WHEN ac.constraint_type = 'P' THEN 'PRIMARY KEY' ELSE 'UNIQUE' END AS constraint_type,
                       acc.column_name
                FROM all_constraints ac
                JOIN all_cons_columns acc ON ac.owner = acc.owner AND ac.constraint_name = acc.constraint_name
                WHERE ac.constraint_type IN ('P', 'U')
                  AND ac.owner NOT IN ({_ORACLE_SYSTEM_SCHEMAS})
                ORDER BY ac.owner, ac.table_name, acc.position
            """)
            res_cst = conn.execute(query)
            for r in res_cst.fetchall():
                s_name, t_name, c_name, c_type, col_name = r[0], r[1], r[2], r[3], r[4]
                if c_type.upper() == "PRIMARY KEY" and col_name:
                    pk_columns.add((s_name.lower(), t_name.lower(), col_name.lower()))
                constraints_raw.append({
                    "schema_name": s_name,
                    "table_name": t_name,
                    "constraint_name": c_name,
                    "constraint_type": c_type.lower(),
                })
        except Exception as exc:
            logger.warning(f"Error querying Oracle constraints: {exc}")
        return pk_columns, constraints_raw

    def get_relationships(self, conn: Any) -> List[Dict[str, Any]]:
        """Queries foreign key relationships from ALL_CONSTRAINTS."""
        relationships_raw: List[Dict[str, Any]] = []
        try:
            query = text(f"""
                SELECT ac.owner AS src_schema,
                       ac.table_name AS src_table,
                       acc.column_name AS src_column,
                       ref_ac.owner AS tgt_schema,
                       ref_ac.table_name AS tgt_table,
                       ref_acc.column_name AS tgt_column
                FROM all_constraints ac
                JOIN all_cons_columns acc ON ac.owner = acc.owner AND ac.constraint_name = acc.constraint_name
                JOIN all_constraints ref_ac ON ac.r_owner = ref_ac.owner AND ac.r_constraint_name = ref_ac.constraint_name
                JOIN all_cons_columns ref_acc ON ref_ac.owner = ref_acc.owner AND ref_ac.constraint_name = ref_acc.constraint_name AND acc.position = ref_acc.position
                WHERE ac.constraint_type = 'R'
                  AND ac.owner NOT IN ({_ORACLE_SYSTEM_SCHEMAS})
            """)
            res_fk = conn.execute(query)
            for r in res_fk.fetchall():
                relationships_raw.append({
                    "source_schema": r[0],
                    "source_table": r[1],
                    "source_column": r[2],
                    "target_schema": r[3],
                    "target_table": r[4],
                    "target_column": r[5],
                    "relationship_type": "foreign_key",
                    "confidence": 1.0,
                })
        except Exception as exc:
            logger.warning(f"Error querying Oracle foreign keys: {exc}")
        return relationships_raw


class GenericSQLMetadataIntrospector(SQLMetadataIntrospector):
    """Fallback introspector for standard ANSI SQL / SQLAlchemy connections."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        return True
