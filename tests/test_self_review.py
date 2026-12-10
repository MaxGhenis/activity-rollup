"""Tests for `activity-rollup self-review` with a fake gh and synthetic data only."""

from __future__ import annotations

import itertools
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from activity_rollup import cli
from activity_rollup import self_review as sr
from activity_rollup.self_review import (
    GhResponse,
    MergedPR,
    SearchClient,
    SearchError,
    Window,
    collect_self_review,
    group_by_repo,
    month_windows,
    render_self_review_html,
    render_self_review_markdown,
    split_window,
)

LOGIN = "octo-user"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class FakePR:
    repo: str
    number: int
    title: str
    merged_at: datetime


def make_prs(
    day: date, count: int, *, repo: str = "example-org/alpha", start_num: int = 1
) -> list[FakePR]:
    """`count` PRs merged on `day`, spread across the day in UTC."""
    step = max(1, 86_000 // max(count, 1))
    base = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return [
        FakePR(
            repo,
            start_num + i,
            f"Synthetic change {start_num + i}",
            base + timedelta(seconds=i * step),
        )
        for i in range(count)
    ]


def spread(
    start: date, days: int, per_day: int, *, repo: str = "example-org/alpha"
) -> list[FakePR]:
    prs: list[FakePR] = []
    for d in range(days):
        prs += make_prs(start + timedelta(days=d), per_day, repo=repo, start_num=len(prs) + 1)
    return prs


def _params(args: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i, a in enumerate(args):
        if a == "-f":
            key, _, value = args[i + 1].partition("=")
            out[key] = value
    return out


class FakeGitHub:
    """Emulates `gh api -i -X GET search/issues` over a synthetic PR list."""

    def __init__(self, prs: list[FakePR], *, reviewed: int = 7, issues: int = 3) -> None:
        self.prs = prs
        self.reviewed = reviewed
        self.issues = issues
        self.calls: list[dict[str, str]] = []
        self.fail = None  # optional callable(params, call_no) -> GhResponse | None

    def _merged_range(self, q: str) -> tuple[datetime, datetime]:
        m = re.search(r"merged:(\S+?)\.\.(\S+)", q)
        assert m, q
        return datetime.fromisoformat(m.group(1)), datetime.fromisoformat(m.group(2))

    def respond(self, params: dict[str, str]) -> dict:
        q = params["q"]
        if "reviewed-by:" in q:
            return {"total_count": self.reviewed, "incomplete_results": False, "items": []}
        if "is:issue" in q:
            return {"total_count": self.issues, "incomplete_results": False, "items": []}
        if "merged:" not in q:
            return {"total_count": 0, "incomplete_results": False, "items": []}
        lo, hi = self._merged_range(q)
        matched = [p for p in self.prs if lo <= p.merged_at <= hi]
        per_page, page = int(params["per_page"]), int(params["page"])
        capped = matched[:1000]
        items = capped[(page - 1) * per_page : page * per_page]
        return {
            "total_count": len(matched),
            "incomplete_results": False,
            "items": [
                {
                    "html_url": f"https://github.com/{p.repo}/pull/{p.number}",
                    "number": p.number,
                    "title": p.title,
                    "repository_url": f"https://api.github.com/repos/{p.repo}",
                    "closed_at": p.merged_at.isoformat().replace("+00:00", "Z"),
                    "pull_request": {"merged_at": p.merged_at.isoformat().replace("+00:00", "Z")},
                }
                for p in items
            ],
        }

    def __call__(self, args: list[str]) -> GhResponse:
        assert args[:5] == ["api", "-i", "-X", "GET", "search/issues"], args
        params = _params(args)
        self.calls.append(params)
        if self.fail:
            override = self.fail(params, len(self.calls))
            if override is not None:
                return override
        return GhResponse(0, 200, {}, json.dumps(self.respond(params)))

    def merged_calls(self) -> list[dict[str, str]]:
        return [c for c in self.calls if "merged:" in c["q"]]


class FakeClock:
    def __init__(self) -> None:
        self.t = 10_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def wall(self) -> float:
        return 1_800_000_000.0 + self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def rate_limited(retry_after: str | None = None, **extra: str) -> GhResponse:
    headers = {"retry-after": retry_after} if retry_after else {}
    headers.update(extra)
    body = json.dumps({"message": "You have exceeded a secondary rate limit. Please wait."})
    return GhResponse(
        1, 403, headers, body, "gh: You have exceeded a secondary rate limit (HTTP 403)"
    )


def make_client(runner, clock: FakeClock | None = None) -> SearchClient:
    clock = clock or FakeClock()
    return SearchClient(runner, sleep=clock.sleep, monotonic=clock.monotonic, wall_time=clock.wall)


def collect(fake: FakeGitHub, start: date, end: date, clock: FakeClock | None = None):
    client = make_client(fake, clock)
    return collect_self_review(LOGIN, start, end, client=client, tz=UTC), client


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def test_month_windows_clip_and_roll_over_year() -> None:
    assert month_windows(date(2026, 1, 15), date(2026, 3, 10)) == [
        Window(date(2026, 1, 15), date(2026, 1, 31)),
        Window(date(2026, 2, 1), date(2026, 2, 28)),
        Window(date(2026, 3, 1), date(2026, 3, 10)),
    ]
    assert month_windows(date(2026, 12, 20), date(2027, 1, 5)) == [
        Window(date(2026, 12, 20), date(2026, 12, 31)),
        Window(date(2027, 1, 1), date(2027, 1, 5)),
    ]
    assert len(month_windows(date(2026, 1, 1), date(2026, 12, 31))) == 12


def test_split_window_covers_every_day_without_overlap() -> None:
    w = Window(date(2026, 3, 1), date(2026, 3, 31))
    parts = split_window(w, 2500)
    assert len(parts) == 4
    assert parts[0].start == w.start and parts[-1].end == w.end
    for a, b in itertools.pairwise(parts):
        assert b.start == a.end + timedelta(days=1)
    assert sum(p.days for p in parts) == w.days
    one_day = Window(date(2026, 3, 5), date(2026, 3, 5))
    assert split_window(one_day, 5000) == [one_day]


def test_window_bounds_use_local_midnight_with_offset() -> None:
    tz = timezone(timedelta(hours=5, minutes=30))
    q = sr.merged_query(LOGIN, Window(date(2026, 1, 1), date(2026, 1, 31)), tz)
    assert "merged:2026-01-01T00:00:00+05:30..2026-01-31T23:59:59+05:30" in q
    assert f"author:{LOGIN}" in q and "is:pr" in q
    rq = sr.reviewed_query(LOGIN, Window(date(2026, 1, 1), date(2026, 12, 31)), UTC)
    assert f"reviewed-by:{LOGIN}" in rq and f"-author:{LOGIN}" in rq


# ---------------------------------------------------------------------------
# Search behaviour
# ---------------------------------------------------------------------------


def test_window_over_1000_is_split_and_everything_is_fetched() -> None:
    prs = spread(date(2026, 3, 1), 31, 48)  # 1,488 in March
    prs += make_prs(date(2026, 7, 4), 5, repo="example-org/beta", start_num=5000)
    fake = FakeGitHub(prs)
    result, _ = collect(fake, date(2026, 1, 1), date(2026, 12, 31))

    assert not result.missing and not result.notes
    assert len(result.merged) == len(prs) == 1493
    assert len({p.url for p in result.merged}) == 1493
    # Every paged query (page > 1) had a total under the cap.
    for call in fake.merged_calls():
        if call["page"] != "1":
            lo, hi = fake._merged_range(call["q"])
            assert sum(1 for p in prs if lo <= p.merged_at <= hi) <= 1000
    march_full = [
        c for c in fake.merged_calls() if "merged:2026-03-01T00:00:00+00:00..2026-03-31" in c["q"]
    ]
    assert len(march_full) == 1  # asked once, saw 1,488, split instead of paging


def test_single_day_over_1000_keeps_first_1000_and_says_so(tmp_path: Path) -> None:
    prs = make_prs(date(2026, 5, 5), 1200)
    fake = FakeGitHub(prs)
    result, _ = collect(fake, date(2026, 5, 1), date(2026, 5, 31))
    assert len(result.merged) == 1000
    assert not result.incomplete
    assert any("1,200" in n and "1,000" in n and "2026-05-05" in n for n in result.notes)
    md = render_self_review_markdown(result, UTC)
    assert "## Notes" in md and "1,200" in md


def test_pagination_requests_every_page_at_100_per_page() -> None:
    prs = spread(date(2026, 1, 1), 25, 10)  # 250 in January
    fake = FakeGitHub(prs)
    result, _ = collect(fake, date(2026, 1, 1), date(2026, 1, 31))
    jan = fake.merged_calls()
    assert sorted(c["page"] for c in jan) == ["1", "2", "3"]
    assert {c["per_page"] for c in jan} == {"100"}
    assert len(result.merged) == 250
    assert result.reviewed_count == 7 and result.issues_count == 3


def test_pacing_spaces_calls_with_injected_sleep() -> None:
    clock = FakeClock()
    starts: list[float] = []
    inner = FakeGitHub(spread(date(2026, 1, 1), 365, 1))

    def runner(args: list[str]) -> GhResponse:
        starts.append(clock.t)
        clock.t += 0.4  # each gh call takes a little time
        return inner(args)

    client = make_client(runner, clock)
    result = collect_self_review(LOGIN, date(2026, 1, 1), date(2026, 12, 31), client=client, tz=UTC)
    assert len(result.merged) == 365
    assert len(starts) == 14 and clock.sleeps  # 12 months + 2 counts; sleeps were injected
    gaps = [b - a for a, b in itertools.pairwise(starts)]
    assert min(gaps) >= sr.MIN_INTERVAL_S - 1e-9
    for i, t in enumerate(starts):
        assert sum(1 for s in starts[i:] if s < t + 60) <= 28


def test_retry_after_secondary_rate_limit_then_success() -> None:
    fake = FakeGitHub(make_prs(date(2026, 2, 3), 4))
    fake.fail = lambda params, n: rate_limited("7") if n == 1 else None
    clock = FakeClock()
    result, _ = collect(fake, date(2026, 2, 1), date(2026, 2, 28), clock)
    assert 7.0 in clock.sleeps
    assert len(result.merged) == 4 and not result.missing


def test_rate_limit_without_retry_after_backs_off_exponentially() -> None:
    clock = FakeClock()
    fake = FakeGitHub([])
    fake.fail = lambda params, n: rate_limited() if n <= 2 else None
    data = make_client(fake, clock).search("is:pr author:octo-user", per_page=1)
    assert data["total_count"] == 0
    assert 10.0 in clock.sleeps and 20.0 in clock.sleeps


def test_rate_limit_honours_ratelimit_reset() -> None:
    clock = FakeClock()
    fake = FakeGitHub([])
    reset = str(int(clock.wall() + 30))
    fake.fail = lambda params, n: (
        rate_limited(**{"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset})
        if n == 1
        else None
    )
    make_client(fake, clock).search("is:pr", per_page=1)
    assert any(29 <= s <= 32 for s in clock.sleeps)


def test_unrecoverable_rate_limit_writes_partial_report_and_exits_nonzero(tmp_path: Path) -> None:
    prs = make_prs(date(2026, 1, 10), 3) + make_prs(date(2026, 2, 10), 2, start_num=100)
    prs += make_prs(date(2026, 3, 10), 9, start_num=200)
    fake = FakeGitHub(prs)
    fake.fail = lambda params, n: rate_limited("5") if "merged:2026-03" in params["q"] else None
    clock = FakeClock()
    out = tmp_path / "out"
    code = sr.run_self_review(
        from_date="2026-01-01",
        to_date="2026-06-30",
        login=LOGIN,
        out_dir=out,
        runner=fake,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        wall_time=clock.wall,
        tz=UTC,
        log=lambda _m: None,
    )
    assert code == sr.EXIT_INCOMPLETE
    md = (out / f"activity-rollup-{LOGIN}-2026-01-01_to_2026-06-30.md").read_text(encoding="utf-8")
    page = (out / f"activity-rollup-{LOGIN}-2026-01-01_to_2026-06-30.html").read_text(
        encoding="utf-8"
    )
    assert md.index("INCOMPLETE") < md.index("## Totals")
    assert "merged PRs 2026-03-01 to 2026-03-31: rate limited by GitHub after 6 attempts" in md
    for month in ("04", "05", "06"):
        assert f"merged PRs 2026-{month}-01 to 2026-{month}-" in md
    assert "count of PRs you reviewed (not searched)" in md
    assert "5 (partial)" in md and "not available (search failed)" in md
    assert "Synthetic change 1]" in md and "Synthetic change 100]" in md
    assert "INCOMPLETE" in page and 'role="alert"' in page
    # It stopped searching after the rate limit won: no calls beyond the failing window.
    assert all("merged:2026-0" + m not in c["q"] for c in fake.calls for m in ("4", "5", "6"))
    assert sum(1 for c in fake.calls if "merged:2026-03" in c["q"]) == sr.MAX_ATTEMPTS


def test_other_errors_skip_one_window_and_keep_going() -> None:
    prs = make_prs(date(2026, 1, 5), 2) + make_prs(date(2026, 3, 5), 3, start_num=50)
    fake = FakeGitHub(prs)
    fake.fail = lambda params, n: (
        GhResponse(
            1,
            422,
            {},
            json.dumps({"message": "Validation Failed"}),
            "gh: Validation Failed (HTTP 422)",
        )
        if "merged:2026-02" in params["q"]
        else None
    )
    result, _ = collect(fake, date(2026, 1, 1), date(2026, 3, 31))
    assert result.missing == ["merged PRs 2026-02-01 to 2026-02-28: HTTP 422: Validation Failed"]
    assert len(result.merged) == 5
    assert result.reviewed_count == 7


def test_failed_later_page_keeps_earlier_pages() -> None:
    fake = FakeGitHub(spread(date(2026, 1, 1), 25, 10))  # 250
    fake.fail = lambda params, n: (
        GhResponse(1, 502, {}, '{"message": "Server Error"}', "gh: Server Error (HTTP 502)")
        if params["page"] == "3"
        else None
    )
    result, _ = collect(fake, date(2026, 1, 1), date(2026, 1, 31))
    assert len(result.merged) == 200
    assert "kept 200 of 250" in result.missing[0]
    assert "HTTP 502" in result.missing[0] and "after 6 attempts" in result.missing[0]
    # A server error that outlasts every retry stops the run instead of backing off again.
    assert result.missing[1:] == [
        "count of PRs you reviewed (not searched)",
        "count of issues you opened (not searched)",
    ]


def test_network_failure_retries_then_stops_searching() -> None:
    fake = FakeGitHub(make_prs(date(2026, 1, 9), 2) + make_prs(date(2026, 2, 9), 2, start_num=20))
    fake.fail = lambda params, n: (
        GhResponse(1, None, {}, "", "error connecting to api.github.com")
        if "merged:2026-02" in params["q"]
        else None
    )
    clock = FakeClock()
    result, _ = collect(fake, date(2026, 1, 1), date(2026, 3, 31), clock)
    assert len(result.merged) == 2
    assert result.missing[0].startswith("merged PRs 2026-02-01 to 2026-02-28: error connecting")
    assert "merged PRs 2026-03-01 to 2026-03-31 (not searched)" in result.missing
    assert [s for s in clock.sleeps if s >= 10] == [10.0, 20.0, 40.0, 80.0, 120.0]


def test_auth_failure_is_not_retried() -> None:
    fake = FakeGitHub([])
    fake.fail = lambda params, n: GhResponse(1, 401, {}, '{"message": "Bad credentials"}', "")
    with pytest.raises(SearchError):
        make_client(fake).search("is:pr")
    assert len(fake.calls) == 1


def test_incomplete_results_is_rechecked_then_noted() -> None:
    fake = FakeGitHub(make_prs(date(2026, 4, 2), 2))
    original = fake.respond

    def flaky(params: dict[str, str]) -> dict:
        data = original(params)
        if "merged:" in params["q"]:
            data["incomplete_results"] = True
        return data

    fake.respond = flaky
    result, _ = collect(fake, date(2026, 4, 1), date(2026, 4, 30))
    assert len(result.merged) == 2
    assert any("incomplete results" in n for n in result.notes)
    assert len(fake.merged_calls()) == 2  # asked once more before noting


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _pr(repo: str, n: int, when: datetime, title: str | None = None) -> MergedPR:
    return MergedPR(
        repo, n, title or f"Change {repo} {n}", f"https://github.com/{repo}/pull/{n}", when
    )


def test_grouping_sorts_repos_by_count_and_prs_newest_first_with_no_caps() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    prs = [_pr("example-org/big", i, t0 + timedelta(days=i)) for i in range(1, 41)]
    prs += [_pr("example-org/zeta", i, t0 + timedelta(days=i)) for i in range(1, 6)]
    prs += [_pr("example-org/alpha", i, t0 + timedelta(days=i)) for i in range(1, 6)]
    groups = group_by_repo(prs)
    assert [g[0] for g in groups] == ["example-org/big", "example-org/alpha", "example-org/zeta"]
    big = groups[0][1]
    assert [p.number for p in big] == list(range(40, 0, -1))

    result = sr.SelfReviewResult(
        login=LOGIN,
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        range_label="2026",
        merged=prs,
        reviewed_count=12,
        issues_count=4,
        generated_at=t0,
    )
    md = render_self_review_markdown(result, UTC)
    page = render_self_review_html(result, UTC)
    for p in prs:
        assert p.url in md and p.url in page
    assert md.index("### example-org/big (40 merged PRs)") < md.index("### example-org/alpha")
    first_big = md.index("example-org/big/pull/40")
    assert first_big < md.index("example-org/big/pull/1)")
    assert "| Merged pull requests you authored | 50 |" in md
    assert "| Repositories with merged pull requests | 3 |" in md
    assert "Pick up to three things" in md and "Pick up to three things" in page
    assert "INCOMPLETE" not in md and "INCOMPLETE" not in page
    assert '<details id="repo-example-org-big">' in page  # long repo starts collapsed
    assert '<details id="repo-example-org-alpha" open>' in page


def test_dates_show_in_local_time_zone() -> None:
    tz = timezone(timedelta(hours=-5))
    pr = _pr("example-org/alpha", 9, datetime(2026, 3, 1, 3, 0, tzinfo=UTC))
    result = sr.SelfReviewResult(
        login=LOGIN,
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        range_label="2026",
        merged=[pr],
        reviewed_count=0,
        issues_count=0,
        generated_at=pr.merged_at,
    )
    assert "- 2026-02-28 [" in render_self_review_markdown(result, tz)
    assert "2026-02-28" in render_self_review_html(result, tz)


def test_titles_are_escaped() -> None:
    pr = _pr("example-org/alpha", 1, datetime(2026, 5, 1, tzinfo=UTC), "<script>x</script> [a](b)")
    result = sr.SelfReviewResult(
        login=LOGIN,
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        range_label="2026",
        merged=[pr],
        reviewed_count=0,
        issues_count=0,
        generated_at=pr.merged_at,
    )
    page = render_self_review_html(result, UTC)
    assert "<script>x" not in page and "&lt;script&gt;x" in page
    md = render_self_review_markdown(result, UTC)
    assert r"\<script\>x\</script\> \[a\](b)" in md


# ---------------------------------------------------------------------------
# gh plumbing and CLI wiring
# ---------------------------------------------------------------------------


def test_run_gh_parses_include_output_with_crlf(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = (
        "HTTP/2.0 403 Forbidden\r\nRetry-After: 3\r\nX-Ratelimit-Remaining: 0\r\n\r\n"
        '{"message": "You have exceeded a secondary rate limit"}'
    )

    def fake_run(cmd, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return subprocess.CompletedProcess(
            cmd, 1, stdout=stdout, stderr="gh: rate limit (HTTP 403)"
        )

    monkeypatch.setattr(sr.subprocess, "run", fake_run)
    resp = sr.run_gh(["api", "-i", "-X", "GET", "search/issues"])
    assert resp.status == 403 and resp.returncode == 1
    assert resp.headers["retry-after"] == "3"
    assert json.loads(resp.body)["message"].startswith("You have exceeded")


def _install_fake_gh(
    monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub, sleeps: list[float]
) -> None:
    def fake_run(cmd, **kwargs):
        args = list(cmd[1:])
        if args[:2] == ["api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{LOGIN}\n", stderr="")
        resp = fake(args)
        stdout = f"HTTP/2.0 {resp.status} OK\r\nContent-Type: application/json\r\n\r\n{resp.body}"
        return subprocess.CompletedProcess(cmd, resp.returncode, stdout=stdout, stderr=resp.stderr)

    monkeypatch.setattr(sr.subprocess, "run", fake_run)
    monkeypatch.setattr(sr, "_default_sleep", sleeps.append)

    def no_config(*_a, **_k):
        raise AssertionError("self-review must not read a config file")

    monkeypatch.setattr(cli, "load_config", no_config)


def test_cli_self_review_runs_without_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeGitHub(
        make_prs(date(2026, 1, 15), 3)
        + make_prs(date(2026, 1, 20), 2, repo="example-org/beta", start_num=10)
    )
    sleeps: list[float] = []
    _install_fake_gh(monkeypatch, fake, sleeps)

    code = cli.main(
        ["self-review", "--from", "2026-01-01", "--to", "2026-01-31", "--out", "reports-out"]
    )
    assert code == 0
    out = tmp_path / "reports-out"
    md = (out / f"activity-rollup-{LOGIN}-2026-01-01_to_2026-01-31.md").read_text(encoding="utf-8")
    assert (out / f"activity-rollup-{LOGIN}-2026-01-01_to_2026-01-31.html").exists()
    assert f"# GitHub work for @{LOGIN}, 2026-01-01 to 2026-01-31" in md
    assert (
        "### example-org/alpha (3 merged PRs)" in md and "### example-org/beta (2 merged PRs)" in md
    )
    assert sleeps  # pacing went through the swappable sleep, not real time


def test_cli_year_flag_names_files_by_year(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub(make_prs(date(2026, 6, 1), 1))
    _install_fake_gh(monkeypatch, fake, [])
    code = cli.main(["self-review", "--year", "2026", "--login", LOGIN, "--out", str(tmp_path)])
    assert code == 0
    assert (tmp_path / f"activity-rollup-{LOGIN}-2026.md").exists()
    assert len(fake.merged_calls()) == 12


def test_cli_rejects_year_with_from(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(
        ["self-review", "--year", "2026", "--from", "2026-01-01", "--out", str(tmp_path)]
    )
    assert code == sr.EXIT_SETUP
    assert "either --year or --from" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_missing_gh_login_exits_with_setup_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def runner(args: list[str]) -> GhResponse:
        return GhResponse(
            4, None, {}, "", "To get started with GitHub CLI, please run:  gh auth login"
        )

    code = sr.run_self_review(year=2026, out_dir=tmp_path, runner=runner)
    assert code == sr.EXIT_SETUP
    assert "gh auth login" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())
