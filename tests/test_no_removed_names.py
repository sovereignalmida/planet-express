"""5.0 removed the top-level compatibility files (docs/designs/v5.0-remove-the-compatibility-names.md §4.6). Nothing tracked
may import one or run one again: a script, unit template, test or doc command that does fails only on the host that runs it.

History is exempt (the CHANGELOG, design records, handoff notes, the v3 MOS records), and so are the few places that name an
old command on purpose to recognise it: setup's pre-4.9 unit line and the units check with its tests."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

from planet_express.units import REMOVED_MODULES

ROOT = Path(__file__).resolve().parent.parent
REMOVED = frozenset(REMOVED_MODULES)
EXEMPT_DIRS = ("docs/designs/", "docs/handoff/")
EXEMPT_FILES = {
    "CHANGELOG.md",
    "docs/phase-4-deploy-pe-mos-vm.md", "docs/phase-4-mos-deployment-complete.md", "docs/v3-mos-deployment-checklist.md",
    "scripts/deploy-v3-mos.sh",                    # the v3 MOS deploy script, kept as a record
    "planet_express/setup/plan.py",                # recognises a casa-stacks unit rendered before 4.9
    "planet_express/units.py", "tests/test_units_check.py", "tests/test_setup_uninstall.py",
    "tests/test_no_removed_names.py", "tests/test_package_layout.py",
}
_NAMES = "|".join(sorted(REMOVED_MODULES, key=len, reverse=True))
# In shell, YAML, unit templates and docs: an import line (also inside `python -c '...'`), or a command running the file.
_TEXT_IMPORT = re.compile(rf"(?:^|[;'\"(]\s*)(?:import\s+(?:[\w.]+\s*,\s*)*(?:{_NAMES})\b(?![\w.])|from\s+(?:{_NAMES})\s+import\b)", re.MULTILINE)
_TEXT_RUN = re.compile(rf"(?:python[\d.]*|Exec\w*=\S*|exec|sudo)\s+(?:-\S+\s+)*\S*?(?<![\w.-])(?:{_NAMES})\.py\b"
                       r"|(?<![\w.])casa_scruffy:create_app\b")
_TEXT_SUFFIXES = {".sh", ".md", ".yml", ".yaml", ".template", ".service", ".txt", ".toml", ".cfg", ".ini", ".j2", ""}


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p]


def _exempt(path: str) -> bool:
    return path in EXEMPT_FILES or path.startswith(EXEMPT_DIRS)


def _python_imports(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in REMOVED]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module and node.module.split(".")[0] in REMOVED:
            found.append(node.module)
    return found


def test_nothing_imports_a_removed_name():
    bad = []
    for path in _tracked():
        if _exempt(path) or not path.endswith(".py") or not (ROOT / path).is_file():
            continue
        bad += [f"{path}: import {name}" for name in _python_imports((ROOT / path).read_text())]
    assert bad == []


def test_nothing_runs_or_imports_a_removed_file_from_a_script_unit_or_doc():
    bad = []
    for path in _tracked():
        full = ROOT / path
        if _exempt(path) or path.endswith(".py") or full.suffix not in _TEXT_SUFFIXES or not full.is_file():
            continue
        try:
            text = full.read_text()
        except UnicodeDecodeError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if _TEXT_IMPORT.search(line) or _TEXT_RUN.search(line):
                bad.append(f"{path}:{n}: {line.strip()}")
    assert bad == []


def test_the_guard_sees_what_it_is_for():
    """The patterns above catch the forms 5.0 replaced, and leave the package names alone."""
    caught = ["import config", "import json, sys, config", "from casa_leela import x",
              "python3 -c 'import casa_farnsworth; print(1)'", "venv/bin/python -c \"import time,web_auth; x\""]
    runs = ["ExecStart=$INSTALL_DIR/venv/bin/python casa_boot.py", "/root/pe/venv/bin/python3 /root/pe/casa_farnsworth.py",
            "gunicorn 'casa_scruffy:create_app()'", "sudo -u pe venv/bin/python casa_stackctl.py up --all"]
    fine = ["from planet_express.core import config", "import planet_express.core.config",
            "venv/bin/python -m planet_express units", "python scripts/my_config.py", "'planet_express.web.scruffy:create_app()'",
            "# farnsworth.py's lock", "python3 planet_express/web/scruffy.py"]
    assert all(_TEXT_IMPORT.search(s) for s in caught)
    assert all(_TEXT_RUN.search(s) for s in runs)
    assert not any(_TEXT_IMPORT.search(s) or _TEXT_RUN.search(s) for s in fine)
    assert _python_imports("import config\nfrom state_models import X\nfrom planet_express.core import config\nfrom . import x\n") \
        == ["config", "state_models"]
