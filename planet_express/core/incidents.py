"""Deterministic incident observations derived from Leela monitor snapshots."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from planet_express.core.redact import redact
from planet_express.core.state_models import (
    CertError,
    CertNote,
    MonitorSnapshot,
    NfsDiscoveryFailure,
)

FINGERPRINT_VERSION = 1
MAX_IDENTITY_CHARS = 512
MAX_TEXT_CHARS = 1024
CRITICAL_IMAGES = ("postgres", "redis", "elasticsearch", "mariadb", "mysql", "valkey", "mongo")


@dataclass(frozen=True)
class Observation:
    fingerprint: str
    fingerprint_version: int
    kind: str
    resource: str
    condition: str
    severity: str | None
    summary: str
    details: dict

    def as_dict(self) -> dict:
        return asdict(self)


def _text(value) -> str:
    return redact(str(value)[:4096])[:MAX_TEXT_CHARS]


def fingerprint(kind: str, resource: str) -> str:
    if not kind or not resource or len(kind) > 64 or len(resource) > MAX_IDENTITY_CHARS:
        raise ValueError("invalid incident identity")
    raw = json.dumps(
        {"version": FINGERPRINT_VERSION, "kind": kind, "resource": resource},
        sort_keys=True, separators=(",", ":"),
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def scan_id(snapshot: dict) -> str:
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _observation(kind, resource, condition, severity, summary, details=None):
    resource = str(resource or "").strip()
    return Observation(
        fingerprint(kind, resource), FINGERPRINT_VERSION, kind, resource, condition, severity,
        _text(summary), {key: _text(value) if isinstance(value, str) else value
                         for key, value in (details or {}).items()},
    )


def _starting(state: str) -> bool:
    """'running(starting)', or several components where none is worse than starting."""
    parts = [part.strip().lower() for part in state.split(",")]
    return (any(part == "running(starting)" for part in parts)
            and all(part in ("running", "running(healthy)", "running(starting)") for part in parts))


def observations_from_snapshot(monitor: MonitorSnapshot) -> list[Observation]:
    """One observation per thing a full scan judged. Read from the typed scan: each value and default below is the one the
    dict reader before 4.6 got from the saved form (docs/designs/v4.6-typed-consumers.md, golden-parity tested)."""
    observations = []

    for item in monitor.containers:
        name = item.name
        if not name:
            continue
        if item.issue or item.crash_looping:
            condition = "failing"
            image = item.image.lower()
            exit_match = re.match(r"^Exited \((-?\d+)\)", item.status)
            nonzero_exit = exit_match is not None and int(exit_match[1]) != 0
            critical_failure = any(x in image for x in CRITICAL_IMAGES) and (item.health == "unhealthy" or nonzero_exit)
            severity = "HIGH" if item.crash_looping or critical_failure else "MEDIUM"
            summary = item.issue or "container is crash-looping"
        elif item.health == "starting":
            condition, severity, summary = "unknown", None, "healthcheck is starting"
        else:
            condition, severity, summary = "healthy", None, "container is healthy"
        observations.append(_observation("container_health", name, condition, severity, summary, {
            "status": item.status, "health": item.health, "image": item.image, "restart_count": item.restart_count,
        }))

    # The other Docker hosts (release B). Their own kinds, never `container_health`: the command service acts on
    # `container_health` incidents as local containers, and a container on another host must never be one of those.
    for host in monitor.other_hosts:
        alias = host.ssh
        if not alias:
            continue
        observations.append(_observation(
            "remote_host", alias, "healthy" if host.reading else "failing", None if host.reading else "MEDIUM",
            f"{host.host} is reading" if host.reading else f"{host.host}: {host.reason or 'no fresh reading'}",
            {"host": host.host}))
        if not host.reading:
            continue                                   # its containers are not judged on old values
        failing = {p.name: p for p in host.problems if p.name}
        starting = set(host.starting)
        for name in host.names:
            p = failing.get(name)
            resource = f"{alias}/{name}"
            if p is None and name in starting:
                observations.append(_observation("remote_container", resource, "unknown", None, "healthcheck is starting",
                                                 {"host": host.host}))
                continue
            if p is None:
                observations.append(_observation("remote_container", resource, "healthy", None, "container is healthy",
                                                 {"host": host.host}))
                continue
            critical = any(x in p.image.lower() for x in CRITICAL_IMAGES)
            severity = "HIGH" if p.crash_looping or critical else "MEDIUM"
            observations.append(_observation("remote_container", resource, "failing", severity, p.issue or "failing", {
                "host": host.host, "state": p.state, "health": p.health, "image": p.image,
                "restart_count": p.restart_count}))

    for item in monitor.stack_completeness:
        stack = item.stack
        if not stack:
            continue
        unknown = [value for value in item.services.values() if value.status == "unknown"]
        has_unknown = item.status == "unknown" or bool(unknown)
        # 5.2.1: a member whose healthcheck is still starting is not known yet, which is not a problem: the stack opens no
        # incident for it (the container's own observation turns failing once its grace has run out).
        starting_only = item.status != "unknown" and bool(unknown) and all(_starting(value.state) for value in unknown)
        if has_unknown:
            condition, severity = "unknown", item.alert or (None if starting_only else "MEDIUM")
        elif item.alert:
            condition, severity = "failing", item.alert
        else:
            condition, severity = "healthy", None
        summary = item.error or (
            f"missing services: {', '.join(item.missing_services)}" if item.missing_services else f"stack is {condition}"
        )
        observations.append(_observation("stack_completeness", stack, condition, severity, summary, {
            "missing_services": [_text(v) for v in item.missing_services[:100]],
            "expected_count": item.expected_count, "present_count": item.present_count,
        }))

    for item in monitor.disk:
        if not item.mount:
            continue
        observations.append(_observation("disk_usage", item.mount, "failing" if item.alert else "healthy",
                                         item.alert, f"disk usage is {item.used_pct}%", {
                                             "source": item.source, "used_pct": item.used_pct,
                                         }))

    mounts = monitor.mounts
    if mounts is not None:
        missing = mounts.missing
        observations.append(_observation("configured_mounts", "host-mounts",
                                         "failing" if missing else "healthy",
                                         "HIGH" if missing else None,
                                         f"missing mounts: {', '.join(missing)}" if missing else "mounts reachable",
                                         {"missing": [_text(v) for v in missing[:100]]}))
        unarmed = mounts.unarmed_automounts
        observations.append(_observation("automounts_armed", "host-automounts",
                                         "failing" if unarmed else "healthy",
                                         "MEDIUM" if unarmed else None,
                                         f"automounts not armed: {', '.join(unarmed)}" if unarmed else "automounts armed",
                                         {"unarmed": [_text(v) for v in unarmed[:100]]}))

    unraid = monitor.unraid_exports
    if unraid is not None:
        if unraid.reachable is False:
            condition, severity = "unknown", "MEDIUM"
            summary = unraid.error if unraid.error is not None else "Unraid unreachable"
        elif unraid.duplicate_fsids or unraid.alert:
            condition, severity, summary = "failing", "HIGH", "duplicate Unraid NFS fsids"
        else:
            condition, severity, summary = "healthy", None, "Unraid exports are healthy"
        observations.append(_observation("unraid_exports", "unraid", condition, severity, summary, {
            "duplicate_fsids": [_text(v) for v in unraid.duplicate_fsids[:100]],
        }))

    for item in monitor.nfs_mount_health:
        if isinstance(item, NfsDiscoveryFailure):
            observations.append(_observation("nfs_discovery", "mount-discovery", "unknown", item.alert, item.error))
            continue
        if not item.container or not item.path or item.status == "unavailable":
            continue
        observations.append(_observation("nfs_mount", f"{item.container}:{item.path}",
                                         "healthy" if item.status == "ok" else "failing", item.alert,
                                         item.error if item.error is not None else f"NFS mount is {item.status}", {
                                             "status": item.status, "mount": item.mount, "nfs": item.nfs,
                                         }))

    vpn = monitor.vpn_port_forwarding
    if vpn is not None:
        if vpn.alert:
            condition, severity = "failing", vpn.alert
        elif vpn.within_renewal_grace:
            # Something IS wrong -- no forwarded port, or one qBittorrent is not using. It is
            # only not yet actionable, because ProtonVPN's two-hourly rotation clears it for
            # up to a cycle on its own (see check_vpn_port_forwarding). Calling that healthy
            # would be one more tile healthier than the host it describes.
            condition, severity = "unknown", "MEDIUM"
        else:
            condition, severity = "healthy", None
        observations.append(_observation("vpn_port_forwarding", "gluetun-qbittorrent",
                                         condition, severity,
                                         vpn.issue if "issue" in vpn.model_fields_set else "VPN port forwarding is healthy", {
                                             "reachable": vpn.reachable,
                                             "gluetun_port": vpn.gluetun_port,
                                             "qbit_port": vpn.qbit_port,
                                             "grace_evidence": vpn.grace_evidence,
                                             "grace_evidence_seconds": vpn.grace_evidence_seconds,
                                         }))

    for name, job in monitor.backups.items():
        if not name:
            continue
        healthy = job.result == "success" and job.last_run not in ("", "n/a")
        observations.append(_observation("backup_job", name, "healthy" if healthy else "failing",
                                         None if healthy else "HIGH",
                                         "backup completed successfully" if healthy else "backup result or last run is unhealthy", {
                                             "result": job.result,
                                             "last_run": job.last_run,
                                         }))

    for unit, status in monitor.services.items():
        if not unit:
            continue
        healthy = status == "active"
        observations.append(_observation("systemd_service", unit, "healthy" if healthy else "failing",
                                         None if healthy else "MEDIUM", f"service is {status}", {"status": status}))

    cert_severity = {"expired": "CRITICAL", "expiring": "HIGH", "renew_soon": "MEDIUM"}
    for cert in monitor.certs:
        if isinstance(cert, CertNote) or not cert.resolver:
            continue
        if isinstance(cert, CertError):
            severity, summary = ("HIGH" if cert.error else None), cert.error
            status, domain, days_remaining = None, "", None
        else:
            status = cert.tier
            severity = cert_severity.get(status)
            # The detail key stays days_remaining: it is part of the incident record open incidents already hold (5.0).
            summary, domain, days_remaining = f"certificate is {status or 'valid'}", cert.domain, cert.days_left
        observations.append(_observation("tls_certificate", cert.resolver,
                                         "failing" if severity else "healthy", severity, summary, {
                                             "domain": domain, "status": status or "valid",
                                             "days_remaining": days_remaining,
                                         }))

    return sorted(observations, key=lambda item: (item.kind, item.resource))
