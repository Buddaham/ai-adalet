"""Immutable raw-response archive. Bytes are persisted and hashed before parsing."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_RAW_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "raw"
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class ArchivedResponse:
    path: Path
    sha256: str
    content: bytes


class RawArchiver:
    def __init__(self, root: Path = DEFAULT_RAW_DIR) -> None:
        self.root = Path(root)

    @staticmethod
    def sha256(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def archive(
        self, provider: str, series_code: str, content: bytes, retrieved_at: datetime
    ) -> ArchivedResponse:
        """Write the exact response bytes to <root>/<provider>/<series>/<ts>_<hash12>.json."""
        digest = self.sha256(content)
        directory = self.root / _SAFE.sub("_", provider) / _SAFE.sub("_", series_code)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = retrieved_at.strftime("%Y%m%dT%H%M%S%fZ")
        path = directory / f"{stamp}_{digest[:12]}.json"

        # Atomic write: never leave a half-written archive file behind.
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return ArchivedResponse(path=path, sha256=digest, content=content)
