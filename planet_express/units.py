"""Does anything that starts Planet Express still run a file 5.0 removed? (docs/designs/v5.0-remove-the-compatibility-names.md
§4.5)

5.0 removed the twenty top-level compatibility files (`casa_boot.py`, `config.py`, …). A unit rendered before 4.9 runs one of
them: casa-stacks runs only at boot, so the failure would show at the next reboot, with no stacks started. Core reads its own
units and init scripts at start-up (world-readable; no sudo) and logs and alerts on any that still name a removed file;
`python -m planet_express units` does the same on demand. Nothing here refuses to start: Core itself is running."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# The files 5.0 removed, as a command line would name them.
REMOVED_MODULES = (
    "casa_amy", "casa_bender", "casa_boot", "casa_farnsworth", "casa_fry", "casa_hermes", "casa_leela", "casa_llm",
    "casa_scruffy", "casa_scruffy_net", "casa_stackctl", "casa_zoidberg", "config", "config_io", "config_schema",
    "dashboard_data", "notifier", "state_models", "telegram_client", "web_auth",
)
_NAMES = "|".join(sorted(REMOVED_MODULES, key=len, reverse=True))
# A word of a command line that names a removed file: `[dir/]<name>.py`, `-m <name>`, or gunicorn's `casa_scruffy:create_app`.
_WORD = re.compile(rf"""(?P<path>[^\s'"=]*?)(?<![\w.-])(?P<file>(?:{_NAMES})\.py)\b"""
                   rf"""|(?:^|\s)-m\s+(?P<module>{_NAMES})\b(?![\w.])"""
                   r"""|(?<![\w.])(?P<factory>casa_scruffy:create_app)\b""")
_UNIT_COMMAND = re.compile(r"^\s*(Exec\w+)\s*=(.*)$")

SYSTEMD = Path("/etc/systemd/system")
CHECKOUT = str(Path(__file__).resolve().parents[1])      # where the removed files sat
UNITS = ("casa-planetexpress", "casa-dashboard", "casa-stacks")
# MOS: the init scripts, and the defaults files they source (which may set PYTHON or the command they run).
INIT_SCRIPTS = (Path("/etc/init.d/casa-planetexpress"), Path("/etc/init.d/casa-dashboard"),
                Path("/etc/default/casa-planetexpress"), Path("/etc/default/casa-dashboard"))


@dataclass(frozen=True)
class Stale:
    path: str
    line: str
    what: str


def _removed_file(text: str, checkout: str) -> str | None:
    """What `text` runs that 5.0 removed, or None. A `casa_*` name is PE's wherever it sits. A generic one (`config.py`,
    `notifier.py`) counts only where the removed file was: bare (run from the checkout), in the checkout directory, or
    under a variable (`$DAEMON_DIR/config.py`); an operator's own `hooks/notifier.py` is not PE's."""
    for found in _WORD.finditer(text):
        if found.group("factory") or found.group("module"):
            return found.group("factory") or f"-m {found.group('module')}"
        name, where = found.group("file"), found.group("path").rstrip("/")
        if name.startswith("casa_") or where in ("", ".", checkout) or re.fullmatch(r"\$\{?\w+\}?", where):
            return name
    return None


def _logical_lines(path: Path) -> list[str]:
    """The file's lines with backslash continuations joined; [] when it is missing or unreadable."""
    try:
        raw = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    lines, pending = [], ""
    for line in raw:
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        lines.append(pending + line)
        pending = ""
    if pending:
        lines.append(pending)
    return lines


def _unit_files(root: Path, name: str) -> list[Path]:
    files = [root / f"{name}.service"]
    dropins = root / f"{name}.service.d"
    try:
        files += sorted((p for p in dropins.iterdir() if p.suffix == ".conf"), key=lambda p: p.name)
    except OSError:
        pass
    return files


def _effective_commands(root: Path, name: str) -> list[tuple[str, str]]:
    """(file, line) for each Exec*= command systemd would run: drop-ins apply in name order after the unit, and an empty
    `ExecStart=` clears what came before it, so a unit fixed by `systemctl edit` is not reported."""
    commands: dict[str, list[tuple[str, str]]] = {}
    for path in _unit_files(root, name):
        for line in _logical_lines(path):
            found = _UNIT_COMMAND.match(line)
            if not found:
                continue
            key, value = found.group(1), found.group(2).strip()
            if not value:
                commands[key] = []
            else:
                commands.setdefault(key, []).append((str(path), line.strip()))
    return [entry for entries in commands.values() for entry in entries]


def scan(systemd: Path = SYSTEMD, init_scripts: tuple[Path, ...] = INIT_SCRIPTS, checkout: str = CHECKOUT) -> list[Stale]:
    found = []
    for name in UNITS:
        for path, line in _effective_commands(systemd, name):
            what = _removed_file(line.split("=", 1)[1], checkout)
            if what:
                found.append(Stale(path, line, what))
    for path in init_scripts:
        for line in _logical_lines(path):
            text = line.strip()
            what = _removed_file(text, checkout) if text and not text.startswith("#") else None
            if what:
                found.append(Stale(str(path), text, what))
    return found


def describe(stale: list[Stale]) -> str:
    """One message for the log and Telegram: which unit, what it runs, and the fix."""
    lines = ["Planet Express 5.0 removed the old top-level files, and something still runs one:"]
    for item in stale:
        lines.append(f"- {item.path} runs {item.what}: {item.line}")
    if any("casa-stacks" in item.path for item in stale):
        lines.append("casa-stacks runs only at boot: as it is, your stacks will not start at the next reboot.")
    lines.append("Fix: run the pe-<name> command instead (casa_boot.py is venv/bin/pe-boot, casa_farnsworth.py is "
                 "venv/bin/pe-farnsworth, casa_scruffy:create_app is planet_express.web.scruffy:create_app()), then "
                 "`sudo systemctl daemon-reload`. Check with `venv/bin/python -m planet_express units`.")
    return "\n".join(lines)


def main() -> int:
    stale = scan()
    if not stale:
        print("units: nothing runs a file 5.0 removed")
        return 0
    print(describe(stale))
    return 1
