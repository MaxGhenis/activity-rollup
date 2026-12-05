"""Read-only Granola meeting collector via `granola-cc`."""

from __future__ import annotations

import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import RollupConfig
from ..models import ORG_OTHER, ORIGIN_DIRECT, ActivityEvent

_META_RE = re.compile(
    r"^ID:\s*(?P<id>[^|]+?)\s*\|\s*Date:\s*(?P<date>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*"
    r"\|\s*Duration:\s*(?P<dur>[^|]+?)\s*\|\s*Participants:\s*(?P<parts>\d+)"
)


def _parse_duration_minutes(raw: str) -> float:
    total_sec = 0
    for val, unit in re.findall(r"(\d+)\s*([hms])", raw.lower()):
        n = int(val)
        if unit == "h":
            total_sec += n * 3600
        elif unit == "m":
            total_sec += n * 60
        elif unit == "s":
            total_sec += n
    return round(total_sec / 60.0, 1)


def parse_granola_simple_output(
    text: str, tz_name: str, user_handle: str
) -> list[ActivityEvent]:
    """Parse `granola-cc list --format simple` output into ActivityEvents."""
    tz = ZoneInfo(tz_name)
    lines = [l.rstrip() for l in text.splitlines()]
    events: list[ActivityEvent] = []

    prev_title = ""
    for line in lines:
        s = line.strip()
        if not s:
            continue
        m = _META_RE.match(s)
        if m and prev_title:
            gid = m.group("id").strip()
            dt_local = datetime.strptime(m.group("date").strip(), "%Y-%m-%d %H:%M").replace(
                tzinfo=tz
            )
            dt_utc = dt_local.astimezone(UTC)
            dur_min = _parse_duration_minutes(m.group("dur"))
            parts = int(m.group("parts"))

            events.append(
                ActivityEvent(
                    source="granola",
                    native_id=gid,
                    ts=dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    title=prev_title,
                    action="meeting",
                    org=ORG_OTHER,
                    actor=user_handle or "self",
                    direction="internal",
                    origin=ORIGIN_DIRECT,
                    account="granola",
                    account_scope="work",
                    summary=f"{int(round(dur_min))}m recorded in Granola ({parts} participants)",
                    metadata={
                        "granola_id": gid,
                        "duration_minutes": dur_min,
                        "participant_count": parts,
                    },
                )
            )
            prev_title = ""
        elif not s.startswith(("Loaded ", "Displaying ", "Loading details")):
            prev_title = s

    return events


def collect_granola(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect Granola recorded meetings in [start_dt, end_dt]."""
    if not config.granola_enabled:
        return [], "disabled"
    gbin = Path(config.granola_bin)
    if not gbin.exists():
        return [], f"missing binary: {gbin}"

    tz = ZoneInfo(config.timezone)
    from_s = start_dt.astimezone(tz).strftime("%Y-%m-%d")
    to_s = end_dt.astimezone(tz).strftime("%Y-%m-%d")

    res = subprocess.run(
        [str(gbin), "--no-color", "list", "--from", from_s, "--to", to_s, "--format", "simple"],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip()[:240])

    events = parse_granola_simple_output(res.stdout, config.timezone, config.user_handle)
    start_iso = start_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = [e for e in events if start_iso <= e.ts <= end_iso]
    total_hrs = round(sum(float(e.metadata.get("duration_minutes") or 0) for e in events) / 60.0, 1)
    return events, f"{len(events)} meetings ({total_hrs}h recorded)"
