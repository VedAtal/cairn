from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Protocol


class Blobs(Protocol):
    async def put(self, sha: str, data: bytes) -> None: ...
    async def get(self, sha: str) -> bytes | None: ...
    async def delete(self, sha: str) -> None: ...
    def path(self, sha: str) -> Path | None: ...  # a file on this machine an agent can open


class FolderBlobs:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, sha: str) -> Path:
        return self.root / sha[:2] / sha

    async def put(self, sha: str, data: bytes) -> None:
        target = self.path(sha)
        if not target.exists():  # named by its hash, so an existing file already holds these bytes
            target.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_bytes, data)

    async def get(self, sha: str) -> bytes | None:
        target = self.path(sha)
        return await asyncio.to_thread(target.read_bytes) if target.is_file() else None

    async def delete(self, sha: str) -> None:
        self.path(sha).unlink(missing_ok=True)


class S3Blobs:
    def __init__(self, bucket: str, prefix: str = "", endpoint_url: str | None = None,
                 region: str | None = None) -> None:
        self.bucket, self.prefix = bucket, prefix
        self._options = {"endpoint_url": endpoint_url, "region_name": region}
        self._client: Any = None

    def path(self, sha: str) -> None:
        return None

    def _key(self, sha: str) -> str:
        return f"{self.prefix}{sha[:2]}/{sha}"

    def _s3(self) -> Any:
        if self._client is None:  # credentials come from the standard AWS chain
            import boto3  # type: ignore[import-untyped]  # the s3 extra; only hosted stores load it
            from botocore.config import Config  # type: ignore[import-untyped]

            # S3-compatible services want bucket names in the path, not the host.
            config = Config(s3={"addressing_style": "path"}) if self._options["endpoint_url"] else None
            self._client = boto3.client("s3", config=config, **{k: v for k, v in self._options.items() if v})
        return self._client

    async def put(self, sha: str, data: bytes) -> None:
        await asyncio.to_thread(self._s3().put_object, Bucket=self.bucket, Key=self._key(sha), Body=data)

    async def get(self, sha: str) -> bytes | None:
        def read() -> bytes | None:
            s3 = self._s3()
            try:
                return bytes(s3.get_object(Bucket=self.bucket, Key=self._key(sha))["Body"].read())
            except s3.exceptions.NoSuchKey:
                return None

        return await asyncio.to_thread(read)

    async def delete(self, sha: str) -> None:
        await asyncio.to_thread(self._s3().delete_object, Bucket=self.bucket, Key=self._key(sha))
