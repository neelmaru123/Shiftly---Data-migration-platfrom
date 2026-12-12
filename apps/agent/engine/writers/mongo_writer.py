"""
MongoDB Target Writer module supporting bulk document insertions and duplicate key handling.
"""

import logging
from typing import Any, Dict, List, Tuple
from .base import BaseTargetWriter, TargetWriterRegistry
from .sanitizer import sanitize_rows_for_target

logger = logging.getLogger("docker-agent-execution")


@TargetWriterRegistry.register(["mongodb", "mongo"])
class MongoTargetWriter(BaseTargetWriter):
    """Bulk-inserts transformed documents into MongoDB collections."""

    def write_rows(
        self,
        db_url: str,
        engine_type: str,
        table_name: str,
        rows: List[Dict[str, Any]],
        abort_threshold_percent: float = 0.50,
    ) -> Tuple[int, int, int]:
        rows = sanitize_rows_for_target(rows, engine_type)
        if not rows:
            return 0, 0, 0

        try:
            import importlib
            pymongo = importlib.import_module("pymongo")

            try:
                client = pymongo.MongoClient(db_url)
                client.admin.command("ping")
            except pymongo.errors.OperationFailure:
                # Fallback to unauthenticated MongoDB connection if host server has auth disabled
                clean_url = db_url.split("@")[-1] if "@" in db_url else db_url
                if not clean_url.startswith("mongodb://") and not clean_url.startswith("mongodb+srv://"):
                    clean_url = f"mongodb://{clean_url}"
                clean_url = clean_url.split("?")[0]
                client = pymongo.MongoClient(clean_url)

            db_name = db_url.rsplit("/", 1)[-1].split("?")[0] or "target_db"
            db = client[db_name]
            coll = db[table_name]

            res = coll.insert_many(rows, ordered=False)
            successful_rows = len(res.inserted_ids)
            logger.info(f"Bulk-inserted {successful_rows} documents into MongoDB collection '{table_name}'.")
            return successful_rows, 0, 0

        except Exception as exc:
            is_bulk_err = False
            try:
                import importlib
                pymongo = importlib.import_module("pymongo")
                if isinstance(exc, pymongo.errors.BulkWriteError):
                    is_bulk_err = True
            except Exception:
                pass

            if is_bulk_err or (hasattr(exc, "details") and isinstance(getattr(exc, "details"), dict)):
                details = getattr(exc, "details", {})
                write_errors = details.get("writeErrors", [])
                duplicate_skips = sum(1 for err in write_errors if err.get("code") == 11000)
                failed_rows = len(write_errors) - duplicate_skips
                n_inserted = details.get("nInserted", 0)
                successful_rows = max(0, n_inserted)
                skipped_rows = duplicate_skips
                logger.warning(
                    f"MongoDB partial bulk insert notice for collection '{table_name}': "
                    f"{successful_rows} successful, {failed_rows} failed, {skipped_rows} skipped (duplicate keys)."
                )
                return successful_rows, failed_rows, skipped_rows

            logger.error(f"MongoDB bulk insert error for collection '{table_name}': {exc}")
            return 0, len(rows), 0
