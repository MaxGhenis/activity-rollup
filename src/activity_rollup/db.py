"""Local SQLite store for normalized activity events and sync metadata."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from .models import ActivityEvent, CollectorStatus

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    native_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    end_ts TEXT,
    org TEXT NOT NULL,
    workstream TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    direction TEXT NOT NULL,
    origin TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    account_scope TEXT NOT NULL DEFAULT 'work',
    action TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL,
    redaction_flags TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_org_ts ON events(org, ts);
CREATE INDEX IF NOT EXISTS idx_events_source_ts ON events(source, ts);
CREATE INDEX IF NOT EXISTS idx_events_visibility ON events(visibility);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    synced_at TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    statuses_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_summaries (
    cache_key TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    summary_json TEXT NOT NULL
);
"""


class ActivityDB:
    """Thin, idempotent SQLite persistence layer for ActivityEvent records."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> ActivityDB:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def upsert_events(self, events: Iterable[ActivityEvent]) -> int:
        rows = [e.to_db_row() for e in events]
        if not rows:
            return 0
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO events (
                    id, source, native_id, ts, end_ts, org, workstream, actor,
                    direction, origin, account, account_scope, action, title,
                    summary, url, visibility, redaction_flags, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    ts = excluded.ts,
                    end_ts = excluded.end_ts,
                    org = excluded.org,
                    workstream = excluded.workstream,
                    actor = excluded.actor,
                    direction = excluded.direction,
                    origin = excluded.origin,
                    account = excluded.account,
                    account_scope = excluded.account_scope,
                    action = excluded.action,
                    title = excluded.title,
                    summary = excluded.summary,
                    url = excluded.url,
                    visibility = excluded.visibility,
                    redaction_flags = excluded.redaction_flags,
                    metadata_json = excluded.metadata_json
                """,
                rows,
            )
        return len(rows)

    def record_sync_run(
        self,
        synced_at: str,
        window_start: str,
        window_end: str,
        statuses: list[CollectorStatus],
    ) -> None:
        payload = [
            {
                "source": s.source,
                "ok": s.ok,
                "events_collected": s.events_collected,
                "note": s.note,
                "error": s.error,
                "duration_ms": s.duration_ms,
            }
            for s in statuses
        ]
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO sync_runs (synced_at, window_start, window_end, statuses_json)
                VALUES (?, ?, ?, ?)
                """,
                (synced_at, window_start, window_end, json.dumps(payload)),
            )

    def latest_sync_statuses(self) -> list[CollectorStatus]:
        row = self.conn.execute(
            "SELECT statuses_json FROM sync_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return []
        data = json.loads(row["statuses_json"])
        return [
            CollectorStatus(
                source=d["source"],
                ok=bool(d["ok"]),
                events_collected=int(d.get("events_collected", 0)),
                note=d.get("note", ""),
                error=d.get("error", ""),
                duration_ms=int(d.get("duration_ms", 0)),
            )
            for d in data
        ]

    def query_events(
        self,
        *,
        start_ts: str,
        end_ts: str,
        orgs: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> list[ActivityEvent]:
        sql = "SELECT * FROM events WHERE ts >= ? AND ts <= ?"
        params: list[object] = [start_ts, end_ts]
        if orgs:
            placeholders = ",".join("?" for _ in orgs)
            sql += f" AND org IN ({placeholders})"
            params.extend(orgs)
        if sources:
            placeholders = ",".join("?" for _ in sources)
            sql += f" AND source IN ({placeholders})"
            params.extend(sources)
        sql += " ORDER BY ts DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [ActivityEvent.from_db_row(dict(r)) for r in rows]

    def get_cached_ai_summary(self, cache_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT summary_json FROM ai_summaries WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        return json.loads(row["summary_json"])

    def save_ai_summary(
        self,
        *,
        cache_key: str,
        mode: str,
        window_start: str,
        window_end: str,
        summary: dict,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO ai_summaries (
                    cache_key, mode, window_start, window_end,
                    input_hash, model, generated_at, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    input_hash = excluded.input_hash,
                    model = excluded.model,
                    generated_at = excluded.generated_at,
                    summary_json = excluded.summary_json
                """,
                (
                    cache_key,
                    mode,
                    window_start,
                    window_end,
                    str(summary.get("input_hash", "")),
                    str(summary.get("model", "")),
                    str(summary.get("generated_at", "")),
                    json.dumps(summary, ensure_ascii=False),
                ),
            )
