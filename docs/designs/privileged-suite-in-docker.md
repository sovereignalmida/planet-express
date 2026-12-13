# The privileged suite passes in Docker mode again

Status: implemented 2026-12-12 (on `v4-next`). Test-only: no product code, no release, nothing to deploy. Taken from the 4.10 "Out of scope /
next" list ("the privileged suite's Docker-mode failures ... about 90 tests").

## Context

`scripts/run_privileged_tests.sh` runs the root-only tests in a disposable environment. These are the launcher, the
cgroup containment, the helper, checkpoints and the Console under the real launcher. Its default mode is a throwaway
privileged Docker container (`python:3.13-bookworm`). Each test runs twice, under the `direct` strategy (Core is root,
mos flavour) and the `sudo` strategy (Core is an unprivileged user going through sudo, systemd flavour).

Since about 4.8.1 that run has ended with **2 failed, 194 passed, 5 skipped, 88 errors**. Earlier notes called this the
"session identity" failures. That is one of the two failures; the 88 errors have a different cause. These tests guard
the launcher's identity checks, the containment and the hard blocks, the core of the v4 safety model. While the run is
red, a real regression there would go unseen.

## Investigation (2026-12-12, Docker 29.10.2, `v4-next` at `af68b8b`)

The run was reproduced with the script as it is. Each cause was then confirmed by patching a throwaway copy inside the
container. **With all four fixes: 274 passed, 15 skipped, 0 failed.** The 15 skips are deliberate: there is no `claude`
CLI in the container (10), and some cases are root-only or sudo-only (5). All four causes are in the tests or the
script. The product code was right every time.

1. **The 88 `[sudo]` errors: no `systemd-tmpfiles` in the image.** The sudo fixture sets up a systemd-flavoured host. Its
   `socket-root-boot` step writes `/etc/tmpfiles.d/planetexpress-sessions.conf` and applies it with
   `systemd-tmpfiles --create`, which proves the entry works the way boot will use it. The Debian Python image has no
   systemd, so the step fails (`FileNotFoundError`). The fixture's `repair_all` assertion fails, and every `[sudo]` test
   in both modules errors at setup. On a real systemd host the binary is always present.
2. **The console module's `[direct]` errors: a knock-on effect of 1.** The `[sudo]` fixture failed after setup had made
   `/var/lib/pe-launcher-test/ws` owned by its Core user (uid 1500), and before `yield`, so its teardown never removed
   it. The next module's `[direct]` setup found a workspace root it did not make. It refused to take it over, which is
   correct: setup never changes a directory it did not create.
3. **`[direct]` "session identity" failure: the test's preflight call lost the session groups.** The fixture's conf gives
   every session the `adm` group (`log_groups=("adm",)`), and the probe session correctly holds `adm`. But
   `tests/launcher_core.py`'s `op_preflight` calls `run_preflight` without `log_groups`, so preflight expects no
   supplementary groups and fails the check: "uid/gid 61009, no supplementary groups". This dates from `51897c8`
   (investigation access), which added `log_groups` to `run_preflight` but not to the test's Core stand-in.
4. **`[direct]` account-in-range failure, and two hidden `[sudo]` ones: stale name, and plants that did nothing.**
   - Trust mode (`4b7783c`) renamed the check "no account or group uses the session uid range" to "only PE's own accounts
     and groups use the session uid range". The test still looks for the old name.
   - Once 1 is fixed, two `[sudo]` tests fail: "a group with members" and "a real account in the range" are *accepted* by
     the helper. That looks like a safety regression, but it is not. On the sudo host, setup's `session-access` step has
     already made PE's own `pe-s61003` account and group. The tests' `groupadd -g 61003` and `useradd -u 61003` therefore
     fail, silently because of `check=False`, and nothing is planted. The helper is shown a clean, PE-owned identity and
     rightly accepts it. Its own rules (`pe_launch.check_identity_unused`) are unchanged and correct.
   - The fix plants the condition on either host: add the member to whichever group holds the gid, and add the foreign
     account with `useradd -o`, a second account at the same uid. Each test then checks its plant took effect before it
     expects a refusal. With real plants, the helper refuses both cases on both strategies.

## Invariants

- No change under `planet_express/`. The helper, preflight and setup steps behave exactly as now.
- The tests still prove the same things on both strategies; nothing is skipped or loosened to make them pass. A plant
  that does not take effect fails the test instead of passing it.
- The sudo strategy keeps running the real `systemd-tmpfiles --create`. It is not stubbed.

## Proposed change

- **`scripts/run_privileged_tests.sh`** (docker mode): install `systemd` alongside `sudo passwd iproute2`. Only its
  binaries are needed; systemd does not run as PID 1. Mention it in the VM note, since a VM needs it too.
- **`tests/launcher_core.py`**: `op_preflight(..., log_groups=())` passes `log_groups=tuple(log_groups)` to
  `run_preflight`.
- **`tests/test_launcher_privileged.py`**:
  - the four `preflight` calls pass `log_groups=list(host.paths.log_groups)`;
  - the account test uses the current check name;
  - the "group with members" and "real account in the range" tests plant on either host and assert the plant (a
    `_group_of(gid)` helper; `useradd -o`; remove only what the test made);
  - the `host` fixture cleans its test directories (`/var/lib/pe-launcher-test`, the socket root) when its own setup
    fails, as well as at teardown. A failed setup then cannot fail the next module (cause 2).

## Acceptance criteria

1. `scripts/run_privileged_tests.sh --docker` exits 0: no failures or errors, and skips only for a missing `claude` CLI
   and the root-only or sudo-only cases.
2. Reverting the helper's member or foreign-account refusal (by hand, as a check, not committed) makes the matching
   test fail under both strategies.
3. The normal suite and `ruff check .` are unchanged and green. These files are skipped there without
   `PE_PRIVILEGED_TESTS_OK`.

## Testing plan

The Docker run above, plus the mutation check in criterion 2, both in the throwaway container. The VM mode
(`--vm HOST`) is not re-run here, because no disposable VM is set up (memory: test VMs need PE setup first). The changes
apply to it unchanged.

## Risks

- `apt-get install systemd` in the container adds about 30 MB and a few seconds to the run. That's acceptable.
- `useradd -o` makes a duplicate uid inside the throwaway container only; the test removes it.

## Out of scope / next

- Running the privileged suite in CI. It needs a privileged runner, which is an operator decision.
- The rest of the 4.10 list: the locked runtime install, `console/**` on the delegation guard, v5.

## As built (2026-12-12)

As specced.
- **`scripts/run_privileged_tests.sh`:** installs `systemd` in Docker mode, and the VM note now says what it needs.
- **`tests/launcher_core.py`:** `op_preflight` passes `log_groups`.
- **`tests/test_launcher_privileged.py`:**
  - the four preflight calls pass the fixture's groups;
  - the account test uses the current check name;
  - the two refusal tests plant on either host and assert the plant;
  - the `host` fixture runs its clean-up when its own setup fails.

**Results:**
- **Criterion 1:** `scripts/run_privileged_tests.sh --docker` exits 0: 274 passed, 15 skipped. The skips are the 10 with
  no `claude` CLI and 5 root-only or sudo-only cases.
- **Criterion 2:** in a throwaway container, both refusals were removed from `pe_launch.check_identity_unused`. Both tests
  then failed on both strategies (4 of 4), and neither left its group or account behind.
- **Fixture clean-up:** a run without `systemd` fails only the `[sudo]` tests. The console module's `[direct]` tests
  pass, and `/var/lib/pe-launcher-test` is gone afterwards.
- **Criterion 3:** the normal suite gives 7100 passed and 169 skipped, and `ruff check .` is clean.

**Second review:**
- Codex (`codex review --uncommitted`): no actionable regressions. Its own sandbox blocks sockets, so three socket tests
  failed there.
- `/code-review` (high): one finding, fixed. The two plants ran before their `try`, so a plant that failed halfway (for
  example, `groupadd` succeeds and `usermod` fails) would leave its group behind. That group would then fail the next
  module's setup, the cascade this change removes. The plants now run inside the `try`, and the `finally` undoes only
  what was made. The full Docker run and the mutation check were repeated after the fix, with the same results.
