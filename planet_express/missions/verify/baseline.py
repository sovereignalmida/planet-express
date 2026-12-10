"""The finding normaliser (contract 10): ONE function turns a Leela full-scan snapshot into bounded, redacted findings.

The same function reads the baseline taken when the checkpoint is created and the fresh scan taken at verification,
so the two are comparable by construction. A finding is `{kind, resource_id, key_hash, severity}`:

* `resource_id` is a canonical contract-2.3 id, or the literal `unscoped` when the snapshot row cannot be tied to
  one. An `unscoped` finding counts as in scope for every mission (fail closed): it is never dropped;
* `key_hash` identifies the finding by what is wrong and where (never by volatile numbers or messages), so the same
  fault in two scans compares equal and a new fault of the same kind elsewhere does not;
* nothing free-form (container output, error text, paths beyond the resource id) is kept.

Every section of the typed scan is read by name (4.6, docs/designs/v4.6-typed-consumers.md). The sections in
`INFORMATIONAL` report facts, not faults, and are skipped. `other_hosts` gives one `unscoped` finding when any host has a
problem: that is what the generic scan of unknown sections gave it before the scan was typed.
"""

import hashlib
from collections.abc import Iterable
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from planet_express.core.state_models import CertError, MonitorSnapshot

from ..canonical import canonical_json, sha256_hex
from ..resources import DEFAULT_HOST, BadResource, canon, contains, split

UNSCOPED = "unscoped"
MAX_FINDINGS = 2000
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
# Sections that report facts, not faults (an update list, a disk-usage table, uptime and journal lines).
INFORMATIONAL = frozenset({"schema_version", "timestamp", "agent", "mode", "docker_disk", "image_candidates", "system"})
# The sections normalize() judges. With INFORMATIONAL, every field of MonitorSnapshot (pinned by a test).
JUDGED = frozenset({"stack_completeness", "containers", "disk", "mounts", "nfs_mount_health", "vpn_port_forwarding",
                    "unraid_exports", "services", "backups", "certs", "other_hosts"})


class TooManyFindings(ValueError):
    """More findings than can be compared. Never truncated: a truncated set could hide the one that matters."""


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    kind: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    resource_id: Annotated[StrictStr, Field(min_length=1, max_length=512)]
    key_hash: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
    severity: Annotated[StrictStr, Field(max_length=16)] = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.resource_id, self.key_hash)


def _key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()


def _sev(alert: str | None, default: str = "MEDIUM") -> str:
    value = str(alert or default).upper()
    return value if value in SEVERITIES else default


def _resource(text: str, host: str) -> str:
    try:
        return canon(text, host)
    except BadResource:
        return UNSCOPED


def _category(issue: str) -> str:
    for prefix, name in (("crash-looping", "crash_looping"), ("not running", "not_running"),
                         ("healthcheck failing", "unhealthy"), ("healthcheck still initialising", "starting_stuck")):
        if issue.startswith(prefix):
            return name
    return "issue"


def normalize(monitor: MonitorSnapshot, *, host: str = DEFAULT_HOST) -> list[Finding]:
    """The findings of one snapshot, deduplicated and sorted. Deterministic: the same host state gives identical records."""
    if not isinstance(monitor, MonitorSnapshot):
        raise TypeError("a scan snapshot is a MonitorSnapshot")
    out: dict[tuple[str, str, str], Finding] = {}

    def add(kind: str, resource: str, identity: str, severity: str) -> None:
        f = Finding(kind=kind, resource_id=resource, key_hash=_key(kind, resource, identity), severity=severity)
        out.setdefault(f.key, f)

    container_service: dict[str, str] = {}
    for row in monitor.stack_completeness:
        for name, info in row.services.items():
            if info.container is not None:
                container_service[info.container] = _resource(f"service:{row.stack}/{name}", host)

    for row in monitor.stack_completeness:
        if row.status == "unknown":
            add("stack_unreadable", _resource(f"stack:{row.stack}", host), "unknown", _sev(row.alert))
        for service in row.missing_services:
            add("service_missing", _resource(f"service:{row.stack}/{service}", host), "missing", _sev(row.alert, "HIGH"))

    for row in monitor.containers:
        if not row.issue and not row.crash_looping:
            continue
        category = _category(row.issue or "crash-looping")
        add("container_issue", container_service.get(row.name, UNSCOPED), f"{row.name}\0{category}",
            "HIGH" if row.crash_looping or category == "not_running" else "MEDIUM")

    for row in monitor.disk:
        if row.alert:
            add("disk_alert", _resource(f"path:{row.mount}", host), "alert", _sev(row.alert))

    for path in monitor.mounts.missing if monitor.mounts is not None else []:
        add("mount_missing", _resource(f"path:{path}", host), "missing", "HIGH")

    for row in monitor.nfs_mount_health:
        if row.alert:
            add("nfs_mount", _resource(f"path:{row.path}", host) if row.path is not None else UNSCOPED,
                f"{row.container}\0{row.status}", _sev(row.alert))

    vpn = monitor.vpn_port_forwarding
    if vpn is not None and vpn.alert:
        add("vpn_port", UNSCOPED, "alert", _sev(vpn.alert))

    for fsid in monitor.unraid_exports.duplicate_fsids if monitor.unraid_exports is not None else []:
        add("duplicate_fsid", UNSCOPED, fsid, "MEDIUM")

    for unit, state in monitor.services.items():
        if state != "active":
            add("unit_not_active", _resource(f"unit:{unit}", host), state, "HIGH")

    for label, job in monitor.backups.items():
        if job.result not in ("success", "unknown"):
            add("backup_failed", UNSCOPED, label, "MEDIUM")

    for row in monitor.certs:
        # kind == "error": a bare pre-redesign {"error": ...} row was never a finding here, and still is not (4.5 parity).
        if isinstance(row, CertError) and row.kind == "error":
            # Keyed on which cert (4.6): `resolver` is the cert file's stem, one cert per file. Never the error text, which
            # is free-form and can change wording between two scans of the same fault. Before 4.6 the key read
            # `domain`/`path`, which an error row never has, so every cert error was one finding and a second one that
            # appeared during a run was not seen as new.
            add("cert_error", UNSCOPED, str(row.resolver), "MEDIUM")

    # Another host's problems: one finding for the section, as the generic scan of an unknown section gave before 4.6
    # (any row with an issue, the first 200 hosts and the first 200 problems of each).
    if any(p.issue for h in monitor.other_hosts[:200] for p in h.problems[:200]):
        add("section:other_hosts", UNSCOPED, "other_hosts", "MEDIUM")

    if len(out) > MAX_FINDINGS:
        raise TooManyFindings("too many findings to compare")
    return sorted(out.values(), key=lambda f: f.key)


def baseline_document(findings: Iterable[Finding]) -> tuple[str, str]:
    """(canonical JSON, sha256) of a baseline: what is persisted next to the checkpoint and recorded in its manifest."""
    records = [f.model_dump(mode="json") for f in sorted(findings, key=lambda f: f.key)]
    doc = {"v": 1, "findings": records}
    return canonical_json(doc), sha256_hex(doc)


def load_baseline(text: str) -> list[Finding]:
    import json
    doc = json.loads(text)
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("findings"), list):
        raise ValueError("not a baseline document")
    return [Finding.model_validate(r) for r in doc["findings"]]


def in_scope(finding: Finding, scope_ids: Iterable[str], *, stacks_root: str | None = None) -> bool:
    """Unscoped findings are in scope for every mission. A resource finding is in scope when a scope id contains it OR it
    contains a scope id: a parent (stack, mount, path) fault can be caused by a narrow mission inside it."""
    if finding.resource_id == UNSCOPED:
        return True
    return any(contains(s, finding.resource_id, stacks_root=stacks_root)
               or contains(finding.resource_id, s, stacks_root=stacks_root) for s in scope_ids)


HOST_WIDE_KINDS = frozenset({"disk_alert"})            # a filesystem filling up: how full a disk is, not whether the run's files are there


def host_wide(finding: Finding, scope_ids: Iterable[str], *, stacks_root: str | None = None) -> bool:
    """A finding about the host as a whole, not about what the run was given: a path or mount OUTSIDE the stacks root that only
    contains the run's scope (the root disk passing its alert line, live M-34) and that no scope id names. rc14.7, the operator's
    call: such a finding is shown with the result but does not fail it. A finding on the run's own stacks, services or files, an
    unscoped finding, and a path under the stacks root still do."""
    rid = finding.resource_id
    if rid == UNSCOPED or finding.kind not in HOST_WIDE_KINDS:
        return False                                     # a missing or failing mount under the run's files is the run's business (review)
    try:
        _, kind, name = split(rid)
    except (BadResource, ValueError):
        return False
    if kind not in ("path", "mount"):
        return False
    root = (stacks_root or "").rstrip("/")
    if root and (name == root or name.startswith(root + "/")):
        return False                                     # a path inside the stacks root is the stacks' business
    scope = list(scope_ids)
    return not any(contains(s, rid, stacks_root=stacks_root) for s in scope)


# The one key every cert error had before 4.6 (identity ""). v5: remove with the other compatibility shims.
_PRE_4_6_CERT_ERROR_KEY = ("cert_error", UNSCOPED, _key("cert_error", UNSCOPED, ""))


def new_findings(baseline: Iterable[Finding], fresh: Iterable[Finding]) -> list[Finding]:
    """Findings in `fresh` that the baseline did not have.

    A baseline saved before 4.6 holds every cert error under one key, so it cannot say which cert was broken. Against such
    a baseline every fresh cert error counts as already there, which is exactly how 4.5 compared them. Without this, a
    mission checkpointed before the upgrade and verified after it would fail on a cert error it found already broken."""
    seen = {f.key for f in baseline}
    legacy_cert_errors = _PRE_4_6_CERT_ERROR_KEY in seen
    return [f for f in fresh if f.key not in seen and not (legacy_cert_errors and f.kind == "cert_error")]
