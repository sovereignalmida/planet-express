// poll.js — the one visibility-aware poller, shared by dashboard.js and panels.js (rc14.7.3).
// window.pePollWhileVisible(fn, intervalMs): call fn every intervalMs while the tab is visible, never
// two at once, and once on becoming visible again if the last success is older than one interval.
// window.peReloadIfRebuilt(freshDoc): reload the page when a freshly fetched one came from another run of the
// dashboard (a deploy restarts it), unless that would lose the operator's work (4.10.1). Scripts holding such work
// register a check: (window.peReloadHolds = window.peReloadHolds || []).push(function () { return busy; }).
(function () {
  "use strict";

  // The page's <meta name="pe-build">, or null. A page without one (an older release, an error page) never
  // counts as a different build, so it can never start a reload.
  function buildOf(doc) {
    var meta = doc && doc.querySelector ? doc.querySelector('meta[name="pe-build"]') : null;
    var value = meta ? meta.getAttribute("content") : null;
    return value ? value : null;
  }

  function buildChanged(currentDoc, freshDoc) {
    var current = buildOf(currentDoc);
    var fresh = buildOf(freshDoc);
    return current !== null && fresh !== null && current !== fresh;
  }

  // Whether reloading now would lose something: a dialog (passphrase, config review), a focused field someone is
  // typing in, a request marked busy (approvals), or work a script registered (a config draft, an apply, a settle).
  function reloadWouldLoseWork(doc, holds) {
    if (doc.querySelector("dialog[open]") || doc.querySelector('[aria-busy="true"]')) return true;
    var active = doc.activeElement;
    if (active && (active.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName || ""))) return true;
    for (var i = 0; i < holds.length; i++) {
      try { if (holds[i]()) return true; } catch (_error) { return true; }   // a broken check holds, never reloads
    }
    return false;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { buildOf: buildOf, buildChanged: buildChanged, reloadWouldLoseWork: reloadWouldLoseWork };
    return;                                     // node tests: the pure helpers only
  }

  window.peReloadHolds = window.peReloadHolds || [];

  // fn resolves to true only on success; skipped/failed reads do not reset
  // freshness. The initial server-rendered view starts fresh.
  function pollWhileVisible(fn, intervalMs) {
    var timer = null;
    var inFlight = false;
    var lastSuccess = Date.now();

    function poll() {
      if (inFlight || document.visibilityState !== "visible") return;
      inFlight = true;
      Promise.resolve().then(fn).then(function (success) {
        if (success === true) lastSuccess = Date.now();
        inFlight = false;
      }, function () {
        inFlight = false;
      });
    }

    function visibilityChanged() {
      if (timer !== null) clearInterval(timer);
      timer = null;
      if (document.visibilityState !== "visible") return;
      if (Date.now() - lastSuccess > intervalMs) poll();
      timer = setInterval(poll, intervalMs);
    }

    document.addEventListener("visibilitychange", visibilityChanged);
    visibilityChanged();
  }

  window.pePollWhileVisible = pollWhileVisible;
  // The refreshes swap only their live regions, so the rest of an open page (footer, top bar, scripts,
  // styles) would stay from before a deploy until someone reloaded by hand (4.10.1).
  // Returns true when it reloaded. Held, it returns false and the caller swaps as before; the next refresh asks again.
  window.peReloadIfRebuilt = function (freshDoc) {
    if (!buildChanged(document, freshDoc) || reloadWouldLoseWork(document, window.peReloadHolds)) return false;
    window.location.reload();
    return true;
  };
})();
