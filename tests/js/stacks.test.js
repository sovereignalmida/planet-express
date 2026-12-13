// Node tests for static/stacks.js (docs/designs/multi-host-level-3-ui.md, and the 4.12 live follow-up):
//   * a control without `data-host` posts to this host's route exactly as before; with `data-host`, to that host's route;
//   * after "started", the run is followed in its group's status slot -- restarting…, verifying…, done -- from Core's
//     record of the run (/api/executions/<id>); the drawer foot keeps the sentence; a reopened drawer shows it again.
// Run against a fake document.
const assert = require("assert");

let clickHandler = null;
const posted = [];
let runs = {};                       // execution id -> readings returned in turn by GET /api/executions/<id>
let drawn = [];                      // the action buttons the open drawer holds (document.querySelectorAll)
global.window = { confirm: () => true, location: { pathname: "/", hash: "", assign: url => { window.went = url; } },
                  peStacksPollMs: 1 };
const span = () => ({ classList: { contains: c => c === "pe-act-live" }, dataset: {}, textContent: "", title: "" });
global.document = {
  addEventListener: (type, fn) => { if (type === "click") clickHandler = fn; },
  querySelector: selector => (selector === 'meta[name="csrf-token"]' ? { content: "tok" } : null),
  querySelectorAll: () => drawn.filter(el => el.isConnected !== false),
  createElement: span,
};
let answer = () => ({ outcome: "started" });
global.fetch = async (url, options = {}) => {
  if (options.method === "POST") {
    posted.push(url);
    const body = answer(url);
    return { status: body.status || 200, ok: !body.status || body.status < 400, json: async () => body };
  }
  const id = url.split("/").pop();
  if (id === "expired") return { status: 401, ok: false, json: async () => ({}) };
  const queue = runs[id] || [];
  const reading = queue.length > 1 ? queue.shift() : queue[0];
  return { status: 200, ok: true, json: async () => reading };
};
global.URLSearchParams = URLSearchParams;

const S = require("../../static/stacks.js");
assert.ok(clickHandler, "stacks.js binds one click listener on document");

// A drawer group (a row's actions, or a stack's UP/DOWN) with its foot; buttons in it match their attribute selector.
function makeGroup() {
  const foot = { textContent: "", dataset: {} };
  const drawer = { querySelector: sel => (sel === "[data-drawer-foot]" ? foot : null) };
  const parent = {
    foot, buttons: [], live: null,
    querySelectorAll: () => parent.buttons,
    querySelector: sel => (sel === ".pe-act-live" ? parent.live : null),
    append: line => { parent.live = line; },     // the status is the group's own line, appended (4.12.2)
  };
  parent.add = (attribute, dataset) => {
    const el = {
      dataset, disabled: false, parentElement: parent, previousElementSibling: null, isConnected: true,
      closest: sel => (sel === `[${attribute}]` ? el : sel === "[data-drawer]" ? drawer : null),
    };
    parent.buttons.push(el);
    drawn.push(el);
    return el;
  };
  return parent;
}
const control = (attribute, dataset) => makeGroup().add(attribute, dataset);
const wait = ms => new Promise(r => setTimeout(r, ms));
const click = async el => { clickHandler({ target: el }); await wait(30); };
const step = (status, extra = {}) => ({ n: 1, type: "service.restart", status, effect: null, reason: null, ...extra });

(async () => {
  // ── addresses ──
  await click(control("data-stack-act", { stackAct: "up", stack: "money" }));
  await click(control("data-stack-act", { stackAct: "down", stack: "money2" }));
  await click(control("data-svc-restart", { svcRestart: "", stack: "money", service: "actual_server" }));
  assert.deepStrictEqual(posted.splice(0), [
    "/api/stacks/money/up", "/api/stacks/money2/down", "/api/containers/money/actual_server/restart",
  ]);
  await click(control("data-stack-act", { stackAct: "up", stack: "paperless", host: "casamacmini" }));
  await click(control("data-stack-act", { stackAct: "down", stack: "arr4k", host: "casalab" }));
  await click(control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_SONARR" }));
  await click(control("data-svc-restart", { svcRestart: "", host: "unraid", container: "homepage", plain: "" }));
  assert.deepStrictEqual(posted.splice(0), [
    "/api/hosts/casamacmini/stacks/paperless/up", "/api/hosts/casalab/stacks/arr4k/down",
    "/api/hosts/casalab/containers/CASA4K_SONARR/restart", "/api/hosts/unraid/containers/homepage/restart-plain",
  ]);
  await click(control("data-svc-restart", { svcRestart: "", host: "casalab", container: "a/b?c" }));
  assert.deepStrictEqual(posted.splice(0), ["/api/hosts/casalab/containers/a%2Fb%3Fc/restart"]);

  // ── describe: Core's record in the drawer's words ──
  assert.deepStrictEqual(S.describe({ status: "running", steps: [step("dispatched")] }),
                         { text: "restarting…", level: "", done: false });
  assert.strictEqual(S.describe({ status: "running", steps: [step("dispatched", { type: "stack.up" })] }).text, "bringing up…");
  assert.strictEqual(S.describe({ status: "verifying", steps: [step("dispatched")] }).text, "verifying…");
  assert.deepStrictEqual(S.describe({ status: "passed", reason: "healthy for 15s", steps: [step("passed")] }),
                         { text: "done · healthy for 15s", level: "ok", done: true });
  // The step that failed says why; a skipped later step's "not run: step 1 failed" never does.
  const failed = S.describe({ status: "failed", reason: null, steps: [
    step("failed", { reason: "status=exited" }), step("skipped", { n: 2, reason: "not run: step 1 failed" })] });
  assert.deepStrictEqual(failed, { text: "failed · status=exited", level: "crit", done: true });
  assert.strictEqual(S.describe({ status: "failed", reason: "failed to start", steps: [step("pending")] }).text,
                     "failed · failed to start");
  // An interrupted run whose change may have happened is unknown, not a red failure.
  const interrupted = S.describe({ status: "interrupted", steps: [
    step("failed", { effect: "unknown", reason: "the engine stopped unexpectedly" })] });
  assert.strictEqual(interrupted.level, "warn");
  assert.match(interrupted.text, /^outcome unknown/);

  // ── declined: what Core actually said ──
  assert.strictEqual(S.declined(200, { outcome: "refused" }).label, "refused");
  assert.strictEqual(S.declined(200, { outcome: "busy" }).label, "busy");
  assert.strictEqual(S.declined(200, { outcome: "timeout" }).label, "timed out · retry");
  assert.strictEqual(S.declined(503, { error: "host slow, retry" }).label, "no answer · retry");
  assert.strictEqual(S.declined(404, {}).label, "not accepted");

  // ── following a run in its group ──
  answer = () => ({ outcome: "started", execution_id: "abc123" });
  const seen = [];
  runs = { abc123: [
    { status: "running", steps: [step("dispatched")] },
    { status: "verifying", steps: [step("dispatched")] },
    { status: "passed", reason: "healthy for 16s", steps: [step("passed")] },
  ] };
  const button = control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_RADARR" });
  const watch = setInterval(() => {
    const live = button.parentElement.live;
    if (live && seen[seen.length - 1] !== live.textContent) seen.push(live.textContent);
  }, 0);
  clickHandler({ target: button });
  assert.strictEqual(button.disabled, true, "the group waits while its run is followed");
  await wait(120);
  clearInterval(watch);
  assert.strictEqual(button.parentElement.live.textContent, "done · healthy for 16s");
  assert.strictEqual(button.parentElement.live.dataset.level, "ok");
  assert.ok(seen.includes("verifying…"), seen.join(" | "));
  assert.strictEqual(button.parentElement.foot.textContent, "CASA4K_RADARR RESTART: done · healthy for 16s");
  assert.strictEqual(button.disabled, false);
  posted.splice(0);

  // UP and DOWN of one stack share one status slot and are held together.
  runs = { up1: [...Array(12)].map(() => ({ status: "running", steps: [step("dispatched", { type: "stack.up" })] })).concat([
                 { status: "passed", reason: "all 5 containers stable for 16s", steps: [step("passed")] }]) };
  answer = () => ({ outcome: "started", execution_id: "up1" });
  const pair = makeGroup();
  const up = pair.add("data-stack-act", { stackAct: "up", stack: "paperless", host: "casamacmini" });
  const down = pair.add("data-stack-act", { stackAct: "down", stack: "paperless", host: "casamacmini" });
  clickHandler({ target: up });
  await wait(1);
  assert.ok(up.disabled && down.disabled, "both buttons of the pair wait");
  await wait(80);
  assert.strictEqual(pair.live.textContent, "done · all 5 containers stable for 16s");
  assert.ok(!up.disabled && !down.disabled);
  posted.splice(0);

  // Closed and reopened mid-run: the new drawer's button shows the run and is held; a second click posts nothing.
  runs = { long: [...Array(40)].map((_, k) => ({ status: k < 20 ? "running" : "verifying", steps: [step("dispatched")] }))
    .concat([{ status: "passed", reason: "healthy for 15s", steps: [step("passed")] }]) };
  answer = () => ({ outcome: "started", execution_id: "long" });
  window.peStacksPollMs = 1;
  const before = control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_SONARR" });
  clickHandler({ target: before });
  await wait(3);
  drawn.forEach(el => { el.isConnected = false; });                    // the drawer closed: every node in it is gone
  const again = control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_SONARR" });
  clickHandler({ target: { closest: sel => (sel === "[data-drawer-open]" ? {} : null) } });   // it reopened
  await wait(5);
  assert.strictEqual(again.disabled, true, "the reopened drawer holds the running group");
  assert.ok(again.parentElement.live && /…$/.test(again.parentElement.live.textContent));
  await click(again);
  assert.deepStrictEqual(posted.splice(0), ["/api/hosts/casalab/containers/CASA4K_SONARR/restart"]);  // only the first
  await wait(200);
  assert.strictEqual(again.parentElement.live.textContent, "done · healthy for 15s");
  assert.strictEqual(again.disabled, false);

  // A refusal is said in the slot with Core's own reason in the foot.
  answer = () => ({ outcome: "refused", message: "cooling down: last attempt 6m ago" });
  const refused = control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_JELLY" });
  await click(refused);
  assert.strictEqual(refused.parentElement.live.textContent, "refused");
  assert.strictEqual(refused.parentElement.foot.textContent, "cooling down: last attempt 6m ago");
  assert.strictEqual(refused.disabled, false);
  posted.splice(0);

  // A session that expires mid-run goes to login, not to a green "started" left in the foot.
  answer = () => ({ outcome: "started", execution_id: "expired" });
  await click(control("data-svc-restart", { svcRestart: "", host: "casalab", container: "CASA4K_X" }));
  assert.match(window.went || "", /^\/login\?next=/);
  posted.splice(0);

  // UPDATE (3B) asks for a card, here or on another host, and says what became of the request.
  answer = () => ({ ok: true, created: true, approval_id: "a1", reason: "awaiting approval" });
  const upd = control("data-svc-update", { svcUpdate: "", host: "casalab", stack: "arr4k", service: "sonarr4k" });
  await click(upd);
  await click(control("data-svc-update", { svcUpdate: "", stack: "money", service: "actual_server" }));
  assert.deepStrictEqual(posted.splice(0), ["/api/hosts/casalab/updates/arr4k/sonarr4k", "/api/updates/money/actual_server"]);
  assert.match(upd.parentElement.live.textContent, /^card proposed/);
  assert.strictEqual(upd.parentElement.live.dataset.level, "ok");
  assert.strictEqual(upd.disabled, false);
  answer = () => ({ ok: false, created: false, approval_id: null, reason: "x@sha256:1 is not a canary-eligible image reference" });
  const pinned = control("data-svc-update", { svcUpdate: "", host: "casalab", stack: "arr4k", service: "pinned" });
  await click(pinned);
  assert.match(pinned.parentElement.live.textContent, /^not updatable · .*canary-eligible/);
  answer = () => ({ ok: true, created: false, approval_id: "a1", reason: "already awaiting approval" });
  const twice = control("data-svc-update", { svcUpdate: "", stack: "money", service: "actual_server" });
  await click(twice);
  assert.strictEqual(twice.parentElement.live.textContent, "an update is already awaiting approval");
  posted.splice(0);

  // DOWN asks first, and a refusal posts nothing.
  window.confirm = () => false;
  await click(control("data-stack-act", { stackAct: "down", stack: "arr4k", host: "casalab" }));
  assert.deepStrictEqual(posted, []);
  console.log("all passed");
})().catch(error => { console.error(error); process.exit(1); });
