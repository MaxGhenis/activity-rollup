"""Core normalized data models for activity-rollup."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

# Visibility tiers (strictly ordered from most private to most shareable)
VISIBILITY_PRIVATE = "private_local"
VISIBILITY_ORG = "org_internal"
VISIBILITY_SHAREABLE = "shareable_redacted"

VISIBILITY_RANK = {
    VISIBILITY_PRIVATE: 0,
    VISIBILITY_ORG: 1,
    VISIBILITY_SHAREABLE: 2,
}

# Origin lenses (separates direct human work from automated fleet execution)
ORIGIN_DIRECT = "direct"
ORIGIN_FLEET = "fleet"
ORIGIN_INBOUND = "inbound"
ORIGIN_SYSTEM = "system"

# Canonical org buckets
ORG_AXIOM = "axiom"
ORG_PE = "policyengine"
ORG_BOTH = "both"
ORG_PERSONAL = "personal"
ORG_OTHER = "other"


def make_event_id(source: str, native_id: str) -> str:
    """Deterministic primary key for idempotent re-syncs."""
    digest = hashlib.sha256(f"{source}:{native_id}".encode()).hexdigest()[:24]
    return f"{source}_{digest}"


@dataclass
class ActivityEvent:
    """A single normalized activity record across any source."""

    source: str
    native_id: str
    ts: str  # UTC ISO-8601
    title: str
    action: str
    org: str = ORG_OTHER
    end_ts: str | None = None
    workstream: str = ""
    actor: str = "self"
    direction: str = "internal"  # outbound | inbound | internal | automated
    origin: str = ORIGIN_DIRECT  # direct | fleet | inbound | system
    account: str = ""  # e.g. user@org.org, personal@gmail.com, or workspace name
    account_scope: str = "work"  # work | personal
    summary: str = ""
    url: str = ""
    visibility: str = VISIBILITY_PRIVATE
    redaction_flags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = make_event_id(self.source, self.native_id)

    def to_db_row(self) -> tuple[Any, ...]:
        return (
            self.id,
            self.source,
            self.native_id,
            self.ts,
            self.end_ts,
            self.org,
            self.workstream,
            self.actor,
            self.direction,
            self.origin,
            self.account,
            self.account_scope,
            self.action,
            self.title,
            self.summary,
            self.url,
            self.visibility,
            json.dumps(self.redaction_flags, ensure_ascii=False),
            json.dumps(self.metadata, ensure_ascii=False),
        )

    @classmethod
    def from_db_row(cls, row: dict[str, Any]) -> ActivityEvent:
        return cls(
            id=row["id"],
            source=row["source"],
            native_id=row["native_id"],
            ts=row["ts"],
            end_ts=row["end_ts"],
            org=row["org"],
            workstream=row["workstream"] or "",
            actor=row["actor"],
            direction=row["direction"],
            origin=row["origin"],
            account=row["account"] or "",
            account_scope=row["account_scope"] or "work",
            action=row["action"],
            title=row["title"],
            summary=row["summary"] or "",
            url=row["url"] or "",
            visibility=row["visibility"],
            redaction_flags=json.loads(row["redaction_flags"] or "[]"),
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "native_id": self.native_id,
            "ts": self.ts,
            "end_ts": self.end_ts,
            "org": self.org,
            "workstream": self.workstream,
            "actor": self.actor,
            "direction": self.direction,
            "origin": self.origin,
            "account": self.account,
            "account_scope": self.account_scope,
            "action": self.action,
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "visibility": self.visibility,
            "redaction_flags": list(self.redaction_flags),
            "metadata": dict(self.metadata),
        }


@dataclass
class CollectorStatus:
    """Outcome of one source collector run (honest reporting of gaps/errors)."""

    source: str
    ok: bool
    events_collected: int = 0
    note: str = ""
    error: str = ""
    duration_ms: int = 0


@dataclass
class WorkstreamSummary:
    """A collapsed group of related events across sources."""

    key: str
    org: str
    title: str
    sources: list[str]
    direct_count: int
    fleet_count: int
    inbound_count: int
    total_count: int
    first_ts: str
    last_ts: str
    highlights: list[ActivityEvent]
    all_events: list[ActivityEvent]
    stats: dict[str, Any] = field(default_factory=dict)
