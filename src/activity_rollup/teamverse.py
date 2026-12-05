"""Teamverse (PolicyEngine/CRM) bridge: pull live projects & push redacted signals.

Reads saved session credentials from ~/.policyengine-crm/credentials.json
(created via `crm auth login`). Matches Teamverse's live backend contract on
origin/main:
  - GET  /api/organizations
  - GET  /api/projects   (with x-organization-id header)
  - POST /api/signals    ({ signals: [...] }, max 100/request, idempotent on source_key)

Fail-closed guarantees:
  - push_signals refuses non-team bundles (mode != "team")
  - push_signals runs a final SECRET_PATTERNS scan before sending
  - dry_run=True by default; nothing is posted unless dry_run=False is passed explicitly
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from .classify import SECRET_PATTERNS

DEFAULT_CREDENTIALS_PATH = "~/.policyengine-crm/credentials.json"
DEFAULT_BACKEND_URL = "https://policyengine-crm-backend.fly.dev"

# Exact enums from PolicyEngine/CRM packages/backend/src/modules/signals/signals.types.ts
TEAMVERSE_KINDS = frozenset(
    {
        "meeting",
        "commitment",
        "email",
        "message",
        "calendar_event",
        "doc_change",
        "pull_request",
        "issue",
        "note",
    }
)
TEAMVERSE_SOURCES = frozenset(
    {"gmail", "calendar", "granola", "slack", "notion", "drive", "github", "manual"}
)

# Known Teamverse org slugs -> local canonical org id
SLUG_TO_LOCAL_ORG = {
    "policyengine": "policyengine",
    "axiom": "axiom",
    "theaxiomfoundation": "axiom",
}


def load_teamverse_credentials(creds_path: str = DEFAULT_CREDENTIALS_PATH) -> dict[str, Any]:
    p = Path(os.path.expanduser(creds_path))
    if not p.exists():
        raise RuntimeError(
            f"Teamverse credentials not found at {p}. Run `crm auth login` first."
        )
    data = json.loads(p.read_text(encoding="utf-8"))
    if not data.get("accessToken"):
        raise RuntimeError(f"Invalid Teamverse credentials in {p} (missing accessToken).")
    return data


def _api_request(
    backend_url: str,
    endpoint: str,
    token: str,
    *,
    org_id: str | None = None,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> Any:
    url = backend_url.rstrip("/") + endpoint
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if org_id:
        headers["x-organization-id"] = org_id
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Teamverse API {method} {endpoint} failed ({exc.code}): {err_body}") from exc


def pull_teamverse_projects(
    *,
    backend_url: str = DEFAULT_BACKEND_URL,
    creds_path: str = DEFAULT_CREDENTIALS_PATH,
    out_path: str | Path = "data/teamverse-projects.yaml",
) -> dict[str, Any]:
    """Fetch active organizations and projects/milestones from Teamverse into YAML."""
    creds = load_teamverse_credentials(creds_path)
    token = str(creds["accessToken"])

    orgs_resp = _api_request(backend_url, "/api/organizations", token)
    raw_orgs = orgs_resp.get("data", orgs_resp) if isinstance(orgs_resp, dict) else orgs_resp
    if not isinstance(raw_orgs, list):
        raw_orgs = []

    catalog: dict[str, Any] = {"organizations": {}, "projects": []}
    for org in raw_orgs:
        oid = str(org.get("id") or "")
        slug = str(org.get("slug") or org.get("name") or "").lower().replace(" ", "")
        local_org = SLUG_TO_LOCAL_ORG.get(slug, slug or "other")
        if not oid:
            continue
        catalog["organizations"][local_org] = {
            "id": oid,
            "name": org.get("name", local_org),
            "slug": org.get("slug", slug),
        }

        proj_resp = _api_request(backend_url, "/api/projects", token, org_id=oid)
        rows = proj_resp.get("data", proj_resp) if isinstance(proj_resp, dict) else proj_resp
        if not isinstance(rows, list):
            continue

        top_level = [r for r in rows if not r.get("parent_project_id") and not r.get("deleted_at")]
        milestones_by_parent: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            pid = r.get("parent_project_id")
            if pid and not r.get("deleted_at"):
                milestones_by_parent.setdefault(str(pid), []).append(
                    {
                        "id": r.get("id"),
                        "name": r.get("name", ""),
                        "status": r.get("status", ""),
                        "end_date": r.get("end_date"),
                    }
                )

        for p in top_level:
            pid = str(p.get("id") or "")
            catalog["projects"].append(
                {
                    "id": pid,
                    "organization_id": oid,
                    "org": local_org,
                    "name": p.get("name", ""),
                    "status": p.get("status", ""),
                    "summary": p.get("description") or p.get("summary") or "",
                    "end_date": p.get("end_date"),
                    "milestones": milestones_by_parent.get(pid, []),
                }
            )

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(yaml.safe_dump(catalog, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return catalog


def _map_source(raw: str) -> str:
    r = raw.lower().strip()
    if r in TEAMVERSE_SOURCES:
        return r
    if r == "meeting":
        return "calendar"
    if r == "email":
        return "gmail"
    return "manual"


def _map_kind(raw_source: str, fact: str) -> str:
    r = raw_source.lower().strip()
    if r in ("meeting", "granola"):
        return "meeting"
    if r == "calendar":
        return "calendar_event"
    if r in ("gmail", "email"):
        return "email"
    if r == "slack":
        return "message"
    if r == "github":
        return "issue" if "issue" in fact.lower() else "pull_request"
    return "note"


def build_signal_payloads(
    bundle: dict[str, Any],
    *,
    projects_catalog: dict[str, Any] | None = None,
    visibility: str = "team",
) -> dict[str, list[dict[str, Any]]]:
    """Build validated Teamverse POST /api/signals payloads grouped by local org.

    Refuses non-team bundles and drops any signal matching SECRET_PATTERNS.
    """
    if bundle.get("mode") != "team":
        raise ValueError(
            f"Refusing to build Teamverse signals from non-team bundle (mode={bundle.get('mode')!r}). "
            "Export with --mode team first."
        )
    if visibility not in ("private", "team"):
        raise ValueError(f"Invalid Teamverse visibility: {visibility!r}")

    proj_name_to_id: dict[tuple[str, str], str] = {}
    if projects_catalog:
        for p in projects_catalog.get("projects") or []:
            key = (str(p.get("org", "")).lower(), str(p.get("name", "")).strip().lower())
            if p.get("id"):
                proj_name_to_id[key] = str(p["id"])

    by_org: dict[str, list[dict[str, Any]]] = {}
    window_start = str((bundle.get("window") or {}).get("start") or "")

    for sig in bundle.get("teamverse_signals") or []:
        org = str(sig.get("org") or "policyengine").lower()
        target_org = "policyengine" if org == "both" else org
        if target_org not in ("axiom", "policyengine"):
            continue

        fact = str(sig.get("fact") or "").strip()
        project_name = str(sig.get("project") or "").strip()
        url = str(sig.get("url") or "").strip() or None
        if not fact:
            continue

        # Fail-closed final secret check
        blob = f"{project_name}\n{fact}\n{url or ''}"
        if any(pat.search(blob) for _, pat in SECRET_PATTERNS):
            continue

        date_str = str(sig.get("date") or window_start or "2026-01-01")
        occurred_at = f"{date_str}T12:00:00Z" if len(date_str) == 10 else date_str
        src = _map_source(str(sig.get("source") or "manual"))
        kind = _map_kind(str(sig.get("source") or "manual"), fact)
        digest = hashlib.sha256(f"{target_org}:{project_name}:{date_str}:{fact}".encode()).hexdigest()[:16]
        source_key = f"activity-rollup:{sig.get('event_id') or digest}"[:300]

        title = f"{project_name}: {fact}" if project_name else fact
        item: dict[str, Any] = {
            "kind": kind,
            "source": src,
            "source_key": source_key,
            "occurred_at": occurred_at,
            "title": title[:200],
            "detail": fact[:600],
            "visibility": visibility,
            "facts": {"project_label": project_name, "origin": "activity-rollup"},
        }
        if url and url.startswith(("http://", "https://")):
            item["url"] = url[:1000]

        matched_pid = proj_name_to_id.get((target_org, project_name.lower()))
        if matched_pid:
            item["project_id"] = matched_pid

        by_org.setdefault(target_org, []).append(item)

    return by_org


def push_teamverse_signals(
    bundle_path: str | Path,
    *,
    projects_catalog_path: str | Path | None = None,
    backend_url: str = DEFAULT_BACKEND_URL,
    creds_path: str = DEFAULT_CREDENTIALS_PATH,
    visibility: str = "team",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Validate and optionally push redacted signals to Teamverse `/api/signals`."""
    bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    catalog = None
    if projects_catalog_path and Path(projects_catalog_path).exists():
        catalog = yaml.safe_load(Path(projects_catalog_path).read_text(encoding="utf-8")) or {}

    payloads_by_org = build_signal_payloads(
        bundle, projects_catalog=catalog, visibility=visibility
    )
    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "by_org": {org: len(items) for org, items in payloads_by_org.items()},
        "preview": {org: items[:3] for org, items in payloads_by_org.items()},
        "pushed": {},
    }
    if dry_run:
        return summary

    creds = load_teamverse_credentials(creds_path)
    token = str(creds["accessToken"])
    org_ids = {
        k: v["id"]
        for k, v in ((catalog or {}).get("organizations") or {}).items()
        if isinstance(v, dict) and v.get("id")
    }
    # Default known IDs if catalog wasn't pulled first
    org_ids.setdefault("policyengine", "org_policyengine")
    org_ids.setdefault("axiom", "org_1777069673558_976z4o")

    for local_org, signals in payloads_by_org.items():
        oid = org_ids.get(local_org)
        if not oid or not signals:
            continue
        pushed_total = 0
        for i in range(0, len(signals), 100):
            batch = signals[i : i + 100]
            _api_request(
                backend_url,
                "/api/signals",
                token,
                org_id=oid,
                method="POST",
                payload={"signals": batch},
            )
            pushed_total += len(batch)
        summary["pushed"][local_org] = pushed_total

    return summary
