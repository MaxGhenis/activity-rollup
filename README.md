# activity-rollup

Local-first activity rollup across GitHub, local AI agents (Claude Code, Codex, Antigravity, Agent Mail), Gmail, Google Calendar, Granola, Slack, Signal, and Chief-of-Staff decisions—with an AI project-clustering layer modeled on Teamverse (`projects` + `signals`) and a fail-closed redaction gate for team sharing.

## Quick start

```bash
uv sync --extra dev
cp config.example.yaml config.local.yaml
# Edit config.local.yaml with your GitHub login, email accounts, and Slack tokens

# Collect the past 7 days and generate both private and team-shareable reports
uv run activity-rollup run --last 7d --ai

# Custom date range or org filter
uv run activity-rollup run --from 2026-11-27 --to 2026-12-04 --org axiom,policyengine --ai

# Regenerate only the redacted team-shareable report from cached SQLite data
uv run activity-rollup report --last 7d --mode team --ai --formats html,md,json
```

## Sharing with colleagues and Teamverse

1. **Multi-person team rollup:** Each colleague runs `activity-rollup run --last 7d --mode team --ai` and shares their redacted `*-team.json`. Combine them locally:
   ```bash
   uv run activity-rollup merge alice-team.json max-team.json --out-dir reports
   ```
2. **Teamverse integration** (after signing in with `crm auth login`):
   ```bash
   # Pull live Teamverse projects & milestones so AI clustering maps onto active projects
   uv run activity-rollup teamverse pull-projects --out data/teamverse-projects.yaml
   uv run activity-rollup report --last 7d --mode both --ai --projects-file data/teamverse-projects.yaml

   # Preview redacted signals before pushing (dry-run by default)
   uv run activity-rollup teamverse push-signals reports/you-*-team.json
   uv run activity-rollup teamverse push-signals reports/you-*-team.json --yes
   ```

## Privacy model

Every event starts `private_local` and passes through deterministic fail-closed rules before entering a `--mode team` export:

- **Personal accounts** (`scope: personal`) are indexed in your private view and tagged `axiom` or `policyengine` when work-related, while remaining excluded from team exports by default.
- **Signal, Gmail, Slack DMs, solo calendar holds/errands, Agent Mail, and Chief-of-Staff decisions** remain `private_local`.
- **Local agent sessions** on work repos export only repo-level counts in team mode (prompts, summaries, and local URLs are stripped).
- **Separate LLM prompts:** Team AI summaries receive only post-redaction safe events so private data never enters the team prompt.
- **Secret and denylist scanning** blocks tokens (`ghp_`, `xoxp-`, `sk-ant-`, etc.), HR/personal patterns, and any custom terms in `redaction.denylist_patterns` or `redaction.denylist_file`.

## Tests

```bash
uv run pytest
```
