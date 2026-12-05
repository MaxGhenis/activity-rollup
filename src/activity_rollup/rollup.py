"""Workstream clustering, daily rollups, and executive summary metrics."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .models import (
    ORIGIN_DIRECT,
    ORIGIN_FLEET,
    ORIGIN_INBOUND,
    ORIGIN_SYSTEM,
    ActivityEvent,
    WorkstreamSummary,
)


def local_day(iso_utc: str, tz_name: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    except ValueError:
        return iso_utc[:10]


def local_time_hm(iso_utc: str, tz_name: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%H:%M")
    except ValueError:
        return ""


def compute_scoreboard(events: list[ActivityEvent]) -> dict[str, Any]:
    """Compute top-line executive metrics separating direct action from fleet volume."""
    prs_merged = sum(1 for e in events if e.source == "github" and e.action == "pr_merged")
    prs_opened = sum(1 for e in events if e.source == "github" and e.action == "pr_opened")
    prs_reviewed = sum(1 for e in events if e.source == "github" and e.action == "pr_reviewed")
    issues_opened = sum(1 for e in events if e.source == "github" and e.action == "issue_opened")

    meetings = [e for e in events if e.source in ("calendar", "granola") and e.action == "meeting"]
    meeting_minutes = sum(
        float(e.metadata.get("recorded_minutes") or e.metadata.get("duration_minutes") or 0)
        for e in meetings
    )

    direct_agent_sessions = sum(
        1
        for e in events
        if e.source in ("claudecode", "codex", "antigravity") and e.origin == ORIGIN_DIRECT
    )
    fleet_runs = sum(
        int(e.metadata.get("session_count") or 1)
        for e in events
        if e.source in ("claudecode", "codex", "antigravity") and e.origin != ORIGIN_DIRECT
    )
    fleet_commits = sum(
        int(e.metadata.get("commits") or 0)
        for e in events
        if e.source in ("claudecode", "codex", "antigravity")
    )
    total_tokens = sum(
        int(e.metadata.get("tokens") or 0)
        for e in events
        if e.source in ("claudecode", "codex", "antigravity")
    )

    emails_sent = sum(1 for e in events if e.source == "gmail" and e.action == "email_sent")
    emails_inbound = sum(1 for e in events if e.source == "gmail" and e.action == "email_received")
    slack_sent_msgs = sum(
        int(e.metadata.get("message_count") or 1)
        for e in events
        if e.source == "slack" and e.direction == "outbound"
    )
    signal_sent_msgs = sum(
        int(e.metadata.get("message_count") or 1)
        for e in events
        if e.source == "signal" and e.direction == "outbound"
    )
    decisions_ruled = sum(
        1 for e in events if e.source == "cos_decision" and e.action == "decision_ruled"
    )
    decisions_closed = sum(
        1
        for e in events
        if e.source == "cos_decision" and e.action in ("decision_ruled", "decision_closed")
    )
    decisions_filed = sum(
        1 for e in events if e.source == "cos_decision" and e.action == "decision_filed"
    )

    work_from_personal = sum(
        1
        for e in events
        if e.account_scope == "personal" and e.org in ("axiom", "policyengine", "both")
    )

    by_org: dict[str, int] = defaultdict(int)
    by_source: dict[str, int] = defaultdict(int)
    for e in events:
        by_org[e.org] += 1
        by_source[e.source] += 1

    return {
        "total_events": len(events),
        "direct_events": sum(1 for e in events if e.origin == ORIGIN_DIRECT),
        "prs_merged": prs_merged,
        "prs_opened": prs_opened,
        "prs_reviewed": prs_reviewed,
        "issues_opened": issues_opened,
        "meetings_count": len(meetings),
        "meeting_hours": round(meeting_minutes / 60.0, 1),
        "direct_agent_sessions": direct_agent_sessions,
        "fleet_runs": fleet_runs,
        "fleet_commits": fleet_commits,
        "total_tokens": total_tokens,
        "emails_sent": emails_sent,
        "emails_inbound": emails_inbound,
        "slack_sent_msgs": slack_sent_msgs,
        "signal_sent_msgs": signal_sent_msgs,
        "decisions_ruled": decisions_ruled,
        "decisions_closed": decisions_closed,
        "decisions_filed": decisions_filed,
        "work_from_personal": work_from_personal,
        "by_org": dict(by_org),
        "by_source": dict(by_source),
    }


def build_workstreams(events: list[ActivityEvent]) -> list[WorkstreamSummary]:
    """Cluster events into readable workstream cards grouped by (org, workstream)."""
    buckets: dict[tuple[str, str], list[ActivityEvent]] = defaultdict(list)
    for ev in events:
        ws = (ev.workstream or f"{ev.source}:{ev.org}").strip()
        buckets[(ev.org, ws)].append(ev)

    summaries: list[WorkstreamSummary] = []
    for (org, ws), evs in buckets.items():
        evs_sorted = sorted(evs, key=lambda e: e.ts, reverse=True)
        sources = sorted({e.source for e in evs_sorted})
        direct_c = sum(1 for e in evs_sorted if e.origin == ORIGIN_DIRECT)
        fleet_c = sum(
            int(e.metadata.get("session_count") or 1)
            for e in evs_sorted
            if e.origin in (ORIGIN_FLEET, ORIGIN_SYSTEM)
        )
        inbound_c = sum(1 for e in evs_sorted if e.origin == ORIGIN_INBOUND)

        # Pick highest-signal highlights: merged PRs, reviews, meetings, decisions ruled, sent emails, direct sessions
        priority_actions = {
            "decision_ruled": 0,
            "meeting": 1,
            "pr_merged": 2,
            "pr_reviewed": 3,
            "email_sent": 4,
            "slack_sent": 5,
            "pr_opened": 6,
            "agent_session": 7,
            "issue_opened": 8,
            "signal_sent": 9,
        }
        highlights = sorted(
            evs_sorted,
            key=lambda e: (priority_actions.get(e.action, 20), e.ts),
        )[:5]

        stats = {
            "prs_merged": sum(1 for e in evs_sorted if e.action == "pr_merged"),
            "prs_opened": sum(1 for e in evs_sorted if e.action == "pr_opened"),
            "prs_reviewed": sum(1 for e in evs_sorted if e.action == "pr_reviewed"),
            "issues_opened": sum(1 for e in evs_sorted if e.action == "issue_opened"),
            "meetings": sum(1 for e in evs_sorted if e.action == "meeting"),
            "direct_sessions": sum(
                1 for e in evs_sorted if e.action == "agent_session" and e.origin == ORIGIN_DIRECT
            ),
            "fleet_runs": sum(
                int(e.metadata.get("session_count") or 0)
                for e in evs_sorted
                if e.action == "fleet_batch"
            ),
            "emails_sent": sum(1 for e in evs_sorted if e.action == "email_sent"),
            "commits": sum(int(e.metadata.get("commits") or 0) for e in evs_sorted),
        }

        summaries.append(
            WorkstreamSummary(
                key=f"{org}::{ws}",
                org=org,
                title=ws,
                sources=sources,
                direct_count=direct_c,
                fleet_count=fleet_c,
                inbound_count=inbound_c,
                total_count=len(evs_sorted),
                first_ts=evs_sorted[-1].ts,
                last_ts=evs_sorted[0].ts,
                highlights=highlights,
                all_events=evs_sorted,
                stats=stats,
            )
        )

    # Sort workstreams by direct signal weight, then total events
    def _rank(w: WorkstreamSummary) -> tuple[int, int, int]:
        is_work = 1 if w.org in ("axiom", "policyengine", "both") else 0
        weight = (
            w.stats["prs_merged"] * 4
            + w.stats["prs_reviewed"] * 3
            + w.stats["meetings"] * 5
            + w.stats["direct_sessions"] * 2
            + w.stats["emails_sent"] * 2
            + w.direct_count
        )
        return (is_work, weight, w.total_count)

    summaries.sort(key=_rank, reverse=True)
    return summaries


def daily_series(events: list[ActivityEvent], tz_name: str) -> list[dict[str, Any]]:
    """Aggregate direct + inbound + fleet event counts per local calendar day."""
    days: dict[str, dict[str, int]] = defaultdict(
        lambda: {"direct": 0, "inbound": 0, "fleet": 0, "meetings": 0, "prs": 0}
    )
    for ev in events:
        d = local_day(ev.ts, tz_name)
        if ev.origin == ORIGIN_DIRECT:
            days[d]["direct"] += 1
        elif ev.origin == ORIGIN_INBOUND:
            days[d]["inbound"] += 1
        else:
            days[d]["fleet"] += 1
        if ev.action == "meeting":
            days[d]["meetings"] += 1
        if ev.source == "github" and ev.action in ("pr_merged", "pr_opened", "pr_reviewed"):
            days[d]["prs"] += 1

    return [{"day": d, **counts} for d, counts in sorted(days.items())]
