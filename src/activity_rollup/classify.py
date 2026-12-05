"""Deterministic org routing, roster matching, and fail-closed redaction."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml

from .config import RollupConfig
from .models import (
    ORG_AXIOM,
    ORG_BOTH,
    ORG_OTHER,
    ORG_PE,
    ORG_PERSONAL,
    VISIBILITY_ORG,
    VISIBILITY_PRIVATE,
    VISIBILITY_SHAREABLE,
    ActivityEvent,
)

# Secret / credential patterns that ALWAYS force private_local and trigger redaction
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("secret_gh_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("secret_slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b")),
    ("secret_anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{15,}\b")),
    ("secret_openai_key", re.compile(r"\bsk-[A-Za-z0-9]{24,}\b")),
    ("secret_aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("secret_private_key", re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----")),
]

# Built-in personal/HR/sensitive topics that never cross into team-share exports
DEFAULT_SENSITIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "sensitive_personal_health_dating",
        re.compile(
            r"\b(?:therapist|therapy|psychiatrist|prescription|dating|hinge|bumble|tinder|"
            r"passport|social security number|ssn|tax return|w-?2|1099|bank statement|"
            r"credit card|apartment walkthrough|lease|moving company|coi requirement|"
            r"dentist|doctor|flight|amtrak|hotel|airbnb|airport)\b|^\s*travel\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sensitive_hr_personnel",
        re.compile(
            r"\b(?:payroll|salary|compensation|severance|termination|pip\b|visa sponsor|"
            r"performance review|offer letter|equity grant|personnel|stepping back)\b",
            re.IGNORECASE,
        ),
    ),
]


class RosterIndex:
    """Lookup table from emails/GitHub logins/names to org membership."""

    def __init__(self, path: str | Path | None) -> None:
        self.email_to_org: dict[str, str] = {}
        self.github_to_org: dict[str, str] = {}
        self.name_to_org: dict[str, str] = {}
        self.email_to_name: dict[str, str] = {}

        if not path:
            return
        p = Path(path)
        if not p.exists():
            return

        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            return

        org_map = {"pe": ORG_PE, "policyengine": ORG_PE, "axiom": ORG_AXIOM}
        for raw_org, people in data.items():
            org = org_map.get(str(raw_org).lower(), str(raw_org).lower())
            if not isinstance(people, list):
                continue
            for person in people:
                if not isinstance(person, dict):
                    continue
                name = str(person.get("name", "")).strip()
                if name:
                    self._add(self.name_to_org, name.lower(), org)
                for email in person.get("email", []) or []:
                    em = str(email).strip().lower()
                    if em:
                        self._add(self.email_to_org, em, org)
                        if name:
                            self.email_to_name[em] = name
                for gh in person.get("github", []) or []:
                    login = str(gh).strip().lower()
                    if login:
                        self._add(self.github_to_org, login, org)

    @staticmethod
    def _add(mapping: dict[str, str], key: str, org: str) -> None:
        existing = mapping.get(key)
        if existing and existing != org:
            mapping[key] = ORG_BOTH
        else:
            mapping[key] = org


class EventClassifier:
    """Assigns canonical org, workstream, visibility tier, and redaction flags."""

    def __init__(self, config: RollupConfig) -> None:
        self.config = config
        self.roster = RosterIndex(config.roster_path)
        self.denylist: list[tuple[str, re.Pattern[str]]] = list(DEFAULT_SENSITIVE_PATTERNS)

        for idx, pat in enumerate(config.redaction.denylist_patterns):
            pat = pat.strip()
            if pat:
                self.denylist.append((f"denylist_cfg_{idx}", re.compile(pat, re.IGNORECASE)))

        if config.redaction.denylist_file:
            df = Path(config.redaction.denylist_file)
            if df.exists():
                for idx, raw in enumerate(df.read_text(encoding="utf-8").splitlines()):
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    self.denylist.append(
                        (f"denylist_file_{idx}", re.compile(re.escape(line), re.IGNORECASE))
                    )

    def infer_org(self, event: ActivityEvent) -> str:
        """Infer canonical org, including detecting Axiom/PE work inside personal accounts."""
        matched: set[str] = set()

        # 1. Explicit repo/GitHub org match
        repo = str(event.metadata.get("repo", "") or "")
        repo_lower = repo.lower()
        for rule in self.config.orgs:
            for gh_org in rule.github_orgs:
                if repo_lower.startswith(gh_org.lower() + "/"):
                    matched.add(rule.id)
            for pat in rule.repo_patterns:
                if pat.lower() in repo_lower:
                    matched.add(rule.id)

        # 2. Text / domain / participant matching (surfaces work items inside personal accounts)
        haystack_parts = [
            event.title,
            event.summary,
            event.workstream,
            repo,
            event.actor,
            str(event.metadata.get("channel", "")),
            str(event.metadata.get("from", "")),
            " ".join(str(p) for p in event.metadata.get("participants", []) or []),
        ]
        haystack = " ".join(p for p in haystack_parts if p).lower()

        for rule in self.config.orgs:
            for dom in rule.domains:
                if dom.lower() in haystack:
                    matched.add(rule.id)
            for kw in rule.keywords:
                if re.search(rf"\b{re.escape(kw.lower())}\b", haystack):
                    matched.add(rule.id)

        # 3. Roster email/name matches
        for em, org in self.roster.email_to_org.items():
            if em in haystack:
                matched.add(org)
        for name, org in self.roster.name_to_org.items():
            if len(name) >= 5 and name in haystack:
                matched.add(org)

        # Combine org signals cleanly
        work_matches = matched & {ORG_AXIOM, ORG_PE, ORG_BOTH}
        if ORG_BOTH in work_matches or ({ORG_AXIOM, ORG_PE} <= work_matches):
            return ORG_BOTH
        if len(work_matches) == 1:
            return next(iter(work_matches))

        # Fall back to event's initial org (from account/workspace) if already known
        if event.org in {ORG_AXIOM, ORG_PE, ORG_BOTH, ORG_PERSONAL}:
            return event.org
        return ORG_PERSONAL if event.account_scope == "personal" else ORG_OTHER

    def scan_redaction_flags(self, event: ActivityEvent) -> list[str]:
        """Return all matched secret, privacy, or denylist flags for an event."""
        flags: list[str] = []
        blob = "\n".join(
            [
                event.title,
                event.summary,
                event.workstream,
                event.url,
                str(event.metadata.get("from", "")),
                " ".join(str(p) for p in event.metadata.get("participants", []) or []),
            ]
        )

        for name, pat in SECRET_PATTERNS:
            if pat.search(blob):
                flags.append(name)

        for name, pat in self.denylist:
            if pat.search(blob):
                flags.append(name)

        if event.account_scope == "personal":
            flags.append("personal_account")
        if event.source == "signal":
            flags.append("signal_source")
        if event.source == "agent_mail":
            flags.append("agent_mail_internal")

        return sorted(set(flags))

    def classify(self, event: ActivityEvent) -> ActivityEvent:
        """Mutate and return event with normalized org, workstream, visibility, and redaction flags."""
        event.org = self.infer_org(event)

        if not event.workstream:
            repo = str(event.metadata.get("repo", "") or "")
            if repo:
                event.workstream = repo
            elif event.source == "slack":
                ch = str(event.metadata.get("channel", "") or "dm")
                event.workstream = f"slack:{event.account}/{ch}"
            elif event.source == "signal":
                event.workstream = f"signal:{event.metadata.get('chat', 'chat')}"
            elif event.source in ("calendar", "granola"):
                event.workstream = f"meetings:{event.org}"
            elif event.source == "gmail":
                event.workstream = f"email:{event.org}"
            elif event.source == "cos_decision":
                event.workstream = str(event.metadata.get("workstream") or f"decisions:{event.org}")
            else:
                event.workstream = f"{event.source}:{event.org}"

        flags = self.scan_redaction_flags(event)
        event.redaction_flags = flags
        event.visibility = self._compute_visibility(event, flags)
        return event

    def _compute_visibility(self, event: ActivityEvent, flags: list[str]) -> str:
        """Fail-closed visibility assignment."""
        red = self.config.redaction

        # Any secret or sensitive denylist match stays strictly local
        if any(
            f.startswith(("secret_", "sensitive_", "denylist_"))
            for f in flags
        ):
            return VISIBILITY_PRIVATE

        # Personal accounts stay local unless explicitly enabled
        if event.account_scope == "personal" and not red.allow_personal_accounts_in_team_share:
            return VISIBILITY_PRIVATE

        # Signal and Agent Mail stay local by default
        if event.source == "signal" and not red.allow_signal_in_team_share:
            return VISIBILITY_PRIVATE
        if event.source == "agent_mail":
            return VISIBILITY_PRIVATE

        # Non-work orgs never leave private_local
        if event.org not in red.team_share_orgs:
            return VISIBILITY_PRIVATE

        if event.source not in red.team_share_sources:
            return VISIBILITY_PRIVATE

        # GitHub public/org PRs, issues, reviews on configured work orgs -> shareable_redacted
        if event.source == "github":
            return VISIBILITY_SHAREABLE

        # Work meetings: Granola recordings or multi-attendee Calendar meetings -> org_internal
        # Solo calendar holds/errands (0 attendees, not recorded in Granola) stay private_local.
        if event.source == "granola":
            return VISIBILITY_ORG
        if event.source == "calendar":
            has_attendees = bool(event.metadata.get("participants"))
            has_granola = event.metadata.get("source_merged") == "calendar+granola"
            if (has_attendees or has_granola) and event.action == "meeting":
                return VISIBILITY_ORG
            return VISIBILITY_PRIVATE

        # Work Slack messages in public/team channels (not 1:1 DMs) -> org_internal
        if event.source == "slack":
            if event.metadata.get("is_dm"):
                return VISIBILITY_PRIVATE
            return VISIBILITY_ORG

        # Work Gmail: sent/replied subject lines only stay private_local unless org_internal?
        # Keep raw emails private_local by default to prevent accidental disclosure of external correspondence.
        if event.source == "gmail":
            return VISIBILITY_PRIVATE

        # Local agent sessions: repo-level metadata/counts can be org_internal only for real Org/Repo paths
        if event.source in ("claudecode", "codex", "antigravity"):
            repo = str(event.metadata.get("repo", "") or "")
            is_real_repo = (
                "/" in repo
                and not repo.endswith(("/_worktrees", "/.worktrees"))
                and not repo.startswith((".", "/"))
            )
            if is_real_repo and event.org in red.team_share_orgs:
                return VISIBILITY_ORG
            return VISIBILITY_PRIVATE

        # CoS decisions: stay private_local by default (often reference personnel/funders)
        if event.source == "cos_decision":
            return VISIBILITY_PRIVATE

        return VISIBILITY_PRIVATE


def sanitize_for_team_share(
    events: list[ActivityEvent],
    config: RollupConfig,
    *,
    orgs: list[str] | None = None,
) -> tuple[list[ActivityEvent], dict[str, int]]:
    """Fail-closed filter + field scrubber for team-shareable outputs.

    Returns (safe_events, dropped_counts_by_reason).
    """
    allowed_orgs = set(orgs or config.redaction.team_share_orgs)
    safe: list[ActivityEvent] = []
    dropped: dict[str, int] = {}

    def _drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    for ev in events:
        if ev.visibility == VISIBILITY_PRIVATE:
            reason = ev.redaction_flags[0] if ev.redaction_flags else f"private_{ev.source}"
            _drop(reason)
            continue
        if ev.org not in allowed_orgs:
            _drop(f"org_{ev.org}")
            continue
        if ev.account_scope == "personal" and not config.redaction.allow_personal_accounts_in_team_share:
            _drop("personal_account")
            continue
        if ev.source == "signal" and not config.redaction.allow_signal_in_team_share:
            _drop("signal_source")
            continue
        if any(f.startswith(("secret_", "sensitive_", "denylist_")) for f in ev.redaction_flags):
            _drop("redaction_flag")
            continue

        # Deep copy and scrub potentially sensitive fields before sharing
        clean = copy.deepcopy(ev)
        if clean.source in ("claudecode", "codex", "antigravity"):
            if not config.redaction.allow_agent_prompts_in_team_share:
                repo = clean.metadata.get("repo") or clean.workstream
                commits = clean.metadata.get("commits", 0)
                clean.title = f"{clean.source} session in {repo}" + (
                    f" ({commits} commits)" if commits else ""
                )
                clean.summary = ""
                clean.url = ""
        elif clean.source in ("granola", "calendar"):
            # Keep meeting title, time, and duration; strip detailed notes/transcripts/personal attendee emails
            clean.summary = ""
            clean.metadata = {
                k: v
                for k, v in clean.metadata.items()
                if k in ("duration_minutes", "source_merged", "meeting_count")
            }
        elif clean.source == "slack":
            # Keep channel + short sanitized headline without raw DM content
            clean.summary = clean.summary[:120]

        # Final fail-closed secret sweep on scrubbed strings
        scrubbed_blob = f"{clean.title}\n{clean.summary}\n{clean.url}"
        if any(pat.search(scrubbed_blob) for _, pat in SECRET_PATTERNS):
            _drop("post_scrub_secret")
            continue

        safe.append(clean)

    return safe, dropped
