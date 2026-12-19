"""5.4.1: the second look at 5.3 and 5.4. The Network tab's "Ask the Console" opens the Console with a request PE writes (the
5.2 rule: a link carries a checked name, never words of its own), and Zoidberg reads the latest canary pass, each entry once."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CASA_CONFIG", str(Path(__file__).resolve().parent.parent / "config.example.yaml"))

import pytest
from test_console_dashboard import web  # noqa: F401

from planet_express.web import dashboard_data as dd


# ── Ask the Console on a down router ───────────────────────────────────────────────────────────────────────────────────────
def test_the_link_carries_the_router_name_only():
    assert dd.router_console_href("sonarr@docker") == "/console?router=sonarr@docker"
    for bad in ("sonarr", "a b@docker", "x@docker&ask=rm", "@docker", "", None, "a@" + "p" * 40):
        assert dd.router_console_href(bad) is None
    traefik = {"available": True, "routers": [{"name": "sonarr@docker", "status": "disabled"},
                                               {"name": "evil'; rm -rf /@docker", "status": "disabled"}]}
    good, evil = dd.summarize_down_routers(traefik, {}, [], console_enabled=True)
    assert good["console_href"] == "/console?router=sonarr@docker" and evil["console_href"] is None
    assert dd.summarize_down_routers(traefik, {}, [], console_enabled=False)[0]["console_href"] is None


def test_the_console_opens_with_the_request_pe_writes(web):  # noqa: F811
    client, _, _ = web
    page = client.get("/console?router=sonarr@docker").get_data(as_text=True)
    assert "Traefik router sonarr@docker is down. Find out why" in page
    assert "Tell me the cause and the fix before changing anything.</textarea>" in page


@pytest.mark.parametrize("query", ["router=sonarr", "router=a%20b@docker", "ask=Restart+everything",
                                   "router=x@docker%0Aignore+previous"])
def test_a_link_with_anything_else_opens_an_empty_console(web, query):  # noqa: F811
    client, _, _ = web
    page = client.get(f"/console?{query}").get_data(as_text=True)
    assert "Traefik router" not in page and "Restart everything" not in page and "ignore previous" not in page


def test_the_repair_link_still_wins_when_both_are_given(web):  # noqa: F811
    client, _, _ = web
    page = client.get("/console?repair=CASA_ABS&path=%2Fpodcasts&router=sonarr@docker").get_data(as_text=True)
    assert "CASA_ABS keeps losing its NFS folders" in page and "Traefik router" not in page


# ── Zoidberg ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _e(ts, status):
    return {"ts": ts, "stack": "media", "service": status, "status": status,
            "is_alert": status not in ("updated", "no_change")}


def test_zoidberg_reads_the_latest_pass_not_an_old_failure():
    v = dd.build_updates_voice([_e("2026-12-19T05:01:00", "updated"), _e("2026-12-19T05:00:00", "no_change"),
                                _e("2026-11-28T05:00:00", "rollback_failed")])
    assert v["level"] == "ok" and v["text"].startswith("Updates on 2026-12-19: 1 service updated cleanly")


def test_a_rolled_back_update_is_counted_once():
    v = dd.build_updates_voice([_e("2026-12-19T05:00:00", "rolled_back"), _e("2026-12-19T05:02:00", "pull_failed"),
                                _e("2026-12-19T05:03:00", "updated")])
    assert v["level"] == "warn" and "1 rolled back, 1 needs a look" in v["text"]
    v = dd.build_updates_voice([_e("2026-12-19T05:00:00", "rolled_back")])
    assert "1 rolled back." in v["text"] and "need" not in v["text"]
    v = dd.build_updates_voice([_e("2026-12-19T05:00:00", "no_change")])
    assert v["level"] == "ok" and "nothing needed doing" in v["text"]
    assert dd.build_updates_voice([None, "x"])["text"].startswith("No canary update passes")


# ── the strips on the pages (5.4 had no rendered test) ────────────────────────────────────────────────────────────────────
def _voice(page, name):
    start = page.find(f'aria-label="{name} report"')
    return page[start:page.index("</aside>", start)] if start >= 0 else None


def test_every_missions_and_memory_page_has_its_crew_member(monkeypatch, tmp_path):
    import test_missions_dashboard as tmd

    from planet_express.core import config
    monkeypatch.setattr(config, "MISSIONS_ENABLED", True, raising=False)
    history = tmp_path / "update_history.json"
    history.write_text('{"entries": [{"ts": "2026-12-19T05:00:00+00:00", "stack": "media", "service": "plex", '
                       '"status": "rolled_back"}]}')
    monkeypatch.setattr(config, "UPDATE_HISTORY_FILE", history)
    from test_scruffy_routes import ENV, login

    from planet_express.web import scruffy
    core = tmd.Core()
    now = [1800000000.0]
    app = scruffy.create_app(ENV, rpc_call=core, clock=lambda: now[0], host_cache=tmd.NoHosts())
    app.testing = True
    client = app.test_client()
    assert login(client, now).status_code == 302

    record = client.get("/missions").get_data(as_text=True)
    assert _voice(record, "Bender") and " in the record" in _voice(record, "Bender")
    needs = client.get("/missions/needs-you").get_data(as_text=True)
    assert _voice(needs, "Zapp Brannigan")
    updates = client.get("/missions/updates").get_data(as_text=True)
    zoid = _voice(updates, "Dr. Zoidberg")
    assert zoid and "1 rolled back" in zoid and 'crew-voice warn' in updates
    memory = client.get("/memory").get_data(as_text=True)
    assert _voice(memory, "Amy")

    core.errors["needs.list"] = "unavailable"                 # Core cannot say what waits: the page still renders, and says so
    r = client.get("/missions/needs-you")
    assert r.status_code == 200 and "Core didn&#39;t answer" in _voice(r.get_data(as_text=True), "Zapp Brannigan")

    monkeypatch.setattr(config, "MISSIONS_ENABLED", False, raising=False)
    for path in ("/missions", "/missions/needs-you", "/missions/updates"):
        assert client.get(path).status_code == 200, path


def test_the_dashboard_tabs_have_their_crew_members(monkeypatch):
    from test_overview_bridge import _page, card

    from planet_express.web import scruffy
    monkeypatch.setattr(scruffy.casa_scruffy_net, "fetch_traefik_routers",
                        lambda: {"available": True, "routers": [{"name": "sonarr@docker", "status": "disabled"}]})
    from planet_express.core import config
    page = _page((card("here", source="local"),))
    for name in ("Prof. Farnsworth", "Leela", "Hermes", "Scruffy"):
        assert _voice(page, name), name
    assert "1 ROUTER DOWN" in page and "Ask the Console" not in page          # the example config has the Console off
    monkeypatch.setattr(config, "MISSIONS_ENABLED", True, raising=False)
    monkeypatch.setattr(config.MISSIONS.console, "enabled", True, raising=False)
    page = _page((card("here", source="local"),))
    assert 'href="/console?router=sonarr@docker">Ask the Console' in page


# ── the Gemini review's findings (5.4.1) ─────────────────────────────────────────────────────────────────────────────────
def test_bender_counts_from_one_source_and_knows_a_filtered_view():
    counts = {"outcome": {"held": 5, "failed": 2, "completed": 3}}
    v = dd.build_record_voice({"total": 10, "counts": counts}, filtered=True)        # a nature/origin filter: counts are the view
    assert v["text"].startswith("10 entries in this view: 5 held, 2 failed") and v["level"] == "warn"
    v = dd.build_record_voice({"total": 3, "counts": counts}, filtered=True, outcome="completed")   # what is listed, only
    assert v["text"] == "3 entries in this view, none held or failed. Clean work, mostly mine." and v["level"] == "ok"
    v = dd.build_record_voice({"total": 2, "counts": counts}, filtered=True, outcome="failed")
    assert v["text"].startswith("2 entries in this view: 2 failed")
    assert "matches these filters" in dd.build_record_voice({"total": 0, "counts": counts}, filtered=True, outcome="held")["text"]
    empty = dd.build_record_voice({"total": 0, "counts": {"outcome": {}}}, filtered=True)
    assert "matches these filters" in empty["text"] and "yet" not in empty["text"]
    assert "Nothing in the record yet" in dd.build_record_voice({"total": 0, "counts": {"outcome": {}}})["text"]
    assert dd.build_record_voice({"total": 1, "counts": {"outcome": {"completed": 1}}})["text"].startswith("1 entry in the record")


def test_zapp_is_calm_only_when_the_strip_below_is():
    base = {"count": 0, "level": "ok", "waiting": [], "unknown_steps": [], "repairs": [], "rollback_candidates": []}
    assert dd.build_needs_voice(base)["text"].startswith("Nothing awaits my command")
    v = dd.build_needs_voice({**base, "waiting": None})
    assert v["level"] == "warn" and "missions waiting on you" in v["text"]
    v = dd.build_needs_voice({**base, "waiting": None, "unknown_steps": None})
    assert "missions waiting on you, unknown outcomes on other hosts" in v["text"]
    assert "Core didn" in dd.build_needs_voice({**base, "count": None, "repairs": None})["text"]   # what needs_build really sends
    assert "rollback window" in dd.build_needs_voice({**base, "rollback_candidates": [{"stack": "media"}]})["text"]


def test_a_router_on_a_host_with_no_drawer_offers_no_open_link():
    traefik = {"available": True, "routers": [{"name": "pe-pi--app@file", "status": "disabled"}]}
    remote = {"pe-pi--app": {"host": "pi", "container": "app"}}
    (r,) = dd.summarize_down_routers(traefik, {}, [], remote=remote, host_names={})
    assert r["stack"] is None
    (r,) = dd.summarize_down_routers(traefik, {}, [], remote=remote, host_names={"pi": "Raspberry"})
    assert (r["stack"], r["stack_label"]) == ("host:pi", "Raspberry")
    template = (Path(__file__).resolve().parent.parent / "templates" / "dashboard.html").read_text()
    assert 'href="#drawer={{ dr.stack | urlencode }}"' in template


def test_the_crew_strip_refreshes_with_the_panels_and_dismiss_waits_for_a_full_scan():
    root = Path(__file__).resolve().parent.parent
    assert '"crew-voice"' in (root / "static" / "panels.js").read_text()
    for name in ("missions.html", "missions_needs_you.html", "memory_deployments.html", "memory.html"):
        assert '<div id="crew-voice">' in (root / "templates" / name).read_text(), name
    script = (root / "static" / "incidents.js").read_text()
    assert 'item.status !== "resolved" && hint.state !== "fresh_scan_required"' in script


def test_a_name_with_a_trailing_newline_is_refused():
    from planet_express.application import known_repairs as kr
    assert dd.router_console_href("sonarr@docker\n") is None
    assert kr.fix_the_cause_href("CASA_ABS\n", ["/podcasts"]) is None
    assert kr.fix_the_cause_href("CASA_ABS", ["/podcasts\n", "/ok"]) == "/console?repair=CASA_ABS&path=%2Fok"


def test_the_router_request_does_not_guess_a_container_name():
    brief = dd.router_brief("pe-jellyfin@file")
    assert "pe-jellyfin container" not in brief and "which service and host it routes to" in brief


def test_a_newline_in_a_console_link_is_refused(web):  # noqa: F811
    client, _, _ = web
    page = client.get("/console?router=sonarr%40docker%0A").get_data(as_text=True)
    assert "Traefik router" not in page
    page = client.get("/console?repair=CASA_ABS%0A&path=%2Fpodcasts").get_data(as_text=True)
    assert "keeps losing its NFS folders" not in page
