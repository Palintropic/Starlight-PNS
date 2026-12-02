"""Pure data handle and canonical event-prefix digest for durable world snapshots (WORLD-3 S3)."""

from dataclasses import dataclass
import hashlib
import json
from typing import Optional, Sequence


def compute_event_prefix_digest(
    events: Sequence, upto: Optional[int] = None
) -> str:
    """Deterministic SHA-256 digest of the full event history prefix [0..upto)."""
    limit = len(events) if upto is None else upto
    if limit < 0 or limit > len(events):
        raise ValueError(f"prefix_seq 越界: {limit} (len={len(events)})")
    hasher = hashlib.sha256()
    for event in events[:limit]:
        raw = event.to_dict() if hasattr(event, "to_dict") else event
        line = json.dumps(
            raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        hasher.update(line.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


@dataclass(frozen=True)
class DurableSnapshotHandle:
    """Read-only handle issued only when durable=True, directory_synced=True, and history_synced=True."""

    world_id: str
    session_id: str
    revision: int
    event_count: int
    prefix_digest: str
    saved_at: Optional[str]
    durable: bool = True
    directory_synced: bool = True
    history_synced: bool = True

    def __post_init__(self) -> None:
        if not (
            self.durable is True
            and self.directory_synced is True
            and self.history_synced is True
        ):
            raise ValueError(
                "DurableSnapshotHandle 仅在 durable=True、directory_synced=True 且 history_synced=True 时允许签发"
            )
        if (
            isinstance(self.event_count, bool)
            or not isinstance(self.event_count, int)
            or self.event_count < 0
        ):
            raise ValueError("event_count 必须是非负整数")
        if not isinstance(self.prefix_digest, str) or not self.prefix_digest:
            raise ValueError("prefix_digest 必须是非空字符串")


__all__ = ["DurableSnapshotHandle", "compute_event_prefix_digest"]
