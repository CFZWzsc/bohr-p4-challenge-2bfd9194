"""Clean-room archival ingestion, lineage DAG, and contract verification engine."""
from __future__ import annotations

__all__ = [
    "ARCHIVE_ENGINE_TAG",
    "scanner_codec",
    "lineage_resolver",
    "archive_materializer",
    "contract_finalizer",
]

ARCHIVE_ENGINE_TAG = "ziliao-archiver/2.1.0"
