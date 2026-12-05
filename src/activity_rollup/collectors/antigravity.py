"""Read-only collector for Antigravity local conversation stores.

Snapshots each recently modified ~/.gemini/antigravity/conversations/<uuid>.db
(with -wal/-shm) into a temporary directory so live SQLite stores are never
opened, locked, or modified. Uses the verified protobuf field paths from
logpile-antigravity (step_type 14 = user input, 15 = planner response,
132 = tool result, timestamp = field 5.1, user text = field 19.2 / 19.3.1).
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from ..config import RollupConfig
from ..models import ORG_OTHER, ORIGIN_DIRECT, ActivityEvent

STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15
STEP_TOOL_RESULT = 132
_MAX_TIMESTAMP = 2**34

_REPO_PATH_RE = re.compile(
    r"/(PolicyEngine|TheAxiomFoundation|CosilicoAI)/(?!_worktrees\b|\.worktrees\b)([A-Za-z0-9._-]+)"
)


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    end = len(buf)
    while True:
        if pos >= end or shift > 63:
            raise ValueError("malformed varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _fields(buf: bytes) -> dict[int, list[bytes | int]]:
    out: dict[int, list[bytes | int]] = {}
    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        num, wire = key >> 3, key & 7
        if num == 0:
            raise ValueError("field 0")
        if wire == 0:
            val, pos = _varint(buf, pos)
        elif wire == 1:
            val, pos = buf[pos : pos + 8], pos + 8
        elif wire == 5:
            val, pos = buf[pos : pos + 4], pos + 4
        elif wire == 2:
            ln, pos = _varint(buf, pos)
            val, pos = buf[pos : pos + ln], pos + ln
        else:
            raise ValueError("bad wire")
        if pos > end:
            raise ValueError("overflow")
        out.setdefault(num, []).append(val)
    return out


def _get(buf: bytes, *path: int) -> list[bytes | int]:
    vals: list[bytes | int] = [buf]
    for num in path:
        nxt: list[bytes | int] = []
        for v in vals:
            if isinstance(v, bytes):
                try:
                    nxt.extend(_fields(v).get(num, ()))
                except ValueError:
                    continue
        vals = nxt
    return vals


def _text(buf: bytes, *path: int) -> str | None:
    for v in _get(buf, *path):
        if isinstance(v, bytes):
            return v.decode("utf-8", errors="replace")
    return None


def _int(buf: bytes, *path: int) -> int | None:
    for v in _get(buf, *path):
        if isinstance(v, int):
            return v
    return None


def _timestamp(buf: bytes, *path: int) -> datetime | None:
    sec = _int(buf, *path, 1)
    if sec is None or not (0 < sec < _MAX_TIMESTAMP):
        return None
    return datetime.fromtimestamp(sec, tz=UTC)


def _clean_prompt(raw: str | None) -> str:
    if not raw:
        return ""
    # Strip <USER_REQUEST> XML wrapper if present
    cleaned = re.sub(r"</?USER_REQUEST>", " ", raw)
    cleaned = " ".join(cleaned.split())
    return cleaned[:160] + ("..." if len(cleaned) > 160 else "")


def _inspect_conversation(db_path: Path) -> dict | None:
    with tempfile.TemporaryDirectory(prefix="ag-snap-") as td:
        dst = Path(td) / db_path.name
        shutil.copy2(db_path, dst)
        for ext in ("-wal", "-shm"):
            side = Path(str(db_path) + ext)
            if side.exists():
                shutil.copy2(side, Path(str(dst) + ext))

        conn = sqlite3.connect(str(dst))
        try:
            rows = conn.execute(
                "SELECT idx, step_type, step_payload FROM steps ORDER BY idx ASC"
            ).fetchall()
        finally:
            conn.close()

    if not rows:
        return None

    first_ts: datetime | None = None
    last_ts: datetime | None = None
    first_prompt = ""
    user_turns = 0
    tool_steps = 0
    repo_hits: dict[str, int] = {}

    for _idx, stype, payload in rows:
        if not isinstance(payload, (bytes, bytearray)):
            continue
        blob = bytes(payload)
        ts = _timestamp(blob, 5, 1)
        if ts:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

        if stype == STEP_USER_INPUT:
            user_turns += 1
            txt = _text(blob, 19, 2) or _text(blob, 19, 3, 1)
            if txt and txt.strip():
                if not first_prompt:
                    first_prompt = _clean_prompt(txt)
                for m in _REPO_PATH_RE.finditer(txt):
                    key = f"{m.group(1)}/{m.group(2)}"
                    repo_hits[key] = repo_hits.get(key, 0) + 1
        elif stype == STEP_TOOL_RESULT:
            tool_steps += 1
            args_txt = _text(blob, 5, 4, 3) or ""
            for m in _REPO_PATH_RE.finditer(args_txt):
                key = f"{m.group(1)}/{m.group(2)}"
                repo_hits[key] = repo_hits.get(key, 0) + 1

    top_repo = max(repo_hits.items(), key=lambda kv: kv[1])[0] if repo_hits else ""
    return {
        "first_ts": first_ts,
        "last_ts": last_ts,
        "first_prompt": first_prompt,
        "user_turns": user_turns,
        "tool_steps": tool_steps,
        "total_steps": len(rows),
        "repo": top_repo,
    }


def collect_antigravity(
    config: RollupConfig, start_dt: datetime, end_dt: datetime
) -> tuple[list[ActivityEvent], str]:
    """Collect Antigravity conversations active in [start_dt, end_dt]."""
    if not config.antigravity_enabled:
        return [], "disabled"

    conv_dir = Path(config.antigravity_conversations_dir)
    if not conv_dir.exists():
        return [], f"missing dir: {conv_dir}"

    start_epoch = start_dt.timestamp() - 86400  # small buffer before verifying inner step timestamps
    events: list[ActivityEvent] = []
    errors = 0

    for db_file in sorted(conv_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            st = db_file.stat()
        except OSError:
            continue
        if st.st_mtime < start_epoch:
            continue

        conv_id = db_file.stem
        try:
            info = _inspect_conversation(db_file)
        except Exception:
            errors += 1
            continue
        if not info:
            continue

        last_ts = info["last_ts"] or datetime.fromtimestamp(st.st_mtime, tz=UTC)
        first_ts = info["first_ts"] or last_ts
        if last_ts < start_dt or first_ts > end_dt:
            continue

        dur_min = round(max((last_ts - first_ts).total_seconds(), 0.0) / 60.0, 1)
        title = info["first_prompt"] or f"Antigravity conversation {conv_id[:8]}"
        repo = info["repo"]

        events.append(
            ActivityEvent(
                source="antigravity",
                native_id=conv_id,
                ts=last_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_ts=last_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                title=title,
                action="agent_session",
                org=ORG_OTHER,
                workstream=repo or "antigravity",
                actor=config.user_handle or "self",
                direction="internal",
                origin=ORIGIN_DIRECT,
                account="antigravity",
                account_scope="work" if repo else "personal",
                summary=(
                    f"{info['user_turns']} user turns, {info['tool_steps']} tool calls, "
                    f"{info['total_steps']} steps"
                ),
                url=f"conversation://{conv_id}",
                metadata={
                    "repo": repo,
                    "user_turns": info["user_turns"],
                    "tool_calls": info["tool_steps"],
                    "total_steps": info["total_steps"],
                    "duration_minutes": dur_min,
                    "started_at": first_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "session_origin": "human_direct",
                },
            )
        )

    note = f"{len(events)} conversations" + (f" ({errors} unreadable skipped)" if errors else "")
    return events, note
