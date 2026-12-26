"""Read-only upstream source adapters (public GitHub + goldbach.tech, or optional SQLite snapshot).

Strictly read-only: never creates Issues, PRs, comments, or mutations on upstream repositories.
Supports ETag / If-None-Match 304 short-circuiting and gzip transport to keep platform load near zero.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import gzip
import hashlib
import http.client
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from . import __version__
from .schema import analyze_lean_imports, classify_source_group

DEFAULT_UPSTREAM_REPO = "CGandGameEngineLearner/goldbach-proofs"
DEFAULT_UPSTREAM_BRANCH = "main"
DEFAULT_SITE_BASE = "https://www.goldbach.tech"
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

VERIFY_SUBJECT_RE = re.compile(
    r"^(?:Verify|Refute|Archive)\s+([A-Za-z0-9][A-Za-z0-9._-]*)\s+\(([A-Za-z][A-Za-z0-9_.']*)\)",
    re.IGNORECASE,
)
TRAILER_RE = re.compile(r"^(CI-Job|Kind|Contributor|Model|Harness)\s*:\s*(.+)$", re.MULTILINE)
PATCH_NEW_FILE_RE = re.compile(r"^\+\+\+\s+b/(lean/Conjectures/[^\s]+\.lean)$", re.MULTILINE)


class SourceError(RuntimeError):
    """Raised when an upstream read fails after retries."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    base = 0.5 * (2**attempt)
    if retry_after:
        try:
            return min(max(float(retry_after.strip()), 0.0), 30.0)
        except ValueError:
            pass
    return base


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    retries: int = 3,
    follow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    """Perform an HTTP request with gzip decompression, ETag support, and bounded backoff."""
    req_headers = {
        "User-Agent": f"goldbach-harvest-pulse/{__version__}",
        "Accept-Encoding": "gzip",
    }
    if headers:
        req_headers.update(headers)
    opener = (
        urllib.request.build_opener()
        if follow_redirects
        else urllib.request.build_opener(_NoRedirect())
    )
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers, method=method)
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read()
                if "gzip" in resp_headers.get("content-encoding", "").lower() and raw:
                    raw = gzip.decompress(raw)
                return resp.status, resp_headers, raw
        except urllib.error.HTTPError as exc:
            status = exc.code
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
            raw_err = exc.read() if method != "HEAD" else b""
            exc.close()
            if status in (301, 302, 303, 304, 307, 308):
                return status, resp_headers, raw_err
            if "gzip" in resp_headers.get("content-encoding", "").lower() and raw_err:
                try:
                    raw_err = gzip.decompress(raw_err)
                except OSError:
                    pass
            last_err = SourceError(f"HTTP {status} for {url}: {raw_err.decode('utf-8', 'replace')[:300]}")
            if status in RETRYABLE_STATUS and attempt < retries:
                time.sleep(_retry_delay(resp_headers.get("retry-after"), attempt))
                continue
            return status, resp_headers, raw_err
        except (OSError, urllib.error.URLError, TimeoutError, http.client.HTTPException) as exc:
            last_err = SourceError(f"network error for {url}: {exc}")
            if attempt < retries:
                time.sleep(_retry_delay(None, attempt))
                continue
            raise last_err from exc
    raise last_err or SourceError(f"request failed for {url}")


@dataclasses.dataclass
class RawArchiveCandidate:
    """Normalized pre-seq archive record emitted by any SourceAdapter."""

    task_id: str
    event_type: str  # "task.proved" or "task.refuted"
    occurred_at: str  # ISO-8601 UTC Z
    desk: str
    route_id: str
    module: str
    entry_file: str
    entry_sha256: str
    statement_sha256: str
    commit_sha: str
    source: str
    author: str = ""
    model: str = ""
    harness: str = ""
    points: int = 0
    needs_shim: bool = False
    grh_imports: list[str] = dataclasses.field(default_factory=list)
    conjectures_imports: list[str] = dataclasses.field(default_factory=list)
    plain_statement_zh: str = ""
    kind: str = ""

    def to_event_body(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "event_type": self.event_type,
            "occurred_at": self.occurred_at,
            "desk": self.desk,
            "route_id": self.route_id,
            "module": self.module,
            "entry_file": self.entry_file,
            "entry_sha256": self.entry_sha256.lower(),
            "statement_sha256": self.statement_sha256.lower(),
            "commit_sha": self.commit_sha.lower(),
            "source": self.source,
            "source_group": classify_source_group(self.source, self.desk),
            "author": self.author,
            "model": self.model,
            "harness": self.harness,
            "points": self.points,
            "needs_shim": self.needs_shim,
            "grh_imports": list(self.grh_imports),
            "conjectures_imports": list(self.conjectures_imports),
            "plain_statement_zh": self.plain_statement_zh,
            "kind": self.kind,
        }


@dataclasses.dataclass
class SyncBatch:
    """Result of one read-only sync poll."""

    not_modified: bool
    head_commit: str
    head_etag: str
    candidates: list[RawArchiveCandidate]
    overview: dict[str, Any]
    verified_imports_sha256: str
    verified_imports_cdn_url: str
    warnings: list[str] = dataclasses.field(default_factory=list)
    pending_compare: dict[str, Any] | None = None
    retry_shas: list[str] | None = None


def parse_commit_metadata(message: str) -> dict[str, str] | None:
    """Parse structured `Verify <task_id> (<module>)` commit subject and trailers."""
    if not message:
        return None
    lines = message.replace("\r\n", "\n").splitlines()
    subject = lines[0].strip() if lines else ""
    if subject.lower().startswith("merge pull request"):
        return None
    match = VERIFY_SUBJECT_RE.match(subject)
    if not match:
        return None
    task_id, module = match.group(1), match.group(2)
    trailers: dict[str, str] = {}
    for tm in TRAILER_RE.finditer(message):
        trailers[tm.group(1).lower()] = tm.group(2).strip()
    contributor = trailers.get("contributor", "").lstrip("@").strip()
    harness = trailers.get("harness", "").strip()
    if harness.endswith(" (unknown)"):
        harness = harness[: -len(" (unknown)")].strip()
    return {
        "subject": subject,
        "verb": subject.split(None, 1)[0].lower(),
        "task_id": task_id,
        "module": module,
        "ci_job": trailers.get("ci-job", ""),
        "kind": trailers.get("kind", ""),
        "contributor": contributor,
        "model": trailers.get("model", ""),
        "harness": harness,
    }


def parse_patch_commit(patch_text: str) -> dict[str, Any]:
    """Parse author, ISO date, full message, and newly added Lean source from a `.patch`."""
    normalized = patch_text.replace("\r\n", "\n")
    head, _, diff_part = normalized.partition("\n---\n")
    author = ""
    date_iso = ""
    subject_lines: list[str] = []
    body_lines: list[str] = []
    in_subject = False
    in_body = False
    for line in head.splitlines():
        if not in_body:
            if line == "":
                in_body = True
                in_subject = False
                continue
            if in_subject and line.startswith((" ", "\t")):
                subject_lines.append(line.strip())
                continue
            in_subject = False
            if line.startswith("From: "):
                raw_from = line[len("From: ") :].strip()
                author = raw_from.split("<", 1)[0].strip().strip('"')
            elif line.startswith("Date: "):
                raw_date = line[len("Date: ") :].strip()
                date_iso = _rfc2822_to_iso_utc(raw_date)
            elif line.startswith("Subject: "):
                subj = line[len("Subject: ") :].strip()
                subj = re.sub(r"^\[PATCH[^\]]*\]\s*", "", subj)
                subject_lines.append(subj)
                in_subject = True
        else:
            body_lines.append(line)
    subject = " ".join(subject_lines).strip()
    message = subject + ("\n\n" + "\n".join(body_lines).strip() if body_lines else "")

    lean_files: dict[str, str] = {}
    if diff_part:
        current_file: str | None = None
        collected: list[str] = []
        in_hunk = False
        for line in diff_part.splitlines():
            if line.startswith("diff --git "):
                if current_file and collected:
                    lean_files[current_file] = "\n".join(collected) + "\n"
                current_file = None
                collected = []
                in_hunk = False
            elif line.startswith("+++ b/"):
                cand = line[len("+++ b/") :].strip()
                if cand.startswith("lean/Conjectures/") and cand.endswith(".lean"):
                    current_file = cand
            elif line.startswith("@@ ") and current_file:
                in_hunk = True
            elif in_hunk and current_file:
                if line.startswith("+") and not line.startswith("+++"):
                    collected.append(line[1:])
                elif line.startswith(" "):
                    collected.append(line[1:])
                elif line.startswith("-- ") and line.strip() == "--":
                    in_hunk = False
        if current_file and collected:
            lean_files[current_file] = "\n".join(collected) + "\n"

    return {
        "author": author,
        "occurred_at": date_iso,
        "message": message,
        "lean_files": lean_files,
    }


def _rfc2822_to_iso_utc(raw: str) -> str:
    from email.utils import parsedate_to_datetime

    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_iso_utc(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if value.endswith("Z") and len(value) == 20:
        return value
    try:
        dt = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return _rfc2822_to_iso_utc(value)


def parse_atom_commits(xml_bytes: bytes) -> list[dict[str, str]]:
    """Parse GitHub's rate-limit-free `commits/<branch>.atom` feed."""
    root = ET.fromstring(xml_bytes)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out: list[dict[str, str]] = []
    for entry in root.findall("a:entry", ns):
        entry_id = entry.findtext("a:id", "", ns)
        sha = entry_id.rsplit("/", 1)[-1].strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            continue
        out.append(
            {
                "sha": sha,
                "title": (entry.findtext("a:title", "", ns) or "").strip(),
                "updated": _normalize_iso_utc(entry.findtext("a:updated", "", ns) or ""),
                "author": (entry.findtext("a:author/a:name", "", ns) or "").strip(),
            }
        )
    return out


class SourceAdapter:
    """Abstract base interface for read-only archive sources."""

    def fetch_batch(
        self,
        *,
        last_commit_sha: str = "",
        last_etag: str = "",
        max_commits: int = 50,
    ) -> SyncBatch:
        raise NotImplementedError


class PublicGitAndApiSource(SourceAdapter):
    """Zero-privilege read-only source combining GitHub archive commits + public goldbach.tech API."""

    def __init__(
        self,
        *,
        upstream_repo: str = DEFAULT_UPSTREAM_REPO,
        branch: str = DEFAULT_UPSTREAM_BRANCH,
        site_base: str = DEFAULT_SITE_BASE,
        github_token: str = "",
        api_base: str = "https://api.github.com",
        github_web_base: str = "https://github.com",
        raw_base: str = "https://raw.githubusercontent.com",
        request_fn=http_request,
        request_delay_s: float = 0.05,
    ) -> None:
        self.upstream_repo = upstream_repo
        self.branch = branch
        self.site_base = site_base.rstrip("/")
        self.github_token = github_token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        self.api_base = api_base.rstrip("/")
        self.github_web_base = github_web_base.rstrip("/")
        self.raw_base = raw_base.rstrip("/")
        self._request = request_fn
        self.request_delay_s = max(0.0, float(request_delay_s))

    def _gh_headers(self, etag: str = "") -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        if etag:
            headers["If-None-Match"] = etag
        return headers

    def fetch_overview(self) -> dict[str, Any]:
        url = f"{self.site_base}/api/v1/overview"
        status, _, raw = self._request(url, timeout=20, retries=2)
        if status != 200 or not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def probe_verified_imports_cdn(self) -> tuple[str, str]:
        """HEAD /verified-imports.json without downloading body to read immutable CDN SHA."""
        url = f"{self.site_base}/verified-imports.json"
        status, headers, _ = self._request(url, method="HEAD", timeout=20, retries=2, follow_redirects=False)
        loc = headers.get("location", "") if status in (301, 302, 303, 307, 308) else ""
        sha_match = re.search(r"/([0-9a-f]{64})\.json(?:\?|$)", loc)
        return (sha_match.group(1) if sha_match else ""), loc

    def fetch_task_detail(self, task_id: str) -> dict[str, Any] | None:
        """Fetch public unauthenticated metadata for a single task ID."""
        url = f"{self.site_base}/api/v1/tasks/{urllib.parse.quote(task_id, safe='')}"
        status, _, raw = self._request(url, timeout=25, retries=2)
        if status != 200 or not raw:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _fetch_lean_raw(self, commit_sha: str, entry_file: str) -> bytes | None:
        url = f"{self.raw_base}/{self.upstream_repo}/{commit_sha}/{entry_file.lstrip('/')}"
        status, _, raw = self._request(url, timeout=25, retries=2)
        if status == 200 and raw:
            return raw
        return None

    def _compare_page_range(
        self, base: str, target: str, offset: int, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Read a bounded chronological slice of one immutable BASE..HEAD range.

        A page can end on a side branch. Using its final SHA as the next
        comparison base can skip siblings or replay the other side of a merge.
        """
        if offset < 0 or not all(re.fullmatch(r"[0-9a-f]{40}", s) for s in (base, target)):
            raise SourceError("invalid comparison checkpoint")
        url = f"{self.api_base}/repos/{self.upstream_repo}/compare/{base}...{target}"
        commits = []
        total = None
        while len(commits) < limit:
            page, skip = divmod(offset + len(commits), 100)
            status, _, raw = self._request(
                f"{url}?per_page=100&page={page + 1}", headers=self._gh_headers(), timeout=30, retries=2
            )
            if status != 200 or not raw:
                raise SourceError(f"cannot resume archive comparison: HTTP {status}")
            data = json.loads(raw)
            chunk = data.get("commits")
            count = data.get("total_commits")
            if (data.get("status") != "ahead" or not isinstance(count, int)
                    or (total is not None and count != total) or not isinstance(chunk, list)
                    or len(chunk) != min(100, count - page * 100) or skip >= len(chunk)):
                raise SourceError("incomplete or diverged archive comparison; keeping previous checkpoint")
            total = count
            for item in chunk[skip:skip + limit - len(commits)]:
                commit = self._normalize_api_commit(item)
                if not re.fullmatch(r"[0-9a-f]{40}", commit["sha"]) or not item.get("commit"):
                    raise SourceError("invalid archive commit")
                commits.append(commit)
            if offset + len(commits) == total:
                if commits[-1]["sha"] != target:
                    raise SourceError("archive comparison did not end at the pinned head")
                break
        return commits, total

    def _list_commits_via_api(
        self, *, last_commit_sha: str, last_etag: str, max_commits: int
    ) -> tuple[bool, str, str, list[dict[str, Any]]] | None:
        """Probe the branch. Only a first sync samples the newest commits."""
        head_url = f"{self.api_base}/repos/{self.upstream_repo}/commits?sha={urllib.parse.quote(self.branch)}&per_page=1"
        status, headers, raw = self._request(head_url, headers=self._gh_headers(last_etag), timeout=25, retries=2)
        if status == 304:
            return True, last_commit_sha, headers.get("etag", last_etag), []
        if status in (403, 429) or status != 200:
            return None
        new_etag = headers.get("etag", "")
        top = json.loads(raw.decode("utf-8"))
        if not isinstance(top, list) or not top:
            return True, last_commit_sha, new_etag, []
        head_sha = str(top[0].get("sha") or "").lower()
        if last_commit_sha and head_sha == last_commit_sha.lower():
            return True, head_sha, new_etag, []

        if last_commit_sha:
            return False, head_sha, new_etag, []

        # Pin the seed so new pushes cannot shift the page boundaries.
        per_page = min(100, max_commits)
        page = 1
        collected: list[dict[str, Any]] = []
        while len(collected) < max_commits:
            list_url = (
                f"{self.api_base}/repos/{self.upstream_repo}/commits"
                f"?sha={head_sha}&per_page={per_page}&page={page}"
            )
            l_status, _, l_raw = self._request(list_url, headers=self._gh_headers(), timeout=30, retries=2)
            if l_status != 200 or not l_raw:
                raise SourceError(f"cannot seed archive: HTTP {l_status}")
            chunk = json.loads(l_raw.decode("utf-8"))
            if not isinstance(chunk, list) or (not chunk and not collected):
                raise SourceError("empty or malformed archive seed")
            if not chunk:
                break
            for item in chunk:
                collected.append(self._normalize_api_commit(item))
                if len(collected) >= max_commits:
                    break
            if len(chunk) < per_page:
                break
            page += 1
        if collected[0]["sha"] != head_sha:
            raise SourceError("archive seed did not start at the pinned head")
        collected.reverse()  # oldest-first
        return False, head_sha, new_etag, collected

    @staticmethod
    def _normalize_api_commit(item: dict[str, Any]) -> dict[str, Any]:
        commit = item.get("commit") or {}
        author_obj = commit.get("author") or {}
        gh_author = item.get("author") or {}
        return {
            "sha": str(item.get("sha") or "").lower(),
            "message": str(commit.get("message") or ""),
            "author": str(gh_author.get("login") or author_obj.get("name") or ""),
            "occurred_at": _normalize_iso_utc(str(author_obj.get("date") or "")),
            "lean_files": {},
        }

    def _list_commits_via_atom(
        self, *, last_commit_sha: str, last_etag: str, max_commits: int
    ) -> tuple[bool, str, str, list[dict[str, Any]]]:
        """Fallback using GitHub's public Atom feed + `.patch` endpoints (zero API quota)."""
        atom_url = f"{self.github_web_base}/{self.upstream_repo}/commits/{urllib.parse.quote(self.branch)}.atom"
        headers = {"If-None-Match": last_etag} if last_etag else {}
        status, resp_headers, raw = self._request(atom_url, headers=headers, timeout=25, retries=2)
        if status == 304:
            return True, last_commit_sha, resp_headers.get("etag", last_etag), []
        if status != 200 or not raw:
            raise SourceError(f"failed to read Atom commit feed {atom_url}: HTTP {status}")
        new_etag = resp_headers.get("etag", "")
        entries = parse_atom_commits(raw)
        if not entries:
            return True, last_commit_sha, new_etag, []
        head_sha = entries[0]["sha"]
        if last_commit_sha and head_sha == last_commit_sha.lower():
            return True, head_sha, new_etag, []

        if last_commit_sha:
            # Seeing the base in a time-sorted feed is insufficient: a merge
            # can introduce an older side commit *after* that base in the feed.
            raise SourceError("Atom feed cannot establish the full gap; retry when REST is available")
        selected = entries[:max_commits]
        selected.reverse()

        detailed: list[dict[str, Any]] = []
        for entry in selected:
            title_low = entry["title"].lower()
            if title_low.startswith("merge pull request"):
                continue
            if not (title_low.startswith(("verify ", "refute ", "archive "))):
                continue
            patch_url = f"{self.github_web_base}/{self.upstream_repo}/commit/{entry['sha']}.patch"
            p_status, _, p_raw = self._request(patch_url, timeout=25, retries=2)
            parsed = parse_patch_commit(p_raw.decode("utf-8", "replace")) if p_status == 200 and p_raw else None
            if parsed and parse_commit_metadata(parsed["message"]):
                detailed.append(
                    {
                        "sha": entry["sha"],
                        "message": parsed["message"],
                        "author": parsed["author"] or entry["author"],
                        "occurred_at": parsed["occurred_at"] or entry["updated"],
                        "lean_files": parsed["lean_files"],
                    }
                )
            elif parse_commit_metadata(entry["title"]):
                detailed.append(
                    {
                        "sha": entry["sha"],
                        "message": entry["title"],
                        "author": entry["author"],
                        "occurred_at": entry["updated"],
                        "lean_files": {},
                    }
                )
            else:
                raise SourceError("incomplete archive patch and no usable subject")
            if self.request_delay_s:
                time.sleep(self.request_delay_s)
        return False, head_sha, new_etag, detailed

    def _retry_commit(self, sha: str) -> dict[str, Any] | None:
        """Only public commit IDs are persisted for unresolved task metadata."""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SourceError("invalid archive retry SHA")
        url = f"{self.api_base}/repos/{self.upstream_repo}/commits?sha={sha}&per_page=1"
        try:
            status, _, raw = self._request(url, headers=self._gh_headers(), timeout=25, retries=2)
            rows = json.loads(raw) if status == 200 and raw else []
        except (SourceError, ValueError):
            return None
        if not isinstance(rows, list) or not rows or rows[0].get("sha") != sha:
            return None
        item = self._normalize_api_commit(rows[0])
        return item if parse_commit_metadata(item["message"]) else None

    def fetch_batch(
        self,
        *,
        last_commit_sha: str = "",
        last_etag: str = "",
        max_commits: int = 50,
        pending_compare: dict[str, Any] | None = None,
        retry_shas: list[str] | None = None,
    ) -> SyncBatch:
        if max_commits < 1:
            raise SourceError("max_commits must be positive")
        warnings: list[str] = []
        checkpoint = None
        if pending_compare:
            # Complete the original range even if the branch has advanced or
            # the next workflow uses a different --max-commits value.
            api_res = (False, pending_compare["target"], "", [])
        else:
            api_res = self._list_commits_via_api(
                last_commit_sha=last_commit_sha, last_etag=last_etag, max_commits=max_commits
            )
        if api_res is not None:
            not_modified, head_sha, head_etag, raw_commits = api_res
            if not not_modified and last_commit_sha:
                base = pending_compare["base"] if pending_compare else last_commit_sha
                offset = pending_compare["offset"] if pending_compare else 0
                raw_commits, total = self._compare_page_range(base, head_sha, offset, max_commits)
                offset += len(raw_commits)
                if offset < total:
                    checkpoint = {"base": base, "target": head_sha, "offset": offset}
                    head_sha, head_etag = raw_commits[-1]["sha"], ""
                    warnings.append(f"archive catch-up: {offset}/{total} commits inspected")
        else:
            warnings.append("GitHub REST API unavailable or rate-limited; fell back to public Atom + patch feed")
            not_modified, head_sha, head_etag, raw_commits = self._list_commits_via_atom(
                last_commit_sha=last_commit_sha, last_etag=last_etag, max_commits=max_commits
            )

        # Retry a bounded number of unresolved commits even on a 304. Rotate
        # failures to the back so a permanent miss cannot block new arrivals.
        pending = list(dict.fromkeys(retry_shas or []))
        retries, pending = pending[:3], pending[3:]
        recovered = []
        for sha in retries:
            item = self._retry_commit(sha)
            if item is None:
                pending.append(sha)
                warnings.append(f"archive commit {sha} still unavailable")
            else:
                recovered.append(item)

        if not_modified and not retries:
            return SyncBatch(
                not_modified=True,
                head_commit=head_sha or last_commit_sha,
                head_etag=head_etag,
                candidates=[],
                overview={},
                verified_imports_sha256="",
                verified_imports_cdn_url="",
                warnings=warnings,
            )

        overview = self.fetch_overview()
        vi_sha, vi_cdn = self.probe_verified_imports_cdn()
        if not vi_sha and isinstance(overview.get("verified_imports_sha256"), str):
            vi_sha = overview["verified_imports_sha256"]

        candidates: list[RawArchiveCandidate] = []
        for item in recovered + raw_commits:
            meta = parse_commit_metadata(item.get("message", ""))
            if meta is None:
                continue
            task_id = meta["task_id"]
            module = meta["module"]
            commit_sha = item["sha"]

            try:
                task = self.fetch_task_detail(task_id)
            except SourceError:
                task = None
            if self.request_delay_s:
                time.sleep(self.request_delay_s)

            visibility = str((task or {}).get("visibility") or "").strip().lower()
            if visibility and visibility != "public":
                continue
            status_val = str((task or {}).get("status") or "").strip().lower()
            if not task or not visibility or not status_val or task.get("id", task_id) != task_id:
                pending.append(commit_sha)
                warnings.append(f"incomplete task detail for commit {commit_sha}; queued for retry")
                continue

            # Strict public-only + terminal-state invariant.
            if status_val == "refuted":
                event_type = "task.refuted"
            elif status_val == "proved":
                event_type = "task.proved"
            else:
                # Never emit open/closed/non-terminal tasks.
                continue

            vp = task.get("verified_proof") if isinstance(task.get("verified_proof"), dict) else {}
            entry_file = str(vp.get("entry_file") or task.get("file") or f"lean/{module.replace('.', '/')}.lean")
            entry_sha = str(vp.get("entry_sha256") or task.get("resolved_sha256") or "").strip().lower()
            resolved_module = str(vp.get("module") or task.get("resolved_module") or module)
            statement_sha = str(task.get("statement_sha256") or "").strip().lower()

            # Read Lean source to inspect imports (GRH shim & Conjectures deps) and cross-check SHA.
            lean_text = (item.get("lean_files") or {}).get(entry_file)
            lean_bytes: bytes | None = None
            if lean_text is not None:
                lean_bytes = lean_text.encode("utf-8")
            else:
                lean_bytes = self._fetch_lean_raw(commit_sha, entry_file)
                if lean_bytes is not None:
                    lean_text = lean_bytes.decode("utf-8", "replace")
            if lean_bytes is not None and not entry_sha:
                entry_sha = hashlib.sha256(lean_bytes).hexdigest()

            imp_info = (
                analyze_lean_imports(lean_text)
                if lean_text
                else {"needs_shim": False, "grh_imports": [], "conjectures_imports": []}
            )

            plain = task.get("plain_statement")
            plain_zh = ""
            if isinstance(plain, dict):
                plain_zh = str(plain.get("zh") or plain.get("en") or "").strip()
            elif isinstance(plain, str):
                plain_zh = plain.strip()

            points_raw = task.get("points")
            points = int(points_raw) if isinstance(points_raw, int) and not isinstance(points_raw, bool) else 0

            candidates.append(
                RawArchiveCandidate(
                    task_id=task_id,
                    event_type=event_type,
                    occurred_at=item.get("occurred_at") or _normalize_iso_utc(""),
                    desk=str(task.get("desk") or ""),
                    route_id=str(task.get("route_id") or ""),
                    module=resolved_module,
                    entry_file=entry_file,
                    entry_sha256=entry_sha,
                    statement_sha256=statement_sha,
                    commit_sha=commit_sha,
                    source=str(task.get("source") or ""),
                    author=meta["contributor"] or item.get("author") or str(task.get("author_handle") or ""),
                    model=meta["model"],
                    harness=meta["harness"],
                    points=points,
                    needs_shim=bool(imp_info["needs_shim"]),
                    grh_imports=list(imp_info["grh_imports"]),
                    conjectures_imports=list(imp_info["conjectures_imports"]),
                    plain_statement_zh=plain_zh[:240],
                    kind=meta["kind"] or ("verify_refute" if event_type == "task.refuted" else "verify_proof"),
                )
            )

        return SyncBatch(
            not_modified=False,
            head_commit=head_sha,
            head_etag=head_etag,
            candidates=candidates,
            overview=overview,
            verified_imports_sha256=vi_sha,
            verified_imports_cdn_url=vi_cdn,
            warnings=warnings,
            pending_compare=checkpoint,
            retry_shas=list(dict.fromkeys(pending)),
        )


class ReadOnlySqliteSource(SourceAdapter):
    """Optional read-only SQLite snapshot adapter (zero web API traffic).

    Ready for future use if maintainers provide a periodic read-only snapshot or DB replica
    containing `tasks`, `verified_proofs`, and `desks`.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def fetch_batch(
        self,
        *,
        last_commit_sha: str = "",
        last_etag: str = "",
        max_commits: int = 500,
    ) -> SyncBatch:
        if not self.db_path.is_file():
            raise SourceError(f"read-only SQLite snapshot not found: {self.db_path}")
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT t.id AS task_id, t.desk, t.route_id, t.status, t.statement_sha256,
                       t.metadata_json, t.points_base, t.author_handle,
                       vp.module, vp.entry_file, vp.entry_sha256,
                       vp.archived_commit_sha, vp.archived_at
                FROM verified_proofs vp
                JOIN tasks t ON t.id = vp.task_id AND t.resolved_module = vp.module
                JOIN desks d ON d.slug = t.desk
                WHERE vp.archived_at IS NOT NULL
                  AND COALESCE(vp.archived_commit_sha, '') != ''
                  AND t.status IN ('proved', 'refuted')
                  AND t.visibility = 'public'
                  AND d.visibility = 'public'
                ORDER BY vp.archived_at ASC, vp.task_id ASC
                LIMIT ?
                """,
                (max_commits,),
            ).fetchall()
        finally:
            conn.close()

        candidates: list[RawArchiveCandidate] = []
        head_commit = last_commit_sha
        for row in rows:
            meta = {}
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            source = str(meta.get("source") or "") if isinstance(meta, dict) else ""
            occurred_at = _dt.datetime.fromtimestamp(int(row["archived_at"]), _dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            commit_sha = str(row["archived_commit_sha"]).strip().lower()
            head_commit = commit_sha
            candidates.append(
                RawArchiveCandidate(
                    task_id=str(row["task_id"]),
                    event_type="task.refuted" if row["status"] == "refuted" else "task.proved",
                    occurred_at=occurred_at,
                    desk=str(row["desk"]),
                    route_id=str(row["route_id"]),
                    module=str(row["module"]),
                    entry_file=str(row["entry_file"]),
                    entry_sha256=str(row["entry_sha256"] or "").lower(),
                    statement_sha256=str(row["statement_sha256"] or "").lower(),
                    commit_sha=commit_sha,
                    source=source,
                    author=str(row["author_handle"] or ""),
                    points=int(row["points_base"] or 0),
                    kind="sqlite_snapshot",
                )
            )
        return SyncBatch(
            not_modified=not candidates,
            head_commit=head_commit,
            head_etag=last_etag,
            candidates=candidates,
            overview={},
            verified_imports_sha256="",
            verified_imports_cdn_url="",
        )
