"""
Target database DDL statement execution module for agent engine.
"""

import logging
from typing import List
from sqlalchemy import text
from .db import _get_engine

logger = logging.getLogger("docker-agent-execution")


class DDLExecutor:
    """Executes target database DDL statements (pre_migration_ddl and post_migration_ddl)."""

    @staticmethod
    def _ensure_database_exists(db_url: str):
        """Ensures target database exists across PostgreSQL, MySQL, and MongoDB before introspection or DDL execution."""
        from urllib.parse import urlparse
        if not db_url or not db_url.strip():
            return

        db_url_lower = db_url.lower()

        # 1. MongoDB Target Database Verification / Creation
        if "mongo" in db_url_lower or db_url.startswith("mongodb://") or db_url.startswith("mongodb+srv://"):
            try:
                import importlib
                pymongo = importlib.import_module("pymongo")
                clean_url = db_url.split("?")[0]
                db_name = clean_url.rsplit("/", 1)[-1] if "/" in clean_url else "target_db"
                if not db_name or db_name.startswith("mongodb"):
                    db_name = "target_db"
                try:
                    client = pymongo.MongoClient(db_url, serverSelectionTimeoutMS=4000)
                    client.admin.command('ping')
                except Exception:
                    clean_conn = db_url.split("@")[-1] if "@" in db_url else db_url
                    if not clean_conn.startswith("mongodb://") and not clean_conn.startswith("mongodb+srv://"):
                        clean_conn = f"mongodb://{clean_conn}"
                    clean_conn = clean_conn.split("?")[0]
                    client = pymongo.MongoClient(clean_conn, serverSelectionTimeoutMS=4000)
                    client.admin.command('ping')
                # Access database namespace so it is registered
                _ = client[db_name]
                logger.info(f"Target MongoDB database '{db_name}' verified and ready.")
            except Exception as mongo_exc:
                logger.warning(f"Notice during MongoDB target database verification: {mongo_exc}")
            return

        # 2. SQLite Target Database (file-based: automatically created)
        if "sqlite" in db_url_lower:
            return

        # 3. PostgreSQL & MySQL SQL Target Databases
        try:
            engine = _get_engine(db_url)
            with engine.connect() as conn:
                if "oracle" in db_url_lower:
                    conn.execute(text("SELECT 1 FROM DUAL"))
                else:
                    conn.execute(text("SELECT 1"))
        except Exception as exc:
            exc_str = str(exc)
            if (
                "1049" in exc_str
                or "database" in exc_str.lower() and "does not exist" in exc_str.lower()
                or "FATAL:  database" in exc_str
                or "Unknown database" in exc_str
                or "Cannot open database" in exc_str
                or "4060" in exc_str
            ):
                from urllib.parse import urlparse
                parsed = urlparse(db_url)
                db_name = parsed.path.lstrip('/')
                logger.info(f"Target database '{db_name}' does not exist yet. Attempting auto-creation...")

                try:
                    if "mysql" in db_url_lower:
                        admin_url = db_url.rsplit('/', 1)[0] + '/'
                        adm_engine = _get_engine(admin_url)
                        with adm_engine.connect() as conn:
                            conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{db_name}` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
                            logger.info(f"Auto-created missing MySQL target database '{db_name}'.")
                    elif "postgres" in db_url_lower:
                        admin_url = db_url.rsplit('/', 1)[0] + '/postgres'
                        adm_engine = _get_engine(admin_url)
                        with adm_engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                            chk_res = conn.execute(
                                text("SELECT 1 FROM pg_database WHERE datname = :dbname"),
                                {"dbname": db_name},
                            )
                            if not chk_res.scalar():
                                conn.execute(text(f'CREATE DATABASE "{db_name}"'))
                                logger.info(f"Auto-created missing PostgreSQL target database '{db_name}'.")
                    elif "mssql" in db_url_lower or "sqlserver" in db_url_lower:
                        admin_url = db_url.rsplit('/', 1)[0] + '/master'
                        adm_engine = _get_engine(admin_url)
                        with adm_engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                            chk_res = conn.execute(
                                text("SELECT 1 FROM sys.databases WHERE name = :dbname"),
                                {"dbname": db_name},
                            )
                            if not chk_res.scalar():
                                conn.execute(text(f"CREATE DATABASE [{db_name}]"))
                                logger.info(f"Auto-created missing MSSQL target database '{db_name}'.")
                    elif "oracle" in db_url_lower or "oracledb" in db_url_lower:
                        # Fast connectivity / schema preflight verification for Oracle target
                        adm_engine = _get_engine(db_url)
                        with adm_engine.connect() as conn:
                            pass
                        logger.info(f"Verified Oracle target database connectivity for '{db_name}'.")
                except Exception as create_exc:
                    logger.warning(f"Could not auto-create target database '{db_name}': {create_exc}")

    @staticmethod
    def get_existing_tables_and_counts(db_url: str, engine_type: str = "postgresql") -> List[dict]:
        """
        Inspects the target database live to find all existing user tables/collections and their row counts.
        """
        results: List[dict] = []
        if not db_url:
            return results

        clean_type = (engine_type or "postgresql").lower().strip()

        # MongoDB Collection Inspection
        if clean_type in ("mongodb", "mongo") or "mongo" in db_url.lower():
            try:
                import importlib
                pymongo = importlib.import_module("pymongo")
                clean_url = db_url.split("?")[0]
                db_name = clean_url.rsplit("/", 1)[-1] if "/" in clean_url else "target_db"
                try:
                    client = pymongo.MongoClient(db_url, serverSelectionTimeoutMS=3000)
                    client.admin.command('ping')
                except Exception:
                    clean_conn = db_url.split("@")[-1] if "@" in db_url else db_url
                    if not clean_conn.startswith("mongodb://") and not clean_conn.startswith("mongodb+srv://"):
                        clean_conn = f"mongodb://{clean_conn}"
                    clean_conn = clean_conn.split("?")[0]
                    client = pymongo.MongoClient(clean_conn, serverSelectionTimeoutMS=3000)
                db = client[db_name]
                for coll_name in db.list_collection_names():
                    if coll_name.startswith("system."):
                        continue
                    try:
                        cnt = db[coll_name].count_documents({})
                    except Exception:
                        cnt = db[coll_name].estimated_document_count()
                    results.append({"table_name": coll_name, "row_count": cnt})
            except Exception as exc:
                logger.warning(f"Could not inspect existing MongoDB collections: {exc}")
            return results

        # SQL Target Databases (PostgreSQL, MySQL, SQLite)
        try:
            engine = _get_engine(db_url)
            with engine.connect() as conn:
                if "postgres" in clean_type or "postgres" in db_url.lower():
                    stmt = text("""
                        SELECT table_name 
                        FROM information_schema.tables 
                        WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
                        ORDER BY table_name;
                    """)
                    tbl_rows = conn.execute(stmt).fetchall()
                    for r in tbl_rows:
                        t_name = r[0]
                        try:
                            c_res = conn.execute(text(f'SELECT COUNT(*) FROM "{t_name}"'))
                            cnt = c_res.scalar() or 0
                        except Exception:
                            cnt = 0
                        results.append({"table_name": t_name, "row_count": cnt})

                elif "mysql" in clean_type or "mysql" in db_url.lower():
                    from urllib.parse import urlparse
                    db_name = urlparse(db_url).path.lstrip('/')
                    stmt = text("""
                        SELECT table_name 
                        FROM information_schema.tables 
                        WHERE table_schema = :db_name AND table_type = 'BASE TABLE'
                        ORDER BY table_name;
                    """)
                    tbl_rows = conn.execute(stmt, {"db_name": db_name}).fetchall()
                    for r in tbl_rows:
                        t_name = r[0]
                        try:
                            c_res = conn.execute(text(f'SELECT COUNT(*) FROM `{t_name}`'))
                            cnt = c_res.scalar() or 0
                        except Exception:
                            cnt = 0
                        results.append({"table_name": t_name, "row_count": cnt})

                elif "sqlite" in clean_type or "sqlite" in db_url.lower():
                    stmt = text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")
                    tbl_rows = conn.execute(stmt).fetchall()
                    for r in tbl_rows:
                        t_name = r[0]
                        try:
                            c_res = conn.execute(text(f'SELECT COUNT(*) FROM "{t_name}"'))
                            cnt = c_res.scalar() or 0
                        except Exception:
                            cnt = 0
                        results.append({"table_name": t_name, "row_count": cnt})

                elif "mssql" in clean_type or "sqlserver" in clean_type or "mssql" in db_url.lower() or "sqlserver" in db_url.lower():
                    stmt = text("""
                        SELECT t.name AS table_name, COALESCE(SUM(p.rows), 0) AS row_count
                        FROM sys.tables t
                        JOIN sys.schemas s ON t.schema_id = s.schema_id
                        LEFT JOIN sys.partitions p ON t.object_id = p.object_id AND p.index_id IN (0, 1)
                        WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA') AND t.is_ms_shipped = 0
                        GROUP BY t.name
                        ORDER BY t.name;
                    """)
                    tbl_rows = conn.execute(stmt).fetchall()
                    for r in tbl_rows:
                        results.append({"table_name": str(r[0]), "row_count": int(r[1] or 0)})

                elif "oracle" in clean_type or "oracle" in db_url.lower():
                    stmt = text("""
                        SELECT table_name, COALESCE(num_rows, 0) AS row_count
                        FROM all_tables
                        WHERE owner = USER
                          AND table_name NOT LIKE 'AQ$%'
                          AND table_name NOT LIKE 'DEF$%'
                          AND table_name NOT LIKE 'MVIEW$%'
                          AND table_name NOT LIKE 'LOGMNR%'
                          AND table_name NOT LIKE 'REPCAT$%'
                          AND table_name NOT LIKE 'LOGSTDBY%'
                          AND table_name NOT LIKE 'OL$%'
                          AND table_name NOT LIKE 'SYS_%'
                          AND table_name NOT LIKE 'DR$%'
                          AND table_name NOT IN ('HELP', 'SQLPLUS_PRODUCT_PROFILE')
                        ORDER BY table_name
                    """)
                    tbl_rows = conn.execute(stmt).fetchall()
                    for r in tbl_rows:
                        results.append({"table_name": str(r[0]), "row_count": int(r[1] or 0)})

        except Exception as exc:
            logger.warning(f"Could not inspect existing target tables: {exc}")

        return results

    @staticmethod
    def clean_wipe_target_database(db_url: str, engine_type: str = "postgresql") -> List[str]:
        """
        Completely drops all existing tables or collections in the target database.
        Returns the list of dropped table/collection names.
        """
        dropped_tables: List[str] = []
        if not db_url:
            return dropped_tables

        clean_type = (engine_type or "postgresql").lower().strip()

        # 1. MongoDB: Drop collections
        if clean_type in ("mongodb", "mongo") or "mongo" in db_url.lower():
            try:
                import importlib
                pymongo = importlib.import_module("pymongo")
                clean_url = db_url.split("?")[0]
                db_name = clean_url.rsplit("/", 1)[-1] if "/" in clean_url else "target_db"
                client = pymongo.MongoClient(db_url, serverSelectionTimeoutMS=5000)
                db = client[db_name]
                for coll_name in db.list_collection_names():
                    if coll_name.startswith("system."):
                        continue
                    db.drop_collection(coll_name)
                    dropped_tables.append(coll_name)
                    logger.info(f"[Clean Wipe] Dropped MongoDB collection '{coll_name}'.")
            except Exception as exc:
                logger.error(f"Error during MongoDB target clean wipe: {exc}")
                raise RuntimeError(f"Clean wipe failed for MongoDB target: {exc}")
            return dropped_tables

        # 2. SQL Databases (PostgreSQL, MySQL, SQLite)
        DDLExecutor._ensure_database_exists(db_url)
        engine = _get_engine(db_url)

        try:
            if "postgres" in clean_type or "postgres" in db_url.lower():
                with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                    fetch_stmt = text("""
                        SELECT table_name 
                        FROM information_schema.tables 
                        WHERE table_schema = 'public' AND table_type = 'BASE TABLE';
                    """)
                    rows = conn.execute(fetch_stmt).fetchall()
                    for r in rows:
                        t_name = r[0]
                        conn.execute(text(f'DROP TABLE IF EXISTS "{t_name}" CASCADE;'))
                        dropped_tables.append(t_name)
                        logger.info(f"[Clean Wipe] Dropped PostgreSQL table '{t_name}' CASCADE.")

            elif "mysql" in clean_type or "mysql" in db_url.lower():
                from urllib.parse import urlparse
                db_name = urlparse(db_url).path.lstrip('/')
                with engine.connect() as conn:
                    conn.execute(text("SET FOREIGN_KEY_CHECKS = 0;"))
                    fetch_stmt = text("""
                        SELECT table_name 
                        FROM information_schema.tables 
                        WHERE table_schema = :db_name AND table_type = 'BASE TABLE';
                    """)
                    rows = conn.execute(fetch_stmt, {"db_name": db_name}).fetchall()
                    for r in rows:
                        t_name = r[0]
                        conn.execute(text(f'DROP TABLE IF EXISTS `{t_name}`;'))
                        dropped_tables.append(t_name)
                        logger.info(f"[Clean Wipe] Dropped MySQL table '{t_name}'.")
                    conn.execute(text("SET FOREIGN_KEY_CHECKS = 1;"))
                    try:
                        conn.commit()
                    except Exception:
                        pass

            elif "sqlite" in clean_type or "sqlite" in db_url.lower():
                with engine.begin() as conn:
                    conn.execute(text("PRAGMA foreign_keys = OFF;"))
                    rows = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")).fetchall()
                    for r in rows:
                        t_name = r[0]
                        conn.execute(text(f'DROP TABLE IF EXISTS "{t_name}";'))
                        dropped_tables.append(t_name)
                        logger.info(f"[Clean Wipe] Dropped SQLite table '{t_name}'.")
                    conn.execute(text("PRAGMA foreign_keys = ON;"))

            elif "mssql" in clean_type or "sqlserver" in clean_type or "mssql" in db_url.lower() or "sqlserver" in db_url.lower():
                with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                    # Step 1: Drop all foreign key constraints on target tables first to prevent constraint violations
                    fk_rows = conn.execute(text("""
                        SELECT s.name AS schema_name, t.name AS table_name, fk.name AS fk_name
                        FROM sys.foreign_keys fk
                        JOIN sys.tables t ON fk.parent_object_id = t.object_id
                        JOIN sys.schemas s ON t.schema_id = s.schema_id
                        WHERE t.is_ms_shipped = 0;
                    """)).fetchall()
                    for fk_r in fk_rows:
                        s_name, t_name, fk_name = fk_r[0], fk_r[1], fk_r[2]
                        try:
                            conn.execute(text(f"ALTER TABLE [{s_name}].[{t_name}] DROP CONSTRAINT [{fk_name}];"))
                        except Exception as fk_exc:
                            logger.warning(f"Notice dropping FK constraint [{fk_name}]: {fk_exc}")

                    # Step 2: Drop all user tables
                    tbl_rows = conn.execute(text("""
                        SELECT s.name AS schema_name, t.name AS table_name
                        FROM sys.tables t
                        JOIN sys.schemas s ON t.schema_id = s.schema_id
                        WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA') AND t.is_ms_shipped = 0;
                    """)).fetchall()
                    for r in tbl_rows:
                        s_name, t_name = r[0], r[1]
                        conn.execute(text(f"DROP TABLE IF EXISTS [{s_name}].[{t_name}];"))
                        dropped_tables.append(t_name)
                        logger.info(f"[Clean Wipe] Dropped MSSQL table '{t_name}'.")

            elif "oracle" in clean_type or "oracle" in db_url.lower():
                with engine.connect() as conn:
                    tbl_rows = conn.execute(text("""
                        SELECT table_name FROM all_tables
                        WHERE owner = USER
                          AND table_name NOT LIKE 'AQ$%'
                          AND table_name NOT LIKE 'DEF$%'
                          AND table_name NOT LIKE 'MVIEW$%'
                          AND table_name NOT LIKE 'LOGMNR%'
                          AND table_name NOT LIKE 'REPCAT$%'
                          AND table_name NOT LIKE 'LOGSTDBY%'
                          AND table_name NOT LIKE 'OL$%'
                          AND table_name NOT LIKE 'SYS_%'
                          AND table_name NOT LIKE 'DR$%'
                          AND table_name NOT IN ('HELP', 'SQLPLUS_PRODUCT_PROFILE')
                        ORDER BY table_name
                    """)).fetchall()
                    for r in tbl_rows:
                        t_name = r[0]
                        try:
                            conn.execute(text(f'DROP TABLE "{t_name}" CASCADE CONSTRAINTS PURGE'))
                            dropped_tables.append(t_name)
                            logger.info(f"[Clean Wipe] Dropped Oracle table '{t_name}' with CASCADE CONSTRAINTS PURGE.")
                        except Exception as drop_exc:
                            err_str = str(drop_exc)
                            if "65040" in err_str or "00942" in err_str:
                                logger.warning(f"Skipping protected/system Oracle table '{t_name}': {drop_exc}")
                            else:
                                logger.warning(f"Notice while dropping Oracle table '{t_name}': {drop_exc}")

        except Exception as exc:
            logger.error(f"Error during target database clean wipe: {exc}")
            raise RuntimeError(f"Clean wipe failed for target database: {exc}")

        return dropped_tables

    @staticmethod
    def _sanitize_ddl_statement(stmt: str, db_url: str) -> str:
        """Sanitizes DDL statements for dialect compatibility across target databases (MySQL, SQLite, PostgreSQL)."""
        import re
        cleaned = stmt.strip()
        url_lower = db_url.lower()
        scheme = url_lower.split("://")[0] if "://" in url_lower else url_lower

        if "postgres" in scheme:
            # Replace invalid uuid_v4() / uuidv4() function calls with native gen_random_uuid()
            cleaned = re.sub(
                r'\bDEFAULT\s+(?:uuid_v4|uuidv4)\(\)',
                'DEFAULT gen_random_uuid()',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r'\b(?:uuid_v4|uuidv4)\(\)',
                'gen_random_uuid()',
                cleaned,
                flags=re.IGNORECASE,
            )

        elif "mysql" in scheme or "mariadb" in scheme:
            # Strip PostgreSQL typecast operators e.g. ::jsonb, ::JSON, ::text
            cleaned = re.sub(r'::[a-zA-Z0-9_]+', '', cleaned, flags=re.IGNORECASE)
            # Convert PostgreSQL Array types e.g. TEXT[], VARCHAR(255)[], INT[] -> JSON
            cleaned = re.sub(r'\b(TEXT|VARCHAR(?:\(\d+\))?|INT|INTEGER|BIGINT|FLOAT|DOUBLE|BOOLEAN)\[\]', 'JSON', cleaned, flags=re.IGNORECASE)
            # Convert DOUBLE PRECISION -> DOUBLE
            cleaned = re.sub(r'\bDOUBLE\s+PRECISION\b', 'DOUBLE', cleaned, flags=re.IGNORECASE)
            # Convert MySQL invalid JSON/TEXT defaults e.g. DEFAULT '[]' -> DEFAULT ('[]')
            cleaned = re.sub(r"DEFAULT\s+'(\[\]|\{\})'", r"DEFAULT ('\1')", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(
                r'\bUUID\s+PRIMARY\s+KEY\s+DEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'VARCHAR(36) PRIMARY KEY',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r'\bDEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                '',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bUUID\b', 'VARCHAR(36)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bTIMESTAMPTZ\b', 'DATETIME', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(
                r'\bTIMESTAMP\s+WITH\s+TIME\s+ZONE\b',
                'DATETIME',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bJSONB\b', 'JSON', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bSERIAL\b', 'BIGINT AUTO_INCREMENT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBIGSERIAL\b', 'BIGINT AUTO_INCREMENT', cleaned, flags=re.IGNORECASE)

        elif "sqlite" in url_lower:
            cleaned = re.sub(
                r'\bUUID\s+PRIMARY\s+KEY\s+DEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'TEXT PRIMARY KEY',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r'\bDEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                '',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bUUID\b', 'TEXT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bTIMESTAMPTZ\b', 'TEXT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(
                r'\bTIMESTAMP\s+WITH\s+TIME\s+ZONE\b',
                'TEXT',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bJSONB\b', 'TEXT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bJSON\b', 'TEXT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bSERIAL\b', 'INTEGER PRIMARY KEY AUTOINCREMENT', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBIGSERIAL\b', 'INTEGER PRIMARY KEY AUTOINCREMENT', cleaned, flags=re.IGNORECASE)

        elif "mssql" in scheme or "sqlserver" in scheme:
            # Strip PostgreSQL typecast operators e.g. ::jsonb, ::JSON, ::text
            cleaned = re.sub(r'::[a-zA-Z0-9_]+', '', cleaned, flags=re.IGNORECASE)
            # Convert PostgreSQL Array types e.g. TEXT[], VARCHAR(255)[], INT[] -> NVARCHAR(MAX)
            cleaned = re.sub(r'\b(TEXT|VARCHAR(?:\(\d+\))?|INT|INTEGER|BIGINT|FLOAT|DOUBLE|BOOLEAN)\[\]', 'NVARCHAR(MAX)', cleaned, flags=re.IGNORECASE)
            # Convert DOUBLE PRECISION -> FLOAT(53)
            cleaned = re.sub(r'\bDOUBLE\s+PRECISION\b', 'FLOAT(53)', cleaned, flags=re.IGNORECASE)
            # UUID conversions to UNIQUEIDENTIFIER
            cleaned = re.sub(
                r'\bUUID\s+PRIMARY\s+KEY\s+DEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'UNIQUEIDENTIFIER PRIMARY KEY DEFAULT NEWID()',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r'\bDEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'DEFAULT NEWID()',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bUUID\b', 'UNIQUEIDENTIFIER', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bTIMESTAMPTZ\b', 'DATETIME2', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(
                r'\bTIMESTAMP\s+WITH\s+TIME\s+ZONE\b',
                'DATETIME2',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bJSONB\b', 'NVARCHAR(MAX)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bJSON\b', 'NVARCHAR(MAX)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bSERIAL\b', 'BIGINT IDENTITY(1,1)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBIGSERIAL\b', 'BIGINT IDENTITY(1,1)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBOOLEAN\b', 'BIT', cleaned, flags=re.IGNORECASE)

        elif "oracle" in scheme:
            # Strip PostgreSQL typecast operators e.g. ::jsonb, ::JSON, ::text
            cleaned = re.sub(r'::[a-zA-Z0-9_]+', '', cleaned, flags=re.IGNORECASE)
            # Convert PostgreSQL Array types e.g. TEXT[], VARCHAR(255)[], INT[] -> CLOB
            cleaned = re.sub(r'\b(TEXT|VARCHAR(?:\(\d+\))?|INT|INTEGER|BIGINT|FLOAT|DOUBLE|BOOLEAN)\[\]', 'CLOB', cleaned, flags=re.IGNORECASE)
            # UUID conversions
            cleaned = re.sub(
                r'\bUUID\s+PRIMARY\s+KEY\s+DEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'VARCHAR2(36) DEFAULT SYS_GUID() PRIMARY KEY',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r'\bDEFAULT\s+(?:gen_random_uuid|uuid_generate_v4|uuid_v4|uuidv4)\(\)',
                'DEFAULT SYS_GUID()',
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(r'\bUUID\b', 'VARCHAR2(36)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bTIMESTAMPTZ\b', 'TIMESTAMP WITH TIME ZONE', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bDATETIME2\b', 'TIMESTAMP', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bDATETIME\b', 'TIMESTAMP', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bJSONB\b', 'CLOB', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bJSON\b', 'CLOB', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bSERIAL\b', 'NUMBER(19) GENERATED BY DEFAULT ON NULL AS IDENTITY', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBIGSERIAL\b', 'NUMBER(19) GENERATED BY DEFAULT ON NULL AS IDENTITY', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBOOLEAN\b', 'NUMBER(1)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bBIT\b', 'NUMBER(1)', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\bTEXT\b', 'CLOB', cleaned, flags=re.IGNORECASE)
            # In Oracle, DEFAULT '' violates NOT NULL because '' is NULL. Replace DEFAULT '' with DEFAULT ' '
            cleaned = re.sub(r"DEFAULT\s+''", "DEFAULT ' '", cleaned, flags=re.IGNORECASE)

        return cleaned

    @staticmethod
    def execute_ddl_list(db_url: str, ddl_statements: List[str], stage_label: str = "Pre-Migration DDL"):
        if not ddl_statements:
            logger.info(f"No {stage_label} statements to execute.")
            return

        if db_url.startswith("mongodb://") or db_url.startswith("mongodb+srv://") or "mongo" in db_url.lower():
            logger.info(f"MongoDB target database detected — skipping SQL DDL execution for {stage_label}.")
            return

        DDLExecutor._ensure_database_exists(db_url)

        logger.info(f"Executing {len(ddl_statements)} {stage_label} statements...")
        engine = _get_engine(db_url)
        for stmt in ddl_statements:
            stmt_clean = stmt.strip()
            scheme = db_url.lower().split("://")[0] if "://" in db_url else db_url.lower()
            if ("mysql" in scheme or "mariadb" in scheme) and "create extension" in stmt_clean.lower():
                logger.warning(f"Skipping PostgreSQL-specific DDL statement on MySQL target: '{stmt_clean}'")
                continue

            if ("mssql" in scheme or "sqlserver" in scheme) and "create extension" in stmt_clean.lower():
                logger.warning(f"Skipping PostgreSQL-specific DDL statement on MSSQL target: '{stmt_clean}'")
                continue

            if ("oracle" in scheme or "oracledb" in scheme) and "create extension" in stmt_clean.lower():
                logger.warning(f"Skipping PostgreSQL-specific DDL statement on Oracle target: '{stmt_clean}'")
                continue

            if "sqlite" in scheme and "add constraint" in stmt_clean.lower():
                logger.warning(f"Skipping ALTER TABLE ADD CONSTRAINT statement on SQLite target: '{stmt_clean}'")
                continue

            stmt_sanitized = DDLExecutor._sanitize_ddl_statement(stmt_clean, db_url)

            # Pre-Migration DDL: Reset pre-existing target tables & FKs to guarantee exact blueprint schema alignment
            if stage_label == "Pre-Migration DDL" and stmt_clean.upper().startswith("CREATE TABLE"):
                import re
                match = re.search(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`]?([a-zA-Z0-9_]+)["`]?', stmt_clean, re.IGNORECASE)
                if match:
                    tbl = match.group(1)
                    try:
                        with engine.begin() as conn:
                            if "postgres" in db_url.lower():
                                conn.execute(text(f'DROP TABLE IF EXISTS "{tbl}" CASCADE;'))
                            elif "mysql" in db_url.lower():
                                conn.execute(text(f'SET FOREIGN_KEY_CHECKS=0;'))
                                conn.execute(text(f'DROP TABLE IF EXISTS `{tbl}`;'))
                                conn.execute(text(f'SET FOREIGN_KEY_CHECKS=1;'))
                            elif "mssql" in db_url.lower() or "sqlserver" in db_url.lower():
                                conn.execute(text(f"IF OBJECT_ID('[{tbl}]', 'U') IS NOT NULL DROP TABLE [{tbl}];"))
                            elif "oracle" in db_url.lower():
                                conn.execute(text(f'DROP TABLE "{tbl}" CASCADE CONSTRAINTS PURGE'))
                            else:
                                conn.execute(text(f'DROP TABLE IF EXISTS "{tbl}";'))
                        logger.info(f"Pre-migration DDL: Reset pre-existing target table '{tbl}' for clean schema alignment.")
                    except Exception as drop_exc:
                        logger.warning(f"Notice while clearing pre-existing target table '{tbl}': {drop_exc}")

            try:
                with engine.begin() as conn:
                    conn.execute(text(stmt_sanitized))
                logger.info(f"Successfully executed DDL: {stmt_sanitized[:80]}...")
            except Exception as exc:
                exc_str = str(exc).lower()

                # Auto-healing for undefined uuid_v4() function on PostgreSQL / MySQL / SQLite
                if "uuid_v4" in exc_str or "uuidv4" in exc_str:
                    logger.info(f"Attempting DDL auto-healing for uuid_v4 in statement: '{stmt_sanitized[:80]}...'")
                    try:
                        import re
                        healed_stmt = re.sub(
                            r'\bDEFAULT\s+(?:uuid_v4|uuidv4)\(\)',
                            'DEFAULT gen_random_uuid()',
                            stmt_sanitized,
                            flags=re.IGNORECASE,
                        )
                        healed_stmt = re.sub(
                            r'\b(?:uuid_v4|uuidv4)\(\)',
                            'gen_random_uuid()',
                            healed_stmt,
                            flags=re.IGNORECASE,
                        )
                        with engine.begin() as conn:
                            conn.execute(text(healed_stmt))
                        logger.info(f"Successfully auto-healed and executed DDL: {healed_stmt[:80]}...")
                        continue
                    except Exception as retry_exc:
                        logger.warning(f"DDL auto-healing retry failed: {retry_exc}")
                        exc = retry_exc
                        exc_str = str(exc).lower()

                # Auto-healing for missing unique constraint on foreign key target column (PostgreSQL / MySQL)
                # Example: (psycopg2.errors.InvalidForeignKey) there is no unique constraint matching given keys for referenced table "leads"
                if "no unique constraint matching given keys" in exc_str or "invalidforeignkey" in exc_str:
                    logger.info(f"Attempting DDL auto-healing for missing UNIQUE constraint on referenced table in statement: '{stmt_sanitized[:80]}...'")
                    try:
                        import re
                        ref_match = re.search(
                            r'REFERENCES\s+["`]?([a-zA-Z0-9_]+)["`]?\s*\(\s*["`]?([a-zA-Z0-9_]+)["`]?\s*\)',
                            stmt_sanitized,
                            flags=re.IGNORECASE,
                        )
                        if ref_match:
                            ref_table = ref_match.group(1)
                            ref_col = ref_match.group(2)
                            create_idx_stmt = f'CREATE UNIQUE INDEX IF NOT EXISTS "uq_{ref_table}_{ref_col}" ON "{ref_table}" ("{ref_col}");'
                            with engine.begin() as conn:
                                conn.execute(text(create_idx_stmt))
                            logger.info(f"Successfully auto-created missing unique index: {create_idx_stmt}")

                            # Retry the foreign key constraint
                            with engine.begin() as conn:
                                conn.execute(text(stmt_sanitized))
                            logger.info(f"Successfully auto-healed and executed foreign key constraint: {stmt_sanitized[:80]}...")
                            continue
                    except Exception as retry_exc:
                        logger.warning(f"DDL unique index auto-healing retry failed: {retry_exc}")
                        exc = retry_exc
                        exc_str = str(exc).lower()

                # Benign warning keywords (MUST NOT contain 'if not exists', which would match the SQL text!)
                benign_keywords = [
                    "already exists",
                    "duplicate table",
                    "duplicate column",
                    "duplicate key name",
                    "duplicate key",
                    "1061",
                    "multiple primary keys",
                    "foreignkeyviolation",
                    "foreign key constraint",
                    "violates foreign key constraint",
                    "referential integrity constraint violation",
                    "cannot add or update a child row",
                    "no unique constraint matching given keys",
                    "invalidforeignkey",
                ]
                if any(kw in exc_str for kw in benign_keywords):
                    logger.warning(f"{stage_label} notice/warning for statement '{stmt_clean}': {exc}")
                elif "post-migration" in stage_label.lower():
                    # Post-migration DDL contains secondary optimizations (indexes, FKs) after 100% of data has already transferred.
                    # Never fail the overall ETL job if a post-migration constraint fails due to data divergence.
                    logger.warning(f"{stage_label} non-fatal constraint warning for statement '{stmt_clean}': {exc}")
                else:
                    logger.error(f"{stage_label} error for statement '{stmt_clean}': {exc}")
                    raise RuntimeError(f"{stage_label} failed for statement '{stmt_clean}': {exc}")

    @staticmethod
    def resync_all_sequences(db_url: str, engine_type: str, table_mappings: List[dict]) -> None:
        """
        Resynchronizes database auto-increment identity counters and sequences
        to MAX(id) after bulk data migration has completed.
        Supported on PostgreSQL, MSSQL, Oracle, and MySQL.
        """
        if not db_url or not table_mappings:
            return

        engine_type_clean = (engine_type or "").lower().strip()
        engine = _get_engine(db_url)

        for tm in table_mappings:
            target_table = tm.get("target_table_name")
            if not target_table:
                continue

            try:
                if "postgres" in engine_type_clean or "postgres" in db_url.lower():
                    with engine.begin() as conn:
                        t_clean = target_table.replace('"', '').replace("'", "")
                        seq_query = text("""
                            SELECT column_name, pg_get_serial_sequence(:t, column_name) AS seq_name
                            FROM information_schema.columns
                            WHERE table_name = :t_clean
                              AND pg_get_serial_sequence(:t, column_name) IS NOT NULL;
                        """)
                        rows = conn.execute(seq_query, {"t": f'"{t_clean}"', "t_clean": t_clean}).fetchall()
                        for col_name, seq_name in rows:
                            if seq_name:
                                q_col = _quote_identifier(col_name, "postgres")
                                q_tbl = _quote_identifier(t_clean, "postgres")
                                resync_sql = text(f"""
                                    SELECT setval('{seq_name}', COALESCE((SELECT MAX({q_col}) FROM {q_tbl}), 1));
                                """)
                                conn.execute(resync_sql)
                                logger.info(f"[Sequence Resync] Resynchronized PostgreSQL sequence '{seq_name}' for '{target_table}.{col_name}'.")

                elif "mssql" in engine_type_clean or "sqlserver" in engine_type_clean or "mssql" in db_url.lower():
                    with engine.begin() as conn:
                        t_clean = target_table.replace("[", "").replace("]", "")
                        parts = t_clean.split(".")
                        tbl_only = parts[-1]
                        schema_only = parts[0] if len(parts) > 1 else "dbo"
                        chk_sql = text("SELECT OBJECTPROPERTY(OBJECT_ID(:t), 'TableHasIdentity')")
                        has_id = bool(conn.execute(chk_sql, {"t": f"[{schema_only}].[{tbl_only}]"}).scalar() == 1)
                        if has_id:
                            q_tbl = f"[{schema_only}].[{tbl_only}]"
                            id_col_res = conn.execute(text("""
                                SELECT c.name FROM sys.columns c
                                JOIN sys.tables t ON t.object_id = c.object_id
                                JOIN sys.schemas s ON s.schema_id = t.schema_id
                                WHERE t.name = :t AND s.name = :s AND c.is_identity = 1
                            """), {"t": tbl_only, "s": schema_only}).scalar()
                            if id_col_res:
                                max_id = conn.execute(text(f"SELECT COALESCE(MAX([{id_col_res}]), 0) FROM {q_tbl}")).scalar() or 0
                                if max_id > 0:
                                    conn.execute(text(f"DBCC CHECKIDENT('{q_tbl}', RESEED, {max_id});"))
                                    logger.info(f"[Sequence Resync] Resynchronized MSSQL identity on '{q_tbl}' to {max_id}.")

                elif "oracle" in engine_type_clean or "oracle" in db_url.lower():
                    with engine.begin() as conn:
                        t_clean = target_table.replace('"', '').replace("'", "")
                        id_col_res = conn.execute(text("""
                            SELECT column_name FROM all_tab_cols
                            WHERE owner = USER AND table_name = :t AND identity_column = 'YES'
                        """), {"t": t_clean.upper() if t_clean.islower() else t_clean}).fetchall()
                        for row in id_col_res:
                            id_col = row[0]
                            max_val = conn.execute(text(f'SELECT COALESCE(MAX("{id_col}"), 0) FROM "{t_clean}"')).scalar() or 0
                            restart_val = max_val + 1
                            conn.execute(text(f'ALTER TABLE "{t_clean}" MODIFY ("{id_col}" RESTART START WITH {restart_val})'))
                            logger.info(f"[Sequence Resync] Resynchronized Oracle identity on {t_clean}.{id_col} to restart with {restart_val}.")

                elif "mysql" in engine_type_clean or "mariadb" in engine_type_clean or "mysql" in db_url.lower():
                    with engine.begin() as conn:
                        t_clean = target_table.replace('`', '').replace("'", "")
                        max_val = conn.execute(text(f"SELECT COALESCE(MAX(`id`), 0) FROM `{t_clean}`")).scalar() or 0
                        if max_val > 0:
                            conn.execute(text(f"ALTER TABLE `{t_clean}` AUTO_INCREMENT = {max_val + 1}"))
                            logger.info(f"[Sequence Resync] Resynchronized MySQL AUTO_INCREMENT on '`{t_clean}`' to {max_val + 1}.")

            except Exception as resync_exc:
                logger.warning(f"[Sequence Resync] Notice while resynchronizing sequences for table '{target_table}': {resync_exc}")

    @staticmethod
    def validate_target_schema_compatibility(
        db_url: str, engine_type: str, table_mappings: List[dict]
    ) -> List[str]:
        """
        Non-destructive preflight check for Dry Run and migration startup.
        Inspects existing target database tables to identify unmapped NOT NULL columns
        without default values that would cause real insertions to fail in Append mode.
        Returns a list of warning messages.
        """
        warnings: List[str] = []
        if not db_url:
            return warnings

        clean_type = (engine_type or "postgresql").lower().strip()
        if "mongo" in clean_type or "sqlite" in clean_type:
            return warnings

        try:
            engine = _get_engine(db_url)
            with engine.connect() as conn:
                for table_spec in table_mappings:
                    target_table = table_spec.get("target_table_name")
                    column_mappings = table_spec.get("column_mappings", [])
                    mapped_cols = {
                        cm.get("target_column_name")
                        for cm in column_mappings
                        if cm.get("target_column_name")
                    }

                    if "postgres" in clean_type:
                        stmt = text(
                            "SELECT column_name, data_type, is_nullable, column_default "
                            "FROM information_schema.columns "
                            "WHERE table_name = :tbl AND table_schema = 'public'"
                        )
                    elif "mysql" in clean_type:
                        stmt = text(
                            "SELECT column_name, data_type, is_nullable, column_default "
                            "FROM information_schema.columns "
                            "WHERE table_name = :tbl AND table_schema = DATABASE()"
                        )
                    else:
                        continue

                    res = conn.execute(stmt, {"tbl": target_table})
                    db_cols = res.fetchall()
                    if db_cols:
                        for row in db_cols:
                            col_name = row[0]
                            is_null = str(row[2]).upper()
                            col_def = row[3]
                            if is_null == "NO" and col_def is None and col_name not in mapped_cols:
                                warn = (
                                    f"Target table '{target_table}' already exists with required column '{col_name}' "
                                    f"(NOT NULL, no default) which is NOT in your migration plan! "
                                    f"Append mode will fail unless you Clean Wipe, map this column, or run: "
                                    f"ALTER TABLE \"{target_table}\" ALTER COLUMN \"{col_name}\" DROP NOT NULL;"
                                )
                                warnings.append(warn)
                                logger.warning(f"[PREFLIGHT SCHEMA ALERT] {warn}")
        except Exception as exc:
            logger.warning(f"Notice during target schema preflight validation: {exc}")

        return warnings



