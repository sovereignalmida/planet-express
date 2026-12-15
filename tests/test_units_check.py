"""5.0's units check (docs/designs/v5.0-remove-the-compatibility-names.md §4.5): a unit, drop-in or MOS init script that still
runs a removed top-level file is found, said once, and never stops Core."""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express import units
from planet_express.__main__ import main as pe_main


def _unit(root, name, body, dropin=None):
    (root / f"{name}.service").write_text(body)
    if dropin is not None:
        d = root / f"{name}.service.d"
        d.mkdir()
        (d / "override.conf").write_text(dropin)


def test_a_current_install_has_nothing_to_report(tmp_path):
    _unit(tmp_path, "casa-planetexpress", "[Service]\nExecStart=/opt/pe/venv/bin/pe-farnsworth\n")
    _unit(tmp_path, "casa-dashboard", "[Service]\nExecStart=/opt/pe/venv/bin/gunicorn "
          "'planet_express.web.scruffy:create_app()'\n")
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/opt/pe/venv/bin/pe-boot\n")
    assert units.scan(tmp_path, ()) == []


def test_a_unit_from_before_4_9_is_found(tmp_path):
    _unit(tmp_path, "casa-stacks", "[Unit]\nDescription=casa_boot.py runs at boot\n"
          "[Service]\nExecStart=/opt/pe/venv/bin/python /opt/pe/casa_boot.py\n")
    stale = units.scan(tmp_path, ())
    assert [s.what for s in stale] == ["casa_boot.py"]          # the Description line is not a command
    text = units.describe(stale)
    assert "casa-stacks.service" in text and "next reboot" in text and "pe-boot" in text


def test_a_drop_in_and_the_dashboard_factory_are_found(tmp_path):
    _unit(tmp_path, "casa-planetexpress", "[Service]\nExecStart=/opt/pe/venv/bin/pe-farnsworth\n",
          dropin="[Service]\nExecStartPre=/opt/pe/venv/bin/python /opt/pe/config.py --check\n")
    _unit(tmp_path, "casa-dashboard", "[Service]\nExecStart=/opt/pe/venv/bin/gunicorn 'casa_scruffy:create_app()'\n")
    whats = sorted(s.what for s in units.scan(tmp_path, (), "/opt/pe"))
    assert whats == ["casa_scruffy:create_app", "config.py"]


def test_package_paths_and_lookalikes_are_not_flagged(tmp_path):
    _unit(tmp_path, "casa-planetexpress", "[Service]\nExecStart=/opt/pe/venv/bin/python -m planet_express.core.config\n"
          "ExecStartPost=/opt/pe/venv/bin/python /opt/pe/scripts/my_config.py\n"
          "ExecStop=/opt/pe/venv/bin/python /opt/pe/planet_express/web/scruffy.py\n")
    assert units.scan(tmp_path, ()) == []


def test_a_mos_init_script_is_read_except_its_comments(tmp_path):
    script = tmp_path / "casa-planetexpress"
    script.write_text("#!/bin/sh\n# was: python casa_farnsworth.py\nexec /opt/pe/venv/bin/python /opt/pe/casa_farnsworth.py\n")
    stale = units.scan(tmp_path / "none", (script,))
    assert [s.what for s in stale] == ["casa_farnsworth.py"]


def test_a_missing_or_unreadable_unit_is_not_an_error(tmp_path):
    assert units.scan(tmp_path / "nowhere", (tmp_path / "no-init",)) == []


def test_the_command_exits_1_on_a_stale_unit(tmp_path, monkeypatch, capsys):
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/usr/bin/python3 /opt/pe/casa_boot.py\n")
    monkeypatch.setattr(units.scan, "__defaults__", (tmp_path, (), "/opt/pe"))
    assert pe_main(["units"]) == 1
    assert "casa_boot.py" in capsys.readouterr().out


def test_the_command_exits_0_when_clean_and_explains_itself(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(units.scan, "__defaults__", (tmp_path, (), "/opt/pe"))
    assert pe_main(["units"]) == 0
    assert pe_main(["units", "--help"]) == 0
    assert "usage: python -m planet_express units" in capsys.readouterr().out
    assert pe_main(["units", "extra"]) == 2


class _Notifier:
    def __init__(self, fail=False):
        self.sent, self.fail, self.done = [], fail, threading.Event()

    def notify(self, text):
        self.sent.append(text)
        self.done.set()
        if self.fail:
            raise RuntimeError("telegram down")


def test_core_logs_and_alerts_once_and_carries_on(tmp_path, monkeypatch, caplog):
    from planet_express.agents import farnsworth
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/usr/bin/python3 /opt/pe/casa_boot.py\n")
    monkeypatch.setattr(units.scan, "__defaults__", (tmp_path, (), "/opt/pe"))
    notifier = _Notifier(fail=True)
    with caplog.at_level(logging.WARNING):
        farnsworth._warn_about_units_running_removed_files(notifier)   # returns; a failed send is only logged
    assert notifier.done.wait(5)
    assert len(notifier.sent) == 1 and "casa_boot.py" in notifier.sent[0]
    assert "pe-&lt;name&gt;" in notifier.sent[0] and "<name>" not in notifier.sent[0]      # the notifier sends HTML
    assert any("casa_boot.py" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    for _ in range(50):                                     # the warning is logged just after notify() raises
        if any("could not send" in r.getMessage() for r in caplog.records):
            break
        threading.Event().wait(0.02)
    failed = [r for r in caplog.records if "could not send" in r.getMessage()]
    assert failed and all(r.exc_info is None for r in failed)   # a transport error can carry the bot token


def test_core_says_nothing_when_clean_or_when_the_check_breaks(tmp_path, monkeypatch):
    from planet_express.agents import farnsworth
    monkeypatch.setattr(units.scan, "__defaults__", (tmp_path, (), "/opt/pe"))
    notifier = _Notifier()
    farnsworth._warn_about_units_running_removed_files(notifier)

    def broken(*_a, **_k):
        raise PermissionError("no")
    monkeypatch.setattr(units, "scan", broken)
    farnsworth._warn_about_units_running_removed_files(notifier)
    assert notifier.sent == []


def test_a_unit_fixed_by_a_drop_in_reset_is_not_reported(tmp_path):
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/usr/bin/python3 /opt/pe/casa_boot.py\n",
          dropin="[Service]\nExecStart=\nExecStart=/opt/pe/venv/bin/pe-boot\n")
    assert units.scan(tmp_path, (), "/opt/pe") == []


def test_a_reset_followed_by_a_stale_command_is_still_reported(tmp_path):
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/opt/pe/venv/bin/pe-boot\n",
          dropin="[Service]\nExecStart=\nExecStart=/usr/bin/python3 /opt/pe/casa_boot.py\n")
    assert [s.what for s in units.scan(tmp_path, (), "/opt/pe")] == ["casa_boot.py"]


def test_continuations_exec_condition_and_dash_m_are_found(tmp_path):
    _unit(tmp_path, "casa-stacks", "[Service]\nExecStart=/opt/pe/venv/bin/python \\\n    /opt/pe/casa_boot.py\n")
    _unit(tmp_path, "casa-planetexpress", "[Service]\nExecCondition=/opt/pe/venv/bin/python -m casa_farnsworth --check\n"
          "ExecStart=/opt/pe/venv/bin/pe-farnsworth\n")
    assert sorted(s.what for s in units.scan(tmp_path, (), "/opt/pe")) == ["-m casa_farnsworth", "casa_boot.py"]


def test_a_generic_name_counts_only_where_the_removed_file_was(tmp_path):
    script = tmp_path / "casa-planetexpress"
    script.write_text('PE_HOOK=/srv/hooks/notifier.py\nexec "$PYTHON" /srv/planet_express/core/config.py\n'
                      'exec "$PYTHON" "$DAEMON_DIR/config.py"\nexec "$PYTHON" /opt/pe/state_models.py\n'
                      "cd /opt/pe && exec python3 web_auth.py\n")
    whats = [s.what for s in units.scan(tmp_path / "none", (script,), "/opt/pe")]
    assert whats == ["config.py", "state_models.py", "web_auth.py"]
