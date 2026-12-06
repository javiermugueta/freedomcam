"""Photos waiting on disk while the storage cannot be reached.

Each photo is three files with the same name: `.jpg`, `.thumb.jpg` (optional) and `.json` (camera, time,
labels). The `.json` is written last, so a photo only counts once it is complete. The queue keeps at most
`max_bytes` and `max_hours`: when it goes over, the oldest photos are dropped. Everything here is blocking
file work: call it from the executor.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


@dataclass
class QueuedPhoto:
    meta: Path
    camera: str
    when: datetime
    labels: list[str]
    jpeg: bytes
    thumb: bytes | None


class OfflineQueue:
    def __init__(self, folder: Path, max_bytes: int, max_hours: float) -> None:
        self.folder = folder
        self.max_bytes = max_bytes
        self.max_age = timedelta(hours=max_hours)
        self.has_photos = False    # in memory, so the common case (nothing queued) never touches the disk

    def check(self) -> bool:
        """At startup: are there photos left from before a restart?"""
        self.has_photos = bool(self.pending())
        return self.has_photos

    def _files(self, meta: Path) -> list[Path]:
        stem = meta.name[: -len(".json")]
        return [meta, meta.with_name(stem + ".jpg"), meta.with_name(stem + ".thumb.jpg")]

    def add(self, camera: str, when: datetime, jpeg: bytes, labels: list[str], thumb: bytes | None) -> int:
        """Store a photo; returns how many photos were dropped to stay within the limits."""
        self.folder.mkdir(parents=True, exist_ok=True)
        stem = f"{when:%Y%m%dT%H%M%S%f}_{camera}"
        (self.folder / f"{stem}.jpg").write_bytes(jpeg)
        if thumb:
            (self.folder / f"{stem}.thumb.jpg").write_bytes(thumb)
        (self.folder / f"{stem}.json").write_text(json.dumps(
            {"camera": camera, "when": when.isoformat(), "labels": labels}))
        self.has_photos = True
        return self.prune(when)

    def pending(self) -> list[Path]:
        """`.json` of the complete photos, oldest first."""
        if not self.folder.is_dir():
            return []
        return sorted(self.folder.glob("*.json"))

    def load(self, meta: Path) -> QueuedPhoto | None:
        try:
            info = json.loads(meta.read_text())
            stem = meta.name[: -len(".json")]
            jpeg = meta.with_name(stem + ".jpg").read_bytes()
            thumb_path = meta.with_name(stem + ".thumb.jpg")
            thumb = thumb_path.read_bytes() if thumb_path.exists() else None
            return QueuedPhoto(meta, info["camera"], datetime.fromisoformat(info["when"]),
                               list(info.get("labels") or []), jpeg, thumb)
        except (OSError, ValueError, KeyError) as err:
            _LOGGER.warning("Queued photo %s unreadable, dropped: %s", meta.name, err)
            self.remove(meta)
            return None

    def remove(self, meta: Path) -> None:
        for f in self._files(meta):
            f.unlink(missing_ok=True)

    def size(self) -> tuple[int, int]:
        """(photos, bytes) waiting."""
        metas = self.pending()
        return len(metas), sum(f.stat().st_size for m in metas for f in self._files(m) if f.exists())

    def prune(self, now: datetime) -> int:
        """Drop photos older than max_hours, then the oldest until under max_bytes."""
        dropped = 0
        metas = self.pending()
        sizes = {m: sum(f.stat().st_size for f in self._files(m) if f.exists()) for m in metas}
        total = sum(sizes.values())
        for m in metas:
            try:
                when = datetime.fromisoformat(json.loads(m.read_text())["when"])
                old = now - when > self.max_age
            except (OSError, ValueError, KeyError):
                old = True
            if old or total > self.max_bytes:
                total -= sizes[m]
                self.remove(m)
                dropped += 1
        if dropped:
            _LOGGER.warning("Offline queue full or too old: %d photo(s) dropped", dropped)
        return dropped
