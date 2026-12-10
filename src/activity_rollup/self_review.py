"""`activity-rollup self-review`: one person's GitHub work over a year, from their own machine.

The command needs only the GitHub CLI (`gh`), logged in with `gh auth login`. It reads
no config file, calls no AI service and uploads nothing: it searches GitHub, then writes
a Markdown file and a self-contained HTML file to a local folder.

GitHub's search API allows 30 calls a minute and returns at most 1,000 results per
query. This module therefore:

- searches merged pull requests one calendar month at a time, splitting any window
  whose ``total_count`` exceeds 1,000 (down to single days);
- spaces calls at least ``MIN_INTERVAL_S`` apart (under 28 a minute);
- backs off and retries on rate limits, honouring ``Retry-After`` and
  ``x-ratelimit-reset``;
- keeps everything gathered so far when a query fails, writes the partial report
  with an INCOMPLETE banner that names what is missing, and exits non-zero.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

SEARCH_PATH = "search/issues"
PER_PAGE = 100
MAX_PAGES = 10
SEARCH_CAP = PER_PAGE * MAX_PAGES  # GitHub returns at most 1,000 results per search
SPLIT_TARGET = 800  # aim each split window below the cap, with headroom
MIN_INTERVAL_S = 2.15  # 60 / 2.15 is about 27.9 calls a minute, under the 30/min limit
MAX_ATTEMPTS = 6
BASE_BACKOFF_S = 10.0
MAX_BACKOFF_S = 120.0
MAX_SERVER_WAIT_S = 300.0
OPEN_REPO_LIMIT = 20  # HTML: repos with more merged PRs than this start collapsed
EARLIEST_DATE = date(2008, 1, 1)  # GitHub opened in 2008; earlier ranges only waste searches
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")  # used with fullmatch

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_SETUP = 2

# Looked up at call time so tests can swap them without touching the time module.
_default_sleep: Callable[[float], None] = time.sleep
_default_monotonic: Callable[[], float] = time.monotonic
_default_wall_time: Callable[[], float] = time.time


# ---------------------------------------------------------------------------
# gh invocation
# ---------------------------------------------------------------------------


@dataclass
class GhResponse:
    """One `gh` call: exit code, HTTP status and headers (with `gh api -i`), body."""

    returncode: int
    status: int | None
    headers: dict[str, str]
    body: str
    stderr: str = ""


GhRunner = Callable[[list[str]], GhResponse]


class GhMissingError(RuntimeError):
    """The GitHub CLI isn't installed or isn't on PATH."""


class SearchError(RuntimeError):
    """A search failed and retrying won't help (or retries ran out)."""


class RetriesExhaustedError(SearchError):
    """GitHub kept failing (rate limit, server or network error) after every retry.

    The collector stops searching after this, so an offline laptop or a long rate limit
    doesn't turn into an hour of back-off; everything not yet searched is listed as missing.
    """


class RateLimitError(RetriesExhaustedError):
    """GitHub kept rate-limiting after every retry."""


class AuthError(SearchError):
    """gh isn't logged in, or the token was rejected."""


_STATUS_RE = re.compile(r"^HTTP/\S+\s+(\d{3})")


def parse_include_output(stdout: str) -> tuple[int | None, dict[str, str], str]:
    """Split `gh api -i` output into (status, lower-cased headers, body)."""
    text = stdout.lstrip("\ufeff")
    m = _STATUS_RE.match(text)
    if not m:
        return None, {}, stdout
    parts = re.split(r"\r?\n\r?\n", text, maxsplit=1)
    head = parts[0]
    body = parts[1] if len(parts) > 1 else ""
    headers: dict[str, str] = {}
    for line in head.splitlines()[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return int(m.group(1)), headers, body


def run_gh(args: list[str], *, timeout: float = 120.0) -> GhResponse:
    """Run `gh` with UTF-8 decoding (Windows defaults to a legacy code page)."""
    exe = shutil.which("gh") or "gh"
    try:
        res = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhMissingError(
            "The GitHub CLI (gh) isn't installed or isn't on PATH. "
            "Install it from https://cli.github.com, then run: gh auth login"
        ) from exc
    except subprocess.TimeoutExpired:
        return GhResponse(-1, None, {}, "", f"gh timed out after {timeout:.0f} s")
    stdout = res.stdout or ""
    if "-i" in args or "--include" in args:
        status, headers, body = parse_include_output(stdout)
    else:
        status, headers, body = None, {}, stdout
    return GhResponse(res.returncode, status, headers, body, res.stderr or "")


def _message(resp: GhResponse) -> str:
    """GitHub's error message plus any reasons it lists in ``errors[].message``."""
    try:
        data = json.loads(resp.body)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict) and data.get("message"):
        msg = str(data["message"])
        errors = data.get("errors")
        reasons = [
            str(e["message"])
            for e in (errors if isinstance(errors, list) else [])
            if isinstance(e, dict) and e.get("message")
        ]
        return f"{msg}: {'; '.join(reasons)}" if reasons else msg
    err = resp.stderr.strip().splitlines()
    return err[-1] if err else f"gh exited {resp.returncode}"


def _describe(resp: GhResponse) -> str:
    msg = _message(resp)[:400]
    return f"HTTP {resp.status}: {msg}" if resp.status else msg


def _is_auth_error(resp: GhResponse) -> bool:
    if resp.status == 401:
        return True
    text = resp.stderr.lower()
    return resp.status is None and ("gh auth login" in text or "not logged" in text)


def _is_rate_limited(resp: GhResponse) -> bool:
    text = f"{resp.body} {resp.stderr}".lower()
    if resp.status in (403, 429):
        return (
            resp.status == 429
            or "rate limit" in text
            or "abuse" in text
            or "retry-after" in resp.headers
            or resp.headers.get("x-ratelimit-remaining") == "0"
        )
    return resp.status is None and "rate limit" in text


def _is_transient(resp: GhResponse) -> bool:
    if resp.status in (500, 502, 503, 504):
        return True
    # No HTTP status: gh couldn't reach GitHub (network drop, timeout).
    return resp.status is None and resp.returncode != 0


# ---------------------------------------------------------------------------
# Paced, retrying search client
# ---------------------------------------------------------------------------


class SearchClient:
    """Calls `gh api -X GET search/issues` at most once every ``min_interval`` seconds."""

    def __init__(
        self,
        runner: GhRunner | None = None,
        *,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        wall_time: Callable[[], float] | None = None,
        min_interval: float = MIN_INTERVAL_S,
        max_attempts: int = MAX_ATTEMPTS,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.runner = runner or run_gh
        self.sleep = sleep or _default_sleep
        self.monotonic = monotonic or _default_monotonic
        self.wall_time = wall_time or _default_wall_time
        self.min_interval = min_interval
        self.max_attempts = max_attempts
        self.log = log or (lambda _msg: None)
        self.calls = 0
        self.sso_partial = False  # GitHub hid results from SAML SSO organisations
        self._last_start: float | None = None

    def _pace(self) -> None:
        if self._last_start is not None:
            wait = self.min_interval - (self.monotonic() - self._last_start)
            if wait > 0:
                self.sleep(wait)
        self._last_start = self.monotonic()

    def _backoff(self, attempt: int) -> float:
        return min(BASE_BACKOFF_S * (2**attempt), MAX_BACKOFF_S)

    def _rate_limit_wait(self, resp: GhResponse, attempt: int) -> float:
        retry_after = resp.headers.get("retry-after")
        if retry_after:
            try:
                return min(max(float(retry_after), 1.0), MAX_SERVER_WAIT_S)
            except ValueError:
                pass
        reset = resp.headers.get("x-ratelimit-reset")
        if resp.headers.get("x-ratelimit-remaining") == "0" and reset:
            try:
                return min(max(float(reset) - self.wall_time() + 1.0, 1.0), MAX_SERVER_WAIT_S)
            except ValueError:
                pass
        return self._backoff(attempt)

    def search(self, q: str, *, page: int = 1, per_page: int = PER_PAGE) -> dict:
        args = [
            "api",
            "-i",
            "-X",
            "GET",
            SEARCH_PATH,
            "-f",
            f"q={q}",
            "-f",
            f"per_page={per_page}",
            "-f",
            f"page={page}",
            "-f",
            "sort=created",
            "-f",
            "order=asc",
        ]
        last_problem = ""
        rate_limited = False
        unreadable = 0
        for attempt in range(self.max_attempts):
            self._pace()
            self.calls += 1
            resp = self.runner(args)
            ok_status = resp.status is None or 200 <= resp.status < 300
            if resp.returncode == 0 and ok_status:
                try:
                    data = json.loads(resp.body)
                except json.JSONDecodeError:
                    data = None
                if isinstance(data, dict) and "total_count" in data:
                    if "partial-results" in resp.headers.get("x-github-sso", "").lower():
                        self.sso_partial = True
                    return data
                unreadable += 1
                if unreadable >= 2:
                    raise SearchError("GitHub sent a response this tool couldn't read, twice")
                last_problem, rate_limited = "GitHub sent a response this tool couldn't read", False
                wait = self._backoff(0)
            elif _is_auth_error(resp):
                raise AuthError(
                    f"{_describe(resp)}. Run `gh auth login`, then run this command again."
                )
            elif _is_rate_limited(resp):
                last_problem, rate_limited = "rate limited by GitHub", True
                wait = self._rate_limit_wait(resp, attempt)
            elif _is_transient(resp):
                last_problem, rate_limited = _describe(resp), False
                wait = self._backoff(attempt)
            else:
                raise SearchError(_describe(resp))
            if attempt + 1 < self.max_attempts:
                self.log(
                    f"  {last_problem}; waiting {wait:.0f} s before retrying "
                    f"(attempt {attempt + 2} of {self.max_attempts})"
                )
                self.sleep(wait)
        detail = f"{last_problem} after {self.max_attempts} attempts"
        raise RateLimitError(detail) if rate_limited else RetriesExhaustedError(detail)


# ---------------------------------------------------------------------------
# Windows and queries
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    """An inclusive range of local calendar days."""

    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def label(self) -> str:
        if self.start == self.end:
            return self.start.isoformat()
        return f"{self.start.isoformat()} to {self.end.isoformat()}"


def month_windows(start: date, end: date) -> list[Window]:
    """Calendar-month windows covering [start, end], clipped at both ends."""
    windows: list[Window] = []
    cur = start
    while cur <= end:
        nxt_month = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        w_end = min(nxt_month - timedelta(days=1), end)
        windows.append(Window(cur, w_end))
        cur = w_end + timedelta(days=1)
    return windows


def split_window(window: Window, total: int) -> list[Window]:
    """Split a window into roughly equal day ranges, each expected under the cap."""
    if window.days <= 1:
        return [window]
    parts = min(window.days, max(2, math.ceil(total / SPLIT_TARGET)))
    base, extra = divmod(window.days, parts)
    out: list[Window] = []
    cur = window.start
    for i in range(parts):
        n = base + (1 if i < extra else 0)
        out.append(Window(cur, cur + timedelta(days=n - 1)))
        cur += timedelta(days=n)
    return out


def _local_midnight(d: date, tz: tzinfo | None) -> datetime:
    if tz is None:
        # A naive datetime's astimezone() applies this computer's zone rules for that
        # date (DST-aware) without needing IANA zone data.
        return datetime(d.year, d.month, d.day).astimezone()
    return datetime(d.year, d.month, d.day, tzinfo=tz)


def window_datetimes(window: Window, tz: tzinfo | None) -> tuple[datetime, datetime]:
    """Local midnight on the first day and 23:59:59 on the last day, both zone-aware."""
    lo = _local_midnight(window.start, tz)
    hi = _local_midnight(window.end + timedelta(days=1), tz) - timedelta(seconds=1)
    return lo, hi


def window_bounds(window: Window, tz: tzinfo | None) -> str:
    """GitHub search range from local midnight on start to 23:59:59 on end."""
    lo, hi = window_datetimes(window, tz)
    return f"{lo.isoformat(timespec='seconds')}..{hi.isoformat(timespec='seconds')}"


def merged_query(login: str, window: Window, tz: tzinfo | None) -> str:
    return f"is:pr author:{login} is:merged merged:{window_bounds(window, tz)}"


def reviewed_query(login: str, window: Window, tz: tzinfo | None) -> str:
    return f"is:pr reviewed-by:{login} -author:{login} created:{window_bounds(window, tz)}"


def issues_query(login: str, window: Window, tz: tzinfo | None) -> str:
    return f"is:issue author:{login} created:{window_bounds(window, tz)}"


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


@dataclass
class MergedPR:
    repo: str
    number: int
    title: str
    url: str
    merged_at: datetime  # timezone-aware


@dataclass
class SelfReviewResult:
    login: str
    start: date
    end: date
    range_label: str
    merged: list[MergedPR] = field(default_factory=list)
    reviewed_count: int | None = None
    issues_count: int | None = None
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    search_calls: int = 0
    generated_at: datetime | None = None
    # The exact local-time bounds searched (the zone's offset can differ at each end).
    range_start: datetime | None = None
    range_end: datetime | None = None
    interrupted: bool = False

    @property
    def incomplete(self) -> bool:
        return bool(self.missing)

    @property
    def merged_incomplete(self) -> bool:
        return any(m.startswith("merged PRs ") for m in self.missing)

    @property
    def repo_count(self) -> int:
        return len({pr.repo for pr in self.merged})


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)  # 3.11+ reads a trailing "Z"
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _repo_from_item(item: dict) -> str:
    repo_url = item.get("repository_url") or ""
    marker = "/repos/"
    if marker in repo_url:
        return repo_url.split(marker, 1)[1].strip("/")
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/", item.get("html_url") or "")
    return m.group(1) if m else "unknown/unknown"


def _item_to_pr(item: dict) -> MergedPR | None:
    url = item.get("html_url") or ""
    pr_meta = item.get("pull_request") or {}
    merged_at = _parse_ts(pr_meta.get("merged_at")) or _parse_ts(item.get("closed_at"))
    if not url or merged_at is None:
        return None
    return MergedPR(
        repo=_repo_from_item(item),
        number=int(item.get("number") or 0),
        title=str(item.get("title") or "").strip(),
        url=url,
        merged_at=merged_at,
    )


class _Collector:
    def __init__(
        self,
        login: str,
        client: SearchClient,
        tz: tzinfo | None,
        log: Callable[[str], None],
        result: SelfReviewResult,
    ) -> None:
        self.login = login
        self.client = client
        self.tz = tz
        self.log = log
        self.result = result
        self.by_url: dict[str, MergedPR] = {}
        self.halted = False
        self.halt_suffix = "(not searched)"

    def _interrupt(self) -> None:
        self.halted = True
        self.halt_suffix = "(not searched: interrupted)"
        self.result.interrupted = True

    def _search(self, q: str, *, page: int, per_page: int, what: str) -> dict:
        data = self.client.search(q, page=page, per_page=per_page)
        if data.get("incomplete_results"):
            self.log(f"  GitHub flagged incomplete results for {what}; asking once more")
            again = self.client.search(q, page=page, per_page=per_page)
            if not again.get("incomplete_results"):
                return again
            self.result.notes.append(
                f"GitHub reported incomplete results (a search timeout) for {what}; "
                "that part may be missing items."
            )
            return again
        return data

    def _add(self, items: list) -> int:
        added = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            pr = _item_to_pr(item)
            if pr and pr.url not in self.by_url:
                self.by_url[pr.url] = pr
                added += 1
        return added

    def merged_window(self, window: Window) -> list[Window]:
        """Fetch one window. Returns sub-windows to fetch instead when it's over the cap."""
        q = merged_query(self.login, window, self.tz)
        what = f"merged PRs {window.label()}"
        first = self._search(q, page=1, per_page=PER_PAGE, what=what)
        total = int(first.get("total_count") or 0)
        if total > SEARCH_CAP and window.days > 1:
            parts = split_window(window, total)
            self.log(
                f"{window.label()}: {total:,} merged PRs, over GitHub's 1,000-per-search cap; "
                f"splitting into {len(parts)} smaller windows"
            )
            return parts
        if total > SEARCH_CAP:
            self.result.notes.append(
                f"{window.label()}: GitHub found {total:,} merged PRs in this one day but returns "
                f"at most {SEARCH_CAP:,} per search, so this report lists {SEARCH_CAP:,} of them."
            )
        items = first.get("items") or []
        fetched = len(items)
        self._add(items)
        expected = min(total, SEARCH_CAP)
        pages = min(MAX_PAGES, math.ceil(expected / PER_PAGE))
        page = 1
        # Keep paging after a short page: one short page doesn't mean the later ones are empty.
        while page < pages and items:
            page += 1
            try:
                data = self._search(q, page=page, per_page=PER_PAGE, what=f"{what} (page {page})")
            except SearchError as exc:
                raise type(exc)(f"{exc} (kept {fetched:,} of {total:,})") from exc
            items = data.get("items") or []
            fetched += len(items)
            self._add(items)
        if fetched < expected:
            self.result.notes.append(
                f"{window.label()}: GitHub reported {total:,} merged PRs but returned "
                f"{fetched:,}, so this report may be missing {expected - fetched:,} of them. "
                "Run the same command again later to check."
            )
        self.log(f"{window.label()}: {total:,} merged PRs ({len(self.by_url):,} so far)")
        return []

    def run_merged(self, windows: list[Window]) -> None:
        pending = list(windows)
        while pending:
            window = pending.pop(0)
            if self.halted:
                self.result.missing.append(f"merged PRs {window.label()} {self.halt_suffix}")
                continue
            try:
                sub = self.merged_window(window)
            except KeyboardInterrupt:
                self.result.missing.append(f"merged PRs {window.label()}: interrupted")
                self._interrupt()
                continue
            except (RetriesExhaustedError, AuthError) as exc:
                self.result.missing.append(f"merged PRs {window.label()}: {exc}")
                self.halted = True
                continue
            except SearchError as exc:
                self.result.missing.append(f"merged PRs {window.label()}: {exc}")
                continue
            pending[:0] = sub

    def run_count(self, label: str, q: str) -> int | None:
        if self.halted:
            self.result.missing.append(f"count of {label} {self.halt_suffix}")
            return None
        try:
            data = self._search(q, page=1, per_page=1, what=f"the count of {label}")
        except KeyboardInterrupt:
            self.result.missing.append(f"count of {label}: interrupted")
            self._interrupt()
            return None
        except (RetriesExhaustedError, AuthError) as exc:
            self.result.missing.append(f"count of {label}: {exc}")
            self.halted = True
            return None
        except SearchError as exc:
            self.result.missing.append(f"count of {label}: {exc}")
            return None
        count = int(data.get("total_count") or 0)
        self.log(f"{label}: {count:,}")
        return count


def collect_self_review(
    login: str,
    start: date,
    end: date,
    *,
    client: SearchClient,
    range_label: str | None = None,
    tz: tzinfo | None = None,
    log: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> SelfReviewResult:
    """Search GitHub for one person's merged PRs, reviews and issues in [start, end]."""
    log = log or (lambda _msg: None)
    result = SelfReviewResult(
        login=login,
        start=start,
        end=end,
        range_label=range_label or f"{start.isoformat()} to {end.isoformat()}",
    )
    whole = Window(start, end)
    result.range_start, result.range_end = window_datetimes(whole, tz)
    col = _Collector(login, client, tz, log, result)
    col.run_merged(month_windows(start, end))
    result.reviewed_count = col.run_count("PRs you reviewed", reviewed_query(login, whole, tz))
    result.issues_count = col.run_count("issues you opened", issues_query(login, whole, tz))
    if client.sso_partial:
        result.notes.append(
            "GitHub left out results from one or more organisations that use SAML single "
            "sign-on, because your gh login isn't authorised for them. Sign in to those "
            "organisations' single sign-on in your browser, run `gh auth login` again, then run "
            "this command again."
        )
    result.merged = list(col.by_url.values())
    result.search_calls = client.calls
    result.generated_at = now or datetime.now(UTC)
    return result


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

GUIDANCE = (
    "Pick up to three things on this list that other people used or relied on, "
    "then add the work GitHub doesn't show, such as analysis, writing, data, "
    "support and meetings."
)


def _to_local(dt: datetime, tz: tzinfo | None) -> datetime:
    return dt.astimezone(tz) if tz is not None else dt.astimezone()


def group_by_repo(prs: list[MergedPR]) -> list[tuple[str, list[MergedPR]]]:
    """Repos by merged count (largest first, then name); PRs newest first."""
    groups: dict[str, list[MergedPR]] = defaultdict(list)
    for pr in prs:
        groups[pr.repo].append(pr)
    for items in groups.values():
        items.sort(key=lambda p: (p.merged_at, p.number), reverse=True)
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0].lower()))


def _fmt_count(value: int | None, partial: bool) -> str:
    if value is None:
        return "not available (search failed)"
    return f"{value:,}" + (" (partial)" if partial else "")


def _totals_rows(result: SelfReviewResult) -> list[tuple[str, str]]:
    partial = result.merged_incomplete  # a failed count search doesn't make these partial
    return [
        ("Merged pull requests you authored", _fmt_count(len(result.merged), partial)),
        ("Repositories with merged pull requests", _fmt_count(result.repo_count, partial)),
        (
            "Pull requests you reviewed (opened by someone else, created in this range)",
            _fmt_count(result.reviewed_count, False),
        ),
        ("Issues you opened", _fmt_count(result.issues_count, False)),
    ]


def _title_text(result: SelfReviewResult) -> str:
    return f"GitHub work for @{result.login}, {result.range_label}"


def _utc_offset(dt: datetime) -> str:
    raw = dt.strftime("%z")  # "-0500"
    return f"UTC{raw[:3]}:{raw[3:5]}" if len(raw) >= 5 else "UTC"


def _range_line(result: SelfReviewResult) -> str:
    """The exact bounds searched, so a reader can compare counts with other searches."""
    if result.range_start is None or result.range_end is None:
        return ""
    lo, hi = result.range_start, result.range_end
    return (
        f"Searched from {lo:%Y-%m-%d %H:%M} ({_utc_offset(lo)}) to {hi:%Y-%m-%d %H:%M:%S} "
        f"({_utc_offset(hi)}), midnight to midnight in this computer's time zone."
    )


def _generated_line(result: SelfReviewResult, tz: tzinfo | None) -> str:
    gen = _to_local(result.generated_at or datetime.now(UTC), tz)
    zone = gen.tzname() or gen.strftime("%z")
    return (
        f"Generated {gen.strftime('%Y-%m-%d %H:%M')} {zone} by `activity-rollup self-review` "
        f"from {result.search_calls:,} GitHub searches. Dates use this computer's time zone. "
        "This file stays on your computer; nothing was uploaded."
    )


_MD_ESCAPE = re.compile(r"([\\\[\]<>])")


def _md_escape(text: str) -> str:
    return _MD_ESCAPE.sub(r"\\\1", text)


def render_self_review_markdown(result: SelfReviewResult, tz: tzinfo | None = None) -> str:
    lines: list[str] = [f"# {_title_text(result)}", ""]
    if result.incomplete:
        lines += [
            "> **INCOMPLETE: this report is missing data.** GitHub search failed for:",
            ">",
        ]
        lines += [f"> - {_md_escape(m)}" for m in result.missing]
        lines += [
            ">",
            (
                "> Totals below cover only what was fetched. Run the same command again later "
                "to get the full list."
            ),
            "",
        ]
    lines += [_generated_line(result, tz), ""]
    if _range_line(result):
        lines += [_range_line(result), ""]
    lines += ["## Totals", "", "| | Count |", "|---|---:|"]
    lines += [f"| {label} | {value} |" for label, value in _totals_rows(result)]
    lines += ["", f"**Next step:** {GUIDANCE}", ""]
    if result.notes:
        lines += ["## Notes", ""]
        lines += [f"- {_md_escape(n)}" for n in result.notes]
        lines.append("")

    groups = group_by_repo(result.merged)
    lines += ["## Merged pull requests by repository", ""]
    if not groups:
        lines += [
            "No merged pull requests found in this range."
            + (" Some searches failed; see the banner above." if result.incomplete else ""),
            "",
        ]
    for repo, prs in groups:
        noun = "merged PR" if len(prs) == 1 else "merged PRs"
        lines += [f"### {_md_escape(repo)} ({len(prs):,} {noun})", ""]
        for pr in prs:
            day = _to_local(pr.merged_at, tz).strftime("%Y-%m-%d")
            lines.append(f"- {day} [{_md_escape(pr.title) or '(no title)'}]({pr.url}) #{pr.number}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


_HTML_CSS = """
:root {
  --bg: #fafafa; --surface: #ffffff; --border: #e5e7eb; --text: #111827;
  --muted: #6b7280; --link: #1d4ed8; --warn-bg: #fef2f2; --warn-border: #fca5a5;
  --warn-text: #991b1b; --note-bg: #fffbeb; --note-border: #fcd34d;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f1115; --surface: #171a21; --border: #2a2f3a; --text: #e5e7eb;
    --muted: #9ca3af; --link: #93c5fd; --warn-bg: #3b1212; --warn-border: #7f1d1d;
    --warn-text: #fecaca; --note-bg: #2a2108; --note-border: #78590b;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); font-family: var(--sans);
  font-size: 15px; line-height: 1.5; }
main { max-width: 960px; margin: 0 auto; padding: 32px 16px 64px; }
h1 { font-size: 24px; margin: 0 0 6px; letter-spacing: -0.01em; }
h2 { font-size: 17px; margin: 32px 0 12px; }
a { color: var(--link); }
.meta { color: var(--muted); font-size: 13px; margin: 0 0 20px; }
.banner { background: var(--warn-bg); border: 2px solid var(--warn-border); color: var(--warn-text);
  border-radius: 8px; padding: 14px 18px; margin: 16px 0 20px; }
.banner strong { font-size: 17px; }
.banner ul { margin: 8px 0; padding-left: 20px; }
.notes { background: var(--note-bg); border: 1px solid var(--note-border); border-radius: 8px;
  padding: 10px 16px; }
.notes ul { margin: 6px 0; padding-left: 20px; }
.totals { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; }
.total { background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
  padding: 12px 14px; }
.total .value { font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }
.total .label { color: var(--muted); font-size: 13px; }
.guide { background: var(--surface); border-left: 4px solid var(--link); padding: 10px 14px;
  margin: 20px 0; border-radius: 4px; }
table.index { border-collapse: collapse; width: 100%; font-size: 14px; }
table.index td { padding: 4px 8px; border-bottom: 1px solid var(--border); }
table.index td.n { text-align: right; font-variant-numeric: tabular-nums; width: 6em; }
details { background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
  margin: 10px 0; padding: 0 14px; }
summary { cursor: pointer; padding: 10px 0; font-weight: 600; overflow-wrap: anywhere; }
summary .count { color: var(--muted); font-weight: 400; }
ol.prs { list-style: none; margin: 0 0 12px; padding: 0; }
ol.prs li { padding: 4px 0; border-top: 1px solid var(--border); overflow-wrap: anywhere; }
.date { font-family: var(--mono); font-size: 13px; color: var(--muted); margin-right: 8px; }
.num { color: var(--muted); font-size: 13px; margin-left: 6px; }
"""


def _anchor(repo: str) -> str:
    return "repo-" + re.sub(r"[^A-Za-z0-9_-]+", "-", repo).strip("-").lower()


def _anchors(repos: list[str]) -> dict[str, str]:
    """A unique HTML id per repo ("a/b-c" and "a-b/c" would otherwise share one)."""
    out: dict[str, str] = {}
    used: set[str] = set()
    for repo in repos:
        base = cand = _anchor(repo)
        n = 2
        while cand in used:
            cand = f"{base}-{n}"
            n += 1
        used.add(cand)
        out[repo] = cand
    return out


def render_self_review_html(result: SelfReviewResult, tz: tzinfo | None = None) -> str:
    esc = html.escape
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{esc(_title_text(result))}</title>",
        f"<style>{_HTML_CSS}</style>",
        "</head>",
        "<body>",
        "<main>",
        f"<h1>{esc(_title_text(result))}</h1>",
        f'<p class="meta">{esc(_generated_line(result, tz).replace("`", ""))}</p>',
    ]
    if _range_line(result):
        parts.append(f'<p class="meta">{esc(_range_line(result))}</p>')
    if result.incomplete:
        parts.append('<div class="banner" role="alert">')
        parts.append("<strong>INCOMPLETE: this report is missing data.</strong>")
        parts.append("<p>GitHub search failed for:</p><ul>")
        parts += [f"<li>{esc(m)}</li>" for m in result.missing]
        parts.append(
            "</ul><p>Totals below cover only what was fetched. Run the same command again "
            "later to get the full list.</p></div>"
        )
    parts.append('<h2>Totals</h2><div class="totals">')
    for label, value in _totals_rows(result):
        parts.append(
            f'<div class="total"><div class="value">{esc(value)}</div>'
            f'<div class="label">{esc(label)}</div></div>'
        )
    parts.append("</div>")
    parts.append(f'<p class="guide"><strong>Next step:</strong> {esc(GUIDANCE)}</p>')
    if result.notes:
        parts.append('<h2>Notes</h2><div class="notes"><ul>')
        parts += [f"<li>{esc(n)}</li>" for n in result.notes]
        parts.append("</ul></div>")

    groups = group_by_repo(result.merged)
    anchors = _anchors([repo for repo, _ in groups])
    if groups:
        parts.append('<h2>Repositories</h2><table class="index"><tbody>')
        for repo, prs in groups:
            parts.append(
                f'<tr><td><a href="#{anchors[repo]}">{esc(repo)}</a></td>'
                f'<td class="n">{len(prs):,}</td></tr>'
            )
        parts.append("</tbody></table>")
    parts.append("<h2>Merged pull requests by repository</h2>")
    if not groups:
        msg = "No merged pull requests found in this range."
        if result.incomplete:
            msg += " Some searches failed; see the banner above."
        parts.append(f"<p>{esc(msg)}</p>")
    for repo, prs in groups:
        open_attr = " open" if len(prs) <= OPEN_REPO_LIMIT else ""
        noun = "merged PR" if len(prs) == 1 else "merged PRs"
        parts.append(f'<details id="{anchors[repo]}"{open_attr}>')
        parts.append(
            f'<summary>{esc(repo)} <span class="count">{len(prs):,} {noun}</span></summary>'
        )
        parts.append('<ol class="prs">')
        for pr in prs:
            day = _to_local(pr.merged_at, tz).strftime("%Y-%m-%d")
            parts.append(
                f'<li><span class="date">{day}</span>'
                f'<a href="{esc(pr.url, quote=True)}">{esc(pr.title) or "(no title)"}</a>'
                f'<span class="num">#{pr.number}</span></li>'
            )
        parts.append("</ol></details>")
    parts += ["</main>", "</body>", "</html>"]
    return "\n".join(parts) + "\n"


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-") or "user"


def write_self_review(
    result: SelfReviewResult, out_dir: Path, *, range_slug: str, tz: tzinfo | None = None
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"activity-rollup-{_safe_slug(result.login)}-{range_slug}"
    md_path = out_dir / f"{stem}.md"
    html_path = out_dir / f"{stem}.html"
    md_path.write_text(render_self_review_markdown(result, tz), encoding="utf-8")
    html_path.write_text(render_self_review_html(result, tz), encoding="utf-8")
    return [md_path, html_path]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_self_review_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "self-review",
        help="List your own GitHub work for a year (needs only gh; no config file)",
        description=(
            "Search GitHub for the pull requests you opened that were merged, the pull "
            "requests you reviewed and the issues you opened, then write a Markdown and an "
            "HTML list to --out. "
            "Uses your GitHub CLI (gh) login and needs no config file. The report stays on "
            "your computer; nothing is uploaded."
        ),
    )
    p.add_argument("--year", type=int, default=None, help="Calendar year (default: this year)")
    p.add_argument(
        "--from", dest="from_date", default=None, help="Start date YYYY-MM-DD (2008 or later)"
    )
    p.add_argument(
        "--to", dest="to_date", default=None, help="End date YYYY-MM-DD (default: today)"
    )
    p.add_argument("--login", default=None, help="GitHub login (default: the gh user)")
    p.add_argument("--out", default=".", help="Output folder (default: current folder)")


def _parse_date(value: str, flag: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{flag} must look like 2026-01-31, got {value!r}") from exc


def resolve_range(
    year: int | None, from_date: str | None, to_date: str | None, today: date
) -> tuple[date, date, str, str]:
    """Return (start, end, label for the title, slug for file names).

    The search stops at today: later days can't hold merged PRs yet. The label and slug
    keep the range as asked, so file names stay predictable.
    """
    if year is not None and (from_date or to_date):
        raise ValueError("Use either --year or --from/--to, not both.")
    if year is None and to_date and not from_date:
        raise ValueError("--to needs --from.")
    if from_date:
        start = _parse_date(from_date, "--from")
        asked_end = _parse_date(to_date, "--to") if to_date else today
        if asked_end < start:
            raise ValueError("--to is before --from.")
        if start < EARLIEST_DATE:
            raise ValueError(f"--from must be {EARLIEST_DATE} or later (GitHub opened in 2008).")
        if start > today:
            raise ValueError(f"--from {start} is after today ({today}).")
        label, slug = f"{start} to {asked_end}", f"{start}_to_{asked_end}"
        return start, min(asked_end, today), label, slug
    y = year if year is not None else today.year
    if not EARLIEST_DATE.year <= y <= 9998:
        raise ValueError(f"--year {y} is out of range.")
    start = date(y, 1, 1)
    if start > today:
        raise ValueError(f"--year {y} hasn't started yet (today is {today}).")
    return start, min(date(y, 12, 31), today), str(y), str(y)


def gh_login(runner: GhRunner | None = None) -> str:
    resp = (runner or run_gh)(["api", "user", "--jq", ".login"])
    login = resp.body.strip()
    if resp.returncode != 0 or not login:
        detail = _message(resp)
        raise AuthError(
            f"Couldn't read your GitHub login from gh ({detail}). "
            "Run `gh auth login`, or pass --login."
        )
    return login


def check_login(login: str, runner: GhRunner | None = None) -> None:
    """Reject a --login that can't be a GitHub account before spending minutes on searches.

    Uses the users API (not search). Only a clear 404 counts as "no such account"; any
    other failure is left for the searches to report.
    """
    if not _LOGIN_RE.fullmatch(login):
        raise ValueError(f"--login {login!r} isn't a valid GitHub login.")
    resp = (runner or run_gh)(["api", "-i", f"users/{login}"])
    if resp.status == 404:
        raise ValueError(f"GitHub has no account named {login!r}. Check --login.")


def _check_writable(out_dir: Path) -> None:
    """Fail before searching, not after, when --out can't be written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out_dir, prefix=".activity-rollup-check-"):
        pass


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_self_review(
    *,
    year: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    login: str | None = None,
    out_dir: str | Path = ".",
    runner: GhRunner | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    wall_time: Callable[[], float] | None = None,
    tz: tzinfo | None = None,
    log: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> int:
    """Run the whole command. Returns 0 (complete), 1 (incomplete report) or 2 (setup error)."""
    log = log or _stderr
    now_local = _to_local(now or datetime.now(UTC), tz)
    try:
        start, end, label, slug = resolve_range(year, from_date, to_date, now_local.date())
    except ValueError as exc:
        log(f"error: {exc}")
        return EXIT_SETUP
    try:
        if login:
            check_login(login, runner)
            user = login
        else:
            user = gh_login(runner)
    except (GhMissingError, AuthError, ValueError) as exc:
        log(f"error: {exc}")
        return EXIT_SETUP
    out_path = Path(out_dir)
    try:
        _check_writable(out_path)
    except OSError as exc:
        log(f"error: can't write to the output folder {out_path}: {exc}")
        return EXIT_SETUP

    log(
        f"Searching GitHub for @{user}, {label}. Searches are spaced to stay under GitHub's "
        "limit of 30 a minute, so a busy year takes a few minutes."
    )
    client = SearchClient(runner, sleep=sleep, monotonic=monotonic, wall_time=wall_time, log=log)
    started = (monotonic or _default_monotonic)()
    try:
        result = collect_self_review(
            user, start, end, client=client, range_label=label, tz=tz, log=log, now=now
        )
    except GhMissingError as exc:
        log(f"error: {exc}")
        return EXIT_SETUP
    # Write the report even when searches failed: the banner names what's missing.
    write_failed = False
    try:
        paths = write_self_review(result, out_path, range_slug=slug, tz=tz)
    except OSError as exc:
        # Don't lose minutes of searching to a full disk or a folder that vanished.
        write_failed = True
        fallback = Path(tempfile.gettempdir())
        log(f"error: couldn't write to {out_path} ({exc}); writing to {fallback} instead")
        try:
            paths = write_self_review(result, fallback, range_slug=slug, tz=tz)
        except OSError as exc2:
            log(f"error: couldn't write the report there either: {exc2}")
            return EXIT_INCOMPLETE
    elapsed = (monotonic or _default_monotonic)() - started
    log(
        f"Found {len(result.merged):,} merged PRs across {result.repo_count:,} repositories "
        f"with {result.search_calls:,} searches in {elapsed / 60:.1f} min."
    )
    for p in paths:
        print(f"Wrote {p.resolve()}")
    if result.interrupted:
        log("INCOMPLETE: interrupted; the report lists what wasn't searched.")
        return EXIT_INCOMPLETE
    if result.incomplete:
        log(
            f"INCOMPLETE: {len(result.missing)} search(es) failed; the report says what's "
            "missing. Run the same command again later."
        )
        return EXIT_INCOMPLETE
    return EXIT_INCOMPLETE if write_failed else EXIT_OK


def cli_self_review(args: argparse.Namespace) -> int:
    return run_self_review(
        year=args.year,
        from_date=args.from_date,
        to_date=args.to_date,
        login=args.login,
        out_dir=args.out,
    )
