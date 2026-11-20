"""Object storage: a local folder (default) or any S3-compatible bucket (AWS S3, Cloudflare R2, Backblaze B2).

Layout (keys):
  attachments/YYYY/MM/<random>.bin    photos & recordings (Fernet-encrypted before upload)
  incidents/YYYY/<reference>.json     one record per incident (SOS records include who was alerted / replied)
  gps/YYYY/MM/DD/HH/user-<id>-<ts>.jsonl   raw GPS pings — deleted after GPS_RETENTION_DAYS (S3 lifecycle rule)
  logs/audit/YYYY/MM/DD.jsonl          daily audit-log archive

Switching provider is configuration only: STORAGE_BACKEND=s3 plus S3_BUCKET / S3_ENDPOINT_URL / keys.
"""
from __future__ import annotations

import logging
import os
import time
from functools import lru_cache
from pathlib import Path

from ..config import get_settings

log = logging.getLogger("transitguard.storage")
settings = get_settings()


class StorageError(Exception):
    pass


class LocalStore:
    kind = "local"

    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root not in p.parents and p != self.root:
            raise StorageError("invalid key")
        return p

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)

    def get(self, key: str) -> bytes:
        p = self._path(key)
        if not p.exists():
            raise StorageError("not found")
        return p.read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def delete(self, key: str) -> None:
        p = self._path(key)
        if p.exists():
            p.unlink()

    def purge_older_than(self, prefix: str, days: int) -> int:
        """Local equivalent of an S3 lifecycle expiry rule."""
        base = self._path(prefix)
        if not base.exists():
            return 0
        cutoff = time.time() - days * 86400
        n = 0
        for f in base.rglob("*"):
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
        return n

    def describe(self) -> str:
        return f"local folder {self.root}"


class S3Store:
    kind = "s3"

    def __init__(self):
        import boto3
        from botocore.config import Config
        if not settings.s3_bucket:
            raise StorageError("S3_BUCKET is not set")
        kw = {"region_name": settings.s3_region, "config": Config(retries={"max_attempts": 3, "mode": "standard"},
                                                                     signature_version="s3v4")}
        if settings.s3_endpoint_url:
            kw["endpoint_url"] = settings.s3_endpoint_url
        if settings.aws_access_key_id:
            kw["aws_access_key_id"] = settings.aws_access_key_id
            kw["aws_secret_access_key"] = settings.aws_secret_access_key
        self.client = boto3.client("s3", **kw)
        self.bucket = settings.s3_bucket
        self.prefix = settings.s3_prefix or ""

    def _k(self, key: str) -> str:
        return self.prefix + key

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        extra = {} if settings.s3_endpoint_url else {"ServerSideEncryption": "AES256"}
        self.client.put_object(Bucket=self.bucket, Key=self._k(key), Body=data, ContentType=content_type, **extra)

    def get(self, key: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._k(key))["Body"].read()
        except self.client.exceptions.NoSuchKey as exc:
            raise StorageError("not found") from exc

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except Exception:
            return False

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._k(key))

    def purge_older_than(self, prefix: str, days: int) -> int:
        return 0  # handled by the bucket lifecycle rule (see python -m app.tools.s3_setup)

    def describe(self) -> str:
        where = settings.s3_endpoint_url or f"AWS {settings.s3_region}"
        return f"s3://{self.bucket}/{self.prefix} ({where})"


@lru_cache
def get_store():
    if settings.storage_backend.lower() == "s3":
        return S3Store()
    return LocalStore(settings.upload_dir)


def health_check() -> dict:
    """Write, read back and delete a small test object."""
    try:
        store = get_store()
        key = f"healthcheck/{int(time.time())}.txt"
        store.put(key, b"ok", "text/plain")
        ok = store.get(key) == b"ok"
        store.delete(key)
        return {"ok": ok, "backend": store.kind, "where": store.describe()}
    except Exception as exc:
        return {"ok": False, "backend": settings.storage_backend, "error": f"{type(exc).__name__}: {exc}"[:300]}
