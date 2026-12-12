"""4.6: the in-memory consumers read the typed scan and give exactly what they gave on Leela's dict
(docs/designs/v4.6-typed-consumers.md, criteria 3-5). The golden values were captured from the 4.5 code before any consumer
changed (tests/v4_6_capture_golden.py, commit "test: 4.6 golden parity values")."""

import inspect
import json
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
os.environ.setdefault("CASA_CONFIG", str(HERE.parent / "config.example.yaml"))

from v4_6_scans import outputs

import casa_farnsworth
import casa_hermes
from planet_express.application import remote_health
from planet_express.core import incidents
from planet_express.missions.verify import baseline
from state_models import CertError, DiskRow, MonitorSnapshot

GOLDEN = json.loads((HERE / "data" / "v4_6_parity" / "golden.json").read_text())


def _not_cert_errors(findings):
    return [f for f in findings if f["kind"] != "cert_error"] if isinstance(findings, list) else findings


# 4.10 ends /status's first line with the running version (docs/designs/v4.10-after-packaging.md). The goldens are the 4.5
# capture, so that one suffix is taken off before comparing; the rest of every message must still match exactly.
_VERSION_SUFFIX = re.compile(r"\* · PE \d+\.\d+\.\d+(?=\n|$)")


def _without_version(texts):
    return [_VERSION_SUFFIX.sub("*", t, count=1) for t in texts]


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_every_consumer_gives_what_it_gave_on_the_dict(name):
    scan, golden = GOLDEN[name]["scan"], GOLDEN[name]["outputs"]
    now = outputs(MonitorSnapshot.model_validate(scan))
    assert set(now) == set(golden)
    for key in golden:
        if key == "baseline":
            continue
        if key == "report_status":
            assert all(_VERSION_SUFFIX.search(t.split("\n", 1)[0]) for t in now[key]), "the version ends the first line"
            assert _without_version(now[key]) == golden[key], key
            continue
        assert now[key] == golden[key], key
    # The baseline too, except cert errors: their key is the one intended change (criterion 4, below).
    assert _not_cert_errors(now["baseline"]) == _not_cert_errors(golden["baseline"])


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_cert_errors_are_one_finding_per_cert_file(name):
    scan = MonitorSnapshot.model_validate(GOLDEN[name]["scan"])
    errors = {c.resolver for c in scan.certs if isinstance(c, CertError) and c.kind == "error"}
    found = [f for f in baseline.normalize(scan) if f.kind == "cert_error"]
    assert sorted(f.key_hash for f in found) == sorted(baseline._key("cert_error", baseline.UNSCOPED, r) for r in errors)
    assert all(f.resource_id == baseline.UNSCOPED and f.severity == "MEDIUM" for f in found)
    old = [f for f in GOLDEN[name]["outputs"]["baseline"] if f["kind"] == "cert_error"]
    assert len(old) == (1 if errors else 0)                        # before: every cert error was one finding


def test_two_different_cert_errors_are_two_findings_and_a_pre_redesign_row_is_still_none():
    scan = MonitorSnapshot.model_validate(GOLDEN["two_cert_errors"]["scan"])
    kinds = [c.kind for c in scan.certs if isinstance(c, CertError)]
    assert kinds.count("error") == 2 and kinds.count(None) == 1     # the bare {"error"} row was never a finding
    assert len([f for f in baseline.normalize(scan) if f.kind == "cert_error"]) == 2


def _with_cert_errors(*rows):
    return MonitorSnapshot.model_validate({**GOLDEN["empty_full"]["scan"], "certs": [
        {"error": error, "resolver": resolver, "kind": "error"} for resolver, error in rows]})


def test_the_same_broken_cert_reworded_is_the_same_finding():
    """The key never holds the error text: a cert missing at the checkpoint and unreadable by openssl at verification is
    still the one broken cert, not a new fault an unrelated mission would fail on."""
    before = baseline.normalize(_with_cert_errors(("certs", "certs.crt: declared but missing on disk")))
    after = baseline.normalize(_with_cert_errors(("certs", "certs.crt: openssl failed to read cert (timed out)")))
    assert before == after and baseline.new_findings(before, after) == []
    other = baseline.normalize(_with_cert_errors(("certs", "x"), ("media", "media.crt: openssl failed")))
    assert len(baseline.new_findings(before, other)) == 1                              # the media cert is new


def test_a_baseline_saved_before_4_6_still_sees_its_cert_error_as_already_there():
    """Before 4.6 every cert error had the identity "", so a saved baseline cannot say which cert was broken. A mission
    checkpointed then and verified now must not fail on a cert error it found broken: such a baseline compares cert errors
    as 4.5 did. A baseline from 4.6 on is compared exactly."""
    legacy = [baseline.Finding(kind="cert_error", resource_id=baseline.UNSCOPED,
                               key_hash=baseline._key("cert_error", baseline.UNSCOPED, ""), severity="MEDIUM")]
    fresh = baseline.normalize(_with_cert_errors(("certs", "certs.crt: openssl failed"), ("media", "media.crt: missing")))
    assert baseline.new_findings(legacy, fresh) == []
    assert len(baseline.new_findings([], fresh)) == 2
    other = baseline.normalize(MonitorSnapshot.model_validate({**GOLDEN["rich"]["scan"]}))
    assert {f.kind for f in baseline.new_findings(legacy, other)} == {f.kind for f in other} - {"cert_error"}


def test_the_baseline_reads_every_section_of_the_scan_by_name():
    """Before 4.6 a section the normaliser did not know went through a generic fault scan. The typed scan has no unknown
    sections: each field is judged or informational, and only other_hosts used to reach the generic scan."""
    assert baseline.JUDGED | baseline.INFORMATIONAL == set(MonitorSnapshot.model_fields)
    assert not baseline.JUDGED & baseline.INFORMATIONAL
    with pytest.raises(TypeError):
        baseline.normalize({"containers": []})


def test_the_re_measured_disk_is_a_scan_that_validates_to_itself():
    monitor = MonitorSnapshot.model_validate(GOLDEN["prune_ok"]["scan"])
    after = monitor.model_copy(update={"disk": [DiskRow(mount="/", source="/dev/sdb2", used_pct=61)]})
    saved = json.loads(after.model_dump_json())
    assert saved["disk"] == [{"mount": "/", "source": "/dev/sdb2", "used_pct": 61}]
    assert MonitorSnapshot.model_validate(saved).model_dump(mode="json") == saved
    assert {k: v for k, v in saved.items() if k != "disk"} == {k: v for k, v in GOLDEN["prune_ok"]["scan"].items() if k != "disk"}


CONSUMERS = [
    casa_farnsworth._prunable_bytes, casa_farnsworth._docker_disk_alert, casa_farnsworth._container_blocks_prune,
    casa_farnsworth._has_incomplete_stacks, casa_farnsworth._safe_to_prune, casa_farnsworth.maybe_run_safe_prune,
    casa_farnsworth._send_status_report, casa_farnsworth._report_other_hosts, casa_hermes._slim_snapshot,
    incidents.observations_from_snapshot, baseline.normalize, remote_health.report_lines,
]


@pytest.mark.parametrize("fn", CONSUMERS, ids=lambda f: f.__qualname__)
def test_no_consumer_guards_scan_data_like_a_dict(fn):
    """Criterion 5: typed in, typed through. A row read by string key (`.get("issue")`, `row["alert"]`) or an
    isinstance(..., dict/list/Mapping) would be reading a row as if its shape were unknown. Lookups in the function's own
    dicts (`failing.get(name)`) are not scan rows."""
    source = inspect.getsource(fn)
    assert not re.search(r"""\.get\(\s*["']""", source)
    assert not re.search(r"""\b(item|row|c|d|s|p|h|host|vpn|unraid|mounts|snapshot)\[["']""", source)
    assert not any(f"isinstance({x}" in source or f", {x})" in source for x in ("dict", "list", "Mapping"))
