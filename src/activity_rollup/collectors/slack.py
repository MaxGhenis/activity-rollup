"""Read-only Slack collector across configured workspaces.

Collects BOTH outbound messages sent by the user (`from:<my_id>`) and incoming
DMs / channel mentions, then collapses messages by (workspace, channel, day,
direction) so busy threads show as one readable activity item with message count.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from ..config import RollupConfig, SlackWorkspaceConfig
from ..models import (
    ORIGIN_DIRECT,
    ORIGIN_INBOUND,
    ActivityEvent,
)


def _get_token(ws: SlackWorkspaceConfig, agent_secret_bin: str) -> str:
    if ws.env_var and os.environ.get(ws.env_var):
        return os.environ[ws.env_var].strip()
    if ws.secret_name and agent_secret_bin and Path(agent_secret_bin).exists():
        res = subprocess.run(
            [agent_secret_bin, "get", ws.secret_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return ""


def _slack_api(token: str, method: str, **params: object) -> dict:
    url = f"https://slack.com/api/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _search_in_window(
    token: str, query: str, start_ts: float, end_ts: float, max_pages: int = 3
) -> list[dict]:
    matches: list[dict] = []
    for page in range(1, max_pages + 1):
        res = _slack_api(
            token,
            "search.messages",
            query=query,
            sort="timestamp",
            sort_dir="desc",
            count=100,
            page=page,
        )
        if not res.get("ok"):
            break
        batch = (res.get("messages") or {}).get("matches") or []
        if not batch:
            break
        hit_older = False
        for m in batch:
            try:
                ts = float(m["ts"])
            except (KeyError, ValueError):
                continue
            if ts > end_ts:
                continue
            if ts < start_ts:
                hit_older = True
                break
            matches.append(m)
        if hit_older or len(batch) < 100:
            break
    return matches


def collect_slack(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect grouped outbound + inbound Slack activity across all workspaces."""
    if not config.slack_workspaces:
        return [], "no slack workspaces configured"

    start_ts = start_dt.timestamp()
    end_ts = end_dt.timestamp()
    events: list[ActivityEvent] = []
    ws_notes: list[str] = []

    for ws in config.slack_workspaces:
        token = _get_token(ws, config.agent_secret_bin)
        if not token:
            ws_notes.append(f"{ws.name}: no token")
            continue

        me = _slack_api(token, "auth.test")
        if not me.get("ok"):
            ws_notes.append(f"{ws.name}: auth error ({me.get('error')})")
            continue

        my_id = str(me["user_id"])
        team_name = str(me.get("team") or ws.name)

        # Group messages by (channel_id, day, direction)
        grouped: dict[tuple[str, str, str], dict] = {}
        seen_ts: set[tuple[str, str]] = set()

        def _ingest(msgs: list[dict], direction: str) -> None:
            for m in msgs:
                if m.get("subtype") or m.get("user") == "USLACKBOT":
                    continue
                uid = str(m.get("user") or "")
                if direction == "inbound" and uid == my_id:
                    continue
                if direction == "outbound" and uid and uid != my_id:
                    continue
                ch = m.get("channel") or {}
                cid = str(ch.get("id") or "unknown")
                ts_str = str(m.get("ts") or "")
                if (cid, ts_str) in seen_ts:
                    continue
                seen_ts.add((cid, ts_str))
                try:
                    ts_val = float(ts_str)
                except ValueError:
                    continue
                dt = datetime.fromtimestamp(ts_val, tz=UTC)
                day = dt.strftime("%Y-%m-%d")
                is_dm = bool(ch.get("is_im") or ch.get("is_mpim") or cid.startswith("D"))
                cname = str(ch.get("name") or ("dm" if is_dm else cid))
                text = " ".join(str(m.get("text") or "").split())
                if not text:
                    continue

                gkey = (cid, day, direction)
                bucket = grouped.get(gkey)
                if not bucket:
                    grouped[gkey] = {
                        "channel_id": cid,
                        "channel": cname,
                        "is_dm": is_dm,
                        "day": day,
                        "direction": direction,
                        "latest_ts": ts_val,
                        "count": 1,
                        "sample": text[:200],
                        "permalink": str(m.get("permalink") or ""),
                        "senders": {str(m.get("username") or uid or "unknown")},
                    }
                else:
                    bucket["count"] += 1
                    bucket["senders"].add(str(m.get("username") or uid or "unknown"))
                    if ts_val > bucket["latest_ts"]:
                        bucket["latest_ts"] = ts_val
                        bucket["sample"] = text[:200]
                        if m.get("permalink"):
                            bucket["permalink"] = str(m["permalink"])

        # 1. User's own outbound messages across channels & DMs
        sent_msgs = _search_in_window(token, f"from:<@{my_id}>", start_ts, end_ts, max_pages=3)
        _ingest(sent_msgs, "outbound")

        # 2. Incoming DMs and mentions
        dm_msgs = _search_in_window(token, "is:dm", start_ts, end_ts, max_pages=2)
        mention_msgs = _search_in_window(token, f"<@{my_id}>", start_ts, end_ts, max_pages=2)
        _ingest(dm_msgs + mention_msgs, "inbound")

        ws_count = 0
        for (cid, day, direction), b in grouped.items():
            dt = datetime.fromtimestamp(b["latest_ts"], tz=UTC)
            chan_label = f"DM ({b['channel']})" if b["is_dm"] else f"#{b['channel']}"
            verb = "Sent" if direction == "outbound" else "Received"
            cnt = b["count"]
            noun = "message" if cnt == 1 else "messages"
            events.append(
                ActivityEvent(
                    source="slack",
                    native_id=f"{ws.org}:{cid}:{day}:{direction}",
                    ts=dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    title=f"{verb} {cnt} {noun} in {chan_label} ({team_name})",
                    action="slack_sent" if direction == "outbound" else "slack_received",
                    org=ws.org,
                    workstream=f"slack:{ws.org}/{b['channel']}",
                    actor=(
                        config.user_handle or "self"
                        if direction == "outbound"
                        else ", ".join(sorted(b["senders"])[:3])
                    ),
                    direction=direction,
                    origin=ORIGIN_DIRECT if direction == "outbound" else ORIGIN_INBOUND,
                    account=team_name,
                    account_scope="work",
                    summary=b["sample"],
                    url=b["permalink"],
                    metadata={
                        "workspace": team_name,
                        "channel": b["channel"],
                        "channel_id": cid,
                        "is_dm": b["is_dm"],
                        "message_count": cnt,
                    },
                )
            )
            ws_count += 1
        ws_notes.append(f"{team_name}: {ws_count} threads")

    return events, "; ".join(ws_notes)
