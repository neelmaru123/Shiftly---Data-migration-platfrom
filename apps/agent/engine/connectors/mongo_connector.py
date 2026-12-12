"""
MongoDB Source Connector with _id Keyset Pagination and BSON Document Sanitization.
"""

from decimal import Decimal
import json
import logging
from typing import Any, Optional, Tuple
from bson import ObjectId, Decimal128
import polars as pl
import pymongo

from .base import BaseSourceConnector, SourceConnectorRegistry, SourceReadError

logger = logging.getLogger("docker-agent-execution")


@SourceConnectorRegistry.register(["mongodb", "mongo"])
class MongoSourceConnector(BaseSourceConnector):
    """Chunked streaming reader for MongoDB collections supporting _id keyset pagination."""

    def read_chunk(
        self,
        db_url: str,
        engine_type: str,
        table_or_file_name: str,
        offset: int = 0,
        chunk_size: int = 50000,
        pk_col: Optional[str] = None,
        last_pk_val: Optional[Any] = None,
    ) -> Tuple[pl.DataFrame, bool, Optional[Any]]:
        try:
            def _mongo_client(raw_url: str):
                try:
                    c = pymongo.MongoClient(raw_url, serverSelectionTimeoutMS=5000)
                    c.admin.command("ping")
                    return c
                except Exception:
                    clean = raw_url.split("@")[-1] if "@" in raw_url else raw_url
                    if not clean.startswith("mongodb://") and not clean.startswith("mongodb+srv://"):
                        clean = f"mongodb://{clean}"
                    clean = clean.split("?")[0]
                    logger.info(
                        f"[SourceFactory] MongoDB auth failed for '{table_or_file_name}', "
                        f"retrying without credentials."
                    )
                    return pymongo.MongoClient(clean, serverSelectionTimeoutMS=5000)

            client = _mongo_client(db_url)
            db_name = db_url.rsplit("/", 1)[-1].split("?")[0] or "test"
            db = client[db_name]

            query = {}
            if last_pk_val is not None and str(last_pk_val).strip() != "":
                try:
                    query_id = ObjectId(str(last_pk_val))
                except Exception:
                    query_id = str(last_pk_val)
                query = {"_id": {"$gt": query_id}}

            cursor = db[table_or_file_name].find(query).sort("_id", 1).limit(chunk_size)
            docs = list(cursor)
            client.close()

            if not docs:
                return pl.DataFrame(), False, last_pk_val

            def _sanitize_doc(d: dict) -> dict:
                cleaned = {}
                for k, v in d.items():
                    if k == "_id":
                        cleaned["_id"] = str(v)
                    elif isinstance(v, Decimal128):
                        try:
                            cleaned[k] = float(v.to_decimal())
                        except Exception:
                            cleaned[k] = str(v)
                    elif isinstance(v, Decimal):
                        cleaned[k] = float(v)
                    elif isinstance(v, ObjectId):
                        cleaned[k] = str(v)
                    elif isinstance(v, (bytes, bytearray)):
                        try:
                            cleaned[k] = v.decode("utf-8")
                        except Exception:
                            cleaned[k] = str(v)
                    elif isinstance(v, (dict, list)):
                        cleaned[k] = json.dumps(v, default=str)
                    else:
                        cleaned[k] = v
                return cleaned

            next_pk = str(docs[-1]["_id"]) if (docs and "_id" in docs[-1]) else last_pk_val
            cleaned_docs = [_sanitize_doc(d) for d in docs]
            try:
                df = pl.DataFrame(cleaned_docs, strict=False)
            except TypeError:
                df = pl.DataFrame(cleaned_docs)
            has_more = len(df) == chunk_size
            return df, has_more, next_pk
        except Exception as exc:
            logger.error(f"Error reading MongoDB collection '{table_or_file_name}': {exc}")
            raise SourceReadError(f"Failed reading MongoDB collection '{table_or_file_name}': {exc}") from exc
