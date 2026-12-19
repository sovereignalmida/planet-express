"""5.3: pure formatters for Missions, Mission Detail, and Memory, plus escaping and route rendering."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.web import mission_format as mf


def test_format_bytes():
    assert mf.format_bytes(0) == "0 B"
    assert mf.format_bytes(512) == "512 B"
    assert mf.format_bytes(1970) == "1.9 KB"
    assert mf.format_bytes(2 * 1024 * 1024) == "2.0 MB"
    assert mf.format_bytes(-1) == ""
    assert mf.format_bytes(True) == ""
    assert mf.format_bytes(None) == ""


def test_format_scope_and_check_spec():
    rows = mf.format_scope({
        "paths": ["/home/casaroot/stacks/network"],
        "services": ["network/gluetun", "network/qbittorrent"],
        "empty": [],
        "custom_flag": True,
    })
    assert ("Paths", "/home/casaroot/stacks/network") in rows
    assert ("Services", "network/gluetun, network/qbittorrent") in rows
    assert ("Custom flag", "True") in rows
    assert all(k != "Empty" for k, _ in rows)

    line = mf.format_check_spec({
        "id": "gluetun-restarted",
        "check": "container_health",
        "params": {"container": "CASA_GLUETON"},
    })
    assert line == "gluetun-restarted — container health (CASA_GLUETON)"


def test_format_verification_result():
    from planet_express.missions.verify.plan import (
        CheckResult,
        ScanResult,
        VerificationResult,
    )

    real = VerificationResult(
        status="failed",
        grant_hash="a" * 64,
        at=1,
        checks=[
            CheckResult(id="gluetun-restarted", check="container_health", ok=True, detail=""),
            CheckResult(id="gsp-getting-port", check="log_present", ok=False, detail="timed out"),
        ],
        scan=ScanResult(ok=True, new_in_scope_count=2),
    ).model_dump(mode="json")
    res = mf.format_verification_result(real)
    assert res["status"] == "failed"
    assert res["new_in_scope"] == 2
    assert res["checks"] == [
        {"id": "gluetun-restarted", "ok": True, "detail": ""},
        {"id": "gsp-getting-port", "ok": False, "detail": "timed out"},
    ]
    assert '"gluetun-restarted"' in res["raw_json"]


def test_format_artifact():
    art = mf.format_artifact({
        "seq": 12,
        "actor": "supervisor",
        "body": {
            "artifact": "A-6284ae777e8f1ba2",
            "bytes": 1970,
            "name": "result.json",
            "sha256": "c62846bc74edd073d747600840c69d88b4c7a8e8a4172c07a90647640f103583",
        },
    })
    assert art["seq"] == 12
    assert art["name"] == "result.json"
    assert art["size"] == "1.9 KB"
    assert art["sha_short"] == "c62846bc74ed"
    assert '"result.json"' in art["raw_json"]


def test_format_event_covers_all_live_kinds():
    # state
    e = mf.format_event({"seq": 1, "kind": "state", "actor": "supervisor",
                         "body": {"from": "awaiting_decision", "to": "completed"}})
    assert e["summary"] == "awaiting decision → completed"
    assert e["level"] == "ok"

    # artifact
    e = mf.format_event({"seq": 2, "kind": "artifact", "actor": "supervisor",
                         "body": {"name": "brief.md", "bytes": 11099}})
    assert e["summary"] == "Saved brief.md (10.8 KB)"

    # decision: approval, verification, lease release, outcome
    e = mf.format_event({"seq": 3, "kind": "decision", "actor": "operator:chris",
                         "body": {"event": "approval.recorded", "phase": "grant", "elevated": True}})
    assert e["summary"] == "Approved (grant) · elevated" and e["level"] == "ok"

    e = mf.format_event({"seq": 4, "kind": "decision", "actor": "core",
                         "body": {"checks": 4, "verification_result": "passed"}})
    assert e["summary"] == "Verification passed (4 checks)" and e["level"] == "ok"

    e = mf.format_event({"seq": 5, "kind": "decision", "actor": "core",
                         "body": {"terminal_release": ["host:local/service:a", "host:local/service:b"]}})
    assert e["summary"] == "Released 2 leases"
    assert "host:local/service:a" in e["detail"]

    # tool: model.request, model.summary, hook
    e = mf.format_event({"seq": 6, "kind": "tool", "actor": "model-broker",
                         "body": {"event": "model.request", "model": "~anthropic/claude-sonnet-latest",
                                  "input_tokens": 5192, "output_tokens": 349, "ms": 3222,
                                  "cost_usd": 0.010271, "status": 200}})
    assert "claude-sonnet-latest" in e["summary"]
    assert "5.2k in / 349 out" in e["summary"]
    assert "3.2s" in e["summary"]
    assert "$0.01" in e["summary"]

    e = mf.format_event({"seq": 7, "kind": "tool", "actor": "model-broker",
                         "body": {"event": "model.summary", "requests": 14, "tokens": 94536, "refused": 0}})
    assert e["summary"] == "Model summary · 14 calls · 94.5k tokens"

    e = mf.format_event({"seq": 8, "kind": "tool", "actor": "worker",
                         "body": {"via": "hook", "tool": "Write", "verdict": "allow",
                                  "input": "/var/lib/planetexpress/mission-workspaces/S-1/result.json"}})
    assert e["summary"] == "Write allow · result.json"

    # note: verify.result, uid release
    e = mf.format_event({"seq": 9, "kind": "note", "actor": "core",
                         "body": {"event": "verify.result", "status": "passed",
                                  "checks": [{"id": "c1", "ok": True}, {"id": "c2", "ok": True}]}})
    assert e["summary"] == "Verification passed (2/2 checks)" and e["level"] == "ok"

    e = mf.format_event({"seq": 10, "kind": "note", "actor": "core",
                         "body": {"uid_reservation_released": 200000}})
    assert e["summary"] == "Released session uid 200000"

    # tripwire (legacy)
    e = mf.format_event({"seq": 11, "kind": "tripwire", "actor": "tripwire",
                         "body": {"changes": [{"detail": "tcp 127.0.0.1:35193", "kind": "listener_added"}]}})
    assert "tcp 127.0.0.1:35193" in e["summary"] and e["level"] == "warn"

    # unknown / malformed never raises
    e = mf.format_event({"seq": 12, "kind": "custom_kind", "actor": "x", "body": {"foo": "bar"}})
    assert "foo: bar" in e["summary"]


def test_format_memory_card_deduplicates_rt_prefix_and_identical_titles():
    # Runtime-learned card: title is statement[:200] cut mid-word
    rt_statement = (
        "Restarting CASA_GLUETON (M-52, 2026-12-15) gave a new forwarded port (47953). "
        "CASA_QBIT and CASA_GSP must be restarted after it, and GSP then syncs the new port automatically."
    )
    rt = mf.format_memory_card({"title": rt_statement[:120], "statement": rt_statement})
    assert rt["headline"] is None
    assert rt["body"] == rt_statement

    # Identical title and statement
    same = mf.format_memory_card({"title": "Exact fact.", "statement": "Exact fact."})
    assert same["headline"] is None
    assert same["body"] == "Exact fact."

    # Distinct headline + body (cl-* and known-repair cards)
    distinct = mf.format_memory_card({
        "title": "Bare 'db' is ambiguous on casaproxy",
        "statement": "The services MySQL and pinepods Postgres both answer to 'db'.",
    })
    assert distinct["headline"] == "Bare 'db' is ambiguous on casaproxy"
    assert "MySQL" in distinct["body"]
