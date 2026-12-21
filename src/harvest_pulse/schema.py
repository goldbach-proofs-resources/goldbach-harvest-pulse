"""Event schema, deterministic IDs, Lean import scanning, and source grouping.

Event objects conform to the public post-archive event contract discussed in
Goldbach-Proofs/goldbach-web#362 (`schema_version = 1`), enriched with optional
read-only digest metadata (`seq`, `source_group`, `author`, `model`, `harness`,
`points`, `needs_shim`, `grh_imports`, `conjectures_imports`).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

from . import SCHEMA_VERSION

VALID_EVENT_TYPES = frozenset({"task.proved", "task.refuted"})
GRH_EXACT_IMPORTS = frozenset({"Main", "Statements"})
GRH_PREFIX_IMPORTS = ("Lib.", "New.")
IMPORT_RE = re.compile(r"(?m)^\s*(?:(?:public|private|meta)\s+)*import\s+([A-Za-z][A-Za-z0-9_.']*)")
GITHUB_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
GITHUB_SLUG_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9_.-]{1,38}/[A-Za-z0-9][A-Za-z0-9_.-]{1,60})(?:@[0-9a-f]{7,40})?\b"
)
ARXIV_RE = re.compile(r"\barXiv[:\s]*(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.IGNORECASE)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

REQUIRED_EVENT_FIELDS = (
    "schema_version",
    "seq",
    "event_id",
    "event_type",
    "occurred_at",
    "task_id",
    "desk",
    "route_id",
    "module",
    "entry_file",
    "entry_sha256",
    "statement_sha256",
    "commit_sha",
    "source",
)


class SchemaError(ValueError):
    """Raised when an event or feed payload violates the schema contract."""


def deterministic_event_id(
    task_id: str,
    event_type: str,
    entry_sha256: str,
    commit_sha: str,
) -> str:
    """Compute a stable SHA-256 event ID matching goldbach-web#362."""
    raw = "|".join(
        (
            str(task_id).strip(),
            str(event_type).strip(),
            str(entry_sha256 or "").strip().lower(),
            str(commit_sha or "").strip().lower(),
        )
    )
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def strip_lean_comments_and_strings(text: str) -> str:
    """Remove Lean line/block comments and string literals before scanning imports."""
    out: list[str] = []
    i = 0
    n = len(text)
    block = 0
    while i < n:
        if block:
            if text.startswith("/-", i):
                block += 1
                i += 2
            elif text.startswith("-/", i):
                block -= 1
                i += 2
            else:
                i += 1
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            if j == -1:
                break
            out.append("\n")
            i = j + 1
            continue
        if text.startswith("/-", i):
            block = 1
            i += 2
            continue
        if text[i] == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def is_grh_import(module: str) -> bool:
    return module in GRH_EXACT_IMPORTS or module.startswith(GRH_PREFIX_IMPORTS)


def analyze_lean_imports(source_text: str) -> dict[str, Any]:
    """Extract top-level imports, GRH shim requirement, and Conjectures dependencies."""
    cleaned = strip_lean_comments_and_strings(source_text)
    imports = list(dict.fromkeys(IMPORT_RE.findall(cleaned)))
    grh_imports = sorted(m for m in imports if is_grh_import(m))
    conjectures_imports = sorted(m for m in imports if m.startswith("Conjectures."))
    return {
        "imports": imports,
        "needs_shim": bool(grh_imports),
        "grh_imports": grh_imports,
        "conjectures_imports": conjectures_imports,
    }


def classify_source_group(source: str | None, desk: str = "") -> str:
    """Derive a stable grouping label from a public task `source` field."""
    text = (source or "").strip()
    if text:
        gh_match = GITHUB_URL_RE.search(text)
        if gh_match:
            slug = re.sub(r"\.git$", "", gh_match.group(1).rstrip("/"), flags=re.IGNORECASE)
            return f"github.com/{slug.lower()}"
        arxiv = ARXIV_RE.search(text)
        if arxiv:
            return f"arxiv:{arxiv.group(1)}"
        url_match = re.search(r"https?://[^\s)\]>\"']+", text, re.IGNORECASE)
        if url_match:
            parsed = urlparse(url_match.group(0))
            if parsed.netloc:
                host = parsed.netloc.lower()
                if host.endswith("goldbach.tech"):
                    prob_match = re.match(r"^/problems/([A-Za-z0-9_-]+)", parsed.path)
                    if prob_match:
                        return f"desk:{prob_match.group(1).lower()}"
                    return f"desk:{desk.strip().lower()}" if desk else f"web:{host}"
                return f"web:{host}"
        for m in GITHUB_SLUG_RE.finditer(text):
            slug = m.group(1)
            owner, repo = slug.split("/", 1)
            # GitHub owners cannot contain dots; also skip common code/path prefixes.
            if "." in owner:
                continue
            if owner.lower() in {"lean", "research", "mathlib", "oai", "conjectures", "src", "docs", "http", "https"}:
                continue
            if "." in repo and repo.rsplit(".", 1)[1].lower() in {"lean", "py", "json", "md", "tex", "pdf"}:
                continue
            return f"repo:{slug.lower()}"
        if "formalconjectures" in text.lower() or "formal conjectures" in text.lower():
            return "formal-conjectures"
    if desk:
        return f"desk:{desk.strip().lower()}"
    return "unclassified"


def normalize_source_prefix(prefix: str) -> str:
    value = prefix.strip()
    if not value:
        return ""
    if "://" not in value:
        cleaned = value.strip("/")
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cleaned):
            value = f"https://github.com/{cleaned}"
    return re.sub(r"\.git$", "", value.rstrip("/"), flags=re.IGNORECASE).lower()


def event_matches_selectors(
    event: dict[str, Any],
    *,
    source_prefixes: tuple[str, ...] = (),
    source_contains: tuple[str, ...] = (),
    task_id_prefixes: tuple[str, ...] = (),
    route_ids: tuple[str, ...] = (),
    task_ids: tuple[str, ...] = (),
    desks: tuple[str, ...] = (),
) -> bool:
    """Match an event against goldbach-harvest-compatible ownership selectors."""
    tid = str(event.get("task_id") or "")
    if task_ids and tid not in task_ids:
        return False
    if desks and str(event.get("desk") or "").lower() not in {d.lower() for d in desks}:
        return False
    has_other = bool(source_prefixes or source_contains or task_id_prefixes or route_ids)
    if not has_other:
        return bool(task_ids or desks)
    src = str(event.get("source") or "").strip().lower()
    if source_prefixes and src:
        for raw_prefix in source_prefixes:
            p = normalize_source_prefix(raw_prefix)
            if not p:
                continue
            if src == p or src.startswith(p + "/") or src.startswith(p + "?") or src.startswith(p + "#"):
                return True
    if source_contains and src:
        if any(tok.lower() in src for tok in source_contains if tok.strip()):
            return True
    if task_id_prefixes and any(tid.startswith(p) for p in task_id_prefixes if p):
        return True
    if route_ids and str(event.get("route_id") or "") in route_ids:
        return True
    return False


def validate_event(event: dict[str, Any]) -> None:
    """Validate a single event record against schema v1 invariants."""
    if not isinstance(event, dict):
        raise SchemaError("event must be a JSON object")
    for field in REQUIRED_EVENT_FIELDS:
        if field not in event:
            raise SchemaError(f"missing required event field: {field}")
    if event["schema_version"] != SCHEMA_VERSION:
        raise SchemaError(f"unsupported schema_version: {event['schema_version']!r}")
    seq = event["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise SchemaError(f"invalid monotonic seq: {seq!r}")
    if event["event_type"] not in VALID_EVENT_TYPES:
        raise SchemaError(f"invalid event_type: {event['event_type']!r}")
    if not isinstance(event["event_id"], str) or not event["event_id"].startswith("sha256:"):
        raise SchemaError(f"invalid event_id: {event['event_id']!r}")
    if not isinstance(event["task_id"], str) or not event["task_id"].strip():
        raise SchemaError("task_id must be a non-empty string")
    commit_sha = str(event["commit_sha"] or "").lower()
    if not HEX40_RE.fullmatch(commit_sha):
        raise SchemaError(f"commit_sha must be 40-hex, got {commit_sha!r}")
    entry_sha = str(event["entry_sha256"] or "").lower()
    if entry_sha and not HEX64_RE.fullmatch(entry_sha):
        raise SchemaError(f"entry_sha256 must be 64-hex or empty, got {entry_sha!r}")
    expected_id = deterministic_event_id(
        event["task_id"], event["event_type"], entry_sha, commit_sha
    )
    if event["event_id"] != expected_id:
        raise SchemaError(f"event_id mismatch: {event['event_id']} != {expected_id}")


def validate_feed(payload: dict[str, Any]) -> None:
    """Validate an exported latest.json or daily shard payload."""
    if not isinstance(payload, dict):
        raise SchemaError("feed payload must be a JSON object")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError(f"unsupported feed schema_version: {payload.get('schema_version')!r}")
    events = payload.get("events")
    if not isinstance(events, list):
        raise SchemaError("feed.events must be a list")
    prev_seq = 0
    seen_ids: set[str] = set()
    for ev in events:
        validate_event(ev)
        if ev["seq"] <= prev_seq:
            raise SchemaError(f"non-monotonic event seq: {ev['seq']} <= {prev_seq}")
        if ev["event_id"] in seen_ids:
            raise SchemaError(f"duplicate event_id in feed: {ev['event_id']}")
        prev_seq = ev["seq"]
        seen_ids.add(ev["event_id"])
