"""Backup reporting respects the configured jobs."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from planet_express.agents import farnsworth, stackctl
from planet_express.core import config


@pytest.mark.parametrize('jobs', [['weekly'], ['weekly', 'daily'], ['daily', 'weekly']])
def test_enabled_borg_jobs(monkeypatch, jobs):
    monkeypatch.setattr(config, 'BACKUP_JOBS', jobs)
    enabled = stackctl.enabled_borg_jobs()
    assert list(enabled) == jobs
    assert all(enabled[name] == stackctl.BORG_JOBS[name] for name in jobs)


def test_backup_reports_mos_provider(monkeypatch, capsys):
    """On MOS/sysvinit, check_backups() falls back gracefully."""
    monkeypatch.setattr(config, 'BACKUP_JOBS', ['weekly'])
    # Mock MOS provider
    mock_provider = Mock()
    mock_provider.__class__.__name__ = "MosHostControlProvider"
    mock_provider.is_service_running = Mock(return_value=True)
    monkeypatch.setattr(config, 'get_host_control', lambda: mock_provider)

    results = stackctl.check_backups()
    assert len(results) == 1
    assert results[0]['label'] == 'weekly'
    assert results[0]['result'] == 'running'
    assert 'N/A' in results[0]['exit_status']  # sysvinit doesn't have exit status
    assert 'N/A' in results[0]['last_run_at']  # no timer unit
    assert 'N/A' in results[0]['next_run_at']  # no timer unit


def test_backup_reports_only_enabled_jobs(monkeypatch, capsys):
    monkeypatch.setattr(config, 'BACKUP_JOBS', ['weekly'])
    # Mock systemd provider for this test
    mock_provider = Mock()
    mock_provider.__class__.__name__ = "SystemdHostControlProvider"
    monkeypatch.setattr(config, 'get_host_control', lambda: mock_provider)

    show = Mock(return_value={'Result': 'success', 'ExecMainStatus': '0'})
    monkeypatch.setattr(stackctl, '_systemctl_show', show)
    notifier = Mock()
    farnsworth._run_backups_check(notifier)
    message = notifier.notify.call_args.args[0]
    assert 'weekly' in message
    assert 'daily' not in message
    assert stackctl.cmd_backups() == 0
    output = capsys.readouterr().out
    assert 'weekly' in output
    assert 'daily' not in output
    assert {call.args[0] for call in show.call_args_list} == {
        'weekly-borg-backup.service', 'weekly-borg-backup.timer',
    }


def _systemd(monkeypatch):
    provider = Mock()
    provider.__class__.__name__ = "SystemdHostControlProvider"
    monkeypatch.setattr(config, 'get_host_control', lambda: provider)


def test_unarmed_automounts_lists_only_inactive_automount_units(monkeypatch):
    _systemd(monkeypatch)
    monkeypatch.setattr(config, 'MOUNT_UNITS', {
        'scratch.mount': '/scratch', 'casabu.automount': '/mnt/casabu', 'nfs.automount': '/nfs',
    })
    states = {'casabu.automount': 'inactive', 'nfs.automount': 'active'}
    queried = []

    def show(unit, *props):
        queried.append(unit)
        return {'ActiveState': states[unit]}

    monkeypatch.setattr(stackctl, '_systemctl_show', show)
    assert stackctl.unarmed_automounts() == ['casabu.automount']
    assert 'scratch.mount' not in queried


def test_unarmed_automounts_counts_an_unreadable_state_as_unarmed(monkeypatch):
    _systemd(monkeypatch)
    monkeypatch.setattr(config, 'MOUNT_UNITS', {'casabu.automount': '/mnt/casabu'})
    monkeypatch.setattr(stackctl, '_systemctl_show', lambda unit, *props: {})
    assert stackctl.unarmed_automounts() == ['casabu.automount']


def test_unarmed_automounts_is_empty_off_systemd(monkeypatch):
    provider = Mock()
    provider.__class__.__name__ = "MosHostControlProvider"
    monkeypatch.setattr(config, 'get_host_control', lambda: provider)
    monkeypatch.setattr(config, 'MOUNT_UNITS', {'casabu.automount': '/mnt/casabu'})
    assert stackctl.unarmed_automounts() == []
