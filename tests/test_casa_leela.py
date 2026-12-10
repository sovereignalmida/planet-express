"""
Tests for casa_leela.py's certificate discovery/parsing -- ACME is disabled on this
host (certificatesResolvers commented out in traefik.yml), so check_certs() reads the
TLS certs Traefik's file provider actually declares (~/apps/network/proxy/dynamic/*.yml)
and inspects the real cert files with openssl, same real-binary-invocation style as
tests/test_setup_wizard.py's visudo -c test.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

import scan_helpers
from docker_fakes import inspect_line
from scan_helpers import as_scan

import casa_leela
import config
from planet_express.core import docker_state
from state_models import ContainerRow


def saved(rows):
    """Typed scan rows as the snapshot saves them (docs/designs/v4.4-scan-records.md, v4.5-scan-sections.md): the dicts these
    tests always pinned."""
    return scan_helpers.saved(rows)


def _make_cert(dir_: Path, name: str, cn: str, sans: list[str], days: int = 1) -> Path:
    key = dir_ / f"{name}.key"
    crt = dir_ / f"{name}.crt"
    san_ext = "subjectAltName=" + ",".join(f"DNS:{s}" for s in sans)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-days", str(days), "-nodes",
         "-keyout", str(key), "-out", str(crt), "-subj", f"/CN={cn}", "-addext", san_ext],
        capture_output=True, text=True, check=True,
    )
    return crt


def _write_dynamic_yml(dynamic_dir: Path, name: str, cert_files: list[str]) -> None:
    entries = "\n".join(
        f'    - certFile: "/etc/traefik/certs/{c}"\n      keyFile: "/etc/traefik/certs/{c.replace(".crt", ".key")}"'
        for c in cert_files
    )
    (dynamic_dir / name).write_text(f"tls:\n  certificates:\n{entries}\n")


# ── _discover_cert_files() ──────────────────────────────────────────────────────────

def test_discover_cert_files_reads_dynamic_yml(tmp_path, monkeypatch):
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    _write_dynamic_yml(dynamic_dir, "casalan-certs.yml", ["a.crt", "b.crt"])
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    found = casa_leela._discover_cert_files()
    assert found == [certs_dir / "a.crt", certs_dir / "b.crt"]


def test_discover_cert_files_dedupes_and_ignores_other_paths(tmp_path, monkeypatch):
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (dynamic_dir / "dup1.yml").write_text(
        'tls:\n  certificates:\n'
        '    - certFile: "/etc/traefik/certs/a.crt"\n      keyFile: "/etc/traefik/certs/a.key"\n'
        '    - certFile: "/some/other/path/b.crt"\n      keyFile: "/some/other/path/b.key"\n'
    )
    (dynamic_dir / "dup2.yml").write_text(
        'tls:\n  certificates:\n'
        '    - certFile: "/etc/traefik/certs/a.crt"\n      keyFile: "/etc/traefik/certs/a.key"\n'
    )
    (dynamic_dir / "unrelated.yml").write_text("http:\n  routers: {}\n")
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    found = casa_leela._discover_cert_files()
    assert found == [certs_dir / "a.crt"]  # dedup'd, and the non-/etc/traefik/certs/ path dropped


def test_discover_cert_files_missing_dynamic_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", tmp_path / "nope")
    assert casa_leela._discover_cert_files() == []


def test_discover_cert_files_logs_warning_on_unparseable_yml(tmp_path, monkeypatch, caplog):
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    (dynamic_dir / "broken.yml").write_text("tls:\n  certificates:\n  - certFile: [unterminated\n")
    _write_dynamic_yml(dynamic_dir, "casalan-certs.yml", ["a.crt"])
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    with caplog.at_level("WARNING", logger="planetexpress.leela"):
        found = casa_leela._discover_cert_files()

    assert found == [certs_dir / "a.crt"]  # the well-formed file is still picked up
    assert any("broken.yml" in rec.message for rec in caplog.records)


# ── _parse_cert_file() ───────────────────────────────────────────────────────────────

def test_parse_cert_file_extracts_domain_sans_expiry(tmp_path):
    crt = _make_cert(tmp_path, "leaf", "wildcard.casalan.com", ["*.casalan.com"], days=400)
    result = casa_leela._parse_cert_file(crt)
    assert result["domain"] == "wildcard.casalan.com"
    assert result["sans"] == ["*.casalan.com"]
    assert result["resolver"] == "leaf"
    assert result["expires"] != "?"
    assert "error" not in result
    # A self-signed test cert's issuer == its subject, so the CN round-trips.
    assert result["issuer"] == "wildcard.casalan.com"
    assert result["status"] == "valid"
    assert result["days_remaining"] in (399, 400)  # +/-1 for wall-clock skew during the test run
    assert result["tier"] == "valid"
    assert result["days_left"] == result["days_remaining"]
    assert result["life_pct"] == 100


def test_parse_cert_file_expiry_status_tiers(tmp_path):
    critical = _make_cert(tmp_path, "critical", "soon.casalan.com", ["soon.casalan.com"], days=5)
    soon = _make_cert(tmp_path, "soon", "renew.casalan.com", ["renew.casalan.com"], days=20)
    valid = _make_cert(tmp_path, "valid", "fine.casalan.com", ["fine.casalan.com"], days=400)
    assert casa_leela._parse_cert_file(critical)["status"] == "expiring"
    assert casa_leela._parse_cert_file(soon)["status"] == "renew_soon"
    assert casa_leela._parse_cert_file(valid)["status"] == "valid"
    assert casa_leela._parse_cert_file(critical)["tier"] == "expiring"
    assert casa_leela._parse_cert_file(soon)["life_pct"] in (5, 6)


def test_cert_expiry_status_thresholds_directly():
    assert casa_leela._cert_expiry_status(None) == "valid"
    assert casa_leela._cert_expiry_status(31) == "valid"
    assert casa_leela._cert_expiry_status(30) == "renew_soon"
    assert casa_leela._cert_expiry_status(8) == "renew_soon"
    assert casa_leela._cert_expiry_status(7) == "expiring"
    assert casa_leela._cert_expiry_status(0) == "expired"
    assert casa_leela._cert_expiry_status(-1) == "expired"


def test_parse_cert_file_falls_back_to_san_when_cn_not_a_hostname(tmp_path):
    # Mirrors real Cloudflare Origin Certs: fixed non-hostname CN, real domain in SANs.
    crt = _make_cert(tmp_path, "cf-origin", "CloudFlare Origin Certificate",
                      ["*.casaalmida.com", "casaalmida.com"])
    result = casa_leela._parse_cert_file(crt)
    assert result["domain"] == "*.casaalmida.com"
    assert result["sans"] == ["*.casaalmida.com", "casaalmida.com"]


def test_dn_value_handles_openssl_rfc2253_quoting():
    # Real-world regression: this host has two openssl binaries -- a Homebrew one on
    # interactive PATHs (never quotes DN values) and /usr/bin/openssl, what
    # casa-planetexpress.service's minimal systemd PATH actually resolves to (quotes a
    # value containing a comma, e.g. Cloudflare's `O = "CloudFlare, Inc."`). The live
    # service showed a mangled issuer ('"CloudFlare' truncated at the quoted comma)
    # until this was handled -- interactive testing with the Homebrew openssl never
    # caught it because that binary doesn't quote at all.
    quoted = casa_leela._CERT_O_RE.search('issuer=C = US, O = "CloudFlare, Inc.", OU = X')
    unquoted = casa_leela._CERT_O_RE.search("issuer=C=US, O=CloudFlare, Inc., OU=X")
    assert casa_leela._dn_value(quoted) == "CloudFlare, Inc."
    assert casa_leela._dn_value(unquoted) == "CloudFlare"  # unquoted form truncates at the comma, unavoidably
    assert casa_leela._dn_value(None) is None


def test_parse_cert_file_missing_on_disk(tmp_path):
    result = casa_leela._parse_cert_file(tmp_path / "nope.crt")
    assert "error" in result
    assert "missing on disk" in result["error"]


# ── check_certs() ────────────────────────────────────────────────────────────────────

def test_check_certs_end_to_end(tmp_path, monkeypatch):
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    _make_cert(certs_dir, "wildcard.casalan.com.fullchain", "*.casalan.com", ["*.casalan.com"])
    _write_dynamic_yml(dynamic_dir, "casalan-certs.yml", ["wildcard.casalan.com.fullchain.crt"])
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    result = saved(casa_leela.check_certs())
    assert len(result) == 1
    assert result[0]["domain"] == "*.casalan.com"
    assert "error" not in result[0] and "note" not in result[0]


def test_check_certs_no_declarations_returns_note(tmp_path, monkeypatch):
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", tmp_path / "nope")
    result = saved(casa_leela.check_certs())
    assert len(result) == 1
    assert "note" in result[0]


def test_check_certs_all_declared_certs_missing_returns_error(tmp_path, monkeypatch):
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    _write_dynamic_yml(dynamic_dir, "casalan-certs.yml", ["ghost.crt"])
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    result = saved(casa_leela.check_certs())
    assert len(result) == 1
    assert "error" in result[0]
    assert result[0]["kind"] == "error"
    assert result[0]["resolver"] == "ghost"


def test_check_certs_partial_failure_keeps_good_certs_and_surfaces_bad_one(tmp_path, monkeypatch):
    # One declared cert loads fine, the other is missing on disk -- the bad one must
    # not be silently dropped just because a good one exists.
    dynamic_dir = tmp_path / "dynamic"
    dynamic_dir.mkdir()
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()
    _make_cert(certs_dir, "wildcard.casalan.com.fullchain", "*.casalan.com", ["*.casalan.com"])
    _write_dynamic_yml(dynamic_dir, "casalan-certs.yml", ["wildcard.casalan.com.fullchain.crt", "ghost.crt"])
    monkeypatch.setattr(casa_leela, "_TRAEFIK_DYNAMIC_DIR", dynamic_dir)
    monkeypatch.setattr(casa_leela, "_TRAEFIK_CERTS_HOST_DIR", certs_dir)

    result = saved(casa_leela.check_certs())
    assert len(result) == 2
    assert result[0]["domain"] == "*.casalan.com"
    assert "error" not in result[0] and "kind" not in result[0]
    assert result[1]["kind"] == "error"
    assert result[1]["resolver"] == "ghost"
    assert "missing on disk" in result[1]["error"]
    assert "domain" not in result[1]  # never smuggled through domain


# ── check_backups() ─────────────────────────────────────────────────────────────────

def _fake_service_show(cmd, timeout=30):
    # InactiveEnterTimestamp (when the oneshot last *finished*) deliberately differs from
    # the timer's last_run_at (when it last *started*, ~2h45m earlier on this host) to
    # catch a regression back to the wrong (start-time) property.
    if "daily-borg-backup.service" in cmd:
        props = "ActiveState=inactive\nResult=success\nExecMainStatus=0\nInactiveEnterTimestamp=Sat 2026-07-25 05:54:03 WEST\n"
    else:
        props = "ActiveState=inactive\nResult=success\nExecMainStatus=0\nInactiveEnterTimestamp=Sun 2026-07-19 04:10:00 WEST\n"
    return 0, props, ""


def test_check_backups_merges_service_and_timer_data(monkeypatch):
    monkeypatch.setattr(casa_leela, "_run", _fake_service_show)
    monkeypatch.setattr(casa_leela.stackctl, "check_backups", lambda: [
        {"label": "daily", "result": "success", "exit_status": "0",
         "last_run_at": "Sat 2026-07-25 03:10:09 WEST", "next_run_at": "Sun 2026-07-26 03:10:00 WEST"},
        {"label": "weekly", "result": "success", "exit_status": "0",
         "last_run_at": "Sun 2026-07-19 02:30:20 WEST", "next_run_at": "Sun 2026-07-26 02:30:00 WEST"},
    ])

    result = saved(casa_leela.check_backups())
    # "last_run" is the service's own completion time (InactiveEnterTimestamp), distinct
    # from the timer's last *trigger* (start) time -- they must not be conflated.
    assert result["daily"]["last_run"] == "Sat 2026-07-25 05:54:03 WEST"
    assert result["daily"]["last_trigger"] == "Sat 2026-07-25 03:10:09 WEST"
    assert result["daily"]["next_run"] == "Sun 2026-07-26 03:10:00 WEST"
    assert result["daily"]["cadence_hours"] == 24
    assert result["weekly"]["last_run"] == "Sun 2026-07-19 04:10:00 WEST"
    assert result["weekly"]["next_run"] == "Sun 2026-07-26 02:30:00 WEST"
    assert result["weekly"]["cadence_hours"] == 168
    # state stays in the payload (dashboard just stops leading with it) -- never dropped.
    assert result["daily"]["state"] == "inactive"


def test_check_backups_missing_timer_data_degrades_to_na(monkeypatch):
    monkeypatch.setattr(casa_leela, "_run", _fake_service_show)
    monkeypatch.setattr(casa_leela.stackctl, "check_backups", list)  # timer query failed/empty

    result = saved(casa_leela.check_backups())
    assert result["daily"]["next_run"] == "n/a"
    assert result["daily"]["last_trigger"] == "n/a"


def test_check_backups_journal_fallback_carries_failure_not_just_timestamp(monkeypatch):
    # Regression test for a Codex-flagged P2: when InactiveEnterTimestamp is wiped (empty)
    # by a daemon-reload/reboot, systemd resets Result to its default "success" too -- not
    # just the timestamp -- so blindly keeping props["Result"] here would report a job whose
    # actual last run failed as both fresh AND successful. The fallback's own verdict from
    # the journal must override it.
    def fake_show(cmd, timeout=30):
        # ActiveState/Result/ExecMainStatus all at their post-reset defaults; no
        # InactiveEnterTimestamp line at all since this boot has no invocation yet.
        return 0, "ActiveState=inactive\nResult=success\nExecMainStatus=0\n", ""

    monkeypatch.setattr(casa_leela, "_run", fake_show)
    monkeypatch.setattr(casa_leela.stackctl, "check_backups", list)
    monkeypatch.setattr(
        casa_leela, "_last_journal_completion",
        lambda unit: ("Sun 2026-07-19 04:10:00 WEST", "failed"),
    )

    result = saved(casa_leela.check_backups())
    assert result["daily"]["last_run"] == "Sun 2026-07-19 04:10:00 WEST"
    assert result["daily"]["result"] == "failed"


def test_check_backups_query_failure_does_not_trigger_journal_fallback(monkeypatch):
    # Regression test for a Codex-flagged P2: an empty InactiveEnterTimestamp is only a
    # legitimate "reboot wiped transient state" fallback trigger when the systemctl query
    # itself succeeded (rc == 0). If the query failed outright (bad unit, systemd
    # unreachable, etc.), props is empty for an unrelated reason -- falling back to the
    # journal here too would silently paper over a real query failure with a stale-but-real
    # historical result, instead of surfacing "unknown"/"n/a" the way a query failure should.
    journal_called = []

    def fake_show(cmd, timeout=30):
        return 1, "", "Failed to connect to bus: Operation not permitted"

    def fake_journal(unit):
        journal_called.append(unit)
        return "Sun 2026-07-19 04:10:00 WEST", "success"

    monkeypatch.setattr(casa_leela, "_run", fake_show)
    monkeypatch.setattr(casa_leela.stackctl, "check_backups", list)
    monkeypatch.setattr(casa_leela, "_last_journal_completion", fake_journal)

    result = saved(casa_leela.check_backups())
    assert journal_called == []
    assert result["daily"]["last_run"] == "n/a"
    assert result["daily"]["result"] == "unknown"


# ── _last_journal_completion() ──────────────────────────────────────────────────────

def _journal_line(message: str, iso_ts: str) -> str:
    # The shape `journalctl -o short-iso` emits -- what the systemd provider returns.
    return f"{iso_ts} casamediaserver systemd[1]: {message}"


def _mock_host_logs(monkeypatch, *lines: str) -> None:
    class MockProvider:
        def get_host_logs(self, unit, lines=200):
            return log_lines
    log_lines = tuple(lines)
    monkeypatch.setattr(config, "get_host_control", MockProvider)


def _systemd_shape(iso_ts: str) -> str:
    from datetime import datetime
    return datetime.fromisoformat(iso_ts).astimezone().strftime("%a %Y-%m-%d %H:%M:%S %Z")


def test_last_journal_completion_prefers_latest_success_over_older_ones(monkeypatch):
    _mock_host_logs(
        monkeypatch,
        _journal_line("Finished weekly-borg-backup.service - Weekly Borg Backup.", "2026-10-04T02:41:10+01:00"),
        _journal_line("weekly-borg-backup.service: Deactivated successfully.", "2026-10-04T02:41:10+01:00"),
        _journal_line("Finished weekly-borg-backup.service - Weekly Borg Backup.", "2026-10-11T02:47:24+01:00"),
    )
    last_run, result = casa_leela._last_journal_completion("weekly-borg-backup.service")
    assert last_run == _systemd_shape("2026-10-11T02:47:24+01:00")
    assert result == "success"


def test_last_journal_completion_reports_a_later_failure_not_an_earlier_success(monkeypatch):
    # Regression test for a Codex-flagged P2: if InactiveEnterTimestamp was wiped by a
    # daemon-reload/reboot after the *latest* run of this unit failed, the fallback must
    # not silently pick an older successful run instead -- that would misreport a broken
    # backup as healthy on the dashboard and to Hermes.
    _mock_host_logs(
        monkeypatch,
        _journal_line("Finished weekly-borg-backup.service - Weekly Borg Backup.", "2026-10-04T02:41:10+01:00"),
        _journal_line("Failed to start weekly-borg-backup.service - Weekly Borg Backup.", "2026-10-11T02:47:24+01:00"),
    )
    last_run, result = casa_leela._last_journal_completion("weekly-borg-backup.service")
    assert last_run == _systemd_shape("2026-10-11T02:47:24+01:00")
    assert result == "failed"


def test_last_journal_completion_ignores_unrelated_messages(monkeypatch):
    _mock_host_logs(
        monkeypatch,
        _journal_line("Starting weekly-borg-backup.service - Weekly Borg Backup...", "2026-10-11T00:00:00+01:00"),
        _journal_line("Some unrelated log line.", "2026-10-11T02:00:00+01:00"),
    )
    assert casa_leela._last_journal_completion("weekly-borg-backup.service") == ("", "")


def test_last_journal_completion_skips_a_line_with_no_timestamp(monkeypatch):
    # A MOS flat log line carries no parseable time; it can't vouch for when the job ran.
    _mock_host_logs(monkeypatch, "Finished weekly-borg-backup.service - Weekly Borg Backup.")
    assert casa_leela._last_journal_completion("weekly-borg-backup.service") == ("", "")


# ── check_nfs_mount_health() ────────────────────────────────────────────────────────

NFS_FIND = ["findmnt", "-n", "-l", "-t", "nfs,nfs4", "-o", "TARGET"]
NFS_INSPECT = ["docker", "inspect", "--type", "container", "--format", docker_state.INSPECT_TEMPLATE]
NFS_PS = ["docker", "ps", "-q", "--no-trunc"]


def test_check_nfs_mount_health_reports_stale_file_handle_as_high(monkeypatch):
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [("CASA_TESTAPP", "/data/files")])
    monkeypatch.setattr(
        casa_leela, "_run",
        lambda cmd, timeout=30: (0, "", "") if cmd == NFS_FIND else (1, "", "stat: cannot statx '/data/files': Stale file handle"),
    )
    results = saved(casa_leela.check_nfs_mount_health())
    assert results == [{
        "container": "CASA_TESTAPP",
        "path": "/data/files",
        "error": "stat: cannot statx '/data/files': Stale file handle",
        "alert": "HIGH", "status": "stale", "mount": None, "nfs": None,
    }]


def test_check_nfs_mount_health_reports_other_errors_as_medium(monkeypatch):
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [("CASA_TESTAPP", "/data/files")])
    monkeypatch.setattr(
        casa_leela, "_run",
        lambda cmd, timeout=30: (0, "", "") if cmd == NFS_FIND else (1, "", "Error: No such container: CASA_TESTAPP"),
    )
    results = saved(casa_leela.check_nfs_mount_health())
    assert results[0]["alert"] == "MEDIUM"


def test_check_nfs_mount_health_clean_probe_has_no_alert(monkeypatch):
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [("CASA_TESTAPP", "/data/files")])
    monkeypatch.setattr(
        casa_leela, "_run",
        lambda cmd, timeout=30: (0, "", "") if cmd == NFS_FIND else (0, "  File: /data/files\n  Size: 4096", ""),
    )
    results = saved(casa_leela.check_nfs_mount_health())
    assert results == [{"container": "CASA_TESTAPP", "path": "/data/files",
                        "mount": None, "nfs": None, "status": "ok"}]
    assert "alert" not in results[0]
    assert "error" not in results[0]


def _nfs_fake(monkeypatch, rows, probe, targets="/casamedia_nfs\n/photos"):
    ids = [str(i) for i in range(len(rows))]
    calls = []

    def run(cmd, timeout=30):
        calls.append(cmd)
        if cmd == NFS_FIND:
            return 0, targets, ""
        if cmd == NFS_PS:
            return 0, "\n".join(ids), ""
        if cmd[:6] == NFS_INSPECT:
            batch = cmd[6:]
            start = int(batch[0])
            assert batch == ids[start:start + 50]
            return 0, "\n".join(
                inspect_line(name=rows[int(i)][0], id=i, mounts=rows[int(i)][1]) for i in batch
            ), ""
        assert cmd[:2] == ["docker", "exec"]
        assert cmd[3:6] == ["timeout", "8", "stat"]
        assert len(cmd) == 7 and timeout == 10
        return probe(cmd[2], cmd[6])

    monkeypatch.setattr(casa_leela, "_run", run)
    return calls


def _bind(source, destination="/data", kind="bind"):
    return {"Type": kind, "Source": source, "Destination": destination}


def test_nfs_discovery_and_watchlist_merge(monkeypatch):
    calls = _nfs_fake(monkeypatch, [
        ("zeta", [_bind("/casamedia_nfs/media"), _bind("/casamedia_nfs/media"),
                  _bind("/casamedia_nfs/volume", "/volume", "volume")]),
        ("alpha", [_bind("/photos")]),
        ("sibling", [_bind("/casamedia_nfsx/media")]),
    ], lambda container, path: (0, "", ""))
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [
        ("zeta", "/data"), ("extra", "/other"), ("extra", "/other"),
    ])
    assert saved(casa_leela.check_nfs_mount_health()) == [
        {"container": "alpha", "path": "/data", "mount": "/photos", "nfs": "/photos", "status": "ok"},
        {"container": "extra", "path": "/other", "mount": None, "nfs": None, "status": "ok"},
        {"container": "zeta", "path": "/data", "mount": "/casamedia_nfs/media",
         "nfs": "/casamedia_nfs", "status": "ok"},
    ]
    assert len([cmd for cmd in calls if cmd[:2] == ["docker", "exec"]]) == 3


def test_nfs_inspect_chunking(monkeypatch):
    calls = _nfs_fake(monkeypatch, [(f"app{i}", []) for i in range(101)],
                      lambda *args: pytest.fail("unexpected probe"))
    assert saved(casa_leela.check_nfs_mount_health()) == []
    assert [len(cmd[6:]) for cmd in calls if cmd[:6] == NFS_INSPECT] == [50, 50, 1]


@pytest.mark.parametrize("rc,message,status,alert", [
    (0, "", "ok", None),
    (1, "stat: Stale File Handle", "stale", "HIGH"),
    (1, 'exec: "timeout": executable file not found in $PATH', "unavailable", None),
    (1, 'exec: "stat": no such file or directory', "unavailable", None),
    (1, "timeout: failed to run command ‘stat’: No such file or directory", "unavailable", None),
    (126, "permission denied", "unavailable", None),
    (127, "stat: not found", "unavailable", None),
    (1, "stat: cannot statx '/data/timeout': No such file or directory", "error", "MEDIUM"),
    (124, "", "timeout", "MEDIUM"),
    (1, "command timed out after 10s", "timeout", "MEDIUM"),
])
def test_nfs_probe_classification(monkeypatch, rc, message, status, alert):
    _nfs_fake(monkeypatch, [("app", [_bind("/photos", "/data/timeout")])],
              lambda *args: (rc, "", message))
    result, = saved(casa_leela.check_nfs_mount_health())
    assert result["status"] == status
    assert result.get("alert") == alert
    if status == "timeout":
        assert result["error"] == "probe timed out (NFS server unreachable or hung?)"
    elif rc:
        assert result["error"] == message


@pytest.mark.parametrize("failure", ["findmnt", "ps", "inspect", "exception"])
def test_nfs_discovery_failure(monkeypatch, failure):
    def run(cmd, timeout=30):
        if cmd == NFS_FIND:
            if failure == "exception":
                raise OSError("discovery unavailable")
            return (1, "", "findmnt failed") if failure == "findmnt" else (0, "/photos", "")
        if cmd == NFS_PS:
            return (1, "", "ps failed") if failure == "ps" else (0, "abc", "")
        assert cmd == NFS_INSPECT + ["abc"]
        return 1, "", "inspect failed"

    monkeypatch.setattr(casa_leela, "_run", run)
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [("extra", "/data")])
    result, = saved(casa_leela.check_nfs_mount_health())
    assert result["container"] is None and result["path"] is None
    assert result["status"] == "unknown" and result["alert"] == "MEDIUM"
    assert result["error"]


@pytest.mark.parametrize("rc", [1, 0])
def test_nfs_no_mounts_no_docker(monkeypatch, rc):
    """Real findmnt (util-linux 2.39) exits 1 with no output when nothing matches; that is "no
    NFS mounts", not a discovery failure. rc 0 with empty output is handled the same way."""
    def run(cmd, timeout=30):
        assert cmd == NFS_FIND
        return rc, "", ""
    monkeypatch.setattr(casa_leela, "_run", run)
    assert saved(casa_leela.check_nfs_mount_health()) == []


def test_nfs_no_mounts_still_probes_the_explicit_watchlist(monkeypatch):
    calls = []

    def run(cmd, timeout=30):
        calls.append(cmd)
        if cmd == NFS_FIND:
            return 1, "", ""
        return 0, "", ""
    monkeypatch.setattr(casa_leela, "_run", run)
    monkeypatch.setattr(casa_leela, "NFS_MOUNT_WATCHLIST", [("extra", "/data")])
    result, = saved(casa_leela.check_nfs_mount_health())
    assert result["status"] == "ok" and "alert" not in result
    assert ["docker", "exec", "extra", "timeout", "8", "stat", "/data"] in calls


def test_nfs_concurrency_and_stable_order(monkeypatch):
    lock = threading.Lock()
    barrier = threading.Barrier(6)
    active = maximum = 0
    finished = []

    def probe(container, path):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        barrier.wait(timeout=5)
        time.sleep((12 - int(container)) * 0.01)
        with lock:
            finished.append(container)
            active -= 1
        return 0, "", ""

    _nfs_fake(monkeypatch, [(str(i), [_bind("/photos")]) for i in reversed(range(12))], probe)
    results = saved(casa_leela.check_nfs_mount_health())
    assert 1 < maximum <= 6
    assert [r["container"] for r in results] == sorted(str(i) for i in range(12))
    assert finished != [r["container"] for r in results]


def test_nfs_hermes_forwards_only_alerts():
    import casa_hermes

    def probe(status, **more):
        return {"container": "CASA_APP", "path": f"/{status}", "mount": "/mnt/x", "nfs": "/mnt", "status": status, **more}

    entries = [probe("ok"), probe("unavailable", error="no stat"),
               probe("stale", error="Stale file handle", alert="HIGH"),
               {"container": None, "path": None, "status": "unknown", "error": "discovery failed", "alert": "MEDIUM"},
               probe("timeout", error="timed out", alert="MEDIUM"),
               probe("error", error="boom", alert="MEDIUM")]
    assert casa_hermes._slim_snapshot(as_scan(nfs_mount_health=entries))["stale_nfs_mounts"] == entries[2:]


# ── check_stack_completeness() ────────────────────────────────────────────────────

def _setup_stack_completeness(tmp_path, monkeypatch, stacks, previous=None):
    import json

    root = tmp_path / "stacks"
    for name in stacks:
        stack_dir = root / name
        stack_dir.mkdir(parents=True)
        (stack_dir / "docker-compose.yml").touch()
    snapshot = tmp_path / "latest_monitor.json"
    if previous is not None:
        snapshot.write_text(json.dumps({"stack_completeness": previous}))
    monkeypatch.setattr(casa_leela.config, "STACKS_ROOT", root)
    monkeypatch.setattr(casa_leela.config, "FORBIDDEN_STACKS", [])
    monkeypatch.setattr(casa_leela.config, "STATE_MONITOR", snapshot)
    calls = []
    # Restart policy by container name for the one-shot inspect; anything unnamed is a service.
    policies = {n: p for stack in stacks.values() for n, p in stack.get("policies", {}).items()}
    # A container's com.docker.compose.depends_on label, by name.
    waits = {n: w for stack in stacks.values() for n, w in stack.get("waits", {}).items()}

    def fake_run(cmd: str | list, timeout: int = 30, env: dict | None = None):
        assert isinstance(cmd, list)
        calls.append(cmd)
        if cmd[:2] == ["docker", "inspect"]:
            if policies.get("__fail__"):
                return 1, "", "inspect failed"
            names = cmd[6:]
            return 0, "\n".join(inspect_line(name=n, id=n, restart_policy=policies.get(n, "unless-stopped"),
                                             depends_on=waits.get(n))
                                for n in names), ""
        name = Path(cmd[3]).parent.name
        prefix = ["docker", "compose", "-f", str(root / name / "docker-compose.yml")]
        stack = stacks[name]
        if cmd[4:] == ["config", "--services"]:
            assert cmd == prefix + ["config", "--services"]
            return stack["discovery"]
        if cmd[4:] == ["ps", "-a", "--format", "json"]:
            assert cmd == prefix + ["ps", "-a", "--format", "json"]
            if "ps" in stack:
                return stack["ps"]
            containers = [
                c if isinstance(c, dict) else
                {"Service": c[0], "Name": c[0], "State": c[1], "ExitCode": 0}
                for c in stack["containers"]
            ]
            output = (json.dumps(containers) if stack.get("json_array") else
                      "\n".join(json.dumps(c) for c in containers))
            return 0, output, ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(casa_leela, "_run", fake_run)
    return calls


def test_stack_completeness_complete(tmp_path, monkeypatch):
    """A stack with every expected service present has no alert."""
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web\ndb", ""),
                "containers": [("web", "running"), ("db", "running")]},
    })
    result = saved(casa_leela.check_stack_completeness())
    assert result == [{"stack": "app", "expected_count": 2, "present_count": 2,
                       "missing_services": [], "status": "complete",
                       "services": {name: {"status": "healthy", "state": "running",
                                           "container": name}
                                    for name in ("web", "db")}}]
    assert "alert" not in result[0]
    compose = tmp_path / "stacks" / "app" / "docker-compose.yml"
    assert calls == [
        ["docker", "compose", "-f", str(compose), "config", "--services"],
        ["docker", "compose", "-f", str(compose), "ps", "-a", "--format", "json"],
    ]


def test_stack_completeness_all_missing_without_history(tmp_path, monkeypatch):
    """Without history, a fully missing stack is CRITICAL."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web\ndb", ""), "containers": []},
    })
    assert saved(casa_leela.check_stack_completeness()) == [
        {"stack": "app", "expected_count": 2, "present_count": 0,
         "missing_services": ["web", "db"], "alert": "CRITICAL", "status": "incomplete",
         "services": {name: {"status": "failing", "state": "absent"}
                      for name in ("web", "db")}},
    ]


def test_stack_completeness_some_missing_without_history(tmp_path, monkeypatch):
    """Without history, a partially missing stack is HIGH."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web\ndb", ""), "containers": [("db", "running")]},
    })
    assert saved(casa_leela.check_stack_completeness()) == [
        {"stack": "app", "expected_count": 2, "present_count": 1,
         "missing_services": ["web"], "alert": "HIGH", "status": "incomplete",
         "services": {"web": {"status": "failing", "state": "absent"},
                      "db": {"status": "healthy", "state": "running", "container": "db"}}},
    ]


def test_stack_completeness_previously_complete_stays_urgent(tmp_path, monkeypatch):
    """Complete history does not downgrade new total or partial losses."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "all": {"discovery": (0, "web\ndb", ""), "containers": []},
        "some": {"discovery": (0, "web\ndb", ""), "containers": [("db", "running")]},
    }, previous=[
        {"stack": name, "expected_count": 2, "present_count": 2, "missing_services": []}
        for name in ("all", "some")
    ])
    results = {entry["stack"]: entry for entry in saved(casa_leela.check_stack_completeness())}
    assert results["all"]["alert"] == "CRITICAL"
    assert results["some"]["alert"] == "HIGH"


def test_stack_completeness_already_incomplete_keeps_worsening_urgent(tmp_path, monkeypatch):
    """Only unchanged failures are downgraded; newly failing services stay urgent."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        name: {"discovery": (0, "web\ndb\nworker\ncache", ""), "containers": containers}
        for name, containers in {
            "all": [], "some": [("db", "running")],
            "same": [("db", "running"), ("worker", "running"), ("cache", "running")],
        }.items()
    }, previous=[
        {"stack": name, "expected_count": 4, "present_count": 3,
         "missing_services": ["web"], "alert": "HIGH"}
        for name in ("all", "some", "same")
    ])
    results = {entry["stack"]: entry for entry in saved(casa_leela.check_stack_completeness())}
    assert results["all"]["missing_services"] == ["web", "db", "worker", "cache"]
    assert results["some"]["missing_services"] == ["web", "worker", "cache"]
    assert results["same"]["missing_services"] == ["web"]
    assert results["all"]["alert"] == "CRITICAL"
    assert results["some"]["alert"] == "HIGH"
    assert results["same"]["alert"] == "LOW"


def test_stack_completeness_discovery_failure_reports_unknown(tmp_path, monkeypatch, caplog):
    """Empty or failed discovery retains the unreadable stacks."""
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "empty": {"discovery": (0, "", "")},
        "failed": {"discovery": (1, "", "compose failed")},
        "good": {"discovery": (0, "web", ""), "containers": [("web", "running")]},
    })
    with caplog.at_level("WARNING", logger="planetexpress.leela"):
        results = saved(casa_leela.check_stack_completeness())
    by_name = {entry["stack"]: entry for entry in results}
    for name in ("empty", "failed"):
        assert by_name[name] == {
            "stack": name, "status": "unknown", "alert": "MEDIUM",
            "error": "compose failed" if name == "failed" else "Compose returned no services",
            "missing_services": [], "services": {},
        }
    assert by_name["good"] == {
        "stack": "good", "expected_count": 1, "present_count": 1,
        "missing_services": [], "status": "complete",
        "services": {"web": {"status": "healthy", "state": "running", "container": "web"}},
    }
    for name in ("empty", "failed"):
        assert any(rec.levelname == "WARNING" and
                   f"Could not determine services for stack {name}:" in rec.message
                   for rec in caplog.records)
    assert len(calls) == 4
    assert len([cmd for cmd in calls if cmd[4:] == ["config", "--services"]]) == 3
    assert [cmd for cmd in calls if cmd[4:] == ["ps", "-a", "--format", "json"]] == [
        ["docker", "compose", "-f", str(tmp_path / "stacks/good/docker-compose.yml"),
         "ps", "-a", "--format", "json"],
    ]


def test_stack_completeness_all_exited_is_critical(tmp_path, monkeypatch):
    """Exited containers fail every service even when the exit code is zero, when their restart
    policy would have restarted a clean exit (here the fixture's default, unless-stopped)."""
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web\ndb", ""),
                "containers": [("web", "exited"), ("db", "exited")]},
    })
    results = saved(casa_leela.check_stack_completeness())
    assert results == [{
        "stack": "app", "status": "incomplete", "expected_count": 2, "present_count": 0,
        "missing_services": ["web", "db"], "alert": "CRITICAL",
        "services": {name: {"status": "failing", "state": "exited(0)", "container": name}
                     for name in ("web", "db")},
    }]
    assert len(calls) == 3
    assert calls[1][4:] == ["ps", "-a", "--format", "json"]
    assert calls[2][:2] == ["docker", "inspect"] and calls[2][6:] == ["web", "db"]


def test_stack_completeness_restart_no_without_a_waiter_is_still_failing(tmp_path, monkeypatch):
    """Most services on a casa_boot host run with restart "no"; a clean stop of one is down."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "network": {"discovery": (0, "traefik\nadguard", ""), "policies": {"traefik": "no"},
                    "containers": [("traefik", "exited"), ("adguard", "running")]},
    })
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["missing_services"] == ["traefik"]


def test_stack_completeness_finished_one_shot_is_healthy(tmp_path, monkeypatch):
    """bondery (2026-11-30): a migrate job that exited 0 with restart "no" is done, not missing."""
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "api\nmigrate\nbuckets", ""),
                "policies": {"migrate": "no", "buckets": "on-failure"},
                "waits": {"api": "migrate:service_completed_successfully:false,"
                                 "buckets:service_completed_successfully:false,db:service_healthy:false"},
                "containers": [("api", "running"), ("migrate", "exited"), ("buckets", "exited")]},
    })
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["status"] == "complete" and "alert" not in entry
    assert entry["services"]["migrate"] == {
        "status": "healthy", "state": "exited(0), finished one-shot", "container": "migrate"}
    assert entry["services"]["buckets"]["status"] == "healthy"
    assert next(c for c in calls if c[:2] == ["docker", "inspect"])[6:] == ["api", "migrate", "buckets"]


def test_stack_completeness_one_shot_that_failed_or_stopped_service_still_fails(tmp_path, monkeypatch):
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "migrate\nweb", ""), "policies": {"migrate": "no"},
                "waits": {"web": "migrate:service_completed_successfully:false"},
                "containers": [{"Service": "migrate", "Name": "migrate", "State": "exited", "ExitCode": 1},
                               ("web", "exited")]},
    })
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["missing_services"] == ["migrate", "web"]


def test_stack_completeness_unreadable_restart_policy_is_not_a_one_shot(tmp_path, monkeypatch, caplog):
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "migrate\napi", ""), "policies": {"migrate": "no", "__fail__": "1"},
                "waits": {"api": "migrate:service_completed_successfully:false"},
                "containers": [("migrate", "exited"), ("api", "running")]},
    })
    with caplog.at_level("WARNING", logger="planetexpress.leela"):
        entry, = saved(casa_leela.check_stack_completeness())
    assert entry["missing_services"] == ["migrate"]
    assert any("Could not read restart policies" in rec.message for rec in caplog.records)


def test_stack_completeness_running_only_stack_does_not_inspect(tmp_path, monkeypatch):
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web", ""),
                "containers": [("web", "running"),
                               {"Service": "web", "Name": "web2", "State": "exited", "ExitCode": 137}]},
    })
    saved(casa_leela.check_stack_completeness())
    assert not [c for c in calls if c[:2] == ["docker", "inspect"]]


def test_stack_completeness_malformed_history_stays_urgent(tmp_path, monkeypatch, caplog):
    """Malformed snapshot JSON warns and falls back to no-history severities."""
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "all": {"discovery": (0, "web\ndb", ""), "containers": []},
        "some": {"discovery": (0, "web\ndb", ""), "containers": [("db", "running")]},
    })
    casa_leela.config.STATE_MONITOR.write_text('{"stack_completeness": [')
    with caplog.at_level("WARNING", logger="planetexpress.leela"):
        results = {entry["stack"]: entry for entry in saved(casa_leela.check_stack_completeness())}
    assert results["all"]["alert"] == "CRITICAL"
    assert results["some"]["alert"] == "HIGH"
    assert any(rec.levelname == "WARNING" and
               "Could not load previous snapshot for stack-completeness comparison" in rec.message
               for rec in caplog.records)


def test_stack_completeness_service_observations(tmp_path, monkeypatch):
    cases = [
        ({"State": "exited", "ExitCode": 1}, "failing", "exited(1)", "HIGH"),
        ({"State": "running", "Health": "unhealthy"}, "failing", "running(unhealthy)", "HIGH"),
        ({"State": "running", "Health": "starting"}, "unknown", "running(starting)", None),
        ({"State": "running", "Health": "healthy"}, "healthy", "running(healthy)", None),
        ({"State": "exited", "ExitCode": 0, "Name": "intentional"},
         "healthy", "exited(0)", None),
    ]
    monkeypatch.setattr(casa_leela.config, "PAUSED_CONTAINERS", ["intentional"])
    for index, (container, status, state, alert) in enumerate(cases):
        _setup_stack_completeness(tmp_path / str(index), monkeypatch, {
            "app with spaces": {"discovery": (0, "web\ndb", ""), "containers": [
                {"Service": "web", "Name": "web", **container}, ("db", "running"),
            ]},
        })
        entry, = saved(casa_leela.check_stack_completeness())
        assert entry["services"]["web"] == {"status": status, "state": state,
                                            "container": container.get("Name", "web")}
        assert entry.get("alert") == alert
        assert entry["status"] == ("incomplete" if alert else "complete")
        assert entry["missing_services"] == (["web"] if alert else [])
        assert entry["present_count"] == (1 if alert else 2)


def test_stack_completeness_replicas_order_and_json_formats(tmp_path, monkeypatch):
    results = []
    for json_array in (False, True):
        _setup_stack_completeness(tmp_path / str(json_array), monkeypatch, {
            "app": {"discovery": (0, "worker\nweb\ncache\ndb", ""),
                    "json_array": json_array, "containers": [
                        ("db", "running"), ("web", "running"), ("worker", "running"),
                        {"Service": "web", "State": "running", "Health": "starting"},
                        {"Service": "worker", "State": "running", "Health": "starting"},
                        {"Service": "worker", "State": "exited", "ExitCode": 1},
                    ]},
        })
        entry, = saved(casa_leela.check_stack_completeness())
        assert list(entry["services"]) == ["worker", "web", "cache", "db"]
        assert entry["missing_services"] == ["worker", "cache"]
        assert entry["services"]["worker"] == {
            "status": "failing", "state": "running, running(starting), exited(1)",
        }
        assert entry["services"]["web"] == {
            "status": "unknown", "state": "running, running(starting)",
        }   # two containers behind it: no single container, so no "container" key
        assert entry["services"]["db"]["container"] == "db"
        assert entry["alert"] == "HIGH"
        results.append(entry)
    assert results[0] == results[1]


def test_stack_completeness_ps_errors_are_unknown(tmp_path, monkeypatch, caplog):
    for index, ps in enumerate([(1, "", "failure" * 100), (0, "not json", ""),
                                (0, '{"Service":"web"}\ninvalid', ""),
                                (0, '[null]', '')]):
        _setup_stack_completeness(tmp_path / str(index), monkeypatch, {
            "app": {"discovery": (0, "web", ""), "ps": ps},
        })
        entry, = saved(casa_leela.check_stack_completeness())
        assert entry["status"] == "unknown"
        assert entry["alert"] == "MEDIUM"
        assert entry["services"] == {}
        assert entry["missing_services"] == []
        assert 0 < len(entry["error"]) <= 300
        assert "expected_count" not in entry
        assert "present_count" not in entry
        if ps[0]:
            assert entry["error"] == ps[2][:300]
    assert "Could not determine containers for stack app:" in caplog.text


def test_stack_completeness_failed_discovery_with_stdout(tmp_path, monkeypatch):
    calls = _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (1, "web", "discovery failed")},
    })
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["status"] == "unknown"
    assert entry["error"] == "discovery failed"
    assert entry["alert"] == "MEDIUM"
    assert len(calls) == 1


def test_stack_completeness_unknown_history_stays_urgent(tmp_path, monkeypatch):
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web", ""), "containers": []},
    }, previous=[{"stack": "app", "status": "unknown", "missing_services": ["web"]}])
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["alert"] == "CRITICAL"


def test_stack_completeness_improving_history_is_low(tmp_path, monkeypatch):
    _setup_stack_completeness(tmp_path, monkeypatch, {
        "app": {"discovery": (0, "web\ndb", ""), "containers": [("db", "running")]},
    }, previous=[{"stack": "app", "status": "incomplete", "missing_services": ["web", "db"]}])
    entry, = saved(casa_leela.check_stack_completeness())
    assert entry["missing_services"] == ["web"]
    assert entry["alert"] == "LOW"


def test_check_backups_only_queries_enabled_jobs(monkeypatch):
    import shlex

    monkeypatch.setattr(casa_leela.stackctl.config, 'BACKUP_JOBS', ['weekly'])
    commands = []

    def fake_run(cmd, timeout=30):
        commands.append(shlex.split(cmd) if isinstance(cmd, str) else cmd)
        return _fake_service_show(cmd, timeout)

    queried_units = []

    def fake_show(unit, *props):
        queried_units.append(unit)
        return {}

    monkeypatch.setattr(casa_leela, '_run', fake_run)
    monkeypatch.setattr(casa_leela.stackctl, '_systemctl_show', fake_show)
    result = saved(casa_leela.check_backups())
    assert list(result) == ['weekly']
    assert result['weekly']['cadence_hours'] == 168
    assert len(commands) == 1
    assert commands[0][:3] == ['systemctl', 'show', 'weekly-borg-backup.service']
    assert all('daily-borg-backup' not in arg for cmd in commands for arg in cmd)
    assert queried_units == ['weekly-borg-backup.service', 'weekly-borg-backup.timer']

def test_the_last_container_in_the_restart_inspect_keeps_its_restart_count(monkeypatch):
    """docker inspect's output is stripped before splitting, so a trailing field that is empty
    on the last line used to make that line one field short -- it was skipped, and the
    container lost its RestartCount and with it crash-loop detection. The address field that
    caused it is gone, but the parser still has to hold for the last line."""
    ps_lines = "\n".join(
        f'{{"id":"{name.lower()}","name":"{name}","status":"{status}","image":"img"}}' 
        for name, status in (("CASA_OK", "Up 2 days"), ("CASA_CRASHY", "Restarting (1) 3s ago"))
    )
    restart = [
        inspect_line(name="CASA_OK", restart_count=0, status="running", started_at="2026-09-25T10:00:00Z"),
        inspect_line(name="CASA_CRASHY", restart_count=7, status="restarting", started_at="2026-09-25T10:00:00Z"),
    ]

    def fake_run(cmd, timeout=None):
        if isinstance(cmd, list) and cmd[:2] == ["docker", "inspect"]:
            return 0, "\n".join(restart) + "\n", ""
        return 0, ps_lines + "\n", ""

    monkeypatch.setattr(casa_leela, "_run", fake_run)
    by_name = {c["name"]: c for c in saved(casa_leela.check_containers())}
    assert by_name["CASA_CRASHY"]["restart_count"] == 7
    assert by_name["CASA_CRASHY"].get("crash_looping") is True
    assert by_name["CASA_OK"]["restart_count"] == 0


# ── crash-looping is restarting NOW, not Docker's lifetime RestartCount (2026-11-18) ──────────────

def _scan_one(tmp_path, monkeypatch, *, restarts, uptime_s=None, state="running", cid="abc123", previous=None,
              status=None, health="healthy"):
    """check_containers for one container. `previous`: the last snapshot's containers (None: no snapshot at all;
    a str: written as-is, to test a malformed one)."""
    from datetime import datetime, timedelta, timezone
    snapshot = tmp_path / "monitor.json"
    if isinstance(previous, str):
        snapshot.write_text(previous)
    elif previous is not None:
        snapshot.write_text(json.dumps({"containers": previous}))
    monkeypatch.setattr(casa_leela.config, "STATE_MONITOR", snapshot)
    started = (datetime.now(timezone.utc) - timedelta(seconds=uptime_s or 0)).isoformat().replace("+00:00", "Z")
    if status is None:
        status = f"Up 5 minutes ({health})" if state == "running" else "Restarting (1) 3 seconds ago"
    ps = json.dumps({"name": "CASA_APP", "id": cid, "status": status, "image": "img"})
    inspect = inspect_line(name="CASA_APP", restart_count=restarts, status=state, started_at=started)

    def fake_run(cmd, timeout=None):
        if isinstance(cmd, list) and cmd[:2] == ["docker", "inspect"]:
            return 0, inspect + "\n", ""
        return 0, ps + "\n", ""
    monkeypatch.setattr(casa_leela, "_run", fake_run)
    (c,) = saved(casa_leela.check_containers())
    return c


def test_a_high_lifetime_count_with_no_new_restarts_is_not_crash_looping(tmp_path, monkeypatch):
    c = _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=1800,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 60}])
    assert not c.get("crash_looping") and "issue" not in c
    assert c["restart_count"] == 60 and c["restarts_since_last_scan"] == 0     # kept, as information


def test_three_restarts_since_the_last_scan_is_crash_looping(tmp_path, monkeypatch):
    c = _scan_one(tmp_path, monkeypatch, restarts=63, uptime_s=300,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 60}])
    assert c["crash_looping"] is True and c["restarts_since_last_scan"] == 3
    assert c["issue"].startswith("crash-looping (restarted 3x since the last scan, 63 lifetime)")


def test_two_restarts_since_the_last_scan_with_a_long_uptime_is_not(tmp_path, monkeypatch):
    c = _scan_one(tmp_path, monkeypatch, restarts=62, uptime_s=3600,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 60}])
    assert not c.get("crash_looping")


def test_a_loop_slower_than_the_scans_is_still_caught_while_it_is_young(tmp_path, monkeypatch):
    """Restarting every 4 minutes with scans 10 minutes apart: 2 per scan, up 60-240s (code review)."""
    c = _scan_one(tmp_path, monkeypatch, restarts=62, uptime_s=200,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 60}])
    assert c["crash_looping"] is True
    # young but with no restart since the last scan: it was started by hand or recreated in place, not looping
    c = _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=200,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 60}])
    assert not c.get("crash_looping")


def test_a_container_docker_says_is_restarting_is_crash_looping(tmp_path, monkeypatch):
    c = _scan_one(tmp_path, monkeypatch, restarts=1, state="restarting",
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 1}])
    assert c["crash_looping"] is True and c["issue"].startswith("crash-looping (restarting now")


def test_one_restart_and_a_very_short_uptime_is_crash_looping_as_before(tmp_path, monkeypatch):
    c = _scan_one(tmp_path, monkeypatch, restarts=1, uptime_s=30,
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 1}])
    assert c["crash_looping"] is True


@pytest.mark.parametrize("previous", [
    [{"name": "CASA_APP", "id": "OTHER", "restart_count": 0}],        # recreated: a new container ID
    [{"name": "CASA_APP", "id": "abc123", "restart_count": 90}],      # recreated: the count went down
])
def test_a_recreated_container_is_rebaselined_not_flagged(tmp_path, monkeypatch, previous):
    c = _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=7200, previous=previous)
    assert c["restarts_since_last_scan"] is None and not c.get("crash_looping")


@pytest.mark.parametrize("uptime_s, looping", [(7200, False), (120, True)])
def test_with_no_previous_snapshot_a_high_count_counts_only_while_young(tmp_path, monkeypatch, uptime_s, looping):
    c = _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=uptime_s, previous=None)
    assert c["restarts_since_last_scan"] is None and bool(c.get("crash_looping")) is looping


@pytest.mark.parametrize("previous", ["{not json", '["a list"]', json.dumps({"containers": "nope"}),
                                      json.dumps({"containers": [{"name": "CASA_APP", "id": None, "restart_count": "60"}]}),
                                      json.dumps({"containers": [{"name": "CASA_APP", "id": "abc123", "restart_count": True}]})])
def test_a_missing_or_malformed_previous_snapshot_falls_back_to_the_no_baseline_rule(tmp_path, monkeypatch, previous):
    assert not _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=7200, previous=previous).get("crash_looping")
    assert _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=120, previous=previous)["crash_looping"] is True


def test_a_failed_inspect_is_never_a_baseline(tmp_path, monkeypatch):
    """Codex: a failed inspect used to save count 0 with a valid ID, so the next good scan saw every historical restart
    as "since the last scan"."""
    snapshot = tmp_path / "monitor.json"
    monkeypatch.setattr(casa_leela.config, "STATE_MONITOR", snapshot)
    ps = json.dumps({"name": "CASA_APP", "id": "abc123", "status": "Up 2 days (healthy)", "image": "img"})
    monkeypatch.setattr(casa_leela, "_run", lambda cmd, timeout=None: (1, "", "inspect timeout")
                        if cmd[:2] == ["docker", "inspect"] else (0, ps + "\n", ""))
    first = saved(casa_leela.check_containers())
    assert first[0]["restart_count_read"] is False and first[0]["restarts_since_last_scan"] is None
    c = _scan_one(tmp_path, monkeypatch, restarts=60, uptime_s=2 * 86400, previous=first)
    assert c["restarts_since_last_scan"] is None and not c.get("crash_looping")


def test_the_scan_records_the_container_id_for_the_next_baseline(tmp_path, monkeypatch):
    assert _scan_one(tmp_path, monkeypatch, restarts=0, uptime_s=7200)["id"] == "abc123"


def test_a_healthy_container_with_a_high_lifetime_count_is_online_and_never_blocks_a_prune(tmp_path, monkeypatch):
    import casa_farnsworth
    import dashboard_data
    c = _scan_one(tmp_path, monkeypatch, restarts=92, uptime_s=1800, status="Up 30 minutes (healthy)",
                  previous=[{"name": "CASA_APP", "id": "abc123", "restart_count": 92}])
    assert dashboard_data._container_state(ContainerRow(**c), None) == "online"     # the dashboard reads the saved row
    assert not casa_farnsworth._container_blocks_prune(ContainerRow(**c))


def test_a_journalctl_offset_without_a_colon_is_read(monkeypatch):
    # `journalctl -o short-iso` writes +0100; Python before 3.11 only parses +01:00
    _mock_host_logs(monkeypatch, _journal_line("Finished casa-borg.service - borg.", "2026-10-04T02:41:10+0100"))
    when, result = casa_leela._last_journal_completion("casa-borg.service")
    assert result == "success" and when


def test_check_system_does_not_count_pes_own_sudo_refusal_probe(monkeypatch):
    import os
    import pwd
    ME = pwd.getpwuid(os.geteuid()).pw_name
    # rc14.7.2: the launcher preflight's refused `sudo pe-launch --x` is PE checking itself, not a host error.
    journal = "\n".join([
        (f"Nov 09 18:27:46 h sudo[3505377]: {ME} : a password is required ; PWD=/x ; USER=root ; "
        "COMMAND=/usr/libexec/planetexpress/pe-launch --x"),
        ("Nov 09 18:28:00 h sudo[3505378]: pe-s200001 : a password is required ; PWD=/x ; USER=root ; "
        "COMMAND=/usr/libexec/planetexpress/pe-launch --x"),
        "Nov 09 18:30:00 h kernel: EXT4-fs error (device sdb2): something real",
        "Nov 09 18:31:00 h sudo[1]: bob : a password is required ; PWD=/x ; USER=root ; COMMAND=/usr/bin/rm -rf /",
    ])

    def fake_run(cmd, *a, **kw):
        return (0, journal, "") if cmd.startswith("journalctl") else (0, "", "")
    monkeypatch.setattr(casa_leela, "_run", fake_run)
    out = saved(casa_leela.check_system())
    assert out["recent_error_count"] == 3                           # anyone else asking for it still counts
    assert sum("pe-launch" in e for e in out["recent_errors"]) == 1 and "pe-s200001" in "".join(out["recent_errors"])


# ── a finished one-shot is done, not down (2026-11-30) ──────────────────────────────────────────

def _scan_stopped(monkeypatch, *, exit_code, policy, status="Exited (0) 12 minutes ago", paused=(),
                  waiter_project="app", waits="job:service_completed_successfully:false"):
    """CASA_JOB (service `job`, project `app`) stopped, and CASA_API running in `waiter_project` with `waits` as its
    com.docker.compose.depends_on label."""
    ps = "\n".join(json.dumps({"name": n, "id": n, "status": st, "image": "img"})
                   for n, st in (("CASA_JOB", status), ("CASA_API", "Up 2 hours")))
    inspect = "\n".join((
        inspect_line(name="CASA_JOB", status="exited", exit_code=exit_code, restart_policy=policy,
                     project="app", service="job"),
        inspect_line(name="CASA_API", id="b" * 64, restart_policy="no", project=waiter_project, service="api",
                     depends_on=None if waits == "-" else waits),
    ))
    monkeypatch.setattr(casa_leela.config, "PAUSED_CONTAINERS", list(paused))

    def fake_run(cmd, timeout=None):
        if isinstance(cmd, list) and cmd[:2] == ["docker", "inspect"]:
            return 0, inspect + "\n", ""
        return 0, ps + "\n", ""
    monkeypatch.setattr(casa_leela, "_run", fake_run)
    by_name = {c["name"]: c for c in saved(casa_leela.check_containers())}
    assert "issue" not in by_name["CASA_API"]
    return by_name["CASA_JOB"]


def test_check_containers_finished_one_shot_has_no_issue(monkeypatch):
    for policy in ("no", "on-failure"):
        c = _scan_stopped(monkeypatch, exit_code=0, policy=policy)
        assert "issue" not in c and c["finished_one_shot"] is True


def test_check_containers_clean_exit_under_a_restarting_policy_is_still_down(monkeypatch):
    for policy in ("unless-stopped", "always"):
        c = _scan_stopped(monkeypatch, exit_code=0, policy=policy)
        assert c["issue"].startswith("not running") and "finished_one_shot" not in c
    c = _scan_stopped(monkeypatch, exit_code=1, policy="no", status="Exited (1) 1 minute ago")
    assert c["issue"].startswith("not running") and "finished_one_shot" not in c


def test_check_containers_restart_no_with_nothing_waiting_is_still_down(monkeypatch):
    """Restart "no" is how casa_boot-started services run (Traefik, AdGuard ...): a clean stop is still down."""
    for project, waits in (("app", "-"), ("app", "job:service_started:false"),
                           ("other", "job:service_completed_successfully:false")):
        c = _scan_stopped(monkeypatch, exit_code=0, policy="no", waiter_project=project, waits=waits)
        assert c["issue"].startswith("not running") and "finished_one_shot" not in c


def test_check_containers_unread_inspect_never_excuses_a_stopped_container(monkeypatch):
    ps = json.dumps({"name": "CASA_JOB", "id": "abc123", "status": "Exited (0) 1 minute ago", "image": "img"})

    def fake_run(cmd, timeout=None):
        if isinstance(cmd, list) and cmd[:2] == ["docker", "inspect"]:
            return 1, "", "daemon unavailable"
        return 0, ps + "\n", ""
    monkeypatch.setattr(casa_leela, "_run", fake_run)
    (c,) = saved(casa_leela.check_containers())
    assert c["issue"].startswith("not running")


def test_stack_completeness_partial_inspect_still_reads_what_came_back(tmp_path, monkeypatch, caplog):
    """docker inspect exits 1 when one name vanished between ps and inspect, but prints the rest (code review)."""
    import json as _json
    root = tmp_path / "stacks"
    (root / "app").mkdir(parents=True)
    (root / "app" / "docker-compose.yml").touch()
    monkeypatch.setattr(casa_leela.config, "STACKS_ROOT", root)
    monkeypatch.setattr(casa_leela.config, "FORBIDDEN_STACKS", [])
    monkeypatch.setattr(casa_leela.config, "STATE_MONITOR", tmp_path / "none.json")
    ps = "\n".join(_json.dumps(c) for c in (
        {"Service": "api", "Name": "api", "State": "running"},
        {"Service": "migrate", "Name": "migrate", "State": "exited", "ExitCode": 0},
        {"Service": "gone", "Name": "gone", "State": "exited", "ExitCode": 0},
    ))

    def fake_run(cmd, timeout=30, env=None):
        if cmd[:2] == ["docker", "inspect"]:
            return 1, "\n".join((
                inspect_line(name="api", id="api", restart_policy="unless-stopped",
                             depends_on="migrate:service_completed_successfully:false,"
                                        "gone:service_completed_successfully:false"),
                inspect_line(name="migrate", id="migrate", restart_policy="no"))), "No such object: gone"
        if cmd[4:] == ["config", "--services"]:
            return 0, "api\nmigrate\ngone", ""
        return 0, ps, ""
    monkeypatch.setattr(casa_leela, "_run", fake_run)
    with caplog.at_level("WARNING", logger="planetexpress.leela"):
        entry, = saved(casa_leela.check_stack_completeness())
    assert entry["services"]["migrate"]["status"] == "healthy"
    assert entry["missing_services"] == ["gone"]
    assert any("Could not read restart policies" in rec.message for rec in caplog.records)


def test_an_unreadable_restart_count_is_never_a_baseline(tmp_path, monkeypatch):
    """code review, 4.3: a restart count that does not parse used to be saved as a real 0, so the next good scan saw every
    historical restart as "since the last scan"."""
    monkeypatch.setattr(casa_leela.config, "STATE_MONITOR", tmp_path / "monitor.json")
    ps = json.dumps({"name": "CASA_APP", "id": "abc123", "status": "Up 2 days (healthy)", "image": "img"})
    line = json.loads(inspect_line(name="CASA_APP", restart_count=0))
    line["restart_count"] = None
    monkeypatch.setattr(casa_leela, "_run", lambda cmd, timeout=None: (0, json.dumps(line) + "\n", "")
                        if cmd[:2] == ["docker", "inspect"] else (0, ps + "\n", ""))
    (c,) = saved(casa_leela.check_containers())
    assert c["restart_count"] == 0 and c["restart_count_read"] is False and c["restarts_since_last_scan"] is None
