"""The act channel: typed runbook steps on another Docker host over SSH (docs/designs/multi-host-level-3.md §6).

The collector's channel (``ssh_hosts.READ_COMMANDS``) stays read-only and untouched. This is a second, separate surface: the
engine builds the same kind of argv for a remote step as for a local one, and ``run`` sends it to the alias only if it matches
one of the closed shapes below. Anything else is refused here, before ``ssh`` is started. The remote shell receives one line,
``shlex.join(argv)`` behind a fixed PATH prefix, so no part of it is free text: every element was matched against a shape whose
variable parts are names, absolute paths or container IDs from fixed character sets.

What this grants: nothing the alias did not already grant (Docker over SSH is root-equivalent on that host, multi-host.md §3).
Level 3 is PE choosing to use it for operator-authorised typed steps. Adding a shape is an addition to the reviewed surface
(second review, like the step catalogue).

``run`` has ``bender.run_argv``'s contract: it returns ``(rc, stdout, stderr)`` and never raises. 124 is a timeout, 126 a
refused shape or an OS error starting ssh, 255 ssh's own failure (no contact, key refused, host key changed).
"""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable

from planet_express.integrations import ssh_hosts

TIMEOUT_EXIT = 124
REFUSED_EXIT = 126
MAX_OUTPUT = ssh_hosts.MAX_OUTPUT
MAX_COMPOSE_FILES = 8

READ_TIMEOUT_S = 20
SERVICE_TIMEOUT_S = 120       # restart / start / stop / docker restart
STACK_TIMEOUT_S = 300         # up -d / down

# The variable parts of a shape. None may start with "-", so none can be read as an option.
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")                 # Compose's own project-name rule
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")            # a service or container name
PATH_RE = re.compile(r"/[A-Za-z0-9._/@+-]{1,1023}")
ID_RE = re.compile(r"[0-9a-f]{64}")

# Fixed formats. Neither reads .Config.Env (it holds secrets); labels are filtered to com.docker.compose.* when parsed.
INFO_FORMAT = "{{json .ID}}"
# Every field must exist on Docker's typed container struct (`.ID`, never the JSON key `.Id`): one that does not makes the
# CLI retry on the raw JSON map, where a container with no healthcheck has no `Health` key and the whole inspect fails
# (live acceptance of 4.11.0, every host: "map has no entry for key Health").
INSPECT_FORMAT = ('{"id":{{json .ID}},"name":{{json .Name}},"state":{{json .State.Status}},'
                  '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
                  '"restarts":{{json .RestartCount}},"started":{{json .State.StartedAt}},"image":{{json .Image}},'
                  '"labels":{{json .Config.Labels}}}')

SERVICE_VERBS = ("restart", "start", "stop")


def is_path(value: str) -> bool:
    return bool(PATH_RE.fullmatch(value)) and ".." not in value.split("/")


def _compose_tail(argv: list[str]) -> list[str] | None:
    """`docker compose -p P --project-directory D (-f F)+ <tail>` -> tail, or None when the prefix is not exactly that. The
    project directory is always the one the project was started with (its working_dir label), so `.env` and relative paths
    resolve as they did for the running containers (level 3 review)."""
    if argv[:2] != ["docker", "compose"] or len(argv) < 8 or argv[2] != "-p" or not PROJECT_RE.fullmatch(argv[3]):
        return None
    if argv[4] != "--project-directory" or not is_path(argv[5]):
        return None
    i, files = 6, 0
    while i + 1 < len(argv) and argv[i] == "-f":
        if not is_path(argv[i + 1]):
            return None
        files += 1
        i += 2
    if not 1 <= files <= MAX_COMPOSE_FILES:
        return None
    return argv[i:]


def classify(argv: list[str]) -> str | None:
    """'read' or 'act' for an allowed argv, None for anything else. The whole table is here."""
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        return None
    if argv == ["docker", "info", "--format", INFO_FORMAT]:
        return "read"
    if (len(argv) == 5 and argv[:4] == ["docker", "inspect", "--format", INSPECT_FORMAT]
            and (ID_RE.fullmatch(argv[4]) or NAME_RE.fullmatch(argv[4]))):
        return "read"
    if (argv[:2] == ["sha256sum", "--"] and 1 <= len(argv) - 2 <= MAX_COMPOSE_FILES
            and all(is_path(part) for part in argv[2:])):
        return "read"
    if len(argv) == 3 and argv[:2] == ["docker", "restart"] and ID_RE.fullmatch(argv[2]):
        return "act"
    tail = _compose_tail(argv)
    if tail is None:
        return None
    if tail == ["config", "--services"] or tail == ["ps", "-a", "-q"]:
        return "read"
    if len(tail) == 4 and tail[:3] == ["ps", "-a", "-q"] and NAME_RE.fullmatch(tail[3]):
        return "read"
    if len(tail) == 2 and tail[0] in SERVICE_VERBS and NAME_RE.fullmatch(tail[1]):
        return "act"
    if tail == ["up", "-d"] or tail == ["down"]:
        return "act"
    return None


_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")          # config_schema._SSH_ALIAS_RE


def alias_ok(alias: str) -> bool:
    return isinstance(alias, str) and bool(_ALIAS_RE.fullmatch(alias))


def remote_command(argv: list[str]) -> str:
    """The one line the remote shell runs. Only called for an argv `classify` allowed."""
    return ssh_hosts._PATH + shlex.join(argv)


def ssh_argv(alias: str, argv: list[str]) -> list[str]:
    if not alias_ok(alias):
        raise ValueError("not a valid SSH alias")
    if classify(argv) is None:
        raise ValueError("not an allowed remote command")
    return ["ssh", *ssh_hosts._SSH_OPTIONS, "--", alias, remote_command(argv)]


def run(alias: str, argv: list[str], *, timeout: float, runner: Callable = subprocess.run) -> tuple[int, str, str]:
    """Run one allowed command on `alias`. Never raises; a refused shape never starts ssh."""
    try:
        command = ssh_argv(alias, argv)
    except ValueError as exc:
        return REFUSED_EXIT, "", f"refused: {exc}"
    try:
        proc = runner(command, capture_output=True, timeout=timeout, env=ssh_hosts._env(), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return TIMEOUT_EXIT, "", f"no answer within {int(timeout)}s"
    except OSError as exc:
        return REFUSED_EXIT, "", f"could not run ssh: {exc.strerror or exc}"
    if len(proc.stdout or b"") > MAX_OUTPUT:
        return REFUSED_EXIT, "", "the answer was too large: not used"
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"")[-2000:].decode("utf-8", "replace").strip()
    if proc.returncode == 255 and err:
        # ssh's own failure: the same plain words the collector uses for ssh's own failures (host key changed, key refused, no contact).
        message, _cause = ssh_hosts._ssh_failure(proc.returncode, err)
        err = f"{message} [{err.splitlines()[-1][:200]}]"
    return proc.returncode, out, err
