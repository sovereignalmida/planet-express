"""
casa_leela.py — Leela: System Monitor
"I'm the only one around here with the training, the qualifications,
 and the hair to keep this ship in one piece."

Collects raw system state as structured JSON. No analysis, no prose.
Runs fast, batches all checks in one pass, returns clean JSON for Hermes.

Usage:
    python casa_leela.py              # prints JSON to stdout
    python casa_leela.py --updates    # image update check only
    python casa_leela.py --status     # quick disk + container health only
"""

import argparse
import json
import logging
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

import casa_stackctl as stackctl
import config
from planet_express.core.crash_loop import (  # noqa: F401  (the constants are part of Leela's surface)
    CRASH_LOOP_MIN_UPTIME_SECONDS,
    CRASH_LOOP_NO_BASELINE_UPTIME_SECONDS,
    CRASH_LOOP_RESTART_THRESHOLD,
    crash_loop_reason,
)
from planet_express.core.images import normalise_image
from planet_express.core.one_shot import awaited_for_completion, is_finished_one_shot

log = logging.getLogger("planetexpress.leela")


# ── Shell helper ──────────────────────────────────────────────────────────────
def _run(cmd: str | list, timeout: int = 30, env: dict | None = None) -> tuple[int, str, str]:
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", f"command timed out after {timeout}s"
    except FileNotFoundError as e:
        return 1, "", str(e)


# ── Check functions ───────────────────────────────────────────────────────────
# When a container is crash-looping: planet_express/core/crash_loop.py, one rule shared with the other
# hosts (remote_health). Docker's RestartCount is not a rate, so it is never the signal on its own.
# Docker's own "starting" health state is expected to last through the container's
# configured start_period plus enough failing checks to hit its retry count (e.g.
# TubeArchivist's 30s start_period + up to 3 retries at a 2m interval — ~6.5 minutes
# end to end). Flagging "starting" as an issue with no grace period means every
# routine restart/reboot generates a false-positive finding (and a needless
# Farnsworth restart plan) for any container mid-startup. Used as a fallback when a
# container has no healthcheck configured at all (Docker's own defaults are also 0).
DEFAULT_STARTING_GRACE_SECONDS = 60
# Extra buffer on top of start_period + ((interval + timeout) * retries) for
# scheduling jitter.
STARTING_GRACE_BUFFER_SECONDS = 30
# `docker inspect` only reflects fields explicitly set on the healthcheck — any field
# left unspecified reports as its Go zero-value (0/"0s"), NOT the value Docker actually
# uses at runtime. Applying Docker's own runtime defaults here (interval/timeout 30s,
# retries 3) avoids under-counting the grace period for a healthcheck that e.g. only
# sets `interval:` and leaves retries/timeout implicit.
DOCKER_DEFAULT_INTERVAL_SECONDS = 30
DOCKER_DEFAULT_TIMEOUT_SECONDS = 30
DOCKER_DEFAULT_RETRIES = 3
DOCKER_DEFAULT_START_INTERVAL_SECONDS = 5

# Longer/multi-character units must be tried before their single-character prefixes
# (e.g. "ms" before "m") or the regex greedily matches the wrong unit — "500ms" would
# otherwise parse as "500m" (30000s) with a dangling unmatched "s".
_GO_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|us|µs|ns|h|m|s)")
_GO_DURATION_UNIT_SECONDS = {
    "h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9,
}


def _parse_go_duration_seconds(value: str) -> float:
    """Parse Docker's Go-template duration strings (e.g. "30s", "2m0s", "1h30m0s",
    "0s") into seconds. Returns 0.0 for anything unparseable/empty."""
    if not value:
        return 0.0
    total = 0.0
    for amount, unit in _GO_DURATION_RE.findall(value):
        total += float(amount) * _GO_DURATION_UNIT_SECONDS[unit]
    return total


def _inspect_restart_info(names: list[str]) -> dict[str, dict]:
    """Batch docker inspect for RestartCount + current uptime, keyed by container name, with the
    exit code and restart policy that tell a finished one-shot from a stopped service.
    One inspect call for every container is far cheaper than one call per container."""
    if not names:
        return {}
    base_fields = (
        "{{.Name}}\t{{.RestartCount}}\t{{.State.Status}}\t"
        "{{.State.StartedAt}}\t"
        "{{if .Config.Healthcheck}}1{{else}}0{{end}}\t"
        "{{if .Config.Healthcheck}}{{.Config.Healthcheck.StartPeriod}}{{else}}{{end}}\t"
    )
    start_interval_field = "{{if .Config.Healthcheck}}{{.Config.Healthcheck.StartInterval}}{{else}}{{end}}\t"
    remaining_fields = (
        "{{if .Config.Healthcheck}}{{.Config.Healthcheck.Interval}}{{else}}{{end}}\t"
        "{{if .Config.Healthcheck}}{{.Config.Healthcheck.Timeout}}{{else}}{{end}}\t"
        "{{if .Config.Healthcheck}}{{.Config.Healthcheck.Retries}}{{else}}0{{end}}\t"
        "{{.State.ExitCode}}\t{{with .HostConfig.RestartPolicy.Name}}{{.}}{{else}}no{{end}}\t"
        "{{index .Config.Labels \"com.docker.compose.project\"}}\t{{index .Config.Labels \"com.docker.compose.service\"}}\t"
        "{{with index .Config.Labels \"com.docker.compose.depends_on\"}}{{.}}{{else}}-{{end}}"
    )
    fmt = base_fields + start_interval_field + remaining_fields
    field_count = 15
    rc, out, err = _run(["docker", "inspect", "--format", fmt, *names], timeout=30)
    if rc != 0 and "StartInterval" in err:
        # Pre-25.0 Docker CLI: HealthConfig has no StartInterval field at all, so
        # referencing it fails the whole template (unlike a Go map lookup, which
        # would just return a zero value) — retry without that field.
        fmt = base_fields + remaining_fields
        field_count = 14
        rc, out, err = _run(["docker", "inspect", "--format", fmt, *names], timeout=30)
    if not out:
        log.warning(f"docker inspect returned nothing: {err}")
        return {}

    info = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != field_count:
            continue
        if field_count == 15:
            (
                name, restart_count_str, state, started_at,
                has_healthcheck_str, start_period_str, start_interval_str, interval_str, timeout_str, retries_str,
                exit_code_str, restart_policy, project, service, depends_on,
            ) = parts
        else:
            (
                name, restart_count_str, state, started_at,
                has_healthcheck_str, start_period_str, interval_str, timeout_str, retries_str,
                exit_code_str, restart_policy, project, service, depends_on,
            ) = parts
            start_interval_str = ""
        name = name.lstrip("/")
        project, service = ("" if v == "<no value>" else v for v in (project, service))
        uptime_seconds = None
        if state == "running" and started_at and not started_at.startswith("0001-01-01"):
            try:
                started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                uptime_seconds = (datetime.now(timezone.utc) - started).total_seconds()
            except ValueError:
                pass
        # StartPeriod/StartInterval/Interval/Timeout render as Go duration strings
        # ("30s", "2m0s"), not raw nanoseconds. A container is expected to stay
        # "starting" through its start_period, then up to `retries` more failing
        # checks — each cycle taking up to interval + timeout, since the next interval
        # doesn't start until the current probe finishes — before Docker would even
        # mark it "unhealthy". Any field left unset in the container's own healthcheck
        # config inspects as its Go zero-value, not Docker's actual runtime default,
        # so those get filled in below rather than treated as 0. During start_period,
        # Docker probes at start_interval cadence (default 5s) rather than the regular
        # interval — if start_interval is configured larger than start_period, the
        # first probe may not even fire until start_interval elapses, so the effective
        # start_period floor has to account for that too.
        if has_healthcheck_str == "1":
            start_period_seconds = _parse_go_duration_seconds(start_period_str)
            start_interval_seconds = (
                _parse_go_duration_seconds(start_interval_str) or DOCKER_DEFAULT_START_INTERVAL_SECONDS
            )
            effective_start_period_seconds = max(start_period_seconds, start_interval_seconds)
            interval_seconds = _parse_go_duration_seconds(interval_str) or DOCKER_DEFAULT_INTERVAL_SECONDS
            timeout_seconds = _parse_go_duration_seconds(timeout_str) or DOCKER_DEFAULT_TIMEOUT_SECONDS
            retries = int(retries_str) if retries_str.isdigit() and int(retries_str) > 0 else DOCKER_DEFAULT_RETRIES
            grace = (
                effective_start_period_seconds
                + (interval_seconds + timeout_seconds) * retries
                + STARTING_GRACE_BUFFER_SECONDS
            )
        else:
            grace = DEFAULT_STARTING_GRACE_SECONDS
        info[name] = {
            "state": state,
            "restart_count": int(restart_count_str) if restart_count_str.isdigit() else 0,
            "uptime_seconds": uptime_seconds,
            "starting_grace_seconds": grace,
            "exit_code": exit_code_str,
            "restart_policy": restart_policy,
            "project": project,
            "service": service,
            "depends_on": depends_on,
        }
    return info


def _awaited_one_shots(infos) -> set[tuple[str, str]]:
    """(project, service) pairs some container waits on with service_completed_successfully, from inspect info."""
    by_project: dict[str, list[str]] = {}
    for info in infos:
        if info.get("project"):
            by_project.setdefault(info["project"], []).append(info.get("depends_on", ""))
    return {(project, service) for project, labels in by_project.items()
            for service in awaited_for_completion(labels)}


def check_containers() -> list[dict]:
    """All containers — status, health, image. Flag anything not running or crash-looping."""
    fmt = (
        '{"name":"{{.Names}}",'
        '"id":"{{.ID}}",'
        '"status":"{{.Status}}",'
        '"image":"{{.Image}}"}'
    )
    _, out, err = _run(f"docker ps -a --format {shlex.quote(fmt)}")
    if not out:
        log.warning(f"docker ps returned nothing: {err}")
        return []

    containers = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
            # Parse health from status string — .Health is not a valid --format
            # field in all Docker versions. Status already contains it, e.g.:
            # "Up 2 weeks (healthy)", "Up 3 days (unhealthy)", "Exited (1) ..."
            status = c["status"]
            if "(unhealthy)" in status:
                health = "unhealthy"
            elif "(health: starting)" in status or "(starting)" in status:
                health = "starting"
            elif "(healthy)" in status:
                health = "healthy"
            else:
                health = ""
            c["health"] = health
            containers.append(c)
        except json.JSONDecodeError:
            log.warning(f"Skipping unparseable container line: {line!r}")

    restart_info = _inspect_restart_info([c["name"] for c in containers])
    awaited = _awaited_one_shots(restart_info.values())
    previous = _previous_restart_counts()
    for c in containers:
        info = restart_info.get(c["name"], {})
        restart_count = info.get("restart_count", 0)
        uptime_seconds = info.get("uptime_seconds")
        status = c["status"]
        health = c["health"]
        c["restart_count"] = restart_count          # Docker's running total, not a rate: information only
        # A failed or partial `docker inspect` leaves the count unknown (shown as 0): it is no baseline for the next
        # scan, and no reading to compare against this one's.
        read = "restart_count" in info
        if not read:
            c["restart_count_read"] = False
        delta = _restarts_since_last_scan(c.get("id"), restart_count, previous.get(c["name"])) if read else None
        c["restarts_since_last_scan"] = delta

        loop_reason = crash_loop_reason(
            state=info.get("state"), up=status.startswith("Up"), restart_count=restart_count,
            delta=delta, uptime_seconds=uptime_seconds,
        )
        crash_looping = loop_reason is not None
        if crash_looping:
            c["crash_looping"] = True

        # A one-shot that ran to a clean finish and that a sibling waits on with service_completed_successfully is done,
        # not down (planet_express/core/one_shot.py). Unread inspect data leaves restart_policy None, which never excuses it.
        finished_one_shot = not status.startswith("Up") and is_finished_one_shot(
            state=info.get("state"), exit_code=info.get("exit_code"), restart_policy=info.get("restart_policy"),
            awaited=bool(info.get("project")) and (info.get("project"), info.get("service")) in awaited,
        )
        if finished_one_shot:
            c["finished_one_shot"] = True

        issue = None
        if (not status.startswith("Up") and c["name"] not in config.PAUSED_CONTAINERS
                and not finished_one_shot):
            issue = f"not running ({status})"
        elif health == "unhealthy":
            issue = "healthcheck failing"
        elif health == "starting":
            grace = info.get("starting_grace_seconds", DEFAULT_STARTING_GRACE_SECONDS)
            if uptime_seconds is not None and uptime_seconds > grace:
                issue = (
                    f"healthcheck still initialising after {int(uptime_seconds)}s "
                    f"(expected within ~{int(grace)}s)"
                )
        if crash_looping:
            issue = f"crash-looping ({loop_reason})" + (f", {issue}" if issue else "")
        if issue:
            c["issue"] = issue

    return containers


def _previous_restart_counts() -> dict[str, dict]:
    """{name: {"id", "restart_count"}} from the last saved snapshot's containers: the baseline for
    restarts since the last scan. Anything missing or malformed is no baseline ({} or a skipped
    entry), never an error: the no-baseline rule then applies."""
    if not config.STATE_MONITOR.exists():
        return {}
    try:
        prev = json.loads(config.STATE_MONITOR.read_text())
        rows = prev.get("containers", []) if isinstance(prev, dict) else []
        out = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or row.get("restart_count_read") is False:
                continue
            cid, count = row.get("id"), row.get("restart_count")
            if isinstance(cid, str) and cid and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                out[row["name"]] = {"id": cid, "restart_count": count}
        return out
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not load previous snapshot for the restart baseline: {e}")
        return {}


def _restarts_since_last_scan(container_id, restart_count: int, previous: dict | None) -> int | None:
    """Restarts since the previous snapshot, or None when there is no usable baseline. A different
    container ID means it was recreated; a count lower than before means it was recreated or started
    by hand (which resets Docker's count): no baseline either way."""
    if not previous or not container_id or previous.get("id") != container_id:
        return None
    if restart_count < previous["restart_count"]:
        return None
    return restart_count - previous["restart_count"]


def _previous_stack_completeness() -> dict[str, dict]:
    """Load the last saved snapshot's stack_completeness, keyed by stack name, so this run
    can tell 'was fine last time, now missing' (an actual incident) apart from 'has never
    had containers' (e.g. a stack that's defined but deliberately never started — reported
    once, then not re-alarmed on every cycle). Returns {} if there's no history yet."""
    if not config.STATE_MONITOR.exists():
        return {}
    try:
        prev = json.loads(config.STATE_MONITOR.read_text())
        return {s["stack"]: s for s in prev.get("stack_completeness", [])}
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not load previous snapshot for stack-completeness comparison: {e}")
        return {}


def _one_shot_facts(containers: list[dict]) -> tuple[dict[str, str], set[str]]:
    """For one stack's `compose ps`: restart policy by container name, and the services some
    container in the stack waits on with service_completed_successfully.

    `compose ps --format json` carries neither (its Labels field is one comma-joined string, and
    the depends_on label is itself comma-joined), so the stack's containers are inspected -- only
    when one of them exited 0, the only kind that can be a finished one-shot. Output is parsed
    even when inspect fails part-way (a container removed between ps and inspect); a container
    left out is never a one-shot and contributes no waiter."""
    if not any(c.get("State") == "exited" and str(c.get("ExitCode")).strip() == "0"
               for c in containers):
        return {}, set()
    names = [c["Name"] for c in containers if isinstance(c.get("Name"), str) and c["Name"]]
    if not names:
        return {}, set()
    fmt = (
        "{{.Name}}\t{{with .HostConfig.RestartPolicy.Name}}{{.}}{{else}}no{{end}}\t"
        "{{with index .Config.Labels \"com.docker.compose.depends_on\"}}{{.}}{{else}}-{{end}}"
    )
    rc, out, err = _run(["docker", "inspect", "--format", fmt, *names])
    if rc:
        log.warning(f"Could not read restart policies for all of {', '.join(names)}: {err}")
    policies, labels = {}, []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].lstrip("/") in names:
            policies[parts[0].lstrip("/")] = parts[1]
            labels.append(parts[2])
    return policies, awaited_for_completion(labels)


def check_stack_completeness() -> list[dict]:
    """For every active (non-forbidden) stack, observe each compose-defined service as
    healthy, failing or unknown, and report the stack as complete, incomplete or unknown.

    A stack that should have containers but has none RUNNING is the signature of the whole
    stack having gone down (an interrupted `docker compose down`, a stop, images pruned out
    from under containers) — a distinct and more severe failure than one unhealthy container,
    and one that "is everything currently running healthy" can never catch. This exact gap
    let a fully-missing stack go unnoticed on 2026-07-03.

    Only a running container counts (T19). The previous `ps -a --format {{.Service}}` counted
    stopped containers as present, so an all-exited stack reported complete and silent. A
    stopped container is excused when its name is in PAUSED_CONTAINERS, the same
    intentional-stop list check_containers honours, or when it is a finished one-shot:
    exited 0 under a restart policy that leaves a clean exit stopped, with another service in
    the stack waiting on it with service_completed_successfully (planet_express/core/
    one_shot.py; bondery's migrate job, which bondery-api waits on). Those facts come from one
    `docker inspect` per stack, only when a container exited 0; anything unread stays failing. A
    healthcheck still `starting` is unknown, which does not by itself make a stack incomplete.

    Severity depends on history: a stack whose failing services are all ALREADY failing in
    the previous snapshot (e.g. pinepods, defined but deliberately never started) is LOW —
    still reported, not re-screamed every cycle. Any NEWLY failing service keeps it
    CRITICAL/HIGH; the old rule downgraded one missing becoming four. No history, malformed
    history, or a previous `unknown` entry is treated as no history and stays urgent.

    A stack that cannot be read (compose discovery or `ps` fails, or `ps` output is not
    JSON) is reported as `status: "unknown"` with alert MEDIUM rather than dropped, so it
    can neither vanish from the dashboard nor let safe-prune run blind."""
    previous = _previous_stack_completeness()
    results = []
    for stack_dir in config.active_stack_dirs():
        stack_name = stack_dir.name
        compose_file = stack_dir / "docker-compose.yml"

        def unreadable(error, stack_name=stack_name):
            results.append({
                "stack": stack_name, "status": "unknown", "error": error[:300],
                "missing_services": [], "services": {}, "alert": "MEDIUM",
            })

        rc, services_out, err = _run(
            [*config.compose_argv(), "-f", str(compose_file), "config", "--services"]
        )
        expected_services = [s.strip() for s in services_out.splitlines() if s.strip()]
        if rc or not expected_services:
            log.warning(f"Could not determine services for stack {stack_name}: {err}")
            unreadable(err or "Compose returned no services")
            continue

        rc, ps_out, err = _run(
            [*config.compose_argv(), "-f", str(compose_file), "ps", "-a", "--format", "json"]
        )
        try:
            if rc:
                raise ValueError(err or f"Compose ps exited with code {rc}")
            if not ps_out.strip():
                containers = []
            elif ps_out.lstrip().startswith("["):
                containers = json.loads(ps_out)
            else:
                containers = [json.loads(line) for line in ps_out.splitlines() if line.strip()]
            if not isinstance(containers, list) or any(
                not isinstance(c, dict) for c in containers
            ):
                raise ValueError("Compose ps output must contain JSON container objects")
        except ValueError as exc:
            log.warning(f"Could not determine containers for stack {stack_name}: {exc}")
            unreadable(str(exc))
            continue

        restart_policies, awaited = _one_shot_facts(containers)
        services = {}
        priority = {"healthy": 0, "unknown": 1, "failing": 2}
        for service in expected_services:
            observations = []
            behind = []
            for container in containers:
                if container.get("Service") != service:
                    continue
                behind.append(container)
                state = container.get("State", "unknown")
                health = container.get("Health", "")
                if state == "running":
                    status = {"unhealthy": "failing", "starting": "unknown"}.get(
                        health, "healthy"
                    )
                    description = f"{state}({health})" if health else state
                else:
                    one_shot = is_finished_one_shot(
                        state=state, exit_code=container.get("ExitCode"),
                        restart_policy=restart_policies.get(container.get("Name")),
                        awaited=service in awaited,
                    )
                    status = (
                        "healthy" if container.get("Name") in config.PAUSED_CONTAINERS or one_shot
                        else "failing"
                    )
                    description = (
                        f"{state}({container.get('ExitCode', 0)})" if state == "exited" else state
                    )
                    if one_shot:
                        description += ", finished one-shot"
                observations.append((status, description))
            services[service] = {
                "status": max((o[0] for o in observations), key=priority.get)
                if observations else "failing",
                "state": ", ".join(o[1] for o in observations) if observations else "absent",
            }
            # The container behind the service, for the dashboard's launch links (keyed by
            # container name). Only when exactly one: a scaled service has no single answer.
            if len(behind) == 1 and isinstance(behind[0].get("Name"), str) and behind[0]["Name"]:
                services[service]["container"] = behind[0]["Name"]
        missing = [s for s in expected_services if services[s]["status"] == "failing"]
        entry = {
            "stack": stack_name,
            "status": "incomplete" if missing else "complete",
            "expected_count": len(expected_services),
            "present_count": len(expected_services) - len(missing),
            "missing_services": missing,
            "services": services,
        }
        if missing:
            prev_entry = previous.get(stack_name)
            unchanged_or_improving = (
                prev_entry is not None
                and prev_entry.get("status") != "unknown"
                and prev_entry.get("missing_services")
                and set(missing) <= set(prev_entry["missing_services"])
            )
            if unchanged_or_improving:
                entry["alert"] = "LOW"
            else:
                entry["alert"] = "CRITICAL" if len(missing) == len(expected_services) else "HIGH"
        results.append(entry)
    return results


def check_disk() -> list[dict]:
    """Disk usage for all relevant mounts. Alert at 80/90%.

    Includes the root filesystem (/, /dev/sdb2) — this is where /var/lib/docker
    lives, and it's what actually fills up from image/container/log growth.
    Previously unmonitored: nothing here watched root until 2026-07-03."""
    _, out, _ = _run("df -h --output=source,target,pcent")
    patterns = [
        "casamedia", "immich", "erugo", "urphoto",
        "/dev/sda", "/dev/sdc", "/dev/sdb2", "/home",
        "casafast", "casabu",
    ]
    disks = []
    for line in out.splitlines()[1:]:  # skip header
        parts = line.split()
        if len(parts) < 3:
            continue
        source, target, pcent_str = parts[0], parts[1], parts[2]
        # Root filesystem: match target "/" exactly (substring match would also
        # catch "/home", "/boot/efi", etc. which are handled by their own patterns).
        is_root = target == "/"
        if not is_root and not any(p in source or p in target for p in patterns):
            continue
        try:
            pct = int(pcent_str.rstrip("%"))
        except ValueError:
            continue
        entry: dict = {"mount": target, "source": source, "used_pct": pct}
        if pct >= 90:
            entry["alert"] = "CRITICAL"
        elif pct >= 80:
            entry["alert"] = "HIGH"
        disks.append(entry)
    return disks


def check_docker_disk() -> dict:
    """docker system df — how much space images/containers/volumes/build cache are
    using and how much is reclaimable. Feeds Farnsworth's safe-prune decision; Leela
    only reports facts, it does not decide whether pruning is safe."""
    fmt = "{{.Type}}\t{{.TotalCount}}\t{{.Active}}\t{{.Size}}\t{{.Reclaimable}}"
    _, out, err = _run(f"docker system df --format {shlex.quote(fmt)}")
    if not out:
        log.warning(f"docker system df returned nothing: {err}")
        return {"rows": []}
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        rows.append({
            "type": parts[0], "total_count": parts[1], "active": parts[2],
            "size": parts[3], "reclaimable": parts[4],
        })
    return {"rows": rows}


def check_mounts() -> dict:
    """Verify all expected SMB mounts are actually reachable.

    Delegates to casa_stackctl.check_mounts() (config.MOUNT_UNITS is the single source of
    truth for the unit->path list) rather than keeping a second implementation here. This
    used to check `systemctl list-units --state=active` instead of real reachability --
    but a persistent CIFS mount (casamedia) can stay "active (mounted)" in systemd's eyes
    even after its session goes stale (e.g. surviving an Unraid reboot), which silently hid
    exactly that failure from this monitor. Testing real listability (with retry, since a
    NAS recovery window can transiently fail a single attempt) catches it instead.
    casamediafast2tb (4K movies) was decommissioned 2026-07-07 and isn't in the shared list.
    """
    results = stackctl.check_mounts()
    missing = [path for _, path, ok in results if not ok]
    return {
        "active_count": len(results) - len(missing),
        "missing": missing,
        "unarmed_automounts": stackctl.unarmed_automounts(),
    }


def check_unraid_exports() -> dict:
    """Check Unraid's /etc/exports for duplicate NFS fsid values.

    A collision (two shares sharing an fsid) makes one of them resolve empty/wrong to NFS
    clients while looking completely healthy at the mount level -- this exact bug silently
    broke urphotos_nfs (see project_casamedia_nfs_migration memory, fixed 2026-08-13).
    Cheap to catch here before it recurs as an "Immich shows empty photos"-style symptom.
    Requires the `unraid` SSH alias (root@192.168.1.171, key-based) to be reachable from
    this host; a connection failure is reported as its own alert rather than raising, since
    Unraid being briefly unreachable shouldn't crash the whole Leela scan.
    """
    rc, out, err = _run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "unraid",
         "grep -o 'fsid=[0-9]*' /etc/exports | sort | uniq -d"],
        timeout=15,
    )
    if rc != 0 and not out:
        return {"reachable": False, "error": err.strip() or f"ssh exited {rc}", "duplicate_fsids": []}
    dupes = [line.strip() for line in out.splitlines() if line.strip()]
    result: dict = {"reachable": True, "duplicate_fsids": dupes}
    if dupes:
        result["alert"] = "HIGH"
    return result


# NFS-backed container bind mounts are auto-discovered and probed for stale handles.
# The watchlist below is only for extra non-bind paths that discovery cannot find.
# An NFS export/inode change on the server side (Unraid share remount, fsid churn --
# see check_unraid_exports() above) can leave an already-running container's cached
# mount broken while the container itself stays "Up"/"healthy": Docker's health
# machinery only sees what the container's own healthcheck checks, and most
# healthchecks are a bare liveness ping that never touches the filesystem. Found
# 2026-08-15 on WeKnora's CASA_WEKNORA_APP/data/files (removed 2026-08-31, entry
# dropped below): 20+ real file uploads 500'd for several minutes while `docker ps`
# and /health both kept reporting fine.
NFS_MOUNT_WATCHLIST: list[tuple[str, str]] = []


def _discover_nfs_probes() -> dict[tuple[str, str], dict]:
    """Discover running containers' NFS binds; fail visibly rather than partially."""
    def run(cmd):
        rc, out, err = _run(cmd)
        if rc:
            raise ValueError(f"{cmd[0]} discovery failed: {err or out or f'exit {rc}'}")
        return out

    # findmnt exits 1 with no output at all when nothing matches (verified on util-linux 2.39),
    # and also exits 1 on a real failure, but then prints the reason. Only the silent exit 1 means
    # "this host has no NFS mounts"; treating it as a failure raised a MEDIUM alert on every scan
    # of every NFS-less host (Codex review, T28).
    rc, out, err = _run(["findmnt", "-n", "-l", "-t", "nfs,nfs4", "-o", "TARGET"])
    if rc == 1 and not out.strip() and not err.strip():
        out = ""
    elif rc:
        raise ValueError(f"findmnt discovery failed: {err or out or f'exit {rc}'}")
    targets = [line.strip() for line in out.splitlines() if line.strip()]
    probes = {}
    if not targets:
        return probes
    # Prefer the most specific target when NFS mounts are nested.
    targets.sort(key=lambda target: (-len(target), target))
    ids = run(["docker", "ps", "-q"]).split()
    for start in range(0, len(ids), 50):
        out = run(["docker", "inspect", "--format", "{{.Name}}\t{{json .Mounts}}",
                   *ids[start:start + 50]])
        lines = out.splitlines()
        if len(lines) != len(ids[start:start + 50]):
            raise ValueError("docker inspect discovery returned incomplete results")
        for line in lines:
            name, mounts = line.split("\t", 1)
            name = name.lstrip("/")
            for mount in json.loads(mounts):
                if mount["Type"] != "bind":
                    continue
                source, path = mount["Source"], mount["Destination"]
                for target in targets:
                    if source == target or source.startswith(target.rstrip("/") + "/"):
                        probes.setdefault((name, path), {
                            "container": name, "path": path, "mount": source, "nfs": target,
                        })
                        break
    return probes


def _probe_nfs_mount(entry: dict) -> dict:
    # The in-container timeout also kills stat; timing out only the Docker client
    # would leave daemon-started processes behind during an NFS outage.
    rc, out, err = _run(
        ["docker", "exec", entry["container"], "timeout", "8", "stat", entry["path"]],
        timeout=10,
    )
    entry = {**entry, "status": "ok"}
    if rc == 0:
        return entry
    message = "\n".join(part.strip() for part in (err, out) if part.strip())
    entry["error"] = message
    lower = message.lower()
    # Match executable diagnostics, not stat's "cannot stat '/path'" diagnostic
    # (even when the requested mount path happens to contain 'stat' or 'timeout').
    missing_tool = re.search(
        r"(?:exec(?:ute)?(?: failed)?:\s*|failed to run command\s+)"
        r"[\"'‘`]?(?:timeout|stat)[\"'’`]?:?\s*"
        r"(?:executable file not found|not found in \$path|no such file or directory)",
        lower,
    )
    if "stale file handle" in lower:
        entry.update(status="stale", alert="HIGH")
    elif rc in (126, 127) or missing_tool:
        entry["status"] = "unavailable"
    elif rc == 124 or "command timed out after" in lower:
        entry.update(status="timeout", alert="MEDIUM",
                     error="probe timed out (NFS server unreachable or hung?)")
    else:
        entry.update(status="error", alert="MEDIUM")
    return entry


def check_nfs_mount_health() -> list[dict]:
    """Probe discovered NFS binds and explicit extra paths, with bounded concurrency."""
    try:
        probes = _discover_nfs_probes()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return [{"container": None, "path": None, "status": "unknown",
                 "error": str(exc)[:240], "alert": "MEDIUM"}]
    for container, path in NFS_MOUNT_WATCHLIST:
        probes.setdefault((container, path), {
            "container": container, "path": path, "mount": None, "nfs": None,
        })
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(_probe_nfs_mount, (probes[key] for key in sorted(probes))))


# Gluetun's HTTP control server (published on host port 8000, network/docker-compose.yml)
# requires this API key, same one GSP's own sync sidecar uses -- defined once in
# network/config.toml and network/.env's GSP_GTN_API_KEY. Read straight from .env rather
# than duplicating it into config.yaml, matching the hardcoded "unraid" SSH alias
# convention check_unraid_exports() above already uses for a similarly stack-local secret.
GLUETUN_ENV_FILE = Path("/home/casaroot/stacks/network/.env")
GLUETUN_PORTFORWARD_URL = "http://localhost:8000/v1/portforward"
QBIT_CONTAINER = "CASA_QBIT"
QBIT_CONF_PATH = "/config/qBittorrent/qBittorrent.conf"


def _read_env_var(env_file: Path, key: str) -> str | None:
    try:
        for line in env_file.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    except OSError:
        return None
    return None


# ProtonVPN hands out a new forwarded port every two hours, and gluetun clears the old one a
# beat before it gets the new one -- a healthy renewal is a ~15 second gap. Measured over 48h
# on this host: 24 renewals, 7 of which had their NAT-PMP RPC refused ("adding port mapping:
# ... recvfrom: connection refused"). gluetun does not retry a refusal; it waits for the next
# cycle, so the port is genuinely gone for up to two hours and then returns on its own.
#
# A sensor that fires on a single sample of "no port" therefore fires on something that fixes
# itself. At the 6h scan cadence it sampled that ~2h window three times on 2026-09-26 alone,
# and the plan it proposed restarted GSP to obtain a port that the next scheduled renewal
# replaced 26 minutes later.
#
# What is worth waking someone for is a forward that has outlasted a renewal cycle. Elapsed
# time between two scans cannot establish that: all three of 2026-09-26's samples were
# unhealthy, but gluetun held a port for hours between them, so "unhealthy last time and
# unhealthy now" would have claimed 6 continuous hours that never happened. gluetun's own log
# is the evidence -- it records every port it obtains, with a timestamp -- so the question is
# asked of the host rather than inferred from two samples of it.
VPN_RENEWAL_GRACE_SECONDS = 2.5 * 3600
# GSP re-syncs qBittorrent within about a minute of a rotation, so a mismatch is only news
# once it has outlasted that.
GSP_SYNC_GRACE_SECONDS = 300
# How far back the log is read. Deliberately much longer than either grace: the evidence for
# "this outage started at HH:MM" has to be inside the window, and a chain of failed renewals
# pushes that moment further back than the grace it is being compared against. 12h of this
# log is about 3k lines and a fifth of a second.
GLUETUN_LOG_LOOKBACK_SECONDS = 12 * 3600
GLUETUN_IMAGE_REPO = "qmcgaw/gluetun"
# 2026-09-26T19:17:14Z INFO [port forwarding] port forwarded is 47268
# 2026-09-26T17:45:56Z INFO [port forwarding] clearing port file /tmp/gluetun/forwarded_port
#
# Which of the two answers the question depends on the fault. For a MISSING port it is the
# clear: the port is gone from that moment, and measuring from the last successful allocation
# instead would count the two hours the port was healthily in use, so a 2.5h window would
# expire barely half an hour into a gap that self-heals at the next cycle. For a MISMATCH the
# port exists and GSP is behind, so the clock starts when the port gluetun now holds arrived.
_PORT_OBTAINED_RE = re.compile(
    r"^(?P<ts>\S+)\s+INFO\s+\[port forwarding\]\s+port forwarded is\s+\d+")
_PORT_CLEARED_RE = re.compile(
    r"^(?P<ts>\S+)\s+INFO\s+\[port forwarding\]\s+clearing port file")


def _gluetun_container() -> str | None:
    """gluetun's container, found by image rather than by name.

    This host's is called CASA_GLUETON -- a typo that has outlived several rebuilds. Matching
    on the image means the check does not depend on anyone's spelling, here or anywhere else.
    normalise_image handles the forms the same image is written in: a bare repo, a tag,
    docker.io/ in front, a digest, and a registry with a port (which is not a tag).
    """
    rc, out, _err = _run(["docker", "ps", "--format", "{{.Names}}|{{.Image}}"], timeout=10)
    if rc != 0:
        return None
    for line in out.splitlines():
        name, _, image = line.partition("|")
        if normalise_image(image) == GLUETUN_IMAGE_REPO:
            return name.strip()
    return None


def _gluetun_port_events(window_seconds: float) -> tuple[list[float], list[float], str | None]:
    """gluetun's port-forwarding history inside the window: (obtained, cleared, error).

    Both lists are epoch seconds, ascending. An error means the question could not be asked
    at all, and the caller treats an unverifiable fault the same way this module treats every
    other one: as worth reporting.
    """
    container = _gluetun_container()
    if not container:
        return [], [], f"no running container for image {GLUETUN_IMAGE_REPO}"
    rc, out, err = _run(
        ["docker", "logs", "--since", f"{int(window_seconds)}s", container], timeout=20)
    if rc != 0:
        return [], [], f"could not read {container}'s log: {err.strip()[:120] or 'unknown error'}"
    obtained: list[float] = []
    cleared: list[float] = []
    # Both streams. `docker logs` keeps stdout and stderr separate and plenty of images write
    # their ordinary log to stderr; this gluetun uses stdout, and a check that silently
    # depended on that would turn every transient gap into a HIGH the day one changed.
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        for pattern, bucket in ((_PORT_OBTAINED_RE, obtained), (_PORT_CLEARED_RE, cleared)):
            match = pattern.match(line)
            if not match:
                continue
            try:
                stamp = datetime.fromisoformat(match.group("ts").replace("Z", "+00:00"))
            except ValueError:
                break
            bucket.append(stamp.timestamp())
            break
    return sorted(obtained), sorted(cleared), None


def _seconds_since_port_lost() -> tuple[float | None, str | None]:
    """How long the forwarded port has been gone, measured from the start of THIS outage.

    The start is the FIRST clear after the last port gluetun actually got, not the most
    recent clear. gluetun logs a clear on every failed renewal, so taking the latest one
    would restart the clock every two hours: a forward that stayed dead all day would look
    two hours old for ever and never alert, which is the silence this check exists to break.

    None means the lookback cannot date the start -- gluetun got no port in all of it, or the
    port vanished with no log line to say when. Both are things the caller should treat as
    real, and the first is decisive rather than unknown: no port obtained in twelve hours,
    and none now, is a dead forward whatever the clears say.
    """
    obtained, cleared, error = _gluetun_port_events(GLUETUN_LOG_LOOKBACK_SECONDS)
    if error:
        return None, error
    if not obtained:
        return None, None
    un_recovered = [moment for moment in cleared if moment > obtained[-1]]
    if not un_recovered:
        return None, None
    return max(0.0, time.time() - min(un_recovered)), None


def _seconds_since_port_obtained() -> tuple[float | None, str | None]:
    """How long ago gluetun last got a forwarded port. The mismatch case asks this one: the
    port exists and qBittorrent is behind it, so what matters is when it arrived."""
    obtained, _cleared, error = _gluetun_port_events(GLUETUN_LOG_LOOKBACK_SECONDS)
    if error:
        return None, error
    if not obtained:
        return None, None
    return max(0.0, time.time() - obtained[-1]), None


def check_vpn_port_forwarding() -> dict:
    """Gluetun's own healthcheck only proves the VPN tunnel is up, not that port
    forwarding actually succeeded -- gluetun can report "healthy" for hours with an
    empty/stale forwarded port (a NAT-PMP renewal RPC getting refused and never being
    retried is a real failure mode, seen 2026-08-22, ~12h undetected). qBittorrent and
    GSP (the sidecar meant to sync gluetun's forwarded port into qBittorrent's listen
    port) both run inside gluetun's network namespace, so a dead port forward there
    silently firewalls qBittorrent -- which then cascades into Sonarr/Radarr/etc queues
    stalling with no alert firing on any of those containers directly. Cross-checks
    gluetun's live forwarded port against qBittorrent's configured Session\\Port so this
    drift (GSP stuck retrying against a dead port, exactly as it was before this check
    existed) is caught on the next scan instead of only surfacing as "Firewalled" in the
    qBittorrent UI.
    """
    def still_missing() -> bool:
        """Is there still no forwarded port, right now?

        Asked only when the log says this fault is old enough to alert on. The port is read,
        then the log; between those two the ordinary two-hourly renewal can land, and then
        the newest obtain sits after every clear, the outage looks undateable, and a healthy
        recovery alerts. A fault nobody can still observe is not worth waking anyone for.
        """
        try:
            response = requests.get(GLUETUN_PORTFORWARD_URL, headers={"X-Api-Key": api_key},
                                    timeout=5)
            response.raise_for_status()
            return not response.json().get("port", 0)
        except (requests.RequestException, ValueError):
            return True

    def settled(result: dict, *, issue: str, transient: str, window: float,
                measure, evidence: str, confirm=None) -> dict:
        """Alert only once gluetun's own log says the fault has outlasted `window`.

        `transient` is what to report while it has not -- reported, visible, and deliberately
        not an alert, because it is about to fix itself. If the log cannot be read the fault
        is treated as real: an unverifiable fault reporting nothing is exactly the silence
        this check exists to break.
        """
        since, error = measure()
        if error:
            result["alert"] = "HIGH"
            result["issue"] = f"{issue} (could not check gluetun's log: {error})"
            return result
        # None means the log cannot date the start of this fault, which for a fault this
        # module can already see is a reason to report it, not to wait.
        if since is None or since >= window:
            if confirm is not None and not confirm():
                result["issue"] = "the fault cleared while this check was running"
                result["within_renewal_grace"] = True
                result["grace_evidence"] = "recovered during the check"
                result["grace_evidence_seconds"] = 0
                return result
            result["alert"] = "HIGH"
            result["issue"] = issue
            return result
        result["issue"] = transient.format(minutes=round(since / 60))
        result["within_renewal_grace"] = True
        result["grace_evidence"] = evidence
        result["grace_evidence_seconds"] = round(since)
        return result

    api_key = _read_env_var(GLUETUN_ENV_FILE, "GSP_GTN_API_KEY")
    if not api_key:
        return {
            "reachable": False,
            "error": "GSP_GTN_API_KEY not found in network/.env",
            "alert": "HIGH",
            "issue": "cannot verify VPN port forwarding -- API key missing",
        }

    try:
        resp = requests.get(
            GLUETUN_PORTFORWARD_URL, headers={"X-Api-Key": api_key}, timeout=5
        )
        resp.raise_for_status()
        gluetun_port = resp.json().get("port", 0)
    except (requests.RequestException, ValueError) as e:
        # A failure to even ask gluetun is itself worth flagging -- an unverifiable check
        # should never look identical to a clean one (same reasoning as the missing-key
        # path above and check_unraid_exports()'s reachable=False handling).
        return {
            "reachable": False,
            "error": str(e),
            "alert": "HIGH",
            "issue": f"cannot verify VPN port forwarding -- gluetun control server unreachable: {e}",
        }

    result: dict = {"reachable": True, "gluetun_port": gluetun_port}

    if not gluetun_port:
        return settled(
            result,
            issue=("gluetun has had no forwarded port for over "
                   f"{VPN_RENEWAL_GRACE_SECONDS / 3600:g}h -- longer than its renewal cycle, "
                   "so port forwarding is stuck and qBittorrent is firewalled"),
            transient=("gluetun cleared its forwarded port {minutes} min ago and has not got a "
                       "new one yet; ProtonVPN rotates it every 2h and a refused renewal "
                       "leaves it empty until the next cycle, so this clears itself"),
            window=VPN_RENEWAL_GRACE_SECONDS,
            measure=_seconds_since_port_lost, evidence="port lost",
            confirm=still_missing,
        )

    rc, out, err = _run(["docker", "exec", QBIT_CONTAINER, "cat", QBIT_CONF_PATH], timeout=10)
    if rc != 0:
        result["alert"] = "HIGH"
        result["issue"] = f"could not read qBittorrent's config: {err.strip() or out.strip()}"
        return result

    qbit_port = None
    for line in out.splitlines():
        if line.startswith("Session\\Port="):
            try:
                qbit_port = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
            break

    if qbit_port is None:
        result["alert"] = "HIGH"
        result["issue"] = "could not find Session\\Port in qBittorrent's config"
        return result

    result["qbit_port"] = qbit_port
    if qbit_port != gluetun_port:
        return settled(
            result,
            issue=(f"qBittorrent's configured port ({qbit_port}) doesn't match gluetun's "
                   f"forwarded port ({gluetun_port}) -- GSP sync is stuck or qBittorrent "
                   f"needs a restart to pick up the new port"),
            transient=(f"qBittorrent is on {qbit_port} and gluetun on {gluetun_port}, which "
                       "rotated {minutes} min ago -- GSP syncs within about a minute of a "
                       "rotation, so this is very likely that minute"),
            window=GSP_SYNC_GRACE_SECONDS,
            measure=_seconds_since_port_obtained, evidence="port obtained",
        )

    return result


# The launcher preflight proves sudoers refuses arguments by asking for `pe-launch --x` and expecting a refusal, which sudo logs at
# error priority. That is PE checking itself, not a host fault (rc14.7.2: it read as "repeated system errors").
_PE_PROBE_COMMAND = "COMMAND=/usr/libexec/planetexpress/pe-launch --x"


def _pe_own_probe(line: str) -> bool:
    """Only Core's own account: the same refusal asked for by anyone else (a session account probing the launcher) still counts."""
    import os
    import pwd
    try:
        me = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return False
    return " sudo[" in line and f"]: {me} : " in line and line.rstrip().endswith(_PE_PROBE_COMMAND)


def check_system() -> dict:
    """RAM, uptime, and recent journal errors."""
    _, mem_out, _ = _run("free -h")
    _, uptime_out, _ = _run("uptime")
    _, journal_out, _ = _run(
        "journalctl -p err -S '1 hour ago' --no-pager -q --output=short"
    )
    errors = [line for line in journal_out.splitlines() if line.strip() and not _pe_own_probe(line)]
    mem_lines = mem_out.splitlines()
    return {
        "memory_summary": mem_lines[1] if len(mem_lines) > 1 else mem_out,
        "uptime": uptime_out,
        "recent_errors": errors[:25],
        "recent_error_count": len(errors),
    }


_BACKUP_CADENCE_HOURS = {"daily": 24, "weekly": 168}


def _last_journal_completion(unit: str) -> tuple[str, str]:
    """Fall back to the journal's persisted last terminal-event entry when systemd's own
    InactiveEnterTimestamp comes back empty. That property is transient, in-memory systemd
    state -- it resets to '' on any daemon-reload/reboot and only repopulates the next time
    the unit runs, which falsely reads as "NEVER" on the dashboard for an infrequent job
    (e.g. weekly) that actually completed fine before the reset. journalctl already reads
    passwordlessly for casaroot elsewhere in this file (see check_system() above); scoped to
    one unit here the same way. Matches both "Finished <unit>" (success) and "Failed to
    start <unit>" (failure) -- matching only success would let a reset InactiveEnterTimestamp
    silently pick an older successful run over a more recent failure, misreporting a broken
    backup as healthy. journalctl's default (non-reversed) order is oldest-first, so the last
    match seen while iterating forward is always the most recent terminal event regardless of
    which of the two it is.

    Returns (last_run, result) rather than just the timestamp -- an independent Codex review
    caught that returning only the timestamp left the caller's separate `Result` property
    (also reset to its default "success" by the same daemon-reload/reboot that wiped
    InactiveEnterTimestamp) unexamined, so a unit whose last real run actually failed could
    still surface with a fresh-looking last_run *and* result="success", i.e. exactly the
    "misreport a broken backup as healthy" failure mode this function exists to prevent, just
    moved from the timestamp into the result field instead. last_run is returned in the same
    "%a %Y-%m-%d %H:%M:%S %Z" shape `systemctl show` emits, since
    dashboard_data._parse_systemd_local_time() expects exactly that format regardless of
    source; result is "success" or "failed" (empty string for either if no matching journal
    entry was found at all)."""
    # The systemd provider emits `journalctl -o short-iso` text, so each line leads with an
    # ISO-8601 timestamp. A line without one (e.g. a MOS flat log) can't say when it
    # happened, so it's skipped rather than guessed at.
    log_lines = config.get_host_control().get_host_logs(unit, lines=200)

    last_dt = None
    last_success = None
    for line in log_lines:
        if f"Finished {unit}" in line:
            success = True
        elif f"Failed to start {unit}" in line:
            success = False
        else:
            continue
        try:
            stamp = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", line.split(" ", 1)[0])    # journalctl writes +0100; Python < 3.11 wants +01:00
            dt = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        last_dt, last_success = dt.astimezone(), success
    if last_dt is None:
        return "", ""
    return last_dt.strftime("%a %Y-%m-%d %H:%M:%S %Z"), ("success" if last_success else "failed")


def check_backups() -> dict:
    """Borg backup service + timer status.

    Delegates the timer half (last/next trigger) to stackctl.check_backups() --
    stackctl.enabled_borg_jobs() is the single source of truth for enabled service/timer unit
    pairs (powers Farnsworth's /backups command), same reuse pattern as check_mounts()
    delegating to stackctl.check_mounts() above. Reshaped into the dict-keyed-by-job-name
    shape the dashboard already expects, plus a static cadence_hours the dashboard uses to
    judge staleness (a oneshot service's own ActiveState is always "inactive" between
    runs -- see casa_hermes.py's system prompt -- so "state" stays in the payload for
    completeness but the dashboard doesn't lead with it)."""
    timers = {t["label"]: t for t in stackctl.check_backups()}
    result = {}
    for key, (service, _timer) in stackctl.enabled_borg_jobs().items():
        rc, out, _ = _run(
            f"systemctl show {service} "
            "--property=ActiveState,Result,ExecMainStatus,InactiveEnterTimestamp"
        )
        props = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k] = v
        tmr = timers.get(key, {})
        # InactiveEnterTimestamp, not InactiveExitTimestamp -- the latter is when the
        # oneshot last *left* inactive (i.e. started running), the former is when it
        # last *entered* inactive (i.e. finished). The dashboard reads this as "when did
        # the last snapshot complete", and on this host those two differ by ~2h45m for
        # the daily job -- using the start time understated every displayed age by the
        # job's full runtime and could misclassify a still-running backup as fresh.
        last_run = props.get("InactiveEnterTimestamp", "")
        job_result = props.get("Result", "unknown")
        if rc == 0 and not last_run:
            # Empty (rc == 0, so the query itself succeeded), not missing -- a
            # daemon-reload/reboot since this unit last ran wiped the transient property.
            # Fall back to the journal so an infrequent job (e.g. weekly) doesn't falsely
            # read as "NEVER" until it next happens to fire. Also take the journal's
            # success/failure verdict, not just its timestamp -- the same reset that wiped
            # InactiveEnterTimestamp resets `Result` to its default "success" too, which
            # would otherwise report a job whose last real run actually failed as both
            # fresh AND successful.
            journal_run, journal_result = _last_journal_completion(service)
            last_run = journal_run or "n/a"
            if journal_result:
                job_result = journal_result
        elif not last_run:
            # rc != 0 -- the systemctl query itself failed (bad unit name, systemd
            # unreachable, etc.), not just an empty transient property. An independent
            # Codex review caught that falling back to the journal in this case too would
            # silently paper over a real query failure with a stale-but-real historical
            # result/timestamp; "unknown"/"n/a" here correctly surfaces the query failure
            # instead of masking it.
            last_run = "n/a"
        result[key] = {
            "state": props.get("ActiveState", "unknown"),
            "result": job_result,
            "exit_code": props.get("ExecMainStatus", "?"),
            "last_run": last_run,
            "next_run": tmr.get("next_run_at", "n/a"),
            "last_trigger": tmr.get("last_run_at", "n/a"),
            "cadence_hours": _BACKUP_CADENCE_HOURS[key],
        }
    return result


def check_services() -> dict:
    """Status of critical services (startup) via HostControlProvider.
    Note: nebula.service and dnclient.service are both intentionally decommissioned —
    remote access is now via Tailscale on OPNsense (outside this host, not monitored here).
    dnclient retired 2026-07-04, see project_casaserver_reip_plan memory for context."""
    units = ["casa-stacks"]
    status = {}
    provider = config.get_host_control()
    for unit in units:
        is_running = provider.is_service_running(unit)
        # Convert bool/None to state string (active/inactive/unknown)
        if is_running is None:
            status[unit] = "unknown"
        elif is_running:
            status[unit] = "active"
        else:
            status[unit] = "inactive"
    return status


def check_images() -> list[dict]:
    """
    List :latest images older than 30 days as update candidates.
    Actual digest comparison requires registry API calls — flagged for Hermes.
    """
    fmt = (
        '{"repo":"{{.Repository}}",'
        '"tag":"{{.Tag}}",'
        '"created":"{{.CreatedSince}}",'
        '"id":"{{.ID}}"}'
    )
    _, out, _ = _run(f"docker images --format {shlex.quote(fmt)}")
    candidates = []
    stale_pattern = re.compile(r"(\d+)\s+(months?|weeks?)", re.IGNORECASE)
    for line in out.splitlines():
        try:
            img = json.loads(line.strip())
            if img["tag"] not in ("latest", ""):
                continue
            m = stale_pattern.search(img["created"])
            if m:
                n, unit = int(m.group(1)), m.group(2).lower()
                days = n * (30 if "month" in unit else 7)
                if days >= 30:
                    img["stale_days"] = days
                    candidates.append(img)
        except (json.JSONDecodeError, KeyError):
            continue
    return candidates


_TRAEFIK_DYNAMIC_DIR = Path("/home/casaroot/apps/network/proxy/dynamic")
_TRAEFIK_CERTS_CONTAINER_PREFIX = "/etc/traefik/certs/"
_TRAEFIK_CERTS_HOST_DIR = Path("/home/casaroot/apps/network/proxy/certs")

# openssl quotes a DN component's value (RFC2253-style) when it contains a comma -- e.g.
# `O = "CloudFlare, Inc."` -- and whether that happens at all depends on which openssl
# binary actually runs (this host has two: a Homebrew one on interactive PATHs that never
# quotes, and /usr/bin/openssl, what casa-planetexpress.service's minimal systemd PATH
# resolves to, which does). Match the quoted form first or an unquoted capture group
# swallows everything up to the comma *inside* the quotes, e.g. `"CloudFlare` for
# `"CloudFlare, Inc."`.
_CERT_CN_RE = re.compile(r'CN\s*=\s*(?:"([^"]+)"|([^,/\n]+))')
_CERT_O_RE = re.compile(r'O\s*=\s*(?:"([^"]+)"|([^,/\n]+))')


def _dn_value(m: "re.Match | None") -> str | None:
    """Pull whichever alternative (quoted or bare) matched _CERT_CN_RE/_CERT_O_RE."""
    if not m:
        return None
    return (m.group(1) or m.group(2)).strip()
_CERT_SAN_RE = re.compile(r"DNS:([^,\s]+)")
_CERT_ENDDATE_RE = re.compile(r"notAfter=(.+)")
_CERT_EXPIRING_SOON_DAYS = 30  # dashboard "RENEW SOON" amber tier
_CERT_EXPIRING_CRITICAL_DAYS = 7  # dashboard "EXPIRING" red tier


def _discover_cert_files() -> list[Path]:
    """Traefik's certificatesResolvers/ACME are disabled here (see check_certs()) --
    the certs it actually serves are static files declared via the file provider's
    tls.certificates[] blocks in ~/apps/network/proxy/dynamic/*.yml (that directory is
    exactly what providers.file.directory watches in traefik.yml). Read those
    declarations rather than globbing the certs directory directly: that directory also
    holds the internal CA's cert/key and a stray .csr, which aren't certs Traefik serves."""
    paths: list[Path] = []
    if not _TRAEFIK_DYNAMIC_DIR.is_dir():
        return paths
    for yml_path in sorted(_TRAEFIK_DYNAMIC_DIR.glob("*.yml")):
        try:
            data = yaml.safe_load(yml_path.read_text()) or {}
        except Exception as e:  # noqa: BLE001
            # A malformed dynamic config is exactly the kind of thing this check exists
            # to catch -- don't swallow it without a trace, even though it's rare enough
            # that surfacing it as its own dashboard row isn't worth the complexity here.
            log.warning(f"Skipping unparseable Traefik dynamic config {yml_path.name}: {e}")
            continue
        if not isinstance(data, dict):
            continue
        for entry in (data.get("tls") or {}).get("certificates") or []:
            cert_file = entry.get("certFile", "")
            if cert_file.startswith(_TRAEFIK_CERTS_CONTAINER_PREFIX):
                host_path = _TRAEFIK_CERTS_HOST_DIR / cert_file[len(_TRAEFIK_CERTS_CONTAINER_PREFIX):]
                if host_path not in paths:
                    paths.append(host_path)
    return paths


def _cert_expiry_status(days_remaining: int | None) -> str:
    if days_remaining is None:
        return "valid"
    if days_remaining <= 0:
        return "expired"
    if days_remaining <= _CERT_EXPIRING_CRITICAL_DAYS:
        return "expiring"
    if days_remaining <= _CERT_EXPIRING_SOON_DAYS:
        return "renew_soon"
    return "valid"


def _parse_cert_file(path: Path) -> dict:
    if not path.exists():
        return {"error": f"{path.name}: declared in Traefik's dynamic config but missing on disk", "resolver": path.stem}
    try:
        result = subprocess.run(
            ["openssl", "x509", "-in", str(path), "-noout", "-subject", "-issuer", "-ext", "subjectAltName", "-enddate"],
            capture_output=True, text=True, timeout=10, check=True,
        )
    except Exception as e:  # noqa: BLE001
        return {"error": f"{path.name}: openssl failed to read cert ({e})", "resolver": path.stem}
    out = result.stdout
    # -subject and -issuer both print a "...CN = ..." line -- search each field's own
    # line rather than the whole blob, or a blind CN regex could grab the issuer's CN
    # for a self-signed-style cert whose issuer line happens to come first.
    subject_line = next((ln for ln in out.splitlines() if ln.startswith("subject=")), "")
    issuer_line = next((ln for ln in out.splitlines() if ln.startswith("issuer=")), "")
    cn_match = _CERT_CN_RE.search(subject_line)
    # Issuer often has no CN (e.g. Cloudflare Origin CA's issuer is C/O/OU/L/ST only)
    # -- fall back to the organization name, still more useful than "?".
    issuer_match = _CERT_CN_RE.search(issuer_line) or _CERT_O_RE.search(issuer_line)
    end_match = _CERT_ENDDATE_RE.search(out)
    sans = _CERT_SAN_RE.findall(out)
    domain = _dn_value(cn_match) or path.stem
    if " " in domain and sans:
        # Cloudflare Origin Certs use a fixed, non-hostname CN ("CloudFlare Origin
        # Certificate") -- the real domain only shows up in the SANs, so prefer that
        # when the CN clearly isn't a hostname.
        domain = sans[0]
    expires = end_match.group(1).strip() if end_match else "?"
    days_left = None
    if end_match:
        try:
            expiry_dt = datetime.strptime(expires.replace(" GMT", ""), "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
            days_left = (expiry_dt - datetime.now(timezone.utc)).days
        except ValueError:
            pass
    return {
        "domain": domain,
        "sans": sans,
        "resolver": path.stem,  # not an ACME resolver -- these are static file-provider certs, labeled by source file
        "issuer": _dn_value(issuer_match) or "?",
        "expires": expires,
        # v20 names these fields by what the operator sees. Keep the old aliases for
        # snapshots/readers written before landing 1r; state files survive upgrades.
        "days_left": days_left,
        "tier": _cert_expiry_status(days_left),
        "life_pct": min(max(round((days_left or 0) / 365 * 100), 0), 100),
        "days_remaining": days_left,
        "status": _cert_expiry_status(days_left),
    }


def check_certs() -> list[dict]:
    """Read the TLS certs Traefik actually serves.

    ACME is disabled here (2026-07-03): the entire certificatesResolvers block in
    ~/apps/network/proxy/traefik.yml is commented out, so acme.json is dead legacy data
    nothing reads or writes -- a previous version of this function read that file and
    always came back empty, which is why the Certificate Vault panel showed "no
    certificates found" despite two real certs being live (an internal-CA wildcard for
    casalan.com, a Cloudflare origin cert for casaalmida.com). Both are declared as
    static files via Traefik's file provider instead, so this reads those declarations
    and inspects the actual cert files with openssl."""
    cert_files = _discover_cert_files()
    if not cert_files:
        return [{"note": "No TLS certificates declared in Traefik's file provider (~/apps/network/proxy/dynamic/*.yml)."}]
    parsed = [_parse_cert_file(p) for p in cert_files]
    # A cert that's declared but unreadable/missing gets its own explicit "kind": "error"
    # row instead of smuggling the message through "domain" -- the dashboard renders
    # these as their own card (red border, UNREADABLE in place of a domain), never
    # crammed into a table cell. Never dropped, whether it's the only cert or one of many.
    for c in parsed:
        if "error" in c:
            c["kind"] = "error"
    return parsed


def check_other_hosts() -> list[dict]:
    """The other Docker hosts from Core's SSH reading (state/hosts.json; docs/designs/multi-host.md release B). Never raises:
    a scan of this host must not fail because of another one. Not given to Hermes (see planet_express/core/remote_health.py)."""
    try:
        from planet_express.application import remote_health
        return remote_health.assess(config.MULTI_HOST, config.STATE_HOSTS)
    except Exception:  # noqa: BLE001
        log.exception("could not assess the other hosts")
        return []


# ── Entry points ──────────────────────────────────────────────────────────────
def run_full() -> dict:
    """Captain's full scan — all checks, returns complete snapshot."""
    log.info("Leela starting full system scan...")
    snapshot = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent": "casa_leela",
        "mode": "full",
        "containers": check_containers(),
        "stack_completeness": check_stack_completeness(),
        "disk": check_disk(),
        "docker_disk": check_docker_disk(),
        "mounts": check_mounts(),
        "unraid_exports": check_unraid_exports(),
        "nfs_mount_health": check_nfs_mount_health(),
        "vpn_port_forwarding": check_vpn_port_forwarding(),
        "system": check_system(),
        "backups": check_backups(),
        "services": check_services(),
        "image_candidates": check_images(),
        "certs": check_certs(),
        "other_hosts": check_other_hosts(),
    }
    n_issues = sum(1 for c in snapshot["containers"] if c.get("issue"))
    n_crash  = sum(1 for c in snapshot["containers"] if c.get("crash_looping"))
    n_disk   = sum(1 for d in snapshot["disk"] if d.get("alert"))
    n_missing_stacks = sum(1 for s in snapshot["stack_completeness"] if s.get("alert"))
    n_dupe_fsids = len(snapshot["unraid_exports"].get("duplicate_fsids", []))
    n_stale_mounts = sum(1 for m in snapshot["nfs_mount_health"] if m.get("alert"))
    n_nfs_probes = sum(1 for m in snapshot["nfs_mount_health"] if m.get("status") != "unknown")
    n_vpn_port_issues = 1 if snapshot["vpn_port_forwarding"].get("alert") else 0
    log.info(
        f"Leela scan complete — "
        f"{n_issues} container issue(s) ({n_crash} crash-looping), {n_disk} disk alert(s), "
        f"{n_missing_stacks} stack(s) incomplete or unreadable, "
        f"{len(snapshot['mounts']['missing'])} missing mount(s), "
        f"{n_dupe_fsids} duplicate Unraid fsid(s), "
        f"{n_stale_mounts} NFS alert(s) ({n_nfs_probes} probes ran), "
        f"{n_vpn_port_issues} VPN port-forwarding issue(s), "
        f"{sum(len(h['problems']) for h in snapshot['other_hosts'])} problem(s) on "
        f"{len(snapshot['other_hosts'])} other host(s) ({sum(1 for h in snapshot['other_hosts'] if not h['reading'])} not reading)"
    )
    return snapshot


def run_status() -> dict:
    """Quick status — containers + disk only. For /status command."""
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent": "casa_leela",
        "mode": "status",
        "containers": check_containers(),
        "disk": check_disk(),
        "services": check_services(),
    }


def run_updates() -> dict:
    """Image update candidates only. For /updates command."""
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent": "casa_leela",
        "mode": "updates",
        "image_candidates": check_images(),
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    parser = argparse.ArgumentParser(description="Leela — CasaMediaServer monitor")
    parser.add_argument("--status",  action="store_true", help="Quick status only")
    parser.add_argument("--updates", action="store_true", help="Image update check only")
    args = parser.parse_args()

    if args.status:
        result = run_status()
    elif args.updates:
        result = run_updates()
    else:
        result = run_full()

    print(json.dumps(result, indent=2))
