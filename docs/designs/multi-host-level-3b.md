# Multi-host level 3B: updates on other hosts

Status: built 2026-12-13 as 4.13.0 (see "As built" at the end). Follows 4.12.2. Parent spec: `docs/designs/multi-host-level-3.md` (§2, §10).
Facts verified against `v4-next` at the 4.12.2 tag.

## 1. The problem

3A lets PE restart, start, stop and bring up or take down a stack on another host, verified by reading that host.
Updating an image is still local only. Containers on the other hosts are updated by hand, or not at all, while this
host's services get the weekly canary. The operator decided (parent §2.2): updates on other hosts
come through an approval card first; the weekly pass gets an opt-in per host, off by default, turned on after live use.

## 2. Decisions already made (operator, 2026-12-13, parent §2)

1. Authorisation is the same as local. `update.canary` stays R2 with an approval card.
2. Manual first. The weekly pass only reaches a host whose config says `updates: weekly`, default `off`.
3. Typed steps only, through the closed act channel. No shell, no session on the other host.
4. AdGuard keeps its update exception (UNRAID's secondary), with the same preface as here. The weekly pass never touches
   a guarded name.

## 3. What exists (verified)

The local sequence, `execution/engine.py:614-801` (E), `execution/actions.py` (A):

1. Re-resolve and compare the binding (E:276-301; `allow_guarded_update` only for this step).
2. Reference: `docker inspect --format {{.Config.Image}} <container>` (A:624), which must equal compose's image for the
   service (`compose config --format json <svc>`, A:604) and pass `is_canary_reference` (A:648). Digest pins and
   build-only services are refused.
3. Running ID from `compose images -q <svc>` (A:585); reference ID from `docker image inspect` (A:633), which may be missing.
4. Open the rollback window (`rollback_candidates`, 15 min), record `pre_state` (phase `pull_dispatched`).
5. `compose pull <svc>` (600 s). Same ID as running means the step passes as `not_applied`.
6. Drift re-check: the full binding again, and compose's image still equals the reference.
7. `docker tag <new> <ref>`, `compose up -d --pull never <svc>`, then the container's `.Image` must equal the new ID.
8. A 90 s watch. On failure, the automatic inverse: tag the old ID back onto the reference, `up -d --pull never`, a 30 s
   watch. Stable gives failed/`not_applied`; anything else failed/`unknown`.
9. The window is extended by 15 min on a clean apply, held when the effect is unknown, closed otherwise.

What does not carry over to another host today:
- `update.canary` has no `remote_params` / `remote_binding` (`execution/runbook.py:378-382`), so a `host` is refused.
- `ssh_act.classify` has none of the shapes steps 2, 3, 5 and 7 need, and `INSPECT_FORMAT` has no `.Config.Image`.
- `rollback_candidates` has no host column (`core/store.py:244-256`). The prune gate (`farnsworth.py:1406`) refuses
  while any window is open, so a remote window would block this host's prune for nothing.
- `startup_reconcile` and `settle_crashed_execution` inspect a canary locally (E:826, E:873-886).
- `remote.settle_reason` has no canary rule (it ends at "no rule settles this step").
- There is no dashboard route that requests an update, here or remote. Telegram `/update` is the only way in.
- `_decide_remote` is never automatic (`policy.py:216-233`). Zoidberg's pass is local only (`zoidberg.py:79-97`).

## 4. What 3B does

- `update.canary` runs on another host, the same nine steps, over new act-channel shapes.
- Before the pull, PE tags the running image `pe-hold/<project>-<service>:<exec8>` on that host, so the host's own
  cleanup cannot delete the image the inverse needs. The tag goes when the window closes.
- The rollback window knows its host. The local prune gate counts local windows only.
- A remote canary left unknown is settled by the host's next good read, like 3A's steps.
- An UPDATE button in the stack drawer, on every host, proposes the card. Telegram `/update @<host> <project> <service>`
  does the same.
- `multi_host.hosts[].updates: off | weekly`. With `weekly`, that host's eligible services join Sunday's pass, after
  this host's, one host slot at a time.

## 5. The act channel

New shapes in `ssh_act.classify`. Each takes only the arguments shown; anything else is refused, as now.

| Kind | Shape | Used for |
|------|-------|----------|
| read | `docker image inspect --format {{json .Id}} <ref>` | reference and hold IDs (step 3, inverse) |
| read | `<compose prefix> config --format json <service>` | compose's image (step 2) |
| act | `<compose prefix> pull <service>` | step 5 |
| act | `docker tag <64hex> <ref>` | step 7 and the inverse |
| act | `docker tag <64hex> pe-hold/<name>:<8hex>` | the hold tag |
| act | `docker image rm pe-hold/<name>:<8hex>` | removing the hold tag (never `-f`; never any other repository) |
| act | `<compose prefix> up -d --pull never <service>` | step 7 and the inverse |

- `INSPECT_FORMAT` gains `{{json .Config.Image}}` as `"config_image"`. The running ID comes from the existing `.Image`
  field, so `compose images -q` is not needed.
- `<ref>` must pass `is_canary_reference` (the same pattern as local) inside `classify`, so a crafted reference never
  reaches the shell.
- `config --format json` prints the service's environment, which can hold secrets. `RemoteDocker` parses only
  `services.<service>.image` and never logs, stores or returns the rest. The output limit (`MAX_OUTPUT`) applies.
- Timeouts: pull 600 s (as local), the rest the existing read and service timeouts.
- `docker image rm` of a tag removes only that tag while another tag or a container still uses the image. If nothing
  else does, it deletes the image, which is the point once the window has closed.

## 6. The step on another host

- **Catalogue.** `update.canary` gets `remote_params = RemoteServiceParams` and `remote_binding = RemoteServiceBinding`
  (both exist). R2 and the automatic rollback kind stay.
- **Binding.** The 3A service binder (`bind_service`), plus the reference rule of step 2 checked at binding, so a card is
  never shown for a service that cannot be canaried.
- **Executor.** `remote.execute` gains the `update.canary` branch, the nine steps over `RemoteDocker`. It differs from
  local in two ways:
  - after the window opens and before the pull, `docker tag <running> pe-hold/<project>-<service>:<exec8>`. If that
    fails, nothing is pulled and the step is `not_applied`;
  - the inverse first reads the hold tag's ID. If it is missing or no longer the old ID, the inverse does not run: the
    step is failed/`unknown` with "the old image is gone from <host>: roll back by hand", and Telegram says so.
- **Verification** reuses 4.12.2's rules: a read with no answer is retried until the timeout, and not seeing enough of
  the window gives `unknown`, never a guess.
- **pre_state** adds `host` and `hold_tag` to the local fields. Outputs are the same as local.

## 7. The rollback window per host

- Schema 7: `rollback_candidates.host TEXT NULL` (NULL is this host). The migration goes through the existing snapshot
  gate (`pe-snapshot.marker`, `store.py:526-539`), as 5 and 6 did.
- `open_rollback_candidate(…, host=)`. The listing and RPC (`canary.candidates`) return the host. NEEDS YOU's held
  windows say "on <host>". `canary.settle` works per row, so it needs nothing new beyond the host in its view.
- The prune gate counts `host IS NULL` windows only. PE never prunes another host.
- When a remote window closes (lapse, settle or close), PE removes that window's hold tag. A host with no answer keeps
  the tag, and the removal is retried on the host's next good read. A tag that cannot be removed is said once, never
  forced.

## 8. Unknown and reconcile

- `settle_reason` gains the canary rule. It reads the container named in the binding:
  - its `.Image` equals the pulled ID: `applied`;
  - it equals the running ID from before: `not_applied`;
  - anything else, or no container: `unknown`, checked once and left for the operator (as 3A).
- `startup_reconcile` and `settle_crashed_execution` skip the local inspect for a canary with a `host` and leave it
  unknown for the collector, as they do for 3A's remote steps.
- A held remote window stays held until its step settles, then follows the local rule.

## 9. Requests

- **Drawer.** Each row that can be canaried gets UPDATE next to RESTART, on every host, this one included. It posts to
  a new route, `POST /api/updates` (`stack`, `service`, and `host` when not local), which runs the same check as
  `/update` and proposes the card. The drawer status line says "card proposed · approve it in NEEDS YOU", or the
  refusal ("digest-pinned", "built locally", "guarded").
  Which rows get UPDATE comes from the binding rule, worked out when the page is built from what PE already read; Core
  checks again when the card is proposed.
- **Telegram.** `/update @<host> <project> <service>` proposes a card, as `/update` does here. The AdGuard preface
  applies to a guarded AdGuard on another host.
- **Card.** It names the host ("on UNRAID"), the reference and the current image ID. Approval takes the host's slot,
  as 3A's cards do.

## 10. Weekly

- Config: `multi_host.hosts[].updates: "off" | "weekly"`, default `"off"`. Anything else is a config error at start.
- After this host's pass, Zoidberg takes each `weekly` host in config order. For each it takes that host's slot
  (`try_begin_host_mutation`, `zoidberg-weekly`), runs its services one at a time with the same 20 s gap, then releases
  it. A host whose slot is busy, or that does not answer, is skipped for the week and said in the weekly report.
- Discovery uses the collector's last read of that host (`state/hosts.json`): compose containers whose project is one
  PE acts on, minus guarded names, `EXCLUDE_SERVICES` and services that fail the reference rule.
- Policy: `_decide_remote` allows `automatic` for exactly origin `zoidberg`, only `update.canary` steps, a non-guarded
  target, on a host whose config says `weekly`. Every other remote decision is unchanged. This is the one remote
  automatic rule, and it gets the second review.
- The weekly report lists each host's results under its name.

## 11. Out of scope

- Updating a container with no compose project (Unraid templates): there is nothing to pull it from that PE can verify.
- Prune or any cleanup on another host, beyond PE's own hold tags.
- Remote Repair missions (parent §11).
- Showing remote unknown steps on NEEDS YOU (TODOS, still open from 3A).

## 12. Tests

- `ssh_act`: each new shape accepted exactly, and refused with extra or reordered arguments, `-f`, another repository
  for `image rm`, a reference that fails `is_canary_reference`, or a non-hex ID.
- `RemoteDocker`: the image is the only thing read from `config --format json`, and a secret in the environment never
  appears in a reason, a log line or the store.
- The executor against the fake host: a clean update; no new image (`not_applied`); a failed pull; drift before deploy;
  a failed watch and a good inverse; a failed watch with the hold tag gone (no inverse, loud); no answer during the
  watch (`unknown`); a dropped act (`unknown`, then settled each way).
- The window: opened with the host; the local prune is not blocked by a remote window; the hold tag is removed on
  close, kept and retried when the host has no answer.
- Migration 6 to 7 with the snapshot gate, and an existing row read as local.
- Reconcile: startup and crash paths leave a remote canary unknown; `settle_reason` each way.
- Policy: weekly automatic only for exactly the rule in §10; everything else unchanged (the existing table, plus rows).
- Zoidberg: a host with `off` is never read; `weekly` hosts after local, in order, one slot each; a busy host skipped.
- Routes: `POST /api/updates` local and remote, the refusals, and the drawer render (UPDATE only where it can run).
- The local plan hash pinned at 3A still holds (no local field added).

## 13. Live acceptance

1. Pick a service on CASALAB with an update waiting (the operator chooses). UPDATE in the drawer, approve the card,
   watch the status line, see the hold tag present during the window and gone after.
2. The inverse: a throwaway compose project on CASALAB (`pe-canary-test`) whose image tag is repointed at an image that
   exits. Update it and watch the automatic inverse bring the old image back.
3. A missing old image: the same project with the hold tag removed by hand during the watch. PE says so and does not
   run the inverse.
4. Telegram `/update @casalab …` gives the same card.
5. The UNRAID AdGuard secondary: the preface, then the card. Not run unless the operator wants it.
6. Weekly: `updates: weekly` on CASALAB only, for one Sunday. Read the weekly report.

## 14. Effort and review

M. One release (4.13.0). The second review must cover: the new shapes in `ssh_act` (anything that reaches a shell
there), the hold-tag removal, the one remote automatic rule in `policy.py`, migration 7, and the reconcile paths.

## As built (4.13.0, 2026-12-13)

**Where it lives.**
- `integrations/ssh_act.py`: the seven shapes, `is_reference` (the one `runbook.IMAGE_REFERENCE_PATTERN`), `hold_tag`,
  `is_hold`, `INSPECT_FORMAT`'s `config_image`.
- `execution/remote.py`: `RemoteDocker.image_id` / `compose_image`, `canary_reference`, the AdGuard exception in
  `bind_service` / `recheck_service`, `_canary` / `_canary_up`, the canary rule in `settle_reason`, `release_holds`.
- `execution/policy.py`: `host_updates_weekly` and the one remote automatic rule in `_decide_remote`.
- `core/store.py`: schema 7 (`host`, `hold_tag`, `hold_released_at`, `hold_note`), `remote_holds_to_release`,
  `mark_hold_released`; `any_open_rollback_candidate` counts `host IS NULL` only.
- `application/command_service.py`: `propose_update` (the drawer, both hosts), `update_preface`, `update.canary` in
  `build_remote_runbook`, `preface` / `allow_guarded_update` on `propose_remote`.
- `agents/zoidberg.py`: `weekly_hosts`, `remote_services`, `run_remote_update_pass`. `agents/farnsworth.py`:
  `_run_remote_weekly` after the local pass, `/update @<host>`, `release_holds` after each good read.
- Dashboard: `POST /api/updates/<stack>/<service>` and `/api/hosts/<host>/updates/<stack>/<service>` (RPC
  `update.propose`, origin `dashboard`), UPDATE in both drawer templates, `propose()` in `static/stacks.js`.

**Different from the spec above:**
- **The hold tag is removed on the host's first good read after its window ends**, not at the moment it closes. One
  rule covers a close, a lapse and a settle, and a host with no answer is simply retried. It is skipped while that
  host's slot is held, so it never runs beside a change there.
- **The running ID comes from the container's `.Image`** (already in `INSPECT_FORMAT`), so `compose images -q` was not
  needed. The new container is watched by name (a recreate gives it a new ID).
- **The card** names the host and says "Update <HOST> · <project>/<service> to the current image". The reference and image
  IDs are in the step's record and outputs, not on the card.
- **Discovery for the weekly pass** does not pre-check the reference rule. Binding checks it live and the service is
  reported as skipped with the reason.
- **`/patchnow` stays this host's.** The other hosts join only the scheduled pass. A local pass that waited its hour
  for a busy host and gave up skips the other hosts that week too.
- **A failed hold tag or pull, or one with no answer, is `not_applied`**: neither changes the running service. Only a
  recreate with no answer is `unknown`.
- **§8's settle rule is the local one** (`engine._reconcile_canary`): only "still the old image, not rolling back" settles
  (`not_applied`). A new image that was never watched, or an old one restored mid-rollback, stays `unknown` with its
  window held for a person. The draft settled the new image as `applied`.
- **The weekly pass skips containers that are not running** (`up -d` would start them), still runs on the other hosts
  in a week this host was too busy for its own pass, runs without Amy's hook (which reads this host) and marks the
  container changing for the collector, as an approved remote run does. A hold tag whose removal Docker could not answer
  ("cannot connect to the Docker daemon") is retried on the next good read.

**Review.** Codex was unavailable (usage limit, still at 22:05). `/code-review high` found ten, all fixed: Amy's hook
on a remote automatic run, `changing` not marked for the weekly pass, a bare YAML `off` read as false, the settle rule
more optimistic than the local one, the other hosts skipped when this host was busy, stopped services started, no
follow-up after a preface when the card failed, the window closed on an unexpected exception, a transient Docker error
leaving a hold tag for good, and the policy comment still saying nothing remote is automatic.

**Tests.** `tests/test_multi_host_level3.py` (3B section): the shapes both ways, the hold-tag name, the config read
for its image only (the fake environment's secret never reaches the store), a clean update with the hold set and
released, no newer image, a failed watch with a good inverse, a missing hold (no inverse, held), drift during the pull,
no answer to the recreate (unknown, then settled), a digest pin and a mismatched reference (no card), the local prune not
blocked, startup reconcile, AdGuard (card and preface, never weekly or direct), the one automatic rule, the config check,
the weekly pass (slot, report) and a busy host, migration 6 to 7. Routes and the drawer render in
`tests/test_scruffy_routes.py`; UPDATE in `tests/js/stacks.test.js`.

## Live acceptance (2026-12-14, 4.13.0)

1. **UPDATE, CASALAB arr4k/radarr4k:** passed. `51a9ac2a9eb4` to `07d984c203ea`, healthy; the hold tag
   `pe-hold/arr4k-radarr4k:<run>` was there during the window and removed 6 s after it ended.
2. **The inverse, `pe-canary-test`** (Alpine 3.19 tagged locally as `alpine:latest`, a command that exits on any other
   version): passed. The watch failed (`status=exited`), the inverse brought back 3.19; failed/`not_applied`, the hold
   tag removed on the next read.
3. **The hold tag removed by hand during the watch:** passed. No inverse; failed/`unknown` with "the old image is gone
   from casalab … roll back by hand", window held.
4. **Telegram `/update @casalab pe-canary-test canary`:** passed. The same card, origin telegram; ran as step 2.
5. **AdGuard:** skipped by the operator.
6. **Weekly for one Sunday:** not yet run.

Found on the way, fixed in 4.13.1: step 3's unknown step showed only in the drawer (now OUTCOME UNKNOWN on NEEDS YOU,
with CHECKED); the local weekly pass could start a stopped service; and, outside 3B, one stale network sharer
(CASA_TUBEHAUS_BGUTIL) had withheld every launch link on this host for a week.
