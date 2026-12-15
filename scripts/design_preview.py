#!/usr/bin/env python3
"""Serve the real dashboard on localhost against fixture state, for design work.

    venv/bin/python scripts/design_preview.py                # generated fixtures
    venv/bin/python scripts/design_preview.py --state ./snap  # a copied state directory
    venv/bin/python scripts/design_preview.py --live-copy DIR # a copy of a host: DIR/config.yaml, planetexpress.db, state/

`--live-copy` (5.1) answers the pages from Core's own READ handlers over a further copy of that database, so design work
runs on real decisions, missions and memory. Every other method (anything that would change something) gets the
preview's stub; nothing reaches the copy but reads, and the copy given is itself copied first.

Why this exists: checking a layout change against the live host means either deploying it or
reading a screenshot someone else took. This runs the actual templates, the actual stylesheet
and the actual `dashboard_data` summarisers, with core's RPC replaced by a stub and the live
network pollers replaced by fixtures. What you see is what the release will render.

It is a development tool and it is built to be unusable as anything else:

  * binds 127.0.0.1 only;
  * mints a random passphrase and TOTP secret at startup and prints them, so there is no
    credential in this file and no shared secret between two runs;
  * never writes to the state directory it reads, and defaults to a temporary one;
  * serves static files with `no-store`, because a design loop that screenshots the previous
    stylesheet is worse than no design loop.

The fixtures are deliberately shaped like the awkward cases rather than the happy path: a
stack with a service down, a mount past its threshold, a merged LAN twin, a file-provider
router, a cert close to expiry. A layout that only holds together on good news is not done.
"""

import argparse
import base64
import json
import os
import pathlib
import secrets
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _live_copy_arg(argv) -> Path | None:
    """--live-copy must be known before config is imported: config reads CASA_CONFIG at import."""
    for i, arg in enumerate(argv):
        if arg == "--live-copy" and i + 1 < len(argv):
            return Path(argv[i + 1]).resolve()
        if arg.startswith("--live-copy="):
            return Path(arg.split("=", 1)[1]).resolve()
    return None


_LIVE_SOURCE = _live_copy_arg(sys.argv[1:])
_LIVE_WORK = None
if _LIVE_SOURCE is not None:
    if not (_LIVE_SOURCE / "config.yaml").is_file() or not (_LIVE_SOURCE / "planetexpress.db").is_file():
        sys.exit(f"--live-copy: {_LIVE_SOURCE} needs config.yaml and planetexpress.db (and state/)")
    # Copied again, so even the read handlers' own housekeeping (a migration on open) never touches what was given.
    _LIVE_WORK = Path(tempfile.mkdtemp(prefix="pe-design-live-"))
    shutil.copy2(_LIVE_SOURCE / "config.yaml", _LIVE_WORK / "config.yaml")
    shutil.copy2(_LIVE_SOURCE / "planetexpress.db", _LIVE_WORK / "planetexpress.db")
    os.environ["CASA_CONFIG"] = str(_LIVE_WORK / "config.yaml")
    os.environ["CASA_DATA_DIR"] = str(_LIVE_WORK)
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

from planet_express.application import web_auth
from planet_express.core import config

OPERATOR = "design"


def _iso(when):
    return when.astimezone(timezone.utc).isoformat()


def _systemd_local(when):
    return when.strftime("%a %Y-%m-%d %H:%M:%S %Z") or when.strftime("%a %Y-%m-%d %H:%M:%S WEST")


# Three different vocabularies describe the same container, and a fixture that mixes them up
# produces a dashboard that disagrees with itself rather than one that looks broken. All three
# come straight from leela.py:
#
#   containers[].status        the raw `docker ps` string. _container_state() buckets on
#                              .startswith("Up"), so "running (healthy)" reads as DOWN.
#   stack_completeness[]
#     .services[].state        "running(healthy)" / "running(unhealthy)" / "exited(1)" /
#                              "absent" -- no space, and _service_component_level() buckets on
#                              .startswith("running"), so "Up 2 days" reads as PAUSED.
#     .services[].status       "healthy" | "unknown" | "failing". Not the docker string.
#   stack_completeness[].status  "complete" | "incomplete" | "unknown".
CONTAINER_STATUS = {
    "ok": "Up 2 days (healthy)",
    "degraded": "Up 12 minutes (unhealthy)",
    "down": "Exited (1) 4 minutes ago",
}
CONTAINER_ISSUE = {
    "degraded": "healthcheck failing",
    "down": "crash-looping (8 restarts since the last scan), not running (Exited (1) 4 minutes ago)",
}
SERVICE_STATE = {
    "ok": {"status": "healthy", "state": "running(healthy)"},
    "degraded": {"status": "failing", "state": "running(unhealthy)"},
    "down": {"status": "failing", "state": "exited(1)"},
}


# Images a shipped widget names, so the stack drawer shows its ◉ hint on real rows.
FIXTURE_IMAGES = {"sonarr": "lscr.io/linuxserver/sonarr:latest",
                  "adguard": "adguard/adguardhome:latest"}
FIXTURE_STACKS = {
    "media": ["plex", "sonarr", "radarr", "bazarr", "prowlarr", "tautulli"],
    "services": ["web", "db", "cache", "worker"],
    "network": ["traefik", "adguard", "gluetun"],
    "subwave": ["api", "stream", "web"],
    "immich": ["server", "machine-learning", "postgres"],
    "vikunja": ["api", "frontend"],
    "linktool": ["app"],
}


def write_fixtures(state: Path) -> None:
    """A snapshot with something wrong in every panel that can be wrong."""
    now = datetime.now(timezone.utc)
    stacks = FIXTURE_STACKS
    containers, completeness = [], []
    for stack, services in stacks.items():
        members = {}
        for index, service in enumerate(services):
            # One real fault and one degraded service, so no panel renders all-green.
            if stack == "media" and service == "bazarr":
                kind = "down"
            elif stack == "services" and service == "worker":
                kind = "degraded"
            else:
                kind = "ok"
            # A row exactly as Leela writes it: state_models.ContainerRow is strict (docs/designs/v4.4-scan-records.md).
            containers.append({
                "name": f"CASA_{stack.upper()}_{service.upper()}",
                "image": FIXTURE_IMAGES.get(service, f"example/{service}:latest"),
                "status": CONTAINER_STATUS[kind],
                **({"crash_looping": True} if kind == "down" else {}),
                **({"issue": CONTAINER_ISSUE[kind]} if kind in CONTAINER_ISSUE else {}),
            })
            members[service] = {**SERVICE_STATE[kind],
                                "container": f"CASA_{stack.upper()}_{service.upper()}"}
        stack_status = "incomplete" if any(
            m["status"] == "failing" for m in members.values()) else "complete"
        completeness.append({"stack": stack, "status": stack_status, "services": members})

    (state / "latest_monitor.json").write_text(json.dumps({
        "timestamp": _iso(now - timedelta(minutes=4)),
        "mode": "full",
        "containers": containers,
        "stack_completeness": completeness,
        "disk": [
            {"mount": "/", "source": "/dev/nvme0n1p2", "used_pct": 74},
            {"mount": "/immichPhotos", "source": "nfs:/immich", "used_pct": 91},
            {"mount": "/casamedia", "source": "/dev/sda1", "used_pct": 56},
            {"mount": "/erugo", "source": "/dev/sdb1", "used_pct": 47},
            {"mount": "/casa_scratch", "source": "tmpfs", "used_pct": 1},
        ],
        "backups": {
            "weekly": {
                "result": "success", "exit_code": "0",
                "last_run": _systemd_local(now - timedelta(days=5, hours=8)),
                "next_run": _systemd_local(now + timedelta(days=1, hours=15)),
                "cadence_hours": 168,
            },
        },
        "certs": [
            {"domain": "*.casalan.com", "resolver": "casalan-internal",
             "issuer": "casalan Internal CA", "sans": ["*.casalan.com", "casalan.com"],
             "expires": "Mar 21 12:00:00 2028 GMT", "days_left": 542,
             "tier": "valid", "life_pct": 100},
            {"domain": "*.casaalmida.com", "resolver": "cloudflare-origin",
             "issuer": "Cloudflare, Inc.", "sans": ["*.casaalmida.com", "casaalmida.com"],
             "expires": "Jan 8 12:00:00 2040 GMT", "days_left": 4849,
             "tier": "valid", "life_pct": 100},
            {"domain": "vpn.casalan.com", "resolver": "vpn-leaf",
             "issuer": "casalan Internal CA", "sans": ["vpn.casalan.com"],
             "expires": "Oct 1 12:00:00 2026 GMT", "days_left": 5,
             "tier": "expiring", "life_pct": 1},
        ],
        "system": {
            "uptime": "20:11:04 up 15 days, 14:58,  2 users,  load average: 4.50, 4.28, 4.17",
            "memory_summary": "Mem:           15Gi       9.4Gi       556Mi       662Mi       5.5Gi       5.1Gi",
            "recent_errors": [],
        },
    }, indent=2))

    (state / "latest_findings.json").write_text(json.dumps({
        "analyzed_at": _iso(now - timedelta(minutes=3)),
        "has_critical": False, "has_high": True,
        "findings": [
            {"id": "f1", "severity": "HIGH", "resource": "media/bazarr",
             "description": "bazarr has exited 4 times in the last hour and is not staying up."},
            {"id": "f2", "severity": "MEDIUM", "resource": "/immichPhotos",
             "description": "The immich photo mount is 91% full."},
            {"id": "f3", "severity": "LOW", "resource": "services/worker",
             "description": "worker is running but its healthcheck has not passed since restart."},
        ],
    }, indent=2))

    (state / "run_status.json").write_text(json.dumps({
        "state": "idle", "pending_plan_id": None, "pending_msg_id": None,
        "updated_at": _iso(now - timedelta(minutes=4)),
    }, indent=2))

    entries = []
    for day, (stack, services) in enumerate([
        ("services", ["postgres", "wiki-go", "bentopdf", "beszel-agent", "mealie2", "planka",
                      "web", "lubelogger"]),
        ("subwave", ["api", "stream", "web", "redis", "worker"]),
        ("vikunja", ["api", "frontend"]),
        ("tgbot", ["renderd", "superfeed"]),
        ("airwave", ["mcb"]),
        ("transmute", ["app"]),
    ]):
        start = now - timedelta(days=day + 2, hours=13)
        for index, service in enumerate(services):
            entries.append({
                "ts": _iso(start + timedelta(minutes=index * 2)),
                "stack": stack, "service": service,
                "old_id": "sha256:old", "new_id": "sha256:new",
                # One alert in the history, so a red bar has somewhere to appear.
                "status": "failed" if (stack == "subwave" and service == "worker") else "updated",
            })
    (state / "update_history.json").write_text(
        json.dumps({"schema_version": 1, "entries": entries}, indent=2))


ROUTER_ZONES = {
    "casalan.com": [
        ("actual", "docker"), ("adguard", "docker"), ("adguard-secondary", "file"),
        ("adventurelog", "docker"), ("airwave", "docker"), ("audiomuse", "docker"),
        ("bazarr", "docker"), ("beszel", "docker"), ("dockge", "docker"),
        ("dozzle", "docker"), ("homepage", "docker"), ("immich", "docker"),
        ("jellyfin", "file"), ("lidarr", "docker"), ("linktool", "docker"),
        ("mealie", "docker"), ("opnsense", "file"), ("planetexpress", "file"),
        ("plex", "file"), ("prowlarr", "docker"), ("qbit", "file"),
        ("radarr", "docker"), ("sonarr", "docker"), ("tautulli", "docker"),
        ("traefik", "docker"), ("transmute", "docker"), ("unraid", "file"),
        ("vikunja", "docker"), ("wiki", "docker"),
    ],
    # subwave-api and subwave-stream are deliberately absent: on the live host they exist
    # only as path routes (`/api`, `/stream.mp3`) and so have no launch link. They are added
    # below, so the UI is exercised against services that legitimately have no button.
    "casaalmida.com": [
        ("erugo", "docker"), ("navidrome", "docker"), ("overseerr", "docker"),
        ("subwave-web", "docker"),
    ],
    "chrisalmida.com": [("blog", "docker"), ("sovereign", "docker")],
}
LAN_TWINS = [("casalan.com", "navidrome"), ("casalan.com", "subwave-web")]
DOWN_ROUTERS = {"bazarr@docker"}


def fixture_routers():
    real = _real("PE_PREVIEW_ROUTERS")
    if real is not None:
        return {"available": True, "routers": [
            {"name": r.get("name", "?"), "rule": r.get("rule", ""),
             "service": r.get("service", "?"), "status": r.get("status", "?"),
             "entry_points": r.get("entryPoints") or []}
            for r in real if isinstance(r, dict)]}
    routers = []
    for zone, entries in ROUTER_ZONES.items():
        for name, provider in entries:
            full = f"{name}@{provider}"
            # Half the docker services are reachable on both domains from one router, which
            # is how the live host actually does LAN/public for most things -- 15 of its 70.
            rule = (f"Host(`{name}.{zone}`) || Host(`{name}.casaalmida.com`)"
                    if provider == "docker" and zone == "casalan.com" and name[0] < "m"
                    else f"Host(`{name}.{zone}`)")
            routers.append({
                "name": full, "service": name,
                "rule": rule,
                "status": "disabled" if full in DOWN_ROUTERS else "enabled",
                "entry_points": ["websecure"],
            })
    for zone, name in LAN_TWINS:
        routers.append({"name": f"{name}-lan@docker", "service": name,
                        "rule": f"Host(`{name}.{zone}`)", "status": "enabled",
                        "entry_points": ["websecure"]})
    for name, path in (("subwave-api", "/api"), ("subwave-stream", "/stream.mp3")):
        routers.append({"name": f"{name}@docker", "service": name,
                        "rule": f"Host(`radio.casaalmida.com`) && PathPrefix(`{path}`)",
                        "status": "enabled", "entry_points": ["websecure"]})
    for name in ("api", "dashboard", "web-to-mobsec"):
        routers.append({"name": f"{name}@internal", "service": name,
                        "rule": f"PathPrefix(`/{name}`)", "status": "enabled",
                        "entry_points": ["traefik"]})
    return {"available": True, "routers": routers}


FIXTURE_CONFIG = """# Migrated from hardcoded config.py values on this host, 2026-07-15.
stacks_root: /home/casaroot/stacks
forbidden_stacks:
  - clawbot
  - ai
  - pinepods
paused_containers:
  - CASA_ADGUARD
mounts:
  casamedia.mount: /casamedia
  casa_scratch.mount: /casa_scratch
  immichPhotos.automount: /immichPhotos
exclude_services:
  - stack: services
    service: backend
sudo_allowlist:
  units:
    - unit: casa-stacks.service
      actions: [start, stop, restart]
  globs:
    - glob: "*.mount"
      actions: [start, stop]

# Daily borg backup is disabled on purpose (2026-09-17); only weekly runs.
backup_jobs: [weekly]
"""


def _real(name: str):
    """A real read captured from the live host, when one is pointed at.

    PE_PREVIEW_ROUTERS is /api/http/routers as Traefik answered it; PE_PREVIEW_OWNERS is
    core's containers.routers. Together with --state they make this the real dashboard on
    real data, which is the only way to check the launch links and the drawer against the
    routes that actually exist -- the fixtures below are shaped like the awkward cases, not
    like this host.
    """
    path = os.environ.get(name)
    if not path:
        return None
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError) as e:
        print(f"  {name}: {e}")
        return None


def fixture_owners() -> dict:
    """core's containers.routers, for the fixtures: a docker router that shares a name with a
    stack service belongs to that service's container. Enough for the drawer and pills to
    show real links; the rest of the fixture routers stay unjoined, as some do live."""
    real = _real("PE_PREVIEW_OWNERS")
    if real is not None:
        return real
    containers = {service: f"CASA_{stack.upper()}_{service.upper()}"
                  for stack, services in FIXTURE_STACKS.items() for service in services}
    routers, services = {}, {}
    for router in fixture_routers()["routers"]:
        short, _, provider = router["name"].partition("@")
        base = short.removesuffix("-lan")
        if provider == "docker" and base in containers:
            routers[short] = containers[base]
            services[router["service"]] = containers[base]
    return {"routers": routers, "services": services}


def _ago(seconds):
    return datetime.fromtimestamp(time.time() - seconds, timezone.utc).isoformat(timespec="seconds")


# One container per widget state, so each can be looked at: ok with rows, ok with a line,
# needs a key, and an error with stale values. Everything else has no widget. Ages are in
# seconds and become timestamps when asked, so a preview left open stays true to the design.
FIXTURE_WIDGETS = {
    ("media", "sonarr"): {
        "state": "ok", "widget": "sonarr", "via": "/api/v3/queue?pageSize=3", "fetched_at": 18,
        "stats": [{"k": "QUEUE", "v": 3}, {"k": "WANTED", "v": 12, "level": "warn"},
                  {"k": "HEALTH", "v": "ok", "level": "ok"}],
        "rows": [{"title": "Severance · S02E08", "pct": 84}, {"title": "The Bear · S04E02", "pct": 41},
                 {"title": "Andor · S02E11 <b>not markup</b>", "pct": 7}],
        "rows_label": "DOWNLOADING", "line": None},
    ("network", "adguard"): {
        "state": "ok", "widget": "adguard", "via": "/control/stats", "fetched_at": 4,
        "stats": [{"k": "QUERIES", "v": "35,591"}, {"k": "BLOCKED", "v": "22.4%"}, {"k": "AVG", "v": "41ms"}],
        "rows": [], "rows_label": "", "line": "most blocked: ads.example.com"},
    ("media", "radarr"): {"state": "needs_key", "widget": "radarr", "via": "/api/v3/queue",
                          "env": ["RADARR_API_KEY"]},
    ("media", "prowlarr"): {
        "state": "error", "widget": "prowlarr", "via": "/api/v1/indexerstatus", "error": "answered 401",
        "status": 401, "stale_at": 240,
        "stale": {"stats": [{"k": "FAILING", "v": 1, "level": "warn"}, {"k": "HEALTH", "v": "1", "level": "warn"}],
                  "rows": [{"title": "Indexers unavailable due to failures: 1337x", "meta": "warning"}],
                  "rows_label": "HEALTH", "line": None}},
}


class FixtureWidgets:
    """Stands in for the WidgetFetcher: answers from FIXTURE_WIDGETS, never the network."""

    def __init__(self, **_kwargs):
        pass

    def now(self):
        return time.monotonic()

    def cached(self, key):
        answer = dict(FIXTURE_WIDGETS.get(tuple(key), {"state": "none"}))
        for field in ("fetched_at", "stale_at"):
            if field in answer:
                answer[field] = _ago(answer[field])
        return answer

    def fetch(self, target, key, asked=None):
        return self.cached(key)


def fixture_container(params):
    """core's query.container, enough for the detail view to render its verdict and vitals."""
    service = params.get("service", "?")
    down = service == "bazarr"
    return {
        "target": {"stack": params.get("stack"), "service": service,
                   "container": f"CASA_{str(params.get('stack', '')).upper()}_{service.upper()}"},
        "paused": False,
        "vitals": {"ok": not down, "stats": {"cpu_percent": 1.8, "memory_percent": 3.4,
                                              "memory_used_bytes": 286 * 1048576}},
        "facts": {"ok": True, "facts": {
            "state": "restarting" if down else "running", "started_at": _ago(6 * 86400),
            "health": "unhealthy" if down else "healthy", "failing_streak": 0,
            "restart_count": 7 if down else 0,
            "restart_policy": {"name": "unless-stopped", "max_retries": 0},
            "ports": [], "image_id": FIXTURE_IMAGES.get(service, f"example/{service}:latest")}},
        "actions": {"docker.restart_service": {"abortable": False, "rollbackable": False,
                                                "resumable": False}},
    }


class OfflineRpc:
    """Core is not running. Every method the dashboard calls answers empty but well-formed,
    so an unavailable panel is the panel's own empty state and never a traceback."""

    EMPTY: ClassVar[dict] = {
        "canary.candidates": [],
        "containers.routers": {"routers": {}, "services": {}},
        "config.enforced": {"paused_containers": ["CASA_ADGUARD"], "backup_jobs": ["weekly"], "links": []},
        "proposal.list_pending": [],
        "incident.list": [],
        "record.list": {"rows": [], "total": 0, "limit": 50, "offset": 0,
                        "counts": {"outcome": {}, "nature": {}, "origin": {}}},
        "auth.status": {"locked": False, "remaining_attempts": 3, "locked_until": None,
                        "accepted": True, "epoch": 0, "sent": True},
    }

    def __call__(self, method, params):
        if method == "scan.start":
            # There is no pipeline behind a preview, and pretending one started would show
            # a SCANNING button that never finishes. The refusal path is the one with UI
            # worth looking at anyway.
            # PE_PREVIEW_SCAN_BUSY lets the preview rehearse a specific refusal, including
            # the cross-client race: someone else's scan owns the slot.
            return {"ok": True, "result": {
                "status": "busy",
                "reason": os.environ.get("PE_PREVIEW_SCAN_BUSY",
                                         "core is not running (design preview)")}}
        if method == "config.get":
            return {"ok": True, "result": {
                "text": FIXTURE_CONFIG,
                "path": "/home/casaroot/apps/planetexpress/config.yaml",
                "sha256": "b88ab75c84a3", "loaded_sha256": "b88ab75c84a3",
                "editable_fields": ["backup_jobs", "exclude_services", "paused_containers"],
                "sensitive_fields": ["forbidden_stacks", "sudo_allowlist", "autostop"],
                "sensitive_edits_enabled": False,
            }}
        if method.startswith("auth."):
            return {"ok": True, "result": self.EMPTY["auth.status"]}
        if method == "containers.routers":
            return {"ok": True, "result": fixture_owners()}
        if method == "query.container":
            return {"ok": True, "result": fixture_container(params)}
        if method == "action.request":
            # Stack control (T47). Honours the `elevated` flag the dashboard sends, so the
            # preview rehearses the whole loop: DOWN is refused, the passphrase prompt opens,
            # and the retry goes through. Refusing unconditionally would only ever show half
            # of it, which is the half that needs no design.
            if params.get("action") == "compose.down_stack" and not params.get("elevated"):
                return {"ok": True, "result": {
                    "outcome": "elevation_required", "approval_id": None, "execution_id": None,
                    "message": "compose.down_stack needs your passphrase again.",
                    "capabilities": {}}}
            return {"ok": True, "result": {
                "outcome": "started", "approval_id": None, "execution_id": "exec-preview",
                "message": "started (design preview)", "capabilities": {}}}
        if method == "logs.tail":
            # Three lines on the first poll, then nothing new: the well does not fill with copies.
            first = not params.get("cursor")
            return {"ok": True, "result": {
                "ok": True, "cursor": "2026-09-27T12:00:02Z", "cursor_hashes": [], "skipped": False,
                "started_at": None,
                "lines": [{"ts": f"2026-09-27T12:00:0{i}Z", "stream": "stdout",
                           "text": f"fixture log line {i}"} for i in range(3 if first else 0)]}}
        return {"ok": True, "result": self.EMPTY.get(method, {})}


# The methods a --live-copy preview lets through to Core's real handlers: reads only.
LIVE_READS = frozenset({
    "needs.list", "record.list", "approval.list_recent", "approval.get", "pipeline.status", "proposal.list_pending",
    "execution.get_status", "incident.list", "incident.get", "canary.candidates", "execution.unknown_remote",
    "config.enforced", "mission.get", "mission.events", "mission.approval_card", "mission.provider_usage",
    "memory.cards", "memory.candidates", "memory.review_due", "console.list", "console.status", "console.feed",
})


class _Quiet:
    def notify(self, *args, **kwargs):
        return None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def live_copy_rpc():
    """Core's read handlers over the copied database; the stub for everything else."""
    from planet_express.agents.farnsworth import PipelineState
    from planet_express.application.command_service import CommandService
    from planet_express.application.mission_service import MissionService
    from planet_express.core.store import Store
    from planet_express.integrations.rpc import build_core_handlers

    config.ACTIONS_DB = _LIVE_WORK / "planetexpress.db"
    store = Store(config.ACTIONS_DB)
    state = PipelineState()
    commands = CommandService(store, _Quiet(), state)
    missions = MissionService(store, enabled=lambda: config.MISSIONS_ENABLED, budgets=lambda: config.MISSIONS.budgets)
    handlers = build_core_handlers(commands, store, _Quiet(), missions=missions, pipeline_status=state.snapshot)
    offline, stubbed = OfflineRpc(), set()

    def call(method, params):
        if method in LIVE_READS and method in handlers:
            try:
                return {"ok": True, "result": handlers[method](params)}
            except Exception as exc:  # noqa: BLE001 -- shown, not hidden: the page then shows its own unavailable state
                print(f"[rpc] {method} failed: {exc!r}", file=sys.stderr)
                return {"ok": False, "error": {"message": str(exc), "code": "error"}}
        if method not in stubbed:
            stubbed.add(method)
            print(f"[rpc] {method}: preview stub", file=sys.stderr)
        return offline(method, params)
    return call


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path,
                        help="a state directory to read (copied, never written); "
                             "omit to generate fixtures")
    parser.add_argument("--port", type=int, default=8773)
    parser.add_argument("--live-copy", type=Path, metavar="DIR",
                        help="a copy of a host (config.yaml, planetexpress.db, state/): real reads, stubbed writes")
    args = parser.parse_args()
    if args.live_copy:
        args.state = _LIVE_SOURCE / "state"

    workdir = Path(tempfile.mkdtemp(prefix="pe-design-preview-"))
    state = workdir / "state"
    state.mkdir()
    if args.state:
        # Copied, so a preview can never scribble on a real snapshot.
        for name in ("latest_monitor.json", "latest_findings.json", "run_status.json",
                     "update_history.json", "hosts.json", "remote_routes.json"):
            source = args.state / name
            if source.exists():
                shutil.copy2(source, state / name)
        if (args.state / "icons").is_dir():                      # the app icons Core resolved, so pills and cards have them
            shutil.copytree(args.state / "icons", state / "icons")
        print(f"state: copied from {args.state}")
    else:
        write_fixtures(state)
        print("state: generated fixtures (a fault in every panel that can have one)")

    # STATE_DIR too, not just the files under it: anything that keeps a cache beside the
    # state files (the icon cache) would otherwise read and write the real one while a
    # preview is running.
    config.STATE_DIR = state
    config.STATE_HOSTS = state / "hosts.json"                    # the other hosts (multi-host), read beside the snapshot
    config.STATE_MONITOR = state / "latest_monitor.json"
    config.STATE_FINDINGS = state / "latest_findings.json"
    config.STATE_STATUS = state / "run_status.json"
    config.UPDATE_HISTORY_FILE = state / "update_history.json"

    from planet_express.web import scruffy, scruffy_net

    scruffy_net.fetch_traefik_routers = fixture_routers
    # Widgets from fixtures: the real fetcher would try the fixture containers' addresses.
    scruffy.WidgetFetcher = FixtureWidgets
    scruffy_net.fetch_adguard_stats = lambda: {
        "available": True, "configured": True, "num_dns_queries": 35591,
        "num_blocked_filtering": 7982, "avg_processing_time": 0.041,
    }

    # Minted per run: nothing here is a credential anyone could reuse, and two runs never
    # share one.
    passphrase = f"design-{secrets.token_urlsafe(9)}"
    totp_secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    env = {
        "PE_DASHBOARD_SECRET_KEY": secrets.token_urlsafe(48),
        "PE_OPERATORS": OPERATOR,
        f"PE_OPERATOR_{OPERATOR.upper()}_PASSPHRASE_HASH": web_auth.hash_passphrase(passphrase),
        f"PE_OPERATOR_{OPERATOR.upper()}_TOTP_SECRET": totp_secret,
    }

    app = scruffy.create_app(env, rpc_call=live_copy_rpc() if _LIVE_WORK else OfflineRpc())
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

    @app.after_request
    def _no_store(response):
        # Flask serves static files with a long max-age. In a design loop that means editing
        # cockpit.css and then screenshotting the previous version, which looks exactly like a
        # rule that did not work.
        response.headers["Cache-Control"] = "no-store, max-age=0"
        return response

    code = web_auth.totp_at(totp_secret, int(time.time() // 30))
    print(f"\n  http://127.0.0.1:{args.port}")
    print(f"  operator:   {OPERATOR}")
    print(f"  passphrase: {passphrase}")
    print(f"  auth code:  {code}  (30s; next with: "
          f"venv/bin/python -c \"import time; from planet_express.application import web_auth; "
          f"print(web_auth.totp_at('{totp_secret}', int(time.time()//30)))\")\n")
    # Jinja caches templates unless debug is on, and this harness exists to show a template
    # edit without a deploy -- without this, editing dashboard.html and reloading the page
    # showed the previous markup, which is the same failure the `no-store` on static files
    # above was added to prevent. Only the template cache is turned off: debug stays False,
    # so no reloader and no interactive debugger.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
