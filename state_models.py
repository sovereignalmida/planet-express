"""
state_models.py — versioned models for Planet Express's on-disk state files.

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

from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, model_serializer


class _Row(BaseModel):
    """A scan row (docs/designs/v4.4-scan-records.md): strict keys, so a misspelt one fails where the row is built, and saved
    exactly as Leela always wrote it. A field named in _OMIT_WHEN_DEFAULT is left out while it holds its default, so the saved
    JSON, and the scan_id hashed from it, are what they were before the rows were typed. Fields are declared in the order Leela
    wrote its keys."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    _OMIT_WHEN_DEFAULT: ClassVar[frozenset[str]] = frozenset()

    @model_serializer(mode="wrap")
    def _compact(self, handler):
        data = handler(self)
        fields = type(self).model_fields
        return {key: value for key, value in data.items()
                if not (key in self._OMIT_WHEN_DEFAULT and value == fields[key].default)}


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


class MonitorSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    timestamp: str
    agent: str = "casa_leela"
    mode: Literal["full", "status", "updates"] = "full"
    containers: list[ContainerRow] = []
    stack_completeness: list[StackRow] = []
    disk: list[dict] = []
    docker_disk: dict = {}
    mounts: dict = {}
    unraid_exports: dict = {}
    nfs_mount_health: list[dict] = []
    vpn_port_forwarding: dict = {}
    system: dict = {}
    backups: dict = {}
    services: dict = {}
    image_candidates: list[dict] = []
    certs: list[dict] = []
    # The other Docker hosts (release B of docs/designs/multi-host.md): reported and recorded, never planned.
    other_hosts: list[dict] = []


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
