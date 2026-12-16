"""5.1 the bridge (docs/designs/v5.1-overview-bridge.md): Overview as NEEDS YOU, four numbers, a row per host and the stacks;
NEEDS YOU as decisions (Core's rule) and faults (what the dashboard reads); one number per fact; the base rules."""
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_needs_you import env  # noqa: F401 -- the fixture is reused
from test_scruffy_routes import ENV, FakeRpc, _host_drawer, login

from planet_express.application.multi_host import FleetView, HostCard
from planet_express.core.hosts import HostMetrics, Liveness
from planet_express.integrations.rpc import build_core_handlers
from planet_express.web import dashboard_data as dd, scruffy

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0


def member(level, service="svc", container=None):
    return {"level": level, "service": service, "container": container or f"C_{service.upper()}"}


def tile(name, members, *, up=None, remote=False, host=None, ssh=None, note=None):
    t = {"name": name, "key": f"{ssh}/{name}" if remote else name, "members": members, "total": len(members),
         "up": sum(1 for m in members if m["level"] in ("ok", "warn")) if up is None else up,
         "level": "ok", "remote": remote, "host": host, "ssh": ssh, "note": note}
    return dd.tally_stack(t)


def card(name, *, ssh=None, state="current", age=None, source="ssh", cpu=10.0, mem=20.0, disk=30.0, docker=True, **kw):
    return HostCard(ssh or name, name, None, True, Liveness(state, "why" if state != "current" else None, age, **kw),
                    metrics=HostMetrics(cpu_pct=cpu, mem_pct=mem, disk_pct=disk, load=(0.5, 0.4, 0.3)),
                    source=source, ssh=ssh, docker=docker)


# ── one number per fact ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_finished_container_is_neither_up_nor_missing():
    t = tile("jobs", [member("ok", "web"), member("idle", "migrate")])
    assert (t["up"], t["expected"], t["idle"], t["level"]) == (1, 1, 1, "ok")
    only_idle = tile("oneshot", [member("idle")])
    assert (only_idle["expected"], only_idle["level"]) == (0, "ok")       # all finished: the summariser's level stands
    worst = tile("mixed", [member("ok", "a"), member("crit", "b"), member("idle", "c")])
    assert worst["level"] == "crit" and worst["expected"] == 2


def test_the_containers_number_the_host_row_and_the_professor_say_the_same():
    tiles = [tile("app", [member("ok", "a"), member("ok", "b"), member("idle", "c")])]
    hosts = dd.summarize_hosts_table(FleetView((card("here", source="local"),)), tiles, now=NOW)
    ctx = {"stack_tiles": tiles, "disk": {"available": False}}
    numbers = dd.summarize_bridge_numbers(ctx, hosts, {})
    assert (numbers["containers"]["hero"], numbers["containers"]["of"]) == ("2", "2")
    assert "1 finished or paused on purpose" in numbers["containers"]["words"]
    assert (hosts[0]["running"], hosts[0]["expected"], hosts[0]["idle"]) == (2, 2, 1)


# ── times ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("when", "text"), [
    (NOW - 5, "just now"), (NOW - 240, "4 min ago"), (NOW - 3 * 3600, "3 h ago"), (NOW - 3 * 86400, "3 days ago"),
    (NOW + 3 * 3600, "in 3 h"), (NOW + 30, "just now"),
    (datetime.fromtimestamp(NOW - 600, tz=timezone.utc).isoformat(), "10 min ago"),
    ("when a human closes it", ""), (None, ""), (True, ""),
])
def test_ago(when, text):
    assert dd.ago(when, NOW) == text


def test_the_header_says_how_long_ago_and_keeps_the_exact_time_on_hover():
    assert scruffy._exact_time("2026-09-23T12:00:00+00:00").startswith("2026-09-23")
    assert scruffy._exact_time("not a time") == "" and scruffy._exact_time(None) == ""


# ── host rows ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_host_rows_this_host_first_bars_at_70_and_90_and_silence_in_words():
    fleet = FleetView((card("zeta", ssh="zeta", cpu=95.0, mem=71.0), card("here", source="local"),
                       card("quiet", ssh="quiet", state="stale", age=600), card("bookmark", source="link")))
    rows = dd.summarize_hosts_table(fleet, [], now=NOW)
    assert [r["name"] for r in rows] == ["here", "quiet", "zeta", "bookmark"]
    zeta = rows[2]
    assert (zeta["cpu_level"], zeta["mem_level"], zeta["disk_level"]) == ("crit", "warn", "ok")
    quiet = rows[1]
    since = datetime.fromtimestamp(NOW - 600, tz=timezone.utc).astimezone().strftime("%H:%M")
    assert quiet["status"] == f"not reporting since {since}" and quiet["level"] == "crit"
    assert quiet["why"]["badge"] == "NO CONTACT" and "ssh quiet docker info" in quiet["why"]["check"]
    assert rows[3]["state"] == "link" and rows[3]["level"] == "none"


def test_a_stack_in_trouble_is_named_on_its_hosts_row():
    tiles = [tile("arr", [member("ok", "a"), member("crit", "b")], remote=True, host="LAB", ssh="lab")]
    (row,) = dd.summarize_hosts_table(FleetView((card("LAB", ssh="lab"),)), tiles, now=NOW)
    assert row["status"] == "arr 1/2" and row["level"] == "crit"


# ── faults ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _faults(tiles=(), hosts=(), routers=None, owners=None, incidents=None):
    ctx = {"stack_tiles": list(tiles), "traefik": {"available": routers is not None, "routers": routers or []}}
    return dd.summarize_faults(ctx, list(hosts), incidents=incidents, owners=owners, now=NOW)


def test_each_kind_of_fault_with_its_action_crit_first():
    tiles = [tile("media", [member("ok", "sonarr", "CASA_SONARR"), member("warn", "radarr")]),
             tile("money", [member("crit", "db")]), tile("jobs", [member("idle", "once")])]
    hosts = dd.summarize_hosts_table(FleetView((card("LAB", ssh="lab", state="unknown"),)), [], now=NOW)
    routers = [{"name": "sonarr@docker", "status": "disabled"}, {"name": "ghost@file", "status": "disabled"},
               {"name": "fine@docker", "status": "enabled"}]
    incidents = [{"id": 1, "summary": "Disk filling", "severity": "HIGH", "first_seen": NOW - 3600, "status": "open"},
                 {"id": 2, "summary": "Old", "severity": "LOW", "status": "resolved"}]
    items = _faults(tiles, hosts, routers, {"routers": {"sonarr": "CASA_SONARR"}}, incidents)
    kinds = [(i["kind"], i["level"]) for i in items]
    assert kinds == [("stack", "crit"), ("host", "crit"), ("router", "crit"), ("router", "crit"), ("incident", "crit"),
                     ("stack", "warn")]
    assert not [i for i in items if "jobs" in i["title"]]                     # a finished one-shot is not a fault
    stack = items[0]
    assert stack["title"] == "money: db down" and stack["open"] == "money" and stack["action"] == "Open money"
    owned, orphan = items[2], items[3]
    assert owned["open"] == "media" and "belongs to CASA_SONARR" in owned["why"]
    assert orphan["open"] is None and orphan["tab"] == "network" and orphan["action"] == "Show routes"
    assert items[1]["open"] == "host:lab" and "Core cannot read this host over SSH" in items[1]["why"]
    assert items[4]["href"].endswith("#incident-panel") and "first seen 1 h ago" in items[4]["why"]


def test_when_core_is_not_collecting_the_hosts_are_one_fault_not_one_each():
    fleet = FleetView(tuple(HostCard(n, n, None, True, Liveness("unknown", "not tried"), ssh=n, problem="not_trying")
                            for n in ("a", "b", "c", "d")))
    (item,) = _faults(hosts=dd.summarize_hosts_table(fleet, [], now=NOW))
    assert item["title"] == "Core is not reading the other hosts (4)" and item["why"].startswith("a, b, c +1:")


def test_a_stack_with_no_readable_members_offers_no_drawer_it_does_not_have():
    """Codex, 5.1: summarize_services() marks an unreadable stack warn with no members; Overview renders no drawer for it."""
    (item,) = _faults([tile("mystery", [], up=0, note="state unreadable") | {"level": "warn"}])
    assert item["open"] is None and item["action"] is None
    assert item["title"] == "mystery: state unreadable" and "Run a full scan" in item["why"]


def test_the_containers_number_names_what_is_unhealthy_and_says_when_this_host_was_not_read():
    """Codex, 5.1: `up` counts what is healthy, so the number is "up" and names the unhealthy one; a status scan that did not
    read this host's stacks leaves the other hosts' alone, said so."""
    sick = tile("app", [member("warn", "web")], up=0) | {"level": "warn"}
    numbers = dd.summarize_bridge_numbers({"stack_tiles": [sick], "services": {"available": True}}, [], {})
    assert numbers["containers"]["words"] == "app: web not healthy"
    remote = tile("arr", [member("ok", "a")], remote=True, host="LAB", ssh="lab")
    partial = dd.summarize_bridge_numbers({"stack_tiles": [remote], "services": {"available": False}}, [], {})
    assert partial["containers"]["words"].startswith("Other hosts only:") and partial["containers"]["level"] == "warn"


def test_routers_are_not_judged_when_traefik_could_not_be_read():
    assert _faults(routers=None) == []


# ── the four numbers ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_four_numbers_say_what_is_wrong_in_words():
    hosts = dd.summarize_hosts_table(FleetView((card("here", source="local"), card("a", ssh="a", state="unknown"),
                                                card("b", ssh="b", state="unknown"), card("c", ssh="c", state="unknown"),
                                                card("bookmark", source="link"))), [], now=NOW)
    ctx = {"stack_tiles": [tile("db", [member("crit")])],
           "disk": {"available": True, "list": [{"mount": "/home", "used_pct": 73.4}, {"mount": "/", "used_pct": 12}]}}
    numbers = dd.summarize_bridge_numbers(ctx, hosts, {"backups": {"hero": "2d", "sub": "since snapshot", "next": "in 4d",
                                                                    "level": "ok"}})
    assert (numbers["hosts"]["hero"], numbers["hosts"]["of"]) == ("1", "4")              # the link-only entry is not a host
    assert numbers["hosts"]["words"] == "a, b +1 are not reporting"
    assert numbers["containers"]["level"] == "crit" and numbers["containers"]["words"].startswith("db:")
    assert numbers["backups"]["words"] == "since snapshot · next in 4d"
    assert (numbers["disk"]["hero"], numbers["disk"]["words"], numbers["disk"]["level"]) == ("73%", "/home on here", "warn")


# ── Core: memory candidates are a decision ──────────────────────────────────────────────────────────────────────────────────
def test_needs_list_counts_memory_candidates_and_unknown_is_never_zero(env, monkeypatch):  # noqa: F811
    from planet_express.integrations import rpc
    monkeypatch.setattr(rpc, "NEEDS_TTL_S", -1.0)
    svc, store, _ms = env
    handlers = build_core_handlers(None, store, missions=svc)
    monkeypatch.setattr(svc, "memory_candidates", lambda limit, offset: {"total": 3, "candidates": []})
    out = handlers["needs.list"]({})
    assert (out["memory_candidates"], out["count"]) == (3, 3)
    monkeypatch.setattr(svc, "memory_candidates", lambda limit, offset: (_ for _ in ()).throw(RuntimeError("x")))
    out = handlers["needs.list"]({})
    assert out["memory_candidates"] is None and out["count"] is None


def _page(cards, path="/", needs=None, answers=None):
    class Cache:
        def view(self):
            return FleetView(tuple(cards))
    rpc = FakeRpc()
    rpc.results["needs.list"] = needs or {"count": 0, "plans": 0, "missions": [], "missions_readable": True,
                                          "truncated": False, "memory_candidates": 0}
    for method in ("incident.list", "canary.candidates", "execution.unknown_remote"):
        rpc.results[method] = [[] for _ in range(5)]          # FakeRpc answers a list as a queue of answers
    for method, answer in (answers or {}).items():
        rpc.results[method] = [answer for _ in range(5)]
    app = scruffy.create_app(ENV, host_cache=Cache(), rpc_call=rpc, clock=lambda: NOW)
    app.testing = True
    client = app.test_client()
    assert login(client, [NOW]).status_code == 302
    return client.get(path).get_data(as_text=True)


# ── the page ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_with_nothing_wrong_the_strip_is_one_calm_line_and_there_is_no_badge(monkeypatch):
    monkeypatch.setattr(scruffy.casa_scruffy_net, "fetch_traefik_routers", lambda: {"available": True, "routers": []})
    page = _page((card("here", source="local"),))
    strip = page[page.index('id="needs-strip"'):]
    strip = strip[:strip.index("</section>")]
    assert "Nothing needs you." in strip and 'class="pe-needs-item' not in strip
    assert "tab-badge" not in page


def test_a_fault_is_counted_in_the_badge_and_opens_its_drawer_in_place(monkeypatch):
    monkeypatch.setattr(scruffy.casa_scruffy_net, "fetch_traefik_routers", lambda: {"available": True, "routers": []})
    page = _page((card("here", source="local"), card("LAB", ssh="lab", state="unknown")))
    assert re.search(r'<span class="tab-badge crit"[^>]*>1</span>', page)
    assert '<button type="button" class="pe-needs-act" data-drawer-open="host:lab">Open LAB</button>' in page
    assert "NO CONTACT" in _host_drawer(page, "host:lab")


def test_on_the_needs_you_page_a_fault_goes_to_overview_with_its_drawer_open():
    page = _page((card("LAB", ssh="lab", state="unknown"),), path="/missions/needs-you")
    assert '<a class="pe-needs-act" href="/#drawer=host%3Alab">Open LAB</a>' in page
    script = (ROOT / "static" / "dashboard.js").read_text()
    assert 'hashTab.indexOf("drawer=") === 0' in script


def test_an_answered_console_conversation_says_it_is_your_turn_to_reply():
    template = (ROOT / "templates" / "mission_detail.html").read_text()
    assert "m.conversation_id and m.runtime == 'console' and m.status == 'awaiting_decision'" in template
    assert "YOUR TURN TO REPLY" in template


# ── /code-review high, 5.1 ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_scan_that_did_not_read_this_hosts_stacks_never_calls_it_healthy():
    rows = dd.summarize_hosts_table(FleetView((card("here", source="local"),)), [], now=NOW, local_read=False)
    assert rows[0]["level"] == "warn" and rows[0]["status"].startswith("Stacks not read") and rows[0]["stacks"] is None


def test_an_incident_about_a_listed_container_or_host_is_not_listed_twice():
    tiles = [tile("money", [member("crit", "db", "CASA_DB")]),
             tile("arr", [member("crit", "sonarr")], remote=True, host="LAB", ssh="lab") | {"members": [
                 {"level": "crit", "service": "sonarr", "name": "sonarr-1"}]}]
    hosts = dd.summarize_hosts_table(FleetView((card("OFF", ssh="off", state="unknown"),)), [], now=NOW)
    incidents = [{"kind": "container_health", "resource": "CASA_DB", "summary": "db failing", "severity": "HIGH"},
                 {"kind": "remote_container", "resource": "lab/sonarr-1", "summary": "sonarr failing", "severity": "HIGH"},
                 {"kind": "remote_host", "resource": "off", "summary": "OFF: no reading", "severity": "MEDIUM"},
                 {"kind": "container_health", "resource": "CASA_OTHER", "summary": "other failing", "severity": "MEDIUM"}]
    items = _faults(tiles, hosts, incidents=incidents)
    assert [i["title"] for i in items if i["kind"] == "incident"] == ["other failing"]


def test_incidents_that_could_not_be_read_are_said_not_dropped():
    (item,) = _faults(incidents=dd.INCIDENTS_UNREAD)
    assert item["title"] == "The open incidents could not be read" and item["level"] == "warn"


def test_hosts_that_could_not_be_read_are_not_hosts_not_configured():
    assert dd.summarize_hosts_table(None, [], now=NOW) is None
    numbers = dd.summarize_bridge_numbers({"stack_tiles": []}, None, {})
    assert numbers["hosts"]["words"].startswith("The hosts could not be read")


def test_unknown_decisions_are_never_all_clear_and_an_open_window_is_not_calm(monkeypatch):
    monkeypatch.setattr(scruffy.casa_scruffy_net, "fetch_traefik_routers", lambda: {"available": True, "routers": []})
    page = _page((card("here", source="local"),), needs={"count": None})
    assert 'class="pe-needs warn"' in page and "Nothing needs you." not in page
    window = {"held": False, "stack": "media", "service": "web", "recorded_at": NOW - 60, "expires_at": NOW + 3600}
    page = _page((card("here", source="local"),), answers={"canary.candidates": [window]})
    assert "Rollback window open: media/web" in page and "Nothing needs you." not in page


def test_a_down_route_on_another_host_links_to_that_hosts_drawer():
    zones = {"zones": [{"items": [{"raw": "pe-lab-sonarr@file", "down": True}]}]}
    remote = {"pe-lab-sonarr": {"label": "sonarr", "host": "lab box", "container": "sonarr-1"}}
    scruffy.casa_scruffy_net.name_remote_pills(zones, remote, {}, hosts_href="/#drawer=host:{host}")
    assert zones["zones"][0]["items"][0]["detail"] == "/#drawer=host:lab%20box"


# ── 5.1.1: what an incident says ────────────────────────────────────────────────────────────────────────────────────────────
def test_a_containers_unreadable_folders_are_one_item_that_says_it_is_still_happening():
    def mount(resource, first, sev="HIGH"):
        return {"kind": "nfs_mount", "resource": resource, "severity": sev, "status": "open", "first_seen": first,
                "last_seen": NOW - 240, "summary": f"stat: can't stat '{resource.partition(':')[2]}': Stale file handle"}
    incidents = [mount("CASA_ABS:/podcasts", NOW - 84 * 86400), mount("CASA_ABS:/audiobooks", NOW - 20 * 86400),
                 mount("CASA_PINEPODS:/opt/pinepods/downloads", NOW - 84 * 86400),
                 {"kind": "vpn_port_forwarding", "resource": "gluetun", "severity": "MEDIUM", "summary": "No port",
                  "first_seen": NOW - 3600, "last_seen": NOW - 240}]
    items = _faults(incidents=incidents)
    titles = [i["title"] for i in items]
    assert titles == ["CASA_ABS cannot read /podcasts, /audiobooks", "CASA_PINEPODS cannot read /opt/pinepods/downloads",
                      "No port"]
    assert items[0]["why"] == "Stale file handle · High incident · last seen 4 min ago · first seen 84 days ago"
    assert items[2]["why"] == "Medium incident · last seen 4 min ago · first seen 1 h ago"


# ── the base rules, enforced ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_design_check_refuses_small_text_and_weak_label_inks(monkeypatch, tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    import check_design_system as check
    assert check.problems() == []
    assert check.contrast("#5f7391", "#0c1524") < 4.5 <= check.contrast("#7189a3", "#0c1524")   # 5.0's label ink failed
    assert check.FONT_PX.search("font: 700 9.5px var(--x)").group(1) == "9.5"
    assert check.FONT_PX.search('style="font-size:11px"').group(1) == "11"
    fake = tmp_path / "static"
    fake.mkdir()
    (tmp_path / "templates").mkdir()
    (fake / "a.css").write_text(".x { font-size: 10px; }\n")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    assert check.small_fonts() == ["static/a.css:1: font-size 10px is under 12px"]
