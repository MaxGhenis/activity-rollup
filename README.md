# activity-rollup

Local-first activity rollup across GitHub, local AI agents (Claude Code, Codex, Antigravity, Agent Mail), Gmail, Google Calendar, Granola, Slack, Signal, and Chief-of-Staff decisions—with an AI project-clustering layer modeled on Teamverse (`projects` + `signals`) and a fail-closed redaction gate for team sharing.

## Run it yourself

`self-review` lists your own GitHub work for a year: every pull request you opened that was merged, grouped by repository, plus how many pull requests you reviewed and how many issues you opened. It needs no config file and no AI service, and it writes the list to your computer without uploading anything.

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), [Git](https://git-scm.com/downloads) and the [GitHub CLI](https://cli.github.com). On a Mac, `xcode-select --install` installs Git.
2. Log in to GitHub: `gh auth login`
3. Run:

   ```bash
   uvx --from git+https://github.com/MaxGhenis/activity-rollup activity-rollup self-review --year 2026
   ```

The command writes `activity-rollup-<your-login>-2026.md` and a matching `.html` file to the current folder (change it with `--out`). It searches GitHub at most 28 times a minute, so a busy year takes a few minutes. Use `--from 2026-01-01 --to 2026-06-30` for another range, or `--login` to name a GitHub account other than the one `gh` uses.

The year runs from midnight on 1 January to midnight after 31 December in your computer's time zone, and stops at today. A GitHub search with bare dates doesn't know your time zone, so its count can differ by a few pull requests near each end.

If an organisation uses SAML single sign-on or restricts third-party apps, its private repositories appear only once your `gh` login is authorised for it. The report adds a note when GitHub says it left out single sign-on results.

If GitHub stops answering partway through, or you press Ctrl-C, the command still writes what it found, puts an INCOMPLETE banner at the top naming what's missing, and exits with a non-zero code. Run it again later to fill the gaps.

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
