"""GitHub collector via `gh` CLI (PRs authored/merged, reviewed, issues filed)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, date, datetime, timedelta

from ..config import RollupConfig
from ..models import (
    ORG_OTHER,
    ORG_PERSONAL,
    ORIGIN_DIRECT,
    ActivityEvent,
)


def _run_gh(args: list[str], timeout: int = 90) -> list[dict]:
    res = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:240] or f"gh exited {res.returncode}")
    raw = res.stdout.strip()
    if not raw:
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else []


def _day_chunks(start_date: date, end_date: date, chunk_days: int = 3) -> list[tuple[str, str]]:
    """Split a date range into small windows to stay under gh search's per-query cap."""
    chunks: list[tuple[str, str]] = []
    cur = start_date
    while cur <= end_date:
        nxt = min(cur + timedelta(days=chunk_days - 1), end_date)
        chunks.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)
    return chunks


def _norm_ts(iso: str | None, fallback_date: str) -> str:
    if not iso:
        return f"{fallback_date}T12:00:00Z"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return f"{fallback_date}T12:00:00Z"


def collect_github(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect PRs authored/merged, PRs reviewed, and issues authored in [start_dt, end_dt]."""
    if not config.github_enabled or not config.github_username:
        return [], "disabled"

    user = config.github_username
    allowed_orgs = {o.lower() for o in config.github_orgs}
    include_personal = config.github_include_personal

    start_d = start_dt.date()
    end_d = end_dt.date()
    chunks = _day_chunks(start_d, end_d, chunk_days=2)

    events_by_key: dict[str, ActivityEvent] = {}
    counts = {"pr_merged": 0, "pr_opened": 0, "pr_reviewed": 0, "issue_opened": 0}

    def _in_scope(repo_full: str) -> tuple[bool, str]:
        owner = repo_full.split("/")[0].lower() if "/" in repo_full else ""
        if allowed_orgs and owner in allowed_orgs:
            return True, "work"
        if include_personal and owner == user.lower():
            return True, "personal"
        if not allowed_orgs:
            return True, "work"
        # Keep cross-org external PRs/reviews if include_personal is on
        if include_personal:
            return True, "personal"
        return False, "other"

    pr_fields = "number,title,url,state,createdAt,updatedAt,closedAt,repository,author,isDraft"
    issue_fields = "number,title,url,state,createdAt,updatedAt,repository,author"

    for c_start, c_end in chunks:
        rng = f"{c_start}..{c_end}"

        # 1. Authored & merged PRs
        merged = _run_gh(
            [
                "search",
                "prs",
                f"--author={user}",
                "--merged",
                f"--merged-at={rng}",
                "--limit=200",
                f"--json={pr_fields}",
            ]
        )
        for pr in merged:
            repo = (pr.get("repository") or {}).get("nameWithOwner", "")
            ok, scope = _in_scope(repo)
            if not ok:
                continue
            num = pr.get("number")
            native_id = f"pr_merged:{repo}#{num}"
            ts = _norm_ts(pr.get("closedAt") or pr.get("updatedAt"), c_end)
            ev = ActivityEvent(
                source="github",
                native_id=native_id,
                ts=ts,
                title=f"Merged PR #{num}: {pr.get('title', '')}",
                action="pr_merged",
                org=ORG_PERSONAL if scope == "personal" else ORG_OTHER,
                workstream=repo,
                actor=user,
                direction="outbound",
                origin=ORIGIN_DIRECT,
                account=user,
                account_scope=scope,
                url=pr.get("url", ""),
                metadata={"repo": repo, "number": num, "state": "merged"},
            )
            if native_id not in events_by_key:
                counts["pr_merged"] += 1
            events_by_key[native_id] = ev

        # 2. Opened PRs (not already captured as merged in same window)
        opened = _run_gh(
            [
                "search",
                "prs",
                f"--author={user}",
                f"--created={rng}",
                "--limit=200",
                f"--json={pr_fields}",
            ]
        )
        for pr in opened:
            repo = (pr.get("repository") or {}).get("nameWithOwner", "")
            ok, scope = _in_scope(repo)
            if not ok:
                continue
            num = pr.get("number")
            if f"pr_merged:{repo}#{num}" in events_by_key:
                continue
            native_id = f"pr_opened:{repo}#{num}"
            ts = _norm_ts(pr.get("createdAt"), c_start)
            state = "draft" if pr.get("isDraft") else str(pr.get("state", "open")).lower()
            ev = ActivityEvent(
                source="github",
                native_id=native_id,
                ts=ts,
                title=f"Opened PR #{num} ({state}): {pr.get('title', '')}",
                action="pr_opened",
                org=ORG_PERSONAL if scope == "personal" else ORG_OTHER,
                workstream=repo,
                actor=user,
                direction="outbound",
                origin=ORIGIN_DIRECT,
                account=user,
                account_scope=scope,
                url=pr.get("url", ""),
                metadata={"repo": repo, "number": num, "state": state},
            )
            if native_id not in events_by_key:
                counts["pr_opened"] += 1
            events_by_key[native_id] = ev

        # 3. PRs reviewed by user (excluding self-authored)
        reviewed = _run_gh(
            [
                "search",
                "prs",
                f"--reviewed-by={user}",
                f"--updated={rng}",
                "--limit=200",
                f"--json={pr_fields}",
            ]
        )
        for pr in reviewed:
            author_login = ((pr.get("author") or {}).get("login") or "").lower()
            if author_login == user.lower():
                continue
            repo = (pr.get("repository") or {}).get("nameWithOwner", "")
            ok, scope = _in_scope(repo)
            if not ok:
                continue
            num = pr.get("number")
            native_id = f"pr_reviewed:{repo}#{num}"
            ts = _norm_ts(pr.get("updatedAt"), c_end)
            ev = ActivityEvent(
                source="github",
                native_id=native_id,
                ts=ts,
                title=f"Reviewed PR #{num} (by @{author_login}): {pr.get('title', '')}",
                action="pr_reviewed",
                org=ORG_PERSONAL if scope == "personal" else ORG_OTHER,
                workstream=repo,
                actor=user,
                direction="outbound",
                origin=ORIGIN_DIRECT,
                account=user,
                account_scope=scope,
                url=pr.get("url", ""),
                metadata={"repo": repo, "number": num, "pr_author": author_login},
            )
            if native_id not in events_by_key:
                counts["pr_reviewed"] += 1
            events_by_key[native_id] = ev

        # 4. Issues opened
        issues = _run_gh(
            [
                "search",
                "issues",
                f"--author={user}",
                f"--created={rng}",
                "--limit=200",
                f"--json={issue_fields}",
            ]
        )
        for issue in issues:
            repo = (issue.get("repository") or {}).get("nameWithOwner", "")
            ok, scope = _in_scope(repo)
            if not ok:
                continue
            num = issue.get("number")
            native_id = f"issue_opened:{repo}#{num}"
            ts = _norm_ts(issue.get("createdAt"), c_start)
            ev = ActivityEvent(
                source="github",
                native_id=native_id,
                ts=ts,
                title=f"Filed issue #{num}: {issue.get('title', '')}",
                action="issue_opened",
                org=ORG_PERSONAL if scope == "personal" else ORG_OTHER,
                workstream=repo,
                actor=user,
                direction="outbound",
                origin=ORIGIN_DIRECT,
                account=user,
                account_scope=scope,
                url=issue.get("url", ""),
                metadata={"repo": repo, "number": num, "state": str(issue.get("state", "open")).lower()},
            )
            if native_id not in events_by_key:
                counts["issue_opened"] += 1
            events_by_key[native_id] = ev

    note = (
        f"merged={counts['pr_merged']}, opened={counts['pr_opened']}, "
        f"reviewed={counts['pr_reviewed']}, issues={counts['issue_opened']}"
    )
    return list(events_by_key.values()), note
