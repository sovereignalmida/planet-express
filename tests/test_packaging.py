"""4.9: the checkout is an installable project, with console scripts and `python -m planet_express`
(docs/designs/v4.9-packaging.md). Criteria 1, 3, 4 and 6, and the checkout guard."""

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CASA_CONFIG", str(ROOT / "config.example.yaml"))

PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())

# The main() functions that exist at these paths since 4.8.0. A unit rendered by 4.9 runs one of them, so it must still start
# after `git checkout v4.8.x`. Checked against the v4.8.0 tag when this was written (As built); adding a script that targets
# anything newer breaks that rollback, which is what this list is here to stop.
IN_4_8_0 = {
    "planet_express.agents.farnsworth:main",
    "planet_express.agents.leela:main",
    "planet_express.agents.bender:main",
    "planet_express.agents.zoidberg:main",
    "planet_express.agents.hermes:main",
    "planet_express.agents.stackctl:main",
    "planet_express.agents.boot:main",
    "planet_express.web.scruffy:main",
}


def _run(args, **kw):
    env = {**os.environ, "CASA_CONFIG": str(ROOT / "config.example.yaml"), "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, *args], cwd=kw.pop("cwd", ROOT), env=env, capture_output=True, text=True,
                          check=False, timeout=60, **kw)


# -- criterion 1: the project ----------------------------------------------------------------------------------------


def test_the_project_is_declared_with_its_backend_scripts_and_extras():
    assert PYPROJECT["build-system"]["build-backend"] == "hatchling.build"
    project = PYPROJECT["project"]
    assert project["name"] == "planet-express" and project["requires-python"] == ">=3.11"
    assert project["dynamic"] == ["version"]
    assert PYPROJECT["tool"]["hatch"]["version"]["path"] == "planet_express/__init__.py"
    assert PYPROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["planet_express"]
    assert set(project["optional-dependencies"]) == {"setup", "dev"}
    assert "ruff==0.16.0" in project["optional-dependencies"]["dev"]
    assert PYPROJECT["tool"]["ruff"]["required-version"] == "==0.16.0"
    for gone in ("requirements-dev.txt", "requirements-setup.txt"):
        assert not (ROOT / gone).exists(), f"{gone} became an extra in 4.9"


def test_the_version_is_one_number_the_code_can_read_without_an_install():
    import planet_express
    assert re.fullmatch(r"\d+\.\d+\.\d+", planet_express.__version__)
    assert planet_express.__version__ == "4.11.0"


# -- criterion 3: scripts and dispatcher agree, and every target survives a rollback ----------------------------------


def test_every_console_script_is_pe_name_and_the_dispatcher_runs_the_same_target():
    from planet_express.__main__ import COMMANDS
    scripts = PYPROJECT["project"]["scripts"]
    assert scripts == {f"pe-{name}": target for name, target in COMMANDS.items()}


def test_every_script_target_existed_in_4_8_0_so_a_rollback_keeps_the_units_running():
    assert set(PYPROJECT["project"]["scripts"].values()) <= IN_4_8_0


@pytest.mark.parametrize("target", sorted(PYPROJECT["project"]["scripts"].values()))
def test_every_script_target_imports_in_a_fresh_interpreter_and_is_callable(target):
    module, function = target.split(":")
    out = _run(["-c", f"import {module} as m, json; print(json.dumps(callable(getattr(m, {function!r}))))"])
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) is True


# -- criterion 4: python -m planet_express ----------------------------------------------------------------------------


def test_dash_m_runs_a_command_with_its_own_usage_line():
    out = _run(["-m", "planet_express", "leela", "--help"])
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("usage: planet_express leela")


def test_dash_m_with_no_command_lists_every_command_and_its_console_script():
    from planet_express.__main__ import COMMANDS
    for args in ([], ["--help"]):
        out = _run(["-m", "planet_express", *args])
        assert out.returncode == 0, out.stderr
        for name in COMMANDS:
            assert re.search(rf"^\s+{name}\s+pe-{name}$", out.stdout, re.MULTILINE)


def test_dash_m_rejects_an_unknown_command_with_the_list():
    out = _run(["-m", "planet_express", "kif"])
    assert out.returncode == 2
    assert "unknown command 'kif'" in out.stderr and "pe-leela" in out.stderr


def test_dash_m_prints_the_version():
    import planet_express
    out = _run(["-m", "planet_express", "--version"])
    assert out.returncode == 0 and out.stdout.strip() == f"planet-express {planet_express.__version__}"


@pytest.mark.parametrize("name, args", [("hermes", ["state"]), ("leela", ["--status", "--x"]), ("boot", [])])
def test_a_command_runs_its_main_once_with_only_its_own_arguments(name, args):
    """main() is replaced by a recorder in the child, so nothing real runs: what reaches it is the point."""
    from planet_express.__main__ import COMMANDS
    module, function = COMMANDS[name].split(":")
    code = f"""
import importlib, json, sys
import planet_express.__main__ as dispatch
calls = []
m = importlib.import_module({module!r})
setattr(m, {function!r}, lambda: calls.append(list(sys.argv)) or 7)
rc = dispatch.main({[name, *args]!r})
print(json.dumps({{"rc": rc, "calls": calls}}))
"""
    out = _run(["-c", code])
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"rc": 7, "calls": [[f"planet_express {name}", *args]]}


# -- criterion 6: one list of dependencies ----------------------------------------------------------------------------


def test_requirements_txt_mirrors_the_project_dependencies():
    lines = [line.split("#")[0].strip() for line in (ROOT / "requirements.txt").read_text().splitlines()]
    assert [line for line in lines if line] == PYPROJECT["project"]["dependencies"]


# -- the checkout guard -----------------------------------------------------------------------------------------------


def test_the_checkout_root_is_config_repo_root():
    from planet_express import checkout
    from planet_express.core import config
    assert checkout.ROOT == config.REPO_ROOT
    assert checkout.is_checkout()


def test_a_copy_of_the_package_outside_its_checkout_refuses_to_start_and_says_how_to_install(tmp_path):
    from planet_express.checkout import require_checkout
    (tmp_path / "planet_express").mkdir()                     # site-packages: the package, no templates/ beside it
    with pytest.raises(SystemExit) as stopped:
        require_checkout(tmp_path)
    assert "pip install -e" in str(stopped.value) and str(tmp_path) in str(stopped.value)
    require_checkout()                                         # the real checkout passes


def test_the_dashboard_refuses_a_root_without_templates(tmp_path, monkeypatch):
    from planet_express.core import config
    from planet_express.web import scruffy
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    # An exception, not SystemExit: gunicorn halts on the first ("Worker failed to boot"), and re-spawns workers forever
    # on the second.
    from planet_express.checkout import NotACheckout
    with pytest.raises(NotACheckout, match="pip install -e"):
        scruffy.create_app({"PE_DASHBOARD_SECRET_KEY": "x" * 40})


# -- the MOS init script picks the command it can run -----------------------------------------------------------------


def _init_choice(tmp_path, python, preset=""):
    """Run the init script's own choice: its top-level block, then start()'s `set --` line. Returns the argv words start()
    hands to envfile_exec.py."""
    text = (ROOT / "scripts" / "casa-planetexpress.init.d").read_text()
    start = text.index("# The command to run (4.9)")
    block = text[start:text.index("\n\n", start)]
    words = next(line.strip() for line in text.splitlines() if line.strip().startswith('if [ -n "$PE_FARNSWORTH" ]; then set --'))
    script = f'PYTHON=\'{python}\'\nPE_FARNSWORTH=\'{preset}\'\n{block}\nchoose() {{\n{words}\nprintf "%s\\n" "$@"\n}}\nchoose\n'
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True).stdout
    return out.splitlines()


def test_the_mos_init_script_runs_pe_farnsworth_next_to_the_venv_python(tmp_path):
    bin_dir = tmp_path / "Planet Express" / "venv" / "bin"             # a space: each path stays one word
    bin_dir.mkdir(parents=True)
    (bin_dir / "pe-farnsworth").write_text("#!/bin/sh\n")
    (bin_dir / "pe-farnsworth").chmod(0o755)
    assert _init_choice(tmp_path, f"{bin_dir}/python") == [f"{bin_dir}/pe-farnsworth"]


def test_the_mos_init_script_falls_back_to_dash_m_before_the_venv_has_the_command(tmp_path):
    """The boot hook copies the script from the checkout on every boot, so a checkout updated before setup installed it
    into the venv must still start Core."""
    bin_dir = tmp_path / "Planet Express" / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    assert _init_choice(tmp_path, f"{bin_dir}/python") == [f"{bin_dir}/python", "-m", "planet_express", "farnsworth"]
    assert _init_choice(tmp_path, "python3") == ["python3", "-m", "planet_express", "farnsworth"]
    assert _init_choice(tmp_path, "python3", preset="/opt/my pe/pe-farnsworth") == ["/opt/my pe/pe-farnsworth"]


def test_the_mos_init_script_hands_the_command_on_quoted():
    text = (ROOT / "scripts" / "casa-planetexpress.init.d").read_text()
    assert 'envfile_exec.py "$ENV_FILE" -- "$@"' in text and "-- $PE_FARNSWORTH" not in text


# -- 4.10: the running version is visible, and the dashboard's refusals stop ---------------------------------------------


def test_core_logs_its_version_and_interpreter_once_at_start(monkeypatch, caplog):
    import logging
    import platform

    import planet_express
    from planet_express.agents import farnsworth
    monkeypatch.setattr(logging, "basicConfig", lambda **kw: None)       # no file handler in the real log dir
    monkeypatch.setattr(farnsworth.config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(farnsworth, "run_bot", lambda: None)
    monkeypatch.setattr(sys, "argv", ["pe-farnsworth"])
    with caplog.at_level(logging.INFO, logger="planetexpress.farnsworth"):
        farnsworth.main()
    starts = [r.getMessage() for r in caplog.records if "starting (Python" in r.getMessage()]
    expected = f"Planet Express {planet_express.__version__} starting (Python {platform.python_version()}, {sys.executable})"
    assert starts == [expected]


def test_status_reply_ends_its_first_line_with_the_version():
    import planet_express
    from planet_express.agents import farnsworth
    from planet_express.core.state_models import MonitorSnapshot

    class Notes:
        def __init__(self):
            self.texts = []

        def notify(self, text, *a, **kw):
            self.texts.append(text)

    notes = Notes()
    scan = MonitorSnapshot.model_validate({"timestamp": "2026-12-11T20:00:00", "containers": [], "disk": [], "services": {}})
    farnsworth._send_status_report(notes, scan, "status")
    first = notes.texts[0].split("\n", 1)[0]
    assert first.startswith("📊 *Quick Status — 2026-12-11T20:00*")
    assert first.endswith(f"· PE {farnsworth.TelegramClient.s(planet_express.__version__)}")


def test_the_planner_prompt_names_both_sudo_refusals():
    from planet_express.agents import farnsworth
    prompt = " ".join(farnsworth.PLAN_SYSTEM_PROMPT.split())
    assert ('will fail (sudo: "a password is required"; sudo-rs: "I\'m afraid I can\'t do that"; systemctl: '
            '"Interactive authentication required")') in prompt


SHORT_SECRET = {"PE_DASHBOARD_SECRET_KEY": "too-short", "PE_OPERATORS": "alice"}


def test_gunicorn_halts_on_a_dashboard_refusal_instead_of_respawning_workers():
    """The 4.9 review measured 16 workers in 8 s when create_app() raised SystemExit. An ordinary exception makes gunicorn
    report "Worker failed to boot" and exit 3, which systemd then counts against the unit's start limit."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PE_")} | SHORT_SECRET
    import signal
    proc = subprocess.Popen([sys.executable, "-m", "gunicorn", "--workers", "1", "--bind", "127.0.0.1:0",
                             "planet_express.web.scruffy:create_app()"],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)              # its own group: a timeout takes the workers down too
    try:
        _out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        pytest.fail("gunicorn kept running: the refusal did not stop it")
    assert proc.returncode == 3, err[-2000:]
    assert "Worker failed to boot" in err
    assert err.count("Booting worker") == 1
    assert "too-short" not in err


@pytest.mark.parametrize("case", ["short secret", "not a checkout"])
def test_pe_scruffy_refuses_in_one_line(case, monkeypatch, tmp_path):
    from planet_express.web import scruffy
    if case == "short secret":
        for key in [k for k in os.environ if k.startswith("PE_")]:
            monkeypatch.delenv(key)
        for key, value in SHORT_SECRET.items():
            monkeypatch.setenv(key, value)
        expected = "PE_DASHBOARD_SECRET_KEY must contain at least 32 characters"
    else:
        monkeypatch.setattr(scruffy.config, "REPO_ROOT", tmp_path)
        expected = "pip install -e"
    monkeypatch.setattr(scruffy.Flask, "run", lambda *a, **kw: pytest.fail("the server started"))
    with pytest.raises(SystemExit) as stopped:
        scruffy.main()
    assert isinstance(stopped.value.code, str) and expected in stopped.value.code


# -- 4.10.1: every worker of one gunicorn names the same build, and a restart changes it --------------------------------


def _start_gunicorn(tmp_path, log_name):
    import signal
    import time
    log = tmp_path / log_name
    env = os.environ | {"CASA_CONFIG": str(ROOT / "config.example.yaml")}
    with open(log, "w") as sink:
        proc = subprocess.Popen([sys.executable, "-m", "gunicorn", "--workers", "2", "--bind", "127.0.0.1:0",
                                 "--pythonpath", str(tmp_path), "probe_app:app"],
                                cwd=ROOT, env=env, stdout=sink, stderr=sink, start_new_session=True)
    deadline = time.time() + 30
    while time.time() < deadline:
        found = re.search(r"Listening at: http://127\.0\.0\.1:(\d+)", log.read_text())
        if found and log.read_text().count("Booting worker") >= 2:
            return proc, int(found.group(1))
        time.sleep(0.1)
    os.killpg(proc.pid, signal.SIGKILL)
    pytest.fail("gunicorn did not start: " + log.read_text()[-2000:])


def _ask(port, times):
    import urllib.request
    answers = set()
    for _ in range(times):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as reply:
            answers.add(tuple(reply.read().decode().split()))
    return answers


def test_every_gunicorn_worker_names_the_same_build_and_a_restart_changes_it(tmp_path):
    """4.10.1 review: the build is per running dashboard, not per worker. Two workers and a re-spawned worker agree (no reload
    loop), and a restart, which is what a deploy does, gives a new one (open pages reload once)."""
    import signal
    import time
    (tmp_path / "probe_app.py").write_text(
        "import os\nfrom planet_express.web.scruffy import build_id\n\n"
        "def app(environ, start_response):\n"
        "    start_response('200 OK', [('Content-Type', 'text/plain'), ('Connection', 'close')])\n"
        "    return [f'{build_id()} {os.getpid()}'.encode()]\n")
    proc, port = _start_gunicorn(tmp_path, "first.log")
    try:
        answers = _ask(port, 30)
        builds = {build for build, _pid in answers}
        assert len(builds) == 1, answers
        victim = next(iter(answers))[1]
        os.kill(int(victim), signal.SIGKILL)                       # the arbiter re-spawns it
        deadline = time.time() + 30
        while time.time() < deadline and (tmp_path / "first.log").read_text().count("Booting worker") < 3:
            time.sleep(0.1)
        later = _ask(port, 30)
        assert {build for build, _pid in later} == builds, later
        assert victim not in {pid for _build, pid in later}
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=30)
    proc, port = _start_gunicorn(tmp_path, "second.log")
    try:
        restarted = {build for build, _pid in _ask(port, 10)}
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=30)
    assert len(restarted) == 1 and restarted != builds
