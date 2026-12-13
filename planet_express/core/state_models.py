"""
planet_express/core/state_models.py — versioned models for Planet Express's on-disk state files.

Producers write through these models at the file boundary (right before the
write_text() call) rather than restructuring producer internals — the goal is a
validated, versioned contract so a future consumer (the read-only dashboard) can
detect a shape change via schema_version instead of a silent KeyError, not an
exhaustive schema of every nested dict.

Findings comes from LLM output and uses extra="allow" -- Hermes
already have documented fallback paths for malformed LLM JSON, and machine-generated
content should tolerate shape drift rather than crash the pipeline. MonitorSnapshot/
RunStatus/UpdateHistory are internally-produced and stay strict.
"""

from typing import Annotated, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)


class _Row(BaseModel):
    """A scan row (docs/designs/v4.4-scan-records.md): strict keys, so a misspelt one fails where the row is built, and saved
    exactly as Leela always wrote it. A field named in _OMIT_WHEN_DEFAULT is left out while it holds its default, so the saved
    JSON, and the scan_id hashed from it, are what they were before the rows were typed. A field named in _OMIT_WHEN_UNSET is
    left out unless it was given, so a row keeps exactly the keys it was built or read with: for a section whose paths each
    write only the keys they have (v4.5-scan-sections.md), even a null one. Fields are declared in the order Leela wrote its
    keys."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    _OMIT_WHEN_DEFAULT: ClassVar[frozenset[str]] = frozenset()
    _OMIT_WHEN_UNSET: ClassVar[frozenset[str]] = frozenset()

    @model_serializer(mode="wrap")
    def _compact(self, handler):
        data = handler(self)
        fields = type(self).model_fields
        given = self.model_fields_set
        return {key: value for key, value in data.items()
                if not (key in self._OMIT_WHEN_DEFAULT and value == fields[key].default)
                and not (key in self._OMIT_WHEN_UNSET and key not in given)}


class ContainerRow(_Row):
    """One container in a scan (casa_leela.check_containers)."""
    _OMIT_WHEN_DEFAULT = frozenset({"restart_count_read", "crash_looping", "finished_one_shot", "issue"})

    name: str
    id: str = ""
    status: str = ""                       # docker ps's own words, e.g. "Up 2 days (healthy)", "Exited (0) 3 hours ago"
    image: str = ""
    health: Literal["", "healthy", "unhealthy", "starting"] = ""
    restart_count: int = 0                 # Docker's running total: information only
    restart_count_read: bool = True        # saved only as false: inspect failed, so restart_count is no baseline
    restarts_since_last_scan: int | None = None
    crash_looping: bool = False            # saved only as true
    finished_one_shot: bool = False        # saved only as true (planet_express/core/one_shot.py)
    issue: str | None = None               # saved only when there is one

    @property
    def up(self) -> bool:
        return self.status.startswith("Up")


class ServiceObservation(_Row):
    """One compose service inside a stack row."""
    _OMIT_WHEN_DEFAULT = frozenset({"container"})

    status: Literal["healthy", "unknown", "failing"]
    state: str                             # e.g. "running(healthy)", "exited(0), finished one-shot", "absent"
    container: str | None = None           # saved only when exactly one container is behind the service


class StackRow(_Row):
    """One stack in a scan (casa_leela.check_stack_completeness). An unreadable stack has status "unknown", an error and no
    counts."""
    _OMIT_WHEN_DEFAULT = frozenset({"expected_count", "present_count", "alert", "error"})

    stack: str
    status: Literal["complete", "incomplete", "unknown"]          # required: Leela always writes it, and no default is honest
    expected_count: int | None = None
    present_count: int | None = None
    missing_services: list[str] = []
    services: dict[str, ServiceObservation] = {}
    alert: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] | None = None
    error: str | None = None


# ── The other scan sections (docs/designs/v4.5-scan-sections.md) ──────────────────────────────────────────────────────────

class DiskRow(_Row):
    """One mount (casa_leela.check_disk)."""
    _OMIT_WHEN_DEFAULT = frozenset({"alert"})

    mount: str
    source: str = ""
    used_pct: int
    alert: Literal["HIGH", "CRITICAL"] | None = None      # saved only at 80% and over


class DockerDiskRow(_Row):
    """One line of `docker system df`, in Docker's own words (casa_leela.check_docker_disk)."""
    type: str
    total_count: str = ""
    active: str = ""
    size: str = ""
    reclaimable: str = ""


class DockerDisk(_Row):
    """`docker system df`, and where Docker keeps its data (4.8.1): the data root and the mount that holds it, which is the
    disk safe prune watches. Both are left out when Leela could not read them, as in every scan before 4.8.1."""
    _OMIT_WHEN_UNSET = frozenset({"root_dir", "root_mount"})

    rows: list[DockerDiskRow] = []
    root_dir: str | None = None
    root_mount: str | None = None


class Mounts(_Row):
    """casa_leela.check_mounts."""
    active_count: int = 0
    missing: list[str] = []
    unarmed_automounts: list[str] = []


class UnraidExports(_Row):
    """casa_leela.check_unraid_exports: unreachable carries an error, reachable may carry an alert."""
    _OMIT_WHEN_DEFAULT = frozenset({"error", "alert"})

    reachable: bool
    error: str | None = None
    duplicate_fsids: list[str] = []
    alert: Literal["HIGH"] | None = None


class NfsProbe(_Row):
    """One probed NFS-backed path (casa_leela._probe_nfs_mount). mount and nfs are saved even when null (a watchlist row)."""
    _OMIT_WHEN_DEFAULT = frozenset({"error", "alert"})

    container: str
    path: str
    mount: str | None = None
    nfs: str | None = None
    status: Literal["ok", "stale", "unavailable", "timeout", "error"]
    error: str | None = None
    alert: Literal["MEDIUM", "HIGH"] | None = None


class NfsDiscoveryFailure(_Row):
    """The single row casa_leela.check_nfs_mount_health writes when it could not discover what to probe."""
    container: None = None
    path: None = None
    status: Literal["unknown"]
    error: str
    alert: Literal["MEDIUM"]


NfsRow = Annotated[NfsProbe | NfsDiscoveryFailure, Field(discriminator="status")]


class VpnPortForwarding(_Row):
    """casa_leela.check_vpn_port_forwarding. Every path writes reachable and then only the keys it has, in this order: a key is
    saved when the path wrote it, even as null (gluetun can answer {"port": null})."""
    _OMIT_WHEN_UNSET = frozenset({"error", "gluetun_port", "qbit_port", "alert", "issue", "within_renewal_grace",
                                  "grace_evidence", "grace_evidence_seconds"})

    reachable: bool
    error: str | None = None
    gluetun_port: int | None = None        # 0 when gluetun has no forwarded port
    qbit_port: int | None = None
    alert: Literal["HIGH"] | None = None
    issue: str | None = None
    within_renewal_grace: bool = False     # saved only as true
    grace_evidence: str | None = None
    grace_evidence_seconds: int | None = None


class SystemInfo(_Row):
    """casa_leela.check_system: always all four keys."""
    memory_summary: str = ""
    uptime: str = ""
    recent_errors: list[str] = []
    recent_error_count: int = 0


class BackupJob(_Row):
    """One Borg job (casa_leela.check_backups), in systemd's own words. next_run and cadence_hours are absent from a scan
    written before Leela recorded them, and the dashboard tells that apart, so they are saved only when set."""
    _OMIT_WHEN_DEFAULT = frozenset({"next_run", "cadence_hours"})

    state: str = "unknown"
    result: str = "unknown"
    exit_code: str = "?"
    last_run: str = "n/a"
    next_run: str | None = None
    last_trigger: str = "n/a"
    cadence_hours: int | None = None


class ImageCandidate(_Row):
    """A :latest image old enough to be an update candidate (casa_leela.check_images)."""
    repo: str
    tag: str = ""
    created: str = ""
    id: str = ""
    stale_days: int = 0


CertTier = Literal["valid", "renew_soon", "expiring", "expired"]


class CertRow(_Row):
    """A cert Traefik serves (casa_leela._parse_cert_file). days_remaining and status are the pre-1r names of days_left and
    tier, still written for older readers. Leela writes every key; a row from an older scan keeps only the keys it had, so the
    template's own fallbacks (resolver "?", life_pct computed from days_left) still apply to it."""
    _OMIT_WHEN_UNSET = frozenset({"sans", "resolver", "issuer", "expires", "days_left", "tier", "life_pct", "days_remaining",
                                  "status"})

    domain: str
    sans: list[str] = []
    resolver: str = ""
    issuer: str = "?"
    expires: str = "?"
    days_left: int | None = None
    tier: CertTier | None = None
    life_pct: int = 0
    days_remaining: int | None = None
    status: CertTier | None = None

    @model_validator(mode="before")
    @classmethod
    def _fill_one_name_from_the_other(cls, data):
        """A row written before 1r has only days_remaining/status. Readers fall back from one name to the other with
        .get(new, .get(old)), and a missing key saved as null would defeat that, so a missing name takes its partner's value
        (Codex review, 4.5). Leela always writes both, so a current row is unchanged."""
        if isinstance(data, dict):
            for new_name, old_name in (("days_left", "days_remaining"), ("tier", "status")):
                if new_name not in data and old_name in data:
                    data = {**data, new_name: data[old_name]}
                elif old_name not in data and new_name in data:
                    data = {**data, old_name: data[new_name]}
        return data


class CertError(_Row):
    """A declared cert that could not be read. A scan from before the redesign wrote a bare {"error": ...}."""
    _OMIT_WHEN_DEFAULT = frozenset({"resolver", "kind"})

    error: str
    resolver: str | None = None
    kind: Literal["error"] | None = None


class CertNote(_Row):
    """The single row written when no cert is declared at all."""
    note: str


# No shared tag: each kind forbids the others' keys, so exactly one validates.
CertEntry = CertRow | CertError | CertNote


class HostProblem(_Row):
    """One container problem on another host (planet_express/application/remote_health.assess)."""
    name: str
    image: str = ""
    state: str = ""
    health: str = ""
    restart_count: int = 0
    issue: str
    crash_looping: bool = False


class OtherHost(_Row):
    """Another Docker host, from Core's SSH reading (remote_health.assess)."""
    host: str
    ssh: str
    link: str | None = None
    reading: bool
    reason: str | None = None
    total: int | None = None
    names: list[str] = []
    starting: list[str] = []
    problems: list[HostProblem] = []


_OBJECT_SECTIONS = ("docker_disk", "mounts", "unraid_exports", "vpn_port_forwarding", "system")


class MonitorSnapshot(BaseModel):
    """A Leela scan, as saved to state/latest_monitor.json. Every section is typed. A section the scan's mode did not collect is
    an empty list or dict, and for the five object sections that is None here and {} on disk, as it always was."""
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    timestamp: str
    agent: str = "casa_leela"
    mode: Literal["full", "status", "updates"] = "full"
    containers: list[ContainerRow] = []
    stack_completeness: list[StackRow] = []
    disk: list[DiskRow] = []
    docker_disk: DockerDisk | None = None
    mounts: Mounts | None = None
    unraid_exports: UnraidExports | None = None
    nfs_mount_health: list[NfsRow] = []
    vpn_port_forwarding: VpnPortForwarding | None = None
    system: SystemInfo | None = None
    backups: dict[str, BackupJob] = {}
    services: dict[str, Literal["active", "inactive", "unknown"]] = {}
    image_candidates: list[ImageCandidate] = []
    certs: list[CertEntry] = []
    # The other Docker hosts (release B of docs/designs/multi-host.md): reported and recorded, never planned.
    other_hosts: list[OtherHost] = []

    @field_validator(*_OBJECT_SECTIONS, mode="before")
    @classmethod
    def _not_collected_from_empty(cls, value):
        return None if value == {} else value

    @field_serializer(*_OBJECT_SECTIONS, mode="wrap")
    def _not_collected_as_empty(self, value, handler):
        return {} if value is None else handler(value)


class Findings(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: int = 1
    analyzed_at: str
    findings: list[dict] = []
    has_critical: bool = False
    has_high: bool = False
    update_candidates: list[dict] = []


class RunStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    state: str
    # Kept as the pipeline's "what is it busy with" fields: a typed execution puts its id here
    # while it runs. The shell-plan meaning ("a plan card is waiting") went in slice 5b-5.
    pending_plan_id: str | None = None
    pending_msg_id: int | None = None
    updated_at: str


class UpdateHistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ts: str
    stack: str
    service: str
    host: str | None = None        # 3B: an update on another host (its alias); None is this host
    # service_image_id() legitimately returns None (e.g. a stopped service with no
    # container to inspect) -- these must stay optional, not required strings.
    old_id: str | None = None
    new_id: str | None = None
    status: str
    reason: str | None = None


class UpdateHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    entries: list[UpdateHistoryEntry] = []
