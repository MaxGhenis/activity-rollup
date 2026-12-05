"""Read-only Gmail and Google Calendar collectors via `gog` CLI.

Supports multiple work and personal accounts (configured in YAML). Always filters out
Gmail DRAFT threads so unsent drafts are never reported as sent activity,
and deduplicates cross-invited Calendar events across accounts by iCalUID.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import RollupConfig
from ..models import (
    ORIGIN_DIRECT,
    ORIGIN_INBOUND,
    ActivityEvent,
)

_CAL_INVITE_RE = re.compile(
    r"^(Accepted|Declined|Tentative|Invitation|Updated invitation|Canceled event|Cancelled event)\b",
    re.IGNORECASE,
)


def _run_gog(args: list[str], timeout: int = 60) -> dict | list:
    res = subprocess.run(["gog", *args], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:200] or f"gog exited {res.returncode}")
    raw = res.stdout.strip()
    if not raw:
        return {}
    return json.loads(raw)


def _parse_gmail_date(raw: str, tz_name: str) -> str:
    """Convert gog's 'YYYY-MM-DD HH:MM' local date string to UTC ISO-8601."""
    tz = ZoneInfo(tz_name)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw.strip(), fmt).replace(tzinfo=tz)
            return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_gmail(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect sent and important inbound Gmail threads across all configured accounts."""
    gmail_accounts = [a for a in config.google_accounts if a.gmail]
    if not gmail_accounts:
        return [], "no gmail accounts configured"

    after_str = start_dt.strftime("%Y/%m/%d")
    before_str = (end_dt + timedelta(days=1)).strftime("%Y/%m/%d")
    date_filter = f"after:{after_str} before:{before_str}"

    events: list[ActivityEvent] = []
    sent_total = 0
    inbound_total = 0
    acct_errors: list[str] = []

    for acct in gmail_accounts:
        seen_ids: set[str] = set()
        # 1. Sent mail (direct outbound activity; strictly excludes DRAFTs)
        try:
            sent_data = _run_gog(
                [
                    "gmail",
                    "search",
                    "-a",
                    acct.email,
                    "-j",
                    "--max",
                    "100",
                    f"in:sent -in:drafts {date_filter}",
                ]
            )
        except Exception as exc:
            acct_errors.append(f"{acct.email}: {exc}")
            continue

        sent_threads = (
            sent_data if isinstance(sent_data, list) else sent_data.get("threads", [])
        ) or []
        for th in sent_threads:
            labels = set(th.get("labels") or [])
            if "DRAFT" in labels and "SENT" not in labels:
                continue
            tid = str(th.get("id") or "")
            if not tid or tid in seen_ids:
                continue
            subj = str(th.get("subject") or "(no subject)").strip()
            if _CAL_INVITE_RE.match(subj):
                continue
            seen_ids.add(tid)
            ts = _parse_gmail_date(str(th.get("date") or ""), config.timezone)
            if ts < start_dt.strftime("%Y-%m-%dT%H:%M:%SZ") or ts > end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue

            events.append(
                ActivityEvent(
                    source="gmail",
                    native_id=f"{acct.email}:{tid}",
                    ts=ts,
                    title=subj,
                    action="email_sent",
                    org=acct.default_org,
                    actor=config.user_handle or "self",
                    direction="outbound",
                    origin=ORIGIN_DIRECT,
                    account=acct.email,
                    account_scope=acct.scope,
                    summary=f"Sent thread ({th.get('messageCount', 1)} msgs) via {acct.email}",
                    url=f"https://mail.google.com/mail/u/?authuser={acct.email}#all/{tid}",
                    metadata={
                        "from": str(th.get("from") or ""),
                        "message_count": int(th.get("messageCount") or 1),
                        "labels": sorted(labels),
                    },
                )
            )
            sent_total += 1

        # 2. Primary inbound threads (use '--' so leading tokens are never parsed as flags)
        try:
            in_data = _run_gog(
                [
                    "gmail",
                    "search",
                    "-a",
                    acct.email,
                    "-j",
                    "--max",
                    "60",
                    "--",
                    f"in:inbox -in:sent -in:drafts -category:promotions -category:social -category:updates -category:forums {date_filter}",
                ]
            )
        except Exception:
            continue

        in_threads = (
            in_data if isinstance(in_data, list) else in_data.get("threads", [])
        ) or []
        for th in in_threads:
            labels = set(th.get("labels") or [])
            if "DRAFT" in labels or "TRASH" in labels or "SPAM" in labels:
                continue
            tid = str(th.get("id") or "")
            if not tid or tid in seen_ids:
                continue
            subj = str(th.get("subject") or "(no subject)").strip()
            if _CAL_INVITE_RE.match(subj):
                continue
            seen_ids.add(tid)
            ts = _parse_gmail_date(str(th.get("date") or ""), config.timezone)
            if ts < start_dt.strftime("%Y-%m-%dT%H:%M:%SZ") or ts > end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue

            sender = str(th.get("from") or "")
            events.append(
                ActivityEvent(
                    source="gmail",
                    native_id=f"{acct.email}:{tid}",
                    ts=ts,
                    title=subj,
                    action="email_received",
                    org=acct.default_org,
                    actor=sender or "external",
                    direction="inbound",
                    origin=ORIGIN_INBOUND,
                    account=acct.email,
                    account_scope=acct.scope,
                    summary=f"From {sender} ({th.get('messageCount', 1)} msgs) to {acct.email}",
                    url=f"https://mail.google.com/mail/u/?authuser={acct.email}#all/{tid}",
                    metadata={
                        "from": sender,
                        "message_count": int(th.get("messageCount") or 1),
                        "labels": sorted(labels),
                    },
                )
            )
            inbound_total += 1

    note = f"{sent_total} sent, {inbound_total} primary inbound across {len(gmail_accounts)} accounts"
    if acct_errors:
        note += f" (errors: {'; '.join(acct_errors[:2])})"
    return events, note


def _parse_cal_time(obj: dict | None, tz_name: str) -> tuple[datetime | None, bool]:
    if not obj:
        return None, False
    if "dateTime" in obj:
        try:
            dt = datetime.fromisoformat(str(obj["dateTime"]).replace("Z", "+00:00"))
            return dt.astimezone(UTC), False
        except ValueError:
            return None, False
    if "date" in obj:
        try:
            tz = ZoneInfo(tz_name)
            dt = datetime.strptime(str(obj["date"]), "%Y-%m-%d").replace(tzinfo=tz)
            return dt.astimezone(UTC), True
        except ValueError:
            return None, True
    return None, False


def _user_declined(ev: dict, own_emails: set[str]) -> bool:
    for att in ev.get("attendees") or []:
        em = str(att.get("email") or "").lower()
        if (att.get("self") or em in own_emails) and att.get("responseStatus") == "declined":
            return True
    return False


def collect_calendar(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect Google Calendar events across configured accounts, deduplicated by iCalUID."""
    cal_accounts = [a for a in config.google_accounts if a.calendar]
    if not cal_accounts:
        return [], "no calendar accounts configured"

    from_s = start_dt.strftime("%Y-%m-%d")
    to_s = (end_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    own_emails = config.own_emails

    dedup: dict[str, ActivityEvent] = {}
    acct_errors: list[str] = []

    for acct in cal_accounts:
        try:
            data = _run_gog(
                [
                    "calendar",
                    "events",
                    "-a",
                    acct.email,
                    "--from",
                    from_s,
                    "--to",
                    to_s,
                    "--max",
                    "200",
                    "-j",
                ]
            )
        except Exception as exc:
            acct_errors.append(f"{acct.email}: {exc}")
            continue

        raw_events = (data if isinstance(data, list) else data.get("events", data.get("items", []))) or []
        for item in raw_events:
            if item.get("status") == "cancelled":
                continue
            if item.get("eventType") in ("workingLocation", "outOfOffice", "focusTime"):
                continue
            if _user_declined(item, own_emails):
                continue

            s_dt, all_day = _parse_cal_time(item.get("start"), config.timezone)
            e_dt, _ = _parse_cal_time(item.get("end"), config.timezone)
            if not s_dt:
                continue
            if s_dt < start_dt or s_dt > end_dt:
                continue

            title = str(item.get("summary") or "(untitled event)").strip()
            # Skip cross-calendar mirror placeholders ("Busy", "Blocked", etc.)
            if title.lower() in {"busy", "blocked", "hold", "ooo", "out of office", "focus time"}:
                continue
            ical = str(item.get("iCalUID") or "")
            dedup_key = ical if ical else f"{title.lower()}|{s_dt.strftime('%Y-%m-%dT%H:%M')}"

            # Prefer work account copy if same event appears on both work and personal calendars
            if dedup_key in dedup and dedup[dedup_key].account_scope == "work":
                continue

            dur_min = (
                round(max((e_dt - s_dt).total_seconds(), 0.0) / 60.0, 1)
                if (e_dt and not all_day)
                else 0.0
            )
            attendees = [
                str(a.get("displayName") or a.get("email") or "")
                for a in (item.get("attendees") or [])
                if a.get("email") and str(a.get("email")).lower() not in own_emails
            ]

            if all_day:
                cal_action = "calendar_allday"
            elif attendees:
                cal_action = "meeting"
            else:
                cal_action = "calendar_block"

            dedup[dedup_key] = ActivityEvent(
                source="calendar",
                native_id=dedup_key,
                ts=s_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_ts=e_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if e_dt else None,
                title=title,
                action=cal_action,
                org=acct.default_org,
                actor=config.user_handle or "self",
                direction="internal",
                origin=ORIGIN_DIRECT,
                account=acct.email,
                account_scope=acct.scope,
                summary=(
                    f"{int(dur_min)}m with {', '.join(attendees[:5])}"
                    if attendees
                    else (f"{int(dur_min)}m" if dur_min else "All-day event")
                ),
                url=str(item.get("htmlLink") or ""),
                metadata={
                    "duration_minutes": dur_min,
                    "all_day": all_day,
                    "participants": attendees[:20],
                    "location": str(item.get("location") or ""),
                },
            )

    note = f"{len(dedup)} unique events across {len(cal_accounts)} calendars"
    if acct_errors:
        note += f" (errors: {'; '.join(acct_errors[:2])})"
    return list(dedup.values()), note
