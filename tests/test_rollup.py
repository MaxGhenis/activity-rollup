"""Unit and fail-closed privacy tests for activity-rollup."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from activity_rollup.classify import EventClassifier, sanitize_for_team_share
from activity_rollup.cli import parse_window
from activity_rollup.collectors import merge_calendar_and_granola
from activity_rollup.collectors.granola import parse_granola_simple_output
from activity_rollup.config import AccountConfig, OrgRuleConfig, RedactionConfig, RollupConfig
from activity_rollup.db import ActivityDB
from activity_rollup.models import (
    ORG_AXIOM,
    ORG_BOTH,
    ORG_PE,
    ORG_PERSONAL,
    ORIGIN_DIRECT,
    ORIGIN_FLEET,
    VISIBILITY_ORG,
    VISIBILITY_PRIVATE,
    VISIBILITY_SHAREABLE,
    ActivityEvent,
)
from activity_rollup.render_html import render_html
from activity_rollup.render_md import render_json_bundle, render_markdown


def _sample_config(tmp_path: Path) -> RollupConfig:
    roster = tmp_path / "roster.yaml"
    roster.write_text(
        """
pe:
  - name: Pat Example
    email: [pat@policyengine.org]
    github: [example-dev]
axiom:
  - name: Robin Sample
    email: [robin@axiom.org]
    github: []
""",
        encoding="utf-8",
    )
    deny_file = tmp_path / "client-bar.txt"
    deny_file.write_text("# confidential clients\nSecretClientCorp\n", encoding="utf-8")

    return RollupConfig(
        user_name="Max Ghenis",
        user_handle="MaxGhenis",
        github_username="MaxGhenis",
        timezone="America/New_York",
        db_path=str(tmp_path / "activity.db"),
        roster_path=str(roster),
        google_accounts=[
            AccountConfig(email="max@policyengine.org", default_org=ORG_PE, scope="work"),
            AccountConfig(email="max@maxghenis.com", default_org=ORG_PERSONAL, scope="personal"),
        ],
        orgs=[
            OrgRuleConfig(
                id=ORG_PE,
                label="PolicyEngine",
                github_orgs=["PolicyEngine"],
                domains=["policyengine.org"],
                keywords=["policyengine", "microdf"],
            ),
            OrgRuleConfig(
                id=ORG_AXIOM,
                label="Axiom",
                github_orgs=["TheAxiomFoundation"],
                domains=["axiom.org"],
                keywords=["axiom", "rulespec"],
            ),
        ],
        redaction=RedactionConfig(
            denylist_patterns=[r"\bballmer\b"],
            denylist_file=str(deny_file),
            team_share_orgs=[ORG_AXIOM, ORG_PE, ORG_BOTH],
            allow_personal_accounts_in_team_share=False,
            allow_signal_in_team_share=False,
            allow_agent_prompts_in_team_share=False,
        ),
    )


def test_personal_account_work_tagged_but_never_leaks_to_team_share(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path)
    clf = EventClassifier(cfg)

    ev = ActivityEvent(
        source="gmail",
        native_id="personal-1",
        ts="2026-12-03T15:00:00Z",
        title="RuleSpec architecture follow-up with Robin Sample",
        action="email_sent",
        org=ORG_PERSONAL,
        account="max@maxghenis.com",
        account_scope="personal",
        direction="outbound",
        origin=ORIGIN_DIRECT,
    )
    clf.classify(ev)
    # Surfaced as Axiom work in private view
    assert ev.org == ORG_AXIOM
    # Strictly private_local so it never crosses into team share
    assert ev.visibility == VISIBILITY_PRIVATE
    assert "personal_account" in ev.redaction_flags

    safe, dropped = sanitize_for_team_share([ev], cfg)
    assert safe == []
    assert sum(dropped.values()) == 1


def test_fail_closed_redaction_blocks_secrets_denylist_signal_and_dms(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path)
    clf = EventClassifier(cfg)

    events = [
        # Safe GitHub PR in PolicyEngine -> shareable
        ActivityEvent(
            source="github",
            native_id="pr1",
            ts="2026-12-03T14:00:00Z",
            title="Merged PR #10: Add state SNAP parameter",
            action="pr_merged",
            account="MaxGhenis",
            account_scope="work",
            metadata={"repo": "PolicyEngine/policyengine-us"},
        ),
        # Secret token inside PR title -> blocked!
        ActivityEvent(
            source="github",
            native_id="pr_secret",
            ts="2026-12-03T14:05:00Z",
            title="Debug token ghp_1234567890abcdefghijklmno",
            action="pr_opened",
            account="MaxGhenis",
            account_scope="work",
            metadata={"repo": "PolicyEngine/policyengine-us"},
        ),
        # Client-bar denylist file match -> blocked!
        ActivityEvent(
            source="granola",
            native_id="g_client",
            ts="2026-12-03T16:00:00Z",
            title="Axiom briefing with SecretClientCorp",
            action="meeting",
            account="granola",
            account_scope="work",
            metadata={"duration_minutes": 30},
        ),
        # Config regex denylist match -> blocked!
        ActivityEvent(
            source="calendar",
            native_id="cal_funder",
            ts="2026-12-03T17:00:00Z",
            title="Axiom Ballmer prep",
            action="meeting",
            account="max@axiom.org",
            account_scope="work",
            metadata={"duration_minutes": 30},
        ),
        # Signal message mentioning PolicyEngine -> blocked!
        ActivityEvent(
            source="signal",
            native_id="sig1",
            ts="2026-12-03T18:00:00Z",
            title="Sent 2 msgs — Pat Example",
            action="signal_sent",
            account="signal",
            account_scope="personal",
            summary="Checking PolicyEngine release",
        ),
        # Slack 1:1 DM -> blocked!
        ActivityEvent(
            source="slack",
            native_id="sl_dm",
            ts="2026-12-03T18:10:00Z",
            title="Sent 3 messages in DM (robin)",
            action="slack_sent",
            org=ORG_AXIOM,
            account="Axiom Foundation",
            account_scope="work",
            metadata={"is_dm": True, "channel": "robin"},
        ),
        # Slack public work channel -> org_internal (allowed in team share)
        ActivityEvent(
            source="slack",
            native_id="sl_chan",
            ts="2026-12-03T18:20:00Z",
            title="Sent 2 messages in #engineering (Axiom Foundation)",
            action="slack_sent",
            org=ORG_AXIOM,
            account="Axiom Foundation",
            account_scope="work",
            summary="RuleSpec v2 benchmark passed",
            metadata={"is_dm": False, "channel": "engineering"},
        ),
        # Local agent session in work repo -> org_internal, prompt scrubbed in team share
        ActivityEvent(
            source="claudecode",
            native_id="cc1",
            ts="2026-12-03T19:00:00Z",
            title="Fix private prompt details in PolicyEngine/policyengine-us",
            action="agent_session",
            account="claudecode",
            account_scope="work",
            summary="Sensitive prompt text that must be scrubbed",
            url="http://127.0.0.1:5002/sessions/cc1",
            metadata={"repo": "PolicyEngine/policyengine-us", "commits": 3},
        ),
    ]

    classified = [clf.classify(e) for e in events]
    assert classified[0].visibility == VISIBILITY_SHAREABLE
    assert classified[1].visibility == VISIBILITY_PRIVATE
    assert classified[2].visibility == VISIBILITY_PRIVATE
    assert classified[3].visibility == VISIBILITY_PRIVATE
    assert classified[4].visibility == VISIBILITY_PRIVATE
    assert classified[5].visibility == VISIBILITY_PRIVATE
    assert classified[6].visibility == VISIBILITY_ORG
    assert classified[7].visibility == VISIBILITY_ORG

    safe, dropped = sanitize_for_team_share(classified, cfg)
    safe_ids = {e.native_id for e in safe}
    assert safe_ids == {"pr1", "sl_chan", "cc1"}
    assert sum(dropped.values()) == 5

    # Verify agent prompt and local URL were scrubbed in team share
    cc_safe = next(e for e in safe if e.native_id == "cc1")
    assert "Sensitive prompt text" not in cc_safe.summary
    assert "private prompt details" not in cc_safe.title
    assert cc_safe.url == ""

    # Verify rendered HTML, Markdown, and JSON contain ZERO leaked strings
    for rendered in (
        render_html(safe, cfg, start_label="2026-11-27", end_label="2026-12-04", mode="team", dropped_counts=dropped),
        render_markdown(safe, cfg, start_label="2026-11-27", end_label="2026-12-04", mode="team", dropped_counts=dropped),
        render_json_bundle(safe, cfg, start_label="2026-11-27", end_label="2026-12-04", mode="team", dropped_counts=dropped),
    ):
        assert "ghp_1234567890" not in rendered
        assert "SecretClientCorp" not in rendered
        assert "Ballmer" not in rendered
        assert "Sensitive prompt text" not in rendered
        assert "DM (robin)" not in rendered


def test_calendar_and_granola_merge_prevents_double_counting() -> None:
    cal = ActivityEvent(
        source="calendar",
        native_id="ical-1",
        ts="2026-11-30T16:00:00Z",
        title="PolicyEngine stand-up",
        action="meeting",
        org=ORG_PE,
        metadata={"duration_minutes": 60},
    )
    gran_match = ActivityEvent(
        source="granola",
        native_id="1434bc2f",
        ts="2026-11-30T16:01:00Z",
        title="PolicyEngine stand-up+",
        action="meeting",
        metadata={"granola_id": "1434bc2f", "duration_minutes": 59.8},
    )
    gran_other = ActivityEvent(
        source="granola",
        native_id="c5fd1c9f",
        ts="2026-11-30T13:30:00Z",
        title="Axiom architecture call",
        action="meeting",
        metadata={"granola_id": "c5fd1c9f", "duration_minutes": 45.0},
    )

    merged = merge_calendar_and_granola([cal, gran_match, gran_other])
    assert len(merged) == 2
    cal_out = next(e for e in merged if e.source == "calendar")
    assert cal_out.metadata["source_merged"] == "calendar+granola"
    assert cal_out.metadata["granola_id"] == "1434bc2f"


def test_parse_granola_simple_output() -> None:
    sample = """
Loaded 500 meetings, matching cap.
Displaying 2 of 2 matching meetings.
UK weekly
ID: 1c7914e6-2e1 | Date: 2026-11-30 10:31 | Duration: 28m 8s | Participants: 3

Org Ops: Robin + Max
ID: 45f90c6c-e4d | Date: 2026-11-30 15:44 | Duration: 1h 38m | Participants: 2
"""
    evs = parse_granola_simple_output(sample, "America/New_York", "MaxGhenis")
    assert len(evs) == 2
    assert evs[0].title == "UK weekly"
    assert evs[0].metadata["duration_minutes"] == 28.1
    assert evs[1].metadata["duration_minutes"] == 98.0


def test_db_idempotent_upsert_and_window_parse(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    s, e, sl, el = parse_window(last="7d", from_date=None, to_date=None, tz_name="America/New_York", now=now)
    assert sl == "2026-11-27"
    assert el == "2026-12-04"
    assert s < e

    ev = ActivityEvent(
        source="github",
        native_id="pr:1",
        ts="2026-12-03T12:00:00Z",
        title="Merged PR #1",
        action="pr_merged",
        org=ORG_AXIOM,
        origin=ORIGIN_FLEET,
    )
    with ActivityDB(tmp_path / "t.db") as db:
        db.upsert_events([ev])
        db.upsert_events([ev])  # idempotent
        rows = db.query_events(start_ts="2026-11-27T00:00:00Z", end_ts="2026-12-05T00:00:00Z")
        assert len(rows) == 1
        assert rows[0].title == "Merged PR #1"


def test_travel_on_work_calendar_and_non_repo_sessions_stay_private(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path)
    clf = EventClassifier(cfg)

    travel = ActivityEvent(
        source="calendar",
        native_id="cal-travel",
        ts="2026-11-27T07:30:00Z",
        title="Travel: Seville to New York",
        action="meeting",
        org=ORG_PE,
        account="max@policyengine.org",
        account_scope="work",
        metadata={"participants": ["travel@example.com"]},
    )
    solo_errand = ActivityEvent(
        source="calendar",
        native_id="cal-haircut",
        ts="2026-12-04T15:00:00Z",
        title="Haircut",
        action="meeting",
        org=ORG_PE,
        account="max@policyengine.org",
        account_scope="work",
        metadata={"participants": []},
    )
    home_session = ActivityEvent(
        source="claudecode",
        native_id="cc-home",
        ts="2026-12-01T10:00:00Z",
        title="PolicyEngine session in home dir",
        action="agent_session",
        org=ORG_PE,
        account="claudecode",
        account_scope="work",
        metadata={"repo": "maxghenis"},
    )
    wt_session = ActivityEvent(
        source="antigravity",
        native_id="ag-wt",
        ts="2026-12-01T11:00:00Z",
        title="Axiom worktree session",
        action="agent_session",
        org=ORG_AXIOM,
        account="antigravity",
        account_scope="work",
        metadata={"repo": "TheAxiomFoundation/_worktrees"},
    )

    classified = [clf.classify(e) for e in (travel, solo_errand, home_session, wt_session)]
    assert all(e.visibility == VISIBILITY_PRIVATE for e in classified)
    safe, dropped = sanitize_for_team_share(classified, cfg)
    assert safe == []
    assert sum(dropped.values()) == 4


def test_cos_decisions_reads_ruled_at_and_cross_org(tmp_path: Path) -> None:
    import json
    from activity_rollup.collectors.cos import collect_cos

    dec_file = tmp_path / "decisions.jsonl"
    dec_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "d3787",
                        "created": "2026-12-02",
                        "org": "cross",
                        "workstream": "Fundraising",
                        "decision": "Approve US roadmap workbook",
                        "status": "decided",
                        "ruling": "Approve with two edits",
                        "ruled_at": "2026-12-03T15:32",
                    }
                ),
                json.dumps(
                    {
                        "id": "d3790",
                        "created": "2026-12-03",
                        "org": "pe",
                        "workstream": "PE US",
                        "decision": "Pending item",
                        "status": "open",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = _sample_config(tmp_path)
    cfg.cos_enabled = True
    cfg.cos_decisions_path = str(dec_file)

    evs, note = collect_cos(
        cfg,
        datetime(2026, 11, 27, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 5, 4, 59, tzinfo=UTC),
    )
    assert "1 ruled by Max" in note
    ruled = [e for e in evs if e.action == "decision_ruled"]
    assert len(ruled) == 1
    assert ruled[0].origin == ORIGIN_DIRECT
    assert ruled[0].org == ORG_BOTH


def test_merge_bundles_refuses_private_and_merges_team(tmp_path: Path) -> None:
    import json
    import pytest
    from activity_rollup.merge import load_team_bundles, merge_bundles, render_merged_html, render_merged_markdown

    priv_p = tmp_path / "max-private.json"
    priv_p.write_text(json.dumps({"schema_version": "activity-rollup/v1", "mode": "private"}), encoding="utf-8")
    with pytest.raises(ValueError, match="refuses to merge non-team bundle"):
        load_team_bundles([priv_p])

    def _mk(name: str, prs: int, proj: str) -> Path:
        p = tmp_path / f"{name.lower()}-team.json"
        p.write_text(
            json.dumps(
                {
                    "schema_version": "activity-rollup/v1",
                    "mode": "team",
                    "user": {"name": name, "handle": name.lower()},
                    "window": {"start": "2026-11-27", "end": "2026-12-04"},
                    "scoreboard": {"prs_merged": prs, "prs_reviewed": 2, "meetings_count": 3, "meeting_hours": 2.5},
                    "ai_summary": {
                        "headline": f"{name} shipped {proj}",
                        "projects": [
                            {
                                "id": "p1",
                                "name": proj,
                                "org": "policyengine",
                                "status_note": "On track",
                                "shipped_or_decided": ["Shipped v1"],
                            }
                        ],
                    },
                    "teamverse_signals": [
                        {"project": proj, "org": "policyengine", "source": "github", "date": "2026-12-01", "fact": "Merged PR #1"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        return p

    bundles = load_team_bundles([_mk("Max", 10, "Scottish Budget"), _mk("Lee", 5, "Axiom API")])
    merged = merge_bundles(bundles)
    assert merged["scoreboard"]["prs_merged"] == 15
    assert merged["scoreboard"]["meeting_hours"] == 5.0
    assert len(merged["projects"]) == 2
    assert "Scottish Budget" in render_merged_markdown(merged)
    assert "Axiom API" in render_merged_html(merged)


def test_teamverse_signal_payloads_fail_closed_and_map_projects() -> None:
    import pytest
    from activity_rollup.teamverse import build_signal_payloads

    with pytest.raises(ValueError, match="non-team bundle"):
        build_signal_payloads({"mode": "private", "teamverse_signals": []})

    bundle = {
        "mode": "team",
        "window": {"start": "2026-11-27", "end": "2026-12-04"},
        "teamverse_signals": [
            {
                "project": "Scottish Budget 2027-28",
                "org": "policyengine",
                "source": "github",
                "date": "2026-12-03",
                "fact": "Reviewed 15 PRs for Phase 1 dashboard",
                "event_id": "github_abc123",
                "url": "https://github.com/PolicyEngine/uk-scottish-budget-2027-28/pull/46",
            },
            {
                "project": "Leak check",
                "org": "axiom",
                "source": "slack",
                "date": "2026-12-03",
                "fact": "Oops token ghp_1234567890abcdefghijklmno",
            },
        ],
    }
    catalog = {
        "projects": [
            {"id": "proj_scot", "org": "policyengine", "name": "Scottish Budget 2027-28"}
        ]
    }
    payloads = build_signal_payloads(bundle, projects_catalog=catalog, visibility="team")
    assert list(payloads.keys()) == ["policyengine"]
    assert len(payloads["policyengine"]) == 1
    sig = payloads["policyengine"][0]
    assert sig["project_id"] == "proj_scot"
    assert sig["kind"] == "pull_request"
    assert sig["source"] == "github"
    assert sig["visibility"] == "team"



