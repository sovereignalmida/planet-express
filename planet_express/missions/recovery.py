"""Crash classification (contract 11, brief 14.8): after any crash Core reads HOST STATE and decides; it never asks the
runtime and never believes the agent's own events.

    state == checkpoint            -> needs_operator, offering cancel (trust mode has no resume; an automatic restart only
                                      for Observe/Propose; nothing it covers changed, so there is nothing to roll back)
    state matches the end expected -> verifying (verification is read-only, so running it again is safe)
    anything else, or unreadable   -> recovery_required, then needs_operator or rollback_pending

Nothing here replays anything. Intent is journaled by Core before a session starts and at each phase change
(`journal_intent`); an intent with no `intent.done` is one whose effect is UNKNOWN, and recovery lists it under
`refused_replays` and leaves it to an operator decision. Only events written by `core` or `supervisor` are read: an
event stream the agent can influence (worker or tool events) has no say, so a hostile stream claiming success changes
nothing.
"""

import logging
import os
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .models import Grant, Mission, MissionEvent
from .state import IllegalTransition, is_legal, transition
from .store import MissionStore

log = logging.getLogger("planetexpress.missions.recovery")

TRUSTED_ACTORS = frozenset({"core", "supervisor"})
RESTORABLE = ("image_id", "command", "env_hash", "mounts", "networks", "labels", "restart_policy", "health")
PHASES = ("investigation", "execution", "verification")
# Only a crash in these states may be routed to `verifying`. A mission that is rolling back, waiting
# for an operator or still investigating is never promoted toward completion by a classification.
VERIFY_FROM = frozenset({"executing", "recovery_required", "verifying"})
MUTATING = ("repair", "change", "critical")


# ── the journal ─────────────────────────────────────────────────────────────────────────────────────

def journal_intent(ms: MissionStore, mission_id: str, phase: str, summary: str = "", *, actor: str = "core") -> str:
    """Write the intent BEFORE acting. Returns its id; `journal_done` closes it once the effect is known."""
    if phase not in PHASES:
        raise ValueError(f"unknown phase {phase!r}")
    intent_id = "I-" + secrets.token_hex(6)
    ms.append_event(mission_id, "note", actor, {"event": "intent", "id": intent_id, "phase": phase,
                                                "summary": summary[:200]})
    return intent_id


def journal_done(ms: MissionStore, mission_id: str, intent_id: str, effect: str, *, actor: str = "core") -> None:
    """Close an intent whose effect Core has established: `applied`, `not_applied` or `rolled_back`."""
    if effect not in ("applied", "not_applied", "rolled_back"):
        raise ValueError(f"unknown effect {effect!r}")
    ms.append_event(mission_id, "note", actor, {"event": "intent.done", "id": intent_id, "effect": effect})


def close_open_intents(ms: MissionStore, mission_id: str, effect: str, *, actor: str = "core") -> int:
    """Close every open intent of a mission with `effect` (Core has established it). Returns how many were closed."""
    ids = open_intents(ms.events(mission_id))
    for intent_id in ids:
        journal_done(ms, mission_id, intent_id, effect, actor=actor)
    return len(ids)


def _body(event: MissionEvent) -> dict[str, Any]:
    import json
    try:
        body = json.loads(event.body_json)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def open_intents(events: Iterable[MissionEvent]) -> list[str]:
    """Ids of journaled intents with no `intent.done`: their effect is unknown. Trusted actors only."""
    opened: dict[str, str] = {}
    for event in events:
        if event.kind != "note" or event.actor not in TRUSTED_ACTORS:
            continue
        body = _body(event)
        if body.get("event") == "intent" and isinstance(body.get("id"), str):
            opened[body["id"]] = str(body.get("phase", ""))
        elif body.get("event") == "intent.done":
            opened.pop(str(body.get("id")), None)
    return sorted(opened)


# ── host state (Core's own reading) ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class HostState:
    """What Core read from the host just now. `readable` is False when any part could not be read: classification then
    treats the state as diverged (it cannot be shown equal to anything)."""
    readable: bool = True
    files: Mapping[str, str | None] = field(default_factory=dict)          # path -> sha256 (None: absent)
    services: Mapping[str, dict[str, Any] | None] = field(default_factory=dict)   # <stack>/<svc> -> restorable facts
    units: Mapping[str, str] = field(default_factory=dict)
    problems: tuple[str, ...] = ()


def collect_host_state(checkpoint_service: Any, manifest: Mapping[str, Any]) -> HostState:
    """Read every file and service the manifest covers, through the S5 service and its provider. A read that fails
    makes the whole state unreadable. Ports and the mount table are NOT compared: they move without anyone changing
    anything, so they would report a change no session made."""
    problems: list[str] = []
    files: dict[str, str | None] = {}
    for entry in manifest.get("files", []):
        sha, _data, problem, _meta = checkpoint_service._current(entry)
        if problem is not None:
            problems.append(f"{entry['path']}: unreadable")
        files[entry["path"]] = sha
    services: dict[str, dict[str, Any] | None] = {}
    for name in manifest.get("facts", {}).get("services", {}):
        try:
            facts = checkpoint_service.provider.inspect(name)
        except Exception:                                    # noqa: BLE001 - provider failures are unreadable state
            problems.append(f"{name}: facts unreadable")
            continue
        services[name] = _comparable(facts)
    units: dict[str, str] = {}
    wanted = list(manifest.get("facts", {}).get("units", {}))
    if wanted:
        try:
            units = dict(checkpoint_service.provider.unit_hashes(wanted))
        except Exception:                                    # noqa: BLE001
            problems.append("units unreadable")
    return HostState(readable=not problems, files=files, services=services, units=units, problems=tuple(problems))


def _comparable(facts: Any) -> dict[str, Any] | None:
    from .checkpoint.provider import comparable_facts
    return comparable_facts(facts)


def _has_entries(path: str) -> bool:
    try:
        return bool(os.listdir(path))
    except OSError:
        return True


def matches_checkpoint(host: HostState, manifest: Mapping[str, Any], post: Mapping[str, Any] | None = None) -> bool:
    """Is the host exactly as the checkpoint recorded it? Anything unknown is "no", and so is an EMPTY comparison: a
    manifest that covers no file, service or unit shows nothing about the host, so it cannot prove "unchanged".

    rc14.3: with `post`, the post-change manifest taken when THIS run's session ended, the question is "is nothing this run changed
    still different?": a file or service the run left as the checkpoint had it (`untouched_by_run`) is not compared, so another
    mission's later change does not hold this one's cancel. Pass it only when it was taken after the run's last session ended."""
    if not host.readable:
        return False
    for item in manifest.get("created") or []:            # 5.4.2: a stack the run was to create is there: not as the checkpoint had it
        path = str(item.get("path", "")) if isinstance(item, dict) else ""
        if not path or (os.path.lexists(path) and ("pre_existing" not in item or _has_entries(path))):
            return False
    facts = manifest.get("facts", {})
    if not (manifest.get("files") or facts.get("services") or facts.get("units")):
        return False
    untouched_files: set[str] = set()
    untouched_services: Mapping[str, Any] = {}
    if post is not None:
        from .checkpoint.service import untouched_by_run
        untouched_files, untouched_services = untouched_by_run(dict(manifest), dict(post))
    for entry in manifest.get("files", []):
        if entry["path"] in untouched_files:
            continue
        if entry["path"] not in host.files or host.files[entry["path"]] != entry["sha256"]:
            return False
    for name, facts in manifest.get("facts", {}).get("services", {}).items():
        if name in untouched_services:
            continue
        if name not in host.services:
            return False
        # Both sides through the same projection the restore uses: a container recreated with the same configuration (new id,
        # new start time, Compose's per-recreate labels) matches; a container that exists now but did not then does not.
        have, want = _comparable(host.services[name]), _comparable(facts)
        if (want is None) != (have is None):
            return False
        if want is not None and any(want.get(k) != have.get(k) for k in RESTORABLE):    # type: ignore[union-attr]
            return False
    for name, digest in manifest.get("facts", {}).get("units", {}).items():
        if host.units.get(name) != digest:
            return False
    return True


# ── the end expectation (from the APPROVED plan only) ───────────────────────────────────────────────

@dataclass(frozen=True)
class Expectation:
    files: Mapping[str, str] = field(default_factory=dict)                    # path -> sha256
    services: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)   # service -> subset of restorable facts

    def __bool__(self) -> bool:
        return bool(self.files or self.services)


def end_expectation(mission: Mission) -> Expectation | None:
    """The end state the approved plan declares under `expected_state`, or None. Only a Change/Critical plan carries
    one, and only the plan Core hashed and an operator approved: nothing the runtime reports can set it."""
    if mission.tier not in ("change", "critical") or not mission.plan_json:
        return None
    from .canonical import CanonicalError, loads_strict
    try:
        plan = loads_strict(mission.plan_json)
    except CanonicalError:
        return None
    raw = plan.get("expected_state") if isinstance(plan, dict) else None
    if not isinstance(raw, dict):
        return None
    files, services = raw.get("files", {}), raw.get("services", {})
    if (not isinstance(files, dict) or not isinstance(services, dict)
            or any(not isinstance(v, str) for v in files.values())
            or any(not isinstance(v, dict) or not set(v) <= set(RESTORABLE) for v in services.values())):
        return None
    expectation = Expectation(files, services)
    return expectation or None


def matches_expectation(host: HostState, expected: Expectation | None) -> bool:
    if expected is None or not host.readable:
        return False
    if any(host.files.get(path, object()) != sha for path, sha in expected.files.items()):
        return False
    for name, facts in expected.services.items():
        have = host.services.get(name)
        if have is None or any(have.get(k) != v for k, v in facts.items()):
            return False
    return True


# ── classification ──────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Classification:
    state: str                         # needs_operator | verifying | recovery_required
    reason: str
    phase: str
    next_state: str | None = None      # for recovery_required: needs_operator | rollback_pending
    offers: tuple[str, ...] = ()       # what an operator may choose; "replay" is never among them
    auto_restart: bool = False         # only ever True for Observe/Propose
    partially_applied: bool = False
    refused_replays: tuple[str, ...] = ()      # journaled intents whose effect is unknown: never replayed


def _phase(status: str) -> str:
    return {"investigating": "investigation", "verifying": "verification"}.get(status, "execution")


def classify(mission: Mission, host_state: HostState | None, checkpoint: Mapping[str, Any] | None,
             events: Sequence[MissionEvent], post: Mapping[str, Any] | None = None) -> Classification:
    """Decide what a crashed mission is, from the host and the trusted journal. `events` is read only for Core's own
    journal; `host_state` must come from `collect_host_state` (Core's reading), never from the runtime."""
    if mission.status in ("completed", "failed", "rolled_back", "cancelled"):
        raise ValueError(f"{mission.id} is already {mission.status}")
    phase = _phase(mission.status)
    if mission.tier in ("observe", "propose"):
        # No mutation is possible: the one automatic restart there is.
        return Classification("needs_operator", "an observe/propose session cannot have changed anything", phase,
                              offers=("restart", "cancel"), auto_restart=True)
    unknown = tuple(open_intents(events))
    grant: Grant = mission.grant()
    if checkpoint is None or host_state is None:
        return Classification("recovery_required", "there is no checkpoint or no host reading to compare with", phase,
                              next_state="needs_operator", offers=("cancel",), partially_applied=True,
                              refused_replays=unknown)
    if matches_checkpoint(host_state, checkpoint, post):
        return Classification("needs_operator", "the checkpointed files and services are as the checkpoint recorded them: nothing they cover was changed (other files and data are not checked)", phase,
                              offers=("cancel",), refused_replays=unknown)      # trust mode has no resume; nothing to roll back
    if matches_expectation(host_state, end_expectation(mission)):
        if mission.status not in VERIFY_FROM:
            return Classification("needs_operator", f"the host matches the expected end state but the mission is "
                                  f"{mission.status}: an operator decides", phase, offers=("cancel",),
                                  partially_applied=True, refused_replays=unknown)
        return Classification("verifying", "the host matches the end state the approved plan expects", phase,
                              partially_applied=False, refused_replays=unknown)
    reason = ("the host could not be read completely" if not host_state.readable
              else "the host differs from both the checkpoint and the expected end state")
    rollback = grant.on_verify_fail == "rollback"
    return Classification("recovery_required", reason, phase,
                          next_state="rollback_pending" if rollback else "needs_operator",
                          offers=("rollback", "cancel"), partially_applied=True,
                          refused_replays=unknown)


def apply_classification(ms: MissionStore, mission_id: str, c: Classification, *, actor: str = "core") -> str:
    """Take the classification's edge(s) and record it. Returns the state the mission is in afterwards. A refused
    edge leaves the mission where it was (it is already non-terminal and recoverable by an operator)."""
    ms.append_event(mission_id, "decision", actor, {
        "event": "recovery.classified", "state": c.state, "next": c.next_state, "phase": c.phase, "reason": c.reason,
        "offers": list(c.offers), "partially_applied": c.partially_applied,
        "refused_replays": list(c.refused_replays)})
    if c.partially_applied:
        ms.set_outcome(mission_id, ms.get_mission(mission_id).outcome, "partially_applied", actor)
    path = [c.state] if c.next_state is None else [c.state, c.next_state]
    for target in path:
        current = ms.get_mission(mission_id).status
        if current == target:
            continue
        if not is_legal(current, target) and target == "verifying":
            path_via = "recovery_required"
            if is_legal(current, path_via):
                transition(ms.store, mission_id, path_via, actor)
        try:
            from planet_express.missions import holds
            transition(ms.store, mission_id, target, actor, why=holds.RECOVERED if target == "needs_operator" else None)
        except IllegalTransition as exc:
            log.warning("recovery edge %s -> %s refused for %s: %s", current, target, mission_id, exc)
            break
    return ms.get_mission(mission_id).status
