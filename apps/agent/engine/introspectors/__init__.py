"""
Metadata Introspectors package.
Exposes BaseMetadataIntrospector, MetadataIntrospectorRegistry, and registers default dialect introspectors.
"""

from engine.introspectors.base import BaseMetadataIntrospector, MetadataIntrospectorRegistry
from engine.introspectors.mongo_introspector import MongoMetadataIntrospector
from engine.introspectors.sql_introspector import (
    GenericSQLMetadataIntrospector,
    MSSQLMetadataIntrospector,
    MySQLMetadataIntrospector,
    OracleMetadataIntrospector,
    PostgresMetadataIntrospector,
    SQLiteMetadataIntrospector,
    SQLMetadataIntrospector,
)

# Register dialect introspectors in prioritized order
MetadataIntrospectorRegistry.register(MongoMetadataIntrospector)
MetadataIntrospectorRegistry.register(PostgresMetadataIntrospector)
MetadataIntrospectorRegistry.register(MSSQLMetadataIntrospector)
MetadataIntrospectorRegistry.register(OracleMetadataIntrospector)
MetadataIntrospectorRegistry.register(MySQLMetadataIntrospector)
MetadataIntrospectorRegistry.register(SQLiteMetadataIntrospector)
MetadataIntrospectorRegistry.register(GenericSQLMetadataIntrospector)

__all__ = [
    "BaseMetadataIntrospector",
    "MetadataIntrospectorRegistry",
    "MongoMetadataIntrospector",
    "SQLMetadataIntrospector",
    "PostgresMetadataIntrospector",
    "MSSQLMetadataIntrospector",
    "OracleMetadataIntrospector",
    "MySQLMetadataIntrospector",
    "SQLiteMetadataIntrospector",
    "GenericSQLMetadataIntrospector",
]
