"""Runs the node tests for static/console.js (tests/js/console.test.js): the pure helpers, and the whole page drawn against a fake DOM,
including the property that matters most, that agent and server text is only ever drawn as text. Skipped where node is not installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_console_js_passes_its_node_tests():
    run = subprocess.run(["node", str(ROOT / "tests/js/console.test.js")], capture_output=True, text=True, timeout=60, cwd=ROOT, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "all passed" in run.stdout


def test_the_console_js_never_builds_markup_from_text():
    source = (ROOT / "static/console.js").read_text()
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in source, forbidden


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_execution_page_counts_a_runbooks_own_steps():
    run = subprocess.run(["node", str(ROOT / "tests/js/execution.test.js")], capture_output=True, text=True, timeout=60, cwd=ROOT, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "all passed" in run.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_page_reloads_only_for_a_different_build():
    """4.10.1: static/poll.js's peBuildChanged, against fake documents."""
    run = subprocess.run(["node", str(ROOT / "tests/js/poll.test.js")], capture_output=True, text=True, timeout=60, cwd=ROOT, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "all passed" in run.stdout


@pytest.mark.parametrize("script", ["dashboard.js", "panels.js"])
def test_each_refresh_reloads_on_a_new_build_before_it_swaps_anything(script):
    """4.10.1: the check sits after the parse and before the first innerHTML swap, so an old shell never receives new regions,
    and after the refresh's own early returns (filter focus, open drawer), so a reload never interrupts what those protect."""
    source = (ROOT / "static" / script).read_text()
    parse = source.index('new DOMParser().parseFromString(html, "text/html")')
    check = source.index("if (window.peReloadIfRebuilt(fresh)) return null;")
    swap = source.index(".innerHTML = ", parse)
    assert parse < check < swap


@pytest.mark.parametrize("script,check", [
    ("config.js", "dirty() || state.loading || state.checking || state.applying || state.activating"),
    ("panels.js", "return settling > 0;"),
    ("incidents.js", "state.submitting.size > 0"),
    ("approvals.js", "state.submitting.size > 0"),
])
def test_scripts_with_unfinished_work_hold_the_reload(script, check):
    """4.10.1 review: a reload must not lose a config draft, an apply or activation watch, a settle, or a decision in flight."""
    source = (ROOT / "static" / script).read_text()
    hold = source.index("(window.peReloadHolds = window.peReloadHolds || []).push(")
    assert check in source[hold:hold + 200]


def test_poll_js_reloads_only_through_the_hold_check():
    source = (ROOT / "static" / "poll.js").read_text()
    assert source.count("window.location.reload()") == 1
    assert ("if (!buildChanged(document, freshDoc) || reloadWouldLoseWork(document, window.peReloadHolds)) return false;\n"
            "    window.location.reload();") in source
