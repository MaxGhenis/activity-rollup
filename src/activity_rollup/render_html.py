"""Self-contained interactive HTML renderer (zero CDN/build dependencies).

Design principles:
- Restraint, clarity, sentence-case headings, zero emoji icons.
- Separates direct work from automated fleet throughput by default.
- Interactive filters for organization, lens (direct/inbound/all), source,
  personal-account work surfacing, live search, and team-share preview.
"""

from __future__ import annotations

import html
import json
from typing import Any

from .config import RollupConfig
from .models import ActivityEvent, CollectorStatus
from .rollup import build_workstreams, compute_scoreboard, daily_series, local_day, local_time_hm


def render_html(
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
    """Render a standalone interactive HTML file with embedded client-side filtering."""
    sb = compute_scoreboard(events)
    days = daily_series(events, config.timezone)
    workstreams = build_workstreams(events)

    # Compact JSON payload embedded directly in the page (safely escaped for </script>)
    client_events: list[dict[str, Any]] = []
    for e in events:
        client_events.append(
            {
                "id": e.id,
                "ts": e.ts,
                "day": local_day(e.ts, config.timezone),
                "hm": local_time_hm(e.ts, config.timezone),
                "source": e.source,
                "org": e.org,
                "workstream": e.workstream,
                "actor": e.actor,
                "direction": e.direction,
                "origin": e.origin,
                "account": e.account,
                "account_scope": e.account_scope,
                "action": e.action,
                "title": e.title,
                "summary": e.summary,
                "url": e.url if e.url.startswith("http") else "",
                "visibility": e.visibility,
                "flags": e.redaction_flags,
                "meta": {
                    k: v
                    for k, v in e.metadata.items()
                    if k in ("repo", "commits", "session_count", "duration_minutes", "recorded_minutes", "message_count", "tokens")
                },
            }
        )

    payload = {
        "mode": mode,
        "user": config.user_name,
        "window": {"start": start_label, "end": end_label, "tz": config.timezone},
        "scoreboard": sb,
        "days": days,
        "events": client_events,
        "statuses": [
            {
                "source": s.source,
                "ok": s.ok,
                "events_collected": s.events_collected,
                "note": s.note,
                "error": s.error,
                "duration_ms": s.duration_ms,
            }
            for s in (statuses or [])
        ],
        "dropped": dropped_counts or {},
        "workstream_count": len(workstreams),
        "ai_summary": ai_summary,
    }

    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    title_text = (
        f"{config.user_name} — Team-shareable activity ({start_label} to {end_label})"
        if mode == "team"
        else f"{config.user_name} — Activity rollup ({start_label} to {end_label})"
    )
    badge_text = "Team-shareable (redacted)" if mode == "team" else "Private local view"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title_text)}</title>
<style>
  :root {{
    --bg: #fafafa;
    --surface: #ffffff;
    --border: #e5e7eb;
    --border-strong: #d1d5db;
    --text: #111827;
    --muted: #6b7280;
    --subtle: #9ca3af;
    --axiom: #2563eb;
    --axiom-bg: #eff6ff;
    --pe: #0d9488;
    --pe-bg: #f0fdfa;
    --both: #7c3aed;
    --both-bg: #f5f3ff;
    --personal: #d97706;
    --personal-bg: #fffbeb;
    --other: #4b5563;
    --other-bg: #f3f4f6;
    --danger: #b91c1c;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", system-ui, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }}
  .container {{
    max-width: 1180px;
    margin: 0 auto;
    padding: 32px 24px 72px;
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-end;
    gap: 16px;
    padding-bottom: 20px;
    border-bottom: 1px solid var(--border);
  }}
  h1 {{
    margin: 0;
    font-size: 24px;
    font-weight: 600;
    letter-spacing: -0.02em;
  }}
  .subtitle {{
    color: var(--muted);
    margin-top: 4px;
    font-size: 13px;
  }}
  .mode-pill {{
    font-family: var(--mono);
    font-size: 12px;
    padding: 5px 10px;
    border-radius: 999px;
    border: 1px solid var(--border-strong);
    background: var(--surface);
    color: var(--text);
  }}
  .mode-pill.team {{
    border-color: #99f6e4;
    background: var(--pe-bg);
    color: #0f766e;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px;
    margin: 22px 0;
  }}
  .kpi {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }}
  .kpi-label {{
    font-size: 12px;
    color: var(--muted);
  }}
  .kpi-value {{
    font-size: 22px;
    font-weight: 600;
    letter-spacing: -0.02em;
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
  }}
  .kpi-sub {{
    font-size: 11px;
    color: var(--subtle);
    margin-top: 2px;
  }}
  .chart-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    margin-bottom: 20px;
  }}
  .section-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 12px;
  }}
  h2 {{
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }}
  .legend {{
    display: flex;
    gap: 14px;
    font-size: 12px;
    color: var(--muted);
  }}
  .legend-dot {{
    display: inline-block;
    width: 8px;
    height: 8px;
    border-radius: 2px;
    margin-right: 5px;
  }}
  .controls {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    margin-bottom: 20px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .control-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }}
  .control-label {{
    font-size: 12px;
    color: var(--muted);
    min-width: 72px;
  }}
  .pill {{
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    border-radius: 999px;
    padding: 4px 11px;
    font-size: 12px;
    cursor: pointer;
    transition: all 0.12s ease;
  }}
  .pill:hover {{ border-color: var(--border-strong); }}
  .pill.active {{
    background: var(--text);
    color: #fff;
    border-color: var(--text);
  }}
  .search-input {{
    flex: 1;
    min-width: 220px;
    padding: 6px 10px;
    border: 1px solid var(--border-strong);
    border-radius: 7px;
    font-size: 13px;
    font-family: var(--sans);
  }}
  .tabs {{
    display: flex;
    gap: 6px;
    margin-bottom: 16px;
  }}
  .tab {{
    padding: 7px 14px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
  }}
  .tab.active {{
    background: var(--text);
    color: #fff;
    border-color: var(--text);
  }}
  .ws-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
    gap: 14px;
  }}
  .ws-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .ws-top {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
  }}
  .ws-title {{
    font-weight: 600;
    font-size: 14px;
    word-break: break-word;
  }}
  .badge {{
    font-family: var(--mono);
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 999px;
    white-space: nowrap;
  }}
  .org-axiom {{ background: var(--axiom-bg); color: var(--axiom); }}
  .org-policyengine {{ background: var(--pe-bg); color: var(--pe); }}
  .org-both {{ background: var(--both-bg); color: var(--both); }}
  .org-personal {{ background: var(--personal-bg); color: var(--personal); }}
  .org-other {{ background: var(--other-bg); color: var(--other); }}
  .src-badge {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    background: var(--bg);
    border: 1px solid var(--border);
    padding: 1px 6px;
    border-radius: 5px;
  }}
  .acct-flag {{
    font-family: var(--mono);
    font-size: 10px;
    color: #92400e;
    background: #fef3c7;
    padding: 1px 5px;
    border-radius: 4px;
  }}
  .ws-stats {{
    font-size: 12px;
    color: var(--muted);
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .ws-list {{
    list-style: none;
    margin: 0;
    padding: 0;
    border-top: 1px solid var(--border);
    padding-top: 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .ws-list li {{
    font-size: 12.5px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }}
  .ev-meta {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--subtle);
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }}
  a {{ color: var(--axiom); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .day-group {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    margin-bottom: 14px;
    overflow: hidden;
  }}
  .day-header {{
    background: var(--bg);
    padding: 9px 16px;
    border-bottom: 1px solid var(--border);
    font-weight: 600;
    font-size: 13px;
    display: flex;
    justify-content: space-between;
  }}
  .ev-row {{
    padding: 10px 16px;
    border-bottom: 1px solid var(--border);
    display: grid;
    grid-template-columns: 52px 104px 1fr auto;
    gap: 12px;
    align-items: start;
  }}
  .ev-row:last-child {{ border-bottom: none; }}
  .ev-time {{
    font-family: var(--mono);
    font-size: 12px;
    color: var(--subtle);
    padding-top: 2px;
  }}
  .ev-title {{ font-weight: 500; }}
  .ev-summary {{ color: var(--muted); font-size: 12.5px; margin-top: 2px; }}
  .expand-btn {{
    background: none;
    border: none;
    color: var(--axiom);
    font-size: 12px;
    cursor: pointer;
    padding: 4px 0 0;
    text-align: left;
  }}
  .footer-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
  }}
  .footer-table th, .footer-table td {{
    padding: 8px 12px;
    border-bottom: 1px solid var(--border);
    text-align: left;
  }}
  .footer-table th {{ background: var(--bg); font-weight: 600; color: var(--muted); }}
  .status-err {{ color: var(--danger); font-family: var(--mono); }}
  .empty {{ padding: 28px; text-align: center; color: var(--muted); }}
  .exec-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 18px 20px;
    margin: 18px 0 20px;
  }}
  .exec-headline {{
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.01em;
    margin: 0 0 10px;
  }}
  .exec-bullets {{
    margin: 0;
    padding-left: 18px;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }}
  .exec-meta {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--subtle);
    margin-top: 10px;
  }}
  .proj-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(460px, 1fr));
    gap: 16px;
  }}
  .proj-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .proj-note {{
    color: var(--text);
    font-size: 13.5px;
    margin: 0;
  }}
  .proj-subhead {{
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    margin: 4px 0 4px;
  }}
  .proj-ul {{
    margin: 0;
    padding-left: 17px;
    font-size: 13px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  .sig-list {{
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 5px;
    font-size: 12.5px;
  }}
  @media (max-width: 720px) {{
    .ev-row {{ grid-template-columns: 1fr; gap: 4px; }}
    .proj-grid {{ grid-template-columns: 1fr; }}
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>{html.escape(config.user_name)} — Activity rollup</h1>
      <div class="subtitle">{html.escape(start_label)} to {html.escape(end_label)} · {html.escape(config.timezone)} · <span id="visible-count"></span></div>
    </div>
    <div class="mode-pill {'team' if mode == 'team' else ''}">{html.escape(badge_text)}</div>
  </header>

  <section class="kpi-grid" id="kpi-grid"></section>

  <section id="exec-summary"></section>

  <section class="chart-card">
    <div class="section-head">
      <h2>Daily activity</h2>
      <div class="legend">
        <span><i class="legend-dot" style="background:#111827"></i>Direct</span>
        <span><i class="legend-dot" style="background:#93c5fd"></i>Inbound</span>
        <span><i class="legend-dot" style="background:#d1d5db"></i>Fleet / system batches</span>
      </div>
    </div>
    <div id="daily-chart"></div>
  </section>

  <section class="controls">
    <div class="control-row">
      <span class="control-label">Org</span>
      <div id="org-pills" class="control-row"></div>
    </div>
    <div class="control-row">
      <span class="control-label">Lens</span>
      <div id="lens-pills" class="control-row"></div>
    </div>
    <div class="control-row">
      <span class="control-label">Source</span>
      <div id="source-pills" class="control-row"></div>
    </div>
    <div class="control-row">
      <span class="control-label">Search</span>
      <input id="search-box" class="search-input" type="search" placeholder="Filter by repo, title, person, or account">
      <div id="extra-toggles" class="control-row"></div>
    </div>
  </section>

  <div class="tabs" id="view-tabs">
    <button class="tab" data-view="projects" id="tab-projects" style="display:none">Projects (AI)</button>
    <button class="tab active" data-view="workstreams" id="tab-workstreams">Repos &amp; channels</button>
    <button class="tab" data-view="timeline">Chronological timeline</button>
    <button class="tab" data-view="coverage">Source coverage &amp; privacy</button>
  </div>

  <main id="main-view"></main>
</div>

<script>
const DATA = {safe_json};

const state = {{
  org: 'all',
  lens: 'direct',
  source: 'all',
  search: '',
  teamPreview: false,
  personalWorkOnly: false,
  view: DATA.ai_summary && DATA.ai_summary.projects && DATA.ai_summary.projects.length ? 'projects' : 'workstreams',
  expandedWs: new Set(),
}};

const ORG_LABELS = {{
  all: 'All',
  axiom: 'Axiom',
  policyengine: 'PolicyEngine',
  both: 'Cross-org',
  personal: 'Personal',
  other: 'Other',
}};

function esc(s) {{
  return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
}}

function filteredEvents() {{
  const q = state.search.trim().toLowerCase();
  return DATA.events.filter(e => {{
    if (state.org !== 'all' && e.org !== state.org) return false;
    if (state.source !== 'all' && e.source !== state.source) return false;
    if (state.lens === 'direct' && e.origin !== 'direct') return false;
    if (state.lens === 'direct_inbound' && e.origin !== 'direct' && e.origin !== 'inbound') return false;
    if (state.teamPreview && e.visibility === 'private_local') return false;
    if (state.personalWorkOnly && !(e.account_scope === 'personal' && ['axiom','policyengine','both'].includes(e.org))) return false;
    if (q) {{
      const hay = (e.title + ' ' + e.summary + ' ' + e.workstream + ' ' + e.account + ' ' + e.actor + ' ' + e.source).toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});
}}

function renderKpis(evs) {{
  const prsMerged = evs.filter(e => e.source === 'github' && e.action === 'pr_merged').length;
  const prsReviewed = evs.filter(e => e.source === 'github' && e.action === 'pr_reviewed').length;
  const meetings = evs.filter(e => (e.source === 'calendar' || e.source === 'granola') && e.action === 'meeting');
  const meetHrs = (meetings.reduce((a, e) => a + Number(e.meta.recorded_minutes || e.meta.duration_minutes || 0), 0) / 60).toFixed(1);
  const directAgents = evs.filter(e => ['claudecode','codex','antigravity'].includes(e.source) && e.origin === 'direct').length;
  const fleetRuns = DATA.events
    .filter(e => (state.org === 'all' || e.org === state.org) && ['claudecode','codex','antigravity'].includes(e.source) && e.origin !== 'direct')
    .reduce((a, e) => a + Number(e.meta.session_count || 1), 0);
  const emailsSent = evs.filter(e => e.source === 'gmail' && e.action === 'email_sent').length;
  const decisions = evs.filter(e => e.source === 'cos_decision' && (e.action === 'decision_ruled' || e.action === 'decision_closed')).length;
  const workFromPersonal = DATA.events.filter(e => e.account_scope === 'personal' && ['axiom','policyengine','both'].includes(e.org)).length;

  const cards = [
    {{ label: 'PRs merged', val: prsMerged, sub: prsReviewed + ' reviewed' }},
    {{ label: 'Meetings', val: meetings.length, sub: meetHrs + ' hours total' }},
    {{ label: 'Direct agent sessions', val: directAgents, sub: fleetRuns.toLocaleString() + ' fleet runs in org scope' }},
  ];
  if (DATA.mode === 'private') {{
    cards.push({{ label: 'Emails sent', val: emailsSent, sub: workFromPersonal + ' work items via personal accts' }});
    cards.push({{ label: 'Decisions ruled', val: decisions, sub: 'Chief of Staff queue' }});
  }}
  cards.push({{ label: 'Visible events', val: evs.length, sub: 'of ' + DATA.events.length + ' indexed' }});

  document.getElementById('kpi-grid').innerHTML = cards.map(c => `
    <div class="kpi">
      <div class="kpi-label">${{esc(c.label)}}</div>
      <div class="kpi-value">${{esc(c.val)}}</div>
      <div class="kpi-sub">${{esc(c.sub)}}</div>
    </div>
  `).join('');
  document.getElementById('visible-count').textContent = evs.length + ' events shown';
}}

function renderDailyChart(evs) {{
  const map = new Map();
  for (const d of DATA.days) map.set(d.day, {{ day: d.day, direct: 0, inbound: 0, fleet: 0 }});
  for (const e of evs) {{
    if (!map.has(e.day)) map.set(e.day, {{ day: e.day, direct: 0, inbound: 0, fleet: 0 }});
    const row = map.get(e.day);
    if (e.origin === 'direct') row.direct++;
    else if (e.origin === 'inbound') row.inbound++;
    else row.fleet++;
  }}
  const rows = [...map.values()].sort((a, b) => a.day.localeCompare(b.day));
  const maxVal = Math.max(1, ...rows.map(r => r.direct + r.inbound + r.fleet));
  const barH = 110;
  const cols = rows.map(r => {{
    const tot = r.direct + r.inbound + r.fleet;
    const hD = Math.round((r.direct / maxVal) * barH);
    const hI = Math.round((r.inbound / maxVal) * barH);
    const hF = Math.round((r.fleet / maxVal) * barH);
    return `
      <div style="flex:1;display:flex;flex-direction:column;align-items:center;gap:6px;min-width:48px">
        <div style="font-size:11px;color:var(--muted);font-family:var(--mono)">${{tot}}</div>
        <div style="height:${{barH}}px;width:100%;max-width:44px;display:flex;flex-direction:column;justify-content:flex-end;gap:1px">
          <div style="height:${{hF}}px;background:#d1d5db;border-radius:3px 3px 0 0" title="Fleet/system: ${{r.fleet}}"></div>
          <div style="height:${{hI}}px;background:#93c5fd" title="Inbound: ${{r.inbound}}"></div>
          <div style="height:${{hD}}px;background:#111827;border-radius:0 0 3px 3px" title="Direct: ${{r.direct}}"></div>
        </div>
        <div style="font-size:11px;color:var(--muted);font-family:var(--mono)">${{r.day.slice(5)}}</div>
      </div>
    `;
  }}).join('');
  document.getElementById('daily-chart').innerHTML = `<div style="display:flex;gap:10px;align-items:flex-end">${{cols}}</div>`;
}}

function renderWorkstreams(evs) {{
  if (!evs.length) return '<div class="empty">No events match the active filters.</div>';
  const buckets = new Map();
  for (const e of evs) {{
    const key = e.org + '::' + (e.workstream || e.source);
    if (!buckets.has(key)) buckets.set(key, {{ key, org: e.org, title: e.workstream || e.source, events: [] }});
    buckets.get(key).events.push(e);
  }}
  const groups = [...buckets.values()].sort((a, b) => {{
    const aWork = ['axiom','policyengine','both'].includes(a.org) ? 1 : 0;
    const bWork = ['axiom','policyengine','both'].includes(b.org) ? 1 : 0;
    if (aWork !== bWork) return bWork - aWork;
    return b.events.length - a.events.length;
  }});

  return '<div class="ws-grid">' + groups.map(g => {{
    const sources = [...new Set(g.events.map(e => e.source))];
    const expanded = state.expandedWs.has(g.key);
    const shown = expanded ? g.events : g.events.slice(0, 5);
    const merged = g.events.filter(e => e.action === 'pr_merged').length;
    const reviewed = g.events.filter(e => e.action === 'pr_reviewed').length;
    const meetings = g.events.filter(e => e.action === 'meeting').length;
    const sessions = g.events.filter(e => e.action === 'agent_session').length;
    const fleet = g.events.reduce((a, e) => a + (e.action === 'fleet_batch' ? Number(e.meta.session_count || 0) : 0), 0);
    const bits = [];
    if (merged) bits.push(merged + ' PRs merged');
    if (reviewed) bits.push(reviewed + ' reviewed');
    if (meetings) bits.push(meetings + ' meetings');
    if (sessions) bits.push(sessions + ' direct sessions');
    if (fleet) bits.push(fleet.toLocaleString() + ' fleet runs');
    if (!bits.length) bits.push(g.events.length + ' events');

    const itemsHtml = shown.map(e => {{
      const linkHtml = e.url ? `<a href="${{esc(e.url)}}" target="_blank" rel="noopener">${{esc(e.title)}}</a>` : esc(e.title);
      const acctHtml = (e.account_scope === 'personal' && ['axiom','policyengine','both'].includes(e.org))
        ? `<span class="acct-flag">via ${{esc(e.account)}}</span>` : '';
      return `
        <li>
          <div>${{linkHtml}}</div>
          <div class="ev-meta">
            <span>${{esc(e.day)}} ${{esc(e.hm)}}</span>
            <span class="src-badge">${{esc(e.source)}}</span>
            ${{acctHtml}}
          </div>
        </li>
      `;
    }}).join('');

    const moreBtn = g.events.length > 5
      ? `<button class="expand-btn" data-ws="${{esc(g.key)}}">${{expanded ? 'Show fewer' : 'Show all ' + g.events.length + ' items'}}</button>`
      : '';

    return `
      <article class="ws-card">
        <div class="ws-top">
          <div class="ws-title">${{esc(g.title)}}</div>
          <span class="badge org-${{esc(g.org)}}">${{esc(ORG_LABELS[g.org] || g.org)}}</span>
        </div>
        <div class="ws-stats">
          <span>${{esc(bits.join(' · '))}}</span>
          <span>${{sources.map(s => `<span class="src-badge">${{esc(s)}}</span>`).join(' ')}}</span>
        </div>
        <ul class="ws-list">${{itemsHtml}}</ul>
        ${{moreBtn}}
      </article>
    `;
  }}).join('') + '</div>';
}}

function renderTimeline(evs) {{
  if (!evs.length) return '<div class="empty">No events match the active filters.</div>';
  const byDay = new Map();
  for (const e of evs) {{
    if (!byDay.has(e.day)) byDay.set(e.day, []);
    byDay.get(e.day).push(e);
  }}
  const days = [...byDay.keys()].sort((a, b) => b.localeCompare(a));
  return days.map(d => {{
    const rows = byDay.get(d).slice(0, 150).map(e => {{
      const titleHtml = e.url ? `<a href="${{esc(e.url)}}" target="_blank" rel="noopener">${{esc(e.title)}}</a>` : esc(e.title);
      const acctHtml = (e.account_scope === 'personal' && ['axiom','policyengine','both'].includes(e.org))
        ? `<span class="acct-flag">via ${{esc(e.account)}}</span>` : '';
      return `
        <div class="ev-row">
          <div class="ev-time">${{esc(e.hm)}}</div>
          <div><span class="src-badge">${{esc(e.source)}}</span></div>
          <div>
            <div class="ev-title">${{titleHtml}} ${{acctHtml}}</div>
            ${{e.summary ? `<div class="ev-summary">${{esc(e.summary)}}</div>` : ''}}
          </div>
          <div><span class="badge org-${{esc(e.org)}}">${{esc(ORG_LABELS[e.org] || e.org)}}</span></div>
        </div>
      `;
    }}).join('');
    return `
      <section class="day-group">
        <div class="day-header"><span>${{esc(d)}}</span><span style="color:var(--muted)">${{byDay.get(d).length}} items</span></div>
        ${{rows}}
      </section>
    `;
  }}).join('');
}}

function renderCoverage() {{
  const statusRows = DATA.statuses.map(s => `
    <tr>
      <td><code>${{esc(s.source)}}</code></td>
      <td>${{s.ok ? 'ok' : `<span class="status-err">${{esc(s.error)}}</span>`}}</td>
      <td>${{s.events_collected}}</td>
      <td>${{s.duration_ms}} ms</td>
      <td>${{esc(s.note)}}</td>
    </tr>
  `).join('');

  const droppedEntries = Object.entries(DATA.dropped);
  const droppedHtml = droppedEntries.length ? `
    <h2 style="margin:20px 0 10px">Redaction audit (withheld from team share)</h2>
    <table class="footer-table">
      <thead><tr><th>Reason</th><th>Events withheld</th></tr></thead>
      <tbody>${{droppedEntries.sort((a,b)=>b[1]-a[1]).map(([k,v]) => `<tr><td><code>${{esc(k)}}</code></td><td>${{v}}</td></tr>`).join('')}}</tbody>
    </table>
  ` : '';

  return `
    <h2 style="margin:0 0 10px">Collector coverage</h2>
    <table class="footer-table">
      <thead><tr><th>Source</th><th>Status</th><th>Events</th><th>Duration</th><th>Notes</th></tr></thead>
      <tbody>${{statusRows || '<tr><td colspan="5">No collector metadata recorded.</td></tr>'}}</tbody>
    </table>
    ${{droppedHtml}}
  `;
}}

function renderControls() {{
  const orgCounts = {{ all: DATA.events.length }};
  for (const e of DATA.events) orgCounts[e.org] = (orgCounts[e.org] || 0) + 1;
  const orgOrder = ['all', 'axiom', 'policyengine', 'both', 'personal', 'other'].filter(k => k === 'all' || orgCounts[k]);
  document.getElementById('org-pills').innerHTML = orgOrder.map(k =>
    `<button class="pill ${{state.org===k?'active':''}}" data-org="${{k}}">${{ORG_LABELS[k]||k}} (${{orgCounts[k]||0}})</button>`
  ).join('');

  const lenses = [
    ['direct', 'Direct work'],
    ['direct_inbound', 'Direct + inbound'],
    ['all', 'Everything (+ fleet)'],
  ];
  document.getElementById('lens-pills').innerHTML = lenses.map(([k, lbl]) =>
    `<button class="pill ${{state.lens===k?'active':''}}" data-lens="${{k}}">${{lbl}}</button>`
  ).join('');

  const srcSet = ['all', ...new Set(DATA.events.map(e => e.source))].sort((a,b) => a==='all'?-1:b==='all'?1:a.localeCompare(b));
  document.getElementById('source-pills').innerHTML = srcSet.map(k =>
    `<button class="pill ${{state.source===k?'active':''}}" data-source="${{k}}">${{k==='all'?'All sources':k}}</button>`
  ).join('');

  const toggles = [];
  if (DATA.mode === 'private') {{
    toggles.push(`<button class="pill ${{state.teamPreview?'active':''}}" id="btn-team-preview">Team-shareable only</button>`);
    toggles.push(`<button class="pill ${{state.personalWorkOnly?'active':''}}" id="btn-personal-work">Work from personal accts</button>`);
  }}
  document.getElementById('extra-toggles').innerHTML = toggles.join('');
}}

function renderExecSummary() {{
  const el = document.getElementById('exec-summary');
  const ai = DATA.ai_summary;
  if (!ai) {{ el.innerHTML = ''; return; }}
  const bullets = (ai.executive_bullets || []).map(b => `<li>${{esc(b)}}</li>`).join('');
  const trends = (ai.trends || []).length
    ? `<div class="proj-subhead" style="margin-top:12px">Patterns &amp; trends</div><ul class="exec-bullets">${{ai.trends.map(t => `<li>${{esc(t)}}</li>`).join('')}}</ul>`
    : '';
  el.innerHTML = `
    <div class="exec-card">
      <div class="exec-headline">${{esc(ai.headline || 'Executive summary')}}</div>
      <ul class="exec-bullets">${{bullets}}</ul>
      ${{trends}}
      <div class="exec-meta">Synthesized by ${{esc(ai.model || 'AI')}} · ${{esc((ai.projects || []).length)}} projects · ${{esc((ai.teamverse_signals || []).length)}} derived signals</div>
    </div>
  `;
}}

function renderProjects() {{
  const ai = DATA.ai_summary;
  if (!ai || !ai.projects || !ai.projects.length) {{
    return '<div class="empty">No AI project summary generated for this report. Re-run with <code>--ai</code>.</div>';
  }}
  const q = state.search.trim().toLowerCase();
  const projs = ai.projects.filter(p => {{
    if (state.org !== 'all' && p.org !== state.org) return false;
    if (q) {{
      const hay = (p.name + ' ' + p.status_note + ' ' + (p.shipped_or_decided||[]).join(' ') + ' ' + (p.signals||[]).map(s=>s.fact).join(' ')).toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});
  if (!projs.length) return '<div class="empty">No projects match the active org/search filter.</div>';

  const cards = projs.map(p => {{
    const shipped = (p.shipped_or_decided || []).length
      ? `<div><div class="proj-subhead">Shipped &amp; decided</div><ul class="proj-ul">${{p.shipped_or_decided.map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul></div>`
      : '';
    const sigs = (p.signals || []).length
      ? `<div><div class="proj-subhead">Signals</div><ul class="sig-list">${{p.signals.map(s => {{
          const link = s.url ? ` <a href="${{esc(s.url)}}" target="_blank" rel="noopener">open</a>` : '';
          return `<li><span class="src-badge">${{esc(s.source)}}</span> <span style="font-family:var(--mono);font-size:11px;color:var(--subtle)">${{esc(s.date)}}</span> ${{esc(s.fact)}}${{link}}</li>`;
        }}).join('')}}</ul></div>`
      : '';
    const nxt = (p.open_or_next || []).length
      ? `<div><div class="proj-subhead">Open / next</div><ul class="proj-ul">${{p.open_or_next.map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul></div>`
      : '';
    return `
      <article class="proj-card">
        <div class="ws-top">
          <div class="ws-title" style="font-size:15px">${{esc(p.name)}}</div>
          <span class="badge org-${{esc(p.org)}}">${{esc(ORG_LABELS[p.org] || p.org)}}</span>
        </div>
        <p class="proj-note">${{esc(p.status_note)}}</p>
        ${{shipped}}
        ${{sigs}}
        ${{nxt}}
      </article>
    `;
  }}).join('');

  const outside = (ai.outside_projects || []).length && state.org === 'all' && !q
    ? `<div class="exec-card" style="margin-top:16px"><div class="proj-subhead">Outside main projects</div><ul class="proj-ul">${{ai.outside_projects.map(x => `<li>${{esc(x)}}</li>`).join('')}}</ul></div>`
    : '';
  return `<div class="proj-grid">${{cards}}</div>${{outside}}`;
}}

function render() {{
  const hasAi = Boolean(DATA.ai_summary && DATA.ai_summary.projects && DATA.ai_summary.projects.length);
  document.getElementById('tab-projects').style.display = hasAi ? 'inline-block' : 'none';
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.view === state.view));
  renderControls();
  renderExecSummary();
  const evs = filteredEvents();
  renderKpis(evs);
  renderDailyChart(evs);
  const main = document.getElementById('main-view');
  if (state.view === 'projects') main.innerHTML = renderProjects();
  else if (state.view === 'workstreams') main.innerHTML = renderWorkstreams(evs);
  else if (state.view === 'timeline') main.innerHTML = renderTimeline(evs);
  else main.innerHTML = renderCoverage();
}}

document.addEventListener('click', ev => {{
  const t = ev.target;
  if (t.dataset.org) {{ state.org = t.dataset.org; render(); }}
  else if (t.dataset.lens) {{ state.lens = t.dataset.lens; render(); }}
  else if (t.dataset.source) {{ state.source = t.dataset.source; render(); }}
  else if (t.id === 'btn-team-preview') {{ state.teamPreview = !state.teamPreview; render(); }}
  else if (t.id === 'btn-personal-work') {{ state.personalWorkOnly = !state.personalWorkOnly; render(); }}
  else if (t.dataset.view) {{
    state.view = t.dataset.view;
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.view === state.view));
    render();
  }}
  else if (t.dataset.ws) {{
    if (state.expandedWs.has(t.dataset.ws)) state.expandedWs.delete(t.dataset.ws);
    else state.expandedWs.add(t.dataset.ws);
    render();
  }}
}});

document.getElementById('search-box').addEventListener('input', ev => {{
  state.search = ev.target.value;
  render();
}});

render();
</script>
</body>
</html>
"""
