"""AI executive synthesis and Teamverse-style project clustering.

Groups normalized multi-source events into substantive cross-source projects
(not just 1-to-1 repo buckets), matching Teamverse's `project_themes` and
`add_signals` model:

- Executive headline + cross-cutting bullets ("what you broadly did")
- Substantive projects with:
  - Teamverse-style `status_note` (common thread + outcome meaning)
  - `shipped_or_decided` deliverables
  - Derived cross-source `signals` ({source, date, fact, event_id, url})
  - `open_or_next` items
- Trends and work outside main projects

Defense-in-depth: in `mode="team"`, only post-redaction `safe_events` are
passed to the model, so private/redacted items never enter the prompt.

Supported backends (configurable for teammates):
- `agy`: Antigravity headless CLI (`agy -p`, default `gemini-4-neon-high`)
- `claude`: Claude Code headless CLI (`claude -p --tools ""`)
- `anthropic`: Direct Anthropic Messages API via `ANTHROPIC_API_KEY`
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .config import RollupConfig
from .models import ActivityEvent, ORIGIN_DIRECT
from .rollup import compute_scoreboard, local_day

SYSTEM_INSTRUCTIONS = """You are an executive activity synthesizer and project organizer for PolicyEngine and Axiom.
Given structured activity records over a date window, organize the work into substantive cross-source Projects and write a concise executive summary of what the person broadly did.

Follow these strict rules:
1. Active voice, sentence case headings, concrete numbers over adjectives, zero emojis, zero filler or empty antithesis ("X, not Y").
2. Organize by SUBSTANTIVE PROJECT / INITIATIVE, NOT one bucket per GitHub repository. Merge related GitHub repos, meetings, emails, Slack/Signal threads, local agent sessions, and Chief-of-Staff decisions that advance the same project into one project.
3. Mirror Teamverse's project model:
   - `status_note`: 1-2 sentences stating the common thread of work this period and what it means for the project's outcome.
   - `shipped_or_decided`: concrete deliverables, merged work, or decisions ruled.
   - `signals`: short derived facts across sources (github, meeting, email, slack, signal, decision, agent) with date (YYYY-MM-DD) and optional `event_id` copied verbatim from the input when referencing a specific item.
   - `open_or_next`: open decisions, pending approvals, or next milestones grounded in the input.
4. Distinguish what the person directly led (meetings, decisions ruled, emails sent, PR reviews, direct steering) from automated agent fleet throughput.
5. Ground every claim strictly in the provided evidence. Never invent metrics, names, or outcomes not present in the input.
6. Do NOT call any tools, read files, or run commands. Everything you need is provided inline below. Respond in a single turn with ONLY valid JSON matching the exact schema requested, with no markdown prose outside the JSON object.
"""

SCHEMA_DESCRIPTION = """{
  "headline": "One concise sentence summarizing the overall period.",
  "executive_bullets": [
    "4 to 6 concrete bullets answering 'what did I broadly do in this period?' covering the biggest themes with real numbers."
  ],
  "projects": [
    {
      "id": "kebab-case-slug",
      "name": "Substantive Project Name",
      "org": "axiom | policyengine | both | personal",
      "status_note": "1-2 sentences on the common thread of work and what it means for the project outcome.",
      "shipped_or_decided": ["Concrete shipped deliverable or ruling"],
      "signals": [
        {
          "source": "github | meeting | email | slack | signal | decision | agent",
          "date": "YYYY-MM-DD",
          "fact": "Short derived fact in active voice",
          "event_id": "exact event_id from input or empty string"
        }
      ],
      "open_or_next": ["Open decision or next step if evidenced"]
    }
  ],
  "trends": [
    "2 to 4 concise observations on time allocation, cross-org balance, or execution patterns."
  ],
  "outside_projects": [
    "Small one-off items that did not fit a main project."
  ]
}"""


def load_known_projects(path: str | Path | None) -> list[dict[str, Any]]:
    """Optionally load a Teamverse/YAML catalog of existing projects to map work onto."""
    if not path:
        return []
    p = Path(os.path.expanduser(str(path)))
    if not p.exists():
        return []
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or []
    if isinstance(data, dict):
        data = data.get("projects", [])
    return [item for item in data if isinstance(item, dict)]


def build_digest_for_llm(
    events: list[ActivityEvent],
    config: RollupConfig,
    *,
    start_label: str,
    end_label: str,
    mode: str,
    known_projects: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Build a compact, high-signal prompt input and its stable SHA-256 hash."""
    sb = compute_scoreboard(events)
    lines: list[str] = [
        f"Subject: {config.user_name} ({mode} view)",
        f"Window: {start_label} to {end_label} ({config.timezone})",
        f"Scoreboard: {json.dumps(sb, ensure_ascii=False)}",
        "",
    ]

    if known_projects:
        lines.append("## Existing Teamverse projects (map activity to these first when applicable)")
        for proj in known_projects[:50]:
            name = proj.get("name", "")
            org = proj.get("org", "")
            summary = str(proj.get("summary", ""))[:140]
            lines.append(f"- {name} [{org}]: {summary}")
        lines.append("")

    # 1. Meetings (Calendar + Granola merged)
    meetings = sorted(
        [e for e in events if e.source in ("calendar", "granola") and e.action == "meeting"],
        key=lambda e: e.ts,
        reverse=True,
    )
    if meetings:
        lines.append(f"## Meetings ({len(meetings)})")
        for e in meetings[:60]:
            d = local_day(e.ts, config.timezone)
            dur = int(round(float(e.metadata.get("recorded_minutes") or e.metadata.get("duration_minutes") or 0)))
            lines.append(f"- [{e.id}] {d} ({e.org}, {dur}m) {e.title}")
        lines.append("")

    # 2. Decisions ruled by user (private mode only — already absent in team mode)
    ruled = sorted(
        [e for e in events if e.source == "cos_decision" and e.action == "decision_ruled"],
        key=lambda e: e.ts,
        reverse=True,
    )
    if ruled:
        lines.append(f"## Chief-of-Staff decisions ruled ({len(ruled)} total; showing up to 75 most recent)")
        for e in ruled[:75]:
            d = local_day(e.ts, config.timezone)
            lines.append(f"- [{e.id}] {d} ({e.org}, ws={e.workstream}) {e.title} | {e.summary[:120]}")
        lines.append("")

    # 3. Emails sent (private mode only)
    sent_mail = sorted(
        [e for e in events if e.source == "gmail" and e.action == "email_sent"],
        key=lambda e: e.ts,
        reverse=True,
    )
    if sent_mail:
        lines.append(f"## Emails sent ({len(sent_mail)})")
        for e in sent_mail[:50]:
            d = local_day(e.ts, config.timezone)
            lines.append(f"- [{e.id}] {d} ({e.org}, via {e.account}) {e.title}")
        lines.append("")

    # 4. Slack threads (outbound first, then inbound)
    slacks = sorted(
        [e for e in events if e.source == "slack"],
        key=lambda e: (0 if e.direction == "outbound" else 1, e.ts),
        reverse=False,
    )
    if slacks:
        lines.append(f"## Slack threads ({len(slacks)}; showing up to 45)")
        for e in slacks[:45]:
            d = local_day(e.ts, config.timezone)
            lines.append(f"- [{e.id}] {d} ({e.org}) {e.title}: {e.summary[:120]}")
        lines.append("")

    # 5. Signal chats (private mode only)
    sigs = sorted(
        [e for e in events if e.source == "signal"],
        key=lambda e: (0 if e.direction == "outbound" else 1, -int(e.metadata.get("message_count") or 0)),
    )
    if sigs:
        lines.append(f"## Signal chats ({len(sigs)}; showing up to 20)")
        for e in sigs[:20]:
            d = local_day(e.ts, config.timezone)
            lines.append(f"- [{e.id}] {d} ({e.org}) {e.title}: {e.summary[:100]}")
        lines.append("")

    # 6. GitHub grouped by repository (compact yet detailed)
    gh_by_repo: dict[str, list[ActivityEvent]] = defaultdict(list)
    for e in events:
        if e.source == "github":
            gh_by_repo[str(e.metadata.get("repo") or e.workstream)].append(e)
    if gh_by_repo:
        lines.append(f"## GitHub activity across {len(gh_by_repo)} repositories")
        ranked_repos = sorted(
            gh_by_repo.items(),
            key=lambda kv: (
                sum(3 for x in kv[1] if x.action == "pr_merged")
                + sum(2 for x in kv[1] if x.action == "pr_reviewed")
                + len(kv[1])
            ),
            reverse=True,
        )
        for repo, revents in ranked_repos[:35]:
            org = revents[0].org
            merged = [x for x in revents if x.action == "pr_merged"]
            reviewed = [x for x in revents if x.action == "pr_reviewed"]
            opened = [x for x in revents if x.action == "pr_opened"]
            issues = [x for x in revents if x.action == "issue_opened"]
            lines.append(
                f"### {repo} ({org}: {len(merged)} merged, {len(opened)} opened, {len(reviewed)} reviewed, {len(issues)} issues)"
            )
            for sample in (merged[:5] + reviewed[:3] + opened[:2]):
                d = local_day(sample.ts, config.timezone)
                lines.append(f"  - [{sample.id}] {d} {sample.title}")
        lines.append("")

    # 7. Local AI agents grouped by repo/workstream
    agent_by_ws: dict[str, list[ActivityEvent]] = defaultdict(list)
    for e in events:
        if e.source in ("claudecode", "codex", "antigravity"):
            agent_by_ws[e.workstream or e.source].append(e)
    if agent_by_ws:
        lines.append(f"## Local AI agent sessions & fleet across {len(agent_by_ws)} workstreams")
        ranked_ws = sorted(
            agent_by_ws.items(),
            key=lambda kv: sum(1 for x in kv[1] if x.origin == ORIGIN_DIRECT) * 5 + len(kv[1]),
            reverse=True,
        )
        for ws, aevents in ranked_ws[:25]:
            org = aevents[0].org
            direct = [x for x in aevents if x.origin == ORIGIN_DIRECT]
            fleet_n = sum(
                int(x.metadata.get("session_count") or 0)
                for x in aevents
                if x.action == "fleet_batch"
            )
            commits = sum(int(x.metadata.get("commits") or 0) for x in aevents)
            lines.append(
                f"- {ws} ({org}): {len(direct)} direct sessions, {fleet_n:,} fleet runs, {commits} commits"
            )
            if mode == "private":
                for s in direct[:2]:
                    lines.append(f"    [{s.id}] {local_day(s.ts, config.timezone)} ({s.source}) {s.title[:110]}")
        lines.append("")

    digest = "\n".join(lines)
    digest_hash = hashlib.sha256(digest.encode("utf-8")).hexdigest()[:16]
    return digest, digest_hash


def _extract_json_object(raw: str) -> dict[str, Any]:
    """Extract and parse the JSON object from raw LLM output (handles code fences)."""
    txt = raw.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    start = txt.find("{")
    end = txt.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"Model did not return a JSON object: {txt[:200]}")
    return json.loads(txt[start : end + 1])


def _call_agy(prompt: str, model: str) -> tuple[str, str]:
    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    if not Path(agy_bin).exists():
        raise RuntimeError("agy CLI not found")

    cmd = [
        agy_bin,
        f"-p={prompt}",
        "--model",
        model,
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        "180s",
        "--settings",
        json.dumps({"toolPermission": "request-review", "permissions": {"allow": []}}),
    ]
    res = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=210)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip()[:240])

    raw_out = res.stdout.strip()
    conv_id = ""
    response_text = raw_out
    try:
        envelope = json.loads(raw_out)
        if isinstance(envelope, dict):
            conv_id = str(envelope.get("conversation_id") or envelope.get("session_id") or "")
            response_text = str(
                envelope.get("response")
                or envelope.get("result")
                or envelope.get("text")
                or raw_out
            )
    except json.JSONDecodeError:
        pass

    # Clean up ephemeral CLI conversation if reported
    if conv_id:
        subprocess.run(
            [agy_bin, "conversations", "clean", "-y", conv_id],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )

    return response_text, f"agy:{model}"


def _call_claude_cli(prompt: str, model: str | None = None) -> tuple[str, str]:
    claude_bin = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    if not Path(claude_bin).exists():
        raise RuntimeError("claude CLI not found")

    cmd = [claude_bin, "-p", "--tools", "", "--output-format", "text"]
    if model:
        cmd.extend(["--model", model])
    cmd.append(prompt)
    res = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=200)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip()[:240])
    return res.stdout.strip(), f"claude-cli:{model or 'default'}"


def _resolve_secret(env_var: str, secret_name: str, agent_secret_bin: str) -> str:
    val = os.environ.get(env_var, "").strip()
    if val:
        return val
    if agent_secret_bin and Path(agent_secret_bin).exists():
        res = subprocess.run(
            [agent_secret_bin, "get", secret_name],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return ""


def _call_anthropic_api(prompt: str, model: str, agent_secret_bin: str) -> tuple[str, str]:
    api_key = _resolve_secret("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY", agent_secret_bin)
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set in env or agent-secret")
    body = json.dumps(
        {
            "model": model,
            "max_tokens": 8192,
            "system": SYSTEM_INSTRUCTIONS,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.load(resp)
    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    return "\n".join(parts), f"anthropic:{model}"


def _normalize_summary(
    parsed: dict[str, Any],
    events: list[ActivityEvent],
    *,
    model_used: str,
    input_hash: str,
) -> dict[str, Any]:
    """Validate and enrich parsed JSON with verified URLs and Teamverse-ready signals."""
    by_id = {e.id: e for e in events}
    projects_out: list[dict[str, Any]] = []
    teamverse_signals: list[dict[str, Any]] = []

    for idx, proj in enumerate(parsed.get("projects") or []):
        if not isinstance(proj, dict) or not proj.get("name"):
            continue
        pid = str(proj.get("id") or f"project-{idx + 1}")
        pname = str(proj["name"]).strip()
        org = str(proj.get("org") or "both").lower()
        if org not in ("axiom", "policyengine", "both", "personal", "other"):
            org = "both"

        signals_out: list[dict[str, Any]] = []
        for sig in proj.get("signals") or []:
            if not isinstance(sig, dict) or not sig.get("fact"):
                continue
            eid = str(sig.get("event_id") or "").strip()
            ev = by_id.get(eid)
            url = ev.url if (ev and ev.url.startswith("http")) else ""
            vis = ev.visibility if ev else "private_local"
            s_obj = {
                "source": str(sig.get("source") or (ev.source if ev else "other")),
                "date": str(sig.get("date") or (ev.ts[:10] if ev else "")),
                "fact": str(sig["fact"]).strip(),
                "event_id": eid if ev else "",
                "url": url,
                "visibility": vis,
            }
            signals_out.append(s_obj)
            teamverse_signals.append(
                {
                    "project": pname,
                    "org": org,
                    **s_obj,
                }
            )

        projects_out.append(
            {
                "id": pid,
                "name": pname,
                "org": org,
                "status_note": str(proj.get("status_note") or "").strip(),
                "shipped_or_decided": [
                    str(x).strip() for x in (proj.get("shipped_or_decided") or []) if str(x).strip()
                ],
                "signals": signals_out,
                "open_or_next": [
                    str(x).strip() for x in (proj.get("open_or_next") or []) if str(x).strip()
                ],
            }
        )

    return {
        "headline": str(parsed.get("headline") or "").strip(),
        "executive_bullets": [
            str(x).strip() for x in (parsed.get("executive_bullets") or []) if str(x).strip()
        ],
        "projects": projects_out,
        "trends": [str(x).strip() for x in (parsed.get("trends") or []) if str(x).strip()],
        "outside_projects": [
            str(x).strip() for x in (parsed.get("outside_projects") or []) if str(x).strip()
        ],
        "teamverse_signals": teamverse_signals,
        "model": model_used,
        "input_hash": input_hash,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def generate_ai_summary(
    events: list[ActivityEvent],
    config: RollupConfig,
    *,
    start_label: str,
    end_label: str,
    mode: str = "private",
    backend: str = "auto",
    model: str | None = None,
    known_projects: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate a Teamverse-style AI project rollup and executive summary."""
    digest, digest_hash = build_digest_for_llm(
        events,
        config,
        start_label=start_label,
        end_label=end_label,
        mode=mode,
        known_projects=known_projects,
    )

    user_prompt = (
        f"{SYSTEM_INSTRUCTIONS}\n\n"
        f"Return ONLY valid JSON matching this schema:\n{SCHEMA_DESCRIPTION}\n\n"
        f"Target 7 to 12 substantive projects ordered by impact. "
        f"Copy exact [event_id] values into `event_id` where a signal comes from a listed item.\n\n"
        f"--- ACTIVITY DATA ---\n{digest}\n"
    )

    chosen = backend.lower()
    if chosen == "auto":
        if _resolve_secret("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY", config.agent_secret_bin):
            chosen = "anthropic"
        elif shutil.which("agy") or (Path.home() / ".local" / "bin" / "agy").exists():
            chosen = "agy"
        elif shutil.which("claude") or (Path.home() / ".local" / "bin" / "claude").exists():
            chosen = "claude"
        else:
            raise RuntimeError("No AI backend available (set ANTHROPIC_API_KEY or install agy/claude CLI)")

    if chosen == "anthropic":
        raw, used_model = _call_anthropic_api(
            user_prompt, model or "claude-sonnet-4-6", config.agent_secret_bin
        )
    elif chosen == "agy":
        raw, used_model = _call_agy(user_prompt, model or "gemini-4-hydrogen-high")
    elif chosen == "claude":
        raw, used_model = _call_claude_cli(user_prompt, model or "sonnet")
    else:
        raise ValueError(f"Unknown AI backend: {backend}")

    parsed = _extract_json_object(raw)
    return _normalize_summary(parsed, events, model_used=used_model, input_hash=digest_hash)
