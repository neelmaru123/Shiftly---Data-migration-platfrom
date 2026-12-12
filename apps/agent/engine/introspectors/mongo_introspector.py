"""
MongoDB Metadata Introspector.
Samples collections and documents to derive schema AST representations for document stores.
"""

import logging
import re
from typing import Any, Dict, List, Optional

from engine.introspectors.base import BaseMetadataIntrospector

logger = logging.getLogger("docker-agent-metadata")


class MongoMetadataIntrospector(BaseMetadataIntrospector):
    """Introspector for MongoDB databases via document sampling."""

    @classmethod
    def can_handle(cls, scheme: str, url: str) -> bool:
        return "mongo" in scheme.lower() or url.strip().startswith("mongodb")

    def introspect(
        self,
        identifier: str,
        sync_url: str,
        db_name: str = "test",
        scheme: str = "mongodb",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Executes MongoDB document sampling introspection.
        Samples up to 1,000 documents per collection to discover all unique field paths up to Depth = 3,
        occurrence frequencies, coverage %, and BSON types.
        """
        try:
            import pymongo

            try:
                client = pymongo.MongoClient(sync_url, serverSelectionTimeoutMS=3000)
                extracted_db_name = sync_url.rsplit("/", 1)[-1].split("?")[0] or db_name or "test"
                db = client[extracted_db_name]
                collections = db.list_collection_names()
            except Exception as auth_err:
                if "Authentication" in str(auth_err) or "auth" in str(auth_err).lower():
                    clean_url = re.sub(r"mongodb://[^@]+@", "mongodb://", sync_url).split("?")[0]
                    logger.info(f"MongoDB auth failed, retrying introspection without credentials ({clean_url})...")
                    client = pymongo.MongoClient(clean_url, serverSelectionTimeoutMS=3000)
                    extracted_db_name = clean_url.rsplit("/", 1)[-1] or db_name or "test"
                    db = client[extracted_db_name]
                    collections = db.list_collection_names()
                else:
                    raise auth_err

            tables_payload: List[Dict[str, Any]] = []
            total_cols_count = 0
            total_rows_count = 0

            for coll_name in collections:
                if coll_name.startswith("system."):
                    continue

                coll = db[coll_name]
                est_count = coll.estimated_document_count()
                total_rows_count += est_count

                # Sample up to 1,000 documents
                sample_docs = list(coll.find().limit(1000))
                sample_size = len(sample_docs)

                if sample_size == 0:
                    tables_payload.append({
                        "schema_name": "public",
                        "table_name": coll_name,
                        "table_type": "collection",
                        "row_count": est_count,
                        "size_bytes": 0,
                        "columns": [],
                        "constraints": [],
                    })
                    continue

                # Discover key paths up to depth 3
                key_stats: Dict[str, Dict[str, Any]] = {}

                def extract_paths(obj: Any, prefix: str = "", depth: int = 1) -> None:
                    if depth > 3:
                        return
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            path = f"{prefix}.{k}" if prefix else k
                            if path not in key_stats:
                                key_stats[path] = {
                                    "count": 0,
                                    "types": set(),
                                    "type_counts": {},
                                    "is_nested": isinstance(v, (dict, list)),
                                }
                            key_stats[path]["count"] += 1
                            v_type = type(v).__name__ if v is not None else "null"
                            key_stats[path]["types"].add(v_type)
                            key_stats[path]["type_counts"][v_type] = (
                                key_stats[path]["type_counts"].get(v_type, 0) + 1
                            )

                            if isinstance(v, dict):
                                extract_paths(v, path, depth + 1)
                            elif isinstance(v, list) and v and isinstance(v[0], dict):
                                extract_paths(v[0], path, depth + 1)

                for doc in sample_docs:
                    extract_paths(doc)

                cols_payload: List[Dict[str, Any]] = []
                for ord_idx, (path, stats) in enumerate(key_stats.items(), start=1):
                    coverage_pct = round((stats["count"] / sample_size) * 100.0, 1)
                    types_list = sorted(list(stats["types"]))
                    type_counts = stats.get("type_counts", {})
                    majority_type = (
                        max(type_counts.items(), key=lambda item: item[1])[0]
                        if type_counts
                        else "varchar"
                    )
                    types_str = ", ".join(types_list)
                    is_pk = (path == "_id")

                    cols_payload.append({
                        "column_name": path,
                        "ordinal_position": ord_idx,
                        "data_type": "jsonb" if stats["is_nested"] else majority_type,
                        "native_data_type": f"bson({types_str}) [coverage: {coverage_pct}%]",
                        "nullable": coverage_pct < 100.0,
                        "is_primary_key": is_pk,
                        "is_unique": is_pk,
                        "default_value": None,
                        "max_length": None,
                        "numeric_precision": None,
                        "numeric_scale": None,
                    })

                total_cols_count += len(cols_payload)
                tables_payload.append({
                    "schema_name": "public",
                    "table_name": coll_name,
                    "table_type": "collection",
                    "row_count": est_count,
                    "size_bytes": 0,
                    "columns": cols_payload,
                    "constraints": (
                        [{"constraint_name": f"pk_{coll_name}", "constraint_type": "primary key"}]
                        if "_id" in key_stats
                        else []
                    ),
                })

            client.close()
            return {
                "identifier": identifier,
                "database_name": extracted_db_name,
                "database_version": "MongoDB Document Store",
                "total_tables": len(tables_payload),
                "total_columns": total_cols_count,
                "total_rows": total_rows_count,
                "tables": tables_payload,
                "relationships": [],
            }
        except Exception as exc:
            err_msg = str(exc)
            logger.error(f"Error during MongoDB metadata introspection for '{identifier}': {err_msg}")
            return {
                "__introspection_error__": True,
                "identifier": identifier,
                "error_message": err_msg,
            }
