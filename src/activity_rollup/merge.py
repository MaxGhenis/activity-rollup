"""Merge multiple teammates' redacted team-share JSON bundles into one team rollup."""

from __future__ import annotations

import html
import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def load_team_bundles(paths: list[Path], *, allow_private: bool = False) -> list[dict[str, Any]]:
    """Load and validate activity-rollup/v1 JSON bundles (fail-closed on private bundles)."""
    bundles: list[dict[str, Any]] = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("schema_version") != "activity-rollup/v1":
            raise ValueError(f"{p}: unsupported schema_version {data.get('schema_version')!r}")
        if data.get("mode") != "team" and not allow_private:
            raise ValueError(
                f"{p}: refuses to merge non-team bundle (mode={data.get('mode')!r}); "
                "export with --mode team first or pass --allow-private explicitly"
            )
        bundles.append(data)
    return bundles


def merge_bundles(bundles: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine multiple teammates' weekly bundles into a single org-level rollup."""
    if not bundles:
        raise ValueError("Need at least one bundle to merge")

    starts = [b["window"]["start"] for b in bundles if b.get("window", {}).get("start")]
    ends = [b["window"]["end"] for b in bundles if b.get("window", {}).get("end")]

    members: list[dict[str, Any]] = []
    all_projects: list[dict[str, Any]] = []
    all_signals: list[dict[str, Any]] = []
    totals = defaultdict(int)
    meeting_hours = 0.0
    by_org: dict[str, int] = defaultdict(int)

    for b in bundles:
        u = b.get("user") or {}
        name = str(u.get("name") or u.get("handle") or "Unknown")
        sb = b.get("scoreboard") or {}
        ai = b.get("ai_summary") or {}

        members.append(
            {
                "name": name,
                "handle": u.get("handle", ""),
                "github_username": u.get("github_username", ""),
                "window": b.get("window", {}),
                "headline": ai.get("headline", ""),
                "scoreboard": sb,
            }
        )

        for k in (
            "prs_merged",
            "prs_opened",
            "prs_reviewed",
            "issues_opened",
            "meetings_count",
            "direct_agent_sessions",
            "fleet_runs",
            "slack_sent_msgs",
            "total_events",
        ):
            totals[k] += int(sb.get(k) or 0)
        meeting_hours += float(sb.get("meeting_hours") or 0.0)
        for org, cnt in (sb.get("by_org") or {}).items():
            by_org[org] += int(cnt)

        for proj in ai.get("projects") or []:
            all_projects.append({"contributor": name, **proj})
        for sig in b.get("teamverse_signals") or []:
            all_signals.append({"contributor": name, **sig})

    return {
        "schema_version": "activity-rollup-team/v1",
        "window": {
            "start": min(starts) if starts else "",
            "end": max(ends) if ends else "",
        },
        "contributors": [m["name"] for m in members],
        "scoreboard": {
            **dict(totals),
            "meeting_hours": round(meeting_hours, 1),
            "by_org": dict(by_org),
        },
        "members": members,
        "projects": all_projects,
        "teamverse_signals": all_signals,
    }


def render_merged_markdown(merged: dict[str, Any]) -> str:
    w = merged["window"]
    sb = merged["scoreboard"]
    lines: list[str] = [
        f"# Team activity rollup ({w['start']} to {w['end']})",
        "",
        f"Contributors: **{', '.join(merged['contributors'])}**",
        "",
        "## Combined scoreboard",
        "",
        "| Metric | Total |",
        "|---|---:|",
        f"| PRs merged | {sb.get('prs_merged', 0)} |",
        f"| PRs reviewed | {sb.get('prs_reviewed', 0)} |",
        f"| Meetings attended | {sb.get('meetings_count', 0)} ({sb.get('meeting_hours', 0)}h) |",
        f"| Direct agent sessions | {sb.get('direct_agent_sessions', 0)} |",
        f"| Automated fleet runs | {sb.get('fleet_runs', 0):,} |",
        "",
        "## Per-person summary",
        "",
        "| Person | PRs merged | Reviewed | Meetings | Direct agents | Headline |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for m in merged["members"]:
        msb = m["scoreboard"]
        lines.append(
            f"| {m['name']} | {msb.get('prs_merged', 0)} | {msb.get('prs_reviewed', 0)} | "
            f"{msb.get('meetings_count', 0)} ({msb.get('meeting_hours', 0)}h) | "
            f"{msb.get('direct_agent_sessions', 0)} | {m['headline']} |"
        )
    lines.append("")

    if merged["projects"]:
        lines.extend(["## Projects across contributors", ""])
        for org in ("axiom", "policyengine", "both", "other"):
            org_p = [p for p in merged["projects"] if p.get("org") == org]
            if not org_p:
                continue
            lines.extend([f"### {org.title()}", ""])
            for p in org_p:
                lines.append(f"- **{p['name']}** (*{p['contributor']}*): {p.get('status_note', '')}")
                for item in (p.get("shipped_or_decided") or [])[:3]:
                    lines.append(f"  - {item}")
            lines.append("")

    return "\n".join(lines)


def render_merged_html(merged: dict[str, Any]) -> str:
    w = merged["window"]
    sb = merged["scoreboard"]
    safe_json = json.dumps(merged, ensure_ascii=False).replace("</", "<\\/")
    title = f"Team activity rollup ({w['start']} to {w['end']})"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Inter", system-ui, sans-serif; margin: 0; background: #fafafa; color: #111827; font-size: 14px; line-height: 1.5; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 32px 24px 64px; }}
  h1 {{ margin: 0; font-size: 24px; font-weight: 600; }}
  .sub {{ color: #6b7280; margin-top: 4px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin: 20px 0; }}
  .kpi {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 14px 16px; }}
  .kpi-l {{ font-size: 12px; color: #6b7280; }}
  .kpi-v {{ font-size: 22px; font-weight: 600; margin-top: 2px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(420px, 1fr)); gap: 14px; margin-top: 16px; }}
  .card {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 16px 18px; }}
  .pill {{ font-family: ui-monospace, monospace; font-size: 11px; padding: 2px 7px; border-radius: 999px; background: #f3f4f6; }}
  .filters {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0; }}
  .btn {{ border: 1px solid #d1d5db; background: #fff; border-radius: 999px; padding: 5px 12px; cursor: pointer; font-size: 12px; }}
  .btn.active {{ background: #111827; color: #fff; border-color: #111827; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{html.escape(title)}</h1>
  <div class="sub">{html.escape(', '.join(merged['contributors']))}</div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-l">PRs merged</div><div class="kpi-v">{sb.get('prs_merged', 0)}</div></div>
    <div class="kpi"><div class="kpi-l">PRs reviewed</div><div class="kpi-v">{sb.get('prs_reviewed', 0)}</div></div>
    <div class="kpi"><div class="kpi-l">Meetings</div><div class="kpi-v">{sb.get('meetings_count', 0)} ({sb.get('meeting_hours', 0)}h)</div></div>
    <div class="kpi"><div class="kpi-l">Direct agent sessions</div><div class="kpi-v">{sb.get('direct_agent_sessions', 0)}</div></div>
    <div class="kpi"><div class="kpi-l">Fleet runs</div><div class="kpi-v">{sb.get('fleet_runs', 0):,}</div></div>
  </div>
  <div class="filters" id="filters"></div>
  <div class="grid" id="projects"></div>
</div>
<script>
const DATA = {safe_json};
let orgFilter = 'all';
let personFilter = 'all';
function esc(s) {{ return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c])); }}
function render() {{
  const orgs = ['all', 'axiom', 'policyengine', 'both'];
  const people = ['all', ...DATA.contributors];
  document.getElementById('filters').innerHTML =
    orgs.map(o => `<button class="btn ${{orgFilter===o?'active':''}}" onclick="orgFilter='${{o}}';render()">${{o==='all'?'All orgs':o}}</button>`).join('') +
    people.map(p => `<button class="btn ${{personFilter===p?'active':''}}" onclick="personFilter='${{p.replace(/'/g,"\\\\'")}}';render()">${{p==='all'?'Everyone':esc(p)}}</button>`).join('');
  const list = DATA.projects.filter(p => (orgFilter==='all' || p.org===orgFilter) && (personFilter==='all' || p.contributor===personFilter));
  document.getElementById('projects').innerHTML = list.map(p => `
    <div class="card">
      <div style="display:flex;justify-content:space-between;gap:8px">
        <strong>${{esc(p.name)}}</strong>
        <span class="pill">${{esc(p.org)}} · ${{esc(p.contributor)}}</span>
      </div>
      <p style="margin:8px 0">${{esc(p.status_note)}}</p>
      <ul style="margin:0;padding-left:18px">${{(p.shipped_or_decided||[]).map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul>
    </div>
  `).join('') || '<div class="card">No projects match the active filter.</div>';
}}
render();
</script>
</body>
</html>
"""
