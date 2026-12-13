"""Typed steps on another Docker host (multi-host level 3, docs/designs/multi-host-level-3.md §5-§8).

    bind (proposal)   hosts.json says the alias is a configured, readable Docker host that is not this one
                      ─► live: engine ID, the container's labels and full ID, each compose file's sha256,
                         `config --services`, `ps -a -q <service>` is exactly that container
    re-check (act)    the same live reads against the approved binding; any difference refuses the step
    act               one allowed argv through `ssh_act.run`; a non-zero exit after dispatch is `unknown`
    verify            read back over the same channel: a later StartedAt, the state, stable for 15 s
    reconcile         an `unknown` step is settled from fresh facts on the collector's next good read of that host

Every host access goes through `RemoteDocker`, whose every command is matched against `ssh_act`'s closed table before SSH
starts. Nothing here writes a file on another host.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from planet_express.core import config
from planet_express.core.redact import redact
from planet_express.execution import actions
from planet_express.integrations import ssh_act

log = logging.getLogger("planetexpress.remote")

COMPOSE_LABEL = "com.docker.compose."
VERIFY_TIMEOUT_SECONDS = actions.VERIFY_TIMEOUT_SECONDS
VERIFY_STABLE_SECONDS = actions.VERIFY_STABLE_SECONDS
POLL_SECONDS = actions.DEFAULT_POLL_SECONDS
STACK_VERIFY_TIMEOUT_SECONDS = actions.STACK_VERIFY_TIMEOUT_SECONDS
REASON_LIMIT = 300


class RemoteError(actions.TargetError):
    """The other host could not be read, or answered something PE will not act on."""


class RemoteUnreachable(RemoteError):
    """ssh's own failure (exit 255): no answer from the host at all, as opposed to an answer that is an error."""


def _no_answer(exc: Exception) -> bool:
    """A read that got no answer (ssh exit 255, or no answer in time). Verification retries only these; an error the host
    itself answered (the daemon down, an unreadable inspect) stays a verdict (4.12.2 review)."""
    return isinstance(exc, (RemoteUnreachable, actions.TargetTimeout))


def _clip(text: str) -> str:
    return redact((text or "").strip())[:REASON_LIMIT]


# ── reading the host ─────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Container:
    id: str
    name: str
    state: str
    health: str            # healthy | unhealthy | starting | none
    restarts: int
    started: str
    image: str
    labels: dict
    config_image: str = ""     # `.Config.Image`: the reference it was created from (3B, the canary's reference)

    @property
    def image_id(self) -> str:
        return actions.normalize_image_id(self.image)

    @property
    def project(self) -> str | None:
        return self.labels.get(COMPOSE_LABEL + "project")

    @property
    def service(self) -> str | None:
        return self.labels.get(COMPOSE_LABEL + "service")

    @property
    def config_files(self) -> list[str]:
        raw = self.labels.get(COMPOSE_LABEL + "project.config_files") or ""
        return [part for part in raw.split(",") if part]

    @property
    def working_dir(self) -> str | None:
        return self.labels.get(COMPOSE_LABEL + "project.working_dir")

    @property
    def environment_file(self) -> str | None:
        return self.labels.get(COMPOSE_LABEL + "project.environment_file")


def _started(value: str) -> datetime | None:
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        if "." in text:                       # Docker prints nanoseconds; datetime takes microseconds
            head, tail = text.split(".", 1)
            digits = "".join(ch for ch in tail if ch.isdigit())
            zone = tail[len(digits):]
            text = f"{head}.{digits[:6]}{zone}"
        return datetime.fromisoformat(text)
    except (AttributeError, ValueError):
        return None


def started_later(now: str, before: str) -> bool:
    a, b = _started(now), _started(before)
    return a is not None and b is not None and a > b


class RemoteDocker:
    """Docker on one other host, through the act channel only."""

    def __init__(self, alias: str, *, run: Callable = ssh_act.run):
        self.alias = alias
        self._run = run
        # A monotonic deadline for a whole binding (a dashboard request has one); None for the worker's re-checks.
        self.deadline: float | None = None

    def _timeout(self, default: float) -> float:
        if self.deadline is None:
            return default
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise actions.TargetTimeout(f"{self.alias} slow, retry")
        return min(default, left)

    def _read(self, argv: list[str], what: str, timeout: float = ssh_act.READ_TIMEOUT_S) -> str:
        rc, out, err = self._run(self.alias, argv, timeout=self._timeout(timeout))
        if rc == ssh_act.TIMEOUT_EXIT:
            raise actions.TargetTimeout(f"{self.alias} slow, retry")
        if rc != 0:
            kind = RemoteUnreachable if rc == 255 else RemoteError
            raise kind(f"could not read {what} on {self.alias}: {_clip(err) or f'exit {rc}'}")
        return out

    def act(self, argv: list[str], timeout: float) -> tuple[int, str, str]:
        return self._run(self.alias, argv, timeout=timeout)

    @staticmethod
    def compose(project: str, files: list[str], *tail: str, working_dir: str | None = None) -> list[str]:
        if working_dir is None:
            raise RemoteError("a compose command on another host needs the project's working directory")
        argv = ["docker", "compose", "-p", project, "--project-directory", working_dir]
        for path in files:
            argv += ["-f", path]
        return [*argv, *tail]

    def engine_id(self) -> str:
        out = self._read(["docker", "info", "--format", ssh_act.INFO_FORMAT], "the engine ID").strip()
        try:
            value = json.loads(out)
        except ValueError:
            value = None
        if not isinstance(value, str) or not value:
            raise RemoteError(f"{self.alias} gave no engine ID")
        return value

    def inspect(self, ref: str) -> Container | None:
        """One container, or None when it does not exist."""
        rc, out, err = self._run(self.alias, ["docker", "inspect", "--format", ssh_act.INSPECT_FORMAT, ref],
                                 timeout=self._timeout(ssh_act.READ_TIMEOUT_S))
        if rc == ssh_act.TIMEOUT_EXIT:
            raise actions.TargetTimeout(f"{self.alias} slow, retry")
        if rc != 0:
            if "no such object" in (err or "").lower() or "no such container" in (err or "").lower():
                return None
            kind = RemoteUnreachable if rc == 255 else RemoteError
            raise kind(f"could not inspect {ref} on {self.alias}: {_clip(err) or f'exit {rc}'}")
        try:
            data = json.loads(out.strip().splitlines()[0])
        except (ValueError, IndexError):
            raise RemoteError(f"unreadable inspect of {ref} on {self.alias}") from None
        labels = {k: v for k, v in (data.get("labels") or {}).items()
                  if isinstance(k, str) and isinstance(v, str) and k.startswith(COMPOSE_LABEL)}
        restarts = data.get("restarts")
        return Container(
            id=str(data.get("id") or ""), name=str(data.get("name") or "").lstrip("/"),
            state=str(data.get("state") or "unknown"), health=str(data.get("health") or "none"),
            restarts=restarts if isinstance(restarts, int) else 0, started=str(data.get("started") or ""),
            image=str(data.get("image") or ""), labels=labels, config_image=str(data.get("config_image") or "").strip(),
        )

    def image_id(self, ref: str) -> str | None:
        """What a reference (or one of PE's hold tags) resolves to on that host, bare hex; None when it does not exist."""
        rc, out, err = self._run(self.alias, ["docker", "image", "inspect", "--format", ssh_act.IMAGE_ID_FORMAT, ref],
                                 timeout=self._timeout(ssh_act.READ_TIMEOUT_S))
        if rc == ssh_act.TIMEOUT_EXIT:
            raise actions.TargetTimeout(f"{self.alias} slow, retry")
        if rc != 0:
            if "no such image" in (err or "").lower() or "no such object" in (err or "").lower():
                return None
            kind = RemoteUnreachable if rc == 255 else RemoteError
            raise kind(f"could not read the image {ref} on {self.alias}: {_clip(err) or f'exit {rc}'}")
        try:
            value = json.loads(out.strip().splitlines()[0])
        except (ValueError, IndexError):
            value = None
        image_id = actions.normalize_image_id(value) if isinstance(value, str) else ""
        if not ssh_act.ID_RE.fullmatch(image_id):
            raise RemoteError(f"unreadable image ID for {ref} on {self.alias}")
        return image_id

    def compose_image(self, project: str, files: list[str], working_dir: str, service: str) -> str | None:
        """The image compose configures for exactly this service. `config --format json` also prints the environment, which
        can hold secrets: only `services.<service>.image` is read, and nothing else of it is logged, kept or returned."""
        out = self._read(self.compose(project, files, "config", "--format", "json", service, working_dir=working_dir),
                         f"the compose config of {project}/{service}")
        return actions.compose_configured_image(out, service)

    def file_hashes(self, files: list[str]) -> list[str]:
        out = self._read(["sha256sum", "--", *files], "the compose files")
        found: dict[str, str] = {}
        for line in out.splitlines():
            digest, _, path = line.partition("  ")
            if len(digest) == 64 and path:
                found[path] = digest
        missing = [path for path in files if path not in found]
        if missing:
            raise RemoteError(f"could not read {missing[0]} on {self.alias}")
        return [found[path] for path in files]

    def services(self, project: str, files: list[str], working_dir: str) -> list[str]:
        out = self._read(self.compose(project, files, "config", "--services", working_dir=working_dir),
                         f"the services of {project}")
        services = sorted({line.strip() for line in out.splitlines() if line.strip()})
        if not services:
            raise RemoteError(f"{project} on {self.alias} declares no services")
        return services

    def ps(self, project: str, files: list[str], working_dir: str, service: str | None = None) -> list[str]:
        tail = ["ps", "-a", "-q", *([service] if service else [])]
        out = self._read(self.compose(project, files, *tail, working_dir=working_dir), f"the containers of {project}")
        return [line.strip() for line in out.splitlines() if line.strip()]


def compose_digest(hashes: list[str]) -> str:
    return hashlib.sha256("\n".join(hashes).encode()).hexdigest()


# ── which hosts may be acted on ──────────────────────────────────────────────────────────────────────────────────────────

def configured_docker_host(alias: str):
    for entry in config.MULTI_HOST.hosts:
        if entry.ssh == alias and entry.docker:
            return entry
    return None


def host_record(alias: str) -> dict | None:
    from planet_express.application.multi_host import load_hosts_file
    return load_hosts_file(config.STATE_HOSTS).get(alias)


def _expected_engine(alias: str) -> str:
    """The engine ID the collector last read for this alias. A host never read, or one the collector refused as this host
    itself, is not a host PE acts on."""
    if not ssh_act.alias_ok(alias) or configured_docker_host(alias) is None:
        raise RemoteError(f"{alias!r} is not a configured Docker host")
    record = host_record(alias) or {}
    if record.get("cause") == "this_host":
        raise RemoteError(f"{alias} reaches PE's own Docker engine: it is this host")
    if record.get("locality_checked") is False:
        raise RemoteError(f"PE could not tell whether {alias} is this host (its own Docker engine was unreadable)")
    engine_id = (record.get("engine") or {}).get("id")
    if not engine_id:
        raise RemoteError(f"{alias} has not been read yet")
    return engine_id


def container_for(alias: str, project: str | None, service: str | None) -> str:
    """The container of `project/service` on `alias`, from the collector's last read (a Telegram request names the service,
    the binding needs the container). Exactly one, or a RemoteError."""
    if not project or not service:
        raise RemoteError("name the project and the service")
    record = host_record(alias) or {}
    names = [c.get("name") for c in record.get("containers") or []
             if (c.get("labels") or {}).get(COMPOSE_LABEL + "project") == project
             and (c.get("labels") or {}).get(COMPOSE_LABEL + "service") == service and c.get("name")]
    if len(names) != 1:
        raise RemoteError(f"PE's last read of {alias} has {len(names)} containers for {project}/{service}")
    return names[0]


_LOCAL_ENGINE_TTL_S = 300.0
_local_engine_cache: tuple[float, str] | None = None


def local_engine_id() -> str | None:
    """PE's own Docker engine ID (a good answer is kept five minutes). Tests replace this."""
    global _local_engine_cache
    now = time.monotonic()
    if _local_engine_cache and now - _local_engine_cache[0] < _LOCAL_ENGINE_TTL_S:
        return _local_engine_cache[1]
    from planet_express.application.fleet_collector import local_engine_id as read_local
    value = read_local()
    if value:
        _local_engine_cache = (now, value)
    return value


def _check_engine(docker: RemoteDocker, expected: str) -> None:
    """The alias still reaches the engine PE read, and that engine is not PE's own: checked live at proposal and before
    acting, so an alias repointed at this host is refused even between collector reads."""
    current = docker.engine_id()
    if current != expected:
        raise RemoteError(f"{docker.alias} now reaches a different Docker engine than the one PE read")
    local = local_engine_id()
    if not local:
        raise RemoteError("PE cannot read its own Docker engine, so it cannot tell another host from this one")
    if current == local:
        raise RemoteError(f"{docker.alias} reaches PE's own Docker engine: it is this host")


def _guarded(project: str, service: str) -> bool:
    return actions.is_network_guarded(project, service)


def _guarded_update_ok(project: str, service: str) -> bool:
    """The guard's one exception, as locally (`actions.guarded_update_allowed`): an approved update of AdGuard."""
    return actions.guarded_update_allowed(project, service)


def canary_reference(docker: RemoteDocker, binding: dict, container: Container | None = None) -> str:
    """The reference a canary on another host moves, by the local rule (3B §3, step 2): the container's own `.Config.Image`,
    equal to what compose configures for exactly this service, and a mutable tag (`is_canary_reference`)."""
    container = container or docker.inspect(binding["container_id"])
    if container is None:
        raise RemoteError(f"{binding['container']} no longer exists")
    reference = container.config_image
    if not reference:
        raise RemoteError(f"cannot read the image reference of {binding['container']}")
    configured = docker.compose_image(binding["project"], binding["config_files"], binding["working_dir"],
                                      binding["service"])
    if configured is None:
        raise RemoteError(f"compose configures no image for {binding['project']}/{binding['service']} (built locally?)")
    if configured != reference:
        raise RemoteError(f"{binding['container']} runs {reference}, but compose configures {configured} for "
                          f"{binding['project']}/{binding['service']}")
    if not actions.is_canary_reference(reference) or not ssh_act.is_reference(reference):
        raise RemoteError(f"{reference} is not a canary-eligible image reference (digest-pinned?)")
    return reference


# ── binding (proposal) ───────────────────────────────────────────────────────────────────────────────────────────────────

def _compose_identity(container: Container, alias: str) -> tuple[str, list[str], str]:
    project, files, working_dir = container.project, container.config_files, container.working_dir
    if not project or not container.service or not files or not working_dir:
        raise RemoteError(f"{container.name} on {alias} is not part of a Compose project")
    if not ssh_act.PROJECT_RE.fullmatch(project):
        raise RemoteError(f"{container.name} on {alias}: project name {project!r} is not one PE acts on")
    root = working_dir.rstrip("/") + "/"
    if not ssh_act.is_path(working_dir) or any(not ssh_act.is_path(p) or not p.startswith(root) for p in files):
        raise RemoteError(f"{container.name} on {alias}: its compose files are not paths PE acts on")
    if len(files) > ssh_act.MAX_COMPOSE_FILES:
        raise RemoteError(f"{container.name} on {alias}: more than {ssh_act.MAX_COMPOSE_FILES} compose files")
    if container.environment_file:
        # Started with --env-file: PE's compose command would interpolate differently and could recreate it wrongly.
        raise RemoteError(f"{container.name} on {alias} was started with an explicit env file; PE does not act on it")
    return project, files, working_dir


def bind_service(alias: str, container_name: str, *, for_mutation: bool = True,
                 docker: RemoteDocker | None = None, allow_guarded_update: bool = False) -> dict:
    """A RemoteServiceBinding for one Compose container on another host, read live. `allow_guarded_update` is the AdGuard
    exception, for a person's `update.canary` card only (3B §2.4, as `actions.resolve_target` locally)."""
    expected = _expected_engine(alias)
    docker = docker or RemoteDocker(alias)
    _check_engine(docker, expected)
    container = docker.inspect(container_name)
    if container is None:
        raise RemoteError(f"{container_name} does not exist on {alias}")
    project, files, working_dir = _compose_identity(container, alias)
    service = container.service
    if for_mutation and _guarded(project, service) and not (allow_guarded_update and _guarded_update_ok(project, service)):
        raise RemoteError(f"{project}/{service} is network-guarded: PE does not change it")
    if service not in docker.services(project, files, working_dir):
        raise RemoteError(f"{project} on {alias} no longer declares {service}")
    ids = docker.ps(project, files, working_dir, service)
    if len(ids) != 1 or not container.id.startswith(ids[0]):
        raise RemoteError(f"{project}/{service} on {alias} is not exactly the container {container.name}")
    return {
        "host": {"alias": alias, "engine_id": expected}, "project": project, "config_files": files,
        "working_dir": working_dir, "compose_sha256": compose_digest(docker.file_hashes(files)),
        "service": service, "container": container.name, "container_id": container.id,
    }


def bind_stack(alias: str, project: str, *, docker: RemoteDocker | None = None,
               known: tuple[list[str], str] | None = None) -> dict:
    """A RemoteStackBinding. The compose files are learnt from a container of the project (from the collector's last read,
    then inspected live). A project with no container left (after a stack.down) is bound from `known`: the compose files and
    directory of PE's last step on that project, checked live (each file hashed, `config --services` answered). PE writes no
    compose file on another host, so a project it never saw running cannot be bound."""
    expected = _expected_engine(alias)
    docker = docker or RemoteDocker(alias)
    _check_engine(docker, expected)
    record = host_record(alias) or {}
    names = [c.get("name") for c in record.get("containers") or []
             if (c.get("labels") or {}).get(COMPOSE_LABEL + "project") == project and c.get("name")]
    if names:
        container = docker.inspect(names[0])
        if container is None or container.project != project:
            raise RemoteError(f"{names[0]} on {alias} is no longer part of {project}; wait for the next read")
        _, files, working_dir = _compose_identity(container, alias)
    elif known is not None:
        files, working_dir = list(known[0]), known[1]
        root = (working_dir or "").rstrip("/") + "/"
        if (not files or len(files) > ssh_act.MAX_COMPOSE_FILES or not ssh_act.is_path(working_dir or "")
                or any(not ssh_act.is_path(p) or not p.startswith(root) for p in files)):
            raise RemoteError(f"PE's record of {project}'s compose files on {alias} is not one it acts on")
    else:
        raise RemoteError(f"PE knows no container of {project} on {alias}, so it does not know its compose files")
    services = docker.services(project, files, working_dir)
    if not services:
        raise RemoteError(f"{project} on {alias} declares no services")
    if any(_guarded(project, service) for service in services) or _guarded(project, ""):
        raise RemoteError(f"{project} on {alias} has a network-guarded service: PE does not change it")
    return {
        "host": {"alias": alias, "engine_id": expected}, "project": project, "config_files": files,
        "working_dir": working_dir, "compose_sha256": compose_digest(docker.file_hashes(files)), "services": services,
    }


def bind_container(alias: str, container_name: str, *, docker: RemoteDocker | None = None) -> dict:
    """A RemoteContainerBinding: only for a container with no Compose project (decision 4). A Compose container gets the
    Compose restart instead, so each container has one way to be restarted."""
    expected = _expected_engine(alias)
    docker = docker or RemoteDocker(alias)
    _check_engine(docker, expected)
    container = docker.inspect(container_name)
    if container is None:
        raise RemoteError(f"{container_name} does not exist on {alias}")
    if container.project:
        raise RemoteError(f"{container.name} on {alias} is part of {container.project}: restart its service instead")
    if _guarded(container.name, ""):
        raise RemoteError(f"{container.name} is network-guarded: PE does not change it")
    if not ssh_act.ID_RE.fullmatch(container.id):
        raise RemoteError(f"{container.name} on {alias} has no full container ID")
    return {"host": {"alias": alias, "engine_id": expected}, "container": container.name, "container_id": container.id}


# ── re-check (before acting) ─────────────────────────────────────────────────────────────────────────────────────────────

def recheck_service(docker: RemoteDocker, binding: dict, *, for_mutation: bool,
                    allow_guarded_update: bool = False) -> Container:
    _check_engine(docker, binding["host"]["engine_id"])
    container = docker.inspect(binding["container"])
    if container is None:
        raise RemoteError(f"{binding['container']} no longer exists")
    if container.id != binding["container_id"]:
        raise RemoteError(f"container {binding['container']} was recreated since approval")
    if (container.project, container.service) != (binding["project"], binding["service"]):
        raise RemoteError(f"{binding['container']} no longer belongs to {binding['project']}/{binding['service']}")
    if container.config_files != binding["config_files"] or container.working_dir != binding["working_dir"]:
        raise RemoteError(f"the compose files of {binding['project']} changed since approval")
    if container.environment_file:
        raise RemoteError(f"{binding['container']} was started with an explicit env file; PE does not act on it")
    if (for_mutation and _guarded(binding["project"], binding["service"])
            and not (allow_guarded_update and _guarded_update_ok(binding["project"], binding["service"]))):
        raise RemoteError("network-guarded: PE does not change it")
    if compose_digest(docker.file_hashes(binding["config_files"])) != binding["compose_sha256"]:
        raise RemoteError("compose file changed since approval")
    if binding["service"] not in docker.services(binding["project"], binding["config_files"], binding["working_dir"]):
        raise RemoteError(f"{binding['project']} no longer declares {binding['service']}")
    ids = docker.ps(binding["project"], binding["config_files"], binding["working_dir"], binding["service"])
    if len(ids) != 1 or not container.id.startswith(ids[0]):
        raise RemoteError(f"{binding['project']}/{binding['service']} is no longer exactly {binding['container']}")
    return container


def recheck_stack(docker: RemoteDocker, binding: dict) -> None:
    _check_engine(docker, binding["host"]["engine_id"])
    if compose_digest(docker.file_hashes(binding["config_files"])) != binding["compose_sha256"]:
        raise RemoteError(f"compose file of {binding['project']} changed since approval")
    if docker.services(binding["project"], binding["config_files"], binding["working_dir"]) != list(binding["services"]):
        raise RemoteError(f"the services of {binding['project']} changed since approval")


def recheck_container(docker: RemoteDocker, binding: dict) -> Container:
    _check_engine(docker, binding["host"]["engine_id"])
    container = docker.inspect(binding["container_id"])
    if container is None or container.name != binding["container"]:
        raise RemoteError(f"container {binding['container']} was recreated or renamed since approval")
    if container.project:
        raise RemoteError(f"{binding['container']} is now part of a Compose project")
    return container


# ── executors (called by RunbookEngine._execute for a step with a host) ───────────────────────────────────────────────────

@dataclass
class _Clock:
    sleep: Callable[[float], None]
    monotonic: Callable[[], float]


def _docker_for(engine, alias: str) -> RemoteDocker:
    factory = getattr(engine.svc, "_remote_docker", None) or RemoteDocker
    return factory(alias)


def _pre(container: Container, engine_id: str) -> dict:
    return {"engine_id": engine_id, "container_id": container.id, "container": container.name, "state": container.state,
            "started": container.started, "restarts": container.restarts, "image": container.image}


def _lost(exc: Exception) -> str:
    return f"lost contact while verifying: {_clip(str(exc))}"


GAP_TIMEOUT = "contact came back too late to finish verifying"
GAP_RESTARTS = "its restart count changed while PE could not see it"


def _watch(docker: RemoteDocker, ref: str, clock: _Clock, *, started_after: str | None,
           restarts_before: int | None = None, timeout: float = VERIFY_TIMEOUT_SECONDS) -> tuple[bool | None, str]:
    """`actions.verify_after_restart` over the act channel, plus (for a restart) the check that it actually restarted: a
    StartedAt later than the one recorded before (the rc13.2 rule).

    Returns True (verified), False (the host said no) or None: PE could not see enough of the window to say, so the
    outcome is unknown and the next good read of that host settles it (§8). A read that got no answer is retried until
    the timeout and restarts the stability window; a timeout after any such gap is None, never "not healthy". When the
    gap came before the first good read, the restart baseline is `restarts_before` (recorded before the act): a change
    there could be a crash loop PE did not see, so it is None too (4.12.2, live acceptance step 6 and its review)."""
    start = clock.monotonic()
    good_since = None
    baseline = None
    gap = None
    while True:
        clock.sleep(POLL_SECONDS)
        now = clock.monotonic()
        try:
            reading = docker.inspect(ref)
        except actions.TargetError as exc:
            if not _no_answer(exc):
                return False, f"could not read it back: {_clip(str(exc))}"
            gap, good_since = exc, None
            if clock.monotonic() - start >= timeout:      # a read with no answer can itself take its whole timeout
                return None, _lost(exc)
            continue
        if reading is None:
            return False, "the container is gone"
        if baseline is None:
            if gap is not None and restarts_before is not None and reading.restarts != restarts_before:
                return None, f"{GAP_RESTARTS} ({_lost(gap)})"
            baseline = reading.restarts
        if started_after is not None and not started_later(reading.started, started_after):
            if now - start >= timeout:
                return False, "it did not restart (same start time)"
            continue
        if reading.state != "running":
            return False, f"status={reading.state}"
        if reading.health == "unhealthy":
            return False, "healthcheck failing"
        if reading.restarts - baseline >= 1:
            return False, f"restarted {reading.restarts - baseline}x during verification"
        if reading.health in ("healthy", "none"):
            good_since = now if good_since is None else good_since
            if now - good_since >= VERIFY_STABLE_SECONDS:
                detail = "healthy" if reading.health == "healthy" else "running, no healthcheck"
                return True, f"{detail} for {int(now - good_since)}s"
        else:
            good_since = None
        if now - start >= timeout:
            if gap is not None:
                return None, f"{GAP_TIMEOUT} ({_lost(gap)})"
            return False, f"not healthy within {int(timeout)}s (health={reading.health})"


def execute(engine, execution_id: str, n: int, step, params: dict, dispatch):
    """Run one step on another host. Returns the engine's StepOutcome."""
    from planet_express.execution.engine import StepOutcome

    alias = step.params["host"]
    docker = _docker_for(engine, alias)
    clock = getattr(engine.svc, "_remote_clock", None) or _Clock(engine._sleep, engine._monotonic)
    binding = step.binding
    engine_id = binding["host"]["engine_id"]

    def refuse(reason: str):
        return StepOutcome("failed", "not_applied", reason)

    def verifying():
        engine.svc._store.set_execution_status(execution_id, "verifying")

    if step.type == "update.canary":
        return _canary(engine, execution_id, step, docker, clock, dispatch)
    try:
        if step.type in ("service.restart", "service.start", "service.stop", "check.container"):
            container = recheck_service(docker, binding, for_mutation=step.type != "check.container")
        elif step.type in ("stack.up", "stack.down"):
            recheck_stack(docker, binding)
            container = None
        elif step.type == "container.restart":
            container = recheck_container(docker, binding)
        else:
            return refuse(f"{step.type} cannot run on another host")
    except actions.TargetTimeout as exc:
        return refuse(f"target not checked: {exc}")
    except actions.TargetError as exc:
        return refuse(f"target no longer valid: {_clip(str(exc))}")

    if step.type == "check.container":
        expect = params["expect"]
        ok = {"running": container.state == "running",
              "healthy": container.state == "running" and container.health in ("healthy", "none"),
              "stopped": container.state != "running"}[expect]
        detail = f"{alias} {container.name}: status={container.state}, health={container.health}"
        return StepOutcome("passed" if ok else "failed", "not_applied", detail)

    if step.type in ("service.restart", "container.restart"):
        dispatch(_pre(container, engine_id))
        if step.type == "service.restart":
            argv = docker.compose(binding["project"], binding["config_files"], "restart", binding["service"],
                                  working_dir=binding["working_dir"])
        else:
            argv = ["docker", "restart", binding["container_id"]]
        rc, out, err = docker.act(argv, ssh_act.SERVICE_TIMEOUT_S)
        if rc != 0:
            return StepOutcome("failed", "unknown", f"restart on {alias} failed (exit {rc}): {_clip(err or out)}")
        verifying()
        ok, reason = _watch(docker, binding["container_id"], clock, started_after=container.started,
                            restarts_before=container.restarts)
        if ok is None:
            return StepOutcome("failed", "unknown", reason)
        # The command said yes; the host says whether it happened. The same start time means it did not restart.
        return StepOutcome("passed" if ok else "failed", "not_applied" if "same start time" in reason else "applied",
                           reason)

    if step.type in ("service.start", "service.stop"):
        verb = "start" if step.type == "service.start" else "stop"
        was_running = container.state == "running"
        dispatch(_pre(container, engine_id) | {"running": was_running})
        rc, out, err = docker.act(
            docker.compose(binding["project"], binding["config_files"], verb, binding["service"],
                           working_dir=binding["working_dir"]), ssh_act.SERVICE_TIMEOUT_S)
        if rc != 0:
            return StepOutcome("failed", "unknown", f"{verb} on {alias} failed (exit {rc}): {_clip(err or out)}")
        verifying()
        if verb == "start":
            ok, reason = _watch(docker, binding["container_id"], clock, started_after=None,
                                restarts_before=container.restarts)
            if ok is None:
                return StepOutcome("failed", "unknown", reason)
            return StepOutcome("passed" if ok else "failed", "not_applied" if was_running else "applied", reason)
        try:
            after = docker.inspect(binding["container_id"])
        except actions.TargetError as exc:
            return StepOutcome("failed", "unknown", f"could not read it back: {_clip(str(exc))}")
        if after is not None and after.state != "running":
            return StepOutcome("passed", "applied" if was_running else "not_applied", "stopped")
        return StepOutcome("failed", "unknown", f"still {after.state if after else 'unknown'} after stop")

    # stack.up / stack.down
    project, files = binding["project"], (binding["config_files"], binding["working_dir"])
    try:
        before = _project_states(docker, project, files)
    except actions.TargetError as exc:
        return refuse(f"target not checked: {_clip(str(exc))}")
    dispatch({"engine_id": engine_id, "containers": before})
    tail = ("up", "-d") if step.type == "stack.up" else ("down",)
    rc, out, err = docker.act(docker.compose(project, files[0], *tail, working_dir=files[1]), ssh_act.STACK_TIMEOUT_S)
    if rc != 0:
        return StepOutcome("failed", "unknown", f"{' '.join(tail)} of {project} on {alias} failed (exit {rc}): "
                                                f"{_clip(err or out)}")
    verifying()
    if step.type == "stack.down":
        ok, reason = _stack_down(docker, project, files, clock)
        return StepOutcome("passed" if ok else "failed", "applied" if ok is not None else "unknown", reason)
    ok, reason = _stack_up(docker, project, files, clock)
    if ok is None:
        return StepOutcome("failed", "unknown", reason)
    if not ok:
        return StepOutcome("failed", "applied", reason)
    try:
        output = {"services": _stack_outputs(docker, project, files, binding["services"])}
    except actions.TargetError as exc:
        return StepOutcome("failed", "applied", f"{project} is up and verified on {alias}, but its container identities "
                                                f"could not be recorded: {_clip(str(exc))}")
    return StepOutcome("passed", "applied", f"{project} on {alias}: {reason}", output)


# ── update.canary on another host (3B) ───────────────────────────────────────────────────────────────────────────────────

class _Lost(Exception):
    """An act got no answer (ssh 255 or no answer in time): what it did on the host is not known."""


def _act_or_lost(docker: RemoteDocker, argv: list[str], timeout: float, what: str) -> str | None:
    """None when the act succeeded, the failure's words when the host answered no; raises _Lost when it did not answer."""
    rc, out, err = docker.act(argv, timeout)
    if rc in (255, ssh_act.TIMEOUT_EXIT):
        raise _Lost(f"{what} on {docker.alias} got no answer: {_clip(err or out) or f'exit {rc}'}")
    if rc != 0:
        return f"{what} failed (exit {rc}): {_clip(err or out)}"
    return None


def _canary_up(docker: RemoteDocker, binding: dict, image_id: str, reference: str, *, inverse: bool) -> str | None:
    """Point the reference at this exact image and recreate the service from it (`up -d --pull never`). None = done. The
    tag is checked against the bound container right before it runs, as locally: only the inverse may go on when the
    container cannot be read (a failed recreate can leave it gone). Raises _Lost."""
    try:
        current = docker.inspect(binding["container"])
        owned = current.config_image if current is not None else None
    except actions.TargetError as exc:
        if _no_answer(exc):
            raise _Lost(f"reading {binding['container']} before tagging got no answer: {_clip(str(exc))}") from None
        owned = None
    if not owned:
        if not inverse:
            return f"refusing to tag {reference}: cannot read what {binding['container']} runs"
    elif owned != reference:
        return f"refusing to tag {reference}: {binding['container']} runs {owned}"
    failed = _act_or_lost(docker, ["docker", "tag", image_id, reference], ssh_act.SERVICE_TIMEOUT_S, "tagging")
    if failed:
        return failed
    failed = _act_or_lost(docker, docker.compose(binding["project"], binding["config_files"], "up", "-d", "--pull",
                                                 "never", binding["service"], working_dir=binding["working_dir"]),
                          ssh_act.SERVICE_TIMEOUT_S, "up -d")
    if failed:
        return failed
    try:
        deployed = docker.inspect(binding["container"])
    except actions.TargetError as exc:
        if _no_answer(exc):
            raise _Lost(f"reading the deployed image got no answer: {_clip(str(exc))}") from None
        return f"cannot read the deployed image: {_clip(str(exc))}"
    if deployed is None:
        return f"{binding['container']} is gone after up -d"
    if deployed.image_id != image_id:
        return f"container runs {deployed.image_id[:12]}, expected {image_id[:12]}"
    return None


def _canary(engine, execution_id: str, step, docker: RemoteDocker, clock: _Clock, dispatch):
    """The local two-phase canary (engine `_canary`) on another host, plus a hold tag for the old image (3B §6). Each
    phase is the local one; the differences: the old image is tagged `pe-hold/...` before the pull, so the host's own
    cleanup cannot remove it, and the inverse runs only if that tag still names the old image. An act with no answer is
    `unknown`, never retried blind."""
    from planet_express.execution import engine as engine_mod
    from planet_express.execution.engine import StepOutcome

    store = engine.svc._store
    binding, alias = step.binding, step.params["host"]
    n = dispatch.n

    def refuse(reason: str):
        return StepOutcome("failed", "not_applied", reason)

    try:
        container = recheck_service(docker, binding, for_mutation=True, allow_guarded_update=True)
        reference = canary_reference(docker, binding, container)
        running_id = container.image_id
        before_id = docker.image_id(reference)
    except actions.TargetTimeout as exc:
        return refuse(f"target not checked: {exc}")
    except actions.TargetError as exc:
        return refuse(f"target no longer valid: {_clip(str(exc))}")
    if not ssh_act.ID_RE.fullmatch(running_id):
        return refuse(f"cannot read the running image of {binding['container']} on {alias}")
    hold = ssh_act.hold_tag(binding["project"], binding["service"], execution_id)
    pre_state = _pre(container, binding["host"]["engine_id"]) | {
        "phase": "pull_dispatched", "compose_sha256": binding["compose_sha256"], "image_reference": reference,
        "running_image_id": running_id, "reference_image_id": before_id, "hold_tag": hold, "host": alias}
    store.open_rollback_candidate(
        execution_id, n, stack=binding["project"], service=binding["service"], image_reference=reference,
        old_image_id=running_id, expires_at=engine.svc._clock() + engine_mod.CANARY_CANDIDATE_GRACE_SECONDS,
        host=alias, hold_tag=hold)
    try:
        dispatch(pre_state)
    except Exception:
        store.close_rollback_candidate(execution_id, n)
        raise
    outputs = {"image_reference": reference, "old_image_id": running_id}
    # Held unless a return below says otherwise: an unexpected exception keeps the old image (and its hold tag) safe, as
    # the local canary does.
    window = "hold"
    try:
        try:
            window = "close"                 # until the recreate: nothing deployed, nothing to keep
            failed = _act_or_lost(docker, ["docker", "tag", running_id, hold], ssh_act.SERVICE_TIMEOUT_S, "holding the old image")
            if failed:
                return StepOutcome("failed", "not_applied", f"could not hold the old image, nothing pulled: {failed}")
            failed = _act_or_lost(docker, docker.compose(binding["project"], binding["config_files"], "pull",
                                                         binding["service"], working_dir=binding["working_dir"]),
                                  ssh_act.PULL_TIMEOUT_S, "pull")
            if failed:
                return StepOutcome("failed", "not_applied", f"pull failed: {failed}")
            new_id = docker.image_id(reference)
            if not new_id:
                return StepOutcome("failed", "not_applied", f"cannot read the pulled image on {alias}")
            store.note_step_progress(execution_id, n, {"phase": "pulled", "pulled_image_id": new_id})
            outputs["new_image_id"] = new_id
            if new_id == running_id:
                return StepOutcome("passed", "not_applied", f"already on the current {reference}", outputs)
            # Phase 2 deploys exactly what phase 1 resolved: refuse if anything moved during the pull.
            again = recheck_service(docker, binding, for_mutation=True, allow_guarded_update=True)
            if canary_reference(docker, binding, again) != reference:
                return StepOutcome("failed", "not_applied", "the image reference changed during the update")
        except _Lost as exc:
            # Nothing was recreated: the hold tag or the pull may have landed, neither changes the running service.
            return StepOutcome("failed", "not_applied", f"{exc}; nothing was deployed")
        except actions.TargetError as exc:
            return StepOutcome("failed", "not_applied", f"{_clip(str(exc))} during the update")

        window = "hold"
        store.note_step_progress(execution_id, n, {"phase": "deploying"})
        try:
            failure = _canary_up(docker, binding, new_id, reference, inverse=False)
        except _Lost as exc:
            window = "hold"
            return StepOutcome("failed", "unknown", f"{exc}; PE checks it on {alias}'s next read", outputs)
        if failure is None:
            store.set_execution_status(execution_id, "verifying")
            ok, reason = _watch(docker, binding["container"], clock, started_after=None, restarts_before=0,
                                timeout=engine_mod.CANARY_WATCH_SECONDS)
            if ok:
                window = "grace"
                return StepOutcome("passed", "applied",
                                   f"{reference} on {alias}: {running_id[:12]} → {new_id[:12]}, {reason}", outputs)
            if ok is None:
                window = "hold"
                return StepOutcome("failed", "unknown", f"{reference} deployed on {alias}; {reason}", outputs)
            failure = f"canary watch failed: {reason}"

        # The inverse, only onto the image PE held: if the hold tag no longer names it, the old image may be gone, and
        # retagging would point the reference at whatever is left. Say so and stop.
        store.note_step_progress(execution_id, n, {"phase": "rolling_back"})
        window = "hold"
        try:
            held = docker.image_id(hold)
        except actions.TargetError as exc:
            return StepOutcome("failed", "unknown", f"{failure}; could not check the held image: {_clip(str(exc))}",
                               outputs)
        if held != running_id:
            return StepOutcome("failed", "unknown", f"{failure}; the old image is gone from {alias} "
                                                    f"({hold} {'is missing' if held is None else 'moved'}): roll back by hand",
                               outputs)
        try:
            undone = _canary_up(docker, binding, running_id, reference, inverse=True)
        except _Lost as exc:
            return StepOutcome("failed", "unknown", f"{failure}; rolling back: {exc}", outputs)
        if undone is None:
            ok, reason = _watch(docker, binding["container"], clock, started_after=None, restarts_before=0,
                                timeout=engine_mod.CANARY_ROLLBACK_WATCH_SECONDS)
            if ok:
                window = "close"
                return StepOutcome("failed", "not_applied", f"{failure}; rolled back to {running_id[:12]}", outputs)
            undone = f"the restored image is not stable: {reason}"
        return StepOutcome("failed", "unknown", f"{failure}; rollback also failed: {undone}", outputs)
    finally:
        # The local window rule (engine `_canary`): a clean update keeps the old image for the grace period from when it
        # landed; anything unknown holds it until a person settles it; everything else closes it. The hold tag on the host
        # is removed after the window ends, on that host's next good read (`release_holds`).
        if window == "grace":
            store.extend_rollback_candidate(execution_id, n, engine.svc._clock() + engine_mod.CANARY_CANDIDATE_GRACE_SECONDS)
        elif window == "close":
            store.close_rollback_candidate(execution_id, n)
        else:
            store.hold_rollback_candidate(execution_id, n)


def _project_states(docker: RemoteDocker, project: str, files: tuple[list[str], str]) -> dict[str, str]:
    """`files` here and in the stack helpers below is the pair (compose files, project directory)."""
    states = {}
    for ref in docker.ps(project, *files):
        container = docker.inspect(ref)
        if container is not None:
            states[container.id] = container.state
    return states


def _stack_up(docker, project, files, clock: _Clock,
              timeout: float = STACK_VERIFY_TIMEOUT_SECONDS) -> tuple[bool | None, str]:
    """True, False, or None when PE could not see enough of the window to say (see `_watch`). The restart baselines come
    from the first good read; when a gap in contact came before it, a crash loop in the gap cannot be ruled out, so a
    pass is None."""
    start = clock.monotonic()
    good_since, baselines, gap, blind_start = None, {}, None, False
    while True:
        now = clock.monotonic()
        try:
            refs = docker.ps(project, *files)
            if not refs:
                return False, "no containers started"
            waiting = []
            for ref in refs:
                c = docker.inspect(ref)
                if c is None:
                    return False, f"{ref[:12]} disappeared"
                if c.id not in baselines and gap is not None:
                    blind_start = True
                baseline = baselines.setdefault(c.id, c.restarts)
                if c.state != "running":
                    return False, f"{c.name}: status={c.state}"
                if c.health == "unhealthy":
                    return False, f"{c.name}: healthcheck failing"
                if c.restarts - baseline >= 1:
                    return False, f"{c.name}: restarted during verification"
                if c.health not in ("healthy", "none"):
                    waiting.append(f"{c.name}={c.health}")
        except actions.TargetError as exc:
            if not _no_answer(exc):
                return False, f"could not read it back: {_clip(str(exc))}"
            gap, good_since = exc, None
            if clock.monotonic() - start >= timeout:
                return None, _lost(exc)
            clock.sleep(POLL_SECONDS)
            continue
        if not waiting:
            good_since = now if good_since is None else good_since
            if now - good_since >= VERIFY_STABLE_SECONDS:
                if blind_start:
                    return None, f"all {len(refs)} containers up, but {GAP_RESTARTS.replace('its', 'a')} ({_lost(gap)})"
                return True, f"all {len(refs)} containers stable for {int(now - good_since)}s"
        else:
            good_since = None
        if now - start >= timeout:
            if gap is not None:
                return None, f"{GAP_TIMEOUT} ({_lost(gap)})"
            return False, f"not healthy within {int(timeout)}s ({', '.join(waiting) or 'stability window not reached'})"
        clock.sleep(POLL_SECONDS)


def _stack_down(docker, project, files, clock: _Clock,
                timeout: float = STACK_VERIFY_TIMEOUT_SECONDS) -> tuple[bool | None, str]:
    """True, False, or None when the host gave no answer until the timeout (see `_watch`)."""
    start = clock.monotonic()
    gap = None
    while True:
        try:
            refs = docker.ps(project, *files)
        except actions.TargetError as exc:
            if not _no_answer(exc):
                return False, f"could not read it back: {_clip(str(exc))}"
            gap = exc
            if clock.monotonic() - start >= timeout:
                return None, _lost(exc)
            clock.sleep(POLL_SECONDS)
            continue
        if not refs:
            return True, "no containers remain"
        if clock.monotonic() - start >= timeout:
            if gap is not None:
                return None, f"{GAP_TIMEOUT} ({_lost(gap)})"
            return False, f"containers still present after {int(timeout)}s"
        clock.sleep(POLL_SECONDS)


def _stack_outputs(docker, project, files, services) -> list[dict]:
    result = []
    for service in services:
        refs = docker.ps(project, *files, service)
        if len(refs) != 1:
            raise RemoteError(f"{project}/{service} has {len(refs)} containers after up")
        c = docker.inspect(refs[0])
        if c is None:
            raise RemoteError(f"{project}/{service} disappeared after up")
        result.append({"project": project, "service": service, "container_name": c.name, "container_id": c.id})
    return result


# ── rollback (start <-> stop) ────────────────────────────────────────────────────────────────────────────────────────────

def now_effect(row: dict, docker: RemoteDocker | None = None) -> str:
    """Fresh host facts for an `unknown` remote step, against what was recorded before it ran: applied, not_applied or
    unknown. A missing container or another engine behind the alias stays unknown: it is never guessed."""
    effect, _ = settle_reason(row, docker)
    return effect


def settle_reason(row: dict, docker: RemoteDocker | None = None) -> tuple[str, str]:
    pre = row.get("pre_state") or {}
    params = row.get("params") or {}
    alias = params.get("host")
    if not alias or not pre.get("engine_id"):
        return "unknown", "nothing was recorded before it ran"
    docker = docker or RemoteDocker(alias)
    try:
        if docker.engine_id() != pre["engine_id"]:
            return "unknown", f"{alias} now reaches a different Docker engine"
        kind = row["type"]
        if kind == "update.canary":
            # What the container runs now, against what PE recorded: the pulled image is applied, the old one is not.
            binding = row.get("binding") or {}
            c = docker.inspect(binding.get("container", ""))
            if c is None:
                return "unknown", "the container is gone"
            # The local rule (engine `_reconcile_canary`, Codex T42): only "still on the old image, before any rollback"
            # settles. A new image that was never watched, or an old one restored and never watched, stays unknown, and
            # its window stays held for a person.
            pulled, running = pre.get("pulled_image_id"), pre.get("running_image_id")
            if pre.get("phase") == "rolling_back":
                return "unknown", "interrupted while rolling back; the restored image was never watched"
            if running and c.image_id == running:
                return "not_applied", f"the new image was never deployed ({running[:12]} still running)"
            if pulled and c.image_id == pulled:
                return "unknown", f"it runs the new image {pulled[:12]}, which PE never watched"
            return "unknown", f"it runs {c.image_id[:12] or 'an unreadable image'}"
        if kind in ("service.restart", "container.restart"):
            c = docker.inspect(pre.get("container_id", ""))
            if c is None:
                return "unknown", "the container is gone"
            if started_later(c.started, pre.get("started", "")):
                return "applied", f"it restarted (started {c.started})"
            if c.started == pre.get("started"):
                return "not_applied", "it did not restart (same start time)"
            return "unknown", "its start time cannot be compared"
        if kind in ("service.start", "service.stop"):
            c = docker.inspect(pre.get("container_id", ""))
            if c is None or "running" not in pre:
                return "unknown", "the container is gone"
            running, wanted = c.state == "running", kind == "service.start"
            if running == wanted and pre["running"] != wanted:
                return "applied", f"it is {c.state}"
            if running == pre["running"]:
                return "not_applied", f"it is still {c.state}"
            return "unknown", f"it is {c.state}"
        if kind in ("stack.up", "stack.down"):
            binding = row.get("binding") or {}
            states = _project_states(docker, binding["project"], (binding["config_files"], binding["working_dir"]))
            before = pre.get("containers") or {}
            if kind == "stack.down":
                if not states and before:
                    return "applied", "no containers remain"
                if states == before:
                    return "not_applied", "its containers are as they were"
                return "unknown", "its containers changed in another way"
            if states and all(s == "running" for s in states.values()) and before != states:
                return "applied", "every container is running"
            if states == before:
                return "not_applied", "its containers are as they were"
            return "unknown", "its containers changed in another way"
    except actions.TargetError as exc:
        return "unknown", f"could not read it: {_clip(str(exc))}"
    return "unknown", "no rule settles this step"


def inverse_binding(row: dict, docker: RemoteDocker | None = None) -> dict:
    """A fresh binding for the inverse of a remote start/stop."""
    params = row["params"]
    return bind_service(params["host"], (row.get("binding") or {})["container"], docker=docker)


def release_holds(store, alias: str, *, docker: RemoteDocker | None = None,
                  announce: Callable[[str], None] | None = None) -> int:
    """Remove PE's hold tags on `alias` whose rollback window has ended (closed, lapsed or settled). Called after a good
    collector read of that host, so a host that was not answering is retried on its next one. `docker image rm` of a tag
    deletes the image only when nothing else uses it, which is the point once the window is over. A tag that is already
    gone is done; one the host refuses to remove is said once and left (never forced)."""
    released = 0
    for row in store.remote_holds_to_release(alias, store._clock()):
        docker = docker or RemoteDocker(alias)
        tag = row["hold_tag"]
        if not ssh_act.is_hold(tag):
            store.mark_hold_released(row["execution_id"], row["step_n"], note="not a PE hold tag: left alone")
            continue
        rc, out, err = docker.act(["docker", "image", "rm", tag], ssh_act.SERVICE_TIMEOUT_S)
        if rc in (255, ssh_act.TIMEOUT_EXIT):
            break                                       # no answer: the next good read tries again
        text = (err or out or "").lower()
        if rc == 0 or "no such image" in text:
            store.mark_hold_released(row["execution_id"], row["step_n"], note="removed")
            released += 1
            continue
        if "cannot connect to the docker daemon" in text or "is the docker daemon running" in text:
            continue                                    # Docker itself is down there: retried on the next good read
        store.mark_hold_released(row["execution_id"], row["step_n"], note=f"not removed: {_clip(err or out)}")
        if announce is not None:
            try:
                announce(f"PE could not remove its hold tag {tag} on {alias} ({_clip(err or out)}); remove it by hand "
                         f"if you no longer need the old image")
            except Exception:  # noqa: BLE001
                log.warning("could not announce a hold tag left on %s", alias)
    return released


def reconcile_host(store, alias: str, *, docker: RemoteDocker | None = None,
                   announce: Callable[[str], None] | None = None) -> int:
    """Settle every unknown step on `alias` from fresh facts (called after a good collector read of it). Each step is settled
    once: one still unknown is recorded as checked and announced, then left for the operator."""
    settled = 0
    for row in store.unknown_remote_steps(alias):
        effect, reason = settle_reason(row, docker)
        if effect == "unknown" and "could not read" in reason:
            continue                              # the host answered the collector but not us: try on the next read
        label = f"{row['type']} on {alias} (run {row['execution_id'][:8]}, step {row['n']})"
        text = (f"outcome settled when {alias} answered: {effect.replace('_', ' ')} ({reason})" if effect != "unknown"
                else f"outcome still unknown when {alias} answered ({reason}): check it by hand")
        if store.settle_unknown_step(row["execution_id"], row["n"], effect=None if effect == "unknown" else effect,
                                     reason=text):
            settled += 1
            if announce is not None:
                try:
                    announce(f"{label}: {text}")
                except Exception:  # noqa: BLE001 -- a message never blocks the settling
                    log.warning("could not announce a settled remote step")
    return settled

