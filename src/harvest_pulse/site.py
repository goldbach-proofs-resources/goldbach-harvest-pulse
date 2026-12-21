"""Static GitHub Pages site builder: serves both human digests/posters and CDN `events/latest.json`."""

from __future__ import annotations

import html
import json
import shutil
from pathlib import Path
from typing import Any

from .ledger import atomic_write_text


def build_static_site(
    *,
    data_dir: Path,
    reports_dir: Path,
    output_dir: Path,
    index_template: Path,
) -> dict[str, Any]:
    """Assemble `_site/` with `index.html`, `reports/*`, and `events/*`."""
    data_dir = Path(data_dir)
    reports_dir = Path(reports_dir)
    output_dir = Path(output_dir)

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    # Prevent Jekyll from ignoring files or mangling JSON/HTML.
    atomic_write_text(output_dir / ".nojekyll", "")

    copied_events = 0
    src_events = data_dir / "events"
    dst_events = output_dir / "events"
    if src_events.is_dir():
        dst_events.mkdir(parents=True, exist_ok=True)
        for item in sorted(src_events.glob("*.json")):
            shutil.copy2(item, dst_events / item.name)
            copied_events += 1

    dst_reports = output_dir / "reports"
    dst_reports.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    if reports_dir.is_dir():
        for item in sorted(reports_dir.iterdir()):
            if item.is_file():
                shutil.copy2(item, dst_reports / item.name)
        for json_file in sorted(reports_dir.glob("*.json"), reverse=True):
            if json_file.name.endswith(".alerts.json"):
                continue
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            rep = data.get("report")
            summ = data.get("summary")
            if not isinstance(rep, dict) or not isinstance(summ, dict):
                continue
            slug = str(rep.get("slug") or json_file.stem)
            entries.append(
                {
                    "slug": slug,
                    "period": str(rep.get("period") or "daily"),
                    "date_start": str(rep.get("date_start") or ""),
                    "date_end": str(rep.get("date_end") or ""),
                    "latest_seq": int(rep.get("latest_seq") or 0),
                    "proved_count": int(summ.get("proved_count") or 0),
                    "refuted_count": int(summ.get("refuted_count") or 0),
                    "ready_count": int(summ.get("ready_count") or 0),
                    "needs_shim_count": int(summ.get("needs_shim_count") or 0),
                    "has_html": (dst_reports / f"{slug}.html").is_file(),
                    "has_md": (dst_reports / f"{slug}.md").is_file(),
                    "has_poster_svg": (dst_reports / f"{slug}.poster.svg").is_file(),
                    "has_poster_png": (dst_reports / f"{slug}.poster.png").is_file(),
                    "has_alerts": (dst_reports / f"{slug}.alerts.json").is_file(),
                }
            )

    rows_html: list[str] = []
    for e in entries:
        slug_esc = html.escape(e["slug"], quote=True)
        links: list[str] = []
        if e["has_html"]:
            links.append(f'<a href="reports/{slug_esc}.html">HTML 小报</a>')
        if e["has_poster_png"]:
            links.append(f'<a href="reports/{slug_esc}.poster.png">海报 PNG</a>')
        if e["has_poster_svg"]:
            links.append(f'<a href="reports/{slug_esc}.poster.svg">海报 SVG</a>')
        if e["has_md"]:
            links.append(f'<a href="reports/{slug_esc}.md">Markdown</a>')
        links.append(f'<a href="reports/{slug_esc}.json">JSON</a>')
        if e["has_alerts"]:
            links.append(f'<a href="reports/{slug_esc}.alerts.json">告警</a>')
        alert_badge = (
            f'<span class="pill danger">{e["refuted_count"]} 反驳</span>'
            if e["refuted_count"]
            else '<span class="pill ok">0 反驳</span>'
        )
        rows_html.append(
            "<tr>"
            f"<td><code>{slug_esc}</code></td>"
            f"<td>{html.escape(e['period'])}</td>"
            f"<td><strong>{e['proved_count']}</strong> 证明（{e['ready_count']} 直收 / {e['needs_shim_count']} GRH）</td>"
            f"<td>{alert_badge}</td>"
            f"<td>{' · '.join(links)}</td>"
            "</tr>"
        )
    if not rows_html:
        rows_html.append('<tr><td colspan="5" class="muted">尚未生成报告，请先运行 <code>python3 pulse.py digest</code>。</td></tr>')

    latest_banner = (
        f'<a class="btn" href="reports/{html.escape(entries[0]["slug"], quote=True)}.html">查看最新小报 ({html.escape(entries[0]["slug"])})</a>'
        if entries and entries[0]["has_html"]
        else ""
    )
    template = index_template.read_text(encoding="utf-8")
    rendered = template.replace("__LATEST_BUTTON__", latest_banner)
    rendered = rendered.replace("__REPORT_ROWS__", "\n".join(rows_html))
    atomic_write_text(output_dir / "index.html", rendered)

    return {
        "output_dir": str(output_dir),
        "reports_indexed": len(entries),
        "event_files_copied": copied_events,
    }
