"""
planet_express/agents/hermes.py — Hermes: Issue Analyzer
"Sweet three-toed sloth of Ice Planet 2! That's a lot of findings to file."

Receives Leela's raw JSON snapshot, calls Claude to produce a prioritized,
structured findings list. Returns pure JSON — no prose, no padding.

Usage:
    pe-hermes                                    # reads STATE_MONITOR, writes STATE_FINDINGS
    pe-hermes < monitor.json                     # pipe mode
    cat monitor.json | pe-hermes -               # explicit stdin
"""

import json
import logging
import sys
from datetime import datetime, timezone

from planet_express.core import config
from planet_express.core.state_models import Findings, MonitorSnapshot
from planet_express.integrations import llm

log = logging.getLogger("planetexpress.hermes")

# ── Hermes system prompt ──────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are Hermes Conrad, chief bureaucrat and analyzer for the Planet Express home lab (CasaMediaServer).
You receive raw system snapshot JSON from Leela (the monitor) and output a structured findings list.
Be terse. Return ONLY valid JSON. No prose, no markdown fences, no explanations.

SEVERITY RULES (apply all that match):
- incomplete_stacks entries mean services are missing OR not running/unhealthy.
  An entry with status: "unknown" means Leela could not read the stack: report it,
  don't claim its containers are gone. Leela has already computed the right severity
  in each entry's "alert" field (it has history this analysis step doesn't) — USE THAT
  VALUE AS-IS for the finding's severity, don't re-derive it from
  present_count/expected_count yourself. Never silently miss these entries.
- stale_nfs_mounts entries: status "stale" means a confirmed stale NFS file handle,
  "timeout" means a hung/unreachable probe, and "error" means another probe failure.
  Docker may still show the affected container as "Up"/"healthy" while file I/O fails.
  Status "unknown" means discovery failed: report it, don't claim a mount is stale;
  suggest investigating discovery instead of restarting a container. Status "ok" and
  "unavailable" (missing probe tools) have no alert and are filtered out.
  ALWAYS create a finding for every entry, category "mount". Leela has already computed
  severity in each entry's "alert" field — USE THAT VALUE AS-IS, don't re-derive it.
  For confirmed stale handles, suggest restarting the affected container to refresh its
  bind mount; for other probe failures, suggest investigating the reported error.
- Container has crash_looping: true: ALWAYS HIGH regardless of image — a container repeatedly
  restarting is exactly as urgent whether it's Postgres or a plain app container. Do not
  downgrade these to MEDIUM.
- restart_count is Docker's RestartCount: the restart policy's restarts since the container was
  created or last started by hand. It is a running total, not a rate, so a high restart_count alone
  is NOT evidence of a crash loop: a container that restarted many times
  in a past incident and is now up and healthy is fine. Only crash_looping (which Leela sets from
  restarts since the last scan, a "restarting" state or a very short uptime) means it is looping.
- Container status "not running" with a clean exit (e.g. "Exited (0) ...") and crash_looping is
  NOT set: this is very likely an intentional one-shot/cron job (e.g. a notifier container that
  runs once and exits 0), not a failure. Do not create a finding for these unless the same
  container recurs as "not running" across consecutive reports with no scheduled reason.
- Container not running with a non-zero exit code (e.g. "Exited (1) ...") or unhealthy: HIGH if
  image contains postgres/redis/elasticsearch/mariadb/mysql/valkey/mongo, MEDIUM otherwise
- Disk used_pct >= 90: CRITICAL
- Disk used_pct 80-89: HIGH
- Missing SMB mount (missing list non-empty): HIGH — media services will be broken
- mounts.unarmed_automounts non-empty: MEDIUM, category "mount". The path still works, but
  its automount is not armed, so a stale handle will not heal itself. The fix needs a human:
  `sudo systemctl stop <name>.mount` then `sudo systemctl start <name>.automount`. Check
  first that no container bind-mounts the path, since stopping the mount would break it.
- Backup job result != "success" or last_run is empty/n/a: HIGH. IMPORTANT: backup jobs run as
  systemd oneshot units triggered by a timer — "state": "inactive" is their NORMAL resting state
  between scheduled runs, not a failure signal. A failed run shows up as "state": "failed" or
  "result" != "success", never as "inactive" with "result": "success". Do NOT create a finding,
  and do NOT describe the job as "not scheduled" or having "no recent verified run", solely
  because state is "inactive" — check result and last_run instead. A backup job with
  state=inactive, result=success, and a real last_run timestamp is healthy.
- systemd service inactive: MEDIUM (only casa-stacks is actively checked as of 2026-07-28;
  nebula and dnclient were both decommissioned — remote access is now Tailscale on OPNsense,
  outside this host)
- Journal errors same message repeated > 3 times in the window: MEDIUM
- Image age is NOT a finding. An old :latest image only means the publisher has not released a newer
  build; Zoidberg compares against the registry every week and updates what has changed. Never create a
  finding, and never fill update_candidates, from how old an image is.
- Cert/acme errors (e.g. permission denied reading acme.json): this host has no active ACME
  resolver configured in Traefik — acme.json is known-dead legacy data, nothing reads or writes
  it. Do not raise this above LOW severity; note it as informational/cosmetic, not something
  needing action, unless the description text itself mentions certificates that are actually
  expiring or expired (a real expiry is always worth a real finding regardless of this rule).

Group related findings (e.g. postgres container + its dependent app = one finding).
Assign sequential IDs: f1, f2, f3...

OUTPUT SCHEMA — return exactly this structure, nothing else:
{
  "analyzed_at": "<ISO timestamp>",
  "findings": [
    {
      "id": "f1",
      "severity": "CRITICAL|HIGH|MEDIUM|LOW",
      "category": "stack|container|disk|mount|backup|cert|service|image_update",
      "resource": "container or resource name",
      "description": "one concise sentence",
      "suggested_action": "one concise action sentence"
    }
  ],
  "has_critical": false,
  "has_high": false,
  "update_candidates": [
    {"container": "name", "image": "repo:tag", "stale_days": 45}
  ]
}

If no issues found, return findings as an empty array."""

MAX_TOKENS = 8192  # 4096 truncates mid-JSON with 7+ problem containers


def _slim_snapshot(monitor: MonitorSnapshot) -> dict:
    """Reduce snapshot to only what Hermes needs — keeps token count low.
    Healthy running containers are noise; only problems and summary matter.
    The dict is what the model is sent, so its keys, order and values are exactly those of the dict snapshot it replaced
    (docs/designs/v4.6-typed-consumers.md)."""
    def saved(rows):
        return [row.model_dump(mode="json") for row in rows]

    problem_containers = [c for c in monitor.containers if c.issue]
    vpn, system = monitor.vpn_port_forwarding, monitor.system
    return {
        "timestamp": monitor.timestamp,
        "containers": {
            "total": len(monitor.containers),
            "healthy_running": len(monitor.containers) - len(problem_containers),
            "problems": saved(problem_containers),  # only the ones with issues
        },
        # Only the stacks with something missing — a stack with all expected containers
        # present is not interesting to Hermes, same principle as healthy containers above.
        "incomplete_stacks": saved(s for s in monitor.stack_completeness if s.alert),
        "disk": saved(monitor.disk),
        "mounts": monitor.mounts.model_dump(mode="json") if monitor.mounts is not None else {},
        # Only stale mounts -- a clean probe with no "alert" key is not interesting to
        # Hermes, same principle as healthy containers/complete stacks above.
        "stale_nfs_mounts": saved(m for m in monitor.nfs_mount_health if m.alert),
        # Only forward when it has something to say -- a clean check with no
        # "alert" key is not interesting to Hermes, same principle as above.
        "vpn_port_forwarding": vpn.model_dump(mode="json") if vpn is not None and vpn.alert else {},
        "system": {
            "memory_summary": system.memory_summary if system is not None else None,
            "uptime": system.uptime if system is not None else None,
            "recent_error_count": system.recent_error_count if system is not None else 0,
            # skip full error list — too noisy, Hermes doesn't need raw journal lines
        },
        "backups": {name: job.model_dump(mode="json") for name, job in monitor.backups.items()},
        "services": dict(monitor.services),
        "certs": saved(monitor.certs),
    }


# ── Core analysis function ────────────────────────────────────────────────────
def analyze(monitor: MonitorSnapshot) -> dict:
    """Feed Leela's snapshot to the configured LLM, get structured findings back."""
    slimmed = _slim_snapshot(monitor)
    snapshot_json = json.dumps(slimmed, separators=(",", ":"))

    log.info(
        f"Hermes filing report on snapshot from {monitor.timestamp} "
        f"({slimmed['containers']['problems'].__len__()} problem container(s), "
        f"{slimmed['containers']['healthy_running']} healthy)"
    )

    raw = llm.complete(
        SYSTEM_PROMPT,
        f"Analyze this system snapshot and file your report:\n{snapshot_json}",
        MAX_TOKENS,
        tier="small",
        purpose="hermes",
    ).strip()

    # Strip markdown fences if the model disobeyed
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    try:
        findings = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error(f"Hermes got invalid JSON from the LLM: {e}\nRaw:\n{raw[:500]}")
        # Return a safe fallback so the pipeline doesn't crash
        findings = {
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "findings": [{
                "id": "f1",
                "severity": "HIGH",
                "category": "service",
                "resource": "casa_hermes",
                "description": "Hermes failed to parse the LLM's analysis response",
                "suggested_action": "Check Hermes logs for raw LLM output",
            }],
            "has_critical": False,
            "has_high": True,
            "update_candidates": [],
            "_parse_error": str(e),
            "_raw_response": raw[:1000],
        }

    # Enrich with computed flags if the model skipped them
    if "findings" in findings:
        severities = {f["severity"] for f in findings["findings"]}
        findings["has_critical"] = findings.get("has_critical", "CRITICAL" in severities)
        findings["has_high"]     = findings.get("has_high",     "HIGH" in severities)

    findings.setdefault("analyzed_at", datetime.now(timezone.utc).isoformat())
    findings.setdefault("update_candidates", [])

    n = len(findings.get("findings", []))
    log.info(
        f"Hermes filed {n} finding(s). "
        f"Critical: {findings['has_critical']}, High: {findings['has_high']}"
    )
    return findings


# ── I/O helpers ───────────────────────────────────────────────────────────────
def load_snapshot(source: str = "state") -> MonitorSnapshot:
    """Load snapshot from state file (default) or stdin ('-')."""
    if source == "-" or not sys.stdin.isatty():
        return MonitorSnapshot.model_validate_json(sys.stdin.read())
    config.ensure_dirs()
    if not config.STATE_MONITOR.exists():
        raise FileNotFoundError(
            f"No monitor snapshot found at {config.STATE_MONITOR}. "
            "Run pe-leela first."
        )
    return MonitorSnapshot.model_validate_json(config.STATE_MONITOR.read_text())


def save_findings(findings: dict) -> None:
    config.ensure_dirs()
    config.STATE_FINDINGS.write_text(Findings(**findings).model_dump_json(indent=2))
    log.info(f"Findings saved to {config.STATE_FINDINGS}")


def main() -> None:
    """The command-line entry point (moved here from the `__main__` block in 4.8). The `pe-hermes` console script runs it."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    source = sys.argv[1] if len(sys.argv) > 1 else "state"
    snapshot = load_snapshot(source)
    findings = analyze(snapshot)

    # Always save to state file when run standalone
    save_findings(findings)
    print(json.dumps(findings, indent=2))


if __name__ == "__main__":
    main()
