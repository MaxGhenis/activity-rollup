"""Portable YAML configuration so any team member can run activity-rollup."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def _expand(path: str | None) -> str | None:
    if not path:
        return None
    return os.path.expanduser(path)


@dataclass
class AccountConfig:
    email: str
    default_org: str = "personal"  # axiom | policyengine | both | personal | other
    scope: str = "personal"  # work | personal
    gmail: bool = True
    calendar: bool = False


@dataclass
class SlackWorkspaceConfig:
    name: str
    org: str
    secret_name: str = ""  # agent-secret key
    env_var: str = ""  # fallback env var for teammates without agent-secret


@dataclass
class OrgRuleConfig:
    id: str  # axiom | policyengine | both | personal
    label: str
    github_orgs: list[str] = field(default_factory=list)
    repo_patterns: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)


@dataclass
class RedactionConfig:
    denylist_patterns: list[str] = field(default_factory=list)
    denylist_file: str | None = None
    team_share_orgs: list[str] = field(default_factory=lambda: ["axiom", "policyengine", "both"])
    team_share_sources: list[str] = field(
        default_factory=lambda: [
            "github",
            "calendar",
            "granola",
            "slack",
            "gmail",
            "claudecode",
            "codex",
            "antigravity",
            "cos_decision",
        ]
    )
    allow_personal_accounts_in_team_share: bool = False
    allow_signal_in_team_share: bool = False
    allow_agent_prompts_in_team_share: bool = False


@dataclass
class RollupConfig:
    user_name: str = "User"
    user_handle: str = ""
    github_username: str = ""
    timezone: str = "America/New_York"
    db_path: str = "data/activity.db"
    roster_path: str | None = None
    agent_secret_bin: str = "~/bin/agent-secret"

    # Sources
    github_enabled: bool = True
    github_orgs: list[str] = field(default_factory=list)
    github_include_personal: bool = True

    google_accounts: list[AccountConfig] = field(default_factory=list)
    slack_workspaces: list[SlackWorkspaceConfig] = field(default_factory=list)

    signal_enabled: bool = False
    signal_work_groups: list[str] = field(default_factory=list)

    granola_enabled: bool = False
    granola_bin: str = "~/bin/granola-cc"

    logpile_enabled: bool = False
    logpile_db_path: str = "~/logpile/logpile.db"

    antigravity_enabled: bool = False
    antigravity_conversations_dir: str = "~/.gemini/antigravity/conversations"
    antigravity_brain_dir: str = "~/.gemini/antigravity/brain"

    agent_mail_enabled: bool = False
    agent_mail_repo_path: str = "~/.local/share/mcp-agent-mail/git_mailbox_repo"

    cos_enabled: bool = False
    cos_decisions_path: str = "~/chief-of-staff/state/decisions/decisions.jsonl"
    cos_loops_path: str = "~/chief-of-staff/loops.md"

    orgs: list[OrgRuleConfig] = field(default_factory=list)
    redaction: RedactionConfig = field(default_factory=RedactionConfig)

    @property
    def own_emails(self) -> set[str]:
        return {a.email.lower() for a in self.google_accounts}

    def resolve_path(self, raw: str | None, base_dir: Path | None = None) -> Path | None:
        if not raw:
            return None
        expanded = Path(os.path.expanduser(raw))
        if expanded.is_absolute() or base_dir is None:
            return expanded
        return (base_dir / expanded).resolve()


def load_config(path: str | Path) -> RollupConfig:
    """Load a RollupConfig from a YAML file."""
    cfg_path = Path(os.path.expanduser(str(path))).resolve()
    data: dict[str, Any] = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    user = data.get("user", {})
    sources = data.get("sources", {})
    gh = sources.get("github", {})
    sig = sources.get("signal", {})
    gran = sources.get("granola", {})
    lp = sources.get("logpile", {})
    ag = sources.get("antigravity", {})
    am = sources.get("agent_mail", {})
    cos = sources.get("cos", {})
    red = data.get("redaction", {})

    accounts = [
        AccountConfig(
            email=a["email"],
            default_org=a.get("default_org", "personal"),
            scope=a.get("scope", "personal"),
            gmail=bool(a.get("gmail", True)),
            calendar=bool(a.get("calendar", False)),
        )
        for a in sources.get("google_accounts", [])
    ]

    slacks = [
        SlackWorkspaceConfig(
            name=s["name"],
            org=s.get("org", "other"),
            secret_name=s.get("secret_name", ""),
            env_var=s.get("env_var", ""),
        )
        for s in sources.get("slack_workspaces", [])
    ]

    orgs = [
        OrgRuleConfig(
            id=o["id"],
            label=o.get("label", o["id"].title()),
            github_orgs=list(o.get("github_orgs", [])),
            repo_patterns=list(o.get("repo_patterns", [])),
            domains=list(o.get("domains", [])),
            keywords=list(o.get("keywords", [])),
        )
        for o in data.get("orgs", [])
    ]

    redaction = RedactionConfig(
        denylist_patterns=list(red.get("denylist_patterns", [])),
        denylist_file=_expand(red.get("denylist_file")),
        team_share_orgs=list(red.get("team_share_orgs", ["axiom", "policyengine", "both"])),
        team_share_sources=list(
            red.get(
                "team_share_sources",
                [
                    "github",
                    "calendar",
                    "granola",
                    "slack",
                    "gmail",
                    "claudecode",
                    "codex",
                    "antigravity",
                    "cos_decision",
                ],
            )
        ),
        allow_personal_accounts_in_team_share=bool(
            red.get("allow_personal_accounts_in_team_share", False)
        ),
        allow_signal_in_team_share=bool(red.get("allow_signal_in_team_share", False)),
        allow_agent_prompts_in_team_share=bool(
            red.get("allow_agent_prompts_in_team_share", False)
        ),
    )

    db_raw = data.get("db_path", "data/activity.db")
    db_path = Path(os.path.expanduser(db_raw))
    if not db_path.is_absolute():
        db_path = (cfg_path.parent / db_path).resolve()

    return RollupConfig(
        user_name=user.get("name", "User"),
        user_handle=user.get("handle", ""),
        github_username=gh.get("username", user.get("github_username", "")),
        timezone=user.get("timezone", "America/New_York"),
        db_path=str(db_path),
        roster_path=_expand(data.get("roster_path")),
        agent_secret_bin=_expand(data.get("agent_secret_bin", "~/bin/agent-secret")) or "",
        github_enabled=bool(gh.get("enabled", True)),
        github_orgs=list(gh.get("orgs", [])),
        github_include_personal=bool(gh.get("include_personal", True)),
        google_accounts=accounts,
        slack_workspaces=slacks,
        signal_enabled=bool(sig.get("enabled", False)),
        signal_work_groups=list(sig.get("work_groups", [])),
        granola_enabled=bool(gran.get("enabled", False)),
        granola_bin=_expand(gran.get("bin", "~/bin/granola-cc")) or "",
        logpile_enabled=bool(lp.get("enabled", False)),
        logpile_db_path=_expand(lp.get("db_path", "~/logpile/logpile.db")) or "",
        antigravity_enabled=bool(ag.get("enabled", False)),
        antigravity_conversations_dir=_expand(
            ag.get("conversations_dir", "~/.gemini/antigravity/conversations")
        )
        or "",
        antigravity_brain_dir=_expand(ag.get("brain_dir", "~/.gemini/antigravity/brain")) or "",
        agent_mail_enabled=bool(am.get("enabled", False)),
        agent_mail_repo_path=_expand(
            am.get("repo_path", "~/.local/share/mcp-agent-mail/git_mailbox_repo")
        )
        or "",
        cos_enabled=bool(cos.get("enabled", False)),
        cos_decisions_path=_expand(
            cos.get("decisions_path", "~/chief-of-staff/state/decisions/decisions.jsonl")
        )
        or "",
        cos_loops_path=_expand(cos.get("loops_path", "~/chief-of-staff/loops.md")) or "",
        orgs=orgs,
        redaction=redaction,
    )
