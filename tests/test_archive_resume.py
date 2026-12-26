"""Offline public-source integration tests through the sync command."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pulse
from harvest_pulse.sources import PublicGitAndApiSource, SourceError


def sha(n):
    return f"{n:040x}"


class ArchiveResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.head = 181
        self.pages = []
        self.unavailable = set()
        self.filtered = set()
        self.short_page = False
        self.fail_compare = False
        self.ledger = pulse.EventLedger(self.root)
        self.ledger.state_path.write_text(json.dumps({"last_commit_sha": sha(0), "head_etag": "old"}))

    def commit(self, n):
        return {"sha": sha(n), "commit": {
            "message": f"Verify t-{n} (Conjectures.Example.T{n})",
            "author": {"date": "2026-12-25T01:00:00Z", "name": "fixture"},
        }}

    def request(self, url, **kw):
        u = urlsplit(url)
        q = parse_qs(u.query)
        page = int(q.get("page", [1])[0])
        size = int(q.get("per_page", [1])[0])
        if "/compare/" in u.path:
            if self.fail_compare:
                return 503, {}, b""
            lo, hi = (int(x, 16) for x in u.path.split("/")[-1].split("..."))
            self.pages.append((lo, hi, page))
            start = lo + (page - 1) * size + 1
            chunk = [self.commit(i) for i in range(start, min(start + size, hi + 1))]
            if self.short_page:
                chunk.pop()
            data = {"status": "ahead", "total_commits": hi - lo, "commits": chunk}
            return 200, {}, json.dumps(data).encode()
        if u.path.endswith("/commits"):
            ref = q["sha"][0]
            top = self.head if ref == "main" else int(ref, 16)
            if kw["headers"].get("If-None-Match") == sha(top):
                return 304, {}, b""
            start = top - (page - 1) * size
            data = [self.commit(i) for i in range(start, max(0, start - size), -1)]
            return 200, {"etag": sha(top)}, json.dumps(data).encode()
        raise AssertionError(url)

    def detail(self, key):
        n = int(key.split("-")[-1])
        if n in self.unavailable:
            if n % 2:
                raise SourceError("timeout")
            return None
        return {"status": "proved", "visibility": "reserve" if n in self.filtered else "public",
                "desk": "example", "points": 0}

    def sync(self, limit, *flags, error=None):
        # Reconstruct both source and ledger for every call, like separate runners.
        src = PublicGitAndApiSource(github_token="fixture", request_fn=self.request, request_delay_s=0)
        src.fetch_task_detail = self.detail
        src.fetch_overview = lambda: {}
        src.probe_verified_imports_cdn = lambda: ("", "")
        src._fetch_lean_raw = lambda *a: b"-- fixture"
        output = self.root / "outputs"
        output.write_text("")
        with (patch.object(pulse, "PublicGitAndApiSource", return_value=src),
              patch.dict(os.environ, GITHUB_OUTPUT=str(output)),
              contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            rc = pulse.main(["sync", "--data-dir", str(self.root), "--max-commits", str(limit), *flags])
            self.assertEqual(rc, 1 if error else 0, stderr.getvalue())
            if error:
                self.assertIn(error, stderr.getvalue())
                self.assertEqual(output.read_text(), "")
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def check_events(self, numbers):
        events = self.ledger.load_all_events()
        self.assertEqual([e["seq"] for e in events], list(range(1, len(numbers) + 1)))
        self.assertEqual([e["commit_sha"] for e in events], [sha(n) for n in numbers])
        self.assertEqual(len({e["event_id"] for e in events}), len(numbers))

    def test_boundaries_and_restart(self):
        for cap in (60, 100):
            for n in (cap - 1, cap, cap + 1, 181):
                with self.subTest(cap=cap, n=n), tempfile.TemporaryDirectory() as d:
                    self.root = Path(d)
                    self.ledger = pulse.EventLedger(self.root)
                    self.ledger.state_path.write_text(json.dumps({"last_commit_sha": sha(0)}))
                    self.head = n
                    for offset in range(0, n, cap):
                        result = self.sync(cap)
                        self.assertEqual(result["added"], str(min(cap, n - offset)))
                        self.assertEqual(result["head_commit"], sha(min(n, offset + cap)))
                    self.assertEqual(self.sync(cap)["changed"], "false")
                    self.head += 1
                    self.sync(cap)
                    self.check_events(range(1, n + 2))

    def test_pinned_range_over_250_with_moving_head_and_new_limits(self):
        self.head = 317
        self.sync(60)
        self.assertEqual(self.ledger.load_state()["head_etag"], "")
        self.head = 319
        self.sync(100)
        self.sync(157)
        self.assertTrue(all((lo, hi) == (0, 317) for lo, hi, page in self.pages))
        self.assertEqual(self.pages[-1][-1], 4)
        self.assertIsNone(self.ledger.load_state()["pending_compare"])
        self.sync(60)
        self.check_events(range(1, 320))

    def test_unavailable_details_recover_even_on_304(self):
        self.head = 4
        self.unavailable = {2, 3}
        self.sync(60)
        self.check_events([1, 4])
        self.assertEqual(self.ledger.load_state()["retry_shas"], [sha(2), sha(3)])
        self.unavailable.clear()
        self.assertEqual(self.sync(60)["added"], "2")
        self.assertEqual(self.sync(60)["changed"], "false")
        self.assertEqual(self.ledger.load_state()["retry_shas"], [])
        self.check_events([1, 4, 2, 3])

    def test_retry_rotation_and_filtered_slice(self):
        self.head = 7
        self.filtered = {1, 2}
        first = self.sync(2)
        self.assertEqual((first["changed"], first["added"]), ("true", "0"))
        self.unavailable = {3, 4, 5, 6}
        self.sync(4)
        self.unavailable.remove(6)
        self.sync(2)
        self.sync(2)
        self.check_events([7, 6])

    def test_comparison_failure_preserves_checkpoint(self):
        self.sync(60)
        before = self.ledger.load_state()
        for key, message in (("fail_compare", "HTTP 503"), ("short_page", "incomplete")):
            with patch.object(self, key, True):
                self.sync(60, error=message)
            self.assertEqual(self.ledger.load_state(), before)
        self.sync(200)
        self.check_events(range(1, 182))

    def test_seed_only_samples_recent_commits(self):
        self.sync(2, "--ignore-state")
        self.check_events([180, 181])
        self.sync(0, error="must be positive")

    def test_one_missing_detail_then_duplicate_seed(self):
        self.head = 4
        self.unavailable = {2}
        self.sync(60)
        self.check_events([1, 3, 4])
        self.unavailable.clear()
        self.sync(60)
        self.sync(60, "--ignore-state")
        self.check_events([1, 3, 4, 2])

    def test_error_object_and_incomplete_visibility_stay_queued(self):
        self.head = 1
        for detail in ({"message": "retry later"}, {"status": "proved"},
                       {"id": "another", "visibility": "public", "status": "proved"}):
            with patch.object(self, "detail", return_value=detail):
                self.sync(60)
            self.check_events([])
            self.assertEqual(self.ledger.load_state()["retry_shas"], [sha(1)])
        self.sync(60)
        self.check_events([1])

    def test_interrupted_export_is_repaired_on_304(self):
        self.head = 2
        with patch.object(pulse, "write_latest_feed", side_effect=OSError("disk full")):
            self.sync(60, error="disk full")
        self.assertEqual(self.sync(60)["changed"], "true")
        feed = json.loads((self.ledger.events_dir / "latest.json").read_text(encoding="utf8"))
        self.assertEqual([x["seq"] for x in feed["events"]], [1, 2])
        self.assertEqual(self.sync(60)["changed"], "false")

    def test_atom_seed_handles_malformed_patch_but_cannot_prove_merge_ancestry(self):
        def request(url, **kw):
            if url.endswith(".atom"):
                entries = "".join(
                    f'<entry><id>tag:github.com,2008:Grit::Commit/{sha(n)}</id><title>{title}</title>'
                    '<updated>2026-12-25T01:00:00Z</updated></entry>'
                    for n, title in [(9, "Merge"), (1, "Base"), (2, "Verify t-2 (Conjectures.Example.T2)")]
                )
                feed = f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'
                return 200, {}, feed.encode()
            if url.endswith(".patch"):
                return 200, {}, b"<html>temporary error</html>"
            return 403, {}, b""

        src = PublicGitAndApiSource(request_fn=request, github_token="fixture", request_delay_s=0)
        src.fetch_task_detail = self.detail
        src._fetch_lean_raw = lambda *a: b"-- fixture"
        for base in (1, 7):
            with self.assertRaisesRegex(SourceError, "full gap"):
                src.fetch_batch(last_commit_sha=sha(base))
        self.assertEqual([c.task_id for c in src.fetch_batch().candidates], ["t-2"])
