// Node tests for static/poll.js's pure helpers (4.10.1): a fetched page reloads the open one only when both carry a
// build id and the ids differ.
const assert = require("assert");
const P = require("../../static/poll.js");

const doc = build => ({
  querySelector: selector => (selector === 'meta[name="pe-build"]' && build !== undefined
    ? { getAttribute: name => (name === "content" ? build : null) } : null),
});

assert.strictEqual(P.buildOf(doc("abc123def456")), "abc123def456");
assert.strictEqual(P.buildOf(doc(undefined)), null);
assert.strictEqual(P.buildOf(doc("")), null);
assert.strictEqual(P.buildOf(null), null);

assert.strictEqual(P.buildChanged(doc("abc123def456"), doc("abc123def456")), false);
assert.strictEqual(P.buildChanged(doc("abc123def456"), doc("0123456789ab")), true);
assert.strictEqual(P.buildChanged(doc(undefined), doc("0123456789ab")), false);    // the open page is from before 4.10.1
assert.strictEqual(P.buildChanged(doc("abc123def456"), doc(undefined)), false);    // an error page, or a rollback
assert.strictEqual(P.buildChanged(doc(""), doc("0123456789ab")), false);
// A reload waits while it would lose the operator's work.
const page = ({ dialog = false, busy = false, active = { tagName: "BODY" } } = {}) => ({
  querySelector: selector => (selector === "dialog[open]" && dialog) || (selector === '[aria-busy="true"]' && busy) ? {} : null,
  activeElement: active,
});
assert.strictEqual(P.reloadWouldLoseWork(page(), []), false);
assert.strictEqual(P.reloadWouldLoseWork(page({ dialog: true }), []), true);        // passphrase or config review open
assert.strictEqual(P.reloadWouldLoseWork(page({ busy: true }), []), true);          // a decision in flight
for (const tagName of ["INPUT", "TEXTAREA", "SELECT"]) {
  assert.strictEqual(P.reloadWouldLoseWork(page({ active: { tagName } }), []), true);
}
assert.strictEqual(P.reloadWouldLoseWork(page({ active: { tagName: "DIV", isContentEditable: true } }), []), true);
assert.strictEqual(P.reloadWouldLoseWork(page({ active: null }), []), false);
assert.strictEqual(P.reloadWouldLoseWork(page(), [() => false, () => false]), false);
assert.strictEqual(P.reloadWouldLoseWork(page(), [() => false, () => true]), true);  // a config draft, a settle
assert.strictEqual(P.reloadWouldLoseWork(page(), [() => { throw new Error("x"); }]), true);   // a broken check holds
console.log("all passed");
