"""Read-only Signal Desktop collector via SQLCipher.

Captures BOTH outgoing (user-sent) and incoming messages in the time window,
grouped by (conversation, day, direction). Always marked account_scope='personal'
and visibility='private_local' so Signal never leaks into team-share exports.
"""

from __future__ import annotations

import binascii
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from ..config import RollupConfig
from ..models import (
    ORG_PERSONAL,
    ORIGIN_DIRECT,
    ORIGIN_INBOUND,
    ActivityEvent,
)


def _decrypt_signal_key(app_dir: Path) -> str:
    cfg = json.loads((app_dir / "config.json").read_text(encoding="utf-8"))
    if cfg.get("encryptedKey"):
        pw = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                "Signal Safe Storage",
                "-a",
                "Signal Key",
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.strip()
        if not pw:
            raise RuntimeError("keychain item 'Signal Safe Storage' unavailable")
        blob = binascii.unhexlify(cfg["encryptedKey"])
        if blob[:3] != b"v10":
            raise RuntimeError("unexpected Signal encryptedKey format")
        dk = hashlib.pbkdf2_hmac("sha1", pw.encode(), b"saltysalt", 1003, 16)
        dec = subprocess.run(
            ["openssl", "enc", "-d", "-aes-128-cbc", "-K", dk.hex(), "-iv", "20" * 16],
            input=blob[3:],
            capture_output=True,
            timeout=15,
        )
        if dec.returncode != 0:
            raise RuntimeError(f"Signal key decrypt failed: {dec.stderr.decode()[:100]}")
        return dec.stdout.decode().strip()
    if cfg.get("key"):
        return str(cfg["key"])
    raise RuntimeError("no key in Signal config.json")


def _extract_json_rows(stdout: str) -> list[dict]:
    rows: list[dict] = []
    decoder = json.JSONDecoder()
    out, i = stdout.strip(), 0
    while i < len(out):
        if out[i] not in "[{":
            i += 1
            continue
        try:
            obj, i = decoder.raw_decode(out, i)
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(obj, list) and (not obj or (isinstance(obj[0], dict) and "who" in obj[0])):
            rows = obj
    return rows


def collect_signal(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect grouped outgoing + incoming Signal conversations in [start_dt, end_dt]."""
    if not config.signal_enabled:
        return [], "disabled"

    app_dir = Path(os.path.expanduser("~/Library/Application Support/Signal"))
    db_path = app_dir / "sql" / "db.sqlite"
    if not db_path.exists():
        return [], "no Signal Desktop DB"

    key = _decrypt_signal_key(app_dir)
    since_ms = int(start_dt.timestamp() * 1000)
    until_ms = int(end_dt.timestamp() * 1000)

    sql = f"""PRAGMA key = "x'{key}'";
SELECT coalesce(nullif(c.name,''), c.profileFullName, c.e164, 'unknown') AS who,
       c.id AS cid,
       c.type AS ctype,
       m.type AS mtype,
       m.body AS body,
       m.sent_at AS sent_at
FROM messages m JOIN conversations c ON m.conversationId = c.id
WHERE m.type IN ('incoming', 'outgoing')
  AND m.sent_at >= {since_ms}
  AND m.sent_at <= {until_ms}
  AND m.body IS NOT NULL AND m.body != ''
ORDER BY m.sent_at ASC LIMIT 2000;"""

    res = subprocess.run(
        ["sqlcipher", "-readonly", "-json", str(db_path), sql],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout).strip()[:200])

    rows = _extract_json_rows(res.stdout)

    # Group by (conversation_id, day, direction)
    grouped: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        sent_ms = row.get("sent_at") or 0
        dt = datetime.fromtimestamp(sent_ms / 1000.0, tz=UTC)
        day = dt.strftime("%Y-%m-%d")
        direction = "outbound" if row.get("mtype") == "outgoing" else "inbound"
        cid = str(row.get("cid") or row.get("who") or "unknown")
        who = str(row.get("who") or "unknown")
        is_group = row.get("ctype") == "group"
        body = " ".join(str(row.get("body") or "").split())

        gkey = (cid, day, direction)
        bucket = grouped.get(gkey)
        if not bucket:
            grouped[gkey] = {
                "cid": cid,
                "who": who,
                "is_group": is_group,
                "day": day,
                "direction": direction,
                "latest_ms": sent_ms,
                "count": 1,
                "sample": body[:180],
            }
        else:
            bucket["count"] += 1
            if sent_ms >= bucket["latest_ms"]:
                bucket["latest_ms"] = sent_ms
                bucket["sample"] = body[:180]

    events: list[ActivityEvent] = []
    out_total = 0
    in_total = 0
    for (cid, day, direction), b in grouped.items():
        dt = datetime.fromtimestamp(b["latest_ms"] / 1000.0, tz=UTC)
        tag = " [group]" if b["is_group"] else ""
        cnt = b["count"]
        noun = "msg" if cnt == 1 else "msgs"
        verb = "Sent" if direction == "outbound" else "Received"
        if direction == "outbound":
            out_total += cnt
        else:
            in_total += cnt

        events.append(
            ActivityEvent(
                source="signal",
                native_id=f"{cid}:{day}:{direction}",
                ts=dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                title=f"{verb} {cnt} {noun} — {b['who']}{tag}",
                action="signal_sent" if direction == "outbound" else "signal_received",
                org=ORG_PERSONAL,
                workstream=f"signal:{b['who']}",
                actor=config.user_handle or "self" if direction == "outbound" else b["who"],
                direction=direction,
                origin=ORIGIN_DIRECT if direction == "outbound" else ORIGIN_INBOUND,
                account="signal",
                account_scope="personal",
                summary=b["sample"],
                metadata={
                    "chat": b["who"],
                    "is_group": b["is_group"],
                    "message_count": cnt,
                },
            )
        )

    return events, f"{out_total} sent, {in_total} received ({len(events)} daily chats)"
