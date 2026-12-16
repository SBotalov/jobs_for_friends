"""The latest response of every board on disk, without descriptions. `aggctl replay` works from these."""

import gzip
import json
import re
from pathlib import Path
from typing import Any

from app.core.config import ROOT

SNAPSHOTS = ROOT / ".local" / "snapshots"


def _path(source_id: str, key: str) -> Path:
    return SNAPSHOTS / source_id / (re.sub(r"[^\w.-]", "_", key) + ".json.gz")


def save_snapshot(source_id: str, key: str, payload: Any) -> None:
    path = _path(source_id, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False).encode(), 6))


def load_snapshot(source_id: str, key: str) -> Any | None:
    path = _path(source_id, key)
    return json.loads(gzip.decompress(path.read_bytes())) if path.exists() else None
