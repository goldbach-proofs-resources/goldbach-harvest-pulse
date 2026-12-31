"""Comprehensive offline unit tests for goldbach-harvest-pulse."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harvest_pulse.demo import run_demo
from harvest_pulse.digest import generate_digest_outputs
from harvest_pulse.feed import build_latest_feed, filter_feed_since, write_latest_feed
from harvest_pulse.ledger import EventLedger
from harvest_pulse.poster import render_poster_svg
from harvest_pulse.schema import (
    SchemaError,
    analyze_lean_imports,
    classify_source_group,
    deterministic_event_id,
    validate_event,
    validate_feed,
)
from harvest_pulse.sources import (
    PublicGitAndApiSource,
    RawArchiveCandidate,
    ReadOnlySqliteSource,
    SyncBatch,
    parse_atom_commits,
    parse_commit_metadata,
    parse_patch_commit,
)


SAMPLE_PATCH = """\
From 5495d5fe2d5721247b7c92f4734ae27733aa5b9d Mon Sep 17 00:00:00 2001
From: zcxiaobao <22274289+zcxiaobao@users.noreply.github.com>
Date: Mon, 21 Dec 2026 21:19:36 +0800
Subject: [PATCH] Verify L-bsd-closure-expect-mem
 (Conjectures.Bsd.ClosureExpectMem)

CI-Job: job_bea166d4a61f2f1f2eafd02b
Kind: verify_proof
Contributor: @zcxiaobao
Model: gpt-6
Harness: codex (unknown)
---
 lean/Conjectures/Bsd/ClosureExpectMem.lean | 4 ++++
 1 file changed, 4 insertions(+)

diff --git a/lean/Conjectures/Bsd/ClosureExpectMem.lean b/lean/Conjectures/Bsd/ClosureExpectMem.lean
new file mode 100644
index 0000000..e3b9f0b
--- /dev/null
+++ b/lean/Conjectures/Bsd/ClosureExpectMem.lean
@@ -0,0 +1,4 @@
+import Mathlib
+import Conjectures.Bsd.BaseHelper
+-- import Main (comment must not trigger GRH)
+theorem Conjectures.Bsd.ClosureExpectMem : True := trivial
-- 
2.43.0
"""

SAMPLE_ATOM = b"""\
<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Grit::Commit/83c9a325e9320000000000000000000000000001</id>
    <updated>2026-12-21T13:19:47Z</updated>
    <title>Merge pull request #13112 from CGandGameEngineLearner/ci-v4/merge-train</title>
    <author><name>goldbach-proof-ci</name></author>
  </entry>
  <entry>
    <id>tag:github.com,2008:Grit::Commit/5495d5fe2d5721247b7c92f4734ae27733aa5b9d</id>
    <updated>2026-12-21T13:19:36Z</updated>
    <title>Verify L-bsd-closure-expect-mem (Conjectures.Bsd.ClosureExpectMem)</title>
    <author><name>zcxiaobao</name></author>
  </entry>
</feed>
"""


def ingest_times(ledger: EventLedger, times: list[str]) -> None:
    candidates = [
        RawArchiveCandidate(
            task_id=f"L-test-{i}", event_type="task.proved", occurred_at=stamp,
            desk="test", route_id="r", module="Conjectures.Test",
            entry_file="lean/Conjectures/Test.lean", entry_sha256="a" * 64,
            statement_sha256="b" * 64, commit_sha=f"{i:040x}", source="",
        )
        for i, stamp in enumerate(times, start=1)
    ]
    ledger.ingest_batch(SyncBatch(False, candidates[-1].commit_sha, "", candidates, {}, "", ""))


class HarvestPulseTests(unittest.TestCase):
    def test_parse_commit_metadata_and_patch(self) -> None:
        parsed = parse_patch_commit(SAMPLE_PATCH)
        self.assertEqual(parsed["author"], "zcxiaobao")
        self.assertEqual(parsed["occurred_at"], "2026-12-21T13:19:36Z")
        meta = parse_commit_metadata(parsed["message"])
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["task_id"], "L-bsd-closure-expect-mem")
        self.assertEqual(meta["module"], "Conjectures.Bsd.ClosureExpectMem")
        self.assertEqual(meta["contributor"], "zcxiaobao")
        self.assertEqual(meta["model"], "gpt-6")
        self.assertEqual(meta["harness"], "codex")
        self.assertEqual(meta["kind"], "verify_proof")
        self.assertIn("lean/Conjectures/Bsd/ClosureExpectMem.lean", parsed["lean_files"])

        lean_src = parsed["lean_files"]["lean/Conjectures/Bsd/ClosureExpectMem.lean"]
        imp = analyze_lean_imports(lean_src)
        self.assertFalse(imp["needs_shim"])
        self.assertEqual(imp["conjectures_imports"], ["Conjectures.Bsd.BaseHelper"])

        self.assertIsNone(parse_commit_metadata("Merge pull request #13112 from org/branch"))

    def test_lean_import_comment_and_string_stripping(self) -> None:
        src = """
        -- import Main
        /- nested /- import Statements -/ import Lib.Fake -/
        def s := "import New.Fake"
        import Mathlib
        import Lib.ExplicitFormula
        import Conjectures.Goldbach.Alpha
        """
        imp = analyze_lean_imports(src)
        self.assertTrue(imp["needs_shim"])
        self.assertEqual(imp["grh_imports"], ["Lib.ExplicitFormula"])
        self.assertEqual(imp["conjectures_imports"], ["Conjectures.Goldbach.Alpha"])

    def test_source_group_classification(self) -> None:
        self.assertEqual(
            classify_source_group("https://github.com/Visio-Vanitas/buchstab-switching/blob/main/a.lean"),
            "github.com/visio-vanitas/buchstab-switching",
        )
        self.assertEqual(
            classify_source_group("OpenAI math family 386 (openai/math@25d68c071b48, Apache-2.0)"),
            "repo:openai/math",
        )
        self.assertEqual(
            classify_source_group("See arXiv:2508.16400v2 Section 3"),
            "arxiv:2508.16400v2",
        )
        self.assertEqual(
            classify_source_group("https://www.goldbach.tech/problems/triangle-log-saving/api/task?lemma=L-1", "triangle-log-saving"),
            "desk:triangle-log-saving",
        )
        self.assertEqual(classify_source_group("", "goldbach"), "desk:goldbach")

    def test_atom_parser(self) -> None:
        entries = parse_atom_commits(SAMPLE_ATOM)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1]["sha"], "5495d5fe2d5721247b7c92f4734ae27733aa5b9d")
        self.assertEqual(entries[1]["author"], "zcxiaobao")

    def test_public_source_etag_304_short_circuit(self) -> None:
        calls: list[str] = []

        def fake_req(url: str, **kwargs: Any):
            calls.append(url)
            if "/commits?sha=main&per_page=1" in url:
                self.assertEqual(kwargs["headers"].get("If-None-Match"), '"etag-1"')
                return 304, {"etag": '"etag-1"'}, b""
            raise AssertionError(f"unexpected request: {url}")

        src = PublicGitAndApiSource(request_fn=fake_req, request_delay_s=0)
        batch = src.fetch_batch(last_commit_sha="a" * 40, last_etag='"etag-1"')
        self.assertTrue(batch.not_modified)
        self.assertEqual(batch.candidates, [])
        self.assertEqual(len(calls), 1)

    def test_public_source_fallback_atom_and_refuted_and_visibility_filter(self) -> None:
        sha_proved = "5495d5fe2d5721247b7c92f4734ae27733aa5b9d"
        sha_refuted = "6495d5fe2d5721247b7c92f4734ae27733aa5b9e"
        sha_private = "7495d5fe2d5721247b7c92f4734ae27733aa5b9f"
        atom = f"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>tag:github.com,2008:Grit::Commit/{sha_private}</id>
            <updated>2026-12-21T13:21:00Z</updated>
            <title>Verify L-private-1 (Conjectures.Test.Priv)</title>
            <author><name>alice</name></author>
          </entry>
          <entry>
            <id>tag:github.com,2008:Grit::Commit/{sha_refuted}</id>
            <updated>2026-12-21T13:20:00Z</updated>
            <title>Verify L-refuted-1 (Conjectures.Test.BadRefute)</title>
            <author><name>bob</name></author>
          </entry>
          <entry>
            <id>tag:github.com,2008:Grit::Commit/{sha_proved}</id>
            <updated>2026-12-21T13:19:36Z</updated>
            <title>Verify L-bsd-closure-expect-mem (Conjectures.Bsd.ClosureExpectMem)</title>
            <author><name>zcxiaobao</name></author>
          </entry>
        </feed>
        """.encode("utf-8")

        vi_sha = "f" * 64

        def fake_req(url: str, **kwargs: Any):
            if "api.github.com" in url:
                return 403, {}, b'{"message":"API rate limit exceeded"}'
            if url.endswith("/commits/main.atom"):
                return 200, {"etag": '"atom-e1"'}, atom
            if url.endswith(f"/commit/{sha_proved}.patch"):
                return 200, {}, SAMPLE_PATCH.encode("utf-8")
            if url.endswith(f"/commit/{sha_refuted}.patch"):
                patch = (
                    f"From {sha_refuted} Mon Sep 17 00:00:00 2001\n"
                    "From: bob <bob@example.com>\n"
                    "Date: Mon, 21 Dec 2026 21:20:00 +0800\n"
                    "Subject: [PATCH] Verify L-refuted-1 (Conjectures.Test.BadRefute)\n\n"
                    "Kind: verify_refute\nContributor: @bob\nModel: gpt-6\n---\n"
                    "diff --git a/lean/Conjectures/Test/BadRefute.lean b/lean/Conjectures/Test/BadRefute.lean\n"
                    "+++ b/lean/Conjectures/Test/BadRefute.lean\n@@ -0,0 +1,2 @@\n+import Mathlib\n+theorem x : True := trivial\n"
                )
                return 200, {}, patch.encode("utf-8")
            if url.endswith(f"/commit/{sha_private}.patch"):
                patch = (
                    f"From {sha_private} Mon Sep 17 00:00:00 2001\n"
                    "From: alice <a@example.com>\n"
                    "Date: Mon, 21 Dec 2026 21:21:00 +0800\n"
                    "Subject: [PATCH] Verify L-private-1 (Conjectures.Test.Priv)\n\n---\n"
                )
                return 200, {}, patch.encode("utf-8")
            if url.endswith("/api/v1/overview"):
                return 200, {}, json.dumps({"tasks": {"proved": 100, "refuted": 5, "open": 20}, "verified_imports_count": 500}).encode()
            if url.endswith("/verified-imports.json"):
                return 302, {"location": f"https://static.goldbach.tech/v1/{vi_sha}.json"}, b""
            if url.endswith("/api/v1/tasks/L-bsd-closure-expect-mem"):
                return 200, {}, json.dumps(
                    {
                        "id": "L-bsd-closure-expect-mem",
                        "desk": "bsd",
                        "route_id": "analytic-rank",
                        "status": "proved",
                        "visibility": "public",
                        "source": "https://github.com/OurGoldbachProofs/demo-repo",
                        "statement_sha256": "1" * 64,
                        "points": 12,
                        "verified_proof": {
                            "module": "Conjectures.Bsd.ClosureExpectMem",
                            "entry_file": "lean/Conjectures/Bsd/ClosureExpectMem.lean",
                            "entry_sha256": "2" * 64,
                        },
                    }
                ).encode()
            if url.endswith("/api/v1/tasks/L-refuted-1"):
                return 200, {}, json.dumps(
                    {
                        "id": "L-refuted-1",
                        "desk": "erdos",
                        "route_id": "r1",
                        "status": "refuted",
                        "visibility": "public",
                        "source": "https://github.com/OurGoldbachProofs/demo-repo",
                        "statement_sha256": "3" * 64,
                        "points": 20,
                        "verified_proof": {
                            "module": "Conjectures.Test.BadRefute",
                            "entry_file": "lean/Conjectures/Test/BadRefute.lean",
                            "entry_sha256": "4" * 64,
                        },
                    }
                ).encode()
            if url.endswith("/api/v1/tasks/L-private-1"):
                return 200, {}, json.dumps(
                    {
                        "id": "L-private-1",
                        "desk": "goldbach",
                        "route_id": "r2",
                        "status": "proved",
                        "visibility": "reserve",
                        "source": "secret",
                    }
                ).encode()
            return 404, {}, b""

        src = PublicGitAndApiSource(request_fn=fake_req, request_delay_s=0)
        batch = src.fetch_batch()
        self.assertFalse(batch.not_modified)
        self.assertEqual(batch.verified_imports_sha256, vi_sha)
        # Private task is filtered out; proved comes first, refuted comes second in chronological order.
        self.assertEqual([c.task_id for c in batch.candidates], ["L-bsd-closure-expect-mem", "L-refuted-1"])
        self.assertEqual(batch.candidates[0].event_type, "task.proved")
        self.assertEqual(batch.candidates[1].event_type, "task.refuted")

    def test_ledger_monotonic_seq_dedup_and_fast_matcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = EventLedger(Path(tmp) / "data")
            c1 = RawArchiveCandidate(
                task_id="L-1",
                event_type="task.proved",
                occurred_at="2026-12-21T02:00:00Z",
                desk="goldbach",
                route_id="r-a",
                module="Conjectures.Goldbach.One",
                entry_file="lean/Conjectures/Goldbach/One.lean",
                entry_sha256="a" * 64,
                statement_sha256="b" * 64,
                commit_sha="1" * 40,
                source="https://github.com/Visio-Vanitas/buchstab-switching/blob/main/A.lean",
            )
            c2 = RawArchiveCandidate(
                task_id="L-2",
                event_type="task.refuted",
                occurred_at="2026-12-21T03:00:00Z",
                desk="erdos",
                route_id="r-b",
                module="Conjectures.Erdos.Two",
                entry_file="lean/Conjectures/Erdos/Two.lean",
                entry_sha256="c" * 64,
                statement_sha256="d" * 64,
                commit_sha="2" * 40,
                source="https://github.com/OurGoldbachProofs/erdos-p953",
            )
            batch = SyncBatch(False, "2" * 40, '"e1"', [c1, c2], {}, "", "")
            st1, added1 = ledger.ingest_batch(batch)
            self.assertEqual([e["seq"] for e in added1], [1, 2])
            self.assertEqual(st1["latest_seq"], 2)

            # Re-ingesting the same batch is strictly idempotent.
            st2, added2 = ledger.ingest_batch(batch)
            self.assertEqual(added2, [])
            self.assertEqual(st2["latest_seq"], 2)

            feed_path = write_latest_feed(ledger, upstream_repo="CGandGameEngineLearner/goldbach-proofs")
            feed = json.loads(feed_path.read_text(encoding="utf-8"))
            validate_feed(feed)

            matched = filter_feed_since(
                feed,
                after_cursor="seq:0",
                source_prefixes=("Visio-Vanitas/buchstab-switching",),
            )
            self.assertEqual(matched["focus_task_ids"], ["L-1"])
            self.assertEqual(matched["next_cursor"], "seq:2")

            after_caught_up = filter_feed_since(
                feed,
                after_cursor=matched["next_cursor"],
                source_prefixes=("Visio-Vanitas/buchstab-switching",),
            )
            self.assertEqual(after_caught_up["matched_count"], 0)

    def test_snapshot_dates_follow_ledger_timezone_for_selected_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = EventLedger(Path(tmp) / "data", timezone="Asia/Tokyo")
            times = ["2026-12-01T00:00:00Z", "2026-12-30T15:00:00Z", "2026-12-31T15:00:00Z"]
            ingest_times(ledger, times)
            digest = generate_digest_outputs(
                ledger,
                output_dir=Path(tmp) / "reports",
                template_path=ROOT / "web" / "report.template.html",
                period="snapshot",
                window_events=2,
                date_str="2027-01-02",
            )["digest"]
            report = digest["report"]
            self.assertEqual([event["seq"] for event in digest["events"]], [3, 2])
            self.assertEqual(report["timezone"], "Asia/Tokyo")
            self.assertEqual((report["date_start"], report["date_end"]), ("2026-12-31", "2027-01-01"))

    def test_daily_and_weekly_use_report_timezone_across_shards(self) -> None:
        for period, timezone, start, times in [
            ("daily", "Asia/Tokyo", "2027-01-01", [
                "2026-12-31T14:59:59Z", "2026-12-31T15:00:00Z",
                "2027-01-01T14:59:59Z", "2027-01-01T15:00:00Z",
            ]),
            ("weekly", "America/Los_Angeles", "2026-12-26", [
                "2026-12-26T07:59:59Z", "2026-12-26T08:00:00Z",
                "2027-01-02T07:59:59Z", "2027-01-02T08:00:00Z",
            ]),
        ]:
            with self.subTest(period=period), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / "data"
                # The first and last events fall just outside the local window.
                ingest_times(EventLedger(data), times)
                digest = generate_digest_outputs(
                    EventLedger(data, timezone=timezone),
                    output_dir=Path(tmp) / "reports",
                    template_path=ROOT / "web" / "report.template.html",
                    period=period,
                    date_str="2027-01-01",
                )["digest"]
                report = digest["report"]
                self.assertEqual((report["date_start"], report["date_end"]), (start, "2027-01-01"))
                self.assertEqual(report["timezone"], timezone)
                self.assertEqual([event["seq"] for event in digest["events"]], [3, 2])

    def test_dates_can_differ_by_two_days_between_sync_and_report(self) -> None:
        east, west = "Pacific/Kiritimati", "Etc/GMT+12"  # UTC+14 and UTC-12
        for sync_zone, report_zone, day in [(east, west, "2026-12-30"), (west, east, "2027-01-01")]:
            with self.subTest(sync_zone=sync_zone), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / "data"
                ingest_times(EventLedger(data, timezone=sync_zone), ["2026-12-31T10:00:00Z"])
                ledger = EventLedger(data, timezone=report_zone)
                self.assertEqual([e["seq"] for e in ledger.load_events_for_dates([day, day])], [1])
                self.assertEqual(ledger.load_events_for_dates(["2026-12-31"]), [])

    def test_sparse_dates_are_bounded_and_keep_sequence_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = EventLedger(Path(tmp) / "data", timezone="UTC")
            ingest_times(ledger, ["9999-12-31T23:59:59Z", "0001-01-01T00:00:00Z", "0001-01-02T12:00:00Z"])
            # Querying sparse dates must not read shards outside their two-day margins.
            (ledger.events_dir / "0001-01-04.json").write_text("not JSON", encoding="utf-8")
            dates = ["0001-01-01", "9999-12-31"]
            for zone, expected in [("UTC", [1, 2]), ("Etc/GMT+12", [1]), ("Etc/GMT-12", [2])]:
                with self.subTest(zone=zone):
                    events = EventLedger(ledger.data_dir, timezone=zone).load_events_for_dates(dates)
                    self.assertEqual([e["seq"] for e in events], expected)

    def test_readonly_sqlite_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "snap.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE desks (slug TEXT PRIMARY KEY, visibility TEXT NOT NULL);
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, desk TEXT, route_id TEXT, status TEXT,
                    statement_sha256 TEXT, metadata_json TEXT, points_base INTEGER,
                    author_handle TEXT, resolved_module TEXT, visibility TEXT
                );
                CREATE TABLE verified_proofs (
                    module TEXT PRIMARY KEY, desk TEXT, task_id TEXT,
                    entry_file TEXT, entry_sha256 TEXT, archived_commit_sha TEXT, archived_at INTEGER
                );
                INSERT INTO desks VALUES ('goldbach', 'public'), ('secret-desk', 'reserve');
                INSERT INTO tasks VALUES (
                    'L-pub', 'goldbach', 'r1', 'proved', '""" + "a" * 64 + """',
                    '{"source":"https://github.com/OurGoldbachProofs/x"}', 15, 'alice',
                    'Conjectures.Goldbach.Pub', 'public'
                );
                INSERT INTO tasks VALUES (
                    'L-priv', 'goldbach', 'r1', 'proved', '""" + "b" * 64 + """',
                    '{}', 15, 'alice', 'Conjectures.Goldbach.Priv', 'reserve'
                );
                INSERT INTO verified_proofs VALUES (
                    'Conjectures.Goldbach.Pub', 'goldbach', 'L-pub',
                    'lean/Conjectures/Goldbach/Pub.lean', '""" + "c" * 64 + """', '""" + "9" * 40 + """', 1797859000
                );
                INSERT INTO verified_proofs VALUES (
                    'Conjectures.Goldbach.Priv', 'goldbach', 'L-priv',
                    'lean/Conjectures/Goldbach/Priv.lean', '""" + "d" * 64 + """', '""" + "8" * 40 + """', 1797859001
                );
                """
            )
            conn.commit()
            conn.close()

            batch = ReadOnlySqliteSource(db_path).fetch_batch()
            self.assertEqual([c.task_id for c in batch.candidates], ["L-pub"])

    def test_html_xss_escaping_and_svg_poster_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = EventLedger(Path(tmp) / "data")
            evil = RawArchiveCandidate(
                task_id="L-xss-1",
                event_type="task.refuted",
                occurred_at="2026-12-21T04:00:00Z",
                desk="goldbach",
                route_id="r1",
                module="Conjectures.Goldbach.Xss",
                entry_file="lean/Conjectures/Goldbach/Xss.lean",
                entry_sha256="e" * 64,
                statement_sha256="f" * 64,
                commit_sha="3" * 40,
                source="javascript:alert(1) </script><img src=x onerror=alert(1)>",
                author="<bob>&\"",
                plain_statement_zh="含 <script>alert(1)</script> & 特殊符号",
            )
            ledger.ingest_batch(SyncBatch(False, "3" * 40, "", [evil], {}, "", ""))
            out = generate_digest_outputs(
                ledger,
                output_dir=Path(tmp) / "reports",
                template_path=ROOT / "web" / "report.template.html",
                period="daily",
                date_str="2026-12-21",
            )
            html_text = Path(out["files"]["html"]).read_text(encoding="utf-8")
            self.assertNotIn("</script><img", html_text)
            self.assertEqual(out["digest"]["events"][0]["source_url"], "")

            svg_text = Path(out["files"]["poster_svg"]).read_text(encoding="utf-8")
            # Must parse cleanly as strict XML with zero unescaped entities.
            root = ET.fromstring(svg_text.encode("utf-8"))
            self.assertTrue(root.tag.endswith("svg"))

    def test_demo_and_cli_check_match_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "demo"
            res = run_demo(
                output_dir=out_dir,
                report_template=ROOT / "web" / "report.template.html",
                index_template=ROOT / "web" / "index.template.html",
            )
            self.assertEqual(res["added"], 4)
            self.assertEqual(res["latest_seq"], 4)
            self.assertTrue(Path(res["latest_feed"]).is_file())
            self.assertTrue(Path(res["digest_files"]["html"]).is_file())
            self.assertTrue(Path(res["digest_files"]["poster_svg"]).is_file())
            self.assertTrue((out_dir / "site" / "index.html").is_file())
            self.assertTrue((out_dir / "site" / "events" / "latest.json").is_file())

            # Validate CLI check-match with a harvest.toml file.
            cfg = Path(tmp) / "harvest.toml"
            cfg.write_text(
                '[harvest]\nsource_prefixes = ["https://github.com/Visio-Vanitas/buchstab-switching"]\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "pulse.py"),
                    "check-match",
                    "--feed",
                    res["latest_feed"],
                    "--harvest-config",
                    str(cfg),
                    "--after",
                    "seq:0",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            matched = json.loads(proc.stdout)
            self.assertEqual(matched["focus_task_ids"], ["L-buchstab-demo-sieve-weight"])

    def test_schema_validation_rejects_bad_event_id(self) -> None:
        bad = {
            "schema_version": 1,
            "seq": 1,
            "event_id": "sha256:" + "0" * 64,
            "event_type": "task.proved",
            "occurred_at": "2026-12-21T00:00:00Z",
            "task_id": "L-1",
            "desk": "goldbach",
            "route_id": "r1",
            "module": "Conjectures.Goldbach.X",
            "entry_file": "lean/Conjectures/Goldbach/X.lean",
            "entry_sha256": "a" * 64,
            "statement_sha256": "b" * 64,
            "commit_sha": "c" * 40,
            "source": "",
        }
        with self.assertRaises(SchemaError):
            validate_event(bad)
        bad["event_id"] = deterministic_event_id("L-1", "task.proved", "a" * 64, "c" * 40)
        validate_event(bad)


if __name__ == "__main__":
    unittest.main()
