"""Collector orchestration, Calendar+Granola deduplication, and classification."""

from __future__ import annotations

import re
import time
from datetime import datetime

from ..classify import EventClassifier
from ..config import RollupConfig
from ..models import ActivityEvent, CollectorStatus
from .antigravity import collect_antigravity
from .cos import collect_agent_mail, collect_cos
from .github import collect_github
from .google import collect_calendar, collect_gmail
from .granola import collect_granola
from .logpile import collect_logpile
from .signal import collect_signal
from .slack import collect_slack

COLLECTORS = [
    ("github", collect_github),
    ("logpile", collect_logpile),
    ("antigravity", collect_antigravity),
    ("gmail", collect_gmail),
    ("calendar", collect_calendar),
    ("granola", collect_granola),
    ("slack", collect_slack),
    ("signal", collect_signal),
    ("cos", collect_cos),
    ("agent_mail", collect_agent_mail),
]


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def merge_calendar_and_granola(events: list[ActivityEvent]) -> list[ActivityEvent]:
    """Merge matching Granola recordings onto Calendar events to avoid double-counting.

    Matches when start times are within 15 minutes and normalized titles overlap
    substantially (or one contains the other). Keeps the richer combined record.
    """
    cals = [e for e in events if e.source == "calendar"]
    grans = [e for e in events if e.source == "granola"]
    others = [e for e in events if e.source not in ("calendar", "granola")]

    if not cals or not grans:
        return events

    def _epoch(iso: str) -> float:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    matched_gran_ids: set[str] = set()
    for cal in cals:
        cal_t = _epoch(cal.ts)
        cal_nt = _norm_title(cal.title)
        cal_words = set(cal_nt.split())
        for gr in grans:
            if gr.id in matched_gran_ids:
                continue
            if abs(_epoch(gr.ts) - cal_t) > 900:  # 15 minutes
                continue
            gr_nt = _norm_title(gr.title)
            gr_words = set(gr_nt.split())
            overlap = len(cal_words & gr_words)
            if (
                cal_nt in gr_nt
                or gr_nt in cal_nt
                or (cal_words and gr_words and overlap / min(len(cal_words), len(gr_words)) >= 0.5)
            ):
                # Merge Granola duration & ID onto Calendar event and mark as real meeting
                cal.action = "meeting"
                cal.metadata["granola_id"] = gr.metadata.get("granola_id", gr.native_id)
                cal.metadata["source_merged"] = "calendar+granola"
                if gr.metadata.get("duration_minutes"):
                    cal.metadata["recorded_minutes"] = gr.metadata["duration_minutes"]
                cal.summary = (
                    f"{cal.summary} · Granola recorded "
                    f"({int(round(float(gr.metadata.get('duration_minutes') or 0)))}m)"
                ).strip(" ·")
                matched_gran_ids.add(gr.id)
                break

    unmatched_grans = [g for g in grans if g.id not in matched_gran_ids]
    return others + cals + unmatched_grans


def collect_all(
    config: RollupConfig,
    start_dt: datetime,
    end_dt: datetime,
    *,
    only_sources: list[str] | None = None,
) -> tuple[list[ActivityEvent], list[CollectorStatus]]:
    """Run all configured collectors, classify events, and report per-source status."""
    classifier = EventClassifier(config)
    all_events: list[ActivityEvent] = []
    statuses: list[CollectorStatus] = []
    selected = set(only_sources) if only_sources else None

    for name, fn in COLLECTORS:
        if selected is not None and name not in selected:
            continue
        t0 = time.monotonic()
        try:
            evs, note = fn(config, start_dt, end_dt)
            dt_ms = int((time.monotonic() - t0) * 1000)
            all_events.extend(evs)
            statuses.append(
                CollectorStatus(
                    source=name,
                    ok=True,
                    events_collected=len(evs),
                    note=note,
                    duration_ms=dt_ms,
                )
            )
        except Exception as exc:
            dt_ms = int((time.monotonic() - t0) * 1000)
            statuses.append(
                CollectorStatus(
                    source=name,
                    ok=False,
                    events_collected=0,
                    error=str(exc)[:240],
                    duration_ms=dt_ms,
                )
            )

    merged = merge_calendar_and_granola(all_events)
    classified = [classifier.classify(ev) for ev in merged]
    return classified, statuses
