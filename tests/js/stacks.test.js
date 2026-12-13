// Node tests for static/stacks.js's addresses (docs/designs/multi-host-level-3-ui.md): a control without `data-host` posts to
// this host's route exactly as before; with `data-host`, to that host's route. Run against a fake document.
const assert = require("assert");

let clickHandler = null;
const posted = [];
global.window = { confirm: () => true, location: { pathname: "/", hash: "" } };
global.document = {
  addEventListener: (type, fn) => { if (type === "click") clickHandler = fn; },
  querySelector: selector => (selector === 'meta[name="csrf-token"]' ? { content: "tok" } : null),
};
global.fetch = async url => { posted.push(url); return { status: 200, ok: true, json: async () => ({ outcome: "started" }) }; };
global.URLSearchParams = URLSearchParams;

require("../../static/stacks.js");
assert.ok(clickHandler, "stacks.js binds one click listener on document");

// A control: matches its own attribute selector, sits in no drawer (so the message has nowhere to go, which is fine here).
const control = (attribute, dataset) => {
  const el = { dataset, disabled: false, closest: sel => (sel === `[${attribute}]` ? el : null) };
  return el;
};
const click = async el => { clickHandler({ target: el }); await new Promise(r => setImmediate(r)); };

(async () => {
  await click(control("data-stack-act", { stackAct: "up", stack: "money" }));
  await click(control("data-stack-act", { stackAct: "down", stack: "money" }));
  await click(control("data-svc-restart", { svcRestart: "", stack: "money", service: "actual_server" }));
  assert.deepStrictEqual(posted.splice(0), [
    "/api/stacks/money/up", "/api/stacks/money/down", "/api/containers/money/actual_server/restart",
  ]);

  await click(control("data-stack-act", { stackAct: "up", stack: "paperless", host: "casamacmini" }));
  await click(control("data-stack-act", { stackAct: "down", stack: "arr4k", host: "casalab" }));
  await click(control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_SONARR" }));
  await click(control("data-svc-restart", { svcRestart: "", host: "unraid", container: "homepage", plain: "" }));
  assert.deepStrictEqual(posted.splice(0), [
    "/api/hosts/casamacmini/stacks/paperless/up", "/api/hosts/casalab/stacks/arr4k/down",
    "/api/hosts/casalab/containers/CASA4K_SONARR/restart", "/api/hosts/unraid/containers/homepage/restart-plain",
  ]);

  // Names are encoded, never spliced raw into the path.
  await click(control("data-svc-restart", { svcRestart: "", host: "casalab", container: "a/b?c" }));
  assert.deepStrictEqual(posted.splice(0), ["/api/hosts/casalab/containers/a%2Fb%3Fc/restart"]);

  // DOWN asks first, and a refusal posts nothing.
  window.confirm = () => false;
  await click(control("data-stack-act", { stackAct: "down", stack: "arr4k", host: "casalab" }));
  assert.deepStrictEqual(posted, []);
  console.log("all passed");
})().catch(error => { console.error(error); process.exit(1); });
