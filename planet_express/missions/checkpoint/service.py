"""The checkpoint service (contract §7, brief slice 5).

`create` validates scope and the disk guard, then captures files and host facts into
the store and records the reference on the mission row. `capture_post` takes the post-change manifest.
`restore` is compare-and-swap: any file that is not in a state this checkpoint knows (the post-change hash, or
the original hash when it was already restored) blocks the whole restore and nothing is written, unless an
operator acknowledges the drift, in which case the drifted bytes are kept first. `purge` removes the directory
and leaves the mission's reference. Entry points are for the supervisor and tests; no operator RPC lives here.

File contents never appear in an event, a log line or an error string: only paths, hashes and field names.

Residual races, stated plainly. There is no cross-process lock on the files a mission touches, and POSIX has no
"replace this inode only if it is still that inode". Restore therefore narrows the window rather than closing it:
every destination is hashed through the same directory fd and O_NOFOLLOW open immediately before its rename, and
a mismatch aborts and is reported as drift. A writer that changes the file between that check and the rename
still wins the race; the supervisor must have proven the session dead (and fenced) before it restores.

The `operator:` actor check in `restore(ack_drift=True)` is a guard against internal callers, not authentication.
The authenticated identity is derived by the slice 7 RPC layer from the dashboard or Telegram session and is
never taken from request parameters.
"""

import json
import logging
import os
import secrets
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..events import insert_event
from ..hooks import is_pe_path
from ..models import Mission
from ..state import (
    NON_TERMINAL,
    TERMINAL,
    IllegalTransition,
    MissionNotFound,
    transition,
)
from ..store import MissionStore
from . import safefs
from .provider import (
    RESTORABLE_FIELDS,
    CheckpointProvider,
    ContainerFacts,
    ProviderError,
    StackConfig,
    comparable_facts,
    default_project_name,
)
from .store import CheckpointStore, StoreError

log = logging.getLogger("planetexpress.missions.checkpoint")

MANIFEST_V = 1


class CheckpointError(Exception):
    """Base for every typed refusal."""


class CheckpointDisabled(CheckpointError):
    """Missions are off: no checkpoint code path runs."""


class ScopeRefused(CheckpointError):
    """The scope contains something Core cannot capture and restore (a grant cannot cover it)."""


class DiskGuardError(CheckpointError):
    pass


class CheckpointExists(CheckpointError):
    pass


class CheckpointNotFound(CheckpointError):
    pass


class CheckpointCorrupt(CheckpointError):
    pass


class CheckpointInUse(CheckpointError):
    pass


class ScopeChanged(CheckpointError):
    """A compose file changed between validation and capture so that the files it references no longer match
    the validated set. The checkpoint was discarded."""


class CheckpointId(str):
    """The checkpoint id, carrying what the caller may want to say about it."""
    facts_unavailable: tuple[str, ...] = ()       # stacks whose compose file was not valid YAML: files captured, no service facts

    def __new__(cls, value: str, facts_unavailable: tuple[str, ...] = ()):
        obj = super().__new__(cls, value)
        obj.facts_unavailable = facts_unavailable
        return obj


@dataclass(frozen=True)
class CheckpointSettings:
    max_file_bytes: int = 1024 * 1024
    max_total_bytes: int = 256 * 1024 * 1024
    max_store_bytes: int = 2 * 1024 * 1024 * 1024
    retention_days: int = 90

    @classmethod
    def from_config(cls, cfg: Any) -> "CheckpointSettings":
        return cls(cfg.max_file_bytes, cfg.max_total_bytes, cfg.max_store_bytes, cfg.retention_days)


@dataclass(frozen=True)
class CheckpointScope:
    stacks: tuple[str, ...] = ()
    services: tuple[str, ...] = ()           # "<stack>/<service>"
    files: tuple[str, ...] = ()              # extra absolute file paths to capture
    units: tuple[str, ...] = ()

    plan_files: tuple[str, ...] = ()         # rc14.5: the files the confirmed plan says it changes, anywhere on the host
    new_stacks: tuple[str, ...] = ()         # 5.4.2: stacks the run creates: recorded as `created`, taken away again by Undo

    @classmethod
    def from_grant_scope(cls, scope: Any, *, units: Sequence[str] = ()) -> "CheckpointScope":
        """A Repair's checkpoint: its stacks' and services' compose files and what they reference, the container facts, and every
        file the confirmed plan lists (`files`, rc14.5), wherever it is. Data volumes are not captured (that is a backup's job, and
        trust mode does not require one). A new stack (5.4.2) is recorded as created: where its folder goes and its project."""
        return cls(tuple(scope.stacks), tuple(scope.services), (), tuple(units), tuple(getattr(scope, "files", ()) or ()),
                   tuple(getattr(scope, "new_stacks", ()) or ()))


@dataclass
class RestoreReport:
    status: str                                      # done | refused | failed
    drifted: list[dict[str, str | None]] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    drift_saved: list[str] = field(default_factory=list)
    unrestored: list[dict[str, Any]] = field(default_factory=list)       # restorable facts that still differ
    meta_skipped: list[dict[str, Any]] = field(default_factory=list)     # owner/ACL that could not be set
    # rc14.3: what this run did NOT change but someone changed since it ended (another mission, the operator). Never acted on, never
    # counted against the outcome: {"path" | "service": ..., "note": LEFT_ALONE_NOTE}.
    left_alone: list[dict[str, Any]] = field(default_factory=list)
    observational: dict[str, Any] = field(default_factory=dict)          # reported, never asserted
    reason: str | None = None
    written_stacks: set[str] = field(default_factory=set)
    removed_stacks: list[dict[str, str]] = field(default_factory=list)   # 5.4.2: new stacks Undo took down: {"stack", "kept_at"}
    actions: dict[str, list[str]] = field(default_factory=dict)          # what the restore did to services: {"up": [...], "restart": [...]}
    configs_before: dict[str, StackConfig | None] = field(default_factory=dict)   # per written stack, resolved before the files went back

    def why(self) -> str | None:
        """The reason a restore did not finish cleanly, in one line: the restore's own reason, else the first unrestored
        service's (a failed `up` says what Compose said), else None."""
        if self.reason:
            return self.reason
        for item in self.unrestored:
            if item.get("reason"):
                return f"{item.get('service', '?')}: {item['reason']}"[:300]
        if self.unrestored:
            first = self.unrestored[0]
            return f"{first.get('service', '?')}: {', '.join(first.get('fields', []))} still differ from the checkpoint"[:300]
        return None

    @property
    def partial(self) -> bool:
        """Some files were written and the restore did not finish: the host is half-restored."""
        return self.status != "done" and bool(self.written)

    @property
    def ok(self) -> bool:
        return self.status == "done" and not self.unrestored and not self.meta_skipped


@dataclass
class _Planned:
    path: str
    real: str
    symlink: bool
    stack: str | None
    kind: str
    meta: safefs.FileMeta
    base: str = ""       # directory its relative references resolve against
    aliases: list[str] = field(default_factory=list)   # other in-scope paths that resolve to the same real file
    root: str = ""       # the root every safe-fs call for it is made against: "" is the stacks root; a plan file's is "/"
    also_stacks: list[str] = field(default_factory=list)   # other stacks that name the same file (an outside env_file they share)


PLAN_FILE = "plan_file"
HOST_ROOT = "/"
_HOST_ROOT_KINDS = (PLAN_FILE, "env_file", "include")     # what may be captured outside the stacks root (rc14.5, rc14.6.1)
# Why a plan file is not covered by Undo. Words only, never the file's contents.
NOT_COVERED_ABSENT = "did not exist before the run: Undo will not remove it"
NOT_COVERED_PE = "is part of Planet Express itself"


class _Hooks:
    """Test seams: fault injection between steps. Production leaves every one as a no-op."""

    def after_file_restored(self, count: int) -> None:
        pass

    def before_capture(self, planned: "list[_Planned]") -> None:
        pass

    def after_file_read(self, real: str) -> None:
        pass

    def before_reserve(self, mission_id: str) -> None:
        pass


class CheckpointService:
    def __init__(self, *, mission_store: MissionStore, root: Path | str, stacks_root: Path | str,
                 provider: CheckpointProvider,
                 settings: CheckpointSettings | None = None, enabled: Callable[[], bool] | bool = True,
                 trace: Callable[[str, str], None] | None = None, hooks: _Hooks | None = None,
                 baseline_provider: Callable[[], Sequence[Any]] | None = None, pe_paths: Sequence[str] = ()):
        self.missions = mission_store
        self.pe_paths = tuple(pe_paths)          # this install's own paths (config, database, code): never covered by Undo
        # Slice 8: returns the normalised scan findings (`verify.baseline.Finding`) at this moment. When set, a
        # checkpoint is not created without one (a failed scan is a refusal): verification compares against it.
        self.baseline_provider = baseline_provider
        self.store = CheckpointStore(root, trace=trace)
        self.stacks_root = safefs.real_root(str(stacks_root))
        self.provider = provider
        self.settings = settings or CheckpointSettings()
        self._enabled = enabled if callable(enabled) else (lambda: enabled)
        self.hooks = hooks or _Hooks()

    # ── guards ──────────────────────────────────────────────────────────────
    def _require_enabled(self) -> None:
        if not self._enabled():
            raise CheckpointDisabled("missions are disabled")

    def _now(self) -> int:
        return self.missions._now()

    def _event(self, mission_id: str, name: str, actor: str, body: dict[str, Any]) -> None:
        self.missions.append_event(mission_id, "note", actor, {"event": name, **body})

    # ── startup ─────────────────────────────────────────────────────────────
    def startup_scan(self) -> dict[str, list[str]]:
        """Quarantine every directory without the COMMITTED marker; report committed ones no mission references."""
        self._require_enabled()
        quarantined = self.store.quarantine_uncommitted()
        self.store.purge_quarantine(self._now())
        referenced = {m.checkpoint_id for m in self.missions.list_missions() if m.checkpoint_id}
        unreferenced = [c for c in self.store.list_ids() if c not in referenced]
        return {"quarantined": quarantined, "unreferenced": unreferenced,
                "purge_pending": self.store.pending_removals()}

    # ── create ──────────────────────────────────────────────────────────────
    def create(self, mission_id: str, scope: CheckpointScope) -> CheckpointId:
        self._require_enabled()
        mission = self.missions.get_mission(mission_id)
        if mission.checkpoint_id:
            raise CheckpointExists(f"{mission_id} already has checkpoint {mission.checkpoint_id}")
        if mission.status not in NON_TERMINAL:
            raise CheckpointError(f"{mission_id} is {mission.status}; a checkpoint is for a live mission")
        planned, not_covered = self._validate(scope)
        created = self._created_stacks(scope)
        total = sum(p.meta.size for p in planned)
        if total > self.settings.max_total_bytes:
            raise DiskGuardError(f"scope is {total} bytes; the per-checkpoint limit is {self.settings.max_total_bytes}")
        if self.store.root.exists() and self.store.total_bytes() + total > self.settings.max_store_bytes:
            raise DiskGuardError(f"the checkpoint store would exceed {self.settings.max_store_bytes} bytes")

        checkpoint_id, manifest = None, None
        for attempt in (1, 2):
            checkpoint_id = "C-" + secrets.token_hex(8)
            try:
                self.hooks.before_capture(planned)
                self.store.new_checkpoint(checkpoint_id)
                # The scan baseline is taken PER ATTEMPT, so the one committed describes the host the committed
                # capture saw (a ScopeChanged retry takes a fresh one).
                baseline_text, baseline_sha, baseline_count = self._take_baseline()
                manifest = self._capture(checkpoint_id, mission_id, scope, planned, list(not_covered))
                if created:
                    manifest["created"] = created
                manifest["baseline"] = None
                if baseline_text is not None:
                    self.store.write_baseline(checkpoint_id, baseline_text.encode("utf-8"))
                    manifest["baseline"] = {"sha256": baseline_sha, "findings": baseline_count}
                self.store.commit(checkpoint_id, manifest)
                break
            except ScopeChanged:
                self.store.discard(checkpoint_id)
                if attempt == 2:
                    raise
                planned, not_covered = self._validate(scope)  # one retry against what the files say now
            except BaseException:
                self.store.discard(checkpoint_id)
                raise
        self.hooks.before_reserve(mission_id)
        # Reserve the mission's slot atomically: the loser of a race keeps nothing.
        terminal = tuple(TERMINAL)
        now = self._now()
        reserved = False
        with self.missions.store._write() as conn:
            cur = conn.execute(
                "UPDATE missions SET checkpoint_id=?, updated_at=? WHERE id=? AND checkpoint_id IS NULL "
                f"AND status NOT IN ({','.join('?' * len(terminal))})", (checkpoint_id, now, mission_id, *terminal))
            if cur.rowcount == 1:
                reserved = True
                insert_event(conn, mission_id, "note", "core",
                             {"event": "checkpoint.created", "checkpoint": checkpoint_id, "files": len(planned),
                              "bytes": sum(f["size"] for f in manifest["files"]),
                              "facts_unavailable": manifest["facts_unavailable"],
                              "hashes": {f["path"]: f["sha256"] for f in manifest["files"]},
                              **({"created": [c["stack"] for c in created]} if created else {}),
                              **({"not_covered": manifest["not_covered"]} if manifest.get("not_covered") else {})}, now)
        if not reserved:
            self.store.remove(checkpoint_id)
            raise CheckpointExists(f"{mission_id} already has a checkpoint, or is no longer live")
        return CheckpointId(checkpoint_id, tuple(manifest["facts_unavailable"]))

    def retire_unused(self, mission_id: str) -> str | None:
        """Forget a checkpoint no session ever ran under, so the next start takes a fresh one.

        A start that fails after the checkpoint is taken but before any session row exists (a refusal after the checkpoint, a
        lease or lock wait) leaves the mission waiting in `awaiting_decision` with that checkpoint attached. Retried hours later,
        after the operator has edited compose files, it would describe a host that no longer exists: a rollback would overwrite
        the operator's edits and verification would compare against a stale scan. (A failure after the session row is inserted,
        such as a launcher error, is not covered: the mission has had a session.)
        Not eligible (returns None) unless the mission is in `awaiting_decision` and has NEVER had a session: from then on the
        checkpoint is the only record of the host before the agent touched it, and must be kept. Eligible but impossible to remove
        raises CheckpointError and changes nothing. Returns the retired checkpoint id."""
        self._require_enabled()
        mission = self.missions.get_mission(mission_id)
        old = mission.checkpoint_id
        if not old or mission.status != "awaiting_decision":
            return None
        now = self._now()
        with self.missions.store._write() as conn:           # one write lock from the checks to the update: nothing can change between them
            if conn.execute("SELECT 1 FROM mission_sessions WHERE mission_id=?", (mission_id,)).fetchone():
                return None
            row = conn.execute("SELECT status, checkpoint_id FROM missions WHERE id=?", (mission_id,)).fetchone()
            if row is None or row["status"] != "awaiting_decision" or row["checkpoint_id"] != old:
                return None
            # The files go first. If they cannot be moved aside nothing has changed: the mission keeps its checkpoint (stale but
            # safe) and the next start tries again. If they are moved but not fully deleted, the leftover is `.purging-<id>` and
            # the startup scan finishes it. Only then is the reference cleared, in the same transaction.
            try:
                self.store.remove(old)
            except OSError as exc:
                # Eligible but not removable: raised, because quietly launching under a stale checkpoint is the exact failure
                # this method exists to prevent. The transaction is abandoned, so nothing has changed and the caller can wait.
                log.warning("could not remove checkpoint %s for mission %s", old, mission_id, exc_info=True)
                raise CheckpointError(f"the unused checkpoint {old} could not be removed ({type(exc).__name__})") from None
            conn.execute("UPDATE missions SET checkpoint_id=NULL, updated_at=? WHERE id=? AND checkpoint_id=?", (now, mission_id, old))
            insert_event(conn, mission_id, "note", "core", {"event": "checkpoint.retired", "checkpoint": old,
                                                             "why": "no session ever ran under it; a fresh one is taken at the next start"}, now)
        return old

    def _created_stacks(self, scope: CheckpointScope) -> list[dict[str, str]]:
        """5.4.2: each new stack as the checkpoint records it, after checking again (the run is starting) that its folder is absent or
        an empty folder: a stack set up since the confirm refuses the run. Raises ScopeRefused."""
        if not scope.new_stacks:
            return []
        from ..grants import new_stack_problems
        problems = new_stack_problems(scope.new_stacks, self.stacks_root)
        if problems:
            raise ScopeRefused("; ".join(problems)[:300])
        out = []
        for name in scope.new_stacks:
            path = os.path.join(self.stacks_root, name)
            before = _folder_identity(path)                       # an empty folder the operator made beforehand stays theirs
            out.append({"stack": name, "path": path, "project": default_project_name(name),
                        **({"pre_existing": before} if before is not None else {})})
        return out

    def _take_baseline(self) -> tuple[str | None, str | None, int]:
        if self.baseline_provider is None:
            return None, None, 0
        from ..verify.baseline import baseline_document
        try:
            findings = list(self.baseline_provider())
            text, sha = baseline_document(findings)
        except Exception as exc:                        # noqa: BLE001 - no baseline, no checkpoint
            raise CheckpointError(f"the baseline scan failed ({type(exc).__name__}); no checkpoint was taken") from None
        return text, sha, len(findings)

    def validate_scope(self, scope: CheckpointScope) -> list[_Planned]:
        return self._validate(scope)[0]

    def _validate(self, scope: CheckpointScope) -> tuple[list[_Planned], list[dict[str, str]]]:
        """What the checkpoint will capture, and what it cannot cover. Nothing is written.

        Inside the stacks root (the stacks' compose files and the `env_file:` / `include:` files they name, as written): each must be
        a regular file Core can read, inside the root after realpath, under the size limit, or the scope is REFUSED. A path written
        inside the root that a symlink leads out of is refused, as it always was.

        Outside the stacks root (rc14.5: the plan's own `files`; rc14.6.1, live M-33: a compose reference written outside the root,
        such as `env_file: /home/casaroot/apps/services/homelink/.env`): captured where it is when Core can read it and write its
        directory, so Undo can put it back. One it cannot cover is NOT a refusal: it is returned in the second list with why, and
        the result says it is not covered. Trust mode: the operator approved the run; a file Undo cannot reach is a fact they are
        told, not a reason to stop. A reference's `..` is resolved lexically first, so `../shared.env` is judged by where it is."""
        planned: list[_Planned] = []
        not_covered: list[dict[str, str]] = []
        seen: set[str] = set()
        skipped: set[str] = set()
        by_real: dict[str, _Planned] = {}

        def uncover(path: str, real: str, why: str) -> None:
            if real not in skipped and real not in seen:
                skipped.add(real)
                not_covered.append({"path": path, "why": why[:200], "real": real})

        def add(path: str, stack: str | None, kind: str, required: bool = True, depth: int = 0,
                child_base: str | None = None, host: bool = False) -> None:
            root = HOST_ROOT if host else self.stacks_root
            try:
                real, symlink = safefs.resolve_in_root(root, path)
            except safefs.UnsafePath as exc:
                if not host:
                    raise ScopeRefused(str(exc)) from None
                uncover(path, path, f"cannot be snapshotted: {_safe_reason(exc)}")
                return
            if real in seen:
                first = by_real[real]
                if path != first.path and path not in first.aliases:
                    first.aliases.append(path)          # restore must check this name still leads here too
                if stack and stack != first.stack and stack not in first.also_stacks:
                    first.also_stacks.append(stack)     # a file several stacks name: a restore resolves each of them
                return
            if real in skipped:
                return
            if host:
                why = self._host_file_problem(real, kind, required)
                if why is not None:
                    if why:
                        uncover(path, real, why)
                    return
            try:
                try:
                    fd, meta = safefs.open_regular(root, real, max_bytes=self.settings.max_file_bytes)
                except safefs.UnsafePath:
                    if not required and (_absent(real) if host else safefs.is_absent(root, real)):
                        return
                    raise
                try:
                    data = safefs.read_all(fd, self.settings.max_file_bytes) if kind in _PARSED else b""
                finally:
                    os.close(fd)
            except safefs.UnsafePath as exc:
                if not host:
                    raise ScopeRefused(str(exc)) from None
                uncover(path, real, f"cannot be snapshotted: {_safe_reason(exc)}")
                return
            if host and not os.access(os.path.dirname(real), os.W_OK | os.X_OK):
                uncover(path, real, "its directory is not writable by Planet Express, so Undo could not put it back")
                return
            seen.add(real)
            item = _Planned(path, real, symlink, stack, kind, meta, child_base or os.path.dirname(real), root=HOST_ROOT if host else "")
            planned.append(item)
            by_real[real] = item
            if kind in _PARSED:
                if depth >= MAX_INCLUDE_DEPTH:
                    raise ScopeRefused(f"{real}: includes are nested more than {MAX_INCLUDE_DEPTH} deep")
                for ref, ref_kind, ref_required, ref_base in _references(data, item.base):
                    ref = _lexical(ref)
                    add(ref, stack, ref_kind, ref_required, depth + 1, ref_base, host=_written_outside(self.stacks_root, ref))

        stacks = set(scope.stacks) | {s.split("/", 1)[0] for s in scope.services}
        for stack in sorted(stacks):
            try:
                found = self.provider.discover_compose(stack)
            except ProviderError as exc:
                raise ScopeRefused(str(exc)) from None
            if not any(c.kind == "compose" for c in found):
                raise ScopeRefused(f"{stack}: no compose file found")
            for compose in found:
                add(compose.path, stack, compose.kind)
        for path in scope.files:
            add(path, None, "file")
        for path in dict.fromkeys(scope.plan_files):
            add(path, None, PLAN_FILE, host=True)
        return planned, not_covered

    def _host_file_problem(self, real: str, kind: str, required: bool) -> str | None:
        """Before reading a file outside the stacks root: why it cannot be covered, "" when it is optional and absent (skip it
        quietly), or None when it may be read. Absent means the name does not exist; a directory Core cannot search is NOT absent."""
        if is_pe_path(real, (*self.pe_paths, str(self.store.root))):
            return NOT_COVERED_PE
        if _absent(real):
            if kind == PLAN_FILE:
                return NOT_COVERED_ABSENT
            return "does not exist" if required else ""
        return None

    def _capture(self, checkpoint_id: str, mission_id: str, scope: CheckpointScope, planned: list[_Planned],
                 not_covered: list[dict[str, str]] | None = None) -> dict[str, Any]:
        not_covered = not_covered if not_covered is not None else []
        files, compose_docs, parsed = [], {}, []
        captured = 0
        store_base = self.store.total_bytes() if self.store.root.exists() else 0
        for index, item in enumerate(planned):
            try:
                data, meta, acl = self._read_planned(item)
            except ScopeRefused as exc:
                if item.root != HOST_ROOT:
                    raise
                # A file captured outside the stacks root (a plan file, an outside compose reference) that vanished or changed since it
                # was planned is not covered; the run is not refused over it (rc14.5, rc14.6.1).
                not_covered.append({"path": item.path, "why": f"cannot be snapshotted: {str(exc)[:160]}", "real": item.real})
                continue
            # What was actually read is what counts against the limits, not what fstat promised.
            captured += len(data)
            if len(data) > self.settings.max_file_bytes:
                raise ScopeRefused(f"{item.real}: {len(data)} bytes exceeds the {self.settings.max_file_bytes} byte limit")
            if captured > self.settings.max_total_bytes:
                raise DiskGuardError(f"captured {captured} bytes; the per-checkpoint limit is "
                                     f"{self.settings.max_total_bytes}")
            if store_base + captured > self.settings.max_store_bytes:
                raise DiskGuardError(f"the checkpoint store would exceed {self.settings.max_store_bytes} bytes")
            self.store.write_payload(checkpoint_id, index, data)
            files.append({"idx": index, "path": item.real, "given_path": item.path, "symlink": item.symlink,
                          "aliases": list(item.aliases),
                          "stack": item.stack, "kind": item.kind, "sha256": safefs.sha256_bytes(data),
                          "mode": meta.mode, "uid": meta.uid, "gid": meta.gid, "size": len(data), "acl": acl,
                          **({"root": item.root} if item.root else {}),
                          **({"also_stacks": list(item.also_stacks)} if item.also_stacks else {})})
            if item.kind in _PARSED:
                compose_docs.setdefault(item.stack, []).append(data)
                parsed.append((item, data))
        self._check_references(planned, parsed, {i["real"] for i in not_covered if i.get("real")})
        return self._finish_manifest(checkpoint_id, mission_id, scope, files, compose_docs, not_covered)

    def _read_planned(self, item: _Planned) -> tuple[bytes, safefs.FileMeta, str | None]:
        """The bytes, metadata and ACL of one planned file, read once and checked for a torn read. Raises ScopeRefused."""
        root = item.root or self.stacks_root
        try:
            fd, meta = safefs.open_regular(root, item.real, max_bytes=self.settings.max_file_bytes)
        except safefs.UnsafePath as exc:
            raise ScopeRefused(str(exc)) from None
        try:
            if (meta.dev, meta.ino) != (item.meta.dev, item.meta.ino):
                raise ScopeRefused(f"{item.real}: is not the file that was validated")
            acl = safefs.read_acl(fd)
            try:
                data = safefs.read_all(fd, self.settings.max_file_bytes)
            except safefs.UnsafePath as exc:
                raise ScopeRefused(str(exc)) from None
            self.hooks.after_file_read(item.real)
            # A torn read: size or mtime moved under us, we read a different length than the file had, or a
            # second pass over the same fd hashes differently from the bytes we kept.
            after = os.fstat(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            again = safefs.sha256_bytes(safefs.read_all(fd, self.settings.max_file_bytes + 1))
            if ((after.st_size, after.st_mtime_ns) != (meta.size, meta.mtime_ns) or len(data) != meta.size
                    or again != safefs.sha256_bytes(data)):
                raise ScopeRefused(f"{item.real}: changed while it was captured")
        except safefs.UnsafePath as exc:
            raise ScopeRefused(str(exc)) from None
        finally:
            os.close(fd)
        return data, meta, acl

    def _finish_manifest(self, checkpoint_id: str, mission_id: str, scope: CheckpointScope, files: list[dict[str, Any]],
                         compose_docs: dict[str | None, list[bytes]], not_covered: list[dict[str, str]]) -> dict[str, Any]:
        services, unavailable = set(scope.services), []
        for stack in scope.stacks:
            names = _compose_services(compose_docs.get(stack, []))
            if names is None:
                unavailable.append(stack)           # invalid YAML: files are still captured, facts are not
            else:
                services |= {f"{stack}/{name}" for name in names}
        try:
            facts = {
                "services": {s: (f.to_dict() if (f := self.provider.inspect(s)) else None) for s in sorted(services)},
                "ports": self.provider.listening_ports(),
                "mounts": self.provider.mount_table(),
                "units": self.provider.unit_hashes(scope.units) if scope.units else {},
                # Stacks whose project Compose could not resolve: their services' None facts mean "unknown", not "no container".
                "unresolved": sorted(st for st in {s.split("/", 1)[0] for s in services}
                                     if self.provider.project_name(st) is None),
            }
        except ProviderError as exc:
            raise ScopeRefused(str(exc)) from None
        return {"v": MANIFEST_V, "id": checkpoint_id, "mission_id": mission_id, "created_at": self._now(),
                "stacks_root": self.stacks_root, "files": files, "facts": facts,
                "facts_unavailable": sorted(unavailable),
                **({"not_covered": [{"path": i["path"], "why": i["why"]} for i in not_covered[:64]]} if not_covered else {}),
                "scope": {"stacks": list(scope.stacks), "services": list(scope.services),
                          "units": list(scope.units), **({"files": list(scope.plan_files)} if scope.plan_files else {}),
                          **({"new_stacks": list(scope.new_stacks)} if scope.new_stacks else {})}}

    def _check_references(self, planned: list[_Planned], parsed: list[tuple[_Planned, bytes]],
                          left_out: set[str] = frozenset()) -> None:          # type: ignore[assignment]
        """Expand the references again from the bytes that were actually captured. If the set differs from the
        validated one, a compose file changed in between and what was captured is not what was validated. References are judged
        exactly as `_validate` judged them (lexical `..`, inside or outside the root as written); one deliberately left out as not
        covered (`left_out`) is not expected."""
        validated = {p.real for p in planned}
        expected = {p.real for p in planned if p.kind in ("include", "env_file")} - left_out
        found: set[str] = set()
        for item, data in parsed:
            for ref, _kind, required, _base in _references(data, item.base):
                ref = _lexical(ref)
                outside = _written_outside(self.stacks_root, ref)
                try:
                    real, _ = safefs.resolve_in_root(HOST_ROOT if outside else self.stacks_root, ref)
                except safefs.UnsafePath:
                    if outside and ref in left_out:
                        continue
                    raise ScopeChanged(f"{item.real}: a reference changed during capture") from None
                if real in left_out or (not required and _absent(real)):
                    continue
                found.add(real)
        if found - validated or expected - found:
            raise ScopeChanged("a compose file changed between validation and capture")

    # ── post-change manifest ────────────────────────────────────────────────
    def _manifest(self, checkpoint_id: str) -> dict[str, Any]:
        try:
            if not self.store.is_committed(checkpoint_id):
                raise CheckpointNotFound(f"{checkpoint_id}: no committed checkpoint")
            manifest = self.store.read_manifest(checkpoint_id)
        except StoreError:
            raise CheckpointNotFound(f"{checkpoint_id}: no committed checkpoint") from None
        except (OSError, ValueError):
            raise CheckpointCorrupt(f"{checkpoint_id}: manifest unreadable") from None
        if manifest.get("v") != MANIFEST_V or manifest.get("id") != checkpoint_id:
            raise CheckpointCorrupt(f"{checkpoint_id}: manifest does not match")
        return manifest

    def _verified_payload(self, checkpoint_id: str, entry: dict[str, Any]) -> bytes:
        try:
            data = self.store.read_payload(checkpoint_id, entry["idx"])
        except OSError:
            raise CheckpointCorrupt(f"{checkpoint_id}: payload {entry['idx']} missing") from None
        if safefs.sha256_bytes(data) != entry["sha256"]:
            raise CheckpointCorrupt(f"{checkpoint_id}: payload {entry['idx']} does not match its manifest hash")
        return data

    def _current(self, entry: dict[str, Any]) -> tuple[str | None, bytes | None, str | None, safefs.FileMeta | None]:
        """(sha256, bytes, problem, meta). problem is set when the file is present but cannot be read safely.

        A file that was captured THROUGH an in-root symlink is recorded by its resolved target, so reading the target alone cannot
        tell that the link has since been retargeted: the live `.env` or include would then read different bytes while the target
        still matches, and a restore would report success. The link's own path is therefore resolved again here, and a link that
        no longer leads to the captured target is a problem (a restore refuses, even with drift acknowledged; the operator repairs
        the link by hand)."""
        root = self._root_of(entry)
        names = ([entry["given_path"]] if entry.get("symlink") and entry.get("given_path") else [])
        names += [a for a in entry.get("aliases") or [] if a not in names]      # every name captured for this file
        for given in names:
            try:
                # Each name is judged by where it is WRITTEN (rc14.6.1): an outside alias of an in-root file resolves against `/`.
                real, _through_link = safefs.resolve_in_root(HOST_ROOT if _written_outside(self.stacks_root, given) else root, given)
            except safefs.UnsafePath as exc:
                return None, None, f"{given}: the symlink can no longer be followed safely ({exc})", None
            if real != entry["path"]:
                return None, None, (f"{given}: the symlink now leads to {real}, not to {entry['path']} where it led when the "
                                    "checkpoint was taken"), None
        try:
            sha, data, meta = safefs.file_state(root, entry["path"],
                                                max_bytes=self.settings.max_file_bytes)
            return sha, data, None, meta
        except safefs.UnsafePath as exc:
            return None, None, str(exc), None

    def _root_of(self, entry: dict[str, Any]) -> str:
        """The root a captured file's safe-fs calls are made against: the stacks root, or `/` for a plan file (rc14.5). Only the two
        values PE itself writes are honoured: anything else in a manifest is treated as the stacks root."""
        return HOST_ROOT if entry.get("root") == HOST_ROOT and entry.get("kind") in _HOST_ROOT_KINDS else self.stacks_root

    def not_covered(self, checkpoint_id: str) -> list[dict[str, str]]:
        """The files this checkpoint could not cover (plan files and compose references outside the stacks root), as recorded when
        it was taken."""
        self._require_enabled()
        items = self._manifest(checkpoint_id).get("not_covered") or []
        return [i for i in items if isinstance(i, dict)]

    def covered_paths(self, checkpoint_id: str) -> set[str]:
        """Every path the checkpoint covers, by every name it was captured under (real path, given path, aliases)."""
        self._require_enabled()
        out: set[str] = set()
        for entry in self._manifest(checkpoint_id).get("files", []):
            out.add(entry["path"])
            if entry.get("given_path"):
                out.add(entry["given_path"])
            out.update(a for a in entry.get("aliases") or [] if isinstance(a, str))
        return out

    def manifest(self, checkpoint_id: str) -> dict[str, Any]:
        """The committed, immutable manifest (read-only: recovery and cancel compare the host against it)."""
        self._require_enabled()
        return self._manifest(checkpoint_id)

    def baseline(self, checkpoint_id: str) -> list[Any] | None:
        """The scan baseline taken with this checkpoint, or None when it has none. Its hash must match the manifest's:
        a baseline that was altered after the commit raises CheckpointCorrupt rather than being believed."""
        self._require_enabled()
        manifest = self._manifest(checkpoint_id)
        recorded = manifest.get("baseline")
        if not recorded:
            return None
        try:
            data = self.store.read_baseline(checkpoint_id)
        except (OSError, StoreError):
            data = None
        if data is None or safefs.sha256_bytes(data) != recorded.get("sha256"):
            raise CheckpointCorrupt(f"{checkpoint_id}: the scan baseline is missing or does not match its manifest hash")
        from ..verify.baseline import load_baseline
        try:
            return load_baseline(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise CheckpointCorrupt(f"{checkpoint_id}: the scan baseline is unreadable") from None

    def capture_post(self, checkpoint_id: str) -> None:
        """Take the post-change manifest. The caller does this only once the session is provably dead.

        rc14.3: it records each checkpointed service as the run left it too (`service_signature`: the comparable facts and the run
        state), so a later rollback can tell what THIS run changed from what someone changed after it. A service that cannot be read
        now is recorded as unknown, and a restore then treats it as the run's (compared with the checkpoint, as before)."""
        self._require_enabled()
        manifest = self._manifest(checkpoint_id)
        files, changed = {}, []
        for entry in manifest["files"]:
            sha, _data, problem, _meta = self._current(entry)
            files[entry["path"]] = {"sha256": sha, "problem": problem is not None}
            if sha != entry["sha256"]:
                changed.append(entry["path"])
        services: dict[str, dict[str, Any]] = {}
        services_changed = []
        for name, before in (manifest.get("facts", {}).get("services") or {}).items():
            try:
                services[name] = {"sig": service_signature(self.provider.inspect(name))}
            except Exception:                       # noqa: BLE001 - an unreadable service must not cost the file snapshot
                services[name] = {"unknown": True}
                services_changed.append(name)
                continue
            if not same_service(service_signature(before), services[name]["sig"]):
                services_changed.append(name)
        created = {c["stack"]: self._created_state(c) for c in manifest.get("created") or []}
        try:
            earlier = self.store.read_post(checkpoint_id)
        except (OSError, ValueError, StoreError):
            earlier = None
        if created and isinstance(earlier, dict) and isinstance(earlier.get("created"), dict):
            # 5.4.2: what the run created is fixed when its session ended. A later re-capture (a non-undo rollback) must not
            # adopt a folder someone put there since as the run's own, or Undo would take the operator's stack away.
            created = {name: earlier["created"].get(name) for name in created}
        self.store.write_post(checkpoint_id, {"v": MANIFEST_V, "post_at": self._now(), "files": files, "services": services,
                                              **({"created": created} if created else {})})
        self._event(manifest["mission_id"], "checkpoint.post_captured", "core",
                    {"checkpoint": checkpoint_id, "files": len(files), "changed": changed,
                     # 5.4.2: a new stack the run set up is a change, whatever the files say (`Supervisor._nothing_changed`)
                     **({"created": made} if (made := sorted(c["stack"] for c in manifest.get("created") or []
                                                            if _created_by_run(created.get(c["stack"]), c.get("pre_existing"))
                                                            or (created.get(c["stack"]) and _has_entries(c["path"])))) else {}),
                     "services_changed": sorted(services_changed),
                     "hashes": {p: v["sha256"] for p, v in files.items()}})

    def post(self, checkpoint_id: str) -> dict[str, Any] | None:
        """The post-change manifest as stored, or None when there is none or it cannot be read."""
        self._require_enabled()
        try:
            post = self.store.read_post(checkpoint_id)
        except (OSError, ValueError, StoreError):
            return None
        return post if isinstance(post, dict) else None

    # ── restore ─────────────────────────────────────────────────────────────
    def restore(self, checkpoint_id: str, *, ack_drift: bool = False, actor: str = "core") -> RestoreReport:
        """Restore every captured file that differs (compare-and-swap), then act only on the services that differ from the
        checkpoint (`_converge_and_compare`).

        rc14.3: a rollback reverses only what THIS run changed. The run's changes are the difference between the checkpoint and the
        post-change manifest taken when the run ended (`untouched_by_run`). A file or service the run did not change but someone changed
        since (another mission, the operator) is left exactly as it is and reported in `left_alone`: never written, never recreated,
        never counted against the outcome. One the run changed and someone changed again since is drift: refused until acknowledged.

        Never raises for a failure after the restore started: it reports `refused` or `failed`, says which files
        were already written (`partial`), records the event and moves the mission to needs_operator."""
        self._require_enabled()
        # The actor string is NOT authentication. The authenticated operator identity is derived by the RPC layer
        # (slice 7) from the dashboard or Telegram session and passed here; it is never taken from request
        # params. This check only stops internal callers from acknowledging drift as `core`.
        if ack_drift and not actor.startswith("operator:"):
            raise ValueError("acknowledging drift is an operator decision: pass actor='operator:<name>'")
        manifest = self._manifest(checkpoint_id)
        mission_id = manifest["mission_id"]
        try:
            mission = self.missions.get_mission(mission_id)
        except MissionNotFound:
            raise CheckpointNotFound(f"{checkpoint_id}: its mission no longer exists") from None
        if mission.checkpoint_id != checkpoint_id:
            raise CheckpointNotFound(f"{checkpoint_id}: not the checkpoint of {mission_id}")
        payloads = {e["idx"]: self._verified_payload(checkpoint_id, e) for e in manifest["files"]}
        post = self.store.read_post(checkpoint_id)
        self._event(mission_id, "checkpoint.restore_started", actor,
                    {"checkpoint": checkpoint_id, "ack_drift": ack_drift, "post_manifest": post is not None})
        report = RestoreReport(status="done")
        if post is None:
            # Without a post-change manifest there is nothing to tell the session's changes from someone else's.
            # The caller captures it once the session is provably dead, then asks again.
            report.status, report.reason = "refused", "needs_post_capture"
            self._event(mission_id, "checkpoint.restore_refused", actor,
                        {"checkpoint": checkpoint_id, "reason": report.reason})
            return report
        untouched_files, untouched_services = untouched_by_run(manifest, post)
        try:
            self._service_drift(manifest, post, untouched_services, report)
            self._created_drift(manifest, post, report)
            self._restore_files(checkpoint_id, manifest, payloads, post, ack_drift, actor, report, untouched_files)
        except Exception as exc:                    # noqa: BLE001 - nothing may escape a half-done restore
            report.status = "failed"
            report.reason = _safe_reason(exc)
            self._stop(mission_id, checkpoint_id, actor, report)
            return report
        if report.status == "refused":
            self._stop(mission_id, checkpoint_id, actor, report)
            return report
        try:
            self._converge_and_compare(manifest, report, untouched_services)
        except Exception as exc:                    # noqa: BLE001
            report.status = "failed"
            report.reason = f"bringing the services back or comparing them failed: {_safe_reason(exc)}"
            self._stop(mission_id, checkpoint_id, actor, report)
            return report
        try:
            self._undo_created(checkpoint_id, manifest, post, report)
        except Exception as exc:                    # noqa: BLE001
            report.status = "failed"
            report.reason = f"taking down a stack this run created failed: {_safe_reason(exc)}"
            self._stop(mission_id, checkpoint_id, actor, report)
            return report
        self._event(mission_id, "checkpoint.restore_done", actor,
                    {"checkpoint": checkpoint_id, "written": report.written, "unchanged": report.unchanged,
                     "drift_saved": report.drift_saved, "actions": report.actions,
                     "unrestored": [_unrestored_event(u) for u in report.unrestored],
                     "meta_skipped": report.meta_skipped, "observational": report.observational,
                     "left_alone": report.left_alone,
                     **({"removed_stacks": report.removed_stacks} if report.removed_stacks else {})})
        return report

    def _created_state(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """A created stack's folder as it is now: its identity and the hash of each compose file in it (`discover_compose`), or None
        when there is no folder. Taken into the end-of-run snapshot, and compared again before Undo touches anything."""
        ident = _folder_identity(str(item.get("path", "")))
        if ident is None:
            return None
        files: dict[str, str | None] = {}
        try:
            for found in self.provider.discover_compose(str(item.get("stack", ""))):
                try:
                    with open(found.path, "rb") as handle:
                        files[os.path.basename(found.path)] = safefs.sha256_bytes(handle.read(self.settings.max_file_bytes + 1))
                except OSError:
                    files[os.path.basename(found.path)] = None
        except ProviderError:
            pass
        return {"id": ident, "files": files}

    def _created_drift(self, manifest: dict[str, Any], post: dict[str, Any], report: RestoreReport) -> None:
        """5.4.2: a new stack's compose files changed since the run ended (another mission, the operator) is drift, like any file:
        Undo refuses before touching anything unless the operator acknowledges it."""
        recorded = post.get("created") if isinstance(post.get("created"), dict) else {}
        for item in manifest.get("created") or []:
            then = recorded.get(str(item.get("stack", "")))
            if not _created_by_run(then) or not isinstance(then, dict):
                continue
            now = self._created_state(item)
            if now is not None and now["id"] == then.get("id") and now["files"] != then.get("files"):
                report.drifted.append({"path": str(item.get("path")), "expected": "as this run left it", "current": "changed since"})

    def _undo_created(self, checkpoint_id: str, manifest: dict[str, Any], post: dict[str, Any], report: RestoreReport) -> None:
        """5.4.2: take away each stack this run created. Only a folder that is still the one the run left (same device and inode as
        the end-of-run snapshot) is touched: `compose -p <recorded project> down --remove-orphans` (never `-v`), then its content is
        MOVED, never deleted, aside inside the stacks root (`<stacks root>/.pe-undone/<checkpoint>-<name>`, same filesystem, and a rename
        in place needs no write permission on the folder itself). A folder the operator made empty beforehand stays where it is and only
        what is in it moves. A folder moved, replaced or removed since is left alone and said; one the run never created needs nothing.
        A failed `down` leaves everything where it is."""
        recorded = post.get("created") if isinstance(post.get("created"), dict) else {}
        for item in manifest.get("created") or []:
            name, path = str(item.get("stack", "")), str(item.get("path", ""))
            if not name or os.path.dirname(path) != self.stacks_root or os.path.basename(path) != name:
                report.left_alone.append({"path": path or name, "note": "not a stack folder PE recorded; left as it is"})
                continue
            then = recorded.get(name)
            now = self._created_state(item)
            pre = item.get("pre_existing")
            then_id = then.get("id") if isinstance(then, dict) else None
            if then_id is None and now is None:
                continue                                         # the run never created it: nothing to take away
            if then_id is None or now is None or now["id"] != then_id:
                report.left_alone.append({"path": path, "note": "the new stack's folder is not the one this run left; left as it is"})
                continue
            if pre is not None and now["id"] == pre and not _has_entries(path):
                continue                                         # the operator's empty folder, still empty: nothing to undo
            down = getattr(self.provider, "down_project", None)
            if down is None:
                report.unrestored.append({"service": f"stack:{name}", "fields": [], "reason": "this host cannot take a stack down"})
                continue
            result = down(name, str(item.get("project") or default_project_name(name)))
            if not result.ok:
                report.unrestored.append({"service": f"stack:{name}", "fields": [],
                                          "reason": f"compose down did not run, so its folder was left in place: {result.error}"[:300]})
                continue
            report.actions.setdefault("down", []).append(name)
            kept = os.path.join(self.stacks_root, UNDONE_STACKS, f"{checkpoint_id}-{name}")
            try:
                os.makedirs(os.path.dirname(kept), mode=0o700, exist_ok=True)
                if os.path.lexists(kept):
                    raise FileExistsError(kept)
                if _folder_identity(path) != then_id:
                    raise ScopeChanged("the folder changed while its stack was taken down")
                if pre is not None and now["id"] == pre:
                    os.mkdir(kept, 0o700)                        # the folder stays the operator's; what the run put in it moves
                    for entry in sorted(os.listdir(path)):
                        os.rename(os.path.join(path, entry), os.path.join(kept, entry))
                else:
                    os.rename(path, kept)                        # a rename in the same root: data is never copied or deleted
            except ScopeChanged as exc:
                report.left_alone.append({"path": path, "note": str(exc)})
                continue
            except OSError as exc:
                report.unrestored.append({"service": f"stack:{name}", "fields": [],
                                          "reason": f"its containers are down, but its folder was not moved aside: {_safe_reason(exc)}"[:300]})
                continue
            report.removed_stacks.append({"stack": name, "kept_at": kept})

    def _stop(self, mission_id: str, checkpoint_id: str, actor: str, report: RestoreReport) -> None:
        """Record a restore that did not finish, and hand the mission to the operator."""
        try:
            self._event(mission_id, "checkpoint.restore_refused", actor,
                        {"checkpoint": checkpoint_id, "status": report.status, "reason": report.reason,
                         "partial": report.partial, "written": report.written, "drifted": report.drifted,
                         "left_alone": report.left_alone,
                         **({"removed_stacks": report.removed_stacks} if report.removed_stacks else {})})
        except Exception:                           # noqa: BLE001
            log.warning("checkpoint %s: could not record the restore outcome", checkpoint_id)
        try:
            from planet_express.missions import holds
            transition(self.missions.store, mission_id, "needs_operator", "core",
                       # Refused before writing anything is a refusal; refused part-way (a file changed mid-write) left the host
                       # half restored, which is a restore that did not finish.
                       why=holds.RESTORE_REFUSED if report.status == "refused" and not report.partial and not report.written
                       else holds.RESTORE_FAILED)
        except IllegalTransition:
            pass                                    # already there, or terminal: the report still says why

    def _service_drift(self, manifest: dict[str, Any], post: dict[str, Any], untouched: dict[str, Any],
                       report: RestoreReport) -> None:
        """A service THIS run changed (its post signature differs from the checkpoint's) whose configuration has changed again since
        the run ended is drift, like a file: putting it back would overwrite someone else's change. Recorded before anything is
        written, so the restore refuses unless the operator acknowledges it. Only the configuration is compared here (a container that
        stopped on its own since is not someone's change); a service that cannot be read now is left to the comparison after."""
        recorded = post.get("services") if isinstance(post.get("services"), dict) else {}
        for name, before in (manifest.get("facts", {}).get("services") or {}).items():
            rec = recorded.get(name)
            if name in untouched or not isinstance(rec, dict) or rec.get("unknown") or "sig" not in rec:
                continue
            try:
                now = service_signature(self.provider.inspect(name))
            except ProviderError:
                continue
            then, left = service_signature(before), rec["sig"]
            if _facts_of(now) != _facts_of(left) and _facts_of(now) != _facts_of(then):
                report.drifted.append({"service": name, "expected": "as this run left it", "current": "changed since"})

    def _restore_files(self, checkpoint_id: str, manifest: dict[str, Any], payloads: dict[int, bytes],
                       post: dict[str, Any], ack_drift: bool, actor: str, report: RestoreReport,
                       untouched: set[str] = frozenset()) -> None:          # type: ignore[assignment]
        pending: list[tuple[dict[str, Any], bytes | None, str | None]] = []
        for entry in manifest["files"]:
            current, data, problem, meta = self._current(entry)
            if problem is not None:
                report.drifted.append({"path": entry["path"], "expected": None, "current": None, "reason": problem})
                continue
            recorded = post["files"].get(entry["path"]) or {}
            expected = "<unreadable>" if recorded.get("problem") else recorded.get("sha256", entry["sha256"])
            if current == entry["sha256"] and _metadata_matches(entry, meta):
                report.unchanged.append(entry["path"])
                continue
            if entry["path"] in untouched and current != entry["sha256"]:
                # The run left these bytes as the checkpoint had them; someone changed them after it ended. Not this run's to undo.
                report.left_alone.append({"path": entry["path"], "note": LEFT_ALONE_NOTE})
                continue
            if current != expected and current != entry["sha256"]:
                report.drifted.append({"path": entry["path"], "expected": expected, "current": current})
            pending.append((entry, data, current))

        uncomparable = [d for d in report.drifted if d.get("reason")]
        if report.drifted and (not ack_drift or uncomparable):
            report.status = "refused"
            report.reason = ("a file cannot be compared or its drifted bytes cannot be kept" if uncomparable
                             else "files changed since the post-change manifest" if all(d.get("path") for d in report.drifted)
                             else "files or services this run changed were changed again since it ended")
            return

        # Each stack about to get files back is resolved by Compose FIRST, as the session left it, so the comparison after the
        # write can tell which services' effective configuration the restore changes (a comment-only `.env` edit changes none).
        for stack in sorted({st for e, _d, _s in pending for st in _stacks_of(e)}):
            report.configs_before[stack] = self._service_configs(stack)
        drift_paths = {d["path"] for d in report.drifted if d.get("path")}
        for entry, data, _seen in pending:
            if entry["path"] in drift_paths and data is not None:
                report.drift_saved.append(
                    self.store.save_drift(checkpoint_id, entry["idx"], safefs.sha256_bytes(data), data))
        for entry, _data, seen in pending:
            try:
                skipped = safefs.write_atomic(self._root_of(entry), entry["path"], payloads[entry["idx"]],
                                              mode=entry["mode"], uid=entry["uid"], gid=entry["gid"],
                                              acl=entry.get("acl"), expect=(seen,),
                                              max_bytes=self.settings.max_file_bytes)
            except safefs.Drifted as exc:
                report.drifted.append({"path": entry["path"], "expected": seen, "current": exc.current})
                report.status, report.reason = "refused", "a file changed while it was being restored"
                return
            except safefs.UnsafePath as exc:
                report.status, report.reason = "refused", str(exc)
                return
            report.written.append(entry["path"])
            if skipped:
                report.meta_skipped.append({"path": entry["path"], "skipped": skipped})
            report.written_stacks.update(_stacks_of(entry))
            self.hooks.after_file_restored(len(report.written))

    def _service_configs(self, stack: str) -> StackConfig | None:
        try:
            return self.provider.service_configs(stack)
        except ProviderError:
            return None

    def _converge_and_compare(self, manifest: dict[str, Any], report: RestoreReport,
                              untouched: dict[str, Any] | None = None) -> None:
        """The best path back for services, not a literal undo. Each service the checkpoint recorded is compared NOW, after the
        files went back, on the comparable projection of its container facts, its run state and (for a stack whose files were
        written) whether its effective Compose configuration changed with the write. Only the services that differ get an action:

        - `up -d --no-deps` (Compose recreates only a container whose configuration changed): the container is missing, its facts
          differ, its effective configuration changed with the restore (or could not be resolved), or it is not running when it
          was running at the checkpoint;
        - `restart`: configuration and facts match and it is running, but unhealthy when it was healthy at the checkpoint.

        Everything else is left alone. A service with no container at the checkpoint is never named (naming a service behind a
        profile would start it). Then every service is compared against the checkpoint again, on the same projection.

        rc14.3: a service in `untouched` (the run left it as the checkpoint had it) is never acted on, whatever it looks like now: a
        difference is someone else's later change, reported in `left_alone`, never in `unrestored`."""
        untouched = untouched or {}
        raw_services = manifest["facts"]["services"]
        captured = {service: comparable_facts(before) for service, before in raw_services.items()}
        then_state = {service: (before or {}).get("state") for service, before in raw_services.items()}
        unresolved_at_capture = set(manifest["facts"].get("unresolved", []))
        configs_after = {stack: self._service_configs(stack) for stack in sorted(report.written_stacks)}
        to_up: list[str] = []
        to_restart: list[str] = []
        for service, before in captured.items():
            if before is None or service in untouched:
                continue                                    # no container then (naming it would start it), or not this run's change
            stack, name = service.split("/", 1)
            try:
                now = self.provider.inspect(service)
            except ProviderError:
                continue                                    # unreadable now: nothing is done blind; the comparison below reports it
            if now is None or comparable_facts(now) != before:
                to_up.append(service)
                continue
            if stack in report.written_stacks:
                pre, post = report.configs_before.get(stack), configs_after.get(stack)
                if pre is None or post is None or pre.services.get(name) != post.services.get(name):
                    to_up.append(service)                   # the write changed (or may have changed) what Compose would run
                    continue
            was, is_ = then_state[service] or {}, now.state or {}
            if was.get("status") == "running" and is_.get("status") != "running":
                to_up.append(service)
            elif was.get("health") == "healthy" and is_.get("health") == "unhealthy":
                to_restart.append(service)
        # `up` starts what it creates. A service that was deliberately stopped at the checkpoint is put back stopped (review, rc14.1).
        to_stop = [s for s in to_up if (then_state[s] or {}).get("status") in ("exited", "created", "paused", "dead")]
        for verb, services in (("up", to_up), ("restart", to_restart), ("stop", to_stop)):
            if not services:
                continue
            report.actions[verb] = list(services)
            result = getattr(self.provider, verb)(services)
            if not result.ok:
                done = set(result.recreated)
                report.unrestored.append({"service": ",".join(s for s in services if s not in done)[:400], "fields": [verb],
                                          "reason": result.error or f"compose {verb} failed and said nothing"})
        for stack in manifest.get("facts_unavailable", []):
            report.unrestored.append({"service": stack, "fields": ["unverifiable"],
                                      "reason": "the compose file was not valid YAML when captured"})
        resolved_now: dict[str, bool] = {}
        for service, then in untouched.items():
            try:
                now_sig = service_signature(self.provider.inspect(service))
            except ProviderError:
                continue                                    # not this run's: nothing was done to it, and its reading decides nothing
            if not same_service(then, now_sig):
                report.left_alone.append({"service": service, "note": LEFT_ALONE_NOTE})
        for service, before in captured.items():
            if service in untouched:
                continue
            stack = service.split("/", 1)[0]
            try:
                now = self.provider.inspect(service)
            except ProviderError as exc:
                report.unrestored.append({"service": service, "fields": ["inspect"], "reason": str(exc)})
                continue
            if before is None:
                if now is not None:
                    report.unrestored.append({"service": service, "fields": ["existence"],
                                              "reason": "a container exists that did not at the checkpoint; it was left as it is"})
                    continue
                # No container then and none now is a match, but only when "none" is known on both sides: Compose resolved the
                # project at capture (a manifest from before this was recorded says nothing either way) and resolves it now.
                if stack not in resolved_now:
                    resolved_now[stack] = self._service_configs(stack) is not None
                if stack in unresolved_at_capture or not resolved_now[stack]:
                    report.unrestored.append({"service": service, "fields": ["unverifiable"],
                                              "reason": "no container facts were captured and the project cannot be resolved"})
                continue
            if now is None:
                report.unrestored.append({"service": service, "fields": ["existence"],
                                          "reason": "the container is missing"})
                continue
            after = comparable_facts(now)
            if after != before:
                fields = [f for f in RESTORABLE_FIELDS if before.get(f) != after.get(f)]
                report.unrestored.append({"service": service, "fields": fields})
                continue
            was, is_ = then_state[service] or {}, now.state or {}
            if was.get("status") == "running" and is_.get("status") != "running":
                report.unrestored.append({"service": service, "fields": ["state"],
                                          "reason": f"{is_.get('status') or 'not running'}; it was running at the checkpoint"})
            elif was.get("status") in ("exited", "created", "paused", "dead") and is_.get("status") == "running":
                report.unrestored.append({"service": service, "fields": ["state"],
                                          "reason": f"running; it was {was.get('status')} at the checkpoint"})
        observed = {}
        try:
            for name, now in (("ports", self.provider.listening_ports()), ("mounts", self.provider.mount_table())):
                then = manifest["facts"].get(name, [])
                if now != then:
                    observed[name] = {"added": sorted(set(now) - set(then)), "removed": sorted(set(then) - set(now))}
            units = manifest["facts"].get("units", {})
            if units:
                now_units = self.provider.unit_hashes(list(units))
                if now_units != units:
                    observed["units"] = sorted(u for u in units if now_units.get(u) != units[u])
        except ProviderError:
            observed["error"] = "observation failed"
        report.observational = observed

    # ── purge and retention ─────────────────────────────────────────────────
    def has_post(self, checkpoint_id: str) -> bool:
        """A post-change manifest was taken for this checkpoint (when the session ended)."""
        self._require_enabled()
        try:
            return self.store.read_post(checkpoint_id) is not None
        except (OSError, ValueError, StoreError):
            return False

    def undo_problem(self, checkpoint_id: str, closed_at: int | None) -> str | None:
        """Why a FINISHED mission can no longer be rolled back to this checkpoint, in words, or None when it can (rc14.2: undoing a
        completed Repair). Past `retention_days` after the mission closed it is refused even if the directory is still there (the
        retention is the promise, and `purge_expired` may remove it at any moment); a removed, uncommitted or unreadable checkpoint is
        refused before anything is touched. Payloads are verified against their manifest hashes here, so a restore does not discover a
        damaged checkpoint only after it began."""
        self._require_enabled()
        days = self.settings.retention_days
        if closed_at is not None and closed_at <= self._now() - days * 86400:
            return f"its checkpoint is past the {days}-day retention, so PE no longer rolls back to it"
        try:
            manifest = self._manifest(checkpoint_id)
            for entry in manifest["files"]:
                self._verified_payload(checkpoint_id, entry)
        except CheckpointNotFound:
            return "its checkpoint is no longer kept (it was removed), so there is nothing to roll back to"
        except (CheckpointCorrupt, KeyError, TypeError):
            return "its checkpoint can no longer be read intact, so PE will not roll back to it"
        return None

    def purge(self, checkpoint_id: str) -> bool:
        """Remove the directory; the mission row keeps its reference. Refused while a mission that references the
        checkpoint is not terminal. Returns False when there was nothing to remove."""
        self._require_enabled()
        self.store.dir_for(checkpoint_id)
        for mission in self._referencing(checkpoint_id):
            if mission.status not in TERMINAL:
                raise CheckpointInUse(f"{mission.id} is {mission.status} and still references {checkpoint_id}")
        if not self.store.dir_for(checkpoint_id).exists():
            return False
        if not self.store.remove(checkpoint_id):
            log.warning("checkpoint %s: removal incomplete; it is unusable and will be retried at the next "
                        "startup scan", checkpoint_id)
            return False
        for mission in self._referencing(checkpoint_id):
            self._event(mission.id, "checkpoint.purged", "core", {"checkpoint": checkpoint_id})
        return True

    def purge_expired(self, limit: int | None = None) -> list[str]:
        """Purge every checkpoint whose mission closed at least `retention_days` ago, at most `limit` of them (the supervisor's tick
        calls it in bounded passes). One that cannot be purged now (a mission still using it, a directory that will not go) is
        skipped and logged, never the end of the pass."""
        self._require_enabled()
        cutoff = self._now() - self.settings.retention_days * 86400
        purged: list[str] = []
        for mission in self.missions.list_missions():
            if limit is not None and len(purged) >= limit:
                break
            if not (mission.checkpoint_id and mission.closed_at is not None and mission.closed_at <= cutoff):
                continue
            try:
                if self.store.dir_for(mission.checkpoint_id).exists() and self.purge(mission.checkpoint_id):
                    purged.append(mission.checkpoint_id)
            except (CheckpointError, OSError) as exc:
                log.warning("checkpoint %s: not purged this time: %s", mission.checkpoint_id, exc)
        return purged

    def _referencing(self, checkpoint_id: str) -> list[Mission]:
        return [m for m in self.missions.list_missions() if m.checkpoint_id == checkpoint_id]


_PARSED = ("compose", "override", "include")
MAX_INCLUDE_DEPTH = 5


LEFT_ALONE_NOTE = "changed since this run, left as it is"
UNDONE_STACKS = ".pe-undone"             # 5.4.2: under the stacks root: where Undo moves what a created stack held; never purged


def _created_by_run(state: Any, pre_existing: Any = None) -> bool:
    """A created stack's end-of-run state shows the run made something there: a folder that was not there before, or one the
    operator made beforehand that now holds files."""
    if not isinstance(state, dict) or state.get("id") is None:
        return False
    return pre_existing is None or state["id"] != pre_existing or bool(state.get("files"))


def _has_entries(path: str) -> bool:
    try:
        return bool(os.listdir(path))
    except OSError:
        return True


def _folder_identity(path: str) -> list[int] | None:
    """[device, inode] of a real folder (not a symlink) at `path`, or None when there is none."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return [st.st_dev, st.st_ino] if stat.S_ISDIR(st.st_mode) else None
_RUNNING = frozenset({"running", "restarting"})
_STOPPED = frozenset({"exited", "created", "dead"})


def _run_class(raw: dict[str, Any]) -> tuple[str | None, str | None]:
    """(running | stopped | paused, health), each None when it was not recorded (a manifest from before run state was)."""
    state = raw.get("state") if isinstance(raw.get("state"), dict) else {}
    status, health = state.get("status"), state.get("health")
    run = None if not status else "running" if status in _RUNNING else "stopped" if status in _STOPPED else str(status)
    return run, (str(health) if health else None)


def service_signature(raw: Any) -> dict[str, Any] | None:
    """A service as a rollback compares it to tell who changed it (rc14.3): the comparable facts and the run state, JSON-shaped so a
    signature read back from the post manifest compares equal to one taken now. None: no container."""
    if raw is None:
        return None
    if isinstance(raw, ContainerFacts):
        raw = raw.to_dict()
    run, health = _run_class(raw)
    return json.loads(json.dumps({"facts": comparable_facts(raw), "run": run, "health": health}, sort_keys=True, default=str))


def _facts_of(sig: dict[str, Any] | None) -> dict[str, Any] | None:
    return sig["facts"] if sig else None


def same_service(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Two signatures describe the same service. A run state or health missing on either side is not compared. Health is compared
    where both have one: erring towards "the run changed it" only means the service is compared with the checkpoint, as before."""
    if a is None or b is None:
        return a is None and b is None
    if a.get("facts") != b.get("facts"):
        return False
    return all(a.get(k) is None or b.get(k) is None or a.get(k) == b.get(k) for k in ("run", "health"))


def untouched_by_run(manifest: dict[str, Any], post: dict[str, Any] | None) -> tuple[set[str], dict[str, dict[str, Any] | None]]:
    """What the run did NOT change, from its checkpoint and its end-of-run post manifest (rc14.3): (files, services) where `files` is
    the paths whose bytes the post recorded as the checkpoint's, and `services` maps each service the post recorded exactly as the
    checkpoint did to that signature. Everything else is the run's (changed by it, or unknown: not recorded, unreadable, or a post
    from before services were recorded) and is compared with the checkpoint as before. No post: nothing is known to be untouched."""
    files: set[str] = set()
    services: dict[str, dict[str, Any] | None] = {}
    if not isinstance(post, dict):
        return files, services
    recorded_files = post.get("files") if isinstance(post.get("files"), dict) else {}
    for entry in manifest.get("files", []):
        rec = recorded_files.get(entry["path"])
        if isinstance(rec, dict) and not rec.get("problem") and rec.get("sha256") == entry["sha256"]:
            files.add(entry["path"])
    recorded_services = post.get("services") if isinstance(post.get("services"), dict) else {}
    unresolved = set(manifest.get("facts", {}).get("unresolved") or [])
    for name, before in (manifest.get("facts", {}).get("services") or {}).items():
        rec = recorded_services.get(name)
        if not isinstance(rec, dict) or rec.get("unknown") or "sig" not in rec:
            continue
        if before is None and name.split("/", 1)[0] in unresolved:
            continue                       # "no container" was not known at the checkpoint: it cannot show the run left it alone
        then = service_signature(before)
        if same_service(then, rec["sig"]):
            services[name] = then
    return files, services


def _metadata_matches(entry: dict[str, Any], meta: safefs.FileMeta | None) -> bool:
    """Same mode, and the same owner wherever Core could set one (only root can chown)."""
    if meta is None or meta.mode != entry["mode"]:
        return False
    return os.geteuid() != 0 or (meta.uid, meta.gid) == (entry["uid"], entry["gid"])


def _unrestored_event(item: dict[str, Any]) -> dict[str, Any]:
    """An unrestored service as an event records it: the reason travels with it (a failed `up` that said why, a timeout)."""
    out: dict[str, Any] = {"service": item["service"], "fields": item["fields"]}
    if item.get("reason"):
        out["reason"] = str(item["reason"])[:300]
    return out


def _compose_services(documents: Sequence[bytes]) -> list[str] | None:
    """Service names across the compose documents, or None when any of them is not valid YAML."""
    names: set[str] = set()
    for data in documents:
        try:
            doc = yaml.safe_load(data)
        except yaml.YAMLError:
            return None
        if isinstance(doc, dict) and isinstance(doc.get("services"), dict):
            names |= {str(k) for k in doc["services"]}
    return sorted(names)


def _references(data: bytes, base_dir: str) -> list[tuple[str, str, bool, str | None]]:
    """(path, kind, required, child_base) for every `env_file:` and `include:` entry in one compose document.
    `child_base` is where the included file's own relative references resolve: the include's `project_directory`
    when it sets one, else the included file's directory (None). An include's own `env_file` resolves against
    the including file's directory. Invalid YAML
    yields nothing (the caller records facts as unavailable). A path with interpolation cannot be resolved by
    Core and refuses the scope."""
    try:
        doc = yaml.safe_load(data)
    except yaml.YAMLError:
        return []
    if not isinstance(doc, dict):
        return []
    out: list[tuple[str, str, bool, str | None]] = []

    def take(value: Any, kind: str, inherited: bool = True, child_base: str | None = None) -> None:
        items = value if isinstance(value, list) else [value]
        for item in items:
            required = inherited
            if isinstance(item, dict):
                required = inherited and item.get("required", True) is not False
                item = item.get("path")
            if isinstance(item, list):
                for sub_item in item:
                    take(sub_item, kind, required, child_base)
                continue
            if not isinstance(item, str) or not item:
                continue
            if "$" in item:
                raise ScopeRefused(f"{item}: a path with variables cannot be captured")
            out.append((item if item.startswith("/") else os.path.join(base_dir, item), kind, required, child_base))

    for entry in doc.get("include") if isinstance(doc.get("include"), list) else [doc.get("include")]:
        if isinstance(entry, dict):
            project_dir = entry.get("project_directory")
            if isinstance(project_dir, str) and "$" in project_dir:
                raise ScopeRefused(f"{project_dir}: a path with variables cannot be captured")
            child = None
            if isinstance(project_dir, str) and project_dir:
                child = project_dir if project_dir.startswith("/") else os.path.join(base_dir, project_dir)
            take(entry.get("path"), "include", entry.get("required", True) is not False, child)
            if entry.get("env_file") is not None:
                take(entry["env_file"], "env_file")
            else:
                # No env_file on the include: Compose loads a `.env` implicitly. Which directory it reads is not
                # confirmed (the project_directory, the included file's own directory, or the including project's),
                # so every candidate that exists is captured. Over-capturing is safe; missing one is not.
                first = entry.get("path")
                first = first[0] if isinstance(first, list) and first else first
                candidates = [child] if child else []
                if isinstance(first, str) and first and "$" not in first:
                    included = first if first.startswith("/") else os.path.join(base_dir, first)
                    candidates.append(os.path.dirname(included))
                candidates.append(base_dir)
                for directory in dict.fromkeys(candidates):
                    out.append((os.path.join(directory, ".env"), "env_file", False, None))
        elif entry is not None:
            take(entry, "include")
    services = doc.get("services")
    if isinstance(services, dict):
        for service in services.values():
            if isinstance(service, dict) and service.get("env_file") is not None:
                take(service["env_file"], "env_file")
    return out


def _lexical(path: Any) -> Any:
    """An absolute reference with its `.` and `..` resolved lexically (symlinks are NOT followed: where a link leads is judged later)."""
    if isinstance(path, str) and path.startswith("/") and "\0" not in path:
        norm = os.path.normpath(path)
        return "/" + norm.lstrip("/")
    return path


def _written_outside(stacks_root: str, path: Any) -> bool:
    """Is the path, AS WRITTEN (lexically, no symlinks followed), outside the stacks root? A path written inside the root that a
    symlink leads out of is not: it stays under the stacks-root rules and is refused."""
    if not isinstance(path, str) or not path.startswith("/"):
        return False
    return path != stacks_root and not path.startswith(stacks_root.rstrip("/") + "/")


def _absent(real: str) -> bool:
    """True only when the name does not exist (ENOENT, on it or a parent). A permission error is not absence."""
    try:
        os.lstat(real)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _stacks_of(entry: dict[str, Any]) -> list[str]:
    """Every stack a captured file belongs to: its own and any others that name it."""
    out = [entry["stack"]] if entry.get("stack") else []
    return out + [x for x in entry.get("also_stacks") or [] if isinstance(x, str) and x not in out]


def _safe_reason(exc: BaseException) -> str:
    """A reason fit for an event: our own errors say what they mean, anything else is its type (and OS reason)."""
    if isinstance(exc, (safefs.UnsafePath, ProviderError, CheckpointError)):
        return str(exc)[:300]
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}: {exc.strerror}"
    return type(exc).__name__


__all__ = [
    "CheckpointCorrupt", "CheckpointDisabled", "CheckpointError", "CheckpointExists",
    "CheckpointId", "CheckpointInUse", "CheckpointNotFound", "CheckpointScope", "CheckpointService",
    "CheckpointSettings", "DiskGuardError", "RestoreReport", "ScopeRefused",
]
