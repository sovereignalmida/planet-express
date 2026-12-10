"""4.7: the shared modules live in the package, and their old top-level names are aliases for them until v5
(docs/designs/v4.7-package-the-shared-modules.md). Criteria 2-6."""

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

MOVED = {
    "state_models": "planet_express.core.state_models",
    "config": "planet_express.core.config",
    "config_io": "planet_express.core.config_io",
    "config_schema": "planet_express.core.config_schema",
    "notifier": "planet_express.integrations.notifier",
    "telegram_client": "planet_express.integrations.telegram_client",
    "casa_llm": "planet_express.integrations.llm",
    "web_auth": "planet_express.application.web_auth",
    # 4.8 (docs/designs/v4.8-package-the-agents.md)
    "casa_farnsworth": "planet_express.agents.farnsworth",
    "casa_leela": "planet_express.agents.leela",
    "casa_bender": "planet_express.agents.bender",
    "casa_zoidberg": "planet_express.agents.zoidberg",
    "casa_hermes": "planet_express.agents.hermes",
    "casa_amy": "planet_express.agents.amy",
    "casa_fry": "planet_express.agents.fry",
    "casa_stackctl": "planet_express.agents.stackctl",
    "casa_boot": "planet_express.agents.boot",
    "casa_scruffy": "planet_express.web.scruffy",
    "casa_scruffy_net": "planet_express.web.scruffy_net",
    "dashboard_data": "planet_express.web.dashboard_data",
}
# The names units, deploy.sh and operators RUN: their shim also dispatches to the moved module's main().
ENTRY_POINTS = ("casa_farnsworth", "casa_leela", "casa_bender", "casa_zoidberg", "casa_hermes", "casa_stackctl", "casa_boot",
                "casa_scruffy")


def _fresh(code: str, **env) -> dict:
    """Run `code` in a new interpreter from the repo root (sys.modules empty) and return the JSON it prints."""
    environ = {**os.environ, "CASA_CONFIG": str(ROOT / "config.example.yaml"), **env}
    for key, value in env.items():
        if value is None:
            environ.pop(key, None)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environ, capture_output=True, text=True, check=False,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("old, new", sorted(MOVED.items()))
@pytest.mark.parametrize("old_first", [True, False], ids=["old-name-first", "new-path-first"])
def test_the_old_name_is_the_moved_module_itself(old, new, old_first):
    """Criterion 2: one module, two names, whichever is imported first."""
    first, second = (f"import {old} as a", f"import {new} as b") if old_first else (f"import {new} as b", f"import {old} as a")
    result = _fresh(f"""
import json, sys
{first}
{second}
print(json.dumps({{"same": a is b, "name": a.__name__, "registered": sys.modules["{old}"] is sys.modules["{new}"]}}))
""")
    assert result == {"same": True, "name": new, "registered": True}


def test_setting_an_attribute_through_either_name_is_seen_through_the_other(monkeypatch):
    """Criterion 3: the hundreds of tests that monkeypatch `fw.config.X` or `config.X` reach the module the package uses."""
    import config
    import state_models
    from planet_express.core import config as moved_config, state_models as moved_models

    monkeypatch.setattr(config, "STATE_DIR", Path("/tmp/via-old-name"))
    assert moved_config.STATE_DIR == Path("/tmp/via-old-name")
    monkeypatch.setattr(moved_models, "_PROBE", "via-new-path", raising=False)
    assert state_models._PROBE == "via-new-path"


def test_the_default_directories_are_still_the_checkout():
    """Criterion 4: config.py moved two levels down; its fallback state/logs/data directories must not move with it."""
    result = _fresh("""
import json
import config
print(json.dumps({"state": str(config.STATE_DIR), "logs": str(config.LOG_DIR), "data": str(config.DATA_DIR)}))
""", CASA_STATE_DIR=None, CASA_LOG_DIR=None, CASA_DATA_DIR=None)
    assert result == {"state": str(ROOT / "state"), "logs": str(ROOT / "logs"), "data": str(ROOT / "data")}


def test_a_symlinked_checkout_keeps_its_own_default_paths(tmp_path):
    """REPO_ROOT is Path(__file__).absolute(), not .resolve(): before 4.7 the default was Path(__file__).parent, which does not
    follow symlinks, so a checkout reached through a link keeps paths under the link. Imported through PYTHONPATH (a cwd
    would be resolved by the OS), so __file__ is the link path."""
    link = tmp_path / "pe-link"
    link.symlink_to(ROOT, target_is_directory=True)
    environ = {k: v for k, v in os.environ.items() if k not in ("CASA_STATE_DIR", "CASA_LOG_DIR", "CASA_DATA_DIR")}
    environ.update(CASA_CONFIG=str(ROOT / "config.example.yaml"), PYTHONPATH=str(link))
    out = subprocess.run([sys.executable, "-c", "import json, config; print(json.dumps([str(config.STATE_DIR), config.__file__]))"],
                         cwd=tmp_path, env=environ, capture_output=True, text=True, check=False, timeout=60)
    assert out.returncode == 0, out.stderr
    state_dir, module_file = json.loads(out.stdout.strip().splitlines()[-1])
    assert module_file.startswith(str(link))                   # the premise: imported through the link
    assert state_dir == str(link / "state")


def _top_level_modules() -> set[str]:
    return {p.stem for p in ROOT.glob("*.py")}


def _root_imports_in_the_package() -> dict[str, list[str]]:
    root_names = _top_level_modules()
    found: dict[str, list[str]] = {}
    for path in sorted((ROOT / "planet_express").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            else:
                continue
            for name in names:
                if name in root_names:
                    found.setdefault(name, []).append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return found


def test_the_package_imports_nothing_from_the_repo_root():
    """Criterion 5 (4.7), now with no exceptions (4.8 moved casa_bender and casa_leela): no module under planet_express/
    imports a top-level repo module, at the top or inside a function."""
    assert _root_imports_in_the_package() == {}


def test_every_top_level_module_is_a_shim():
    """After 4.8 the repo root holds compatibility names only."""
    assert _top_level_modules() == set(MOVED)


@pytest.mark.parametrize("name", ["casa_leela", "casa_bender", "casa_stackctl", "casa_zoidberg"])
def test_a_cli_still_answers_by_its_old_name(name):
    """4.8 criterion 4: the commands operators type. --help is answered by argparse before anything is read or run."""
    out = subprocess.run([sys.executable, f"{name}.py", "--help"], cwd=ROOT, capture_output=True, text=True, timeout=60,
                         check=False, env={**os.environ, "CASA_CONFIG": str(ROOT / "config.example.yaml")})
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith(f"usage: {name}.py")


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_a_moved_entry_modules_main_block_only_calls_main(name):
    """The shim calls main() and never runs the moved module's own `if __name__ == "__main__":` block. Anything else there would
    be skipped when run through the old name: Zoidberg's logging setup was (4.8 review), so its INFO lines went nowhere. The
    block may only be `main()` or `sys.exit(main())`; set-up belongs inside main()."""
    path = ROOT / (MOVED[name].replace(".", "/") + ".py")
    blocks = [n for n in ast.parse(path.read_text()).body if isinstance(n, ast.If) and ast.unparse(n.test) == "__name__ == '__main__'"]
    assert len(blocks) == 1 and len(blocks[0].body) == 1 and not blocks[0].orelse
    assert ast.unparse(blocks[0].body[0]) in ("main()", "sys.exit(main())"), ast.unparse(blocks[0].body[0])


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_running_a_shim_runs_the_moved_module_once(name):
    """4.8 criterion 4: run as a script (what systemd, gunicorn's units and deploy.sh do), the shim calls the moved module's
    main() exactly once, and the module is loaded once, under its package name: no second copy as __main__ or by the old
    name. main() is replaced by a recorder, so nothing real runs (Boot would bring every stack up)."""
    new = MOVED[name]
    result = _fresh(f"""
import json, runpy, sys
import {new} as moved
calls = []
moved.main = lambda: calls.append(sys.argv[1:]) or 0
try:
    runpy.run_path("{name}.py", run_name="__main__")
    code = None
except SystemExit as exc:
    code = exc.code
copies = sorted(k for k, v in sys.modules.items() if getattr(v, "__file__", None) == moved.__file__)
print(json.dumps({{"calls": calls, "exit": code, "copies": copies}}))
""")
    assert result == {"calls": [[]], "exit": 0, "copies": [new]}


def test_every_moved_module_has_its_alias_and_nothing_else_is_at_the_old_path():
    for old, new in MOVED.items():
        source = (ROOT / f"{old}.py").read_text()
        tree = ast.parse(source)
        body = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
        assert len(body) == (4 if old in ENTRY_POINTS else 3), f"{old}.py should be a shim and nothing more"
        if old in ENTRY_POINTS:
            assert 'if __name__ == "__main__":\n    sys.exit(_module.main())' in source
        assert f"from {new.rsplit('.', 1)[0]} import {new.rsplit('.', 1)[1]} as _module" in source
        assert "sys.modules[__name__] = _module" in source


def test_importing_the_package_reads_no_config():
    """Criterion 6: `config` reads and validates the config file at import, and exits if it is missing. Importing the
    package and its subpackages must not get that far."""
    result = _fresh("""
import json, sys
import planet_express, planet_express.core, planet_express.integrations, planet_express.application
print(json.dumps({"config_loaded": "planet_express.core.config" in sys.modules or "config" in sys.modules}))
""", CASA_CONFIG="/nonexistent/config.yaml")
    assert result == {"config_loaded": False}
