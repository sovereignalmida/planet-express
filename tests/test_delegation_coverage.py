"""What a low-cost OpenCode worker may never edit (scripts/oc_forbidden_paths.txt), checked against the code as it now lies.

4.8 moved the agents into planet_express/agents/ and the dashboard into planet_express/web/: a pattern list written for the
old layout would have let a delegated worker edit Bender (execution, sudo allowlist) and Farnsworth (planning, approvals)
(docs/designs/v4.8-package-the-agents.md, criterion 6). This pins the coverage, so a later move cannot widen it silently."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

import oc_delegate as oc

FORBIDDEN = oc.Forbidden.load(ROOT / "scripts" / "oc_forbidden_paths.txt")


def _product_modules() -> list[str]:
    root = [p.name for p in ROOT.glob("*.py")]
    package = [str(p.relative_to(ROOT)) for p in (ROOT / "planet_express").rglob("*.py") if "__pycache__" not in p.parts]
    return sorted(root + package)


def test_the_executor_and_the_planner_are_never_delegable():
    for path in ("planet_express/agents/bender.py", "planet_express/agents/farnsworth.py", "casa_bender.py", "casa_farnsworth.py"):
        assert FORBIDDEN.match(path), path


def test_what_starts_the_commands_is_never_delegable():
    """4.9: `python -m planet_express` dispatches Core and every other command, and checkout.py keeps them on their checkout
    (docs/designs/v4.9-packaging.md). New top-level package files, so they are named here rather than left to the default."""
    for path in ("planet_express/__main__.py", "planet_express/checkout.py"):
        assert FORBIDDEN.match(path), path


def test_every_agent_dashboard_and_top_level_module_is_forbidden():
    for path in _product_modules():
        if path.startswith(("planet_express/agents/", "planet_express/web/")) or "/" not in path:
            assert FORBIDDEN.match(path), f"{path} would be delegable"


def test_the_delegable_part_of_the_package_is_exactly_what_it_was():
    """Today a worker may edit planet_express/console/** and the package's own __init__.py, and nothing else in the product
    code. Whether the console belongs on the list is an operator's decision (v4.8 spec, Risks), so either change must be a
    visible edit here, not a side effect of moving a file into a new subpackage."""
    delegable = {path for path in _product_modules() if not FORBIDDEN.match(path)}
    assert {p for p in delegable if not p.startswith("planet_express/console/")} == {"planet_express/__init__.py"}
    assert delegable, "the console is delegable today; if that changed on purpose, update this test"
