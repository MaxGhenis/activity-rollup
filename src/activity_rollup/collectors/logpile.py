"""Read-only collector for Logpile SQLite DB (Claude Code & Codex sessions).

Separates human_direct sessions (stored individually with narrative summaries)
from human_delegated / meta_scaffolding / system_generated fleet sessions
(rolled up per source, day, repo, and origin so 12,000+ probe/subagent runs
stay compact while preserving exact counts, commits, and native token totals).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from ..config import RollupConfig
from ..models import (
    ORG_OTHER,
    ORIGIN_DIRECT,
    ORIGIN_FLEET,
    ORIGIN_SYSTEM,
    ActivityEvent,
)


def _clean_text(text: str | None, max_len: int = 160) -> str:
    if not text:
        return ""
    s = " ".join(str(text).split())
    return s[:max_len] + ("..." if len(s) > max_len else "")


def _iso_utc(raw: str | None) -> str:
    if not raw:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _infer_repo_label(repo_name: str | None, repo_root: str | None, project: str | None) -> str:
    if repo_root:
        parts = Path(repo_root).parts
        for org_dir in ("PolicyEngine", "TheAxiomFoundation", "CosilicoAI"):
            if org_dir in parts:
                idx = parts.index(org_dir)
                if idx + 1 < len(parts):
                    return f"{org_dir}/{parts[idx + 1]}"
    if repo_name:
        return repo_name
    if project:
        return project.strip("-").split("-")[-1]
    return "(no-repo)"


def collect_logpile(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Query logpile.db read-only over [start_dt, end_dt]."""
    if not config.logpile_enabled:
        return [], "disabled"
    db_path = Path(config.logpile_db_path)
    if not db_path.exists():
        return [], f"missing db: {db_path}"

    start_iso = start_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    uri = f"file:{db_path}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    events: list[ActivityEvent] = []
    direct_count = 0
    fleet_sessions_total = 0

    try:
        # 1. Direct interactive sessions (human_direct)
        direct_rows = conn.execute(
            """
            SELECT session_id, source, repo_name, repo_root, project, git_branch,
                   first_timestamp, last_timestamp, duration_seconds,
                   user_message_count, tool_call_count, write_path_count,
                   git_commit_count, session_goal, session_summary, session_status,
                   first_user_message, model,
                   coalesce(native_total_input_tokens, total_input_tokens, 0) AS in_tok,
                   coalesce(native_total_output_tokens, total_output_tokens, 0) AS out_tok
            FROM sessions
            WHERE last_timestamp >= ? AND first_timestamp <= ?
              AND session_origin = 'human_direct'
            ORDER BY last_timestamp DESC
            """,
            (start_iso, end_iso),
        ).fetchall()

        for row in direct_rows:
            source = str(row["source"] or "claudecode")
            repo = _infer_repo_label(row["repo_name"], row["repo_root"], row["project"])
            goal = _clean_text(row["session_goal"] or row["first_user_message"], 120)
            summary = _clean_text(row["session_summary"], 220)
            title = goal if goal else f"{source} session in {repo}"
            commits = int(row["git_commit_count"] or 0)
            dur_min = round(float(row["duration_seconds"] or 0) / 60.0, 1)
            tokens = int(row["in_tok"] or 0) + int(row["out_tok"] or 0)

            events.append(
                ActivityEvent(
                    source=source,
                    native_id=str(row["session_id"]),
                    ts=_iso_utc(row["last_timestamp"]),
                    end_ts=_iso_utc(row["last_timestamp"]),
                    title=title,
                    action="agent_session",
                    org=ORG_OTHER,
                    workstream=repo,
                    actor=config.user_handle or "self",
                    direction="internal",
                    origin=ORIGIN_DIRECT,
                    account=source,
                    account_scope="work",
                    summary=summary,
                    url=f"http://127.0.0.1:5002/sessions/{row['session_id']}",
                    metadata={
                        "repo": repo,
                        "branch": row["git_branch"] or "",
                        "commits": commits,
                        "writes": int(row["write_path_count"] or 0),
                        "tool_calls": int(row["tool_call_count"] or 0),
                        "duration_minutes": dur_min,
                        "tokens": tokens,
                        "model": row["model"] or "",
                        "status": row["session_status"] or "",
                        "session_origin": "human_direct",
                        "started_at": _iso_utc(row["first_timestamp"]),
                    },
                )
            )
            direct_count += 1

        # 2. Fleet / delegated / automated sessions aggregated per (source, day, repo, origin)
        fleet_rows = conn.execute(
            """
            SELECT source, session_origin, substr(last_timestamp, 1, 10) AS day,
                   repo_name, repo_root, project,
                   count(*) AS n_sessions,
                   sum(coalesce(git_commit_count, 0)) AS commits,
                   sum(coalesce(write_path_count, 0)) AS writes,
                   sum(coalesce(tool_call_count, 0)) AS tool_calls,
                   sum(coalesce(duration_seconds, 0)) AS dur_sec,
                   sum(coalesce(native_total_input_tokens, total_input_tokens, 0)
                       + coalesce(native_total_output_tokens, total_output_tokens, 0)) AS tokens,
                   max(last_timestamp) AS latest_ts
            FROM sessions
            WHERE last_timestamp >= ? AND first_timestamp <= ?
              AND coalesce(session_origin, '') != 'human_direct'
            GROUP BY source, session_origin, day, repo_name, repo_root, project
            ORDER BY latest_ts DESC
            """,
            (start_iso, end_iso),
        ).fetchall()

        for row in fleet_rows:
            n = int(row["n_sessions"] or 0)
            fleet_sessions_total += n
            source = str(row["source"] or "claudecode")
            raw_origin = str(row["session_origin"] or "human_delegated")
            repo = _infer_repo_label(row["repo_name"], row["repo_root"], row["project"])
            day = str(row["day"] or start_iso[:10])
            commits = int(row["commits"] or 0)
            tokens = int(row["tokens"] or 0)
            mapped_origin = (
                ORIGIN_SYSTEM
                if raw_origin in ("system_generated", "meta_scaffolding")
                else ORIGIN_FLEET
            )
            native_id = f"fleet:{source}:{raw_origin}:{day}:{repo}"
            title = f"{n} {raw_origin.replace('_', ' ')} {source} runs in {repo}" + (
                f" ({commits} commits)" if commits else ""
            )

            events.append(
                ActivityEvent(
                    source=source,
                    native_id=native_id,
                    ts=_iso_utc(row["latest_ts"]),
                    title=title,
                    action="fleet_batch",
                    org=ORG_OTHER,
                    workstream=repo,
                    actor=f"fleet:{source}",
                    direction="automated",
                    origin=mapped_origin,
                    account=source,
                    account_scope="work",
                    summary=f"{n} runs, {int(row['tool_calls'] or 0):,} tool calls, {tokens:,} tokens",
                    metadata={
                        "repo": repo,
                        "session_count": n,
                        "commits": commits,
                        "writes": int(row["writes"] or 0),
                        "tool_calls": int(row["tool_calls"] or 0),
                        "duration_minutes": round(float(row["dur_sec"] or 0) / 60.0, 1),
                        "tokens": tokens,
                        "session_origin": raw_origin,
                    },
                )
            )
    finally:
        conn.close()

    note = f"{direct_count} direct sessions + {fleet_sessions_total:,} fleet runs ({len(events) - direct_count} batches)"
    return events, note
