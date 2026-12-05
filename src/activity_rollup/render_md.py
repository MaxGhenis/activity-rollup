"""Markdown and portable JSON renderers (both private and team-shareable modes)."""

from __future__ import annotations

import json
from typing import Any

from .config import RollupConfig
from .models import ActivityEvent, CollectorStatus
from .rollup import build_workstreams, compute_scoreboard, daily_series, local_day

ORG_ORDER = ["axiom", "policyengine", "both", "personal", "other"]
ORG_LABELS = {
    "axiom": "Axiom",
    "policyengine": "PolicyEngine",
    "both": "Cross-org (Axiom + PolicyEngine)",
    "personal": "Personal",
    "other": "Other / uncategorized",
}


def render_markdown(
    events: list[ActivityEvent],
    config: RollupConfig,
    *,
    start_label: str,
    end_label: str,
    mode: str = "private",
    statuses: list[CollectorStatus] | None = None,
    dropped_counts: dict[str, int] | None = None,
    ai_summary: dict[str, Any] | None = None,
) -> str:
    """Render a clean, scannable Markdown activity digest."""
    sb = compute_scoreboard(events)
    workstreams = build_workstreams(events)
    days = daily_series(events, config.timezone)

    scope_tag = "Team-shareable digest (redacted)" if mode == "team" else "Private local activity rollup"
    lines: list[str] = [
        f"# {config.user_name} — {scope_tag}",
        "",
        f"Window: **{start_label}** to **{end_label}** ({config.timezone})",
        "",
    ]

    if ai_summary:
        if ai_summary.get("headline"):
            lines.extend([f"**{ai_summary['headline']}**", ""])
        if ai_summary.get("executive_bullets"):
            lines.append("## Executive summary")
            lines.append("")
            for b in ai_summary["executive_bullets"]:
                lines.append(f"- {b}")
            lines.append("")
        if ai_summary.get("projects"):
            lines.append("## Projects")
            lines.append("")
            for p in ai_summary["projects"]:
                org_lbl = ORG_LABELS.get(p.get("org", ""), p.get("org", ""))
                lines.append(f"### {p['name']} ({org_lbl})")
                lines.append("")
                if p.get("status_note"):
                    lines.append(p["status_note"])
                    lines.append("")
                if p.get("shipped_or_decided"):
                    lines.append("**Shipped & decided:**")
                    for item in p["shipped_or_decided"]:
                        lines.append(f"- {item}")
                    lines.append("")
                if p.get("signals"):
                    lines.append("**Signals:**")
                    for sig in p["signals"]:
                        link = f" ([link]({sig['url']}))" if sig.get("url") else ""
                        lines.append(f"- `{sig.get('source','')}` {sig.get('date','')}: {sig.get('fact','')}{link}")
                    lines.append("")
                if p.get("open_or_next"):
                    lines.append("**Open / next:**")
                    for item in p["open_or_next"]:
                        lines.append(f"- {item}")
                    lines.append("")
        if ai_summary.get("trends"):
            lines.append("## Patterns & trends")
            lines.append("")
            for t in ai_summary["trends"]:
                lines.append(f"- {t}")
            lines.append("")

    lines.extend([
        "## Scoreboard",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| PRs merged (authored) | {sb['prs_merged']} |",
        f"| PRs opened (not yet merged) | {sb['prs_opened']} |",
        f"| PRs reviewed | {sb['prs_reviewed']} |",
        f"| Issues filed | {sb['issues_opened']} |",
        f"| Meetings attended | {sb['meetings_count']} ({sb['meeting_hours']}h) |",
        f"| Direct agent sessions (CC / Codex / Antigravity) | {sb['direct_agent_sessions']} |",
        f"| Automated fleet runs | {sb['fleet_runs']:,} |",
    ])
    if mode == "private":
        lines.extend(
            [
                f"| Emails sent | {sb['emails_sent']} |",
                f"| Slack messages sent | {sb['slack_sent_msgs']} |",
                f"| Signal messages sent | {sb['signal_sent_msgs']} |",
                f"| CoS decisions ruled / closed / filed | {sb['decisions_ruled']} / {sb['decisions_closed']} / {sb['decisions_filed']} |",
                f"| Work items surfaced from personal accounts | {sb['work_from_personal']} |",
            ]
        )
    lines.append("")

    # Org breakdown
    lines.append("## Activity by organization")
    lines.append("")
    for org in ORG_ORDER:
        org_evs = [e for e in events if e.org == org]
        if not org_evs:
            continue
        org_ws = [w for w in workstreams if w.org == org]
        org_sb = compute_scoreboard(org_evs)
        lines.append(f"### {ORG_LABELS.get(org, org.title())}")
        lines.append("")
        summary_bits = []
        if org_sb["prs_merged"]:
            summary_bits.append(f"{org_sb['prs_merged']} PRs merged")
        if org_sb["prs_reviewed"]:
            summary_bits.append(f"{org_sb['prs_reviewed']} reviewed")
        if org_sb["meetings_count"]:
            summary_bits.append(f"{org_sb['meetings_count']} meetings ({org_sb['meeting_hours']}h)")
        if org_sb["direct_agent_sessions"]:
            summary_bits.append(f"{org_sb['direct_agent_sessions']} direct agent sessions")
        if org_sb["fleet_runs"]:
            summary_bits.append(f"{org_sb['fleet_runs']:,} fleet runs")
        if mode == "private" and org_sb["emails_sent"]:
            summary_bits.append(f"{org_sb['emails_sent']} emails sent")
        if summary_bits:
            lines.append("Summary: " + " · ".join(summary_bits) + ".")
            lines.append("")

        for ws in org_ws[:12]:
            bits = []
            if ws.stats["prs_merged"]:
                bits.append(f"{ws.stats['prs_merged']} merged")
            if ws.stats["prs_opened"]:
                bits.append(f"{ws.stats['prs_opened']} opened")
            if ws.stats["prs_reviewed"]:
                bits.append(f"{ws.stats['prs_reviewed']} reviewed")
            if ws.stats["meetings"]:
                bits.append(f"{ws.stats['meetings']} meetings")
            if ws.stats["direct_sessions"]:
                bits.append(f"{ws.stats['direct_sessions']} direct sessions")
            if ws.stats["fleet_runs"]:
                bits.append(f"{ws.stats['fleet_runs']:,} fleet runs")
            if ws.stats["emails_sent"] and mode == "private":
                bits.append(f"{ws.stats['emails_sent']} sent emails")
            badge = f" ({', '.join(bits)})" if bits else f" ({ws.total_count} events)"
            lines.append(f"- **{ws.title}**{badge}")
            for h in ws.highlights[:3]:
                acct_note = (
                    f" [via {h.account}]"
                    if (mode == "private" and h.account_scope == "personal" and org in ("axiom", "policyengine", "both"))
                    else ""
                )
                link = f" ([link]({h.url}))" if h.url and h.url.startswith("http") else ""
                lines.append(f"  - {local_day(h.ts, config.timezone)}: {h.title}{acct_note}{link}")
        lines.append("")

    # Daily cadence table
    if days:
        lines.extend(
            [
                "## Daily cadence",
                "",
                "| Date | Direct | PRs | Meetings | Inbound | Fleet batches |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for d in days:
            lines.append(
                f"| {d['day']} | {d['direct']} | {d['prs']} | {d['meetings']} | {d['inbound']} | {d['fleet']} |"
            )
        lines.append("")

    # Redaction audit (team mode)
    if mode == "team" and dropped_counts:
        total_dropped = sum(dropped_counts.values())
        lines.extend(
            [
                "## Redaction audit",
                "",
                f"Withheld {total_dropped} private/local events before generating this shareable view:",
                "",
            ]
        )
        for reason, cnt in sorted(dropped_counts.items(), key=lambda kv: -kv[1]):
            lines.append(f"- `{reason}`: {cnt}")
        lines.append("")

    # Source coverage table (honest reporting)
    if statuses:
        lines.extend(
            [
                "## Source coverage",
                "",
                "| Source | Status | Events | Notes |",
                "|---|---|---:|---|",
            ]
        )
        for s in statuses:
            st = "ok" if s.ok else f"error: {s.error}"
            lines.append(f"| {s.source} | {st} | {s.events_collected} | {s.note} |")
        lines.append("")

    return "\n".join(lines)


def render_json_bundle(
    events: list[ActivityEvent],
    config: RollupConfig,
    *,
    start_label: str,
    end_label: str,
    mode: str = "private",
    statuses: list[CollectorStatus] | None = None,
    dropped_counts: dict[str, int] | None = None,
    ai_summary: dict[str, Any] | None = None,
) -> str:
    """Export a structured JSON bundle (portable across teammates / Teamverse)."""
    sb = compute_scoreboard(events)
    workstreams = build_workstreams(events)
    payload: dict[str, Any] = {
        "schema_version": "activity-rollup/v1",
        "mode": mode,
        "user": {
            "name": config.user_name,
            "handle": config.user_handle,
            "github_username": config.github_username,
        },
        "window": {
            "start": start_label,
            "end": end_label,
            "timezone": config.timezone,
        },
        "ai_summary": ai_summary,
        "teamverse_signals": (ai_summary or {}).get("teamverse_signals", []),
        "scoreboard": sb,
        "daily": daily_series(events, config.timezone),
        "workstreams": [
            {
                "key": w.key,
                "org": w.org,
                "title": w.title,
                "sources": w.sources,
                "direct_count": w.direct_count,
                "fleet_count": w.fleet_count,
                "inbound_count": w.inbound_count,
                "total_count": w.total_count,
                "stats": w.stats,
                "highlight_ids": [h.id for h in w.highlights],
            }
            for w in workstreams
        ],
        "events": [e.to_dict() for e in events],
        "redaction_dropped": dropped_counts or {},
        "collector_statuses": [
            {
                "source": s.source,
                "ok": s.ok,
                "events_collected": s.events_collected,
                "note": s.note,
                "error": s.error,
            }
            for s in (statuses or [])
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)
