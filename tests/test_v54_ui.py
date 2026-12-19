"""5.4: Crew Voice strips across every domain, Network down-router actions, and phone nav."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

from planet_express.web import dashboard_data as dd


def test_crew_voice_builders_cover_every_domain():
    ctx = {
        "professor_lines": {
            "overview": "Good news, everyone! All 10 of 10 containers are up.",
            "network": "20 routers, all enabled.",
            "backups": "All 2 backup jobs reporting success.",
        },
        "bridge": {"count": 0, "level": "ok"},
        "router_zones": {"down": 0},
        "traefik": {"available": True},
        "system_and_backups": {"available": True, "verdict": {"level": "ok"}},
    }
    voices = dd.build_dashboard_voices(ctx)
    assert voices["overview"]["member"] == "farnsworth" and voices["overview"]["level"] == "ok"
    assert voices["network"]["member"] == "leela" and voices["network"]["level"] == "ok"
    assert voices["backups"]["member"] == "hermes" and voices["backups"]["level"] == "ok"
    assert voices["config"]["member"] == "scruffy" and voices["config"]["level"] == "ok"

    # Down router escalates Leela's voice to crit
    ctx["router_zones"]["down"] = 1
    assert dd.build_dashboard_voices(ctx)["network"]["level"] == "crit"

    # Record (Bender)
    v = dd.build_record_voice({"total": 12, "counts": {"outcome": {"completed": 10, "failed": 2}}})
    assert v["member"] == "bender" and v["level"] == "warn" and "2 failed" in v["text"]

    # Needs You (Zapp) — including Core unreachable (count=None) never falsely "ok"
    v = dd.build_needs_voice({"count": 3, "level": "warn"})
    assert v["member"] == "zapp" and v["level"] == "warn" and "3 items" in v["text"]
    assert dd.build_needs_voice({"count": 0, "level": "ok"})["level"] == "ok"
    v_down = dd.build_needs_voice({"count": None, "level": "crit", "faults": [{"title": "x"}]})
    assert v_down["level"] == "crit" and "Core didn't answer" in v_down["text"] and "1 local/fleet fault" in v_down["text"]

    # Overview voice respects bridge.level when count is None
    ctx["bridge"] = {"count": None, "level": "warn"}
    assert dd.build_dashboard_voices(ctx)["overview"]["level"] == "warn"

    # Updates (Zoidberg) — real summarize_update_history() list[dict] shape
    v = dd.build_updates_voice([
        {"ts": "2026-12-19T03:00:00Z", "stack": "media", "service": "plex", "status": "updated", "is_alert": False},
        {"ts": "2026-12-19T03:01:00Z", "stack": "media", "service": "radarr", "status": "updated", "is_alert": False},
    ])
    assert v["member"] == "zoidberg" and v["level"] == "ok" and "2 services" in v["text"]
    v = dd.build_updates_voice([
        {"ts": "2026-12-19T03:00:00Z", "stack": "media", "service": "plex", "status": "rolled_back", "is_alert": True},
    ])
    assert v["member"] == "zoidberg" and v["level"] == "warn" and "1 rolled back" in v["text"]

    # Memory (Amy)
    v = dd.build_memory_voice({"total": 1}, {"total": 0}, {"total": 12})
    assert v["member"] == "amy" and v["level"] == "warn" and "1 candidate" in v["text"]
    v = dd.build_memory_voice({"total": 0}, {"total": 0}, {"total": 12})
    assert v["member"] == "amy" and v["level"] == "ok"


def test_summarize_down_routers_resolves_local_and_remote_actions():
    traefik = {
        "available": True,
        "routers": [
            {"name": "plex@docker", "status": "enabled"},
            {"name": "sonarr@docker", "status": "disabled"},
            {"name": "pe-jellyfin@file", "status": "warning"},
        ],
    }
    owners = {"routers": {"sonarr": "CASA_SONARR"}}
    stack_tiles = [
        {"name": "media", "key": "media", "remote": False, "members": [{"container": "CASA_SONARR"}]},
    ]
    remote = {"pe-jellyfin": {"host": "casalab", "container": "CASA4K_JELLYFIN"}}
    down = dd.summarize_down_routers(
        traefik,
        owners,
        stack_tiles,
        remote=remote,
        host_names={"casalab": "CASALAB"},
        detail_for=lambda raw: "/containers/media/sonarr" if raw == "sonarr@docker" else None,
        console_enabled=True,
    )
    assert len(down) == 2
    local_r, remote_r = down
    assert local_r["name"] == "sonarr" and local_r["stack"] == "media"
    assert local_r["detail"] == "/containers/media/sonarr"
    assert local_r["console_href"] == "/console?router=sonarr@docker"

    assert remote_r["name"] == "pe-jellyfin" and remote_r["stack"] == "host:casalab"
    assert remote_r["stack_label"] == "CASALAB" and remote_r["container"] == "CASA4K_JELLYFIN"

    # Unavailable Traefik returns empty list
    assert dd.summarize_down_routers({"available": False, "routers": traefik["routers"]}, owners, stack_tiles) == []
