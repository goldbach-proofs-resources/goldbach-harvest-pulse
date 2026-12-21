"""Offline deterministic demo fixture covering proved (ready + GRH shim) and refuted events."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .digest import generate_digest_outputs
from .feed import write_latest_feed
from .ledger import EventLedger
from .site import build_static_site
from .sources import DEFAULT_UPSTREAM_REPO, RawArchiveCandidate, SyncBatch


def run_demo(
    *,
    output_dir: Path,
    report_template: Path,
    index_template: Path,
) -> dict[str, Any]:
    """Execute the full ingest -> feed -> digest -> poster -> site pipeline offline."""
    output_dir = Path(output_dir)
    data_dir = output_dir / "data"
    reports_dir = output_dir / "reports"
    site_dir = output_dir / "site"

    candidates = [
        RawArchiveCandidate(
            task_id="L-buchstab-demo-sieve-weight",
            event_type="task.proved",
            occurred_at="2026-12-21T03:15:00Z",
            desk="goldbach",
            route_id="buchstab-2d",
            module="Conjectures.Goldbach.BuchstabDemoSieveWeight",
            entry_file="lean/Conjectures/Goldbach/BuchstabDemoSieveWeight.lean",
            entry_sha256="1" * 64,
            statement_sha256="a" * 64,
            commit_sha="10" * 20,
            source="https://github.com/Visio-Vanitas/buchstab-switching/blob/main/Sieve/Weight.lean",
            author="zcxiaobao",
            model="gpt-6",
            harness="codex",
            points=18,
            needs_shim=False,
            grh_imports=[],
            conjectures_imports=["Conjectures.Goldbach.PrimeWeightBasics"],
            plain_statement_zh="建立二维 Buchstab 筛权正性下界与模 30030 轮模剩余类转移引理。",
            kind="verify_proof",
        ),
        RawArchiveCandidate(
            task_id="L-goldbach-demo-grh-minor",
            event_type="task.proved",
            occurred_at="2026-12-21T06:40:00Z",
            desk="goldbach",
            route_id="grh-minor-arcs",
            module="Conjectures.Goldbach.DemoGrhMinorBound",
            entry_file="lean/Conjectures/Goldbach/DemoGrhMinorBound.lean",
            entry_sha256="2" * 64,
            statement_sha256="b" * 64,
            commit_sha="20" * 20,
            source="https://github.com/OurGoldbachProofs/fi-prime-plus-p6",
            author="quietsmile",
            model="gpt-6.3-astra",
            harness="codex",
            points=34,
            needs_shim=True,
            grh_imports=["Main", "Lib.ExplicitFormula"],
            conjectures_imports=[],
            plain_statement_zh="在 Dirichlet GRH 基准下证明短窗次弧指数和平方均值上界。",
            kind="verify_proof",
        ),
        RawArchiveCandidate(
            task_id="L-bsd-demo-closure-expect-mem",
            event_type="task.proved",
            occurred_at="2026-12-21T09:20:00Z",
            desk="bsd",
            route_id="analytic-rank",
            module="Conjectures.Bsd.DemoClosureExpectMem",
            entry_file="lean/Conjectures/Bsd/DemoClosureExpectMem.lean",
            entry_sha256="3" * 64,
            statement_sha256="c" * 64,
            commit_sha="30" * 20,
            source="OpenAI math family 386 (openai/math@25d68c071b48, Apache-2.0)",
            author="okxdmml",
            model="gpt-6",
            harness="codex",
            points=12,
            needs_shim=False,
            grh_imports=[],
            conjectures_imports=[],
            plain_statement_zh="证明有限非空指标集上凸集取值函数的均匀期望仍落于该凸集中。",
            kind="verify_proof",
        ),
        RawArchiveCandidate(
            task_id="L-erdos-demo-false-bound",
            event_type="task.refuted",
            occurred_at="2026-12-21T11:05:00Z",
            desk="erdos",
            route_id="smooth-triples",
            module="Conjectures.Erdos.DemoFalseBoundRefute",
            entry_file="lean/Conjectures/Erdos/DemoFalseBoundRefute.lean",
            entry_sha256="4" * 64,
            statement_sha256="d" * 64,
            commit_sha="40" * 20,
            source="https://github.com/OurGoldbachProofs/erdos-p953",
            author="Cediric",
            model="claude-opus-4",
            harness="claude-code",
            points=25,
            needs_shim=False,
            grh_imports=[],
            conjectures_imports=[],
            plain_statement_zh="构造显式反例反驳原平滑三元组密度常数上界。",
            kind="verify_refute",
        ),
    ]

    batch = SyncBatch(
        not_modified=False,
        head_commit="40" * 20,
        head_etag='"demo-etag-v1"',
        candidates=candidates,
        overview={
            "tasks": {"proved": 16407, "refuted": 647, "open": 3581, "closed": 1198},
            "verified_imports_count": 88537,
        },
        verified_imports_sha256="e" * 64,
        verified_imports_cdn_url="https://static.goldbach.tech/assets/site/prod/verified-imports/v1/demo.json",
    )

    ledger = EventLedger(data_dir)
    state, added = ledger.ingest_batch(batch, now_iso="2026-12-21T12:00:00Z")
    latest_path = write_latest_feed(
        ledger,
        upstream_repo=DEFAULT_UPSTREAM_REPO,
        generated_at="2026-12-21T12:00:00Z",
    )
    digest_out = generate_digest_outputs(
        ledger,
        output_dir=reports_dir,
        template_path=report_template,
        period="daily",
        date_str="2026-12-21",
        demo=True,
    )
    site_out = build_static_site(
        data_dir=data_dir,
        reports_dir=reports_dir,
        output_dir=site_dir,
        index_template=index_template,
    )
    return {
        "added": len(added),
        "latest_seq": state["latest_seq"],
        "latest_feed": str(latest_path),
        "digest_files": digest_out["files"],
        "site": site_out,
    }
