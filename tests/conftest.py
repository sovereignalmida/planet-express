"""Fixtures every test gets."""
import sys

import pytest


@pytest.fixture(autouse=True)
def _host_is_not_just_rebooted(monkeypatch):
    """A test machine that booted a minute ago must not make a scheduler test wait for 'the stacks to settle'."""
    from planet_express.core import boot_settle
    monkeypatch.setattr(boot_settle, "uptime_seconds", lambda: float("inf"))


@pytest.fixture(autouse=True)
def _no_lan_tls_probe(monkeypatch):
    """5.4.2: the LAN TLS trust probe dials 127.0.0.1:443, whatever the test machine has there (a dev box's own proxy). Off by
    default; a test of the probe passes its own `probe`."""
    from planet_express.missions.verify import checks
    monkeypatch.setattr(checks, "_tls_probe_once", lambda domain: None)
    monkeypatch.setattr(checks, "_tls_cache", {})


@pytest.fixture
def isolated_widgets(tmp_path, monkeypatch):
    """A private copy of planet_express/widgets for tests that drop widget files into it. They used to write into the source
    tree itself, which two pytest-xdist workers shared: one test's fixture file showed up in another's load_widgets(), and
    two parametrised cases writing the same file name raced each other's unlink. The registry runs widget files from
    source out of `package.__path__[0]`, so pointing that at the copy is the whole isolation."""
    import shutil
    from pathlib import Path

    from planet_express import widgets as package

    copy = tmp_path / "widgets"
    shutil.copytree(Path(package.__path__[0]), copy, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(package, "__path__", [str(copy)])
    yield copy
    # Nothing loaded from the copy may outlive it: the registry's cache is keyed on names and content, not the directory,
    # so a later test would get modules whose __file__ is a deleted path. The next load_widgets() reloads from the tree.
    from planet_express.widgets import registry
    registry._loaded.clear()
    for name, module in list(sys.modules.items()):
        if name.startswith(package.__name__ + ".") and str(getattr(module, "__file__", "") or "").startswith(str(copy)):
            del sys.modules[name]
            if getattr(package, name.rsplit(".", 1)[1], None) is module:
                delattr(package, name.rsplit(".", 1)[1])
