"""Monotonic event ledger and atomic file persistence."""

from __future__ import annotations

import datetime as _dt
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import SCHEMA_VERSION
from .schema import deterministic_event_id, validate_event
from .sources import RawArchiveCandidate, SyncBatch

DEFAULT_TIMEZONE = "Asia/Shanghai"


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def iso_to_local_date(iso_utc: str, tz_name: str = DEFAULT_TIMEZONE) -> str:
    dt = _dt.datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(ZoneInfo(tz_name)).date().isoformat()


def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "last_commit_sha": "",
        "head_etag": "",
        "latest_seq": 0,
        "total_events": 0,
        "verified_imports_sha256": "",
        "verified_imports_cdn_url": "",
        "last_sync_at": "",
        "overview": {},
    }


class EventLedger:
    """Append-only daily-sharded event ledger with deterministic deduplication."""

    def __init__(self, data_dir: Path, *, timezone: str = DEFAULT_TIMEZONE) -> None:
        self.data_dir = Path(data_dir)
        self.events_dir = self.data_dir / "events"
        self.state_path = self.data_dir / "state.json"
        self.timezone = timezone

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return default_state()
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        state = default_state()
        if isinstance(raw, dict):
            state.update(raw)
        return state

    def day_shard_paths(self) -> list[Path]:
        if not self.events_dir.is_dir():
            return []
        return sorted(
            p
            for p in self.events_dir.glob("????-??-??.json")
            if p.is_file()
        )

    def load_all_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for shard in self.day_shard_paths():
            payload = json.loads(shard.read_text(encoding="utf-8"))
            items = payload.get("events") if isinstance(payload, dict) else []
            if isinstance(items, list):
                events.extend(items)
        events.sort(key=lambda e: int(e["seq"]))
        return events

    def load_events_for_dates(self, dates: list[str]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for day in sorted(set(dates)):
            shard = self.events_dir / f"{day}.json"
            if not shard.is_file():
                continue
            payload = json.loads(shard.read_text(encoding="utf-8"))
            items = payload.get("events") if isinstance(payload, dict) else []
            if isinstance(items, list):
                events.extend(items)
        events.sort(key=lambda e: int(e["seq"]))
        return events

    def ingest_batch(
        self,
        batch: SyncBatch,
        *,
        now_iso: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Append new unique events with strictly monotonic seq and update state."""
        state = self.load_state()
        existing = self.load_all_events()
        seen_ids = {str(ev["event_id"]) for ev in existing}
        latest_seq = max(
            int(state.get("latest_seq") or 0),
            max((int(ev["seq"]) for ev in existing), default=0),
        )

        added: list[dict[str, Any]] = []
        touched_days: dict[str, list[dict[str, Any]]] = {}

        for cand in batch.candidates:
            body = cand.to_event_body()
            eid = deterministic_event_id(
                body["task_id"], body["event_type"], body["entry_sha256"], body["commit_sha"]
            )
            if eid in seen_ids:
                continue
            latest_seq += 1
            event = {
                "schema_version": SCHEMA_VERSION,
                "seq": latest_seq,
                "event_id": eid,
                **body,
            }
            validate_event(event)
            seen_ids.add(eid)
            added.append(event)
            day = iso_to_local_date(event["occurred_at"], self.timezone)
            touched_days.setdefault(day, []).append(event)

        for day, new_events in sorted(touched_days.items()):
            shard_path = self.events_dir / f"{day}.json"
            existing_day: list[dict[str, Any]] = []
            if shard_path.is_file():
                raw = json.loads(shard_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("events"), list):
                    existing_day = list(raw["events"])
            merged = sorted(existing_day + new_events, key=lambda e: int(e["seq"]))
            shard_payload = {
                "schema_version": SCHEMA_VERSION,
                "date": day,
                "timezone": self.timezone,
                "count": len(merged),
                "first_seq": merged[0]["seq"] if merged else 0,
                "last_seq": merged[-1]["seq"] if merged else 0,
                "events": merged,
            }
            atomic_write_json(shard_path, shard_payload)

        sync_ts = now_iso or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if batch.head_commit:
            state["last_commit_sha"] = batch.head_commit
        if batch.retry_shas is not None:
            # The cursor, unfinished range and retry queue share one atomic
            # state write, after event shards. A partial range has no HEAD ETag.
            state["pending_compare"] = batch.pending_compare
            state["retry_shas"] = batch.retry_shas
            state["head_etag"] = batch.head_etag
        elif batch.head_etag:
            state["head_etag"] = batch.head_etag
        if batch.verified_imports_sha256:
            state["verified_imports_sha256"] = batch.verified_imports_sha256
        if batch.verified_imports_cdn_url:
            state["verified_imports_cdn_url"] = batch.verified_imports_cdn_url
        if batch.overview:
            state["overview"] = batch.overview
        state["latest_seq"] = latest_seq
        state["total_events"] = len(existing) + len(added)
        state["last_sync_at"] = sync_ts
        atomic_write_json(self.state_path, state)
        return state, added
