"""Static cursor feed exporter (`latest.json`) and downstream 2-second match helper."""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .ledger import EventLedger, atomic_write_json
from .schema import event_matches_selectors, validate_feed


def encode_seq_cursor(seq: int) -> str:
    return f"seq:{int(seq)}" if int(seq) > 0 else ""


def decode_seq_cursor(cursor: str | None) -> int:
    raw = (cursor or "").strip()
    if not raw:
        return 0
    if raw.startswith("seq:"):
        raw = raw[4:]
    value = int(raw)
    if value < 0:
        raise ValueError(f"cursor must be non-negative, got {cursor!r}")
    return value


def build_latest_feed(
    ledger: EventLedger,
    *,
    upstream_repo: str,
    window_size: int = 100,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build `data/events/latest.json` aligned with goldbach-web#362 cursor semantics."""
    state = ledger.load_state()
    all_events = ledger.load_all_events()
    window = all_events[-window_size:] if window_size > 0 else all_events
    latest_seq = int(state.get("latest_seq") or (all_events[-1]["seq"] if all_events else 0))

    by_source_group: dict[str, dict[str, Any]] = {}
    by_desk: dict[str, dict[str, Any]] = {}
    for ev in window:
        seq = int(ev["seq"])
        sg = str(ev.get("source_group") or "unclassified")
        sg_entry = by_source_group.setdefault(sg, {"latest_seq": 0, "count": 0, "task_ids": []})
        sg_entry["latest_seq"] = max(sg_entry["latest_seq"], seq)
        sg_entry["count"] += 1
        if len(sg_entry["task_ids"]) < 20:
            sg_entry["task_ids"].append(ev["task_id"])

        desk = str(ev.get("desk") or "unknown")
        desk_entry = by_desk.setdefault(desk, {"latest_seq": 0, "count": 0})
        desk_entry["latest_seq"] = max(desk_entry["latest_seq"], seq)
        desk_entry["count"] += 1

    available_days = [p.stem for p in ledger.day_shard_paths()]
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "upstream_repo": upstream_repo,
        "upstream_commit": str(state.get("last_commit_sha") or ""),
        "verified_imports_sha256": str(state.get("verified_imports_sha256") or ""),
        "latest_seq": latest_seq,
        "next_cursor": encode_seq_cursor(latest_seq),
        "has_more": False,
        "window_size": window_size,
        "total_events": len(all_events),
        "available_days": available_days[-45:],
        "by_source_group": dict(sorted(by_source_group.items())),
        "by_desk": dict(sorted(by_desk.items())),
        "events": window,
    }
    validate_feed(payload)
    return payload


def write_latest_feed(
    ledger: EventLedger,
    *,
    upstream_repo: str,
    window_size: int = 100,
    generated_at: str | None = None,
) -> Path:
    payload = build_latest_feed(
        ledger,
        upstream_repo=upstream_repo,
        window_size=window_size,
        generated_at=generated_at,
    )
    out = ledger.events_dir / "latest.json"
    atomic_write_json(out, payload)
    return out


def filter_feed_since(
    feed: dict[str, Any],
    *,
    after_cursor: str | None = None,
    source_prefixes: tuple[str, ...] = (),
    source_contains: tuple[str, ...] = (),
    task_id_prefixes: tuple[str, ...] = (),
    route_ids: tuple[str, ...] = (),
    task_ids: tuple[str, ...] = (),
    desks: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Fast downstream short-circuit matcher for `goldbach-harvest` callers."""
    after_seq = decode_seq_cursor(after_cursor)
    latest_seq = int(feed.get("latest_seq") or 0)
    events = feed.get("events") if isinstance(feed.get("events"), list) else []
    window_min_seq = int(events[0]["seq"]) if events else latest_seq
    needs_backfill = after_seq > 0 and events and after_seq < window_min_seq - 1

    matched: list[dict[str, Any]] = []
    for ev in events:
        if int(ev["seq"]) <= after_seq:
            continue
        if event_matches_selectors(
            ev,
            source_prefixes=source_prefixes,
            source_contains=source_contains,
            task_id_prefixes=task_id_prefixes,
            route_ids=route_ids,
            task_ids=task_ids,
            desks=desks,
        ):
            matched.append(ev)

    return {
        "latest_seq": latest_seq,
        "next_cursor": encode_seq_cursor(latest_seq),
        "needs_backfill": bool(needs_backfill),
        "matched_count": len(matched),
        "focus_task_ids": [str(ev["task_id"]) for ev in matched],
        "proved_task_ids": [str(ev["task_id"]) for ev in matched if ev.get("event_type") == "task.proved"],
        "refuted_task_ids": [str(ev["task_id"]) for ev in matched if ev.get("event_type") == "task.refuted"],
        "events": matched,
    }
