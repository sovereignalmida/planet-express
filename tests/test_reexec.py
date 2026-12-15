import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def test_reexec_preserves_pid_and_environment(tmp_path):
    script = tmp_path / 'restart.py'
    script.write_text('''import os
from planet_express.core.reexec import reexec
print(os.getpid(), os.environ.get("REEXEC_TEST_MARKER", "first"))
if "REEXEC_TEST_MARKER" not in os.environ:
    os.environ["REEXEC_TEST_MARKER"] = "second"
    reexec()
''')
    env = {**os.environ, 'PYTHONPATH': str(ROOT)}
    env.pop('REEXEC_TEST_MARKER', None)
    result = subprocess.run([sys.executable, str(script)], env=env,
                            capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr
    first, second = [line.split() for line in result.stdout.splitlines()]
    assert first[0] == second[0]
    assert first[1] == 'first'
    assert second[1] == 'second'


# 4.9 (docs/designs/v4.9-packaging.md): Core starts as the console script (`venv/bin/pe-farnsworth`, run through its
# shebang) or as `python -m planet_express farnsworth`, which rewrites sys.argv for the command's own argparse. A plain
# script (how the casa_farnsworth.py shim ran before 5.0) is kept as a third form: reexec does not depend on the form. The re-exec'd process must be the same PID running the same command line in every case.
_BODY = '''import json, os, sys
from planet_express.core.reexec import reexec
print(json.dumps({"pid": os.getpid(), "orig": sys.orig_argv[1:], "argv": sys.argv[1:],
                  "pass": os.environ.get("REEXEC_TEST_MARKER", "first")}), flush=True)
if "REEXEC_TEST_MARKER" not in os.environ:
    os.environ["REEXEC_TEST_MARKER"] = "second"
    reexec()
'''


def _start_forms(tmp_path):
    script = tmp_path / "core.py"
    script.write_text(_BODY)
    console = tmp_path / "pe-core"                             # what pip writes into venv/bin: a shebang to the venv python
    console.write_text(f"#!{sys.executable}\n" + _BODY)
    console.chmod(0o755)
    package = tmp_path / "fake_pe"                             # the dispatcher's shape: -m, then sys.argv rewritten
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "__main__.py").write_text('import sys\nsys.argv = ["planet_express core", *sys.argv[2:]]\n' + _BODY)
    return {
        "script": [sys.executable, str(script), "--debug"],
        "console-script": [str(console), "--debug"],
        "dash-m": [sys.executable, "-u", "-m", "fake_pe", "core", "--debug"],
    }



@pytest.mark.parametrize("form", ["script", "console-script", "dash-m"])
def test_reexec_replays_the_command_line_core_was_started_with(tmp_path, form):
    argv = _start_forms(tmp_path)[form]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(tmp_path)])}
    env.pop("REEXEC_TEST_MARKER", None)
    result = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr
    first, second = [json.loads(line) for line in result.stdout.splitlines()]
    assert (first["pass"], second["pass"]) == ("first", "second")
    assert first["pid"] == second["pid"]
    assert first["orig"] == second["orig"] and first["argv"] == second["argv"]
    assert first["argv"][-1] == "--debug"
    if form == "dash-m":
        assert second["orig"][:4] == ["-u", "-m", "fake_pe", "core"]     # interpreter flags survive too
