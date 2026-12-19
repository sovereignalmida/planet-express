"""5.2 known repairs (docs/designs/v5.2-known-repairs.md): PE acts on what it has learned.

One registry of known first moves per incident kind, so the next recurring problem is an entry here, not a release. 5.2
fills in `nfs_mount`: a container whose NFS folder reads "Stale file handle" is restarted and the folder read again, under
the host-mutation lock, as the typed runbook policy's third automatic exception (origin `repair`, `policy.REPAIR_SHAPE`).

Why a restart: a container binds a subfolder of the NFS share, and when the server changes that folder's handle the bind's
root cannot be looked up again; the host and a fresh container read the same path fine. A restart re-binds it. Mounting the
share root removes the cause (decision 3): offered per container, never automatic, because each app keeps its own paths.
"""

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from planet_express.core import config
from planet_express.execution import actions

log = logging.getLogger("planetexpress.known_repairs")

EVENT = "repair.nfs"
QUIET_REPEAT_SECONDS = 3600        # the same refusal for the same container is recorded once an hour, not every probe
MAX_PATHS = 20                     # check.nfs_path's own bound: a repair checks, resolves and reports these, never more
SETTLED = ("passed", "recovered")  # outcomes after which NEEDS YOU has nothing to show for the container


@dataclass(frozen=True)
class KnownRepair:
    kind: str                      # the incident kind
    first_move: str                # what PE does, in words (the incident page and the brief say it)
    automatic: bool                # whether PE does it unattended (config can turn it off)
    words: tuple[str, ...]         # words in a mission's goal that say it concerns this kind (memory recall)


REGISTRY: dict[str, KnownRepair] = {
    "nfs_mount": KnownRepair(
        "nfs_mount", "Restart the container, then read its NFS folders again.", True,
        ("stale file handle", "nfs mount", "nfs share", "nfs"),
    ),
}


def kinds_in(text: str) -> list[str]:
    """The registered incident kinds a piece of text (a mission's goal) is about: memory recall by kind (decision 4)."""
    low = (text or "").lower()
    return [kind for kind, repair in REGISTRY.items() if any(word in low for word in repair.words)]


def stale_by_container(rows) -> dict[str, list[str]]:
    """The probe's stale folders, per container. Only "Stale file handle": a timeout means the NFS server is not answering,
    and a restart does not fix that."""
    out: dict[str, list[str]] = {}
    for row in rows or []:
        if getattr(row, "status", None) == "stale" and getattr(row, "container", None) and getattr(row, "path", None):
            out.setdefault(row.container, []).append(row.path)
    return {name: sorted(set(paths)) for name, paths in out.items()}


CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9_./ -]{0,255}$")


def fix_the_cause_brief(container: str, paths: list[str]) -> str:
    """The Console request "Mount the share root" opens with (decision 3): the operator reads it and sends it."""
    return (f"{container} keeps losing its NFS folders ({', '.join(paths)}): 'Stale file handle'. PE restarts it each "
            f"time, which re-binds them. Remove the cause: change its compose bind from the subfolder to the NFS share's "
            f"root, update the app's own path settings to the new paths, then check each folder reads inside the "
            f"container. Use what Ship's Memory already knows about subfolder binds going stale.")


def fix_the_cause_href(container: str, paths: list[str]) -> str | None:
    """The link names only the container and its folders; the dashboard writes the request itself from them (review: a link
    must never carry text of its own into the Console)."""
    if container in config.INCIDENTS.auto_repair.restart_only or not CONTAINER_RE.fullmatch(container or ""):
        return None
    good = [p for p in paths if PATH_RE.fullmatch(p or "") and ".." not in p][:MAX_PATHS]
    return f"/console?repair={quote(container, safe='')}" + "".join(f"&path={quote(p, safe='')}" for p in good)


class NfsRepairer:
    """Reads the NFS folders between scans and repairs what is stale. One instance in Core; `run_once` is the unit tests
    drive."""

    def __init__(self, state, store, commands, notifier, *, probe: Callable | None = None,
                 clock: Callable[[], float] = time.time):
        self._state, self._store, self._commands, self._notifier = state, store, commands, notifier
        self._probe = probe
        self._clock = clock
        self._quiet: dict[str, tuple[str, float]] = {}      # container -> (last refusal recorded, when)
        self._last_scan: str | None = None

    def probe(self):
        if self._probe is not None:
            return self._probe()
        from planet_express.agents import leela
        return leela.check_nfs_mount_health()

    def scan_rows(self):
        """With `probe_minutes: 0`, the last full scan's own NFS rows, each scan once (review: 0 means "only at the full
        scan", never "off")."""
        from planet_express.core.state_models import MonitorSnapshot
        try:
            monitor = MonitorSnapshot.model_validate_json(config.STATE_MONITOR.read_text())
        except Exception:  # noqa: BLE001 -- no scan yet, or one being written: the next tick reads it
            return None
        if monitor.mode != "full" or monitor.timestamp == self._last_scan:
            return None
        return monitor.timestamp, monitor.nfs_mount_health

    def busy(self) -> bool:
        return self._state.mutation_owner is not None or self._state.state == "running"

    def loop(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        while not stop.is_set():
            settings = config.INCIDENTS.auto_repair
            minutes = settings.probe_minutes
            if stop.wait(max(1, minutes or 5) * 60):
                return
            if not settings.nfs_stale:
                continue
            try:
                if minutes:
                    self.run_once()
                else:
                    # A scan counts as handled only once its rows were acted on: the snapshot is published while the
                    # pipeline is still running, so a busy host keeps it for the next tick (Codex).
                    scan = self.scan_rows()
                    if scan is not None and not self.busy():
                        self.run_once(scan[1])
                        self._last_scan = scan[0]
            except Exception:
                log.exception("NFS probe failed")

    def run_once(self, rows=None) -> dict[str, str]:
        """Probe (or take a full scan's rows), then repair each container with a stale folder. Skipped while a scan or a change
        holds the host: the scan reads the same folders, and the change may be the very restart. A container whose earlier
        repair did not pass and whose folders now all read is marked recovered, so NEEDS YOU drops it (review). Returns
        container -> outcome, for tests and logs."""
        if self.busy():
            return {}
        rows = self.probe() if rows is None else rows
        stale = stale_by_container(rows)
        out = {container: self.repair(container, paths) for container, paths in sorted(stale.items())}
        self._mark_recovered(rows, stale)
        return out

    def _mark_recovered(self, rows, stale) -> None:
        # Recovered only when every folder the earlier repair was about reads now (Codex): one good folder beside one that times
        # out is not a recovery.
        read = {(r.container, r.path) for r in rows or []
                if getattr(r, "status", None) == "ok" and getattr(r, "container", None) and getattr(r, "path", None)}
        try:
            pending = failed_repairs(self._store, now=self._clock())
        except Exception:  # noqa: BLE001 -- the next tick tries again
            return
        for item in pending:
            name = item["container"]
            if item["paths"] and name not in stale and all((name, p) in read for p in item["paths"]):
                self._quiet.pop(name, None)
                try:
                    self._store.record_event(EVENT, container=name, paths=item["paths"], outcome="recovered",
                                             reason="its folders read again")
                except Exception:
                    log.exception("Could not record that %s recovered", name)

    def repair(self, container: str, paths: list[str]) -> str:
        paths = sorted(set(paths))[:MAX_PATHS]            # what the check reads is what is resolved and reported (review)
        owner = f"repair:nfs:{container}"
        if not self._state.try_begin_mutation(owner):
            return "busy"
        execution_id = None
        try:
            try:
                runbook = self._commands.build_nfs_repair(container, paths)
            except (actions.TargetError, actions.TargetTimeout, ValueError) as exc:
                outcome, reason = "refused", str(exc)[:300]
            else:
                result = self._commands.run_automatic(runbook, origin="repair", target_key=owner)
                outcome, reason, execution_id = result.outcome, result.reason, result.execution_id
        finally:
            self._state.end_mutation(owner)
        self._settle(container, paths, outcome, reason, execution_id)
        return outcome

    def _settle(self, container, paths, outcome, reason, execution_id) -> None:
        now = self._clock()
        if outcome != "passed":
            # The same refusal is said once an hour, not every probe. Compared without its numbers: a cooldown's reason says
            # how long ago the last attempt was, so it is new text every time (review and Codex).
            key = f"{outcome}:" + re.sub(r"\d+", "#", reason or "")
            last = self._quiet.get(container)
            if last is not None and last[0] == key and now - last[1] < QUIET_REPEAT_SECONDS:
                return
            self._quiet[container] = (key, now)
        else:
            self._quiet.pop(container, None)
        try:
            self._store.record_event(EVENT, execution_id=execution_id, container=container, paths=paths,
                                     outcome=outcome, reason=reason or "")
        except Exception:
            log.exception("Could not record the NFS repair of %s", container)
        folders = ", ".join(paths)
        if outcome == "passed":
            try:
                self._store.resolve_repaired_incidents("nfs_mount", [f"{container}:{p}" for p in paths], execution_id)
            except Exception:
                log.exception("Could not resolve the repaired NFS incidents of %s", container)
            log.info("Restarted %s: %s read again", container, folders)
            self._notify(f"🔧 PE restarted {container}: {folders} went stale and read again.")
        else:
            log.warning("NFS repair of %s did not pass (%s): %s", container, outcome, reason)
            if outcome == "refused":
                self._notify(f"⚠️ {container} cannot read {folders} (Stale file handle). PE did not restart it: {reason}")
            else:
                self._notify(f"⚠️ {container} cannot read {folders} (Stale file handle) and PE's restart did not fix it: "
                             f"{reason}")

    def _notify(self, text: str) -> None:
        try:
            from planet_express.integrations.telegram_client import TelegramClient
            self._notifier.notify(TelegramClient.s(text))
        except Exception:  # noqa: BLE001 -- a message is never worth the repair
            log.warning("Could not send the NFS repair message")


def applies(row: dict) -> bool:
    """Whether the registered first move fits this incident. For `nfs_mount`, only "Stale file handle": a timeout or another
    error is the server or the mount, and a restart is not the answer (review)."""
    if row.get("kind") not in REGISTRY:
        return False
    if row["kind"] == "nfs_mount":
        return (row.get("details") or {}).get("status") == "stale"
    return True


def incident_hint(row: dict, store, *, now: float | None = None) -> dict:
    """The incident page's line for a kind PE knows: the first move, whether PE does it unattended, and its record for this
    container over 30 days ("restarted 4 times, every time it worked")."""
    repair = REGISTRY[row["kind"]]
    container, _, path = str(row.get("resource") or "").partition(":")
    now = time.time() if now is None else now
    try:
        events = [e for e in store.recent_events(EVENT, now - 30 * 86400)
                  if (e.get("payload") or {}).get("container") == container]
    except Exception:  # noqa: BLE001 -- the hint stands without its history
        events = []
    runs = [e for e in events if (e.get("payload") or {}).get("outcome") in ("passed", "failed")]
    worked = sum(1 for e in runs if e["payload"]["outcome"] == "passed")
    settings = config.INCIDENTS.auto_repair
    on = repair.automatic and settings.nfs_stale
    when = "within minutes" if settings.probe_minutes else "after the next full scan"
    words = f"Known repair: {repair.first_move} " + (f"PE does it on its own {when}." if on
                                                     else "Unattended repair is off in config (incidents.auto_repair).")
    if runs:
        words += (f" Restarted {len(runs)} time{'s' if len(runs) != 1 else ''} in 30 days; "
                  + ("every time it worked." if worked == len(runs) else f"{worked} of them worked."))
    href = fix_the_cause_href(container, [path]) if row["kind"] == "nfs_mount" and path else None
    return {"agent": "Farnsworth", "state": "known_repair", "message": words, "fix_href": href}


def failed_repairs(store, *, now: float | None = None, window: float = 86400) -> list[dict]:
    """NEEDS YOU's half of 5.2: per container, its latest repair in the last day when that one did not pass. A repair that
    passed later clears it. Each item carries the "Mount the share root" link unless the app's path is fixed."""
    now = time.time() if now is None else now
    latest: dict[str, dict] = {}
    for event in store.recent_events(EVENT, now - window):
        payload = event.get("payload") or {}
        if isinstance(payload.get("container"), str):
            latest[payload["container"]] = event | {"payload": payload}
    out = []
    for container, event in sorted(latest.items()):
        payload = event["payload"]
        if payload.get("outcome") in SETTLED:
            continue
        paths = [p for p in payload.get("paths") or [] if isinstance(p, str)]
        out.append({"container": container, "paths": paths, "outcome": payload.get("outcome"),
                    "reason": str(payload.get("reason") or "")[:300], "execution_id": event.get("execution_id"),
                    "at": datetime.fromtimestamp(event["ts"], tz=UTC).isoformat(),
                    "fix_href": fix_the_cause_href(container, paths)})
    return out


LESSON_ID = "known-repair-nfs-mount"


def propose_lesson(store, *, now: datetime | None = None) -> str:
    """Decision 4: the NFS lesson, scoped to the incident kind so every NFS incident and mission gets it, offered as a memory
    CANDIDATE. It reaches no session until the operator confirms it in Memory (quarantine unchanged). Its evidence is the cards
    PE already holds about stale handles. Returns what happened ('created', 'updated', 'unchanged', 'kept', 'unavailable')."""
    from planet_express.memory import store as memory_store
    from planet_express.memory.models import Card, Step
    from planet_express.memory.store import CardExistsError
    now = now or datetime.now(UTC)
    try:
        with store._connect() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_cards'").fetchone() is None:
                return "unavailable"
            evidence = [f"card:{row[0]}" for row in conn.execute(
                "SELECT id FROM memory_cards WHERE status='confirmed' AND id != ? AND "
                "(lower(statement) LIKE '%stale file handle%' OR lower(title) LIKE '%stale%')", (LESSON_ID,)).fetchall()][:10]
            card = Card(
                id=LESSON_ID, type="procedure", scope=["incident:nfs_mount"], source="observed", created_at=now,
                title="A container's NFS subfolder bind goes stale: restart it, or bind the share root",
                statement=("When the NFS server changes a folder's handle, a container that binds that subfolder gets "
                           "'Stale file handle' inside while the host path and a fresh container read it fine; its bind's root "
                           "cannot be looked up again. A container that binds the share root recovers by itself. Restarting "
                           "the container re-binds it (PE does this on its own since 5.2); binding the share root and pointing "
                           "the app at the subfolder stops it."),
                steps=[Step(text="Restart the container.", check="Each NFS folder reads inside the container (stat)."),
                       Step(text="To stop it for good, bind the share root and change the app's paths to the subfolders.",
                            check="The app's paths are inside the share root and each folder reads.")],
                evidence=evidence,
            )
            return memory_store.upsert_candidate(conn, card, "system:known-repairs", now=now)
    except CardExistsError:
        return "kept"                    # confirmed or deprecated by the operator: theirs to change, never re-proposed
