"""Validated, canonical runbook documents for the schema-v5 execution boundary."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

Risk = Literal["R0", "R1", "R2", "R3", "R4"]
RollbackKind = Literal["none", "conditional", "automatic"]
PortNumber = Annotated[int, Field(ge=1, le=65535)]
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_RISK_ORDER = {value: index for index, value in enumerate(("R0", "R1", "R2", "R3", "R4"))}


def _no_dotdot(value: str) -> str:
    if ".." in value:
        raise ValueError("must not contain '..'")
    return value


# The approved document validates names on its own, so a stored plan can never carry a path-like or
# shell-looking target even before execution re-resolves it (own review, T38). Same rules as
# actions._NAME_RE / _CONTAINER_NAME_RE.
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"), AfterValidator(_no_dotdot)]
ContainerName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")]
ContainerId = Annotated[str, Field(pattern=r"^[0-9a-f]{12,64}$")]
_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9@_.:-]{1,200}\.(service|timer|mount|socket|target|path)$")
# MOS init.d script names -- the same charset casa_bender._SUDO_SERVICE_RE accepts, so a name that
# validates here is one the gate can ever permit (and no '.', '@', ':' to smuggle in).
_INITD_UNIT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _unit_name_for_provider(value: str) -> str:
    """A unit name is a systemd unit (`casa-stacks.service`) or, on a MOS host, an init.d script
    (`cron`). Which one is a property of the host (`HOST_CONTROL_PROVIDER`), the same switch
    `bender._check_sudo_allowlist()` uses -- never of the document, so a plan cannot pick the
    laxer shape for itself. Imported lazily: this module is a pure schema and must not load config
    at import time."""
    from planet_express.agents import bender as casa_bender

    if casa_bender.HOST_CONTROL_PROVIDER == "mos":
        pattern, what = _INITD_UNIT_RE, "an init.d script name (letters, digits, '-' and '_')"
    else:
        pattern, what = _SYSTEMD_UNIT_RE, "a systemd unit name with a type suffix"
    if not pattern.fullmatch(value):
        raise ValueError(f"must be {what}")
    return value


UnitName = Annotated[str, AfterValidator(_no_dotdot), AfterValidator(_unit_name_for_provider)]
AbsolutePath = Annotated[str, Field(pattern=r"^/[^\x00]{1,4095}$"), AfterValidator(_no_dotdot)]
LogMatch = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[\x20-\x7e]+$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Reference(StrictModel):
    from_step: int = Field(ge=1)
    output: str = Field(min_length=1)


class Empty(StrictModel):
    pass


class ServiceParams(StrictModel):
    stack: Name
    service: Name


class StackParams(StrictModel):
    stack: Name


class WaitParams(StrictModel):
    seconds: int = Field(ge=1, le=300)


class CheckContainerParams(StrictModel):
    expect: Literal["running", "healthy", "stopped"]


class CheckNfsPathParams(StrictModel):
    """5.2 known repairs: the container's NFS-backed bind destinations to read after a restart (`stat` in the container)."""
    paths: list[AbsolutePath] = Field(min_length=1, max_length=20)


class CheckLogParams(StrictModel):
    match: LogMatch
    port: PortNumber | Reference | None = None


class ComposeWriteParams(StrictModel):
    """One compose file, written by content hash. The content itself is a runbook artifact, so the
    approved document carries exactly what will be written (design §4.6)."""

    stack: Name
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Exactly one of these: what the file must currently be for the write to happen at all.
    expected_old_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_absent: bool | None = None

    @model_validator(mode="after")
    def one_expectation(self) -> ComposeWriteParams:
        edit = self.expected_old_sha256 is not None
        create = self.expected_absent is not None
        if edit == create:
            raise ValueError("compose.write needs exactly one of expected_old_sha256 or expected_absent")
        if create and self.expected_absent is not True:
            raise ValueError("expected_absent is only meaningful as true")
        return self


class ComposeRestoreParams(StrictModel):
    """The inverse of one `compose.write`. Never proposed by anyone: `engine.plan_rollback` builds
    it from what that step recorded, with a server-built binding (design §4.6)."""

    stack: Name


class UnitActionParams(StrictModel):
    action: Literal["start", "stop", "restart"]
    unit: UnitName


class ComposeBinding(StrictModel):
    compose_path: AbsolutePath
    compose_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    project: Name


class ServiceBinding(ComposeBinding):
    # The Compose service the container belongs to: container-only steps (check.*, read.*) carry no
    # service in their params, so the binding must hold the full identity (Codex review, T38).
    service: Name
    container: ContainerName
    container_id: ContainerId


class StackBinding(ComposeBinding):
    services: list[Name] = Field(min_length=1)


class BoundStack(StrictModel):
    stack: Name
    compose_path: AbsolutePath
    compose_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    project: Name
    services: list[Name] = Field(min_length=1)


class StackSetBinding(StrictModel):
    stacks: list[BoundStack] = Field(min_length=1)


class UnitBinding(StrictModel):
    unit: UnitName


class FileIdentity(StrictModel):
    """A file's identity on this host: device and inode. Content is not identity — two files can
    hold the same bytes (design §4.6, Codex T43)."""

    dev: int = Field(ge=0)
    ino: int = Field(ge=0)


class ComposeRestoreBinding(StrictModel):
    """Everything the restore needs, as the write recorded it."""

    compose_path: AbsolutePath
    project: Name
    written_sha256: Sha256
    backup_path: AbsolutePath | None = None
    previous_sha256: Sha256 | None = None
    created_file: bool = False
    created_directory: bool = False
    directory_inode: int | None = None
    # Carried so the delete can re-check it at the moment of deleting, not only when the plan was
    # built: an approval sits between the two, and another writer can replace the file in that
    # window (Codex, T43).
    staged_file: FileIdentity | None = None


class ComposeWriteBinding(StrictModel):
    """Where the write lands, resolved at proposal time with no symlink anywhere on the path, and
    whether the stack directory existed then — the inverse needs that to know what it created."""

    compose_path: AbsolutePath
    project: Name
    directory_existed: bool


# An image id as Docker prints it, normalised to bare hex before it is stored (Zoidberg's
# _normalize_image_id: `compose images -q` prints bare hex, `image inspect` prints sha256:<hex>).
ImageId = Annotated[str, Field(pattern=r"^[0-9a-f]{12,64}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
# A canonical mutable reference, `name:tag`, optionally registry- and namespace-qualified. A
# digest-pinned reference (`repo@sha256:…`) has no tag to move and is deliberately not matched:
# those services are ineligible for a canary update (design §4.5).
# 512 is the same bound `actions.is_canary_reference` applies: Docker's own 255-character limit is
# on the repository name alone, so a registry-qualified reference with a long tag can legitimately
# be longer. The two must agree, or a deploy that succeeded would fail output validation and be
# recorded as a crash (Codex, T42).
IMAGE_REFERENCE_MAX = 512
# The ONE definition of a reference a canary may move, used by the eligibility check (`actions.is_canary_reference`)
# and by this output schema alike. A reference with no tag at all (`redis`, `golift/unpackerr`) is `:latest` to
# Docker, so it is mutable too; a registry port (`host:5000/app`) is not a tag. No lookaheads: pydantic's regex
# engine does not support them.
_TAGGED_REFERENCE = r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]*:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}"
_UNTAGGED_REFERENCE = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*(?::[0-9]+)?(?:/[a-zA-Z0-9_.-]+)*"
IMAGE_REFERENCE_PATTERN = rf"^(?:{_TAGGED_REFERENCE}|{_UNTAGGED_REFERENCE})$"
ImageReference = Annotated[
    str,
    Field(min_length=3, max_length=IMAGE_REFERENCE_MAX, pattern=IMAGE_REFERENCE_PATTERN),
    AfterValidator(_no_dotdot),
]


class StackServiceOutput(StrictModel):
    project: Name
    service: Name
    container_name: ContainerName
    container_id: ContainerId


StackServiceOutputs = Annotated[list[StackServiceOutput], Field(min_length=1)]


# ── Another host (multi-host level 3, docs/designs/multi-host-level-3.md §5) ──────────────────────────────────────────────
# A step names a host by carrying `host` in its params. A step without it is local and validates, dumps and hashes exactly as
# before level 3: the remote models below are only ever chosen when `host` is present, so no local plan gains a field.
SshAlias = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
ProjectName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]      # Compose's own project-name rule
EngineId = Annotated[str, Field(pattern=r"^[A-Za-z0-9:_-]{1,128}$")]
FullContainerId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _no_dotdot_component(value: str) -> str:
    if ".." in value.split("/"):
        raise ValueError("must not contain a '..' component")
    return value


# The same character set the act channel accepts (integrations.ssh_act.PATH_RE): a path PE sends to another host.
RemotePath = Annotated[str, Field(pattern=r"^/[A-Za-z0-9._/@+-]{1,1023}$"), AfterValidator(_no_dotdot_component)]


class HostRef(StrictModel):
    """Which host a step was approved against: the alias says how to reach it, the engine ID which machine answered. Both are
    re-read before every mutating step; a different engine ID behind the same alias refuses the step."""

    alias: SshAlias
    engine_id: EngineId


class RemoteServiceParams(StrictModel):
    host: SshAlias
    stack: ProjectName
    service: Name


class RemoteStackParams(StrictModel):
    host: SshAlias
    stack: ProjectName


class RemoteContainerParams(StrictModel):
    host: SshAlias
    container: ContainerName


class RemoteCheckContainerParams(StrictModel):
    host: SshAlias
    expect: Literal["running", "healthy", "stopped"]


class RemoteComposeBinding(StrictModel):
    """A Compose project on another host, as its containers' labels name it: every config file in order (an override is part
    of the project) and the working directory. `compose_sha256` is the sha256 of the files' own sha256s, in order. PE writes no
    file on another host, so the local rule that the file sits directly under STACKS_ROOT does not apply."""

    host: HostRef
    project: ProjectName
    config_files: list[RemotePath] = Field(min_length=1, max_length=8)
    working_dir: RemotePath
    compose_sha256: Sha256


class RemoteServiceBinding(RemoteComposeBinding):
    service: Name
    container: ContainerName
    container_id: FullContainerId


class RemoteStackBinding(RemoteComposeBinding):
    services: list[Name] = Field(min_length=1)


class RemoteContainerBinding(StrictModel):
    """A container with no Compose project (an Unraid template container): bound by its full ID alone."""

    host: HostRef
    container: ContainerName
    container_id: FullContainerId


@dataclass(frozen=True)
class StepType:
    params_model: type[BaseModel]
    binding_model: type[BaseModel]
    risk: Risk
    rollback: RollbackKind
    outputs: dict[str, Any]
    reference_fields: dict[str, Any]
    target: str
    rollback_by_action: dict[str, RollbackKind] | None = None
    # T24's cooldown and daily cap exist to damp an agent *repeating* a mutation against the same
    # target. A compare-and-swap file write is not that: it is R3, always operator-approved, and a
    # stale repeat cannot apply at all because its expectation no longer holds. Counting it would
    # only block a second, legitimate edit of the same stack (found in the T43 VM rehearsal).
    limited: bool = True
    # Multi-host level 3: the params and binding a step uses when it names another host. None means the step cannot run on
    # another host at all, and a `host` in its params is refused. These two fields ARE the list of what may go remote: the
    # reviewed surface in the catalogue (design §5).
    remote_params: type[BaseModel] | None = None
    remote_binding: type[BaseModel] | None = None
    # A step that exists only on another host (container.restart): it has no local form.
    remote_only: bool = False

    def rollback_for(self, params: dict[str, Any]) -> RollbackKind:
        if self.rollback_by_action is None:
            return self.rollback
        return self.rollback_by_action.get(params.get("action"), self.rollback)


STEP_TYPES: dict[str, StepType] = {
    "service.restart": StepType(ServiceParams, ServiceBinding, "R1", "none", {}, {}, "service",
                                remote_params=RemoteServiceParams, remote_binding=RemoteServiceBinding),
    "service.start": StepType(ServiceParams, ServiceBinding, "R1", "conditional", {}, {}, "service",
                              remote_params=RemoteServiceParams, remote_binding=RemoteServiceBinding),
    "service.stop": StepType(ServiceParams, ServiceBinding, "R2", "conditional", {}, {}, "service",
                             remote_params=RemoteServiceParams, remote_binding=RemoteServiceBinding),
    "stack.up": StepType(
        StackParams, StackBinding, "R1", "none",
        {"services": StackServiceOutputs}, {}, "stack",
        remote_params=RemoteStackParams, remote_binding=RemoteStackBinding,
    ),
    "stack.down": StepType(StackParams, StackBinding, "R2", "none", {}, {}, "stack",
                           remote_params=RemoteStackParams, remote_binding=RemoteStackBinding),
    "stack.up_all": StepType(Empty, StackSetBinding, "R2", "none", {}, {}, "stack_set"),
    "stack.down_all": StepType(Empty, StackSetBinding, "R3", "none", {}, {}, "stack_set"),
    "stack.down_ingress": StepType(StackParams, StackBinding, "R3", "none", {}, {}, "stack"),
    "wait": StepType(WaitParams, Empty, "R0", "none", {}, {}, "none"),
    "check.container": StepType(CheckContainerParams, ServiceBinding, "R0", "none", {}, {}, "none",
                                remote_params=RemoteCheckContainerParams, remote_binding=RemoteServiceBinding),
    "check.nfs_path": StepType(CheckNfsPathParams, ServiceBinding, "R0", "none", {}, {}, "none"),
    "check.log_since_start": StepType(
        CheckLogParams, ServiceBinding, "R0", "none", {}, {"port": PortNumber}, "none",
    ),
    "read.qbittorrent_session_port": StepType(
        Empty, ServiceBinding, "R0", "none", {"port": PortNumber}, {}, "none",
    ),
    "unit.action": StepType(
        UnitActionParams, UnitBinding, "R3", "none", {}, {}, "unit",
        {"start": "conditional", "stop": "conditional"},
    ),
    # D34: automatic under the weekly canary window, with the inverse built into the step itself
    # (retag the recorded old image and bring the service back) rather than offered as a control.
    "update.canary": StepType(
        ServiceParams, ServiceBinding, "R2", "automatic",
        {"image_reference": ImageReference, "old_image_id": ImageId, "new_image_id": ImageId},
        {}, "service",
        # 3B (docs/designs/multi-host-level-3b.md): the same step on another host, with a hold tag for the old image.
        remote_params=RemoteServiceParams, remote_binding=RemoteServiceBinding,
    ),
    # R3: writing a compose file is as consequential as a unit action, and it is the only step that
    # changes what a stack *is* rather than what it is doing (design §4.6).
    "compose.write": StepType(
        ComposeWriteParams, ComposeWriteBinding, "R3", "conditional",
        {"compose_path": AbsolutePath, "compose_sha256": Sha256}, {}, "stack", limited=False,
    ),
    # The inverse of compose.write. R3 like the write itself: it changes the same file.
    "compose.restore": StepType(
        ComposeRestoreParams, ComposeRestoreBinding, "R3", "none", {}, {}, "stack", limited=False,
    ),
    "prune.safe": StepType(Empty, Empty, "R2", "none", {}, {}, "global"),
    # Level 3, decision 4: a container on another host with no Compose project (an Unraid template container) gets a plain
    # `docker restart <id>`. R1 like a service restart. Remote only.
    "container.restart": StepType(
        RemoteContainerParams, RemoteContainerBinding, "R1", "none", {}, {}, "container",
        remote_params=RemoteContainerParams, remote_binding=RemoteContainerBinding, remote_only=True,
    ),
}


def _check_binding_matches_params(step_type: str, params: dict, binding: dict) -> None:
    """The card and T24 key are derived from params; the engine acts on the binding. They must
    name the same target, or an approval would show one service and touch another (own review,
    T38)."""
    stack = params.get("stack")
    if stack is not None and "compose_path" in binding:
        parts = binding["compose_path"].rstrip("/").split("/")
        if len(parts) < 2 or parts[-2] != stack:
            raise ValueError(f"{step_type}: binding compose_path is not the {stack!r} stack")
    if "unit" in params and "unit" in binding and params["unit"] != binding["unit"]:
        raise ValueError(f"{step_type}: binding unit differs from params")
    service = params.get("service")
    if service is not None and "service" in binding and binding["service"] != service:
        raise ValueError(f"{step_type}: binding service differs from params")
    if service is not None and "services" in binding and service not in binding["services"]:
        raise ValueError(f"{step_type}: service {service!r} is not in the bound services")


def _check_remote_binding_matches_params(step_type: str, params: dict, binding: dict) -> None:
    """A remote step's card and target key come from params, its execution from the binding: they must name the same host,
    project, service and container (as `_check_binding_matches_params` does locally)."""
    if binding["host"]["alias"] != params["host"]:
        raise ValueError(f"{step_type}: binding host differs from params")
    if "stack" in params and binding.get("project") != params["stack"]:
        raise ValueError(f"{step_type}: binding project differs from params")
    if "container" in params and binding.get("container") != params["container"]:
        raise ValueError(f"{step_type}: binding container differs from params")
    service = params.get("service")
    if service is not None and binding.get("service") != service:
        raise ValueError(f"{step_type}: binding service differs from params")
    working_dir = binding.get("working_dir")
    if working_dir is not None:
        root = working_dir.rstrip("/") + "/"
        if any(not path.startswith(root) for path in binding["config_files"]):
            raise ValueError(f"{step_type}: a compose file is outside the project's working directory")


def is_remote(step: Step) -> bool:
    return "host" in step.params


def step_host(step: Step) -> str | None:
    return step.params.get("host")


def runbook_host(runbook: Runbook) -> str | None:
    """The one host a runbook acts on, or None for this host. Validation guarantees all steps agree."""
    return step_host(runbook.steps[0])


class Step(StrictModel):
    type: str
    params: dict[str, Any]
    binding: dict[str, Any]

    @model_validator(mode="after")
    def validate_registered_shape(self) -> Step:
        spec = STEP_TYPES.get(self.type)
        if spec is None:
            raise ValueError(f"unknown step type {self.type!r}")
        if "host" in self.params or spec.remote_only:
            if spec.remote_params is None or spec.remote_binding is None:
                raise ValueError(f"{self.type} cannot run on another host")
            params = spec.remote_params.model_validate(self.params)
            binding = spec.remote_binding.model_validate(self.binding)
            self.params = params.model_dump(mode="json")
            self.binding = binding.model_dump(mode="json")
            _check_remote_binding_matches_params(self.type, self.params, self.binding)
            return self
        params = spec.params_model.model_validate(self.params)
        binding = spec.binding_model.model_validate(self.binding)
        self.params = params.model_dump(mode="json")
        self.binding = binding.model_dump(mode="json")
        _check_binding_matches_params(self.type, self.params, self.binding)
        return self


class Runbook(StrictModel):
    kind: Literal["runbook"] = "runbook"
    version: Literal[1] = 1
    title: str = Field(min_length=1)
    steps: list[Step] = Field(min_length=1)
    artifacts: dict[str, str] = {}

    @model_validator(mode="after")
    def validate_document_links(self) -> Runbook:
        for index, step in enumerate(self.steps, start=1):
            spec = STEP_TYPES[step.type]
            for field, value in step.params.items():
                if not isinstance(value, dict) or set(value) != {"from_step", "output"}:
                    continue
                reference = Reference.model_validate(value)
                expected_type = spec.reference_fields.get(field)
                if expected_type is None:
                    raise ValueError(f"{step.type}.{field} does not accept a reference")
                if reference.from_step >= index:
                    raise ValueError("references must point to an earlier step")
                producer = STEP_TYPES[self.steps[reference.from_step - 1].type]
                output_type = producer.outputs.get(reference.output)
                if output_type is None:
                    raise ValueError(f"step {reference.from_step} has no output {reference.output!r}")
                if output_type != expected_type:
                    raise ValueError("reference output type does not match the consuming field")

        hosts = {step.params.get("host") for step in self.steps}
        if len(hosts) > 1:
            # One host per runbook: a run takes exactly one host's mutation slot (design §7). Cross-host runbooks are out of
            # scope, and so is a runbook mixing this host with another.
            raise ValueError("every step of a runbook must act on the same host")

        used_artifacts = set()
        for key, content in self.artifacts.items():
            if _SHA256_RE.fullmatch(key) is None:
                raise ValueError("artifact keys must be lowercase sha256 digests")
            if hashlib.sha256(content.encode("utf-8")).hexdigest() != key:
                raise ValueError("artifact content does not match its sha256 key")
            for step in self.steps:
                if step.params.get("content_sha256") == key:
                    used_artifacts.add(key)
        unused = set(self.artifacts) - used_artifacts
        if unused:
            raise ValueError("runbook contains unknown or unused artifacts")
        return self


def canonical_json(runbook: Runbook) -> str:
    return json.dumps(
        runbook.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def plan_sha256(runbook: Runbook) -> str:
    return hashlib.sha256(canonical_json(runbook).encode("utf-8")).hexdigest()


def validate_outputs(step_type: str, outputs: dict[str, Any]) -> dict[str, Any]:
    spec = STEP_TYPES.get(step_type)
    if spec is None:
        raise ValueError(f"unknown step type {step_type!r}")
    if set(outputs) != set(spec.outputs):
        raise ValueError("step outputs do not match the declared schema")
    # Validated, then dumped back to plain JSON values: outputs are persisted with json.dumps
    # and substituted into later steps, so model instances must never escape (own review, T38).
    result = {}
    for name, output_type in spec.outputs.items():
        adapter = TypeAdapter(output_type)
        result[name] = adapter.dump_python(
            adapter.validate_python(outputs[name], strict=True), mode="json"
        )
    return result


def rollback_kind(step: Step) -> RollbackKind:
    return STEP_TYPES[step.type].rollback_for(step.params)


def load_stored_plan(plan_json: str, expected_sha256: str) -> Runbook:
    runbook = Runbook.model_validate_json(plan_json)
    if not isinstance(expected_sha256, str) or not secrets_compare(
        plan_sha256(runbook), expected_sha256
    ):
        raise ValueError("stored runbook hash mismatch")
    return runbook


def secrets_compare(left: str, right: str) -> bool:
    # Kept local so loading a plan never depends on a caller remembering to compare hashes.
    import hmac

    return hmac.compare_digest(left, right)


def risk(runbook: Runbook) -> Risk:
    return max((STEP_TYPES[step.type].risk for step in runbook.steps), key=_RISK_ORDER.__getitem__)


def _target_key(step: Step, spec: StepType) -> str:
    host = step.params.get("host")
    if host is not None:
        # Another host: T24 limits, the one-pending-card index and supersession then work per host unchanged (design §5).
        return f"@{host}/{_local_target_key(step, spec)}"
    return _local_target_key(step, spec)


def _local_target_key(step: Step, spec: StepType) -> str:
    if spec.target == "container":
        return f"container:{step.params['container']}"
    if spec.target == "service":
        return f"{step.params['stack']}/{step.params['service']}"
    if spec.target == "stack":
        return f"stack:{step.params['stack']}"
    if spec.target == "stack_set":
        return "stacks:" + ",".join(item["stack"] for item in step.binding["stacks"])
    if spec.target == "unit":
        return f"unit:{step.params['unit']}"
    return "host"


def mutating_pairs(runbook: Runbook) -> list[tuple[str, str]]:
    """The (step type, target) pairs T24's limits count. R0 steps change nothing, and step types
    marked `limited=False` are mutations whose repetition is not the hazard those limits exist for
    (see `StepType.limited`)."""
    result = []
    for step in runbook.steps:
        spec = STEP_TYPES[step.type]
        if spec.risk != "R0" and spec.limited:
            result.append((step.type, _target_key(step, spec)))
    return result
