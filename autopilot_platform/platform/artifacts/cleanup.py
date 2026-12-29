"""Retry disk cleanup after the resource row and its permissions are removed."""
from __future__ import annotations

import logging
from typing import NamedTuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..core.models import AppBuildRow, ArtifactRow, StorageDeletionRow
from .app_build_storage import LocalAppBuildStore, get_app_build_store
from .storage import LocalArtifactStore, get_artifact_store

log = logging.getLogger(__name__)


class StorageFile(NamedTuple):
    kind: str
    resource_id: str
    stored_path: str


def queue_storage_deletion(db: Session, row: ArtifactRow | AppBuildRow) -> StorageFile:
    item = StorageDeletionRow(
        kind="artifact" if isinstance(row, ArtifactRow) else "app_build",
        resource_id=row.id,
        stored_path=row.stored_path or "",
    )
    db.add(item)
    db.delete(row)
    return StorageFile(item.kind, item.resource_id, item.stored_path)


def finish_storage_deletion(db: Session, item: StorageFile) -> bool:
    kind, resource_id, uri = item.kind, item.resource_id, item.stored_path
    try:
        if kind == "artifact":
            store = get_artifact_store() if uri.startswith("s3://") else LocalArtifactStore()
        else:
            store = get_app_build_store() if uri.startswith("s3://") else LocalAppBuildStore()
        if uri.startswith("s3://") and isinstance(store, (LocalArtifactStore, LocalAppBuildStore)):
            raise RuntimeError("S3 storage is unavailable")
        store.delete(resource_id, uri)
    except Exception:
        # Keep the durable record, including on a storage-provider-specific I/O error.
        log.warning("File cleanup pending for %s %s", kind, resource_id, exc_info=True)
        return False
    db.execute(delete(StorageDeletionRow).where(
        StorageDeletionRow.kind == kind, StorageDeletionRow.resource_id == resource_id
    ))
    db.commit()
    return True


def retry_storage_deletions(db: Session, kind: str | None = None) -> None:
    query = select(StorageDeletionRow.kind, StorageDeletionRow.resource_id, StorageDeletionRow.stored_path)
    if kind:
        query = query.where(StorageDeletionRow.kind == kind)
    for resource_kind, resource_id, uri in db.execute(query).all():
        finish_storage_deletion(db, StorageFile(resource_kind, resource_id, uri))
