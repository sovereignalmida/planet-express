// The Hosts tab's controls for another host's containers and stacks (multi-host level 3).
//
// Core decides everything: the policy, whether the passphrase is needed again, and the binding, which it reads live over SSH.
// This posts, prompts once on `elevation_required`, and says the answer. Same shape as stacks.js on the Overview.
(() => {
  const csrf = () => document.querySelector('meta[name="csrf-token"]').content;

  function say(near, text, level) {
    const foot = near.closest("[data-remote-controls]")?.querySelector("[data-remote-foot]");
    if (!foot) return;
    foot.textContent = text;
    foot.dataset.level = level || "";
  }

  async function post(url) {
    const response = await fetch(url, { method: "POST", cache: "no-store", body: new URLSearchParams({ csrf_token: csrf() }) });
    let data = {};
    try { data = await response.json(); } catch (_error) { /* status decides */ }
    return { response, data };
  }

  async function ask(button, url, what) {
    button.disabled = true;
    say(button, what + "… (reading the host over SSH)");
    try {
      let { response, data } = await post(url);
      if (response.status === 401) {
        window.location.assign("/login?next=" + encodeURIComponent(window.location.pathname + window.location.hash));
        return;
      }
      if (data.reason === "elevation_required" && window.peElevate) {
        if (!await window.peElevate(data.error || "This needs your passphrase again.")) { say(button, "Nothing was done.", "warn"); return; }
        ({ response, data } = await post(url));
      }
      if (!response.ok) { say(button, data.error || (what + " was refused."), "crit"); return; }
      if (data.outcome === "started") say(button, what + " started. Watch it in Actions.", "ok");
      else say(button, data.message || (what + ": " + (data.outcome || "no answer")), "warn");
    } catch (_error) {
      say(button, "Could not reach the dashboard.", "crit");
    } finally {
      button.disabled = false;
    }
  }

  document.addEventListener("click", event => {
    const stack = event.target.closest("[data-remote-stack]");
    if (stack) {
      const { remoteStack: what, host, stack: name } = stack.dataset;
      if (what === "down" && !window.confirm("Take " + name + " down on " + host + "?\n\nEvery container in it stops and is removed.")) return;
      ask(stack, "/api/hosts/" + encodeURIComponent(host) + "/stacks/" + encodeURIComponent(name) + "/" + encodeURIComponent(what),
          host + ": " + name + " " + what.toUpperCase());
      return;
    }
    const container = event.target.closest("[data-remote-container]");
    if (container) {
      const { remoteContainer: what, host, container: name } = container.dataset;
      if (what === "stop" && !window.confirm("Stop " + name + " on " + host + "?")) return;
      ask(container, "/api/hosts/" + encodeURIComponent(host) + "/containers/" + encodeURIComponent(name) + "/" + encodeURIComponent(what),
          host + ": " + name + " " + (what === "restart-plain" ? "RESTART" : what.toUpperCase()));
    }
  });
})();
