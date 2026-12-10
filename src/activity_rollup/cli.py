"""CLI entrypoint for activity-rollup."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .classify import EventClassifier, sanitize_for_team_share
from .collectors import collect_all
from .config import RollupConfig, load_config
from .db import ActivityDB
from .merge import (
    load_team_bundles,
    merge_bundles,
    render_merged_html,
    render_merged_markdown,
)
from .render_html import render_html
from .render_md import render_json_bundle, render_markdown
from .self_review import add_self_review_parser, cli_self_review
from .summarize import build_digest_for_llm, generate_ai_summary, load_known_projects
from .teamverse import (
    DEFAULT_BACKEND_URL,
    DEFAULT_CREDENTIALS_PATH,
    pull_teamverse_projects,
    push_teamverse_signals,
)


def parse_window(
    *,
    last: str | None,
    from_date: str | None,
    to_date: str | None,
    tz_name: str,
    now: datetime | None = None,
) -> tuple[datetime, datetime, str, str]:
    """Parse --last 7d or --from/--to into UTC (start_dt, end_dt, start_label, end_label)."""
    tz = ZoneInfo(tz_name)
    now_local = (now or datetime.now(UTC)).astimezone(tz)

    if from_date:
        start_local = datetime.strptime(from_date, "%Y-%m-%d").replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=tz
        )
        if to_date:
            end_local = datetime.strptime(to_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, microsecond=999999, tzinfo=tz
            )
        else:
            end_local = now_local
    else:
        spec = (last or "7d").strip().lower()
        m = re.fullmatch(r"(\d+)\s*([dhw])", spec)
        if not m:
            raise ValueError(f"Invalid --last window {spec!r}; use e.g. 7d, 24h, 2w")
        n, unit = int(m.group(1)), m.group(2)
        delta = (
            timedelta(days=n)
            if unit == "d"
            else timedelta(hours=n)
            if unit == "h"
            else timedelta(weeks=n)
        )
        end_local = now_local
        start_local = (now_local - delta).replace(hour=0, minute=0, second=0, microsecond=0)

    return (
        start_local.astimezone(UTC),
        end_local.astimezone(UTC),
        start_local.strftime("%Y-%m-%d"),
        end_local.strftime("%Y-%m-%d"),
    )


def _write_report_outputs(
    *,
    events,
    config: RollupConfig,
    start_label: str,
    end_label: str,
    out_dir: Path,
    mode: str,
    formats: list[str],
    statuses,
    dropped_counts=None,
    ai_summary=None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = (config.user_handle or config.user_name).lower().replace(" ", "-")
    stem = f"{slug}-{start_label}_to_{end_label}-{mode}"
    written: list[Path] = []

    if "html" in formats:
        p = out_dir / f"{stem}.html"
        p.write_text(
            render_html(
                events,
                config,
                start_label=start_label,
                end_label=end_label,
                mode=mode,
                statuses=statuses,
                dropped_counts=dropped_counts,
                ai_summary=ai_summary,
            ),
            encoding="utf-8",
        )
        written.append(p)

    if "md" in formats:
        p = out_dir / f"{stem}.md"
        p.write_text(
            render_markdown(
                events,
                config,
                start_label=start_label,
                end_label=end_label,
                mode=mode,
                statuses=statuses,
                dropped_counts=dropped_counts,
                ai_summary=ai_summary,
            ),
            encoding="utf-8",
        )
        written.append(p)

    if "json" in formats:
        p = out_dir / f"{stem}.json"
        p.write_text(
            render_json_bundle(
                events,
                config,
                start_label=start_label,
                end_label=end_label,
                mode=mode,
                statuses=statuses,
                dropped_counts=dropped_counts,
                ai_summary=ai_summary,
            ),
            encoding="utf-8",
        )
        written.append(p)

    return written


def _resolve_ai_summary(
    *,
    db: ActivityDB,
    events,
    config: RollupConfig,
    start_label: str,
    end_label: str,
    mode: str,
    backend: str,
    model: str | None,
    force: bool,
    known_projects,
):
    _, digest_hash = build_digest_for_llm(
        events,
        config,
        start_label=start_label,
        end_label=end_label,
        mode=mode,
        known_projects=known_projects,
    )
    cache_key = f"{mode}:{start_label}:{end_label}:{digest_hash}"
    if not force:
        cached = db.get_cached_ai_summary(cache_key)
        if cached:
            print(f"Using cached AI summary for {mode} ({cached.get('model')}, {len(cached.get('projects', []))} projects)")
            return cached
    print(f"Generating AI project summary for {mode} ({len(events)} events)...")
    summary = generate_ai_summary(
        events,
        config,
        start_label=start_label,
        end_label=end_label,
        mode=mode,
        backend=backend,
        model=model,
        known_projects=known_projects,
    )
    db.save_ai_summary(
        cache_key=cache_key,
        mode=mode,
        window_start=start_label,
        window_end=end_label,
        summary=summary,
    )
    print(f"AI summary complete for {mode}: {len(summary.get('projects', []))} projects ({summary.get('model')})")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="activity-rollup",
        description="Local-first personal and team-shareable activity rollup.",
    )
    parser.add_argument(
        "--config",
        default="config.local.yaml",
        help="Path to YAML config file (default: config.local.yaml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_window_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--last", default=None, help="Relative window (e.g. 7d, 14d, 2w, 48h)")
        p.add_argument("--from", dest="from_date", default=None, help="Start date YYYY-MM-DD")
        p.add_argument("--to", dest="to_date", default=None, help="End date YYYY-MM-DD")

    p_sync = sub.add_parser("sync", help="Collect events from configured sources into SQLite")
    _add_window_args(p_sync)
    p_sync.add_argument(
        "--sources",
        default=None,
        help="Comma-separated subset of sources (github,logpile,antigravity,gmail,calendar,granola,slack,signal,cos,agent_mail)",
    )

    def _add_ai_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ai", action="store_true", help="Run AI executive summary & project clustering layer")
        p.add_argument("--ai-backend", default="auto", choices=["auto", "agy", "claude", "anthropic"])
        p.add_argument("--ai-model", default=None, help="Override LLM model ID")
        p.add_argument("--force-ai", action="store_true", help="Bypass SQLite AI summary cache")
        p.add_argument("--projects-file", default=None, help="Optional YAML list of Teamverse projects to map onto")

    p_rep = sub.add_parser("report", help="Render private and/or team-shareable reports from SQLite")
    _add_window_args(p_rep)
    _add_ai_args(p_rep)
    p_rep.add_argument("--org", default=None, help="Comma-separated org filter (axiom,policyengine,both,personal)")
    p_rep.add_argument("--out-dir", default="reports", help="Output directory (default: reports)")
    p_rep.add_argument(
        "--formats",
        default="html,md,json",
        help="Comma-separated output formats (html,md,json)",
    )
    p_rep.add_argument(
        "--mode",
        choices=["private", "team", "both"],
        default="both",
        help="Generate private local report, team-shareable redacted report, or both",
    )

    p_run = sub.add_parser("run", help="Sync live sources and render reports in one command")
    _add_window_args(p_run)
    _add_ai_args(p_run)
    p_run.add_argument("--sources", default=None, help="Comma-separated subset of sources")
    p_run.add_argument("--org", default=None, help="Comma-separated org filter")
    p_run.add_argument("--out-dir", default="reports", help="Output directory (default: reports)")
    p_run.add_argument("--formats", default="html,md,json", help="Comma-separated formats")
    p_run.add_argument("--mode", choices=["private", "team", "both"], default="both")

    p_merge = sub.add_parser(
        "merge",
        help="Combine multiple teammates' redacted *-team.json bundles into one team rollup",
    )
    p_merge.add_argument("bundles", nargs="+", help="Paths to *-team.json bundles")
    p_merge.add_argument("--out-dir", default="reports", help="Output directory")
    p_merge.add_argument("--allow-private", action="store_true", help="Allow merging non-team bundles")

    p_tv = sub.add_parser("teamverse", help="Sync projects and redacted signals with Teamverse")
    tv_sub = p_tv.add_subparsers(dest="tv_command", required=True)

    p_tv_pull = tv_sub.add_parser("pull-projects", help="Fetch live Teamverse projects & milestones to YAML")
    p_tv_pull.add_argument("--out", default="data/teamverse-projects.yaml", help="Output YAML path")
    p_tv_pull.add_argument("--backend-url", default=DEFAULT_BACKEND_URL)
    p_tv_pull.add_argument("--credentials", default=DEFAULT_CREDENTIALS_PATH)

    p_tv_push = tv_sub.add_parser("push-signals", help="Push redacted team signals to Teamverse /api/signals")
    p_tv_push.add_argument("bundle", help="Path to a redacted *-team.json bundle")
    p_tv_push.add_argument("--projects-file", default="data/teamverse-projects.yaml")
    p_tv_push.add_argument("--visibility", choices=["team", "private"], default="team")
    p_tv_push.add_argument("--backend-url", default=DEFAULT_BACKEND_URL)
    p_tv_push.add_argument("--credentials", default=DEFAULT_CREDENTIALS_PATH)
    p_tv_push.add_argument(
        "--yes",
        action="store_true",
        help="Actually POST signals to Teamverse (without --yes, runs as a safe dry-run)",
    )

    add_self_review_parser(sub)

    args = parser.parse_args(argv)

    if args.command == "self-review":
        # GitHub-only and config-free: never reads config.local.yaml.
        return cli_self_review(args)

    if args.command == "merge":
        bundles = load_team_bundles(
            [Path(b) for b in args.bundles], allow_private=args.allow_private
        )
        merged = merge_bundles(bundles)
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        w = merged["window"]
        stem = f"team-merged-{w['start']}_to_{w['end']}"
        p_html = out_dir / f"{stem}.html"
        p_md = out_dir / f"{stem}.md"
        p_json = out_dir / f"{stem}.json"
        p_html.write_text(render_merged_html(merged), encoding="utf-8")
        p_md.write_text(render_merged_markdown(merged), encoding="utf-8")
        p_json.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Merged {len(bundles)} bundles ({', '.join(merged['contributors'])})")
        for p in (p_html, p_md, p_json):
            print(f"Wrote {p.resolve()}")
        return 0

    if args.command == "teamverse":
        if args.tv_command == "pull-projects":
            cat = pull_teamverse_projects(
                backend_url=args.backend_url,
                creds_path=args.credentials,
                out_path=args.out,
            )
            print(
                f"Pulled {len(cat['projects'])} Teamverse projects across "
                f"{len(cat['organizations'])} org(s) -> {Path(args.out).resolve()}"
            )
            return 0
        if args.tv_command == "push-signals":
            res = push_teamverse_signals(
                args.bundle,
                projects_catalog_path=args.projects_file,
                backend_url=args.backend_url,
                creds_path=args.credentials,
                visibility=args.visibility,
                dry_run=not args.yes,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

    config = load_config(args.config)
    start_dt, end_dt, start_label, end_label = parse_window(
        last=args.last,
        from_date=args.from_date,
        to_date=args.to_date,
        tz_name=config.timezone,
    )

    statuses = []
    if args.command in ("sync", "run"):
        only = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
        events, statuses = collect_all(config, start_dt, end_dt, only_sources=only)
        with ActivityDB(config.db_path) as db:
            db.upsert_events(events)
            db.record_sync_run(
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                statuses,
            )
        print(f"Synced {len(events)} normalized events ({start_label} to {end_label}):")
        for s in statuses:
            flag = "OK" if s.ok else "ERR"
            detail = s.note if s.ok else s.error
            print(f"  [{flag:3}] {s.source:<12} {s.events_collected:>5} events  ({s.duration_ms}ms)  {detail}")

    if args.command in ("report", "run"):
        orgs = [o.strip() for o in args.org.split(",") if o.strip()] if args.org else None
        formats = [f.strip() for f in args.formats.split(",") if f.strip()]
        out_dir = Path(args.out_dir)

        known_projects = load_known_projects(args.projects_file)
        with ActivityDB(config.db_path) as db:
            stored = db.query_events(
                start_ts=start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_ts=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                orgs=orgs,
            )
            if not statuses:
                statuses = db.latest_sync_statuses()

            # Re-apply current config classification/redaction rules on report generation
            classifier = EventClassifier(config)
            stored = [classifier.classify(e) for e in stored]

            written: list[Path] = []
            if args.mode in ("private", "both"):
                priv_ai = (
                    _resolve_ai_summary(
                        db=db,
                        events=stored,
                        config=config,
                        start_label=start_label,
                        end_label=end_label,
                        mode="private",
                        backend=args.ai_backend,
                        model=args.ai_model,
                        force=args.force_ai,
                        known_projects=known_projects,
                    )
                    if args.ai
                    else None
                )
                written.extend(
                    _write_report_outputs(
                        events=stored,
                        config=config,
                        start_label=start_label,
                        end_label=end_label,
                        out_dir=out_dir,
                        mode="private",
                        formats=formats,
                        statuses=statuses,
                        ai_summary=priv_ai,
                    )
                )
            if args.mode in ("team", "both"):
                safe_events, dropped = sanitize_for_team_share(stored, config, orgs=orgs)
                team_ai = (
                    _resolve_ai_summary(
                        db=db,
                        events=safe_events,
                        config=config,
                        start_label=start_label,
                        end_label=end_label,
                        mode="team",
                        backend=args.ai_backend,
                        model=args.ai_model,
                        force=args.force_ai,
                        known_projects=known_projects,
                    )
                    if args.ai
                    else None
                )
                written.extend(
                    _write_report_outputs(
                        events=safe_events,
                        config=config,
                        start_label=start_label,
                        end_label=end_label,
                        out_dir=out_dir,
                        mode="team",
                        formats=formats,
                        statuses=statuses,
                        dropped_counts=dropped,
                        ai_summary=team_ai,
                    )
                )
                print(
                    f"Team-shareable export: {len(safe_events)} safe events "
                    f"({sum(dropped.values())} private/redacted withheld)"
                )

        for p in written:
            print(f"Wrote {p.resolve()}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
