"""Photos waiting on disk while the storage is unreachable."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.freedomcam.offline import OfflineQueue

T0 = datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)


def test_add_load_remove(tmp_path):
    q = OfflineQueue(tmp_path / "q", 10_000_000, 24)
    assert q.check() is False and q.pending() == []
    q.add("garden", T0, b"jpeg", ["person"], b"thumb")
    q.add("hall", T0 + timedelta(seconds=5), b"jpeg2", [], None)
    assert q.has_photos and q.size()[0] == 2
    first = q.load(q.pending()[0])
    assert (first.camera, first.when, first.labels, first.jpeg, first.thumb) == ("garden", T0, ["person"],
                                                                               b"jpeg", b"thumb")
    assert q.load(q.pending()[1]).thumb is None
    q.remove(first.meta)
    assert [p.name for p in q.pending()] == [q.pending()[0].name] and len(list((tmp_path / "q").iterdir())) == 2
    assert OfflineQueue(tmp_path / "q", 10_000_000, 24).check() is True      # survives a restart


def test_limits_drop_the_oldest(tmp_path):
    q = OfflineQueue(tmp_path, 2_500, 24)
    for i in range(3):
        q.add("garden", T0 + timedelta(minutes=i), b"x" * 1000, [], None)
    assert q.size()[0] == 2 and q.load(q.pending()[0]).when == T0 + timedelta(minutes=1)   # over 2.5 kB
    dropped = q.add("garden", T0 + timedelta(hours=25), b"y", [], None)                    # over 24 h
    assert dropped == 2 and q.size()[0] == 1


def test_broken_photo_is_dropped(tmp_path):
    q = OfflineQueue(tmp_path, 10_000, 24)
    q.add("garden", T0, b"jpeg", [], None)
    (tmp_path / q.pending()[0].name.replace(".json", ".jpg")).unlink()
    assert q.load(q.pending()[0]) is None and q.pending() == []
