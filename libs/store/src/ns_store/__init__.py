"""Artefact store shared by network-sims services: local directory or S3-compatible bucket, plus a local cache.

Keys are relative paths (``canonical/<dataset>/<tile>.tif``, ``views/<hex>.asc``).
Objects are immutable: written once under a key that names their content.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Protocol


class Store(Protocol):
    def exists(self, key: str) -> bool: ...
    def local_path(self, key: str) -> Path: ...  # path of a local copy (downloads if needed)
    def put(self, key: str, src: Path) -> None: ...
    def uri(self, key: str) -> str: ...
    def key_for_uri(self, uri: str) -> str | None: ...  # inverse of uri(); None if not in this store


class LocalStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def local_path(self, key: str) -> Path:
        p = self.root / key
        if not p.is_file():
            raise FileNotFoundError(key)
        return p

    def put(self, key: str, src: Path) -> None:
        dst = self.root / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        # write to temp name then rename: readers never see a partial object
        fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=".tmp-")
        os.close(fd)
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)

    def uri(self, key: str) -> str:
        return (self.root / key).resolve().as_uri()

    def key_for_uri(self, uri: str) -> str | None:
        prefix = self.root.resolve().as_uri() + "/"
        return uri[len(prefix):] if uri.startswith(prefix) else None


class S3Store:
    """S3-compatible store (MinIO, DigitalOcean Spaces) with a local read cache."""

    def __init__(self, bucket: str, cache_dir: str | Path, endpoint_url: str | None = None, prefix: str = ""):
        import boto3

        self.s3 = boto3.client("s3", endpoint_url=endpoint_url)
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.cache = LocalStore(cache_dir)

    def _k(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def exists(self, key: str) -> bool:
        if self.cache.exists(key):
            return True
        from botocore.exceptions import ClientError

        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def local_path(self, key: str) -> Path:
        if not self.cache.exists(key):
            with tempfile.NamedTemporaryFile(delete=False) as f:
                self.s3.download_fileobj(self.bucket, self._k(key), f)
                tmp = Path(f.name)
            try:
                self.cache.put(key, tmp)
            finally:
                tmp.unlink(missing_ok=True)
        return self.cache.local_path(key)

    def put(self, key: str, src: Path) -> None:
        self.s3.upload_file(str(src), self.bucket, self._k(key))
        self.cache.put(key, src)

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{self._k(key)}"

    def key_for_uri(self, uri: str) -> str | None:
        prefix = f"s3://{self.bucket}/" + (f"{self.prefix}/" if self.prefix else "")
        return uri[len(prefix):] if uri.startswith(prefix) else None


def store_from_spec(spec: str, cache_dir: str | Path = "/var/cache/network-sims/store") -> Store:
    """``local:/path`` or ``s3://bucket/prefix`` (S3_ENDPOINT_URL and AWS_* credentials from the environment)."""
    if spec.startswith("local:"):
        return LocalStore(spec[len("local:"):])
    if spec.startswith("s3://"):
        bucket, _, prefix = spec[len("s3://"):].partition("/")
        return S3Store(bucket, cache_dir=cache_dir, endpoint_url=os.environ.get("S3_ENDPOINT_URL"), prefix=prefix)
    raise ValueError(f"unknown store spec {spec!r}")


def store_from_env(var: str = "GEODATA_STORE", default: str = "local:/data/store",
                   cache_var: str = "GEODATA_CACHE") -> Store:
    return store_from_spec(
        os.environ.get(var, default),
        cache_dir=os.environ.get(cache_var, "/var/cache/network-sims/store"),
    )
