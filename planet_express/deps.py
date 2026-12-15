"""Does this interpreter run exactly what requirements.lock names? (4.14, docs/designs/v4.14-locked-install.md §4.4)

`python -m planet_express deps` prints the verdict and exits 0 or 1; Core logs it once at start-up. It never refuses
anything: a venv that does not match is something to fix (scripts/install_deps.sh), not an outage. Standard library,
plus `packaging` for environment markers, which the lock itself installs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

# The checkout this package runs from (the install is editable, so the package directory is inside it).
LOCK = Path(__file__).resolve().parents[1] / "requirements.lock"

# `name==version`, an optional `; marker`, and the continuation backslash of a hashed lock. `--hash=` and comment lines
# do not match.
_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)\s*(?:;\s*([^\\]*?))?\s*\\?")


@dataclass
class Verdict:
    ok: bool
    checked: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def line(self) -> str:
        if self.ok:
            return f"dependencies: match requirements.lock ({self.checked})"
        shown = self.problems[:8]
        more = f"; and {len(self.problems) - len(shown)} more" if len(self.problems) > len(shown) else ""
        return "dependencies: do not match requirements.lock: " + "; ".join(shown) + more


def pins(text: str) -> list[tuple[str, str, str | None]]:
    """(name, version, marker or None) for each pinned line of a lock."""
    out = []
    for raw in text.splitlines():
        m = _PIN.fullmatch(raw.split("#", 1)[0].strip())
        if m:
            out.append((m.group(1), m.group(2), (m.group(3) or "").strip() or None))
    return out


def _same(have: str, want: str) -> bool:
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        return have == want
    try:
        return Version(have) == Version(want)
    except InvalidVersion:
        return have == want


def check(lock: Path = LOCK) -> Verdict:
    try:
        text = lock.read_text()
    except OSError as exc:
        return Verdict(False, problems=[f"cannot read {lock} ({exc.strerror or exc})"])
    try:
        from packaging.markers import Marker
    except ImportError:
        Marker = None                                     # the class, when packaging is there
    problems, checked = [], 0
    for name, version, marker in pins(text):
        if marker is not None:
            if Marker is None:
                problems.append(f"cannot judge the marker on {name} (packaging is not installed)")
                continue
            try:
                if not Marker(marker).evaluate():
                    continue                              # not for this interpreter or platform
            except Exception:  # noqa: BLE001 -- an unreadable marker is reported, not raised
                problems.append(f"cannot judge the marker on {name}")
                continue
        checked += 1
        try:
            have = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"missing: {name}")
            continue
        if not _same(have, version):
            problems.append(f"{name} {have}, lock says {version}")
    if not checked and not problems:
        problems.append(f"{lock.name} names no packages")
    return Verdict(not problems, checked, problems)


def main() -> int:
    verdict = check()
    print(verdict.line)
    if not verdict.ok:
        print("To match it: scripts/install_deps.sh venv/bin/python (from the checkout).")
    return 0 if verdict.ok else 1
