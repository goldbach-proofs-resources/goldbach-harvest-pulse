"""Zero-dependency vertical SVG battle-report poster renderer (with optional PNG export).

Uses the exact ProofMesh / Goldbach community palette:
- Header / Footer: #14241e (deep forest), #f4efdf (warm cream ink)
- Canvas:          #f6f4ed (parchment)
- Card:            #fffdf8 with #dad9cc hairline border
- Accents:         #204136 (emerald), #2e614d (ready green), #8c6b2d (gold/GRH), #a73e24 (crimson alert)
"""

from __future__ import annotations

import html
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

FONT_STACK = (
    "'Noto Sans CJK SC', 'PingFang SC', 'Microsoft YaHei UI', 'Segoe UI', "
    "'WenQuanYi Micro Hei', system-ui, sans-serif"
)
MONO_STACK = "'JetBrains Mono', 'Cascadia Mono', 'SFMono-Regular', Consolas, monospace"


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def truncate_display(text: str, max_cols: int) -> str:
    """Truncate mixed CJK/ASCII text cleanly by visual column width."""
    clean = " ".join((text or "").split())
    cols = 0
    out: list[str] = []
    for ch in clean:
        w = _char_width(ch)
        if cols + w > max_cols - 1:
            return "".join(out).rstrip() + "…"
        out.append(ch)
        cols += w
    return "".join(out)


def _pretty_source_label(group: str, max_cols: int = 34) -> str:
    label = group or "unclassified"
    if label.startswith("github.com/"):
        label = label[len("github.com/") :]
    elif label.startswith("repo:"):
        label = label[len("repo:") :]
    if len(label) <= max_cols:
        return label
    if "/" in label:
        owner, repo = label.split("/", 1)
        # Preserve the distinctive repository name when owner is long.
        tail = truncate_display(repo, max_cols - 6)
        head_budget = max(4, max_cols - len(tail) - 2)
        return truncate_display(owner, head_budget) + "/" + tail
    return truncate_display(label, max_cols)


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def render_poster_svg(digest: dict[str, Any]) -> str:
    """Render a self-contained 1080px-wide vertical battle-report poster in pure SVG."""
    rep = digest["report"]
    s = digest["summary"]
    ov = digest.get("overview") or {}
    alerts = digest.get("alerts") or []
    sources = (digest.get("by_source_group") or [])[:5]
    highlights = (digest.get("events") or [])[:6]
    contribs = (digest.get("contributors") or [])[:5]

    period_zh = {
        "daily": "每日归档收割小报",
        "weekly": "每周归档收割战报",
        "snapshot": "社区归档收割快报",
    }.get(rep.get("period", "daily"), "归档收割小报")

    W = 1080
    PAD = 48
    CARD_W = W - 2 * PAD

    parts: list[str] = []
    y = 0

    # --- 1. Top Header Banner ---
    HEADER_H = 224
    date_label = (
        rep["date_start"]
        if rep["date_start"] == rep["date_end"]
        else f"{rep['date_start']} — {rep['date_end']}"
    )
    ov_tasks = ov.get("tasks") if isinstance(ov.get("tasks"), dict) else {}
    baseline_text = (
        f"全站基线 · 已证 {ov_tasks.get('proved', 0):,} · 反驳 {ov_tasks.get('refuted', 0):,} · "
        f"开放 {ov_tasks.get('open', 0):,} · 受信模块 {ov.get('verified_imports_count', 0):,}"
        if ov_tasks
        else f"上游仓库 {rep['upstream_repo']} · 游标 seq:{rep['latest_seq']}"
    )
    demo_badge = (
        '<rect x="850" y="36" width="182" height="32" rx="16" fill="#8c6b2d"/>'
        '<text x="941" y="57" text-anchor="middle" fill="#fffdf8" font-size="15" font-weight="700">OFFLINE DEMO</text>'
        if rep.get("demo")
        else (
            '<rect x="822" y="36" width="210" height="32" rx="16" fill="#204136" stroke="#8c6b2d" stroke-width="1.2"/>'
            f'<text x="927" y="57" text-anchor="middle" fill="#f4efdf" font-size="14" font-weight="600">'
            f'seq:{_esc(rep["latest_seq"])} · {_esc((rep["upstream_commit"] or "local")[:8])}</text>'
        )
    )
    parts.append(
        f"""
  <rect x="0" y="0" width="{W}" height="{HEADER_H}" fill="#14241e"/>
  <rect x="0" y="{HEADER_H - 5}" width="{W}" height="5" fill="#8c6b2d"/>
  <text x="{PAD}" y="58" fill="#c7b27c" font-size="16" font-weight="700" letter-spacing="2">GOLDBACH HARVEST PULSE · 第三方归档播报</text>
  {demo_badge}
  <text x="{PAD}" y="118" fill="#f4efdf" font-size="40" font-weight="800">{_esc(period_zh)}</text>
  <text x="{PAD}" y="156" fill="#d7d4c6" font-size="20" font-weight="500">统计窗口：{_esc(date_label)}（{_esc(rep['timezone'])}）</text>
  <text x="{PAD}" y="192" fill="#9fb5aa" font-size="15" font-family="{MONO_STACK}">{_esc(truncate_display(baseline_text, 92))}</text>
"""
    )
    y = HEADER_H + 32

    # --- 2. Four KPI Tiles ---
    TILE_GAP = 18
    TILE_W = (CARD_W - 3 * TILE_GAP) // 4
    TILE_H = 122
    kpis = [
        ("新归档证明", str(s["proved_count"]), "task.proved", "#204136", "#fffdf8", "#e8f1ea"),
        ("纯 Mathlib 直收", str(s["ready_count"]), "零 GRH 依赖", "#2e614d", "#fffdf8", "#e8f1ea"),
        ("需 GRH 适配桥", str(s["needs_shim_count"]), "needs-shim", "#8c6b2d", "#fffdf8", "#f7efd9"),
        (
            "反驳告警",
            str(s["refuted_count"]),
            "task.refuted" if s["refuted_count"] else "本期零反驳",
            "#a73e24" if s["refuted_count"] else "#2e614d",
            "#faeee4" if s["refuted_count"] else "#fffdf8",
            "#faeee4" if s["refuted_count"] else "#e8f1ea",
        ),
    ]
    for idx, (label, val, sub, accent, bg, pill_bg) in enumerate(kpis):
        tx = PAD + idx * (TILE_W + TILE_GAP)
        parts.append(
            f"""
  <rect x="{tx}" y="{y}" width="{TILE_W}" height="{TILE_H}" rx="12" fill="{bg}" stroke="#dad9cc" stroke-width="1.5"/>
  <rect x="{tx}" y="{y}" width="{TILE_W}" height="6" rx="3" fill="{accent}"/>
  <text x="{tx + 20}" y="{y + 36}" fill="#58625a" font-size="16" font-weight="600">{_esc(label)}</text>
  <text x="{tx + 20}" y="{y + 84}" fill="{accent}" font-size="42" font-weight="800" font-family="{MONO_STACK}">{_esc(val)}</text>
  <rect x="{tx + 20}" y="{y + 94}" width="128" height="20" rx="10" fill="{pill_bg}"/>
  <text x="{tx + 30}" y="{y + 109}" fill="{accent}" font-size="12" font-weight="600">{_esc(sub)}</text>
"""
        )
    y += TILE_H + 24

    # --- 3. Refuted Alert Strip ---
    if alerts:
        shown_alerts = alerts[:3]
        ALERT_H = 68 + len(shown_alerts) * 34
        parts.append(
            f"""
  <rect x="{PAD}" y="{y}" width="{CARD_W}" height="{ALERT_H}" rx="12" fill="#faeee4" stroke="#a73e24" stroke-width="1.5"/>
  <rect x="{PAD}" y="{y}" width="8" height="{ALERT_H}" rx="4" fill="#a73e24"/>
  <text x="{PAD + 26}" y="{y + 34}" fill="#a73e24" font-size="19" font-weight="800">⚠ 反驳告警（共 {len(alerts)} 条 task.refuted — 已收割仓库请立即复核）</text>
"""
        )
        for i, al in enumerate(shown_alerts):
            ay = y + 66 + i * 32
            line = f"{al['task_id']}  ·  {al['module']}  ({al['source_group']})"
            parts.append(
                f'  <text x="{PAD + 26}" y="{ay}" fill="#5a1e10" font-size="15" font-family="{MONO_STACK}">• {_esc(truncate_display(line, 76))}</text>'
            )
        y += ALERT_H + 24
    else:
        STRIP_H = 54
        parts.append(
            f"""
  <rect x="{PAD}" y="{y}" width="{CARD_W}" height="{STRIP_H}" rx="10" fill="#e8f1ea" stroke="#2e614d" stroke-width="1"/>
  <text x="{PAD + 22}" y="{y + 33}" fill="#2e614d" font-size="16" font-weight="700">✓ 本期零反驳告警 · 涉及 {s['unique_desks']} 个研究桌 · {s['unique_source_groups']} 个来源分组 · {s['unique_contributors']} 位贡献者 · 共 {s['total_points']} 分</text>
"""
        )
        y += STRIP_H + 24

    # --- 4. Top Source Groups Bar Chart ---
    BAR_CARD_H = 84 + max(1, len(sources)) * 46
    parts.append(
        f"""
  <rect x="{PAD}" y="{y}" width="{CARD_W}" height="{BAR_CARD_H}" rx="12" fill="#fffdf8" stroke="#dad9cc" stroke-width="1.5"/>
  <text x="{PAD + 24}" y="{y + 38}" fill="#17231e" font-size="21" font-weight="800">可收割来源分组 Top {len(sources) or 1}</text>
  <text x="{PAD + CARD_W - 24}" y="{y + 38}" text-anchor="end" fill="#58625a" font-size="14">绿色=纯Mathlib直收 · 金色=GRH · 红色=反驳</text>
  <line x1="{PAD + 24}" y1="{y + 52}" x2="{PAD + CARD_W - 24}" y2="{y + 52}" stroke="#ecece1" stroke-width="1.5"/>
"""
    )
    if sources:
        max_total = max(r["total"] for r in sources) or 1
        bar_x = PAD + 340
        bar_max_w = CARD_W - 440
        for idx, row in enumerate(sources):
            ry = y + 84 + idx * 46
            label = _pretty_source_label(row["source_group"], 33)
            total_w = max(8, int(bar_max_w * (row["total"] / max_total)))
            ready_w = int(total_w * (row["ready"] / row["total"])) if row["total"] else 0
            shim_w = int(total_w * (row["needs_shim"] / row["total"])) if row["total"] else 0
            ref_w = max(0, total_w - ready_w - shim_w)
            parts.append(
                f'  <text x="{PAD + 24}" y="{ry + 16}" fill="#17231e" font-size="15" font-weight="600" font-family="{MONO_STACK}">{_esc(label)}</text>'
            )
            parts.append(
                f'  <rect x="{bar_x}" y="{ry}" width="{bar_max_w}" height="22" rx="6" fill="#ecece1"/>'
            )
            cur_x = bar_x
            if ready_w > 0:
                parts.append(f'  <rect x="{cur_x}" y="{ry}" width="{ready_w}" height="22" rx="4" fill="#2e614d"/>')
                cur_x += ready_w
            if shim_w > 0:
                parts.append(f'  <rect x="{cur_x}" y="{ry}" width="{shim_w}" height="22" rx="4" fill="#8c6b2d"/>')
                cur_x += shim_w
            if ref_w > 0:
                parts.append(f'  <rect x="{cur_x}" y="{ry}" width="{ref_w}" height="22" rx="4" fill="#a73e24"/>')
            parts.append(
                f'  <text x="{PAD + CARD_W - 24}" y="{ry + 16}" text-anchor="end" fill="#204136" font-size="15" font-weight="700" font-family="{MONO_STACK}">{row["total"]} 条</text>'
            )
    else:
        parts.append(
            f'  <text x="{PAD + 24}" y="{y + 92}" fill="#58625a" font-size="16">本期暂无新增归档记录。</text>'
        )
    y += BAR_CARD_H + 24

    # --- 5. Highlighted Archived Lemmas ---
    ROW_H = 84
    HL_CARD_H = 82 + max(1, len(highlights)) * ROW_H
    parts.append(
        f"""
  <rect x="{PAD}" y="{y}" width="{CARD_W}" height="{HL_CARD_H}" rx="12" fill="#fffdf8" stroke="#dad9cc" stroke-width="1.5"/>
  <text x="{PAD + 24}" y="{y + 38}" fill="#17231e" font-size="21" font-weight="800">最新归档引理精选（展示 {len(highlights)} / {s['total_events']} 条）</text>
  <text x="{PAD + CARD_W - 24}" y="{y + 38}" text-anchor="end" fill="#58625a" font-size="14">完整清单与收割命令见离线 HTML 小报</text>
  <line x1="{PAD + 24}" y1="{y + 52}" x2="{PAD + CARD_W - 24}" y2="{y + 52}" stroke="#ecece1" stroke-width="1.5"/>
"""
    )
    if highlights:
        for idx, ev in enumerate(highlights):
            ey = y + 68 + idx * ROW_H
            status = ev.get("harvest_status", "ready")
            if status == "refuted":
                pill_bg, pill_fg, pill_txt = "#faeee4", "#a73e24", "REFUTED"
            elif status == "needs_shim":
                pill_bg, pill_fg, pill_txt = "#f7efd9", "#8c6b2d", "GRH SHIM"
            else:
                pill_bg, pill_fg, pill_txt = "#e8f1ea", "#2e614d", "READY"
            raw_mod = str(ev.get("module") or ev.get("task_id") or "")
            if raw_mod.startswith("Conjectures."):
                raw_mod = raw_mod[len("Conjectures.") :]
            mod_short = truncate_display(raw_mod, 42)
            meta_line = (
                f"#{ev['seq']} @{ev.get('author') or 'unknown'}"
                + (f" · {ev['model']}" if ev.get("model") else "")
                + (f" · +{ev['points']}pt" if ev.get("points") else "")
            )
            desc = truncate_display(
                ev.get("plain_statement_zh") or ev.get("source") or ev.get("entry_file") or "",
                76,
            )
            if idx > 0:
                parts.append(
                    f'  <line x1="{PAD + 24}" y1="{ey - 6}" x2="{PAD + CARD_W - 24}" y2="{ey - 6}" stroke="#ecece1" stroke-width="1"/>'
                )
            parts.append(
                f"""
  <rect x="{PAD + 24}" y="{ey + 4}" width="92" height="24" rx="12" fill="{pill_bg}"/>
  <text x="{PAD + 70}" y="{ey + 20}" text-anchor="middle" fill="{pill_fg}" font-size="12" font-weight="800" font-family="{MONO_STACK}">{pill_txt}</text>
  <text x="{PAD + 128}" y="{ey + 22}" fill="#17231e" font-size="15" font-weight="700" font-family="{MONO_STACK}">{_esc(mod_short)}</text>
  <text x="{PAD + CARD_W - 24}" y="{ey + 22}" text-anchor="end" fill="#58625a" font-size="13" font-family="{MONO_STACK}">{_esc(truncate_display(meta_line, 34))}</text>
  <text x="{PAD + 24}" y="{ey + 54}" fill="#58625a" font-size="14">{_esc(desc)}</text>
"""
            )
    else:
        parts.append(
            f'  <text x="{PAD + 24}" y="{y + 104}" fill="#58625a" font-size="16">本统计窗口内暂无新归档引理。</text>'
        )
    y += HL_CARD_H + 20

    # --- 6. Contributors Strip (optional compact line) ---
    if contribs:
        C_H = 54
        contrib_line = "本期活跃贡献者：" + "   ".join(f"@{c['handle']} ({c['count']})" for c in contribs)
        parts.append(
            f"""
  <rect x="{PAD}" y="{y}" width="{CARD_W}" height="{C_H}" rx="10" fill="#ecece1"/>
  <text x="{PAD + 22}" y="{y + 33}" fill="#204136" font-size="15" font-weight="600">{_esc(truncate_display(contrib_line, 86))}</text>
"""
        )
        y += C_H + 24

    # --- 7. Footer ---
    FOOTER_H = 88
    TOTAL_H = y + FOOTER_H
    parts.append(
        f"""
  <rect x="0" y="{y}" width="{W}" height="{FOOTER_H}" fill="#14241e"/>
  <text x="{PAD}" y="{y + 36}" fill="#f4efdf" font-size="16" font-weight="700">配合 OurGoldbachProofs/goldbach-harvest 自动收割 · 静态增量源 data/events/latest.json</text>
  <text x="{PAD}" y="{y + 64}" fill="#9fb5aa" font-size="13" font-family="{MONO_STACK}">goldbach.tech · 生成时间 {_esc(rep['generated_at'])} · 只读外挂，不改主站与 CI</text>
"""
    )

    body = "\n".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{TOTAL_H}" '
        f'viewBox="0 0 {W} {TOTAL_H}" role="img" aria-label="Goldbach Harvest Pulse Poster">\n'
        f'  <style>text {{ font-family: {FONT_STACK}; }}</style>\n'
        f'  <rect x="0" y="0" width="{W}" height="{TOTAL_H}" fill="#f6f4ed"/>\n'
        f"{body}\n"
        "</svg>\n"
    )


def try_export_png(svg_path: Path, png_path: Path) -> bool:
    """Convert poster SVG to PNG when `rsvg-convert` is available (e.g. GitHub Actions)."""
    converter = shutil.which("rsvg-convert")
    if not converter:
        return False
    proc = subprocess.run(
        [converter, "--format=png", "--output", str(png_path), str(svg_path)],
        capture_output=True,
        timeout=60,
    )
    return proc.returncode == 0 and png_path.is_file() and png_path.stat().st_size > 0
