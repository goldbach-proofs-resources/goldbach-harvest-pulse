#!/usr/bin/env python3
"""Goldbach Harvest Pulse CLI — external read-only archive feed, digest, poster & alerts."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harvest_pulse import __version__
from harvest_pulse.demo import run_demo
from harvest_pulse.digest import generate_digest_outputs
from harvest_pulse.feed import filter_feed_since, write_latest_feed
from harvest_pulse.ledger import DEFAULT_TIMEZONE, EventLedger
from harvest_pulse.site import build_static_site
from harvest_pulse.sources import (
    DEFAULT_SITE_BASE,
    DEFAULT_UPSTREAM_BRANCH,
    DEFAULT_UPSTREAM_REPO,
    PublicGitAndApiSource,
    ReadOnlySqliteSource,
    SourceError,
    http_request,
)


def _write_github_output(values: dict[str, Any]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        for key, val in values.items():
            text = str(val).replace("\n", " ")
            fh.write(f"{key}={text}\n")


def cmd_sync(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    ledger = EventLedger(data_dir, timezone=args.timezone)
    state = ledger.load_state()

    if args.source_mode == "sqlite":
        if not args.sqlite_path:
            raise SystemExit("--sqlite-path is required when --source-mode=sqlite")
        source = ReadOnlySqliteSource(Path(args.sqlite_path))
    else:
        source = PublicGitAndApiSource(
            upstream_repo=args.upstream_repo,
            branch=args.upstream_branch,
            site_base=args.site_base,
            request_delay_s=args.request_delay,
        )

    last_sha = "" if args.ignore_state else str(state.get("last_commit_sha") or "")
    last_etag = "" if args.ignore_state else str(state.get("head_etag") or "")
    resume = {}
    if args.source_mode != "sqlite":
        resume["retry_shas"] = state.get("retry_shas", [])
        if not args.ignore_state:
            resume["pending_compare"] = state.get("pending_compare")
    batch = source.fetch_batch(
        last_commit_sha=last_sha,
        last_etag=last_etag,
        max_commits=args.max_commits,
        **resume,
    )

    if batch.not_modified:
        # A local process can stop between the atomic state and feed writes.
        # Repair the export even when the upstream HEAD returns 304.
        try:
            feed = json.loads((ledger.events_dir / "latest.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            feed = None
        repair = bool(state.get("last_commit_sha")) and (
            not isinstance(feed, dict) or feed.get("latest_seq") != state["latest_seq"]
            or feed.get("upstream_commit") != state["last_commit_sha"]
        )
        if repair:
            write_latest_feed(ledger, upstream_repo=args.upstream_repo, window_size=args.window_size)
        out = {
            "not_modified": True,
            "feed_repaired": repair,
            "added": 0,
            "latest_seq": int(state.get("latest_seq") or 0),
            "head_commit": batch.head_commit,
            "warnings": batch.warnings,
        }
        _write_github_output({"changed": "true" if repair else "false", "added": 0, "latest_seq": out["latest_seq"]})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    new_state, added = ledger.ingest_batch(batch)
    latest_path = write_latest_feed(
        ledger,
        upstream_repo=args.upstream_repo,
        window_size=args.window_size,
    )
    out = {
        "not_modified": False,
        "added": len(added),
        "latest_seq": new_state["latest_seq"],
        "head_commit": new_state["last_commit_sha"],
        "verified_imports_sha256": new_state["verified_imports_sha256"],
        "latest_feed": str(latest_path),
        "warnings": batch.warnings,
    }
    # The workflow commits data/ only when changed is true. Persist progress
    # even if this slice contains only merges, filtered tasks or duplicates.
    progressed = (
        new_state["last_commit_sha"] != state["last_commit_sha"]
        or new_state.get("pending_compare") != state.get("pending_compare")
        or new_state.get("retry_shas", []) != state.get("retry_shas", [])
    )
    _write_github_output(
        {
            "changed": "true" if added or progressed else "false",
            "added": len(added),
            "latest_seq": new_state["latest_seq"],
            "head_commit": new_state["last_commit_sha"],
        }
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    ledger = EventLedger(Path(args.data_dir), timezone=args.timezone)
    res = generate_digest_outputs(
        ledger,
        output_dir=Path(args.output),
        template_path=Path(args.template),
        period=args.period,
        date_str=args.date or None,
        slug=args.slug or None,
        upstream_repo=args.upstream_repo,
        site_base=args.site_base,
        window_events=args.window_events,
    )
    summary = res["digest"]["summary"]
    out = {
        "slug": res["slug"],
        "summary": summary,
        "alert_count": len(res["digest"]["alerts"]),
        "files": res["files"],
    }
    _write_github_output(
        {
            "slug": res["slug"],
            "proved_count": summary["proved_count"],
            "refuted_count": summary["refuted_count"],
            "alert_count": len(res["digest"]["alerts"]),
        }
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_build_site(args: argparse.Namespace) -> int:
    res = build_static_site(
        data_dir=Path(args.data_dir),
        reports_dir=Path(args.reports),
        output_dir=Path(args.output),
        index_template=Path(args.index_template),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_check_match(args: argparse.Namespace) -> int:
    feed_spec = args.feed
    if feed_spec.startswith(("http://", "https://")):
        status, _, raw = http_request(feed_spec, timeout=20, retries=2)
        if status != 200:
            raise SourceError(f"failed to fetch feed {feed_spec}: HTTP {status}")
        feed = json.loads(raw.decode("utf-8"))
    else:
        feed = json.loads(Path(feed_spec).read_text(encoding="utf-8"))

    source_prefixes = list(args.source_prefix or [])
    source_contains = list(args.source_contains or [])
    task_id_prefixes = list(args.task_id_prefix or [])
    route_ids = list(args.route_id or [])
    task_ids = list(args.task_id or [])
    desks = list(args.desk or [])

    if args.harvest_config:
        cfg = tomllib.loads(Path(args.harvest_config).read_text(encoding="utf-8")).get("harvest", {})
        source_prefixes.extend(cfg.get("source_prefixes") or [])
        source_contains.extend(cfg.get("source_contains") or [])
        task_id_prefixes.extend(cfg.get("task_id_prefixes") or [])
        route_ids.extend(cfg.get("route_ids") or [])
        task_ids.extend(cfg.get("task_ids") or [])
        desks.extend(cfg.get("api_desks") or [])

    res = filter_feed_since(
        feed,
        after_cursor=args.after or None,
        source_prefixes=tuple(source_prefixes),
        source_contains=tuple(source_contains),
        task_id_prefixes=tuple(task_id_prefixes),
        route_ids=tuple(route_ids),
        task_ids=tuple(task_ids),
        desks=tuple(desks),
    )
    _write_github_output(
        {
            "matched": "true" if res["matched_count"] > 0 else "false",
            "matched_count": res["matched_count"],
            "focus_task_ids": ",".join(res["focus_task_ids"]),
            "next_cursor": res["next_cursor"],
            "needs_backfill": "true" if res["needs_backfill"] else "false",
        }
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    res = run_demo(
        output_dir=Path(args.output),
        report_template=Path(args.template),
        index_template=Path(args.index_template),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pulse.py",
        description="Goldbach Harvest Pulse: external read-only archive feed, digest, poster & alerts.",
    )
    p.add_argument("--version", action="version", version=f"goldbach-harvest-pulse {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sync", help="incrementally poll upstream archives and update data/events/latest.json")
    s.add_argument("--data-dir", default="data")
    s.add_argument("--source-mode", choices=("public", "sqlite"), default="public")
    s.add_argument("--sqlite-path", default="")
    s.add_argument("--upstream-repo", default=DEFAULT_UPSTREAM_REPO)
    s.add_argument("--upstream-branch", default=DEFAULT_UPSTREAM_BRANCH)
    s.add_argument("--site-base", default=DEFAULT_SITE_BASE)
    s.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    s.add_argument("--max-commits", type=int, default=50)
    s.add_argument("--window-size", type=int, default=100)
    s.add_argument("--request-delay", type=float, default=0.05)
    s.add_argument("--ignore-state", action="store_true")
    s.set_defaults(func=cmd_sync)

    d = sub.add_parser("digest", help="generate daily/weekly/snapshot digest, HTML report, alerts & SVG/PNG poster")
    d.add_argument("--data-dir", default="data")
    d.add_argument("--output", default="reports")
    d.add_argument("--period", choices=("daily", "weekly", "snapshot"), default="daily")
    d.add_argument("--date", default="", help="YYYY-MM-DD in --timezone (default: today)")
    d.add_argument("--slug", default="", help="override output file stem")
    d.add_argument("--window-events", type=int, default=0, help="if >0, build a snapshot over the latest N events")
    d.add_argument("--template", default=str(ROOT / "web" / "report.template.html"))
    d.add_argument("--upstream-repo", default=DEFAULT_UPSTREAM_REPO)
    d.add_argument("--site-base", default=DEFAULT_SITE_BASE)
    d.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    d.set_defaults(func=cmd_digest)

    b = sub.add_parser("build-site", help="assemble static GitHub Pages site with reports and events/latest.json")
    b.add_argument("--data-dir", default="data")
    b.add_argument("--reports", default="reports")
    b.add_argument("--output", default="_site")
    b.add_argument("--index-template", default=str(ROOT / "web" / "index.template.html"))
    b.set_defaults(func=cmd_build_site)

    m = sub.add_parser("check-match", help="2-second downstream short-circuit check against latest.json")
    m.add_argument("--feed", required=True, help="path or HTTPS URL to events/latest.json")
    m.add_argument("--harvest-config", default="", help="optional path to goldbach-harvest harvest.toml")
    m.add_argument("--after", default="", help="last consumed cursor (e.g. seq:42)")
    m.add_argument("--source-prefix", action="append", default=[])
    m.add_argument("--source-contains", action="append", default=[])
    m.add_argument("--task-id-prefix", action="append", default=[])
    m.add_argument("--route-id", action="append", default=[])
    m.add_argument("--task-id", action="append", default=[])
    m.add_argument("--desk", action="append", default=[])
    m.set_defaults(func=cmd_check_match)

    dm = sub.add_parser("demo", help="run complete offline fixture pipeline (sync + feed + digest + poster + site)")
    dm.add_argument("--output", default="demo-out")
    dm.add_argument("--template", default=str(ROOT / "web" / "report.template.html"))
    dm.add_argument("--index-template", default=str(ROOT / "web" / "index.template.html"))
    dm.set_defaults(func=cmd_demo)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (SourceError, ValueError, OSError) as exc:
        print(f"pulse.py: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
