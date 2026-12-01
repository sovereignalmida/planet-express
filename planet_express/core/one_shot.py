"""When is a stopped container a finished one-shot rather than a container that is down?

A one-shot (a migration, a bucket-creation job) runs once, exits 0, and stays stopped: Compose services that depend on it
with `condition: service_completed_successfully` need exactly that. Counting it as down failed every boot of a stack that
has one (bondery's migrate and buckets jobs, 2026-11-30) until it was papered over with paused_containers.

The rule, all three in Docker's and Compose's own words:
  * State.Status is `exited` and ExitCode is 0;
  * the restart policy leaves a clean exit stopped: `no` (or unset, reported as `no` or an empty name) or `on-failure`.
    Under `always` or `unless-stopped` Docker would have restarted it, so it was stopped by someone, and is down;
  * another service in the same Compose project waits for it to complete: Compose records
    `<service>:service_completed_successfully:<restart>` in the waiting container's `com.docker.compose.depends_on` label.

The third condition is what makes this safe. Restart `no` alone says nothing: a host whose stacks are started at boot by
casa_boot runs most long-lived services with no restart policy (about 70 of them on the reference host, Traefik and
AdGuard among them), and one of those stopped with a clean SIGTERM exit must still be down. Being awaited for completion
is Compose's own declaration that a service is meant to finish.

Unknown is not a one-shot: an unread restart policy (None), or no container left that carries the depends_on label, never
excuses a stopped container. A standalone job nothing waits on stays in paused_containers.

Pure: no Docker, no files. The other hosts' reading (remote_health) carries none of this and keeps its looser rule.
"""

from __future__ import annotations

ONE_SHOT_RESTART_POLICIES = frozenset({"", "no", "on-failure"})
DEPENDS_ON_LABEL = "com.docker.compose.depends_on"
_COMPLETED = "service_completed_successfully"


def awaited_for_completion(depends_on_labels) -> set[str]:
    """Service names that the given `com.docker.compose.depends_on` label values wait on to complete.

    The label is `service:condition:restart` entries joined by commas; anything malformed is skipped."""
    awaited: set[str] = set()
    for label in depends_on_labels:
        if not isinstance(label, str):
            continue
        for entry in label.split(","):
            parts = entry.strip().split(":")
            if len(parts) >= 2 and parts[0] and parts[1] == _COMPLETED:
                awaited.add(parts[0])
    return awaited


def is_finished_one_shot(*, state: str | None, exit_code: object, restart_policy: str | None,
                         awaited: bool) -> bool:
    """True when the container ran to a clean finish, Docker is meant to leave it stopped, and a sibling waits for that.

    `state` is State.Status, `exit_code` State.ExitCode (int or its string form), `restart_policy`
    HostConfig.RestartPolicy.Name (None: not read), `awaited` whether its service is in `awaited_for_completion` for its
    own Compose project."""
    if not awaited or state != "exited" or restart_policy is None:
        return False
    if str(exit_code).strip() != "0":
        return False
    return restart_policy.strip().lower() in ONE_SHOT_RESTART_POLICIES
