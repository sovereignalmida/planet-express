// Stack and service controls in the Overview drawer (T47).
//
// The steps these ask for have existed since slice 5b-5. What was missing was a way to ask
// that is not a chat message.
//
// Core decides what each action costs: UP is R1 and goes straight through, DOWN is R2 and
// needs an elevated session. This file does not know or encode that -- it posts, and if the
// answer is `elevation_required` it prompts once and posts again. Keeping the rule in one
// place is deliberate: in this feature, every rule that lived in two places went stale in one
// of them.
(() => {
  const csrf = () => document.querySelector('meta[name="csrf-token"]').content;

  function say(near, text, level) {
    const foot = near.closest("[data-drawer]")?.querySelector("[data-drawer-foot]");
    if (!foot) return;
    foot.textContent = text;
    foot.dataset.level = level || "";
  }

  // A run is followed where it was asked for (operator, 4.12 live: "we should NOT need to go somewhere else"): one status
  // slot per action group (a row's RESTART, a stack's UP/DOWN) -- restarting…, verifying…, done -- read from Core's own
  // record of the run (/api/executions/<id>), never guessed here. The drawer foot keeps the whole sentence. The drawer is
  // rebuilt from its template each time it opens, so a run in flight is kept by its group's signature, not by the node,
  // and shown again (its buttons held) when the drawer is reopened.
  const POLL_MS = window.peStacksPollMs || 1500;
  const FOLLOW_FOR_MS = 10 * 60 * 1000;
  const ACTIONS = "[data-stack-act], [data-svc-restart], [data-svc-update]";
  const TERMINAL = new Set(["passed", "failed", "aborted", "interrupted", "rolled_back", "rollback_failed"]);
  const VERB = {
    "service.restart": "restarting", "container.restart": "restarting", "service.start": "starting",
    "service.stop": "stopping", "stack.up": "bringing up", "stack.down": "taking down",
  };
  const inflight = new Map();          // group signature -> { text, level }

  // One group: the same host, stack, service or container, and whether it is the stack's or a row's. UP and DOWN of a
  // stack share one; a row's RESTART is its own.
  function signature(el) {
    const d = el.dataset || {};
    return [d.host || "", d.stack || "", d.service || "", d.container || "", "stackAct" in d ? "stack" : "row"].join("|");
  }

  function locate(sig, fallback) {
    if (fallback && fallback.isConnected !== false) return fallback;
    const all = document.querySelectorAll ? document.querySelectorAll(ACTIONS) : [];
    return Array.prototype.find.call(all, el => signature(el) === sig) || null;
  }

  function group(button) {
    const parent = button.parentElement;
    const members = parent && parent.querySelectorAll ? Array.from(parent.querySelectorAll(ACTIONS))
      .filter(el => signature(el) === signature(button)) : [];
    return members.length ? members : [button];
  }

  // The status is a line of its own under what it belongs to (operator, 4.12.1 live: inline it crowded the row and was
  // cut short): the last child of the row, or of the stack's UP/DOWN bar; CSS gives it the full width there.
  function slot(button) {
    const home = (button.closest && (button.closest(".pe-drawer-row") || button.closest(".pe-drawer-filters")))
      || button.parentElement;
    // The template renders each line empty (CSS hides it) so a screen reader announces the first status too.
    let line = home && home.querySelector ? home.querySelector(".pe-act-live") : null;
    if (!line) {
      line = document.createElement("div");
      line.className = "pe-act-live";
      if (line.setAttribute) line.setAttribute("role", "status");
      if (home) home.append(line);
    }
    return line;
  }

  function show(button, text, level) {
    if (!button) return;
    const span = slot(button);
    span.textContent = text;
    span.title = text;
    span.dataset.level = level || "";
  }

  function hold(button, busy) {
    if (button) group(button).forEach(el => { el.disabled = busy; });
  }

  // A reopened drawer: show each run still in flight beside its group and hold its buttons.
  function restore() {
    inflight.forEach((state, sig) => {
      const button = locate(sig, null);
      if (button) { show(button, state.text, state.level); hold(button, true); }
    });
  }

  // What one reading of the run says, in the drawer's words. Exported for tests. The reason is Core's verdict for the
  // run, else the step that failed; never a skipped step's "not run: step N failed".
  function describe(run) {
    const steps = Array.isArray(run && run.steps) ? run.steps : [];
    const status = run && run.status;
    const current = steps.find(s => s.status === "dispatched") || steps.find(s => s.status === "pending");
    const failedStep = steps.find(s => (s.status === "failed" || s.status === "aborted") && s.reason);
    const passedStep = [...steps].reverse().find(s => s.status === "passed" && s.reason);
    const why = (run && run.reason) || (failedStep || {}).reason || (status === "passed" ? (passedStep || {}).reason : "") || "";
    const tail = why ? " · " + why : "";
    if (status === "running") {
      return { text: (VERB[current && current.type] || "running") + "…", level: "", done: false };
    }
    if (status === "verifying") return { text: "verifying…", level: "", done: false };
    if (status === "passed") return { text: "done" + tail, level: "ok", done: true };
    // Any end with a change that may or may not have happened (a dropped connection, Core restarting mid-step).
    if (steps.some(s => s.effect === "unknown")) {
      return { text: "outcome unknown · PE checks it on the host's next read" + tail, level: "warn", done: true };
    }
    if (!TERMINAL.has(status)) return { text: (status || "waiting") + "…", level: "", done: false };
    return { text: status.replace("_", " ") + tail, level: "crit", done: true };
  }

  // Words for an answer that did not start a run, by what Core actually said. Exported for tests.
  function declined(status, data) {
    if (status === 503) return { label: "no answer · retry", level: "warn" };
    if (status >= 400) return { label: "not accepted", level: "crit" };
    const outcome = data && data.outcome;
    if (outcome === "refused") return { label: "refused", level: "warn" };
    if (outcome === "busy") return { label: "busy", level: "warn" };
    if (outcome === "timeout") return { label: "timed out · retry", level: "warn" };
    return { label: outcome || "no answer", level: "warn" };
  }

  function toLogin() {
    window.location.assign("/login?next=" + encodeURIComponent(window.location.pathname + window.location.hash));
  }

  async function follow(sig, first, executionId, what) {
    const started = Date.now();
    let misses = 0;
    let button = first;
    const end = (text, level) => {
      inflight.delete(sig);
      button = locate(sig, button);
      show(button, text, level);
      if (button) say(button, what + ": " + text, level);
      hold(button, false);
    };
    while (Date.now() - started < FOLLOW_FOR_MS) {
      await new Promise(resolve => setTimeout(resolve, POLL_MS));
      let run = null;
      try {
        const response = await fetch("/api/executions/" + encodeURIComponent(executionId), { cache: "no-store" });
        if (response.status === 401) { inflight.delete(sig); toLogin(); return; }
        if (response.ok) run = await response.json();
      } catch (_error) { /* counted below */ }
      if (!run) {
        misses += 1;
        if (misses >= 3) { end("lost track of it · see Missions", "warn"); return; }
        continue;
      }
      misses = 0;
      const now = describe(run);
      if (now.done) { end(now.text, now.level); return; }
      inflight.set(sig, { text: now.text, level: now.level });
      // The drawer may have been closed (no button: keep following quietly) or reopened (a new button: show it there).
      const here = locate(sig, button);
      if (here) { button = here; show(here, now.text, now.level); hold(here, true); }
    }
    end("still running after 10 min · see Missions", "warn");
  }

  async function post(url) {
    const response = await fetch(url, {
      method: "POST",
      cache: "no-store",
      body: new URLSearchParams({ csrf_token: csrf() }),
    });
    let data = {};
    try { data = await response.json(); } catch (_error) { /* status decides */ }
    return { response, data };
  }

  async function ask(button, url, what) {
    const sig = signature(button);
    if (inflight.has(sig)) return;                       // its run is still being followed
    hold(button, true);
    say(button, what + "…");
    let following = false;
    try {
      let { response, data } = await post(url);
      if (response.status === 401) { toLogin(); return; }
      if (data.reason === "elevation_required" && window.peElevate) {
        if (!await window.peElevate(data.error || "This needs your passphrase again.")) {
          say(button, "Nothing was done.", "warn");
          return;
        }
        ({ response, data } = await post(url));
        if (response.status === 401) { toLogin(); return; }
      }
      // `started` means an execution is running; anything else is core declining with a
      // reason worth reading rather than an error.
      if (response.ok && data.outcome === "started") {
        say(button, what + " started.", "ok");
        if (data.execution_id) {
          following = true;
          inflight.set(sig, { text: "started…", level: "" });
          show(button, "started…");
          follow(sig, button, data.execution_id, what);   // holds the group until the run ends, wherever it is drawn
        }
        return;
      }
      const words = declined(response.status, data);
      show(button, words.label, words.level);
      say(button, data.error || data.message || (what + ": " + words.label), words.level);
    } catch (_error) {
      say(button, "Could not reach the dashboard.", "crit");
    } finally {
      if (!following) hold(button, false);
    }
  }

  // UPDATE (3B): Core answers with a card, not a run. The row's status line says what happened to the request; the
  // card itself is approved where every card is.
  async function propose(button, url, what) {
    const sig = signature(button);
    if (inflight.has(sig)) return;
    hold(button, true);
    say(button, what + "…");
    show(button, "proposing an update…");
    try {
      const { response, data } = await post(url);
      if (response.status === 401) { toLogin(); return; }
      if (response.ok && data.ok && data.created) {
        show(button, "card proposed · approve it in NEEDS YOU or on Telegram", "ok");
        say(button, what + ": an approval card is waiting.", "ok");
      } else if (response.ok && data.ok) {
        show(button, "an update is already awaiting approval", "warn");
        say(button, what + ": already awaiting approval.", "warn");
      } else {
        const reason = data.reason || data.error || declined(response.status, data).label;
        show(button, "not updatable · " + reason, "warn");
        say(button, what + ": " + reason, "warn");
      }
    } catch (_error) {
      say(button, "Could not reach the dashboard.", "crit");
    } finally {
      hold(button, false);
    }
  }

  // Delegated from document, not from the drawer: #dashboard-live's contents are replaced
  // wholesale every 60 seconds, and a listener bound to anything inside it dies with the
  // swap while a listener bound to a fresh copy each time would stack up.
  //
  // A control on another host's stack carries `data-host` (multi-host level 3): the same buttons, sent to that host's
  // routes. Core decides there too; this file only picks the address.
  const enc = encodeURIComponent;
  document.addEventListener("click", event => {
    if (event.target.closest("[data-drawer-open]")) { setTimeout(restore, 0); return; }
    const stack = event.target.closest("[data-stack-act]");
    if (stack) {
      const what = stack.dataset.stackAct;
      const name = stack.dataset.stack;
      const host = stack.dataset.host;
      if (what === "down" && !window.confirm(
          "Take the " + name + " stack down" + (host ? " on " + host : "") +
          "?\n\nEvery container in it stops.")) return;
      const url = host
        ? "/api/hosts/" + enc(host) + "/stacks/" + enc(name) + "/" + enc(what)
        : "/api/stacks/" + enc(name) + "/" + enc(what);
      ask(stack, url, name + " " + what.toUpperCase());
      return;
    }
    const update = event.target.closest("[data-svc-update]");
    if (update) {
      const { stack: parent, service: name, host } = update.dataset;
      const url = (host ? "/api/hosts/" + enc(host) : "/api") + "/updates/" + enc(parent) + "/" + enc(name);
      propose(update, url, name + " UPDATE" + (host ? " on " + host : ""));
      return;
    }
    const service = event.target.closest("[data-svc-restart]");
    if (service) {
      const { stack: parent, service: name, host, container } = service.dataset;
      if (host) {
        const verb = "plain" in service.dataset ? "restart-plain" : "restart";
        ask(service, "/api/hosts/" + enc(host) + "/containers/" + enc(container) + "/" + verb,
            container + " RESTART");
        return;
      }
      ask(service,
          "/api/containers/" + encodeURIComponent(parent) + "/" +
          encodeURIComponent(name) + "/restart",
          name + " RESTART");
    }
  });
  if (typeof module !== "undefined") module.exports = { describe, declined, signature };
})();
