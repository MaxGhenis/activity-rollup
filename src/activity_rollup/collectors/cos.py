"""Read-only collectors for Chief-of-Staff (decisions/loops) and Agent Mail."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import RollupConfig
from ..models import (
    ORG_AXIOM,
    ORG_BOTH,
    ORG_OTHER,
    ORG_PE,
    ORG_PERSONAL,
    ORIGIN_DIRECT,
    ORIGIN_FLEET,
    ORIGIN_SYSTEM,
    ActivityEvent,
)

_ORG_MAP = {
    "pe": ORG_PE,
    "policyengine": ORG_PE,
    "axiom": ORG_AXIOM,
    "both": ORG_BOTH,
    "cross": ORG_BOTH,
    "personal": ORG_PERSONAL,
    "system": ORG_BOTH,
}


def _date_to_utc(raw: str | None, tz_name: str = "America/New_York") -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    tz = ZoneInfo(tz_name)
    if len(s) == 10 and s[4] == "-":
        dt = datetime.strptime(s, "%Y-%m-%d").replace(hour=12, tzinfo=tz)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def collect_cos(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect Chief-of-Staff decisions filed and ruled/closed in [start_dt, end_dt]."""
    if not config.cos_enabled:
        return [], "disabled"

    dec_path = Path(config.cos_decisions_path)
    if not dec_path.exists():
        return [], f"missing: {dec_path}"

    start_d = start_dt.strftime("%Y-%m-%d")
    end_d = end_dt.strftime("%Y-%m-%d")

    events: list[ActivityEvent] = []
    ruled_count = 0
    closed_other_count = 0
    filed_count = 0

    for raw_line in dec_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            d = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        did = str(d.get("id") or "")
        org = _ORG_MAP.get(str(d.get("org") or "").lower(), ORG_OTHER)
        ws = str(d.get("workstream") or f"decisions:{org}")
        title_txt = " ".join(str(d.get("decision") or "").split())[:160]
        status = str(d.get("status") or "open")

        # 1. Decision ruled by Max in window (`ruled_at` in decisions.jsonl)
        ruled_raw = d.get("ruled_at") or d.get("decided_at")
        if ruled_raw and start_d <= str(ruled_raw)[:10] <= end_d:
            ts = _date_to_utc(ruled_raw, config.timezone) or f"{end_d}T12:00:00Z"
            ruling = " ".join(str(d.get("ruling") or status).split())
            events.append(
                ActivityEvent(
                    source="cos_decision",
                    native_id=f"{did}:ruled",
                    ts=ts,
                    title=f"[{did}] Ruled: {title_txt}",
                    action="decision_ruled",
                    org=org,
                    workstream=ws,
                    actor=config.user_handle or "self",
                    direction="outbound",
                    origin=ORIGIN_DIRECT,
                    account="chief-of-staff",
                    account_scope="personal" if org == ORG_PERSONAL else "work",
                    summary=f"Ruling: {ruling[:200]}",
                    metadata={"decision_id": did, "status": status, "workstream": ws},
                )
            )
            ruled_count += 1
            continue

        # 2. Decision auto-resolved or superseded in window
        closed_raw = d.get("resolved_at") or d.get("superseded_at")
        if closed_raw and start_d <= str(closed_raw)[:10] <= end_d:
            ts = _date_to_utc(closed_raw, config.timezone) or f"{end_d}T12:00:00Z"
            reason = " ".join(str(d.get("resolution") or d.get("resolved_by") or status).split())
            events.append(
                ActivityEvent(
                    source="cos_decision",
                    native_id=f"{did}:closed",
                    ts=ts,
                    title=f"[{did}] {status}: {title_txt}",
                    action="decision_closed",
                    org=org,
                    workstream=ws,
                    actor="chief-of-staff",
                    direction="internal",
                    origin=ORIGIN_SYSTEM,
                    account="chief-of-staff",
                    account_scope="personal" if org == ORG_PERSONAL else "work",
                    summary=f"Outcome: {reason[:200]}",
                    metadata={"decision_id": did, "status": status, "workstream": ws},
                )
            )
            closed_other_count += 1
            continue

        # 3. New decision filed in window (fleet/agent queue item)
        created = str(d.get("created") or "")
        if created and start_d <= created[:10] <= end_d:
            ts = _date_to_utc(created, config.timezone) or f"{created[:10]}T17:00:00Z"
            events.append(
                ActivityEvent(
                    source="cos_decision",
                    native_id=f"{did}:filed",
                    ts=ts,
                    title=f"[{did}] Filed ({status}): {title_txt}",
                    action="decision_filed",
                    org=org,
                    workstream=ws,
                    actor="agent_fleet",
                    direction="inbound",
                    origin=ORIGIN_FLEET,
                    account="chief-of-staff",
                    account_scope="personal" if org == ORG_PERSONAL else "work",
                    summary=" ".join(str(d.get("why") or "").split())[:180],
                    metadata={
                        "decision_id": did,
                        "status": status,
                        "priority": d.get("priority"),
                        "workstream": ws,
                    },
                )
            )
            filed_count += 1

    return events, f"{ruled_count} ruled by Max, {closed_other_count} resolved/superseded, {filed_count} filed"


def collect_agent_mail(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect Agent Mail handoffs/alerts from the local git mailbox repo."""
    if not config.agent_mail_enabled:
        return [], "disabled"

    repo = Path(config.agent_mail_repo_path)
    if not repo.exists():
        return [], f"missing repo: {repo}"

    res = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "log",
            f"--since={start_dt.isoformat()}",
            f"--until={end_dt.isoformat()}",
            "--format=%H\t%cI\t%s",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:200])

    events: list[ActivityEvent] = []
    for line in res.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        sha, iso, subj = parts
        if subj.startswith("batch:"):
            continue
        try:
            ts = datetime.fromisoformat(iso).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

        events.append(
            ActivityEvent(
                source="agent_mail",
                native_id=sha[:16],
                ts=ts,
                title=subj[:180],
                action="agent_handoff",
                org=ORG_OTHER,
                workstream="agent-mail",
                actor="agent_mail",
                direction="internal",
                origin=ORIGIN_SYSTEM,
                account="agent-mail",
                account_scope="work",
                url="http://127.0.0.1:8765/mail",
                metadata={"commit": sha[:12]},
            )
        )

    return events, f"{len(events)} mail handoffs"
