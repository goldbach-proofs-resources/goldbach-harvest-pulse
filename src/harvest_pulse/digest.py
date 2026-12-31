"""Digest generator: JSON contract, Markdown newsletter, self-contained HTML, and alerts."""

from __future__ import annotations

import datetime as _dt
import html
import json
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from . import SCHEMA_VERSION, __version__
from .ledger import DEFAULT_TIMEZONE, EventLedger, atomic_write_json, atomic_write_text, iso_to_local_date
from .sources import DEFAULT_SITE_BASE, DEFAULT_UPSTREAM_REPO


def safe_http_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return value
    return ""


def _escape_json_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def date_window_for(period: str, end_date: str) -> list[str]:
    end = _dt.date.fromisoformat(end_date)
    if period == "daily":
        return [end.isoformat()]
    if period == "weekly":
        return [(end - _dt.timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
    raise ValueError(f"unsupported period: {period!r}")


def build_digest_data(
    events: list[dict[str, Any]],
    *,
    slug: str,
    period: str,
    date_str: str,
    date_range: tuple[str, str],
    timezone: str = DEFAULT_TIMEZONE,
    upstream_repo: str = DEFAULT_UPSTREAM_REPO,
    site_base: str = DEFAULT_SITE_BASE,
    upstream_commit: str = "",
    verified_imports_sha256: str = "",
    latest_seq: int = 0,
    overview: dict[str, Any] | None = None,
    generated_at: str | None = None,
    demo: bool = False,
) -> dict[str, Any]:
    """Aggregate archived events into the structured digest contract."""
    ordered = sorted(events, key=lambda e: int(e["seq"]), reverse=True)
    proved_events = [e for e in ordered if e.get("event_type") == "task.proved"]
    refuted_events = [e for e in ordered if e.get("event_type") == "task.refuted"]
    ready_events = [e for e in proved_events if not e.get("needs_shim")]
    shim_events = [e for e in proved_events if e.get("needs_shim")]

    source_groups: dict[str, dict[str, Any]] = {}
    desks: dict[str, dict[str, Any]] = {}
    contrib_stats: dict[str, dict[str, Any]] = {}
    model_counts: Counter[str] = Counter()
    harness_counts: Counter[str] = Counter()

    enriched_events: list[dict[str, Any]] = []
    for ev in ordered:
        tid = str(ev["task_id"])
        desk = str(ev.get("desk") or "unknown")
        sg = str(ev.get("source_group") or "unclassified")
        ev_type = str(ev["event_type"])
        needs_shim = bool(ev.get("needs_shim"))
        points = int(ev.get("points") or 0)
        author = str(ev.get("author") or "unknown")
        model = str(ev.get("model") or "").strip()
        harness = str(ev.get("harness") or "").strip()
        commit_sha = str(ev.get("commit_sha") or "")
        entry_file = str(ev.get("entry_file") or "")

        commit_url = f"https://github.com/{upstream_repo}/commit/{commit_sha}" if commit_sha else ""
        file_url = (
            f"https://github.com/{upstream_repo}/blob/{commit_sha}/{entry_file.lstrip('/')}"
            if commit_sha and entry_file
            else ""
        )
        task_url = f"{site_base.rstrip('/')}/api/v1/tasks/{quote(tid, safe='')}"

        enriched = {
            **ev,
            "commit_url": commit_url,
            "file_url": file_url,
            "task_url": task_url,
            "source_url": safe_http_url(str(ev.get("source") or "")),
            "harvest_status": (
                "refuted" if ev_type == "task.refuted" else ("needs_shim" if needs_shim else "ready")
            ),
        }
        enriched_events.append(enriched)

        sg_row = source_groups.setdefault(
            sg,
            {
                "source_group": sg,
                "sample_source": str(ev.get("source") or ""),
                "proved": 0,
                "refuted": 0,
                "ready": 0,
                "needs_shim": 0,
                "total": 0,
                "points": 0,
                "task_ids": [],
            },
        )
        sg_row["total"] += 1
        sg_row["points"] += points
        sg_row["task_ids"].append(tid)
        if ev_type == "task.refuted":
            sg_row["refuted"] += 1
        else:
            sg_row["proved"] += 1
            if needs_shim:
                sg_row["needs_shim"] += 1
            else:
                sg_row["ready"] += 1

        d_row = desks.setdefault(
            desk,
            {"desk": desk, "proved": 0, "refuted": 0, "ready": 0, "needs_shim": 0, "total": 0, "points": 0},
        )
        d_row["total"] += 1
        d_row["points"] += points
        if ev_type == "task.refuted":
            d_row["refuted"] += 1
        else:
            d_row["proved"] += 1
            if needs_shim:
                d_row["needs_shim"] += 1
            else:
                d_row["ready"] += 1

        c_row = contrib_stats.setdefault(author, {"handle": author, "count": 0, "points": 0, "models": set()})
        c_row["count"] += 1
        c_row["points"] += points
        if model:
            c_row["models"].add(model)
            model_counts[model] += 1
        if harness:
            harness_counts[harness] += 1

    sorted_sources = sorted(source_groups.values(), key=lambda r: (-r["total"], -r["points"], r["source_group"]))
    for row in sorted_sources:
        focus = ",".join(row["task_ids"][:10])
        row["harvest_cmd"] = f"python3 -m goldbach_harvest run --config harvest.toml --focus-task-id {focus}"

    sorted_desks = sorted(desks.values(), key=lambda r: (-r["total"], -r["points"], r["desk"]))
    sorted_contribs = [
        {"handle": c["handle"], "count": c["count"], "points": c["points"], "models": sorted(c["models"])}
        for c in sorted(contrib_stats.values(), key=lambda r: (-r["count"], -r["points"], r["handle"]))
    ]

    alerts = [
        {
            "severity": "high",
            "kind": "task.refuted",
            "seq": int(ev["seq"]),
            "event_id": ev["event_id"],
            "task_id": ev["task_id"],
            "module": ev["module"],
            "desk": ev["desk"],
            "route_id": ev["route_id"],
            "source": ev["source"],
            "source_group": ev["source_group"],
            "commit_sha": ev["commit_sha"],
            "commit_url": ev["commit_url"],
            "occurred_at": ev["occurred_at"],
            "author": ev["author"],
            "recommendation": "若目标仓库已收割或依赖此引理，请立即复核反驳提交并清理/隔离旧拷贝。",
        }
        for ev in enriched_events
        if ev["event_type"] == "task.refuted"
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "generator": f"goldbach-harvest-pulse/{__version__}",
        "report": {
            "slug": slug,
            "period": period,
            "date": date_str,
            "date_start": date_range[0],
            "date_end": date_range[1],
            "timezone": timezone,
            "generated_at": generated_at or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "upstream_repo": upstream_repo,
            "site_base": site_base,
            "upstream_commit": upstream_commit,
            "verified_imports_sha256": verified_imports_sha256,
            "latest_seq": latest_seq,
            "demo": demo,
        },
        "summary": {
            "total_events": len(enriched_events),
            "proved_count": len(proved_events),
            "refuted_count": len(refuted_events),
            "ready_count": len(ready_events),
            "needs_shim_count": len(shim_events),
            "unique_contributors": len(contrib_stats),
            "unique_desks": len(desks),
            "unique_source_groups": len(source_groups),
            "total_points": sum(int(e.get("points") or 0) for e in enriched_events),
        },
        "overview": overview or {},
        "alerts": alerts,
        "by_source_group": sorted_sources,
        "by_desk": sorted_desks,
        "contributors": sorted_contribs,
        "models": [{"model": m, "count": c} for m, c in model_counts.most_common()],
        "harnesses": [{"harness": h, "count": c} for h, c in harness_counts.most_common()],
        "events": enriched_events,
    }


def render_markdown(digest: dict[str, Any]) -> str:
    rep = digest["report"]
    s = digest["summary"]
    ov = digest.get("overview") or {}
    period_label = {"daily": "每日归档收割小报", "weekly": "每周归档收割战报", "snapshot": "归档收割快报"}.get(
        rep["period"], "归档收割小报"
    )
    lines = [
        f"# Goldbach {period_label} · {rep['slug']}",
        "",
        f"> 统计窗口：`{rep['date_start']}` ~ `{rep['date_end']}`（`{rep['timezone']}`） · "
        f"游标水位：`seq:{rep['latest_seq']}` · 上游提交：`{(rep['upstream_commit'] or 'unknown')[:12]}`",
        "> 定位：第三方只读外挂归档增量播报与收割导航（零主站入侵，最终裁决以 `goldbach-proofs` `main` 哈希与 Lean 内核为准）。",
        "",
        "## 一、核心战报",
        "",
        "| 指标 | 数值 |",
        "| --- | ---: |",
        f"| 本期新归档总数 | **{s['total_events']}** |",
        f"| 新归档证明 (`task.proved`) | **{s['proved_count']}** |",
        f"| 纯 Mathlib 可直收 (`ready`) | **{s['ready_count']}** |",
        f"| 依赖 GRH 基准 (`needs-shim`) | **{s['needs_shim_count']}** |",
        f"| 反驳告警 (`task.refuted`) | **{s['refuted_count']}** |",
        f"| 涉及研究桌 / 来源分组 / 贡献者 | {s['unique_desks']} / {s['unique_source_groups']} / {s['unique_contributors']} |",
        f"| 本期累计任务分值 | {s['total_points']} |",
    ]
    if ov.get("tasks"):
        t = ov["tasks"]
        lines.append(
            f"| 全站基线 (`goldbach.tech`) | 已证 {t.get('proved', 0):,} · 反驳 {t.get('refuted', 0):,} · "
            f"开放 {t.get('open', 0):,} · 受信模块 {ov.get('verified_imports_count', 0):,} |"
        )

    lines += ["", "## 二、反驳告警 (`task.refuted`)", ""]
    if digest["alerts"]:
        lines += [
            "| Task ID | 模块 | 研究桌 | 来源分组 | 提交 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for al in digest["alerts"]:
            sha_short = (al["commit_sha"] or "")[:10]
            lines.append(
                f"| `{al['task_id']}` | `{al['module']}` | `{al['desk']}` | `{al['source_group']}` | "
                f"[`{sha_short}`]({al['commit_url']}) |"
            )
    else:
        lines.append("本期无 `task.refuted` 反驳告警。")

    lines += ["", "## 三、按外部来源分组（可收割清单）", ""]
    if digest["by_source_group"]:
        lines += [
            "| 来源分组 | 总计 | 直收 (`ready`) | GRH (`shim`) | 反驳 | 精选任务 ID |",
            "| --- | ---: | ---: | ---: | ---: | --- |",
        ]
        for row in digest["by_source_group"][:25]:
            sample_ids = ", ".join(f"`{t}`" for t in row["task_ids"][:3])
            if len(row["task_ids"]) > 3:
                sample_ids += f" 等 {len(row['task_ids'])} 条"
            lines.append(
                f"| `{row['source_group']}` | {row['total']} | {row['ready']} | {row['needs_shim']} | "
                f"{row['refuted']} | {sample_ids} |"
            )
    else:
        lines.append("本期暂无归档事件。")

    lines += ["", "## 四、研究桌与贡献者分布", ""]
    if digest["by_desk"]:
        lines += ["| 研究桌 | 证明 | 反驳 | 直收 | GRH | 分值 |", "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for d in digest["by_desk"][:20]:
            lines.append(
                f"| `{d['desk']}` | {d['proved']} | {d['refuted']} | {d['ready']} | {d['needs_shim']} | {d['points']} |"
            )
    if digest["contributors"]:
        lines += ["", "**活跃贡献者**：" + " · ".join(f"`@{c['handle']}` ({c['count']})" for c in digest["contributors"][:12])]
    if digest["models"]:
        lines += ["", "**模型分布**：" + " · ".join(f"`{m['model']}` ({m['count']})" for m in digest["models"][:10])]

    lines += ["", "## 五、本期归档明细（最新在前）", ""]
    if digest["events"]:
        lines += [
            "| seq | 状态 | Task ID | 模块 | 贡献者 / 模型 | 分值 | 来源 |",
            "| ---: | --- | --- | --- | --- | ---: | --- |",
        ]
        for ev in digest["events"]:
            badge = {"ready": "READY", "needs_shim": "GRH-SHIM", "refuted": "REFUTED"}[ev["harvest_status"]]
            who = f"@{ev['author']}" + (f" ({ev['model']})" if ev.get("model") else "")
            src_short = (ev.get("source_group") or "").replace("|", "\\|")
            lines.append(
                f"| {ev['seq']} | **{badge}** | `{ev['task_id']}` | `{ev['module']}` | "
                f"{who} | {ev.get('points', 0)} | `{src_short}` |"
            )
    else:
        lines.append("本期暂无新增归档记录。")

    lines += [
        "",
        "---",
        "",
        "配合 [`OurGoldbachProofs/goldbach-harvest`](https://github.com/OurGoldbachProofs/goldbach-harvest) "
        "使用，先读取本仓 `data/events/latest.json` 做 2 秒短路判定，命中后再触发定向收割。",
        "",
    ]
    return "\n".join(lines)


def render_html(digest: dict[str, Any], template_path: Path) -> str:
    """Inject structured digest JSON and static fallback summary into the self-contained HTML template."""
    template = template_path.read_text(encoding="utf-8")
    rep = digest["report"]
    period_label = {"daily": "每日归档收割小报", "weekly": "每周归档收割战报", "snapshot": "归档收割快报"}.get(
        rep["period"], "归档收割小报"
    )
    title = f"Goldbach {period_label} · {rep['slug']}"
    rendered = template.replace("__TITLE__", html.escape(title, quote=True))
    rendered = rendered.replace("__REPORT_JSON__", _escape_json_for_script(digest))
    return rendered


def generate_digest_outputs(
    ledger: EventLedger,
    *,
    output_dir: Path,
    template_path: Path,
    period: str = "daily",
    date_str: str | None = None,
    slug: str | None = None,
    upstream_repo: str = DEFAULT_UPSTREAM_REPO,
    site_base: str = DEFAULT_SITE_BASE,
    window_events: int = 0,
    demo: bool = False,
) -> dict[str, Any]:
    """Build digest + poster artifacts into `output_dir` and return file paths & digest dict."""
    from .poster import render_poster_svg, try_export_png

    tz = ZoneInfo(ledger.timezone)
    target_date = date_str or _dt.datetime.now(tz).date().isoformat()
    state = ledger.load_state()

    if period == "snapshot" or window_events > 0:
        all_ev = ledger.load_all_events()
        selected = all_ev[-window_events:] if window_events > 0 else all_ev[-50:]
        if selected:
            dates = sorted({iso_to_local_date(e["occurred_at"], ledger.timezone) for e in selected})
            date_range = (dates[0], dates[-1])
        else:
            date_range = (target_date, target_date)
        report_slug = slug or f"{target_date}-snapshot"
        eff_period = "snapshot"
    else:
        window_days = date_window_for(period, target_date)
        selected = ledger.load_events_for_dates(window_days)
        date_range = (window_days[0], window_days[-1])
        report_slug = slug or (target_date if period == "daily" else f"{target_date}-weekly")
        eff_period = period

    digest = build_digest_data(
        selected,
        slug=report_slug,
        period=eff_period,
        date_str=target_date,
        date_range=date_range,
        timezone=ledger.timezone,
        upstream_repo=upstream_repo,
        site_base=site_base,
        upstream_commit=str(state.get("last_commit_sha") or ""),
        verified_imports_sha256=str(state.get("verified_imports_sha256") or ""),
        latest_seq=int(state.get("latest_seq") or 0),
        overview=state.get("overview") if isinstance(state.get("overview"), dict) else {},
        demo=demo,
    )

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{report_slug}.json"
    md_path = output_dir / f"{report_slug}.md"
    html_path = output_dir / f"{report_slug}.html"
    alerts_path = output_dir / f"{report_slug}.alerts.json"
    svg_path = output_dir / f"{report_slug}.poster.svg"
    png_path = output_dir / f"{report_slug}.poster.png"

    atomic_write_json(json_path, digest)
    atomic_write_text(md_path, render_markdown(digest))
    atomic_write_text(html_path, render_html(digest, template_path))
    atomic_write_json(
        alerts_path,
        {
            "schema_version": SCHEMA_VERSION,
            "slug": report_slug,
            "generated_at": digest["report"]["generated_at"],
            "alert_count": len(digest["alerts"]),
            "alerts": digest["alerts"],
        },
    )
    svg_text = render_poster_svg(digest)
    atomic_write_text(svg_path, svg_text)
    png_exported = try_export_png(svg_path, png_path)

    return {
        "digest": digest,
        "slug": report_slug,
        "files": {
            "json": str(json_path),
            "md": str(md_path),
            "html": str(html_path),
            "alerts": str(alerts_path),
            "poster_svg": str(svg_path),
            "poster_png": str(png_path) if png_exported else "",
        },
    }
