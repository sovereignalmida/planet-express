"""
planet_express/web/dashboard_data.py — read-only summarization layer for the web dashboard (scruffy.py).

Pure logic, zero Flask import. Every load_*() reads its config.STATE_* path at call
time (matching how every other module in this repo reads these paths inline) and
returns Optional[Model] -- None on a missing or malformed file, never a raised
exception. A passive glance dashboard must never fail to render because one state
file doesn't exist yet (fresh install, no pipeline run) or is mid-write-torn.

Every summarize_*() returns a plain JSON-primitive dict -- no pydantic objects escape
this module -- so they're already jsonify()-safe for a future JSON route (Spec 7's
Homepage-widget endpoint) with no serialization pass to invent later.
"""

import logging
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from pydantic import TypeAdapter, ValidationError

from planet_express.core import boot_settle, config
from planet_express.core.config_schema import LaunchLink
from planet_express.core.icons import monogram as icon_monogram
from planet_express.core.state_models import (
    ContainerRow,
    Findings,
    MonitorSnapshot,
    RunStatus,
    ServiceObservation,
    UpdateHistory,
)
from planet_express.execution import actions
from planet_express.execution.actions import is_ingress_stack

log = logging.getLogger("planetexpress.dashboard_data")
_permission_warnings = set()
_permission_warning_lock = threading.Lock()


def _load(path, model_cls):
    try:
        text = path.read_text()
    except PermissionError:
        with _permission_warning_lock:
            if path not in _permission_warnings:
                _permission_warnings.add(path)
                log.warning("Cannot read dashboard state: %s (permission denied)", path)
        return None
    except OSError:
        return None
    try:
        return model_cls.model_validate_json(text)
    except (ValidationError, ValueError):
        return None


def load_monitor() -> MonitorSnapshot | None:
    return _load(config.STATE_MONITOR, MonitorSnapshot)


def load_findings() -> Findings | None:
    return _load(config.STATE_FINDINGS, Findings)


def load_status() -> RunStatus | None:
    return _load(config.STATE_STATUS, RunStatus)


def load_update_history() -> UpdateHistory | None:
    return _load(config.UPDATE_HISTORY_FILE, UpdateHistory)


def local_container_names() -> tuple[str, ...] | None:
    """The local Docker evidence already collected by the monitor, or ``None`` if absent.

    The web worker does not have Docker access.  A partial ``updates`` snapshot also did not
    collect containers, so its empty default must not become the very different claim that
    this machine currently has zero containers.
    """
    monitor = load_monitor()
    if monitor is None or monitor.mode not in _MODES_WITH_CONTAINERS:
        return None
    return tuple(container.name for container in monitor.containers if container.name)


_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _severity_rank(finding: dict) -> int:
    return _SEVERITY_ORDER.get(str(finding.get("severity", "")).lower(), len(_SEVERITY_ORDER))


def summarize_health(enforced: dict | None = None) -> dict:
    """Shaped to already match Spec 7's future Homepage-widget contract (status,
    last scan time, open findings count) -- Spec 7 becomes jsonify(summarize_health())
    behind one new route, no change needed here.

    Status blends BOTH signals, not just Hermes' findings -- an independent Codex
    review caught that the original version only looked at findings.has_critical/
    has_high, so a monitor snapshot showing real crash loops/disk-critical/incomplete
    stacks stayed "ok" for the entire window between Leela writing STATE_MONITOR and
    Hermes finishing analysis (every pipeline run has one), and indefinitely if Hermes
    ever failed outright. Monitor-derived severity is now a first-class input, not an
    afterthought only surfaced as raw counts."""
    monitor = load_monitor()
    findings = load_findings()

    open_findings = len(findings.findings) if findings else 0
    has_critical = findings.has_critical if findings else False
    has_high = findings.has_high if findings else False

    containers = monitor.containers if monitor else []
    disk = monitor.disk if monitor else []
    stacks = monitor.stack_completeness if monitor else []

    crash_looping_count = sum(1 for c in containers if c.crash_looping)
    paused = enforced_value(enforced, "paused_containers")
    unhealthy_count = sum(1 for c in containers if _effective_issue(c, paused))
    disk_critical = any(d.alert == "CRITICAL" for d in disk)
    disk_high = any(d.alert == "HIGH" for d in disk)
    stack_critical_or_high = any(s.alert in ("CRITICAL", "HIGH") for s in stacks)
    stack_warning = any(s.alert in ("LOW", "MEDIUM") for s in stacks)

    if not monitor and not findings:
        status = "unknown"
    elif has_critical or crash_looping_count > 0 or disk_critical or stack_critical_or_high:
        status = "critical"
    elif has_high or unhealthy_count > 0 or disk_high or stack_warning:
        status = "warning"
    else:
        status = "ok"

    return {
        "status": status,
        "container_count": len(containers),
        "unhealthy_count": unhealthy_count,
        "crash_looping_count": crash_looping_count,
        "disk_alerts": sum(1 for d in disk if d.alert),
        "open_findings": open_findings,
        "last_scan": monitor.timestamp if monitor else None,
        "last_scan_mode": monitor.mode if monitor else None,
        "state_available": monitor is not None or findings is not None,
    }


def lan_tls_finding() -> dict | None:
    """One Hull diagnostics finding while PE cannot verify the LAN certificate (5.4.2): an https check of a LAN name could
    never pass here. The same cached probe the Console's plan checks use; None when it passes or cannot tell."""
    domain = str(getattr(config, "LAN_ONLY_DOMAIN", "") or "")
    if not domain:
        return None
    try:
        from planet_express.missions.verify.checks import tls_trust_problem
        why = tls_trust_problem(domain, wait=False)          # a page never waits on a handshake
    except Exception:                          # noqa: BLE001 - a probe failure adds nothing to the page
        return None
    if not why:
        return None
    fix = "Add the CA that signs the LAN certificate to this host's system trust store."
    if "key usage" in why.lower():
        fix += (" This CA certificate also lacks the keyUsage extension that Python requires: re-issue it with the same key and "
                "keyUsage = critical, keyCertSign, cRLSign.")
    return {"severity": "high", "category": "tls", "resource": "LAN certificate trust",
            "description": f"PE cannot verify the LAN certificate: {why}. HTTPS checks of *.{domain} fail until it can. {fix}"}


def summarize_findings() -> dict:
    # "list" not "items" -- a dict key literally named "items"/"keys"/"values"/etc.
    # collides with Jinja2's dot-attribute-access shorthand (it tries getattr()
    # before __getitem__, and every dict has a real builtin .items() method), which
    # would silently return the bound method instead of the value in the template.
    findings = load_findings()
    tls = lan_tls_finding()
    if not findings and tls:
        return {"counts": {"critical": 0, "high": 1, "medium": 0, "low": 0}, "list": [tls], "top": [tls],
                "medium_list": [], "low_list": [], "analyzed_at": None, "available": True}
    if not findings:
        return {
            "counts": {"critical": 0, "high": 0, "medium": 0, "low": 0}, "list": [],
            "top": [], "medium_list": [], "low_list": [], "analyzed_at": None,
            "available": False,
        }

    rows = list(findings.findings) + ([tls] if tls else [])
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    for f in rows:
        sev = str(f.get("severity", "")).lower()
        if sev in counts:
            counts[sev] += 1

    ranked = sorted(rows, key=_severity_rank)
    # Split for the template: critical/high (and anything with an unrecognized severity,
    # so it's never silently hidden) always render in full. Medium/low get their own
    # collapsed <details> -- a healthy fleet can easily rack up 20+ routine low findings
    # that would otherwise force deep scrolling past the stuff that actually matters.
    medium_list = [f for f in ranked if str(f.get("severity", "")).lower() == "medium"]
    low_list = [f for f in ranked if str(f.get("severity", "")).lower() == "low"]
    top = [f for f in ranked if str(f.get("severity", "")).lower() not in ("medium", "low")]
    return {
        "counts": counts, "list": ranked, "top": top,
        "medium_list": medium_list, "low_list": low_list,
        "analyzed_at": findings.analyzed_at, "available": True,
    }


_SETTLING_TTL_SECONDS = 10
_settling_cache: tuple[float, str | None] = (0.0, None)


def settling_reason() -> str | None:
    """Why the host is still coming back up after a reboot (so the agent is holding its scheduled scan), or None.
    The dashboard is its own process, so it asks the same question the agent asks; cached because it runs `docker ps`."""
    global _settling_cache
    now = time.monotonic()
    if now - _settling_cache[0] >= _SETTLING_TTL_SECONDS:
        try:
            _settling_cache = (now, boot_settle.settling_reason())
        except Exception:  # noqa: BLE001 -- a broken settling probe never shows a banner
            _settling_cache = (now, None)          # a broken probe never shows a banner
    return _settling_cache[1]


_PIPELINE_TTL_SECONDS = 2.0
_pipeline_cache: tuple[float, object, dict | None] = (0.0, None, None)


def _pipeline_from_core(core) -> dict | None:
    """Core's `pipeline.status`, kept for a moment: every page and poll shows it, and a busy Core must not hold each of them up
    (review, rc14.7.9). Short enough that SCAN still turns into SCANNING on the next poll. A failure is not kept."""
    global _pipeline_cache
    now = time.monotonic()
    at, who, value = _pipeline_cache
    if who is core and value is not None and now - at < _PIPELINE_TTL_SECONDS:
        return value
    value = core("pipeline.status", {})
    _pipeline_cache = (now, core, value if isinstance(value, dict) else None)
    return value


def summarize_pipeline_status(core=None) -> dict:
    """The pipeline as the top bar shows it. From Core when it answers (rc14.7.9: the scan slot, the change holding the host lock,
    maintenance); otherwise from `run_status.json`, which knows the scan slot alone."""
    settling = settling_reason()
    if core is not None:
        try:
            live = _pipeline_from_core(core)
            if isinstance(live, dict) and isinstance(live.get("state"), str):
                return {"state": live["state"], "changing": live.get("changing"), "maintenance": live.get("maintenance"),
                        "pending_plan_id": None, "updated_at": None, "settling": settling}
        except Exception:  # noqa: BLE001, S110 -- Core down: the file still says something
            pass
    status = load_status()
    if not status:
        return {"state": "unknown", "changing": None, "maintenance": None, "pending_plan_id": None, "updated_at": None,
                "settling": settling}
    return {
        "state": status.state,
        "changing": None,
        "maintenance": None,
        "pending_plan_id": status.pending_plan_id,
        "updated_at": status.updated_at,
        "settling": settling,
    }


# Which MonitorSnapshot fields each casa_leela.run_*() mode actually populates --
# run_status() covers containers/disk/services only, run_updates() covers only
# image_candidates, only run_full() covers everything. An independent Codex review
# caught that the dashboard was treating a partial mode's untouched fields (default
# empty lists on the pydantic model) as confirmed-zero real data -- e.g. running
# /updates overwrites STATE_MONITOR with a snapshot that has no containers/stacks/disk
# data at all, and the dashboard showed "0/0 containers healthy" as if that were a real
# observation, not "not collected this run." These sets gate what's safe to trust.
_MODES_WITH_CONTAINERS = {"full", "status"}
_MODES_WITH_DISK = {"full", "status"}
_MODES_WITH_STACK_COMPLETENESS = {"full"}
_MODES_WITH_SYSTEM_AND_BACKUPS = {"full"}


def enforced_value(enforced: dict | None, field: str):
    """`field` as core enforces it, when the route got that from core, else this process's own
    import. Keys are the config.yaml field names.

    The import is only a fallback: activation re-execs core, not the dashboard, and the
    dashboard's reload watcher follows the file on disk -- which can be ahead of what core
    enforces (an activation mid re-exec, or one that failed)."""
    if enforced is not None and field in enforced:
        return enforced[field]
    if field == "paused_containers":
        # No list at all: every pause decision then comes from the scan itself (see
        # _effective_issue), which core made with the list it enforced at the time.
        return None
    return {"backup_jobs": config.BACKUP_JOBS, "links": config.LAUNCH_LINKS}[field]


_LAUNCH_LINKS = TypeAdapter(list[LaunchLink])


def parse_enforced(answer) -> dict:
    """The fields of core's config.enforced answer that pass the same rules config.yaml does.

    Per field: one malformed value falls back to the import for that field alone, rather than
    throwing away the others -- the staleness this exists to fix. A link is validated by the
    schema's own LaunchLink, so an answer can never carry an href config.yaml would refuse.
    """
    parsed: dict = {}
    if not isinstance(answer, dict):
        return parsed
    paused = answer.get("paused_containers")
    if isinstance(paused, list) and all(isinstance(p, str) for p in paused):
        parsed["paused_containers"] = paused
    jobs = answer.get("backup_jobs")
    # The membership test first: set() on an unhashable element would raise, not refuse.
    if (isinstance(jobs, list) and jobs and all(j in ("daily", "weekly") for j in jobs)
            and len(set(jobs)) == len(jobs)):
        parsed["backup_jobs"] = jobs
    try:
        links = _LAUNCH_LINKS.validate_python(answer.get("links"))
    except ValidationError:
        pass
    else:
        parsed["links"] = [link.model_dump() for link in links]
    return parsed


def _effective_issue(c: ContainerRow, paused_containers) -> str | None:
    """The container's issue under the enforced pause list, not the one Leela applied at scan
    time. A stopped container's only scan-time excuse is the pause list, so an edit to it must
    move the healthy count, the unhealthy count and the fleet cell together, or the page
    contradicts itself until the next scan. Crash-looping is never excused. Stack
    completeness -- and so a header status it drives -- still reflects the scan-time list
    until the next scan; it is per stack, and Leela's to recompute.

    A finished one-shot (Leela's `finished_one_shot`: exited 0, a restart policy that leaves it
    stopped) is done, not down, whatever the pause list says.

    `paused_containers` None means core's list is not to hand: the scan's own decision stands.
    """
    if paused_containers is None or c.crash_looping or c.up:
        return c.issue
    if c.name in paused_containers or c.finished_one_shot:
        return None
    return c.issue or f"not running ({c.status})"


def _container_state(c: ContainerRow, paused_containers) -> str:
    """Four-way bucket for the dashboard's fleet matrix -- crash-looping is a real
    outage (down), a deliberately-stopped configured container is "paused" (not
    "online" -- an independent Codex review caught the earlier version falling
    through to online since it also has no "issue"), a running container with a
    failing/starting healthcheck is degraded-but-alive, anything else is fully
    healthy. A finished one-shot is "paused" too, as the other hosts' are (multi_host)."""
    if c.crash_looping:
        return "down"
    stopped = not c.up
    if stopped and c.finished_one_shot:
        return "paused"
    if paused_containers is None:
        # The scan's own decision: Leela excuses a stopped container only for being paused.
        if stopped and not c.issue:
            return "paused"
    elif c.name in paused_containers and stopped:
        return "paused"
    if stopped:
        return "down"
    if c.issue:
        return "degraded"
    return "online"


def summarize_containers(enforced: dict | None = None) -> dict:
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_CONTAINERS:
        return {
            "total": 0, "healthy": 0, "issues": [], "available": False,
            "online": 0, "degraded": 0, "down": 0, "paused": 0, "cells": [],
        }
    paused = enforced_value(enforced, "paused_containers")
    issues = [{**c.model_dump(mode="json"), "issue": issue} for c in monitor.containers
              if (issue := _effective_issue(c, paused))]
    states = [_container_state(c, paused) for c in monitor.containers]
    return {
        "total": len(monitor.containers),
        "healthy": len(monitor.containers) - len(issues),
        "issues": issues,
        "available": True,
        "online": states.count("online"),
        "degraded": states.count("degraded"),
        "down": states.count("down"),
        "paused": states.count("paused"),
        "cells": states,
    }


def summarize_remote_hosts() -> dict | None:
    """The other Docker hosts Core reads over SSH (state/hosts.json, docs/designs/multi-host.md), for the Overview tile.
    None when no host has an `ssh:` alias. Never raises: the Overview must render without it."""
    try:
        from planet_express.application.multi_host import remote_summary
        return remote_summary(config.MULTI_HOST, config.STATE_HOSTS)
    except Exception:
        log.warning("could not summarise the other hosts", exc_info=True)
        return None


def summarize_remote_stacks() -> list:
    """The other hosts' containers as Overview stack cards (rc14.12), [] when none or unreadable. Never raises."""
    try:
        from planet_express.application.multi_host import remote_stacks
        stacks = remote_stacks(config.MULTI_HOST, config.STATE_HOSTS, lan_domain=config.LAN_ONLY_DOMAIN)
        for stack in stacks:
            for member in stack["members"]:
                member["mono"] = icon_monogram(member.get("service") or member["name"])   # the drawer's frame, as here
        return stacks
    except Exception:
        log.warning("could not summarise the other hosts' stacks", exc_info=True)
        return []


def stack_tiles(services: dict, remote: list) -> list[dict]:
    """Overview's one stack grid (docs/designs/multi-host-level-3-ui.md): this host's stacks and the other hosts', worst
    first by the same rule. A remote tile is marked `remote` and keyed `<alias>/<project>`; a local one by its name."""
    # The same dicts, marked, never copies: the route adds launch links to this host's stacks after the context is built.
    local = [stack for stack in (services.get("stacks") or []) if services.get("available")]
    for stack in local:
        stack.update(remote=False, key=stack["name"])
    others = list(remote or [])
    for stack in others:
        stack["remote"] = True
    for stack in local + others:
        tally_stack(stack)
    return sorted(local + others, key=lambda s: (_SERVICE_LEVEL_RANK.get(s["level"], 0), -s["total"], s["remote"],
                                                 s.get("host") or "", s["name"]))


def remote_hosts_line(remote: dict | None, summed: bool = True) -> str | None:
    """The line under the FLEET tile's all-hosts count: "15 of these on 3 other hosts · 1 host not reading, not counted". A host
    with no fresh reading is left out of the count and said to be, never counted as zero containers. `summed` is False when this
    host's own count is not shown (a scan mode that did not collect it): then "of these" would point at nothing (review)."""
    if not remote:
        return None
    parts = []
    if remote["hosts"]:
        lead = "of these on" if summed else "on"
        parts.append(f"{remote['containers']} {lead} {remote['hosts']} other host{'s' if remote['hosts'] != 1 else ''}")
    if remote["problems"]:
        parts.append(f"{remote['problems']} of them with a problem")
    if remote["unknown"]:
        parts.append(f"{remote['unknown']} host{'s' if remote['unknown'] != 1 else ''} not reading, not counted")
    return " · ".join(parts) or None


def summarize_stack_completeness() -> dict:
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_STACK_COMPLETENESS:
        return {"total": 0, "complete": 0, "incomplete": [], "available": False}
    incomplete = [s.model_dump(mode="json") for s in monitor.stack_completeness if s.alert]
    return {
        "total": len(monitor.stack_completeness),
        "complete": len(monitor.stack_completeness) - len(incomplete),
        "incomplete": incomplete,
        "available": True,
    }


def _disk_level(used_pct) -> str:
    """The disk row of DATA-CONTRACT.md's status table: < 75% ok, 75-89 warn, 90-94 high,
    >= 95 crit, unreadable none. The first Overview pass carried the old bar's 60/80
    thresholds forward, which painted a 63%-full mount amber -- eleven mounts of routine
    amber is how a real 91% stops being noticed."""
    if not isinstance(used_pct, (int, float)):
        return "none"
    if used_pct >= 95:
        return "crit"
    if used_pct >= 90:
        return "high"
    if used_pct >= 75:
        return "warn"
    return "ok"


def summarize_disk() -> dict:
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_DISK:
        return {"list": [], "available": False}
    return {
        "list": [
            {**mount.model_dump(mode="json"), "level": _disk_level(mount.used_pct)}
            for mount in sorted(monitor.disk, key=lambda mount: mount.used_pct, reverse=True)
        ],
        "available": True,
    }


# Real zoidberg.py status vocabulary, not the "stable"/"success" values the
# first draft template guessed at (which don't actually occur) -- an independent Codex
# review caught that this meant every real successful update ("updated") rendered with
# the red alert-row styling. Decided here in Python, not string-compared ad hoc in the
# template, since this is a business-logic classification, not presentation.
_UPDATE_HISTORY_NON_ALERT_STATUSES = {"updated", "no_change"}


def summarize_update_history(limit: int = 20) -> list[dict]:
    history = load_update_history()
    if not history:
        return []
    entries = [e.model_dump() for e in history.entries]
    entries.sort(key=lambda e: e.get("ts", ""), reverse=True)
    for e in entries:
        e["is_alert"] = e.get("status") not in _UPDATE_HISTORY_NON_ALERT_STATUSES
    return entries[:limit]


_MEM_SIZE_RE = re.compile(r"^([\d.]+)([KMGT]?)i?B?$", re.IGNORECASE)
_MEM_FIELDS = ["total", "used", "free", "shared", "buff_cache", "available"]
# procps `uptime`'s middle segment is either "N day(s), HH:MM" or "N day(s), M min"
# (no HH:MM when uphours==0) -- both shapes seen in the wild, both handled here.
_UPTIME_RE = re.compile(
    r"^(?P<now>\d{1,2}:\d{2}:\d{2})\s+up\s+"
    r"(?:(?P<days>\d+)\s+days?,\s*)?"
    r"(?:(?P<hh>\d+):(?P<mm>\d+)|(?P<minonly>\d+)\s*min)\s*,\s*"
    r"(?P<users>\d+)\s+users?,\s*"
    r"load average:\s*(?P<load1>[\d.]+),\s*(?P<load5>[\d.]+),\s*(?P<load15>[\d.]+)"
)
# journalctl --output=short: "Jul 23 16:05:28 casamediaserver sudo[785667]: message"
_ERROR_LINE_RE = re.compile(r"^(\S+\s+\S+\s+\S+)\s+(\S+)\s+(.+)$")


def _parse_mem_size(token: str) -> float | None:
    """'15Gi' / '556Mi' (free -h's binary-unit output) -> bytes."""
    m = _MEM_SIZE_RE.match(token.strip())
    if not m:
        return None
    value, unit = m.groups()
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    return float(value) * mult[unit.upper()]


def _parse_memory_summary(line: str) -> dict:
    """'Mem: 15Gi 10Gi 556Mi 662Mi 5.5Gi 5.1Gi' -> labeled fields + used_pct/
    buff_cache_pct for the stacked memory bar."""
    fields = dict(zip(_MEM_FIELDS, line.split()[1:]))
    total = _parse_mem_size(fields.get("total", ""))
    used = _parse_mem_size(fields.get("used", ""))
    buff_cache = _parse_mem_size(fields.get("buff_cache", ""))
    fields["used_pct"] = round(used / total * 100) if total and used is not None else None
    if total and buff_cache is not None and used is not None:
        # Modern free derives "used" from total - available, not total - free -
        # buff/cache, so used and buff/cache commonly overlap and can sum past
        # 100%. Cap the reclaimable segment to what's actually left of the bar
        # so the two stay mutually exclusive.
        displayable_buff_cache = max(0.0, min(buff_cache, total - used))
        fields["buff_cache_pct"] = round(displayable_buff_cache / total * 100)
    else:
        fields["buff_cache_pct"] = None
    return fields


def _parse_uptime(line: str, scan_dt: datetime | None) -> dict:
    """'16:09:30 up 20 days, 23:43, 5 users, load average: 1.74, 1.31, 1.12' -> the
    stat-tile fields (up_human, since, load*, users, now). scan_dt (the monitor
    snapshot's own timestamp, not wall-clock now()) anchors "since" so a dashboard
    viewed hours after the scan still shows the boot time as of the scan, not a
    drifted one."""
    m = _UPTIME_RE.match(line.strip())
    if not m:
        return {}
    g = m.groupdict()
    days = int(g["days"] or 0)
    if g["hh"] is not None:
        hours, minutes = int(g["hh"]), int(g["mm"])
    else:
        hours, minutes = 0, int(g["minonly"] or 0)

    if days:
        up_human = f"{days}d {hours}h {minutes}m"
    elif hours:
        up_human = f"{hours}h {minutes}m"
    else:
        up_human = f"{minutes}m"

    since = None
    if scan_dt is not None:
        boot_dt = scan_dt.astimezone() - timedelta(days=days, hours=hours, minutes=minutes)
        since = boot_dt.strftime("%b %d · %H:%M")

    return {
        "up_human": up_human,
        "now": g["now"],
        "since": since,
        "users": g["users"],
        "load1": g["load1"],
        "load5": g["load5"],
        "load15": g["load15"],
    }


def _parse_error_line(line: str) -> dict:
    """journalctl short line -> {ts, host, proc, msg} for the colorized terminal-log
    block. Falls back to the raw line as msg if it doesn't match the expected shape
    (e.g. a wrapped or non-syslog-formatted journal entry)."""
    m = _ERROR_LINE_RE.match(line)
    if not m:
        return {"ts": "", "host": "", "proc": "", "msg": line}
    ts, host, rest = m.groups()
    proc, sep, msg = rest.partition(":")
    return {"ts": ts, "host": host, "proc": f"{proc}:" if sep else proc, "msg": msg.strip()}


def _diagnose_errors(errors: list[str], total: int | None = None) -> str:
    """Best-effort plain-language summary of recent_errors. Heuristic, not exhaustive
    -- an unrecognized error class falls back to a true but generic count rather than
    a guessed diagnosis. `errors` is capped at 25 by Leela (recent_errors); `total` is
    the real, uncapped recent_error_count -- pass it explicitly so a busy hour with
    more than 25 errors doesn't get diagnosed as having only 25.

    The sudo rule reads sudo.ws's refusal lines. sudo-rs (Ubuntu 25.10 and later) logs nothing when it refuses, so on
    such a host there is nothing to match and the generic count below is the answer (4.10)."""
    if not errors:
        return ""
    n = total if total is not None else len(errors)
    plural = "s" if n != 1 else ""
    joined = "\n".join(errors)

    m = re.search(r"COMMAND=\S*systemctl\s+restart\s+(\S+)", joined)
    if m and ("pam_unix(sudo:auth)" in joined or "a password is required" in joined):
        return (
            f"{n} auth failure{plural} — a sudo restart of {m.group(1)} is prompting "
            "for a password it can't supply non-interactively."
        )
    if re.search(r"\boom[-_]?killer\b|out of memory", joined, re.IGNORECASE):
        return f"{n} out-of-memory event{plural} in the last hour."
    if "Failed with result" in joined or "failed to start" in joined.lower():
        return f"{n} service failure{plural} in the last hour."
    return f"{n} error{plural} in the last hour — see the log below."


def _parse_systemd_local_time(value: str | None) -> datetime | None:
    """Parse systemd's human-readable local-time timestamps (from `systemctl show`
    InactiveExitTimestamp / NextElapseUSecRealtime / LastTriggerUSec), e.g.
    "Sat 2026-07-25 03:10:09 WEST". These always render in the system's local timezone,
    and the abbreviation (WEST in summer, WET in winter here) isn't reliably parseable
    via strptime's %Z across platforms -- strip it and let time.mktime() interpret the
    naive value as local time (which is exactly what it is), then convert to a proper
    UTC-aware datetime for arithmetic against datetime.now(timezone.utc)."""
    if not value or value in ("n/a", "unknown", "never", "-"):
        return None
    parts = value.rsplit(" ", 1)
    stripped = parts[0] if len(parts) == 2 and parts[1].isalpha() else value
    try:
        struct = time.strptime(stripped, "%a %Y-%m-%d %H:%M:%S")
        return datetime.fromtimestamp(time.mktime(struct), tz=timezone.utc)
    except ValueError:
        return None


def _format_age_human(hours: float) -> str:
    hours = max(hours, 0)
    if hours < 1:
        return f"{max(round(hours * 60), 1)}m"
    days, rem_hours = divmod(int(hours), 24)
    return f"{days}d {rem_hours}h" if days else f"{rem_hours}h"


def _format_countdown_human(target: datetime, now: datetime) -> str:
    delta_minutes = int((target - now).total_seconds() // 60)
    if delta_minutes <= 0:
        return "overdue"
    days, rem_minutes = divmod(delta_minutes, 24 * 60)
    hrs, mins = divmod(rem_minutes, 60)
    if days:
        return f"in {days}d {hrs}h"
    if hrs:
        return f"in {hrs}h {mins}m"
    return f"in {mins}m"


def _format_backup_window(cadence_hours: int) -> str:
    if cadence_hours == 24:
        return "24h"
    if cadence_hours % 24 == 0:
        return f"{cadence_hours // 24}d"
    return f"{cadence_hours}h"


# Freshness tiers -- "worst job wins the tab verdict". A oneshot service's own
# ActiveState is always "inactive" between runs (see hermes.py's system prompt),
# so it's deliberately not a factor here: freshness comes from age vs. cadence and the
# service's own Result, matching the design handoff's explicit "silent staleness is
# exactly how backups fail" rationale.
_FRESHNESS_STALE_MULT = 1.5
_FRESHNESS_OVERDUE_MULT = 3.0

# Mirrors casa_leela._BACKUP_CADENCE_HOURS -- only used as a fallback for snapshots taken
# before check_backups() started emitting cadence_hours itself, so a legacy weekly record
# doesn't get judged against the daily 24h window and read as immediately overdue.
_BACKUP_CADENCE_FALLBACK = {"daily": 24, "weekly": 168}


def _job_freshness(age_hours: float | None, cadence_hours: int, result: str, timer_armed: bool) -> str:
    """A disarmed timer makes an otherwise fresh job stale: nothing will run it again. (Until 5.0 timer_armed could also be
    None, for a scan from before Leela recorded next_run; every scan since carries it.)"""
    if result != "success":
        return "failed"
    if age_hours is None:
        return "stale"
    if age_hours >= cadence_hours * _FRESHNESS_OVERDUE_MULT:
        return "overdue"
    if age_hours >= cadence_hours * _FRESHNESS_STALE_MULT or timer_armed is False:
        return "stale"
    return "fresh"


_JOB_TIER_RANK = {"fresh": 0, "stale": 1, "overdue": 2, "failed": 2}
_CERT_TIER_RANK = {"valid": 0, "renew_soon": 1, "unknown": 1, "expiring": 2, "expired": 2, "error": 2}


def _backup_verdict(backups: dict, cert_list: list) -> dict:
    """Tab-level "is my data safe" verdict, structurally mirroring Hull Diagnostics'
    worst-tier alarm banner -- worst backup-job tier and worst live-cert tier both
    escalate the same verdict, since either one is "is my data safe" going wrong."""
    total = len(backups)
    if total == 0:
        return {
            "level": "unknown",
            "title": "BACKUP STATUS UNKNOWN",
            "detail": "No borg job data in this snapshot — this is a blind spot, not a clean bill of health.",
        }

    job_tiers = [b["freshness"] for b in backups.values()]
    worst_job = max(job_tiers, key=lambda t: _JOB_TIER_RANK.get(t, 0), default="fresh")
    # Rows with kind=="error" (unreadable/missing cert file) have no "status" but are
    # every bit as much a "data safety" problem as an expiring one -- treat them as the
    # worst tier rather than silently dropping them from the verdict calculation. Also
    # catches a snapshot written by the pre-redesign check_certs(), which represented the
    # same failure as a bare {"error": ...} with neither "kind" nor "status" set.
    cert_tiers = []
    for c in cert_list:
        if c.get("note"):
            continue  # "no certs declared on this host at all" placeholder, not a real cert
        if c.get("tier"):
            cert_tiers.append(c["tier"])
        elif c.get("kind") == "error" or c.get("error"):
            cert_tiers.append("error")
        else:
            # A snapshot written by the pre-redesign check_certs() has a healthy-looking
            # cert dict (domain/sans/expires) with no "status" at all -- the Certificate
            # Vault card already renders that as an explicit "NO DATA" badge rather than
            # implying it's valid (see the template's own comment on this), so the verdict
            # must match that honesty instead of silently defaulting to "valid" and
            # potentially hiding an already-expired legacy-shaped cert.
            cert_tiers.append("unknown")
    worst_cert = max(cert_tiers, key=lambda t: _CERT_TIER_RANK.get(t, 0), default="valid")

    fresh_count = sum(1 for t in job_tiers if t == "fresh")
    armed_count = sum(1 for b in backups.values() if b["timer_armed"])
    live_certs = [c for c in cert_list if c.get("tier")]

    job_crit = worst_job in ("overdue", "failed")
    cert_crit = worst_cert in ("expiring", "expired", "error")
    if job_crit or cert_crit:
        level = "crit"
        title = "DATA AT RISK"
        if job_crit and cert_crit:
            detail = f"{fresh_count}/{total} borg job(s) healthy, and a certificate needs attention too. Check both the job and the Certificate Vault below."
        elif job_crit:
            detail = f"{fresh_count}/{total} borg job(s) healthy. Check the failing/overdue job below before trusting this backup set."
        else:
            detail = f"All {total} borg job(s) are healthy, but a certificate is expiring, expired, or unreadable. Check the Certificate Vault below."
    elif worst_job == "stale" or worst_cert in ("renew_soon", "unknown"):
        level = "warn"
        title = "DATA AGING"
        detail = f"{fresh_count}/{total} borg job(s) fresh, {armed_count}/{total} timer(s) armed. Nothing's failed outright, but a job or cert needs attention."
    else:
        level = "ok"
        title = "DATA IS SAFE"
        dated_jobs = [b for b in backups.values() if b.get("age_hours") is not None]
        newest = min(dated_jobs, key=lambda b: b["age_hours"])["age_human"] if dated_jobs else None
        clauses = [f"All {total} borg job(s) succeeded on schedule."]
        if newest:
            clauses.append(f"Newest snapshot {newest} ago.")
        known_days = [
            c.get("days_left")
            for c in live_certs
            if c.get("days_left") is not None
        ]
        if known_days:
            clauses.append(f"{len(live_certs)} cert(s) live, soonest expiry in {min(known_days)}d.")
        elif live_certs:
            clauses.append(f"{len(live_certs)} cert(s) live.")
        detail = " ".join(clauses)

    return {"level": level, "title": title, "detail": detail}


def summarize_system_and_backups(enforced: dict | None = None) -> dict:
    enabled_jobs = enforced_value(enforced, "backup_jobs")
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_SYSTEM_AND_BACKUPS:
        return {"system": {}, "backups": {}, "available": False, "enabled_jobs": enabled_jobs}
    system = monitor.system.model_dump(mode="json") if monitor.system else {}
    system["hostname"] = socket.gethostname()
    scan_dt = None
    if monitor.timestamp:
        try:
            scan_dt = datetime.fromisoformat(monitor.timestamp)
        except ValueError:
            scan_dt = None
    if system.get("memory_summary"):
        system["memory"] = _parse_memory_summary(system["memory_summary"])
    if system.get("uptime"):
        system["uptime_parsed"] = _parse_uptime(system["uptime"], scan_dt)
    if system.get("recent_errors"):
        system["parsed_errors"] = [_parse_error_line(e) for e in system["recent_errors"]]
        system["diagnosis"] = _diagnose_errors(system["recent_errors"], system.get("recent_error_count"))

    now = datetime.now(timezone.utc)
    backups = {}
    for name, job in monitor.backups.items():
        b = job.model_dump(mode="json")
        # "last_run" (systemd's InactiveEnterTimestamp, see leela.check_backups()) is
        # when the job last *finished* -- while a run is currently in progress
        # (state == "activating"), this still correctly holds the previous completed run's
        # time, since InactiveEnterTimestamp only updates on the *next* completion. No
        # special-casing needed here for that case.
        last_run_dt = _parse_systemd_local_time(b.get("last_run"))
        next_run_dt = _parse_systemd_local_time(b.get("next_run"))
        cadence_hours = b.get("cadence_hours") or _BACKUP_CADENCE_FALLBACK.get(name, 24)
        b["cadence_hours"] = cadence_hours  # write the resolved fallback back for the template
        age_hours = (now - last_run_dt).total_seconds() / 3600 if last_run_dt else None
        b["age_hours"] = age_hours
        b["age_human"] = _format_age_human(age_hours) if age_hours is not None else "never"
        # next_run's absence of a value (e.g. "n/a") is a real "not armed" signal: systemd's NextElapseUSecRealtime is
        # always forward-looking *as of scan time*, so a parsed value reading as "in the past" by render time just means the
        # snapshot is a few hours stale, not that the real timer disarmed -- presence alone is the right signal. (Until 5.0 a
        # scan with no next_run key at all, from before Leela recorded it, read as "unknown"; every scan since carries it.)
        timer_armed = next_run_dt is not None
        b["timer_armed"] = timer_armed
        if next_run_dt:
            b["next_human"] = _format_countdown_human(next_run_dt, now)
        else:
            b["next_human"] = "timer not armed"
        b["window_pct"] = min(round(age_hours / cadence_hours * 100), 100) if age_hours is not None else 0
        window_label = _format_backup_window(cadence_hours)
        if age_hours is None:
            b["window_caption"] = "backup age unavailable"
        elif age_hours <= cadence_hours:
            b["window_caption"] = f"{b['window_pct']}% through the {window_label} window"
        else:
            b["window_caption"] = f"{_format_age_human(age_hours - cadence_hours)} past its {window_label} window"
        b["freshness"] = _job_freshness(age_hours, cadence_hours, b.get("result", "unknown"), timer_armed)
        backups[name] = b

    return {
        "system": system,
        "backups": backups,
        "enabled_jobs": enabled_jobs,
        "available": True,
        "verdict": _backup_verdict(backups, [c.model_dump(mode="json") for c in monitor.certs]),
    }


def summarize_certs() -> dict:
    """check_certs() already encodes its own not-available states inline (a dead
    acme.json returns [{"error": ...}], an empty one [{"note": ...}]) -- this only
    gates on scan mode, same as summarize_system_and_backups(), since certs are only
    collected on a full scan."""
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_SYSTEM_AND_BACKUPS:
        return {"list": [], "available": False}
    return {"list": [c.model_dump(mode="json") for c in monitor.certs], "available": True}


_OVERVIEW_LEVEL_RANK = {"none": -1, "ok": 0, "warn": 1, "high": 2, "crit": 3}
# Both tables are DATA-CONTRACT.md's status mapping, not a second opinion on it. "expiring"
# is crit there (the LED even pulses); calling it "high" on the Overview would have made the
# tile read less severe than the Backups tab it summarises.
_BACKUP_FRESHNESS_LEVEL = {"fresh": "ok", "stale": "warn", "overdue": "crit", "failed": "crit"}
_CERT_TIER_LEVEL = {"valid": "ok", "renew_soon": "warn", "expiring": "crit", "expired": "crit"}


def summarize_adguard(adguard: dict) -> dict:
    """One shaping of AdGuard's three raw counters, used by both the Network strip and the
    Overview tile. A fresh AdGuard reports zero queries, so the percentage is guarded here
    rather than in two templates that would each have to remember to."""
    if not adguard.get("available"):
        return {"available": False, "configured": bool(adguard.get("configured")),
                "queries": "—", "blocked": "—", "blocked_pct": "—",
                "allowed_pct": 0, "avg_ms": "—"}
    queries = adguard.get("num_dns_queries") or 0
    blocked = adguard.get("num_blocked_filtering") or 0
    blocked_pct = round(blocked / queries * 100, 1) if queries else 0
    avg = adguard.get("avg_processing_time")
    return {
        "available": True, "configured": True,
        "queries": f"{queries:,}", "blocked": f"{blocked:,}",
        "blocked_pct": blocked_pct, "allowed_pct": round(100 - blocked_pct, 1),
        "avg_ms": round(avg * 1000) if isinstance(avg, (int, float)) else "—",
    }


def _hull_hero(total_findings: int, pending: int, plans_known: bool) -> str:
    if total_findings:
        return f"{total_findings} FINDING{'' if total_findings == 1 else 'S'}"
    if pending:
        return f"{pending} NEED{'S' if pending == 1 else ''} YOU"
    return "ALL NOMINAL" if plans_known else "NO FINDINGS"


def _cert_tier_level(cert: dict) -> str:
    """An error row from check_certs() carries kind="error" and no tier at all; it is a
    certificate we could not read, which is a crit, not a shrug."""
    if cert.get("kind") == "error" or cert.get("error"):
        return "crit"
    return _CERT_TIER_LEVEL.get(cert.get("tier"), "warn")


def _overview_worst(*levels: str) -> str:
    return max(levels, key=lambda level: _OVERVIEW_LEVEL_RANK.get(level, -1), default="none")


def summarize_overview_tiles(ctx: dict, routers: dict, adguard: dict) -> dict:
    """Collapse existing dashboard summaries into the five above-the-fold readouts.

    ``routers`` and ``adguard`` are explicit arguments because they are live route
    inputs.  This function only shapes values already collected by its caller.
    """
    mode = ctx.get("health", {}).get("last_scan_mode") or "?"
    tiles = {}

    containers = ctx.get("containers", {})
    services = ctx.get("services", {})
    if not containers.get("available"):
        tiles["fleet"] = {
            "level": "none", "hero": "—", "sub": f"mode {mode} did not collect containers",
            "note": "containers ›", "total": 0, "cells": [],
        }
    else:
        # Two things this tile must not do. It must not vanish after a "status" scan, which
        # collects containers but not stack completeness -- only the stack count in the corner
        # depends on services. And it must not go amber for PAUSED_CONTAINERS, which are
        # stopped on purpose and are not counted as unhealthy, or "85 of 85 healthy" renders
        # as a warning about itself.
        level = "crit" if containers.get("down") else "warn" if containers.get("degraded") else "ok"
        tiles["fleet"] = {
            "level": level, "hero": str(containers.get("healthy", 0)),
            "sub": f"/ {containers.get('total', 0)} healthy",
            "note": f"{services.get('total_stacks', 0)} stacks" if services.get("available") else "stacks —",
            "total": containers.get("total", 0), "cells": containers.get("cells", []),
        }
    # Every host's containers in one count (operator, rc14.11): this host's plus the other hosts read now; the line under it says
    # how many of them are elsewhere and which hosts are not counted.
    remote = ctx.get("remote_hosts")
    if remote and remote.get("hosts") and containers.get("available"):
        rank = {"ok": 0, "warn": 1, "crit": 2}
        remote_level = "crit" if "down" in remote.get("cells", []) else "warn" if remote.get("problems") else "ok"
        fleet = tiles["fleet"]
        total = containers.get("total", 0) + remote["containers"]
        fleet.update(hero=str(containers.get("healthy", 0) + remote["containers"] - remote["problems"]),
                     sub=f"/ {total} healthy", total=total, cells=list(fleet.get("cells", [])) + list(remote.get("cells", [])),
                     level=max(fleet["level"], remote_level, key=lambda v: rank.get(v, 0)))
    tiles["fleet"]["remote"] = remote_hosts_line(remote, summed=bool(containers.get("available")))

    findings = ctx.get("findings", {})
    # Approvals live in core's store, not in the run-status file: pending_plan_id was the
    # retired shell planner's signal and is now always null. The route supplies the real count
    # from proposal.list_pending and leaves the key absent when core could not be reached --
    # which makes the plan count unknown, never zero, and never takes the findings with it.
    pending = ctx.get("pending_approvals")
    plans_known = isinstance(pending, int)
    pending = pending if plans_known else 0
    if not findings.get("available"):
        # Findings and approvals come from different places. An approval genuinely waiting for
        # the operator is the most actionable thing this tile can carry, so a missing findings
        # snapshot must not swallow it -- the CRIT/HIGH pills go to "?" instead of pretending
        # to be zero.
        tiles["hull"] = {
            "level": "warn" if pending else "none",
            "hero": _hull_hero(0, pending, plans_known) if pending else "—",
            "sub": f"mode {mode} has no findings analysis",
            "note": "actions ›", "critical": "?", "high": "?",
            "plans": pending if plans_known else "?",
            "show_pills": bool(pending),
        }
    else:
        counts = findings.get("counts", {})
        # Not sum(counts.values()): summarize_findings() deliberately keeps a finding with an
        # unrecognised severity in "top" rather than hiding it, and it lands in none of the four
        # buckets. Counting only the buckets turned such a finding into ALL NOMINAL while Hull
        # Diagnostics was displaying it.
        counted = sum(counts.values())
        total_findings = max(len(findings.get("list", [])), counted)
        unknown_severity = total_findings - counted
        if counts.get("critical"):
            level = "crit"
        elif counts.get("high") or unknown_severity > 0:
            level = "high"
        elif counts.get("medium") or counts.get("low") or pending:
            level = "warn"
        else:
            level = "ok"
        tiles["hull"] = {
            "level": level,
            # "ALL NOMINAL" is a claim about the whole hull. With core unreachable we only know
            # the findings are clean, so say exactly that and let the PLANS pill show "?" --
            # overclaiming here is how an operator stops reading the tile. And with no findings
            # but approvals waiting, the thing that wants you is the approval, not a "0".
            "hero": _hull_hero(total_findings, pending, plans_known),
            "sub": f"{counts.get('critical', 0)} CRIT · {counts.get('high', 0)} HIGH · {pending} NEED YOU",
            "note": "actions ›", "critical": counts.get("critical", 0),
            "high": counts.get("high", 0), "plans": pending if plans_known else "?",
            "show_pills": True,
        }

    system_and_backups = ctx.get("system_and_backups", {})
    certs = ctx.get("certs", {})
    backups = system_and_backups.get("backups", {}) if system_and_backups.get("available") else {}
    # The hero is the newest snapshot, but the LEVEL is the worst job on the host. Reading
    # severity off one job is how a failed daily hides behind a fresh weekly -- the Backups
    # tab's own verdict already takes the worst, and the tile has to agree with it.
    newest = min(
        (job for job in backups.values() if isinstance(job, dict)),
        key=lambda job: job.get("age_hours") if isinstance(job.get("age_hours"), (int, float)) else float("inf"),
        default=None,
    )
    # Jobs and certificates are separate sensors and fail separately -- the same shape as
    # traefik/adguard above and uptime/memory below. Requiring both meant an unreadable cert
    # list could hide a failed backup, which is the one thing this tile exists to show.
    live_certs = [c for c in certs.get("list", []) if not c.get("note")] if certs.get("available") else []
    cert_levels = [_cert_tier_level(cert) for cert in live_certs]
    known_days = [
        c.get("days_left") for c in live_certs
        if c.get("days_left") is not None
    ]
    soonest = min(known_days) if known_days else None
    if newest is None:
        # No borg job observed at all. _backup_verdict() calls that unknown, and a valid
        # certificate must not promote a backup blind spot to green -- the certs are real
        # information, so they still render, but they are not evidence about backups.
        tiles["backups"] = {
            "level": "none", "hero": "—",
            "sub": f"mode {mode} did not collect backups",
            "note": "backups ›", "next": "—",
            "cert_count": len(live_certs) if certs.get("available") else "—",
            "soonest": f"{soonest}d" if soonest is not None else "—",
        }
    else:
        job_levels = [
            _BACKUP_FRESHNESS_LEVEL.get(job.get("freshness"), "warn")
            for job in backups.values() if isinstance(job, dict)
        ]
        level = _overview_worst(*job_levels, *cert_levels)
        # systemd stamps the completion time even when the run produced nothing, so for a
        # failed job age_human is "since we last tried", not "since we last had a backup".
        # The Backups tab already makes that distinction; the tile has to as well.
        tiles["backups"] = {
            "level": level, "hero": newest.get("age_human") or "—",
            "sub": "since last attempt" if newest.get("freshness") == "failed" else "since snapshot",
            "note": "backups ›", "next": newest.get("next_human") or "—",
            "cert_count": len(live_certs) if certs.get("available") else "—",
            "soonest": f"{soonest}d" if soonest is not None else "—",
        }

    # AdGuard is an optional component: plenty of installs never run it, and it can be down
    # while Traefik is fine. Its absence may grey out its own two numbers, never the router
    # count -- a disabled router must not be replaced by a neutral "unavailable" tile.
    router_list = routers.get("routers", []) if routers.get("available") else []
    # "0 of 0 routers up" is not a healthy fleet, it is no observation. Traefik answering with
    # an empty list is the Network tab's "No routers reported", not an all-clear.
    if not routers.get("available") or not router_list:
        tiles["network"] = {
            "level": "none", "hero": "—",
            "sub": "no routers reported" if routers.get("available") else "traefik api unreachable",
            "note": "network ›", "detail": "", "blocked_pct": "—", "avg_ms": "—",
        }
    else:
        routers_up = sum(router.get("status") == "enabled" for router in router_list)
        router_level = "ok" if routers_up == len(router_list) else "crit"
        stats = summarize_adguard(adguard)
        if stats["available"]:
            detail = f'adguard {stats["blocked_pct"]}% blocked · {stats["avg_ms"]}ms'
        else:
            detail = "adguard not configured" if not stats["configured"] else "adguard unavailable"
        tiles["network"] = {
            "level": router_level, "hero": str(routers_up), "sub": "routers up",
            "note": "network ›", "detail": detail,
            "blocked_pct": stats["blocked_pct"], "avg_ms": stats["avg_ms"],
        }

    if not system_and_backups.get("available"):
        tiles["system"] = {
            "level": "none", "hero": "—", "sub": f"mode {mode} did not collect system data",
            "note": "up —", "load5": "—", "load15": "—", "memory": {}, "show_memory": False,
        }
    else:
        # `uptime` and `free -h` are separately parsed outputs and fail separately. Gating the
        # tile's level on both meant an unparseable uptime line quietly hid a 94%-full memory
        # bar behind "no system metrics" -- the one number on this tile worth an alarm.
        # This reads the context dict summarize_system_and_backups() builds, not the scan:
        # the scan's system section is typed, but the parsed fields added to it here are
        # not, and a context built elsewhere (the design harness) can carry the raw
        # `free -h` line where the parsed dict belongs. `.get` on a str is an
        # AttributeError -- a 500 on the dashboard's main page, which this module's whole
        # contract is that it never does.
        system = system_and_backups.get("system", {})
        system = system if isinstance(system, dict) else {}
        uptime = system.get("uptime_parsed")
        uptime = uptime if isinstance(uptime, dict) else {}
        memory = system.get("memory")
        memory = memory if isinstance(memory, dict) else {}
        memory_pct = memory.get("used_pct")
        show_memory = isinstance(memory_pct, (int, float))
        if not show_memory:
            level = "none"
        elif memory_pct >= 90:
            level = "crit"
        elif memory_pct >= 80:
            level = "high"
        elif memory_pct >= 70:
            level = "warn"
        else:
            level = "ok"
        tiles["system"] = {
            "level": level, "hero": uptime.get("load1") or "—",
            "sub": "load" if uptime else "load unreadable",
            "note": f"up {uptime.get('up_human') or '—'}",
            "load5": uptime.get("load5") or "—", "load15": uptime.get("load15") or "—",
            "memory": memory, "show_memory": show_memory,
        }

    return tiles


def build_professor_lines(ctx: dict) -> dict:
    """"Ship's Computer" sidebar copy -- one line per tab, plus overrides for the
    scanning and plan-approved states, all generated from the real ctx dict rather
    than the design mockup's hardcoded flavor text. Takes the fully-merged ctx
    (after scruffy.py has added "traefik"/"adguard") since the Network tab's
    line needs live data build_dashboard_context() itself never fetches."""
    containers = ctx["containers"]
    findings = ctx["findings"]
    system_and_backups = ctx["system_and_backups"]
    traefik = ctx["traefik"]
    adguard = ctx["adguard"]
    health = ctx["health"]
    pipeline_status = ctx["pipeline_status"]

    scanning = pipeline_status["state"] == "running"
    last_scan_mode = health.get("last_scan_mode") or "?"

    # Overview: the whole fleet, as the FLEET tile counts it (rc14.12, operator): this host's containers plus the other hosts
    # read now. A host that is not reading is said, never counted as zero.
    remote = ctx.get("remote_hosts") or {}
    cells = remote.get("cells") or []
    other = remote.get("hosts", 0) if containers["available"] else 0
    total = containers["total"] + (remote.get("containers", 0) if other else 0)
    healthy = containers["healthy"] + ((remote.get("containers", 0) - remote.get("problems", 0)) if other else 0)
    down = containers["down"] + (cells.count("down") if other else 0)
    degraded = containers["degraded"] + (cells.count("degraded") if other else 0)
    tiles = ctx.get("stack_tiles")
    if tiles and containers["available"] and (ctx.get("services") or {}).get("available"):
        # 5.1, one number per fact: the same running / expected as the Containers number and the stack cards (a container
        # that finished on purpose is neither up nor missing).
        healthy, total = sum(t["up"] for t in tiles), sum(t.get("expected", t["total"]) for t in tiles)
    where = f" across {1 + other} hosts" if other else ""
    unread = remote.get("unknown", 0)
    tail = (f" ({unread} host{'s' if unread != 1 else ''} not reading, not counted.)" if unread else "")
    if not containers["available"]:
        overview = (
            "I haven't the faintest idea how the fleet's doing — the last scan "
            f"(mode: {last_scan_mode}) didn't collect container data."
        )
    elif down:
        overview = (
            f"Bad news, everyone. {down} of {total} containers{where} are down. "
            "Check NEEDS YOU before I have an aneurysm."
        )
    elif findings["counts"]["critical"] or findings["counts"]["high"]:
        n = findings["counts"]["critical"] + findings["counts"]["high"]
        overview = (
            f"{healthy} of {total} containers{where} are up, "
            f"but {n} finding(s) need real attention. Don't make me say it twice."
        )
    elif sum(findings["counts"].values()):
        n = sum(findings["counts"].values())
        overview = (
            f"Good news, everyone! {healthy} of {total} containers{where} are alive and well. "
            f"There's {n} nagging thing worth a look, mind you."
        )
    elif degraded:
        overview = (
            f"{healthy} of {total} containers{where} are up, but "
            f"{degraded} {'is' if degraded == 1 else 'are'} "
            "running with a shaky healthcheck. Not a crisis, but don't ignore it."
        )
    else:
        overview = (
            f"Good news, everyone! All {total} of {total} containers{where} are alive and well — a personal best."
        )
    overview += tail

    # Hosts (rc14.12): the other machines, by Core's own SSH reading.
    if not remote:
        hosts = "Just this ship. Add the others under multi_host and I'll keep an eye on them too."
    elif remote.get("hosts") or remote.get("unknown"):
        hosts = (f"{remote.get('hosts', 0)} other host{'s' if remote.get('hosts', 0) != 1 else ''} reading, "
                 f"{remote.get('containers', 0)} containers between them"
                 + (f", {remote['problems']} with a problem" if remote.get("problems") else "")
                 + (f"; {unread} not answering. I read them; I don't touch them." if unread else ". I read them; I don't touch them."))
    else:
        hosts = "The other hosts have nothing to report yet."

    # Backups
    if not system_and_backups["available"]:
        backups = (
            f"Backups? Oh, my. The last scan ran in '{last_scan_mode}' mode, so "
            "I've collected precisely nothing. A full scan will fix that."
        )
    else:
        # freshness (computed in summarize_system_and_backups(), same worst-signal-wins
        # logic as the Backups tab's verdict banner) rather than raw result -- a job that
        # reported "success" but is stale/overdue/unarmed shouldn't get a clean bill of
        # health here while the tab itself is showing DATA AGING/AT RISK.
        jobs = system_and_backups["backups"]
        failed = [name for name, b in jobs.items() if b.get("freshness") == "failed"]
        aging = [name for name, b in jobs.items() if b.get("freshness") in ("stale", "overdue")]
        if failed:
            backups = (
                f"{len(failed)} of {len(jobs)} backup job(s) didn't finish cleanly "
                f"({', '.join(failed)}). Not my finest hour, but at least I noticed."
            )
        elif aging:
            backups = (
                f"{len(aging)} of {len(jobs)} backup job(s) succeeded but are running "
                f"behind schedule ({', '.join(aging)}). Not failed, but don't get comfortable."
            )
        elif jobs:
            backups = f"All {len(jobs)} backup job(s) reporting success. Borg's doing its job; I'm doing mine, which is worrying about it anyway."
        else:
            backups = "No backup jobs reported in this scan."

    # Network
    if traefik["available"]:
        not_enabled = [r for r in traefik["routers"] if r.get("status") != "enabled"]
        if not_enabled:
            network = (
                f"{len(not_enabled)} of {len(traefik['routers'])} router(s) aren't reporting "
                "enabled. Traefik's plumbing has sprung a leak somewhere."
            )
        else:
            network = (
                f"{len(traefik['routers'])} router(s), all reported enabled. Traefik is "
                "my second-favourite plumbing — right after the ship's coolant loop."
            )
        forwarded = sum(1 for r in traefik["routers"] if str(r.get("name", "")).startswith("pe-") and str(r.get("name", "")).endswith("@file"))
        if forwarded:
            network += f" {forwarded} of them I wrote myself, for containers on the other hosts."
    else:
        network = "Traefik's API isn't answering on :8079. Either it's down or having a moment — I can't tell which from here."
    if adguard.get("configured") and adguard.get("available"):
        network += (
            f" AdGuard's blocked {adguard.get('num_blocked_filtering', '?')} of "
            f"{adguard.get('num_dns_queries', '?')} queries, for what it's worth."
        )

    # Missions: where a decision waits now that the Actions tab is gone (rc14.7.3)
    bot_handle = f"@{ctx['telegram_bot_username']}" if ctx.get("telegram_bot_username") else "your Telegram bot"
    missions = (
        "Anything that wants your say waits under Missions, NEEDS YOU, or over Telegram on "
        f"{bot_handle}. Good news: nothing has exploded yet."
    )

    lines = {"overview": overview, "hosts": hosts, "backups": backups, "network": network, "missions": missions}

    if scanning:
        override = "Scanning the entire ship! Hold your hydrogen — this'll only take a moment, unless it takes several."
        lines = {k: override for k in lines}
    return lines


_SERVICE_LEVEL_RANK = {"crit": 0, "warn": 1, "idle": 2, "ok": 3}
_SERVICE_LEVEL_WORD = {"crit": "down", "warn": "degraded", "idle": "paused", "ok": ""}


def _service_component_level(status: str, state: str, *, multi: bool) -> str:
    """Collapse one observed container state into the Overview card vocabulary.

    A service can have several comma-joined container observations.  Explicit state
    suffixes let each component retain its own meaning even though Leela stores only
    the service's aggregate (worst) status alongside them.
    """
    normalized = state.strip().lower()
    if normalized.startswith("running"):
        # With a comma-joined observation, the aggregate status belongs to the
        # service, so use each component's explicit suffix to avoid painting a
        # healthy replica with its failed sibling's status.
        if multi:
            if "(healthy)" in normalized or normalized == "running":
                return "ok"
            if "(starting)" in normalized or "(unhealthy)" in normalized:
                return "warn"
        return "ok" if status == "healthy" else "warn"
    if status == "healthy":
        return "idle"
    if status == "unknown":
        return "warn"
    return "crit"


def _service_member(service: str, detail: ServiceObservation) -> dict:
    service_name = service
    status = detail.status
    state = detail.state
    components = state.split(",") if state else [""]
    levels = [
        _service_component_level(status, component, multi=len(components) > 1)
        for component in components
    ]
    level = min(levels, key=_SERVICE_LEVEL_RANK.get)
    word = "starting" if level == "warn" and status == "unknown" else _SERVICE_LEVEL_WORD[level]
    return {
        "service": service_name,
        "level": level,
        "word": word,
        "state": state,
        # Recorded by scans since v2.2; older snapshots have none, and their members simply
        # show no launch links until the next full scan.
        "container": detail.container or None,
    }


def summarize_services() -> dict:
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_STACK_COMPLETENESS:
        return {
            "available": False, "stacks": [], "total_stacks": 0,
            "up": 0, "total": 0, "attention": 0,
        }

    stacks = []
    for row in monitor.stack_completeness:
        name = row.stack
        members = [_service_member(service, detail) for service, detail in row.services.items()]
        members.sort(key=lambda member: (
            _SERVICE_LEVEL_RANK[member["level"]], member["service"]
        ))

        if row.status == "unknown" and not members:
            level = "warn"
            note = "state unreadable"
        else:
            level = min(
                (member["level"] for member in members),
                key=_SERVICE_LEVEL_RANK.get,
                default="ok",
            )
            note = " · ".join(
                f'{member["service"]} {member["word"]}'
                for member in members if member["level"] != "ok"
            )
        stacks.append({
            "name": name,
            "up": sum(member["level"] == "ok" for member in members),
            "total": len(members),
            "level": level,
            "note": note,
            "members": members,
        })

    stacks.sort(key=lambda stack: (
        _SERVICE_LEVEL_RANK[stack["level"]], -stack["total"], stack["name"]
    ))
    return {
        "available": True,
        "stacks": stacks,
        "total_stacks": len(stacks),
        "up": sum(stack["up"] for stack in stacks),
        "total": sum(stack["total"] for stack in stacks),
        "attention": sum(stack["level"] != "ok" for stack in stacks),
    }


def split_links(urls) -> dict:
    """A container's launch links as the drawer and detail header use them: LAN first."""
    urls = [u for u in urls or [] if isinstance(u, dict) and isinstance(u.get("href"), str)]
    lan = next((u["href"] for u in urls if u.get("zone") == "lan"), None)
    web = next((u["href"] for u in urls if u.get("zone") != "lan"), None)
    primary = lan or web
    return {"lan": lan, "web": web, "launchable": primary is not None,
            "host": primary.split("://", 1)[-1] if primary else None}


def attach_launch_links(services: dict, launch_urls: dict, widget_containers=frozenset(),
                        icons=None) -> None:
    """Fold launch links (keyed by container) onto the Services panel's stacks and members.

    `widget_containers` are the containers whose image a widget file names -- the drawer's ◉
    hint. It is a hint: whether a widget actually answers (and gets a key) is decided when the
    detail view asks, by core, against the image's provenance.

    `icons` maps a container to an icon slug. A member with no entry renders a monogram, which
    is the normal outcome for 26 of this host's 85 containers, not a failure.
    """
    icons = icons or {}
    total = 0
    for stack in services.get("stacks", []):
        count = 0
        for member in stack.get("members", []):
            links = split_links(launch_urls.get(member.get("container")) if member.get("container") else None)
            member.update(links)
            member["widget"] = member.get("container") in widget_containers
            member["icon"] = icons.get(member.get("container"))
            # Always present, so a row that never gets an icon still fills the same frame and
            # the column of names stays aligned.
            member["mono"] = icon_monogram(member.get("service") or "")
            # 3B: UPDATE (a card) for every service PE may update: not network-guarded, except AdGuard (as `/update`).
            stack_name, service_name = str(stack.get("name") or ""), str(member.get("service") or "")
            member["updatable"] = bool(service_name) and (
                not actions.is_network_guarded(stack_name, service_name)
                or actions.guarded_update_allowed(stack_name, service_name))
            count += links["launchable"]
        stack["launchable"] = count
        # Whether `compose.down_stack` is even the right action here. An ingress stack (the
        # one carrying Traefik and AdGuard) must go down through compose.down_ingress, which
        # is R3 and which the drawer does not offer -- so its DOWN button could only ever
        # return a refusal. Asked of core's own rule rather than restated in the template.
        stack["ingress"] = is_ingress_stack(str(stack.get("name") or ""))
        total += count
    services["launchable"] = total


def container_for(stack: str, service: str) -> str | None:
    """The container behind stack/service, as the last full scan recorded it."""
    monitor = load_monitor()
    if not monitor:
        return None
    for row in monitor.stack_completeness:
        if row.stack == stack:
            detail = row.services.get(service)
            return (detail.container or None) if detail else None
    return None


def container_images() -> dict:
    """{container: image} from the last scan that collected containers."""
    monitor = load_monitor()
    if not monitor or monitor.mode not in _MODES_WITH_CONTAINERS:
        return {}
    return {c.name: c.image for c in monitor.containers if c.name}


def build_dashboard_context(enforced: dict | None = None, core=None) -> dict:
    """Single entry point the Flask route calls. `enforced` is core's config.enforced answer,
    or None to fall back to this process's own import (see enforced_value). `core` lets the
    pipeline status come from Core's own view (`summarize_pipeline_status`)."""
    ctx = {
        "health": summarize_health(enforced),
        "findings": summarize_findings(),
        "pipeline_status": summarize_pipeline_status(core),
        "containers": summarize_containers(enforced),
        "stack_completeness": summarize_stack_completeness(),
        "services": summarize_services(),
        "disk": summarize_disk(),
        "system_and_backups": summarize_system_and_backups(enforced),
        "certs": summarize_certs(),
        "remote_hosts": summarize_remote_hosts(),
        "remote_stacks": summarize_remote_stacks(),
    }
    ctx["stack_tiles"] = stack_tiles(ctx["services"], ctx["remote_stacks"])
    # The header counts every tile in the grid it heads: a crit tile from another host is never under "ATTENTION 0".
    ctx["stack_attention"] = sum(1 for tile in ctx["stack_tiles"] if tile["level"] in ("crit", "warn"))
    # Live network values are intentionally unavailable here; the route replaces
    # these placeholders after its explicit Traefik/AdGuard fetches.
    ctx["overview_tiles"] = summarize_overview_tiles(
        ctx, {"available": False, "routers": []}, {"available": False}
    )
    return ctx


# ── 5.1: the bridge (docs/designs/v5.1-overview-bridge.md) ─────────────────────────────────────────────────────────────────
# One number per fact: a container that is not running on purpose (exited 0, or paused by config: the `idle` level) is not
# expected to run, so it is neither "up" nor missing. The stack card, the host row and the Containers number all count this way.

def tally_stack(stack: dict) -> dict:
    """Add `idle` and `expected` to a stack card and judge its level by the members expected to run. A stack whose members are
    all idle stays `idle`. Changes the dict in place (the drawer templates read the same one) and returns it."""
    members = stack.get("members") or []
    idle = sum(1 for m in members if m.get("level") == "idle")
    stack["idle"] = idle
    stack["expected"] = max(stack.get("total", len(members)) - idle, 0)
    running = [m["level"] for m in members if m.get("level") != "idle"]
    if running:
        stack["level"] = min(running, key=_SERVICE_LEVEL_RANK.get)
    return stack


def ago(when, now: float | None = None, *, suffix: bool = True) -> str:
    """'just now', '4 min ago', '3 h ago', '2 days ago' (or 'in 3 h' ahead) for an epoch, an ISO time or a datetime; '' when unreadable.
    `suffix=False` gives the age alone ('2 days')."""
    if isinstance(when, datetime):
        stamp = when.timestamp() if when.tzinfo else when.replace(tzinfo=timezone.utc).timestamp()
    elif isinstance(when, (int, float)) and not isinstance(when, bool):
        stamp = float(when)
    elif isinstance(when, str) and when.strip():
        try:
            parsed = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
        except ValueError:
            return ""
        stamp = parsed.timestamp() if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc).timestamp()
    else:
        return ""
    delta = (time.time() if now is None else now) - stamp
    future, seconds = delta < -60, abs(delta)          # a minute of clock skew is "just now", not "in 0 min"
    if seconds < 60 or (delta < 0 and not future):
        return "just now" if suffix else "under a minute"
    if seconds < 3600:
        text = f"{int(seconds // 60)} min"
    elif seconds < 48 * 3600:
        text = f"{int(seconds // 3600)} h"
    else:
        text = f"{int(seconds // 86400)} days"
    if not suffix:
        return text
    return f"in {text}" if future else f"{text} ago"


def _host_cards(fleet) -> list:
    """The configured hosts: this host first, then the hosts PE reads, then link-only entries (PE does not read them)."""
    cards = [c for c in (getattr(fleet, "cards", None) or []) if c.configured]
    return sorted(cards, key=lambda c: (c.source == "link", c.source != "local", c.name.lower()))


def _pct(value):
    return None if value is None else max(0, min(100, round(value)))


def _bar_level(pct) -> str:
    return "none" if pct is None else "crit" if pct >= 90 else "warn" if pct >= 70 else "ok"


def _why_silent(card) -> dict:
    """What the old Hosts page said for a host PE cannot read now: a badge from the typed cause (never from the reason's
    wording), one line, and what to check."""
    check = f"Check: ssh {card.ssh} docker info, as the PE user on this host." if card.ssh else ""
    if card.source == "local":
        return {"badge": "THIS HOST", "title": "Core has not read this host's figures recently.",
                "check": "Check: casa-planetexpress is running."}
    if card.problem == "this_host":
        return {"badge": "THIS HOST", "title": "This alias reaches PE's own Docker engine.",
                "check": "Remove this entry from multi_host.hosts: this host is on Overview."}
    if card.problem == "not_trying":
        return {"badge": "NOT COLLECTING", "title": "Core is not reading the other hosts.",
                "check": "Check: casa-planetexpress is running."}
    if card.liveness.cause == "not_permitted":
        return {"badge": "NOT PERMITTED", "title": "The host refused PE's SSH key or its Docker.", "check": check}
    return {"badge": "NO CONTACT", "title": "Core cannot read this host over SSH.", "check": check}


def summarize_hosts_table(fleet, tiles: list, *, now: float | None = None, local_read: bool = True) -> list[dict] | None:
    """One row per host for Overview: figures, the stacks' tally on that host, and its status in words. A link-only entry
    gets a row that says PE does not read it (state `link`); it is never counted as a host that failed to report.
    `local_read` False (the last scan was status or updates) says this host's stacks were not read, never "Healthy".
    None when the hosts could not be read at all, which is not the same as none configured."""
    if fleet is None:
        return None
    now = time.time() if now is None else now
    rows = []
    for card in _host_cards(fleet):
        local, link_only = card.source == "local", card.source == "link"
        stacks = [] if link_only else [t for t in tiles if (not t.get("remote") if local else t.get("ssh") == card.ssh)]
        metrics = card.metrics
        age = card.liveness.age if isinstance(card.liveness.age, (int, float)) else None
        row = {
            "key": "host:" + ("local" if local else (card.ssh or card.id)), "name": card.name, "local": local, "card": card,
            "link": card.link, "state": "link" if link_only else card.liveness.state,
            "docker": not link_only and (bool(card.docker) or local),
            "cpu": _pct(getattr(metrics, "cpu_pct", None)), "mem": _pct(getattr(metrics, "mem_pct", None)),
            "disk": _pct(getattr(metrics, "disk_pct", None)),
            "mem_used": getattr(metrics, "mem_used_gib", None), "mem_total": getattr(metrics, "mem_total_gib", None),
            "disk_used": getattr(metrics, "disk_used_gib", None), "disk_total": getattr(metrics, "disk_total_gib", None),
            "load": (metrics.load[0] if metrics is not None and getattr(metrics, "load", None) else None),
            "running": sum(t["up"] for t in stacks), "expected": sum(t.get("expected", t["total"]) for t in stacks),
            "idle": sum(t.get("idle", 0) for t in stacks), "stacks": len(stacks),
            "read_at": None if age is None else now - age, "why": None,
        }
        for k in ("cpu", "mem", "disk"):
            row[k + "_level"] = _bar_level(row[k])
        trouble = [t for t in stacks if t["level"] in ("crit", "warn")]
        if link_only:
            row["status"], row["level"] = "Link only · PE does not read this host", "none"
        elif card.liveness.state != "current":
            since = row["read_at"]
            row["status"] = "not reporting" + (
                f" since {datetime.fromtimestamp(since, tz=timezone.utc).astimezone().strftime('%H:%M')}" if since else "")
            row["level"] = "crit"
            row["why"] = _why_silent(card)
        elif trouble:
            row["status"] = " · ".join(f"{t['name']} {t['up']}/{t.get('expected', t['total'])}" for t in trouble[:2]) + \
                ("" if len(trouble) <= 2 else f" · +{len(trouble) - 2}")
            row["level"] = "crit" if any(t["level"] == "crit" for t in trouble) else "warn"
        elif local and not local_read:
            row["status"], row["level"] = "Stacks not read by the last scan · a full scan reads them", "warn"
            row["running"] = row["expected"] = row["idle"] = row["stacks"] = None
        else:
            row["status"] = "Healthy" if row["docker"] else "No Docker · metrics only"
            row["level"] = "ok"
        rows.append(row)
    return rows


def summarize_bridge_numbers(ctx: dict, hosts: list[dict], tiles_out: dict) -> dict:
    """The four numbers at the top of Overview, each with one line of words."""
    out = {}
    unreadable = hosts is None
    hosts = [h for h in hosts or [] if h["state"] != "link"]
    reading = [h for h in hosts if h["state"] == "current"]
    silent = [h["name"] for h in hosts if h["state"] != "current"]
    if unreadable:
        out["hosts"] = {"hero": "—", "of": "", "level": "warn", "words": "The hosts could not be read: see the dashboard log"}
    elif not hosts:
        out["hosts"] = {"hero": "—", "of": "", "level": "none",
                        "words": "No hosts configured: add them under multi_host in config.yaml"}
    else:
        out["hosts"] = {"hero": str(len(reading)), "of": str(len(hosts)), "level": "crit" if silent else "ok",
                        "words": "All reporting" if not silent else ", ".join(silent[:2]) + (f" +{len(silent) - 2}" if len(silent) > 2 else "")
                        + (" is not reporting" if len(silent) == 1 else " are not reporting")}
    tiles = ctx.get("stack_tiles") or []
    running, expected = sum(t["up"] for t in tiles), sum(t.get("expected", t["total"]) for t in tiles)
    idle = sum(t.get("idle", 0) for t in tiles)
    crit = [t for t in tiles if t["level"] == "crit"]
    warn = [t for t in tiles if t["level"] == "warn"]
    if crit or warn:
        worst = (crit or warn)[0]
        words = _trouble_words(worst)
        words += f" · +{len(crit) + len(warn) - 1} more" if len(crit) + len(warn) > 1 else ""
    else:
        words = "All up" + (f" · {idle} finished or paused on purpose" if idle else "")
    level = "crit" if crit else "warn" if warn else "ok"
    if tiles and not (ctx.get("services") or {}).get("available", True):
        # A scan that did not read this host's stacks (status, updates): the number is the other hosts' alone, and says so.
        words, level = "Other hosts only: the last scan did not read this host's stacks. " + words, "warn" if level == "ok" else level
    out["containers"] = {"hero": str(running), "of": str(expected), "words": words, "level": level, "available": bool(tiles)}
    backup = tiles_out.get("backups") or {}
    out["backups"] = {"hero": backup.get("hero", "—"), "level": backup.get("level", "none"),
                      "words": (backup.get("sub", "") + (f" · next {backup['next']}" if backup.get("next") not in (None, "", "—") else "")).strip(" ·")}
    candidates = []
    local_name = next((h["name"] for h in hosts if h["local"]), "this host")
    for d in (ctx.get("disk") or {}).get("list", []) if (ctx.get("disk") or {}).get("available") else []:
        if isinstance(d.get("used_pct"), (int, float)):
            candidates.append((round(d["used_pct"]), f"{d.get('mount', '?')} on {local_name}"))
    for h in hosts:
        if not h["local"] and h["state"] == "current" and h["disk"] is not None:
            candidates.append((h["disk"], f"/ on {h['name']}"))
    if candidates:
        pct, where = max(candidates)
        out["disk"] = {"hero": f"{pct}%", "words": where, "level": _bar_level(pct)}
    else:
        out["disk"] = {"hero": "—", "words": "no disk reading yet", "level": "none"}
    return out


def _trouble_words(t: dict) -> str:
    """'media: radarr down', 'arr4k on LAB: sonarr not healthy', or the summariser's own note when no member says why."""
    bad = [m for m in t.get("members") or [] if m.get("level") in ("crit", "warn")]
    where = f" on {t['host']}" if t.get("remote") else ""
    if not bad:
        return f"{t['name']}{where}: {t.get('note') or 'not all up'}"
    names = ", ".join((m.get("service") or m.get("name") or "?") for m in bad[:3]) + (f" +{len(bad) - 3}" if len(bad) > 3 else "")
    return f"{t['name']}{where}: {names} {'down' if t['level'] == 'crit' else 'not healthy'}"


def _incident_when(sev: str, group: list[dict], now) -> str:
    """'High incident · last seen 4 min ago · first seen 84 days ago': last seen says whether it is still happening."""
    last = max((i.get("last_seen") for i in group if isinstance(i.get("last_seen"), (int, float))), default=None)
    first = min((i.get("first_seen") for i in group if isinstance(i.get("first_seen"), (int, float))), default=None)
    if first is None:
        first = next((i.get("first_seen") for i in group if i.get("first_seen")), None)
    parts = [f"{sev.title() or 'Open'} incident"]
    if last is not None and ago(last, now):
        parts.append(f"last seen {ago(last, now)}")
    if ago(first, now):
        parts.append(f"first seen {ago(first, now)}")
    return " · ".join(parts)


INCIDENTS_UNREAD = object()      # Core was asked for the open incidents and did not answer: said, never read as "none"


def summarize_faults(ctx: dict, hosts: list[dict] | None, *, incidents=None, owners: dict | None = None,
                     now: float | None = None, repairs=None) -> list[dict]:
    """What is wrong right now, from what the dashboard already read: stacks with a member down or degraded, hosts not
    reporting, routers down, open incidents. Each item says what, why in one line, and where to act. Crit first.
    An incident about a container or host already listed here is not listed twice (review); `INCIDENTS_UNREAD` adds
    one item that says the incidents could not be read."""
    items = []
    hosts = hosts or []
    covered = set()                    # incident resources a stack or host item already says
    for t in ctx.get("stack_tiles") or []:
        if t["level"] not in ("crit", "warn"):
            continue
        bad = [m for m in t.get("members") or [] if m.get("level") in ("crit", "warn")]
        if bad and all(m.get("word") == "starting" for m in bad):
            # 5.2.1: still starting is not wrong yet. The tile says "starting"; Core looks again once the healthcheck has
            # had time, and a container still starting past its grace comes back here as a failing container incident.
            continue
        for m in t.get("members") or []:
            if t.get("remote") and t.get("ssh") and m.get("name"):
                covered.add(f"{t['ssh']}/{m['name']}")
            elif not t.get("remote") and m.get("container"):
                covered.add(m["container"])
        drawer = bool(t.get("members"))           # a stack with no readable members has no drawer to open (Codex)
        items.append({"kind": "stack", "level": t["level"], "title": _trouble_words(t),
                      "why": f"{t['up']} of {t.get('expected', t['total'])} up."
                      + (f" {t['note']}." if t.get("note") and not t.get("remote") else "")
                      + ("" if drawer else " Run a full scan to read its containers."),
                      "open": (t.get("key") or t["name"]) if drawer else None, "action": ("Open " + t["name"]) if drawer else None})
    silent = [h for h in hosts if h["state"] not in ("current", "link")]
    covered.update(h["key"].removeprefix("host:") for h in silent)
    idle = [h for h in silent if (h.get("why") or {}).get("badge") == "NOT COLLECTING"]
    if len(idle) > 1:
        # Core itself is not collecting: one cause, one item, not one per host.
        names = ", ".join(h["name"] for h in idle[:3]) + (f" +{len(idle) - 3}" if len(idle) > 3 else "")
        items.append({"kind": "host", "level": "crit", "title": f"Core is not reading the other hosts ({len(idle)})",
                      "why": f"{names}: nothing about them is live. Check: casa-planetexpress is running.",
                      "open": idle[0]["key"], "action": "Open " + idle[0]["name"]})
        silent = [h for h in silent if h not in idle]
    for h in silent:
        why = h.get("why") or {}
        items.append({"kind": "host", "level": "crit", "title": f"{h['name']} is {h['status']}",
                      "why": " ".join(x for x in (why.get("title"), why.get("check")) if x)
                      or "Nothing about it is live until it reports again.",
                      "open": h["key"], "action": "Open " + h["name"]})
    routers = (ctx.get("traefik") or {}).get("routers") or []
    if (ctx.get("traefik") or {}).get("available"):
        by_router = (owners or {}).get("routers") or {}
        stack_of = {m.get("container"): t.get("key") or t["name"] for t in ctx.get("stack_tiles") or [] if not t.get("remote")
                    for m in t.get("members") or [] if m.get("container")}
        for r in routers:
            if r.get("status") in ("enabled", "?"):
                continue
            short, _, provider = str(r.get("name", "?")).partition("@")
            container = by_router.get(short) if provider == "docker" else None
            stack = stack_of.get(container)
            items.append({"kind": "router", "level": "crit", "title": f"The route {short} is down",
                          "why": f"Traefik reports it as {r.get('status')}" + (f"; it belongs to {container}." if container else "."),
                          "open": stack, "tab": None if stack else "network",
                          "action": ("Open " + stack) if stack else "Show routes"})
    if incidents is INCIDENTS_UNREAD:
        items.append({"kind": "incident", "level": "warn", "title": "The open incidents could not be read",
                      "why": "Core did not answer; anything open is not counted here.",
                      "href": "/missions/needs-you#incident-panel", "action": "Show incidents"})
        incidents = None
    mounts: dict[str, list[dict]] = {}          # 5.1.1: one item per container for its unreadable folders, not one per folder
    # A failed repair is the item for the folders it tried; any other folder of that container is still its own fault (review).
    repaired = {f"{r.get('container')}:{p}" for r in repairs or [] if isinstance(r, dict) for p in r.get("paths") or []}
    for inc in incidents or []:
        if not isinstance(inc, dict) or inc.get("status", "open") != "open":
            continue
        if inc.get("kind") in ("container_health", "remote_container", "remote_host") and inc.get("resource") in covered:
            continue
        container, sep, _path = str(inc.get("resource") or "").partition(":")
        if inc.get("kind") == "nfs_mount" and sep and inc.get("resource") in repaired:
            continue                     # 5.2: its failed repair is the item, with what PE tried
        if inc.get("kind") == "nfs_mount" and sep and container:
            mounts.setdefault(container, []).append(inc)
            continue
        sev = str(inc.get("severity") or "").upper()
        items.append({"kind": "incident", "level": "crit" if sev in ("CRITICAL", "HIGH") else "warn",
                      "title": str(inc.get("summary") or inc.get("resource") or "An open incident")[:200],
                      "why": _incident_when(sev, [inc], now),
                      "href": "/missions/needs-you#incident-panel", "action": "Open incident"})
    for container, group in mounts.items():
        sevs = [str(i.get("severity") or "").upper() for i in group]
        sev = next((x for x in ("CRITICAL", "HIGH", "MEDIUM", "LOW") if x in sevs), "")
        paths = [str(i["resource"]).partition(":")[2] for i in group]
        # "stat: can't stat '/podcasts': Stale file handle" -> "Stale file handle", said once when every folder says it
        reasons = {str(i.get("summary") or "").rsplit(": ", 1)[-1] for i in group}
        reason = reasons.pop() if len(reasons) == 1 else "cannot be read"
        items.append({"kind": "incident", "level": "crit" if sev in ("CRITICAL", "HIGH") else "warn",
                      "title": f"{container} cannot read {', '.join(paths[:3])}" + (f" +{len(paths) - 3}" if len(paths) > 3 else ""),
                      "why": f"{reason} · " + _incident_when(sev, group, now),
                      "href": "/missions/needs-you#incident-panel", "action": "Open incident"})
    return sorted(items, key=lambda i: 0 if i["level"] == "crit" else 1)


# ── 5.4: Crew Voice strips & Network down-router actions ────────────────────────────────────────────────────────────────

_CREW_ROSTER = {
    "farnsworth": ("Prof. Farnsworth", "ship's computer", "farnsworth.png"),
    "leela": ("Leela", "system monitor", "leela.png"),
    "hermes": ("Hermes", "cold storage & certs", "hermes.png"),
    "bender": ("Bender", "action executor", "bender.png"),
    "zapp": ("Zapp Brannigan", "bridge command", "zapp.png"),
    "zoidberg": ("Dr. Zoidberg", "canary updates", "zoidberg.png"),
    "amy": ("Amy", "ship's memory", "amy.png"),
    "scruffy": ("Scruffy", "ship's config", "scruffy.png"),
}


def crew_voice(member: str, text: str, *, level: str = "ok") -> dict:
    """One crew member's live status strip (5.4)."""
    name, role, avatar = _CREW_ROSTER[member]
    return {"member": member, "name": name, "role": role, "avatar": avatar, "text": text, "level": level}


def build_dashboard_voices(ctx: dict) -> dict:
    """Crew voice strips for the four dashboard tabs (Overview, Network, Backups, Config)."""
    lines = ctx.get("professor_lines") or {}
    bridge = ctx.get("bridge") or {}
    ov_level = bridge.get("level")
    if ov_level not in ("ok", "warn", "crit"):
        ov_level = "ok"

    zones = ctx.get("router_zones") or {}
    traefik = ctx.get("traefik") or {}
    net_level = "crit" if (not traefik.get("available") or zones.get("down")) else "ok"

    sb = ctx.get("system_and_backups") or {}
    verdict_level = (sb.get("verdict") or {}).get("level") if sb.get("available") else "warn"
    bkp_level = verdict_level if verdict_level in ("ok", "warn", "crit") else "warn"

    cfg_text = (
        "Config's live on disk. Make your edits, review the diff, and apply — "
        "a bad YAML won't stick, and the 60s refresh won't touch your draft."
    )
    return {
        "overview": crew_voice("farnsworth", lines.get("overview", ""), level=ov_level),
        "network": crew_voice("leela", lines.get("network", ""), level=net_level),
        "backups": crew_voice("hermes", lines.get("backups", ""), level=bkp_level),
        "config": crew_voice("scruffy", cfg_text, level="ok"),
    }


def build_record_voice(record: dict | None, *, filtered: bool = False, outcome: str | None = None) -> dict:
    """Bender on the record. 5.4.1 (reviews): `total` is the page's count under every filter, while `counts.outcome` leaves
    the outcome filter out (it feeds the chips). With an outcome filter he speaks of `total` only, which is exactly what is
    listed; otherwise of `counts.outcome`, which then is the same set."""
    if record is None:
        return crew_voice("bender", "Core didn't hand over the record. Give it a second and refresh.", level="warn")
    counts = (record.get("counts") or {}).get("outcome") or {}
    if outcome or not counts:
        total = record.get("total") or 0
        held, failed = (total if outcome == "held" else 0), (total if outcome == "failed" else 0)
    else:
        total = sum(v for v in counts.values() if isinstance(v, int))
        held, failed = counts.get("held", 0), counts.get("failed", 0)
    if not total:
        if filtered:
            return crew_voice("bender", "Nothing in the record matches these filters. Loosen them up, meatbag.", level="ok")
        return crew_voice("bender", "Nothing in the record yet. Tell me to do something and I'll log it here.", level="ok")
    scope = "in this view" if filtered else "in the record"
    entries = f"{total} entr{'y' if total == 1 else 'ies'} {scope}"
    if failed or held:
        parts = ([f"{held} held"] if held else []) + ([f"{failed} failed"] if failed else [])
        return crew_voice("bender", f"{entries}: {', '.join(parts)}. Those are the ones to read.", level="warn")
    return crew_voice("bender", f"{entries}, none held or failed. Clean work, mostly mine.", level="ok")


def build_needs_voice(bridge: dict | None) -> dict:
    bridge = bridge or {}
    count = bridge.get("count")
    level = bridge.get("level")
    if count is None:
        faults = len(bridge.get("faults") or [])
        extra = f" ({faults} local/fleet fault{'' if faults == 1 else 's'} still shown below)" if faults else ""
        return crew_voice(
            "zapp",
            f"Core didn't answer with the pending decisions{extra}. Check that casa-planetexpress is up.",
            level=level if level in ("warn", "crit") else "warn",
        )
    # An unreadable repairs list already makes the count None (needs_build), handled above.
    unread = [what for what, key in (("missions waiting on you", "waiting"), ("unknown outcomes on other hosts", "unknown_steps"))
              if key in bridge and bridge.get(key) is None]
    if not count and unread:
        # 5.4.1 (review): calm only when the strip below is calm too: nothing unreadable, no open rollback window.
        return crew_voice("zapp", f"Nothing counted, but I couldn't read the {', '.join(unread)}. Check below before you relax.",
                          level="warn")
    if not count and bridge.get("rollback_candidates"):
        return crew_voice("zapp", "Nothing to decide, but a rollback window is still open below. Keep your eyes on it.", level="ok")
    if not count:
        return crew_voice("zapp", "Nothing awaits my command! Enjoy this rare moment of effortless victory.", level="ok")
    noun = "item" if count == 1 else "items"
    return crew_voice(
        "zapp",
        f"{count} {noun} waiting for your say on the bridge. Review, approve, or dismiss — the ship awaits.",
        level=level if level in ("ok", "warn", "crit") else "warn",
    )


def build_updates_voice(entries: list[dict] | None) -> dict:
    """Zoidberg on the newest day of update history, so one old failure does not keep him worried for weeks (5.4.1). He says
    the day, not "the pass": the Updates page groups passes by time gap, and a day may hold two. Each entry is counted once:
    rolled back, another alert, or updated."""
    rows = [e for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict)]
    if not rows:
        return crew_voice("zoidberg", "No canary update passes recorded yet. When images move, I'll test them carefully!", level="ok")
    day = max(str(e.get("ts") or "") for e in rows)[:10]
    latest = [e for e in rows if str(e.get("ts") or "")[:10] == day]
    rolled = sum(1 for e in latest if e.get("status") == "rolled_back")
    alerts = sum(1 for e in latest if e.get("is_alert") and e.get("status") != "rolled_back")
    updated = sum(1 for e in latest if e.get("status") == "updated")
    when = f"Updates on {day}" if day else "The latest updates"
    if rolled or alerts:
        parts = ([f"{rolled} rolled back"] if rolled else []) + ([f"{alerts} need{'s' if alerts == 1 else ''} a look"] if alerts else [])
        tail = " Don't worry, I put the old ones back!" if rolled else " Check the rows below."
        return crew_voice("zoidberg", f"{when}: {', '.join(parts)}.{tail}", level="warn")
    if updated:
        return crew_voice("zoidberg", f"{when}: {updated} service{'' if updated == 1 else 's'} updated cleanly. Not a single claw out of place!", level="ok")
    return crew_voice("zoidberg", f"{when}: nothing needed doing.", level="ok")


def build_memory_voice(candidates: dict | None, due: dict | None, confirmed: dict | None, *, unavailable: bool = False) -> dict:
    if unavailable:
        return crew_voice("amy", "Ship's Memory is offline on this host (SQLite has no FTS5).", level="warn")
    nc = (candidates or {}).get("total") or 0
    nd = (due or {}).get("total") or 0
    nk = (confirmed or {}).get("total") or 0
    if nc or nd:
        parts = []
        if nc:
            parts.append(f"{nc} candidate{'' if nc == 1 else 's'} waiting for confirmation")
        if nd:
            parts.append(f"{nd} due for re-verification")
        return crew_voice("amy", f"{' and '.join(parts)} ({nk} confirmed). Nothing enters a session until you confirm it.", level="warn")
    return crew_voice("amy", f"{nk} confirmed card{'' if nk == 1 else 's'} in Ship's Memory, nothing waiting for review.", level="ok")


# A Traefik router as the API names it: `<name>@<provider>`. 5.4.1: the Console link carries only this name, checked here
# and again by the Console page, which writes the request itself (the 5.2 rule: a link never carries text of its own).
ROUTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}@[A-Za-z0-9_-]{1,32}$")


def router_console_href(raw: str) -> str | None:
    return f"/console?router={quote(raw, safe='@')}" if ROUTER_RE.fullmatch(raw or "") else None


def router_brief(raw: str) -> str:
    """The request "Ask the Console" opens with for a down router: the operator reads it and sends it."""
    return (f"Traefik router {raw} is down. Find out why: which service and host it routes to, whether that service is "
            f"running and healthy, whether its Traefik labels (or its file provider entry) still match the service and port, "
            f"and what Traefik's own logs say about this router. Tell me the cause and the fix before changing anything.")


def summarize_down_routers(
    traefik: dict | None,
    owners: dict | None,
    stack_tiles: list[dict] | None,
    *,
    remote: dict | None = None,
    host_names: dict[str, str] | None = None,
    detail_for=None,
    console_enabled: bool = False,
) -> list[dict]:
    """Down Traefik routers with direct actions for the Network tab (5.4)."""
    if not (traefik or {}).get("available"):
        return []
    by_router = (owners or {}).get("routers") or {}
    stack_of = {
        m.get("container"): t.get("key") or t["name"]
        for t in (stack_tiles or [])
        if not t.get("remote")
        for m in (t.get("members") or [])
        if m.get("container")
    }
    remote = remote or {}
    host_names = host_names or {}
    items: list[dict] = []
    for r in traefik.get("routers") or []:
        status = str(r.get("status") or "?")
        if status in ("enabled", "?"):
            continue
        raw = str(r.get("name") or "?")
        short, _, provider = raw.partition("@")
        container = by_router.get(short) if provider == "docker" else None
        stack = stack_of.get(container)
        stack_label = stack
        if not stack and provider == "file" and short in remote:
            host = remote[short].get("host")
            if host and host in host_names:             # 5.4.1 (review): only a host with a drawer to open
                stack = f"host:{host}"
                stack_label = host_names.get(host, host)
            container = container or remote[short].get("container")
        detail = detail_for(raw) if callable(detail_for) else None
        items.append({
            "name": short,
            "raw": raw,
            "status": status,
            "container": container,
            "stack": stack,
            "stack_label": stack_label,
            "detail": detail,
            "console_href": router_console_href(raw) if console_enabled else None,
        })
    return items
