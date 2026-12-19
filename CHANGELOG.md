# Changelog

All notable changes to Planet Express will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [5.4.2] - 2026-12-19

The Console can set up a new stack, and knows when its check failed (live: a Journiv stack came up healthy and PE still called
the run failed, then the agent re-planned instead of fixing anything).

### Added
- **A plan may create a new stack** (`scope.new_stacks`, up to 4). It is leased like a stack. PE refuses it if the folder already
  exists and is not empty, both at confirm and when the run starts. The checkpoint records it as created. **Undo takes it away**:
  `docker compose -p <folder name> down --remove-orphans` (never `-v`), then the folder is moved, never deleted, to
  `<stacks root>/.pe-undone/<checkpoint>-<name>`. An empty folder you made beforehand stays; only what the run put in it moves.
  Undo will not touch a folder that is no longer the one the run left. It refuses a stack whose compose files now name another
  project, and asks first when its compose files were changed since the run. The Console and the Record say what Undo removed.
- **A check that cannot pass on this host is refused before Confirm.** PE probes its own reverse proxy (every 10 minutes): when
  the certificate for `*.<lan_only_domain>` does not verify on this host, an https check of a LAN name is refused with the reason.
  PLAN_FORMAT.md says so, and Hull diagnostics shows a finding with the fix. A proxy's default certificate for another name
  does not count, and a page never waits on the probe.
- **The agent's turn starts from what PE saw.** An operator's message is preceded by PE's own lines since the agent last spoke,
  and by each failed check of the run with the reason PE recorded. BRIEF.md tells the agent to find out why before planning
  again, and to tell you about a cause outside the stack.

### Fixed
- **Every failed check says why.** "connection failed (SSLCertVerificationError: CA cert does not include key usage extension)",
  not just the class name. Other failures carry their reason too: a refused connection, a timeout, a missing file, an exec
  probe's exit code. Nothing the far side sent is copied.
- **The run's line in the conversation names each failed check with its reason** (up to three, then "+N more").

### Process
- Reviewed by Codex (three findings), Antigravity with Gemini (six important, several nits) and Claude's `/code-review high`
  (five important, five nits); all fixed or answered in the design note's As-built section. Codex re-checked the fixes (two more findings: a new
  stack whose project name matches another stack's, and the Telegram confirm card; both fixed).

## [5.4.1] - 2026-12-19

A second look at 5.3 and 5.4, which shipped with a thinner review than the rest of 5.x.

### Fixed
- **"Ask the Console" on a down router now opens the Console with its request written.** The 5.4 link carried free text
  (`?ask=`), which the Console page ignores on purpose since 5.2, so it opened empty. It now carries only the router's name,
  checked on both ends, and PE writes the request.
- **Zoidberg reads the latest canary pass.** He counted a rolled-back update twice and looked back over the last 20 entries,
  so one old failure kept him worried for weeks.
- **A resolved incident takes its pending restart proposal with it,** whether a scan, a repair or you resolved it. Left
  pending, the proposal stayed on NEEDS YOU although approving it always failed, and if the incident came back it blocked a
  new proposal for an hour. Its Telegram card (on a dismissal) and its Record row now say "no longer needed".
- **DISMISS is not offered while Core needs a full scan first** (it refused every one until then).
- **Bender counts from one source.** On a filtered Record he mixed the filtered total with unfiltered outcome counts, and an
  empty filter said "Nothing in the record yet".
- **Zapp is calm only when NEEDS YOU is.** He said "Nothing awaits my command!" above "Missions waiting on you could not be read".
- **The crew strip on NEEDS YOU and Updates refreshes every minute** with the panels below it (the Record and Memory pages
  have no live refresh; their strips change on reload, like the rest of those pages).
- **A Console link with a trailing newline in its name is refused** (the router and the 5.2 repair links).
- **"Open <host>" on a down router appears only for a host that has a drawer**, and its link is encoded.

### Added
- Tests for every crew strip on its page (also with Core unreachable and with missions off), the router link and its refusals.
- "As built" notes for 5.3 and 5.4.

### Process
- Reviewed again by Codex (`v5.2.1..v5.4.0`: no findings) and Antigravity with Gemini (six findings, all fixed above). The
  fixes themselves were reviewed by Claude's `/code-review high` (nine findings: seven fixed, two left, see the 5.4 design note)
  and Codex (one finding, fixed).
- The second-review gate names Antigravity with a Gemini model as the reviewer when Codex is unavailable: a different model
  family, never another Claude.

## [5.4.0] - 2026-12-19

5.4 finishes the v5 UI redesign (`docs/designs/v5.4-remaining-tabs-and-phone-nav.md`): Crew Voice strips across every
domain, Network down-router actions, responsive phone nav across all pages, and the Overview stack drawer fix.

### Added
- **Crew Voice strips across every domain.** Farnsworth's "Good news, everyone!" bar moves to the top of Overview, and
  each crew member now reports in at the top of their own tab/page using one shared `<aside class="crew-voice">` strip:
  Farnsworth (Overview), Leela (Network), Hermes (Backups), Bender (Missions › Record), Zapp Brannigan (Missions › Needs
  You), Dr. Zoidberg (Missions › Updates), Amy (Memory), and Scruffy (Config).
- **Network tab actions for down routers.** When Traefik reports a down router, a `.net-down-strip` banner at the top of
  the Routing Matrix lists it with **Open `<stack>`**, **Container**, and **Ask the Console** actions.

### Changed
- **Unified phone navigation (`<= 760px`) across every page.** `_topbar.html` adds `aria-current="page"` on the active
  tab and stacks cleanly on phones (brand + SCAN/LOG OUT on row 1, full-width scrollable `.tabs` with `40px` tap targets
  on row 2, compact status on row 3). Backups, Config, Network, and Crew stack cleanly on narrow viewports.
- **Crew computer log** drops the obsolete `› hosts` line (Hosts folded into Overview in 5.1).

### Fixed
- **Overview stack drawer overlap.** Dual-route services with a widget dot (e.g. `audiobookshelf`, `immich-server`) no
  longer paint `LAN ↗` over the service name: `.pe-drawer-actions` wraps cleanly at `225px` and long names truncate with
  ellipsis.

## [5.3.0] - 2026-12-19

5.3 brings Missions, Memory and the Console rail onto the v5 design system (`docs/designs/v5.3-missions-and-console.md`),
and lets operators dismiss any open incident.

### Changed
- **The Record (`/missions`) is readable at a glance.** The three filter rows collapse into one compact bar; each row
  leads with an outcome pill, `15px` title, and right-aligned timestamp, followed by concise metadata (`$0.14 (14 calls)`)
  and `13.5px` body detail.
- **Mission pages (`/missions/<id>`) without raw JSON.** Approval scope, verification checks, verification results,
  artifacts, and every live event kind (`state`, `artifact`, `decision`, `tool`, `note`, `tripwire`) render as plain-language
  rows via `planet_express/web/mission_format.py`, with exact raw JSON kept behind a collapsed `<details>` toggle.
- **Ship's Memory (`/memory`) shows each card's text once.** Runtime-learned cards (`rt-*`) whose title is a truncated
  prefix of their statement no longer print the same sentence twice; card prose renders in body font rather than `12px`
  monospace.
- **Console rail (`/console`) in the new type.** Desktop rail widened to `296px`, titles raised to `14px`, meta/age/group
  labels to `12.5px`, and `.pe-con-credit-detail` switched from `opacity: .75` to `var(--pe-ink-label)` to stay at 4.5:1.
- **Any open incident can be dismissed.** `DISMISS` now appears on every open incident (not only retired `not_observed`
  resources), and Core allows dismissing an incident observed in the latest scan. If the fault is still present, the next
  full scan reopens it.

## [5.2.1] - 2026-12-18

### Fixed
- **A container still starting no longer shows as "not healthy" for six hours.** A full scan that caught a container
  inside its healthcheck's start-up grace now looks again two minutes later (one re-check at a time, at most five in a
  row), instead of leaving the reading on screen until the next 6-hourly scan. Seen live: Tube Archivist, restarted 14
  seconds before a scan, sat on NEEDS YOU as "media: ta not healthy" while answering on the LAN.
- **No "stack is unknown" incident for a starting member.** A stack whose only unknown member is a container still
  starting opens no incident. A container still starting past its grace is reported as failing, as before.
- **NEEDS YOU skips a stack whose only trouble is a member still starting.** The stack tile still says "starting".
- **The diagnostic pre-check no longer stops at a command it cannot read.** An unbalanced quote ("No closing quotation")
  is refused like any other disallowed diagnostic, and the model can try again; before, it ended the pre-check.

## [5.2.0] - 2026-12-16

5.2 makes PE act on what it has learned (docs/designs/v5.2-known-repairs.md), NFS first. About 60 "Stale file handle"
incidents since September, a cause and a fix PE had already learned in two missions, and no repair ever proposed.

### Added
- **Known repair for stale NFS folders, unattended.** Core reads every container's NFS folders every 5 minutes. A container
  whose folder reads "Stale file handle" is restarted and the folder read again, as a typed runbook: a third automatic
  exception (origin `repair`, exactly a Compose restart then the new `check.nfs_path` read of the same container; local
  only; never a network-guarded service; the autonomy cooldown and daily cap per container). A repair that worked resolves
  its incidents at once, goes in the Record and says so on Telegram. Config: `incidents.auto_repair` (`nfs_stale`,
  `probe_minutes`, `restart_only`).
- **NEEDS YOU lists only what the repair did not fix** (or what its limits stopped), with **Mount the share root**: the
  Console opens with the request written (bind the share root, change the app's paths, check the folders), for you to
  read and send. Not offered for a container in `restart_only`.
- **The incident page knows the kind:** "Known repair: restart the container, then read its NFS folders again. PE does it
  on its own within minutes. Restarted 4 times in 30 days; every time it worked."
- **Lessons by kind.** A memory card can be scoped `incident:<kind>`; a mission gets the cards for its incident's kind and
  for the kinds its goal names. PE proposes the NFS lesson as a memory candidate, for you to confirm in Memory.
- One registry of known first moves per incident kind (`application/known_repairs.py`): the next kind is an entry.

### Changed
- **An incident on NEEDS YOU says whether it is still happening:** "High incident · last seen 4 min ago · first seen 84
  days ago".
- **A container's unreadable folders are one item:** "CASA_ABS cannot read /podcasts, /audiobooks" with the reason once.

## [5.1.0] - 2026-12-15

5.1 makes Overview the bridge (docs/designs/v5.1-overview-bridge.md): what needs you first, with its action where you
see it, then four numbers, a row per host and the stacks, in bigger type that reads at a glance.

### Added
- **NEEDS YOU on Overview.** One list of decisions (plans to authorise, held rollback windows, unknown outcomes on other
  hosts, missions and conversations waiting on you, and now memory candidates to review) and faults (a container down or
  unhealthy, a router down, a host not reporting, an open incident). Each item has its action inline: AUTHORISE/DENY,
  SETTLE, CHECKED, OPEN, REVIEW, or the drawer of the stack or host it concerns. Nothing to do is one calm line. The
  Overview tab carries the count.
- **Four numbers:** hosts reporting, containers up, backups, fullest disk, each with one line of words (naming what is
  down or not healthy, and saying so when a scan did not read this host's stacks).
- **A row per host** with CPU, memory, disk and load (amber at 70%, red at 90%) and its status in words; a row opens the
  host's drawer (figures, OS, kernel, CPU, temperature, mounts, routes, containers, and why it is not reporting).
- `scripts/design_preview.py --live-copy DIR`: the preview on a copy of a host's database, config and state.

### Changed
- **One number per fact.** A container that finished on purpose (exited 0, or paused by config) is neither running nor
  missing: the stack cards, host rows, Containers number and the professor all count up / expected.
- **The NEEDS YOU page** shows the same list in full, then incidents and hull diagnostics. Recent decisions left it (they
  are in the Record).
- **Readability, everywhere:** body text 15px, no text under 12px, label inks at 4.5:1 or better on every surface; times as
  "4 min ago" with the exact time on hover. `scripts/check_design_system.py` enforces the size and contrast rules. The
  design seal is re-cut once for this (first 585 lines, `33d9a1fd0e361e4a`).
- A Console conversation that has answered says YOUR TURN TO REPLY on its mission page, not AWAITING DECISION.
- Phone: the strip first with full-width buttons, the numbers 2×2, host rows as cards, LOG OUT on the header row, and the
  nav keeps the page's own tab in view.

### Removed
- **The Hosts tab.** Its content is the host rows and drawers on Overview; `/hosts` redirects there.
- The FLEET, HULL, NETWORK and SYSTEM tiles and the DISK panel on Overview (load is in the host rows, routers down are
  faults, this host's mounts are in its drawer). RECENT ERRORS shows only when there are any.

## [5.0.0] - 2026-12-15

5.0 removes the compatibility names 4.7 to 4.9 kept alive (docs/designs/v5.0-remove-the-compatibility-names.md). Nothing a
4.9-or-later install runs changes; anything that still imports or runs an old top-level name stops working.

### Removed
- **The 20 top-level compatibility files.** Import or run each by its package name:

  | removed | use |
  |---|---|
  | `casa_amy`, `casa_bender`, `casa_boot`, `casa_farnsworth`, `casa_fry`, `casa_hermes`, `casa_leela`, `casa_stackctl`, `casa_zoidberg` | `planet_express.agents.<name>` (`amy`, `bender`, …); run the agents as `venv/bin/pe-<name>` or `python -m planet_express <name>` |
  | `casa_scruffy`, `casa_scruffy_net`, `dashboard_data` | `planet_express.web.scruffy`, `.scruffy_net`, `.dashboard_data`; gunicorn `planet_express.web.scruffy:create_app()` |
  | `casa_llm`, `notifier`, `telegram_client` | `planet_express.integrations.llm`, `.notifier`, `.telegram_client` |
  | `config`, `config_io`, `config_schema`, `state_models` | `planet_express.core.<name>` |
  | `web_auth` | `planet_express.application.web_auth` |

  A unit rendered before 4.9 runs one of these files and fails the next time it starts; see Added.
- **`requirements.txt`.** `requirements.lock` replaced it in 4.14 (`scripts/install_deps.sh venv/bin/python`).
- **The old cert field names.** Leela writes `days_left` and `tier` only, not `days_remaining` and `status` as well. A scan
  saved before 5.0 still reads: the old names map to the new ones on load (the new name wins when a row has both), and the
  row saves with the new names only. The incident detail key `days_remaining` is unchanged.
- **Two branches nothing reaches any more:** the exemption that let a mission baseline saved before 4.6 ignore every fresh
  cert error, and the dashboard's "unknown (pre-upgrade scan)" timer state for a backup job scanned before its timer was
  recorded (a job with no next run is now simply not armed, and shows stale).

### Added
- **The units check.** `python -m planet_express units` reads the casa-planetexpress, casa-dashboard and casa-stacks units,
  their drop-ins and the MOS init scripts, names any line that still runs a removed file, and exits 1. Core runs the same
  check at start-up: it logs an error and sends one Telegram alert, and never refuses to start. casa-stacks runs only at
  boot, so without this a stale unit would show only as stacks not starting after the next reboot.
- A guard test: no tracked script, unit template, test or doc command imports or runs a removed name (history excepted).

### Upgrading
- Before checking out 5.0, check that no open mission was created before 2026-12-09 and no plan is waiting for approval
  (both would carry state from before the names changed). After the checkout, run `venv/bin/python -m planet_express units`
  and fix anything it names before restarting. Rolling back to 4.14.0 needs nothing extra: 4.14 reads both cert names.

## [4.14.0] - 2026-12-15

A locked, hashed install: every dependency change is now a PE release (docs/designs/v4.14-locked-install.md).

### Changed
- **PE installs exactly what `requirements.lock` names, hash-checked.** Until now `pyproject.toml`'s floors were the only
  record, so every venv held whatever was newest the day it was built: the live host, the dev box and CI each ran a
  different set (anthropic 2.20.0, 2.3.0 and 2.21.0). Now `deploy.sh`, setup's `python.env` step, CI, the provider
  workflow and the privileged tests all run `scripts/install_deps.sh`: the lock with `--require-hashes` (pip and the
  build backend included), then the checkout, editable, built with no network, then `pip check`. A tampered package
  fails its hash and nothing installs. `deploy.sh` no longer upgrades pip from the network unpinned.
- **Rolling back rolls back the dependencies.** A tag from 4.14 on carries its own lock; checking it out and running
  `scripts/install_deps.sh venv/bin/python` puts its exact versions back. For tags before 4.14, a snapshot now records
  the venv's packages (`venv-freeze.txt`).
- **Every dependency at its newest release, tested as a set** (the full suite, ruff and the privileged suite ran on it).
  Against the live host's venv: anthropic 2.20.0 → 2.21.0, openai 3.66.0 → 3.69.1, PyYAML 6.0.4 → 6.0.5, urllib3 2.8.0
  → 2.8.1; new on hosts: hatchling 1.33.0, editables 0.6, pathspec 1.1.1, tomlkit 0.15.3, trove-classifiers 2026.9.21.13 (the build
  backend, so the install needs no network for it), and pip itself pinned at 26.3.1.

### Added
- `python -m planet_express deps` says whether the venv matches `requirements.lock` and names each difference. Core logs
  the same verdict once at start-up, as a warning on a mismatch; it never stops Core.
- `scripts/lock.sh` writes both locks (`--upgrade`, `--upgrade-package NAME`, `--check`) and prints the version changes.
  `requirements-dev.lock` holds the dev tools at the same pins as the host lock, so the tests run on what hosts run.
  CI fails when a lock is not what `lock.sh` would write.
- A weekly CI job (`deps-latest.yml`) installs the newest release of everything and runs the suite: an early warning
  that never commits.

## [4.13.1] - 2026-12-14

Follow-ups from the 3B live acceptance.

### Fixed
- **One stale network sharer no longer takes out every launch link.** A container in `network_mode: container:<ref>` whose
  owner cannot be identified (the owner was recreated alone, or the ref is a name) used to fail the whole router read, so
  the host had no derived launch links at all. Live, CASA_TUBEHAUS_BGUTIL did this from 2026-12-07 to 2026-12-14. Now that
  sharer and any container that could own its network (the one it names, the ids it prefixes, its compose project) get no
  derived link; every other container keeps its own. Core warns once per change and names the sharer. The dashboard says
  why a router read failed, once per reason, instead of "Could not read container routers from core" on every page load.
- **The weekly update pass no longer starts a service you stopped.** The canary ends in `compose up`, which starts a
  stopped container. This host's pass now skips a container that is not running, or whose state it cannot read (the pass
  on other hosts already took running containers only). UPDATE and `/update` still act on it: you asked.

### Added
- **OUTCOME UNKNOWN on NEEDS YOU.** A change on another host whose outcome PE could not read back is listed with its
  host, its reason and what happens next: PE checks it on the host's next good read, or it already did and only you can
  tell. **CHECKED** (passphrase, like SETTLE) takes it off the list; the outcome stays unknown, never guessed. A rollback
  window held for it is closed with it, and settling that window marks the step checked too: one decision, counted once.

## [4.13.0] - 2026-12-13

Multi-host level 3B: updates on other hosts. Spec: `docs/designs/multi-host-level-3b.md`.

### Added
- **`update.canary` on another host**, the same two-phase canary as here (pull, re-check, tag, `up -d --pull never`, a 90 s
  watch, the automatic inverse), through new act-channel shapes, each matched exactly before SSH starts. Before the
  pull PE tags the running image `pe-hold/<project>-<service>:<run>` on that host, so the host's own cleanup cannot remove
  it. The inverse runs only if that tag still names the old image; otherwise PE says the old image is gone and holds the
  window. A recreate that gets no answer is `unknown`. The host's next good read settles it only by the local rule: still
  on the old image is not applied; a new image nobody watched (or an old one restored mid-rollback) stays unknown, with
  its window held for you. Compose's config is read for the service's image only; the environment it prints is never kept.
- **UPDATE in the stack drawer**, on every host this one included, next to RESTART. It proposes an approval card (never
  a direct run); the row's status line says "card proposed", "already awaiting approval" or why not (digest-pinned, built
  locally, a reference compose does not configure). Telegram: `/update @<host> <project> <service>`. AdGuard keeps its
  update exception, with its preface, on any host; Traefik and the rest of the network guard stay manual.
- **The weekly pass per host**: `multi_host.hosts[].updates: off | weekly`, default `off`. A `weekly` host's compose
  services that are running (minus the network guard and `EXCLUDE_SERVICES`) are updated after this host's pass, one
  host slot at a time, in a report of their own, even in a week this host was too busy for its own. A busy host is skipped
  for the week. Amy never investigates this host for a failure there. It is the one remote change that runs unattended.

### Changed
- **Schema 7**: a rollback window records its host and hold tag. This host's safe prune counts only this host's
  windows. NEEDS YOU says "on <host>" for a remote window. A hold tag is removed on that host's first good read after
  its window ends (never forced; one the host refuses is said once). The upgrade needs the usual snapshot marker.

## [4.12.2] - 2026-12-13

### Changed
- **The stack drawer is readable** (operator, 4.12.1 live: "so small and hard to read", "the white is too dim"). A
  run's status is its own line under the row (or under UP/DOWN), wrapped, not cut short inline beside the buttons. The
  foot is 12 px semibold in the brightest ink. Names are 13 px in that ink, and the container and host lines, filters,
  notes and buttons are a size up and brighter.

### Fixed
- **Losing contact with a host while PE verifies a change there gives an unknown outcome, not a failed check.** A read
  that gets no answer (ssh exit 255, or no answer in time) is retried until the usual verify timeout (90 s for a
  container, 180 s for a stack), and the check passes if the host answers in time and stays stable. If PE cannot see
  enough of the window (no answer to the end, an answer too late to fill the stability window, or a restart count that
  moved while it could not see), the step's effect is `unknown`. The host's next good read settles it as applied or
  not applied, as §8 of the level 3 spec says, and the step keeps its failed status. An error the host does answer (the
  Docker daemon down) is still a failed check at once. Before, the first unanswered read ended the check: a restart
  that landed on a healthy host was recorded as a failed verification (live acceptance step 6, CASALAB).

## [4.12.1] - 2026-12-13

### Changed
- **A stack drawer follows the run it started, where it started it.** Beside the button: restarting… (or bringing
  up…, taking down…), verifying…, then done with PE's own verdict ("done · healthy for 16s"), failed with the reason,
  or outcome unknown. It reads Core's record of the run, on this host and on the others alike, and a drawer closed and
  reopened mid-run shows it again with its buttons held. A stack's UP and DOWN share one status. A refusal is said there
  too, with Core's reason in the drawer foot. The foot no longer sends you to an Actions tab that no longer exists
  (operator, 4.12 live).

## [4.12.0] - 2026-12-13

Other hosts in the existing UI. Spec: `docs/designs/multi-host-level-3-ui.md`.

### Changed
- **Every host's stacks are in the Overview's one stack grid**, worst first by one rule; a tile from another host names it
  on its dots line. It opens the same stack drawer with the same UP, DOWN and per-row RESTART, from the same
  `stacks.js`, sent to that host. A guarded stack says "guarded" and offers none; a container with no Compose project
  gets the plain restart; a project name PE does not act on gets none. A row's LAN/WEB link comes from the routes PE
  wrote for that host (release D).
- **The Hosts tab is the inventory again.** The 4.11 CONTROLS block and `static/remote_controls.js` are gone.

## [4.11.2] - 2026-12-13

### Fixed
- **The Hosts tab's controls for other hosts were hidden.** They sat in a folded section whose only visible part was a
  faint footnote line, so the operator saw nothing to click. They are now shown on each host card under CONTROLS. The
  page's "READ-ONLY" chip and its "the others are read-only" verdict, both wrong since 4.11.0, are replaced.

## [4.11.1] - 2026-12-13

### Fixed
- **Another host's container with no healthcheck could not be acted on.** The act channel's inspect named `.Id`, the JSON
  key, not the field of Docker's typed container struct (`.ID`). Docker then retried the template on the raw JSON map,
  where such a container has no `Health` key, and the whole inspect failed. Found by the 4.11.0 live acceptance on all
  three Docker hosts; containers with a healthcheck were not affected.

## [4.11.0] - 2026-12-13

Multi-host level 3, release 3A: PE acts on other hosts. Spec: `docs/designs/multi-host-level-3.md`.

### Added
- **Typed steps on another Docker host.** Restart, start, stop, stack up and stack down for a remote Compose container or
  project, and `container.restart` (`docker restart <id>`) for a remote container with no Compose project (an Unraid
  template container). They come from the Hosts tab's new CONTROLS, from a remote incident's PROPOSE RESTART (an
  approval card), and from Telegram (`/restart @<host> <project> <service>`, `/up @<host> <project>`,
  `/down @<host> <project>`, each a card). Authorisation is as local: a direct request runs at once at its tier (stop
  and down need the passphrase again), anything else is a card, and nothing remote is ever automatic. The planner,
  chat, Amy, missions and the unattended passes never reach another host.
- **How it is bound and checked.** A remote step names its host (alias plus Docker engine ID). The project, service and
  every compose file come from the container's own labels, then are read live: engine ID, full container ID, each
  file's sha256, `config --services`, `ps -a -q <service>`. All of it is read again before acting, and any difference
  (another engine behind the alias, a recreated container, an edited compose file) refuses the step. Verification reads
  the host back: a restart must show a later start time. Every compose command names the project's own directory, a
  container started with an explicit env file is refused, and an alias that reaches PE's own Docker engine is refused
  live, not only at the collector's read. A stack PE took down is brought back up from the compose files of its last
  step there, hashed again first.
- **The act channel** (`integrations/ssh_act.py`): a closed table of command shapes, checked before SSH starts; the remote
  shell gets one `shlex`-quoted line. `down` takes no flags, and nothing reads `.Config.Env`. The collector's read
  channel is unchanged.
- **One mutation slot per other host.** A change there does not wait for this host's lock or scans, and a change here
  does not wait for it. Config apply waits for every slot. When a slot is released, the collector reads the hosts at
  once. While a change runs, the containers it acts on are not judged, so a restart does not open an incident about
  itself.
- **A host that drops mid-change.** The step is `unknown`, never guessed. On the next good read of that host it is
  settled from fresh facts against what was recorded before it ran (applied or not applied), or announced once as
  still unknown.

### Changed
- Remote incidents offer a typed restart instead of "fix it there". The Telegram block is headed "Other hosts", and the
  Console's INVENTORY.md and system prompt say PE changes other hosts only by typed steps the operator approves.

## [4.10.1] - 2026-12-12

A fix release: open dashboard pages pick up a deploy by themselves. Spec: `docs/designs/v4.10.1-pages-reload-after-a-deploy.md`.

### Fixed
- **An open dashboard reloads itself after a deploy.** The 60-second refresh swaps only the regions that hold live data,
  so the rest of an open page (footer, top bar, scripts, styles) stayed from before a deploy until someone reloaded by
  hand. A wall-screen kiosk showed the old release indefinitely. Each refreshing page (the dashboard, Needs you,
  Deployments) now carries `<meta name="pe-build">`, an opaque id of the running dashboard (the boot and gunicorn's
  arbiter). When a refresh fetches a page from another run of the dashboard, which a deploy always is, it reloads
  instead of swapping. Every worker gives the same id, so there is no reload loop; an open page also reloads once after a
  plain dashboard restart. The reload waits while it would lose work: a dialog, a focused field, an unsaved config draft,
  an apply or activation watch, a settle, or a decision in flight. Until then the refresh swaps as before.
  **Operator note:** pages opened before this release lack the check, so restart the kiosk once after deploying it
  (`systemctl --user restart pe-kiosk`).

## [4.10.0] - 2026-12-12

Loose ends after packaging, and the reference host's move to Ubuntu 26.04. Spec: `docs/designs/v4.10-after-packaging.md`.

### Added
- **The running version is visible.** Core logs `Planet Express <version> starting (Python <x.y.z>, <interpreter>)` once per
  start, the signed-in dashboard's footer shows it, and the Telegram `/status` reply ends its first line with `· PE <version>`.
  The login page does not show it.

### Fixed
- **A dashboard that refuses to start now stops.** A short `PE_DASHBOARD_SECRET_KEY`, bad operator variables or no operators
  made gunicorn start new workers forever while the unit showed "active" and nothing answered. `create_app()` now raises
  `DashboardConfigError`, so gunicorn halts ("Worker failed to boot") and systemd marks the unit failed after its start
  limit. Same messages as before; `pe-scruffy` prints one line instead of a traceback.

### Changed
- **sudo-rs is understood.** Ubuntu 26.04's default sudo refuses with "I'm afraid I can't do that" and logs nothing. The
  planner's prompt names both wordings. PE's sudoers rules, setup's `visudo` check and the launcher preflight already
  behaved the same under both, and are unchanged. `INSTALL.md` notes both tested systems and how to rebuild the venv after
  an OS upgrade changes Python.

## [4.9.0] - 2026-12-11

The refactor's packaging step: the checkout is an installable project. The venv gets real commands, and the units run
them instead of the top-level shims. Spec: `docs/designs/v4.9-packaging.md`.

### Added
- **`pyproject.toml` declares the project** (`planet-express`, built with hatchling). Install it editable from the
  checkout: `venv/bin/pip install -e .`. Editable is the only supported form, because the code reads `templates/`,
  `static/` and `scripts/` from the checkout. A plain copy in site-packages refuses to start and says so.
- **Console scripts in the venv:** `pe-farnsworth`, `pe-leela`, `pe-bender`, `pe-zoidberg`, `pe-hermes`, `pe-stackctl`,
  `pe-boot`, `pe-scruffy`. **`python -m planet_express <name>`** runs the same commands, and `--version` prints the
  version. The version lives in `planet_express.__version__`.

### Changed
- **The units run the commands.** Core runs `venv/bin/pe-farnsworth`, the stacks unit runs `venv/bin/pe-boot`, and the
  dashboard's gunicorn loads `planet_express.web.scruffy:create_app()`. The MOS init scripts do the same. They fall back
  to `python -m planet_express farnsworth` while the venv does not have the command yet, because the boot hook copies them
  from the checkout on every boot.
- **`deploy.sh` and setup install the checkout** (`pip install -e`) in place of `pip install -r requirements.txt`, and
  their smoke test runs `pe-leela --status`. Setup reinstalls into a venv that holds only the dependencies, as every
  install from before 4.9 does. Uninstall still recognises a `casa-stacks.service` written by 4.8 or earlier.
- **Core's in-place restart replays the interpreter's own command line** (`sys.orig_argv`), so it keeps its PID however
  it was started: console script, `python -m planet_express farnsworth` or the old `casa_farnsworth.py`.
- **`requirements-dev.txt` and `requirements-setup.txt` are now the `dev` and `setup` extras** (`pip install -e
  ".[dev]"`). `requirements.txt` stays until v5, mirroring `[project.dependencies]`.

**Operator note:** a code-only upgrade (`git checkout` and a restart) keeps running the old `casa_*.py` names, which still
work. To move to the new commands, run `venv/bin/pip install -e .` and then `deploy.sh`, or re-render the units yourself.
Rolling back to 4.8.x keeps working with the new units: every command they run calls a function 4.8.0 already has. Before
4.8, re-render the units with that tag's `deploy.sh`.

## [4.8.1] - 2026-12-11

A fix release: the automatic safe prune watches the disk Docker's data is on.

### Fixed
- **Safe prune now watches the disk Docker's data is on, not `/`.** The automatic prune opened only when the root
  filesystem passed 80%. On a host whose Docker data root had moved (casaMediaServer: `/home/docker-root`), `/home`
  filled to 80% with about 67 GB of unused images while `/` sat at 12%, and the prune never ran. Leela now records Docker's
  data root and the mount that holds it (`docker info`, then `df`), always measures that mount, and the gate opens on it.
  Messages name it: "Docker's disk (`/home`) is at 83%". Where Docker is on `/`, or its root cannot be read, nothing
  changes. Every other gate is unchanged (stacks, container health, rollback windows, the 1 GB minimum, the mutation lock),
  and so is what a prune removes. Saved scans from before keep their `scan_id`.
  **Operator note:** the first full scan after the upgrade may prune unattended if Docker's disk is at 80% or more. It
  removes every image no container uses. List local-only builds before upgrading. Rolling back to 4.8.0: its readers
  reject the two new fields in `state/monitor.json`, so delete that file (the first full scan rewrites it). Spec:
  `docs/designs/v4.8.1-prune-watches-docker-disk.md`.

## [4.8.0] - 2026-12-10

The refactor's packaging step: every module now lives in the `planet_express` package (4.7 moved the shared modules, 4.8 the agents and the dashboard; 4.7 was not released on its own). The old top-level names keep working until v5. Nothing an operator runs or sees changes.

### Changed
- **The shared modules moved into the package (internal; no operator action).** `state_models`, `config`, `config_io`,
  `config_schema`, `notifier`, `telegram_client`, `casa_llm` (now `llm`) and `web_auth` moved into `planet_express/`
  (`core/`, `integrations/` and `application/`), and the package imports them from there. Their old top-level names still
  work until v5 as aliases of the moved modules: `import config` gives `planet_express.core.config` itself. Systemd units,
  `deploy.sh`, scripts and `casa_leela.py --status` are unchanged, and so are the default state, log and data directories.
  The package no longer imports any top-level module except the `casa_bender` and `casa_leela` agents, which move in 4.8.
  Spec: `docs/designs/v4.7-package-the-shared-modules.md`.
- **The agents and the dashboard moved into the package (internal; no operator action).** Farnsworth, Leela, Bender,
  Zoidberg, Hermes, Amy, Fry, stackctl and boot are in `planet_express/agents/`, and the dashboard (Scruffy, its network
  helpers and `dashboard_data`) is in `planet_express/web/`. Every module now lives in the package, and the package imports
  nothing from the repo root. The top-level files are compatibility names until v5. Run, the eight entry points
  (`casa_farnsworth.py`, `casa_boot.py`, `casa_scruffy:create_app()`, `casa_leela.py` and the rest) run the moved module's
  `main()`; imported, each is the moved module itself. Units, `deploy.sh` and commands are unchanged. The dashboard still
  serves the repo's `templates/` and `static/`. The OpenCode delegation guard covers the new locations, and a test pins its
  coverage. Spec: `docs/designs/v4.8-package-the-agents.md`.

## [4.6.0] - 2026-12-10

The fifth refactor slice: everything that reads Leela's scan in memory now reads the typed scan. Also fixes how the verify baseline counts cert errors, runs the test suite in parallel, and gets CI green again.

### Changed
- **The scan's in-memory readers use the typed scan (internal; no operator action).** Leela now hands Farnsworth a
  `MonitorSnapshot`, and every reader of it uses the typed rows: safe-prune, the status and updates reports, the other-hosts
  report, Hermes's summary for the model, incident reconciliation, icon warming and the verify baseline. The saved file,
  scan IDs, Telegram texts, incident observations and Hermes's JSON are unchanged. That was checked against outputs
  captured from 4.5 on 22 scans, and read-only on the reference host's live scan. `casa_leela.py` run by hand now prints the
  scan as it is saved. Spec: `docs/designs/v4.6-typed-consumers.md`.
- **The test suite runs in parallel.** `pytest -n auto` (pytest-xdist, in requirements-dev.txt) takes about 4 minutes on four
  cores, against 11–12 serially. CI uses it.
- **CI is green again, and runs on `v4-next`.** Lint had failed on every push since at least 4.2.0, so CI never reached the
  tests. The ruff 0.16 findings are fixed. Deliberate broad catches are annotated with their reasons.

### Fixed
- **The verify baseline counted every cert error as one finding.** It keyed a cert error on fields an error row does not
  have. So if a second cert error appeared during a repair while one already existed, it was not seen as new. Each broken
  cert file is now its own finding, keyed on the file, not the error's wording. A mission checkpointed before the upgrade is
  still compared as 4.5 compared it, so nothing needs doing at deploy time.
- **Launcher preflight:** a socket directory too long to bind now says why, where it used to say "None". A failed bind no
  longer leaves the session directory and an open socket behind.
- **Tests:** four tests that failed only in parallel, and two checkpoint tests that failed on CI's filesystem, are fixed. No
  product change.

## [4.5.0] - 2026-12-06

The fourth refactor slice: the rest of Leela's scan is typed, so every key in the saved scan has a declared type. Also two test fixes.

### Changed
- **The rest of the scan is typed (internal; no operator action).** All twelve remaining sections of Leela's scan are now
  strict pydantic models in `state_models.py`: disk, Docker disk, mounts, Unraid exports, NFS probes, VPN port forwarding,
  system, backups, services, image candidates, certs and other hosts. Every key in `state/latest_monitor.json` now has a
  declared type, and a misspelt key fails where Leela builds the row. The saved file has the same keys and values as before,
  including `{}` for the sections a status or updates scan does not collect, so scan IDs don't change. Checked on the
  reference host: the live file validates and dumps back identically, and v4.4.0 and the new code gave equal output for all
  twelve sections. The dashboard reads disk, system and backups by attribute. As in 4.4, a hand-edited file with a malformed
  section shows "no scan" until the next scan. Everything that reads the scan from memory still gets dicts. Spec:
  `docs/designs/v4.5-scan-sections.md`.

### Fixed
- **Two test fixes, no product change.** The RPC reserved-worker test was flaky under load: a call made the instant the
  reserved slot answered "busy" could find it not yet released. It now retries "busy" briefly, as a client does. And the
  delegated-worker failure test took 45s, because OpenCode retries HTTP 500s and then exits as a no-op. It now uses an error
  OpenCode doesn't retry, takes 4s, and checks the failure it was meant to check.

## [4.4.0] - 2026-12-03

The third refactor slice: Leela's container and stack rows are typed. Also fixes a small race in the model broker.

### Changed
- **Typed scan rows for containers and stacks (internal; no operator action).** Leela builds each container row and stack
  row as a strict pydantic model (`ContainerRow`, `StackRow`, `ServiceObservation` in `state_models.py`), and the dashboard
  reads them by attribute. A misspelt key now fails where the row is built, instead of being saved and read as missing. The
  saved file has the same keys and values as before, with optional flags still written only when set, so scan IDs don't
  change. Checked on the reference host: the live file validates and dumps back identically, and old and new Leela gave
  equal rows for all 102 containers and 20 stacks. One visible difference, only for a hand-edited file: a malformed row now
  makes the dashboard show "no scan" until the next scan, as a malformed top level always did. Before, it skipped the row.
  Everything else that reads the scan from memory (Farnsworth, Hermes, incidents, missions verification) still gets dicts.
  Spec: `docs/designs/v4.4-scan-records.md`.

### Fixed
- **The model broker frees a connection's slot before it closes the socket.** It used to close first, so a session client that
  reconnected the moment its connection ended could be turned away while the finished handler still held the slot. Seen as
  a flaky test under load; a new test widens the window so the old order fails every time.
- **A flaky test, not a bug: the daily-budget concurrency test now forces both tasks past their first budget check before
  either takes the lock.** Under load one task could finish before the other reached admission, so admitting the second was
  correct. The test now always exercises the re-check under the lock, and fails if that re-check is removed.

## [4.3.1] - 2026-12-02

The second refactor slice: the container page's facts and the Compose-identity lookups move onto the typed reader.

### Changed
- **The container page's facts and the Compose-identity lookups use the typed reader too (internal).** `read_facts`,
  `container_compose_labels` and `container_compose_identities` (in `planet_express/execution/actions.py`) now read
  through `planet_express/core/docker_state.py`, which gains published ports and the restart policy's retry limit. That
  removes the last nine-field tab parser and its Health guard. A lookup that inspects two batches keeps one timeout budget
  across both, and stops once a batch times out. Two small visible differences: a container that has never started
  reports `started_at` as null rather than Docker's year-1 placeholder (nothing displays that field), and a container
  created with an empty restart policy name (possible through the Docker API) shows its policy as "no" rather than
  blank. `read_health` keeps its own pinned template on purpose: it is
  the canary's verification, and its regression test pins that exact guard. Checked read-only on the reference host: all
  three gave identical output to 4.3.0 for all 102 containers (every one has a named policy).

## [4.3.0] - 2026-12-01

The first slice of the 4.x refactor: the boot gate and Leela read container state through one typed reader. No change
an operator can see.

### Changed
- **One typed reader for container state (internal; no operator action).** The boot gate and Leela's five container readers
  used to write their own `docker inspect`/`docker ps` format strings and split the output by position. They now share
  `planet_express/core/docker_state.py`: one template that prints a JSON object of named fields only, and a typed
  `Container`. The template never reads `Config.Env`, `Cmd`, `Entrypoint` or the healthcheck command, and it keeps only
  `com.docker.compose.*` and `traefik.*` labels. Every optional key is read with `index`, so a container with no
  healthcheck, or one with no `StartInterval`, no longer fails the whole call. That removes the pre-Docker-25 fallback and
  the Health guard. Each reader keeps its own rule for a partial reading. A quote in a container's name or status no longer
  breaks Leela's container list. Checked read-only on the reference host: the boot gate, the container and stack checks,
  NFS discovery and the gluetun lookup gave identical output to 4.2.2 (102 containers). Spec:
  `docs/designs/v4.3-docker-state.md`.

## [4.2.2] - 2026-12-01

One fix: a Compose job that runs once and exits 0 no longer fails the boot or shows as down.

### Fixed
- **A finished one-shot no longer fails the boot or reads as down.** A Compose job that runs once and exits 0 (a migration,
  a bucket-creation step that another service waits on with `condition: service_completed_successfully`) was counted as a
  container still down. `casa-stacks.service` failed every boot of a stack with one, and Leela, stack completeness and the
  dashboard reported it as an outage, until it was added to `paused_containers`. One rule now
  (`planet_express/core/one_shot.py`), used by the boot gate, `check_containers`, `check_stack_completeness` and the
  dashboard: a stopped container is a finished one-shot when it exited 0, its restart policy is `no`, unset or `on-failure`,
  **and** another service in the same Compose project waits on it to complete (read from the
  `com.docker.compose.depends_on` label Compose writes on the waiting container). Restart `no` alone excuses nothing: hosts
  whose stacks `casa_boot` starts run most long-lived services with no restart policy, and a clean stop of one is still
  down. Anything that cannot be read stays down. The dashboard counts a finished one-shot as paused, as it already did for
  the other hosts. A standalone job nothing waits on still belongs in `paused_containers`. Existing installs: after
  upgrading, such jobs can come out of `paused_containers`.

## [4.2.1] - 2026-11-18

Two fixes from the 2026-11-18 incident: mission sessions are no longer disabled by a reboot, and a healthy container is no
longer reported crash-looping because of old restarts.

### Fixed
- **Mission sessions survive a reboot.** `missions.sock_root` (default `/run/planetexpress-sessions`, on a tmpfs) was made
  once by setup and nothing made it again, so after every reboot the launcher preflight failed and the host was
  proposal-only until setup ran again. A new launcher step, `socket-root-boot`, writes
  `/etc/tmpfiles.d/planetexpress-sessions.conf` on systemd hosts (journalled, reversible, removed by uninstall only if it is
  exactly what setup wrote), and the MOS boot script now makes the directory too. The preflight's failure now says how to
  fix it. Existing installs: run the launcher setup again as root, then restart `casa-planetexpress`.
- **A healthy container is no longer "crash-looping" because of old restarts.** Leela judged a loop from Docker's
  `RestartCount`, a running total that is not reset until the container is recreated or started by hand, so a container that
  restarted a few times in one past incident stayed "crash-looping" (down on the dashboard, HIGH, blocking safe-prune) for as
  long as it lived. One rule now (`planet_express/core/crash_loop.py`, for this host and the other hosts): a container is
  crash-looping when Docker says it is restarting; when it restarted 3 or more times since the last scan (the snapshot records
  each container's ID and count as the baseline, and a new ID or a lower count starts a new one); when it restarted and has been
  up under a minute; or when its count is 3 or more, it has been up under 10 minutes, and it has no baseline or restarted since
  the last scan. Other hosts have no baseline and are judged at the time of their reading. The count stays as information
  ("(lifetime)" on the container page), and Hermes is told it is not evidence of a loop on its own.

## [4.2.0] - 2026-11-14

Finishes reconciling Missions and Memory (`docs/designs/missions-memory.md`, releases 3 and 4).

### Changed
- **NEEDS YOU is one rule, in Core** (`needs.list`): plans waiting for approval, canary rollback windows held for you, and the
  missions and Console conversations waiting on you. The NEEDS YOU badge, its page and the Overview's HULL tile all read it
  (the tile's PLANS pill is now NEED YOU and counts the same thing). Missions that cannot be read leave out only themselves;
  unknown plans or windows make the count unknown, never zero.
- **One place to act.** The latest run of an open Console conversation is approved, denied, checked again, kept and rolled back
  in that conversation (Core decides which runs: `console_decides`). An earlier run (its Undo) and a run a closed or archived
  conversation left behind keep their controls on the mission page, so no run is ever out of reach. Its mission page shows the facts and links there; the dashboard's action routes and Telegram's `/approve`,
  `/deny` and `/rollback` answer "decide it in the conversation" and name the Console commands. With the Console off, missions
  are decided on their page as before; CANCEL stays (the Console cannot stop a run).
- **Memory speaks the Console's words**: a candidate is **Keep** or **Discard** (CONFIRM and DEPRECATE stay for confirmed cards),
  and a lesson a conversation offered says "offered in <conversation>" and links to it.
- **An incident is looked into in the Console** (ASK THE CONSOLE). A question about an incident on another host says so, as the
  old INVESTIGATE goal did.

### Removed
- **Standing grants**: the page, its link, the `standing.*` RPCs, the attach path in the approval flow and the store methods.
  They never had an effect (nothing attached one to a mission). A `standing_grant_id` left on a mission from an earlier version
  now authorises nothing: every run needs an operator's approval. The table stays (no schema change); `missions.windows` is still
  accepted and does nothing.
- **The pre-Console mission creation path**: INVESTIGATE on an incident with the Console off, its dashboard route, and the
  `mission.create`, `mission.from_incident` and `mission.propose_repair` RPCs (no caller: the Console makes conversations and
  their runs in Core).

### Fixed
- DONE on a conversation's mission page said "Repair missions are not available" when the Console was down: two notices shared
  one key (4.0.1).

## [4.1.0] - 2026-11-13

### Changed
- **Missions › RECORD replaces the status board** (`docs/designs/missions-memory.md`, release 2). One row per piece of work,
  newest first, whatever started it: a Console conversation with its runs nested under it (outcome, model calls and cost
  for the whole conversation), a mission no conversation owns, and every v3 approval (a plan from a scan, a dashboard or
  Telegram action, a safe prune) with its execution, denied and expired ones included. A night of canary updates is one row
  with each service under it and Zoidberg's line for it (old image → new, or why it failed). Filters: questions or changes,
  outcome, where it started. It works with missions off. Core answers it (`record.list`, read-only, rebuilt at most every
  15 seconds; the worker cannot call it); no schema change. Outcomes come from PE's own rows: a canary that put the old image
  back is a rollback (read from the engine's step, so it outlives Zoidberg's 200-line history), an interrupted rollback is a
  failure, a turn running or held names its conversation, and a cost missing some prices says so.
- **DEPLOYMENTS moved from Memory to Missions › UPDATES** (`/memory/deployments` redirects). Memory is what PE knows; it
  is now only shown with missions on.

## [4.0.1] - 2026-11-13

### Fixed
- **NEEDS YOU counts only what needs you** (operator, live: it listed three answered Console conversations). A Console
  conversation and the runs it starts are judged by the Console's own grouping (a plan to choose or authorise, a run held for
  you, a turn that did not finish), not by their mission status: an answered conversation sits in `awaiting_decision`, which
  means "your turn to reply". A run is folded into its conversation only when the Console shows that conversation under
  "Needs you"; a held run whose conversation shows "Working" or cannot be shown (Console off or unreadable, conversation
  archived) is still judged as a mission, so it never drops out of sight (second review). A finished run's "Done and
  verified" no longer hides a later turn that did not finish, in the Console rail or in NEEDS YOU. Core's mission list and mission detail
  name the conversation that owns a mission (`conversation_id`; no schema change).

### Changed
- **Done, not cancel** (operator: "a result is given and there is nothing to do"). The Console's Archive is now **Done**: the
  conversation closes as completed (a plan still waiting is set aside; nothing on the host changes; one whose last turn did
  not finish has no result and is still recorded as cancelled). A conversation's mission
  page offers **DONE** instead of CANCEL MISSION, and `/cancel_mission` on a conversation points to `/close`, both only
  while the Console is on (with it off, CANCEL stays, so a conversation's mission can always be closed). Before this, 17
  of 19 closed conversations were recorded as cancelled.

### Docs
- `docs/designs/missions-memory.md`: reconciling Missions and Memory after the Console (one home per concept; the record, the
  inbox, Memory; four releases).

## [4.0.0] - 2026-11-13

Planet Express 4: mission control and the Console, the whole fleet in one view, and PE's own model calls in one record.
Built and dogfooded through fourteen release candidates on the author's homelab (five machines, about a hundred containers).

- **The Console and mission control** (off by default): describe a problem in plain words; a supervised agent investigates
  and proposes up to three options; the one you confirm runs from a checkpoint, PE's own checks decide whether it worked,
  and Undo puts back what that run changed.
- **Every host:** the other Docker hosts read over SSH with fixed read-only commands (containers, health, metrics; an
  appliance without Docker gets metrics only), their problems reported and recorded, and their Traefik labels turned into
  routes on this host's Traefik (off by default). Beszel is no longer used.
- **The dashboard** is the main interface: Overview, Console, Network, Hosts, Backups, Missions, Memory, Config, Crew, all
  counting the whole fleet. Telegram is the companion for when you are away.
- **One key, one record:** the model broker keeps the API key in Core; sessions and PE's own calls go through it, with the
  provider's credit and spend, and the cost of every conversation and mission, shown where you work.
- **Explicit state machines** for runs, holds, sessions, approvals and rollback windows, so every surface says the same
  thing about the same run.

Upgrading from 3.1.x: everything new is off until you configure it; read INSTALL.md ("Mission control", "Other hosts over
SSH", "The model broker"). The detailed list follows.

### Added
- Model broker (v4, off by default): `missions.model_broker` lets a mission session use a hosted model without holding the API key. Core keeps the key; each session gets a loopback listener, a per-session access code and a base URL; the broker relays only `/v1/messages` and `/v1/messages/count_tokens` for the listed models, with per-session request and token budgets, and records one event per call (never a body). It can front a gateway as well as the vendor (`upstream_path_prefix`, `auth_scheme: bearer`, `session_env` for model ids), and must hold an API key, never a subscription login. Verified with the real Claude Code CLI against a stand-in upstream; `scripts/model_broker_smoke.py` checks a real one. See INSTALL.md "The model broker".
- Provider usage (rc14.7, with the model broker): Core reads credit left and spend from the provider every 5 minutes and shows them in the Console (under "New conversation") and on the Missions page, amber below $10 and red below $2 (`missions.model_broker.usage`). OpenRouter is read with the broker's own key (account credit from `/api/v1/credits`, this key's spend today, this week and this month from `/api/v1/key`, and the key's own limit if it has one). Anthropic direct shows organisation spend only with an Admin API key named by `usage.admin_key_env`, which is kept out of sessions like the model key. One Telegram alert per threshold, not repeated on restart, re-armed after a top-up. Nothing stops on any figure. The broker also records the vendor's own per-call cost (`cost_usd`) when the reply carries one. A confirmation refused because an earlier run is held for you now names that run and says to close it from Missions.
- Held runs (rc14.7, live M-34): a Repair held after PE's checks failed now offers **Check again** (PE's checks and before/after scan run once more; a pass completes it, a failure holds it again and never rolls back on its own) and **Keep the changes and close** (closed `failed`, flagged `kept_by_operator`, leases freed, checkpoint kept for a later undo), in the Console and on the mission page. Neither is offered for a failed undo or a run PE never checked. A new finding about the host as a whole (a filesystem outside the stacks root, such as the root disk passing its alert line) is shown with the result as "also new on the host" and no longer fails a run; findings on the run's own stacks, services and files still do, and a failed check names its findings. The session hook no longer reads a `>` inside a quoted argument (`sed "s/x/<y>/I"`) as a write.
- Quieter host (rc14.7.2, live): the launcher self-check proves "sudoers refuses arguments" (a refused `sudo pe-launch --x` that sudo logs as an error) at startup, after a failed check and at every Repair start, no longer on every ten-minute re-check; Leela leaves that probe out of the journal error count, so it no longer reads as "repeated system errors". The automatic safe prune is skipped when `docker system df` says under 1 GB of images and build cache could be freed, instead of retrying into its 30-minute cooldown on every scan.
- Fewer tabs (rc14.7.3): the dashboard's tabs now run Overview, Console, Network, Hosts, Backups, Missions, Memory, Config, Crew. **Actions** is now Missions > **NEEDS YOU** (plans to authorise, open rollback windows, incidents, hull findings), with a count of what wants a decision (pending plans plus rollback windows held for you) on the sub-tab. **History** is now Memory > **DEPLOYMENTS** (Zoidberg's canary runs). Both work with missions off, so the Missions and Memory tabs are always shown and open on them when missions are off. The Overview HULL tile and an execution's back link go to NEEDS YOU; an old `/#actions`, `/#history` or `/#chat` link goes to where it lives now. **Chat** is gone: the Console replaced it. Its dashboard routes (`/api/chat*`), `chat.js` and its styles are removed; Core's chat service is left for now (see TODOS). The dashboard no longer reads the rollback windows from Core on every refresh.
- Fixes found by the state-machine map (rc14.7.4, `docs/designs/state-machines.md`): a mission held for you no longer blocks the host's other changes (Actions, config apply, update rollbacks, safe prune) once its session is provably gone; the exemption tested a session `state` nothing ever changes, so it never applied. After a crash or restart mid-scan the dashboard no longer shows SCANNING with the button disabled until the next scheduled scan: Core resets the stale status at startup. The dashboard's RPC starts only after the mission-lease check is wired, so it never misses a lease left from before a restart. ABORT now stops an automatic, canary or mission runbook before its next step; it was recorded and answered but ignored. Missions > NEEDS YOU lists the missions waiting on you (a grant to decide, a run held for you, a recovery to choose) and counts them.
- One run status for the Console (rc14.7.5, state-machines.md C2/C3/C5/C6): a confirmed plan's run now has one phase table (`console/execution.py` `PHASES`) that its status line, the conversation's rail and verdict, the line posted into the thread, Telegram and the allowed actions all read. A run you kept reads "Kept as it was" (not "Didn't work" under "Needs you"); a failed run sits under Recent, since nothing is left to do on it; a held run whose checks failed says so and its thread line offers Check again and Keep, which Telegram's `/run` now accepts too; a cancelled run reads "Cancelled". The thread follows a run after it ended, so an undo's outcome is posted (it never was). A rollback you asked for reads "Rolling back" with nothing to click, however it was started. A confirmation whose plan was scrapped, superseded or expired, or whose conversation closed, is withdrawn and its waiting Repair cancelled, unless someone approved it; one approved in the Work log is followed here once it runs. No new run is prepared while an earlier one is being undone, and an idle conversation is not archived while its run is unfinished.
- Why a run is held (rc14.7.6, state-machines.md M4/M5/M10): the edge that hands a mission to the operator now records why (PE's checks failed, PE could not check, the restore was refused or did not finish, a cancel is held, the run did not finish), and every surface reads that (`missions/holds.py`): the Console says which, and Check again and Keep are offered only after PE's checks failed, never after a failed rollback of a failed run (which left the host half restored). Check again with no verifier is refused instead of losing the hold for good. A rolled-back mission's outcome says rolled back (an undone run still said "completed"). Keep closes the run's intents where recovery sees them. Stored values and the schema are unchanged: a hold recorded earlier is judged as before. Also fixed: a refused transition attempt (recorded as a state event) no longer counts as a change of the run in the Console, which could have posted the same line again.
- Sessions and checkpoints (rc14.7.7, state-machines.md M7/M3): a mission session's `state` now records its end (`revoked` when its token dies, `reaped` once its uid is released, which proves nothing of it is running), and one rule says whether a session may still be running (`missions/session_state.py`), used by the lease exemption and by cancel alike; rows written before keep `live` and read the same. Checkpoints past `checkpoints.retention_days` are purged once a day; until now retention was enforced only when an undo was asked for, so they were kept for ever and the store would eventually refuse the next Repair's checkpoint. Thread lines in the Console end with one full stop, and a rollback or cancel line no longer quotes the run's earlier checks as if they applied to it (live M-36).
- v3 approvals, runs and rollback windows (rc14.7.8, state-machines.md V3/V4/V7; bugs 14-17): one reader says what became of an approval (`approval_outcome`: approved, denied by a person, refused by PE, superseded by a newer request, expired), so the dashboard no longer calls a superseded card "expired" or a missing-plan refusal "refused by current policy". A tap on an expired or already-decided Telegram card settles the card, so its buttons go. A run's status moves only along its table (`EXECUTION_TRANSITIONS`): a finished run can only take its rollback's outcome, anything else is refused and recorded. The execution page counts a multi-step runbook's own steps (it showed "STEP 1 OF 2" whatever the length). The host is scanned again after a canary rollback that did not finish or an update whose effect is unknown, as after any other change. A clean canary update now keeps the image it would roll back to for 15 minutes after it lands, as the prune gate always promised; the window closed at once, so the next prune could take the only image a later rollback needs.
- The top bar says what is happening (rc14.7.9, state-machines.md V2): it reads the pipeline from Core (`pipeline.status`: the scan slot, the change holding the host lock, a maintenance window) instead of only `run_status.json`, which knows scans alone, so a host change in progress reads "changing the host: Zoidberg's weekly update" (or a mission, a config change, an approved action), not "pipeline idle". With Core unreachable it falls back to the file.
- State-machine follow-ups (rc14.7.10): a mission whose standing grant was revoked, expired or out of its window before it started can be approved by the operator: the approval detaches the standing grant (recorded as `standing.replaced_by_approval`), so the mission runs on that approval like any other (before, an approval never counted once a standing grant was attached, so the mission could never start, while its card asked for that approval). The Standing grants page says when an active grant is not starting runs now, for the same reasons the approval predicate refuses it (one helper, `standing_row_problems`). One rule says whether a Console conversation is closed; confirming, authorising and the withdrawal of an abandoned confirmation all follow it, so a run can no longer start from a conversation whose mission has finished. The attempt ledger has one writer (the engine no longer writes it in raw SQL). The scan lock refuses a state it does not know, and a busy scan says "A scan is already running" (nothing awaits approval there any more).
- PE's own model calls through the broker (rc14.8): whenever the missions model broker runs, Hermes, Farnsworth, Amy and Fry call the model through it by themselves (no switch), on its key and in its record, so the provider credit and spend PE shows include them (one key, one record). They use a Core-only channel (a loopback listener whose access code lives only in Core's memory, kept out of every session like the key) with its own daily budget (`core_max_requests_per_day`, `core_max_tokens_per_day`), on the broker's small and large models, logged as `core.model.request` with who asked. That channel may use the vendor's web search and fetch (a session still may not); a gateway that refuses them gets the question again without, and the answer is marked unresearched (Fry's then proposes no install). A model that takes no effort setting is asked again without it. While the broker is not running, `LLM_PROVIDER` names the direct fallback. The Anthropic path no longer reads only the first content block (a thinking block can come first).
- rc14.8.1 (live `/install` on rc14.8): a researched answer is the text after the model's last search, joined if it is split by citations. Through the broker the model wrote an empty text block between searches, Fry took that as its answer and reported invalid JSON. Telegram's `/help` and usage lines escape their `<stack>` placeholders, so they are no longer read as HTML tags (the send failed and fell back to plain text).
- What it cost (rc14.8.2): the Console's usage meter shows what a conversation cost at the model, its own turns plus every run it started ("· $0.19"; the tooltip has the calls and tokens), and a mission page gains a MODEL line (calls, budget tokens, cost). Both read the broker's own `model.request` records; the cost is the provider's own price per call (rc14.7 on), and a call that carried none is counted but never priced ("$0.11+", or tokens only).
- Other Docker hosts over SSH (release A of `docs/designs/multi-host.md`): a `multi_host` host with an `ssh:` alias is read by Core every minute (containers with state, health, restarts, published ports and their traefik/compose labels, never their env; CPU, memory, disk, load, temperature), written to `state/hosts.json`. The Hosts tab shows each such host's full container list and why one cannot be read; the Overview's FLEET tile adds "+ 15 on 3 other hosts" beside this host's count, never summed into it (an unreachable host is not 0). Only three fixed read commands can be sent to another host (`ssh_hosts.READ_COMMANDS`); the alias is validated and passed after `--`; ssh runs with no secret from Core's environment; host keys must already be pinned. An alias that reaches this host's own Docker engine is refused. Beszel (`system_id`) still serves entries without an alias, until it is dropped.
- Other hosts in the health picture; Beszel removed (releases B and C of `docs/designs/multi-host.md`): Leela's scan judges every SSH host's containers by its local rules in Docker's own words (restarting, dead, exited non-zero, unhealthy, crash-looping; a clean exit is a finished one-shot) and a host with no fresh reading is itself the problem (`other_hosts` in the snapshot). PE says them in the scan's Telegram report ("Other hosts"), records them as incidents of their own kinds (`remote_container`, `remote_host`; never `container_health`, which is the kind a restart is proposed for) and their incident cards say "fix it there". They never reach Hermes or the planner: PE does not change other hosts. A Console turn's INVENTORY.md lists the other hosts, read-only, as Core last read them; a plan still cannot name them. Beszel is gone (its module, cache, locality pin and credentials); `system_id` and `local_system_id` still load and are ignored, and an entry without `ssh` is shown with its link only. INSTALL.md "Other hosts over SSH" replaces the Beszel section.
- Metrics-only hosts (rc14.10.1, live: SolarAssistant has SSH and no Docker): a `multi_host` entry with `docker: false` is read over SSH for its CPU, memory, disk, load and temperature only; its card says "no Docker", a failed read is that host not reading (alert and incident as for any other), and it has no containers to judge. Never guessed from a failed `docker info`: a Docker host whose Docker stopped still reads as failing.
- One count for every host (rc14.11, operator): the Overview FLEET tile counts this host's containers and the other hosts' read now ("102 / 102 healthy"), with a line under it: "15 of these on 3 other hosts", and "1 host not reading, not counted" when one is not read (never counted as zero). The dots and the tile's colour include them.
- Routes for the other hosts (rc14.11, release D of `docs/designs/multi-host.md`, off by default: `multi_host.ingress`): PE turns the other hosts' `traefik.*` labels into routes in one generated file, `pe-remote.yml`, in Traefik's File-provider directory, pointing at the host's address and the port the container publishes. A route is written only if it cannot take traffic from anything that already works (a named Host nothing here serves; entry points, middlewares and resolvers that exist here; a published, reachable port; names prefixed `pe-<alias>-`); anything else is listed on the Hosts tab as not routed, with why. The write takes the host-mutation lock, is atomic, is checked against Traefik's API and put back if refused, and is announced on Telegram. A host that does not answer keeps its routes. Live dry run: the one labelled remote container today (`homepage` on Unraid) is already served by a hand-written route, so nothing would be written.
- Remote routes on the Network tab (rc14.11.1, live after moving CASALAB's arr4k routes to labels): a route PE wrote for another host's container shows as the app (the router name from its label, e.g. `radarr4k`), tagged with its host (`CASALAB`) instead of FILE, with the container's icon (Core now resolves icons for the other hosts' containers, keyed `<alias>/<container>`, honouring `planetexpress.icon`); a DOWN one links to Hosts. Compose's own labels are no longer listed as "labels PE does not forward".
- The whole fleet on every tab (rc14.12, operator): Overview's Services shows the other hosts' stacks under "ON OTHER HOSTS" (grouped by Compose project, their host named, read-only: no drawer or controls); Farnsworth's line and the Crew tab's ship's computer log count every host ("102 of 102 containers across 4 hosts"), with a hosts line and how many routes PE wrote for other hosts. The Hosts tab gains this host's own card, full width and first (same CPU, memory, disk, temperature and load, by the same fixed metrics read run locally; its containers stay on Overview). The Network tab's routes are Homepage-style tiles: a bigger icon and name in a grid. A metrics-only host reports its OS, arch and kernel; host cards no longer print "not reportedC" or the architecture twice. The dashboard preview (`scripts/design_preview.py --state`) copies hosts, routes and icons too. The Console agent is told INVENTORY.md lists the other hosts' containers (live: asked about CASALAB's 4K apps, it searched this host with `sudo find /`).
- Boot settle: after a reboot, the scheduled scan and the weekly update pass wait until the host has settled (the stacks unit has finished, plus a short delay, and no container is still in its health-check start-up), for at most 15 minutes of uptime, instead of scanning at +60 s and reporting things that are not wrong yet. A failed stacks bring-up is not waited out. A scan you ask for (`/check`, the dashboard) always runs. Probe failures count as settled. See `planet_express/core/boot_settle.py`.
- `/prepare_reboot` (Telegram): proposes bringing every compose stack down before you reboot the host, behind the usual approval card. `/down all` (and so this) now stops stacks in the reverse of their boot order: a stack that others depend on (a VPN container whose network others share) goes down after its dependents, the ingress stack last, each service keeping its own `stop_grace_period`. With no cross-stack dependencies the order is unchanged. PE does not reboot the host.

### Added (v4 mission control, off by default)

Missions are disabled unless `missions.enabled: true`; with it off nothing below runs and v3 behaves exactly as before.
The database schema moves from 5 to 6, so **take a state snapshot before upgrading** (a v3 build refuses a v4 database;
downgrading is a snapshot restore, see INSTALL.md). The release candidates are tagged `v4.0.0-rc*` on `v4-next`.

- **Missions.** A mission is a goal, a scope and a grant, run by a supervised agent session you configure
  (`missions.runtime.argv`; no agent is bundled and no vendor is required). Observe and Propose missions investigate and
  propose; Repair missions change the host only after you approve the grant. A mission completes only when Planet Express's own
  pre-agreed verification checks pass, never on the agent's word.
- **Trust mode (rc14, `docs/designs/v4-trust-mode.md`).** Your approval is the permission. Once you confirm a plan, the session
  has the access you have at a terminal: Docker and passwordless sudo, through per-session accounts started by a root launcher.
  What protects the host is kept: the plan you confirmed (the approval is bound to its hash, and an approval made before trust
  mode never runs), a checkpoint taken before anything changes, a full record of every tool call, per-resource leases, a short
  hook hard-block list (wiping disks, deleting Docker data, touching PE's own config, secrets or database), and PE's own checks.
  The earlier restrictions are gone: the tripwire monitor, the scope-enforcing Docker proxy, the protected set, scoped sudo, the
  backup floor and restart-only grants.
- **The Console.** A dashboard tab where you describe a problem in plain words. A planning session investigates and proposes up
  to three options, each saying what it will change, what it will not touch, the risk, how to get back, and the checks PE will
  run. PE validates every plan against its check catalogue and this host's inventory; a refused plan goes back to the planner
  with the reason (two retries). You confirm one option on the Authorise sheet ("do it" / "go ahead" in the chat opens it; the
  button press is the approval) and it runs as a Repair mission. The result card shows PE's own checks. A turn that ends early
  still shows its plan, and why a session died is kept (`session-tail.txt`).
- **Undo.** A finished run can be rolled back to its checkpoint while the checkpoint is kept. It is the best path back, not a
  literal replay: only files that differ are restored, `compose up -d --no-deps` runs only on services whose effective
  configuration or state differs, profile-gated services are never named, and what was stopped is stopped again. An Undo reverses
  only what that run changed (checkpoint against the end-of-run snapshot); a later change by someone else is left alone and
  named (rc14.3). Since rc14.5 a plan lists every file it changes (`files`): they are hash-bound in the grant, leased, and
  captured wherever they are on the host, and the result card lists anything Undo will not put back, including files the run
  was seen writing outside the checkpoint.
- **Crash handling.** A crash during investigation, execution or verification ends in an honest resumable or recovery state;
  an execution is never replayed. A failed Repair closes as `failed` only when nothing its checkpoint covers changed and it wrote
  nothing outside it; otherwise it waits for you.
- **Ship's Memory.** Operator-confirmed facts, procedures and constraints are retrieved into a mission's brief; anything an
  agent proposes stays quarantined until you confirm it.
- **Surfaces.** Dashboard Console, Missions and Memory pages; Telegram `/missions`, `/mission <id>`, `/cancel_mission <id>`;
  approval cards bound to the grant's hash; optional standing grants (off by default, never for Change or Critical).
- **Setup and docs.** The wizard's mission-control answers and the launcher and session-access steps (journalled, repairable,
  undoable), INSTALL.md "Mission control", and `docs/handoff/v4/` (rehearsals, release proof map).
- **Release proof.** `tests/release_proof/`, the real-Docker repair rehearsal `scripts/rehearse_repair.py` (run with
  `scripts/run_rehearsal.sh --vm HOST` on a disposable host) and `docs/handoff/v4/release-proof.md`, which marks what still needs a
  human or a host run as PENDING. Mission control is dogfooded on the author's host, doing real repairs since rc14.4.

## [3.1.2] - 2026-10-12

No config change and no new dependency. Pull and restart.

### Fixed
- **A safe prune no longer reports the disk as it was before the prune.** The scan used to publish its snapshot,
  then prune, then hand Hermes the same stale snapshot, so an alert went out ten seconds after the problem was
  fixed (2026-10-11: "root disk at 81%" at 09:49:37, pruned by 09:49:58, reported as HIGH at 09:50:08). The prune now
  runs before the snapshot is published, and after a prune that passed the disk is measured again, so the dashboard,
  the incident reconciliation and Hermes all see the real number.
- **A successful fix is followed by a re-scan.** After an approved action, a rollback or an update pass that changed
  something, nothing looked again, so the dashboard, the findings and any open incident kept showing the fixed
  problem until the next 6-hourly scan or a manual SCAN. The pipeline now asks for one scan, which starts only once
  everything is quiet (after the mutation lock is released, so it cannot refuse the next approved action), merges
  any number of requests into one (an update pass of 26 services gives one scan), and fires after a short pause so
  the fixed service has settled. It is quiet: no progress messages, silent when nothing is new, one line when
  findings cleared, and a normal report and plans only for findings that are new. Failed fixes do not trigger it.
- `/update` no longer repeats a refusal reason in its reply.

## [3.1.1] - 2026-10-11

### Added
- **`/update` works for AdGuard.** The network guard exists so a bad update cannot take DNS and ingress (and this
  bot's route to you) down with no one watching. It is unchanged, with one exception: a person's approved,
  one-service canary update of AdGuard. The pull happens first, while DNS still works; the rollback is a local image
  id and needs no network. The approval card says plainly that this instance stops answering for a few seconds. The
  weekly pass and every automatic origin still refuse guarded services outright (now enforced in the runbook policy
  as well as in the pass's own service list). Restart, stop and every other action on AdGuard stay refused.
  Traefik stays refused: it is pinned to a version tag, so there is nothing for a canary to move; change the tag in
  its compose file by hand.

## [3.1.0] - 2026-10-11

Upgrading from 3.0.x needs no dependency change. **Before the first weekly pass after you upgrade**, add any untagged
database engine to `exclude_services` (see `config.example.yaml`): an image with no tag is now updated like any other
`:latest` image.

### Added
- **A weekly digest of what the update pass did.** The pass was silent on success, so 15 clean updates looked
  like nothing happening. Every pass now sends a Telegram digest: what was updated, how many were already on the
  latest, what was rolled back (a failed rollback is reported as urgent, never as resolved), what could not be
  updated and why, and what is kept manual on purpose (the network guard and `exclude_services`).
- **`/update <stack> <service>`** updates one service now: the same canary as the weekly pass (pull, recreate,
  watch, roll back by itself if it does not come up healthy), behind an approval card. Traefik and AdGuard are
  refused with an explanation: they carry the network and are updated by hand.

### Changed
- **An image written with no tag is treated as `:latest`** and updated by the weekly pass, as Docker itself reads
  it. Digest pins (`@sha256:`) are still never moved. Exclude any untagged database engine in
  `exclude_services` (see `config.example.yaml`).
- **Image age is no longer a finding.** "Stale :latest for 60 days" only meant the publisher had released nothing
  newer, and the report ranked it HIGH. Hermes no longer receives it; the weekly pass compares against the registry.

### Fixed
- Zoidberg's eligibility check read the first line of `compose config --images <service>`, which also lists the
  images of everything the service depends on, in no fixed order. It made `tubearchivist` look like `redis`. It now
  reads the service's own image from compose's JSON.

## [3.0.1] - 2026-10-10

Maintenance release: no behaviour change, no config change, no new dependency.

### Fixed
- `ruff check .` passes. It reported 162 errors on the v3 line and 41 on `main`, so CI's lint step had been
  failing. Import order and unused code were cleaned up, the blind excepts in the two stack orchestrators are
  declared in `pyproject.toml` as the provider boundaries they are, and the remaining style findings were fixed.
- A test in `tests/test_state_snapshot.py` was defined twice under the same name, so the duplicate was never
  run; the identical copy is removed.

## [3.0.0] - 2026-10-10

Planet Express now runs on more than one kind of host and installs from a browser. An upgrade from 2.6.x
needs no config change and no new dependency: pull, run `scripts/web_access.py` (with `CASA_CONFIG` set to
your config if it is not in `/etc/planetexpress`), and restart the two services.

### Added
- **MOS support.** Planet Express runs on MOS (sysvinit, RAM root, no sudo) as well as Ubuntu/systemd,
  behind `HostControlProvider` and `StackOrchestrationProvider` (the service-control and stack-orchestration
  seams extracted in 2.x are now the real thing, with a MOS implementation of each). On MOS it installs on a
  pool, runs as root (acknowledged explicitly), uses the standalone `docker-compose` binary, and is restored at
  every boot by a merged block in `/boot/optional/scripts` that never replaces your own commands. A soak
  monitor and boot-time resume are included.
- **A Hosts screen inside the dashboard shell**, with a typed cause for every "unknown" reading, and one
  head-and-shoulders portrait per crew member used everywhere.
- **A browser setup wizard** (`sudo ./setup.sh`). It scans the host, builds a reviewable plan, and applies
  only what you approve, through the same typed-step discipline as the engine: every step validates its
  parameters, compare-and-swaps the files it touches against what the plan saw, journals before it acts,
  and is verified by reading the host back. Ten screens (welcome, scan, location, power tier, Telegram,
  operator account with a verified authenticator, LLM key, review, install, done). Served over HTTPS on
  private addresses only, with a one-time link, strict request checks, and a refusal to install while the
  host is reachable from outside. Works on Ubuntu (systemd) and MOS.
- **Undo, repair and uninstall.** Undo reverts an install from its journal and only touches what it can
  prove it made. Repair shows only what would change. Uninstall removes the services, units, MOS boot-hook
  block and sudo grant (`file.remove`, `service.disable`, `boot_hook.remove`) and keeps configuration,
  secrets, state and data. Each removal keeps a private copy and can itself be undone.
- `python -m planet_express.setup {discover,plan,apply,undo,serve}`, the same machinery without the browser.
  `serve --preview` shows every screen without root and installs nothing.
- **A held rollback window can be settled from the dashboard.** A failed canary inverse pins its
  rollback window open until a human closes it, but nothing let a human do that: on casaserver it
  blocked every safe prune from 2026-09-27 to 2026-10-08 while `/` sat at 84%. The OPEN ROLLBACK
  CANDIDATES panel now has a SETTLE button (held windows only, elevated session, CSRF-checked,
  audited as `canary.window_settled`) backed by a `canary.settle` RPC.
- **A prune blocked by a held window says so.** Telegram names the window and the way out (at most
  once a day per distinct block); an unreadable window table gets its own alert.
- **`prune.safe` also clears unused build cache** (`docker builder prune -a -f`).

### Fixed
- `scripts/web_access.py` looks for the config in the install directory (where a clone-in-place install
  keeps it) and fails with a clear message when there is none, instead of a traceback.
- `/etc/init.d` discovery fails open when the directory is missing; the init script loads its environment
  without mangling a `$` in a password hash; the dashboard's master pid is recorded by the script itself so it
  survives dropping privileges.

## [2.6.0] - 2026-10-03

### Added
- **`casa_boot` repairs a broken cold boot instead of only reporting it.** A dead
  `network_mode: container:<id>` reference (the container it pointed at was recreated under a
  new ID, e.g. after Gluetun restarts) is now detected and force-recreated; a stack that failed
  its first `up -d` gets one retry. A retired service (deliberately stopped, e.g. Lidarr) no
  longer fails the boot it was retired from.
- **A normalized dependency graph, built from the real compose files on every boot.** Five
  detectors (`depends_on`, `network_mode` namespace references — same-project and, for the
  first time, cross-project — shared bind mounts, Traefik router→service, and environment
  variables that name another service by hostname) feed a graph that `casa_boot.py` now
  consults to order stacks, falling back to the previous network-first-then-alphabetical order
  whenever nothing needs reordering or the graph can't be built. Proven against the real fleet
  (102 edges, 0 unresolved) and a real reboot before landing.
- **`HostControlProvider`, a host-control abstraction** (`planet_express/core/host_control.py`,
  `planet_express/execution/host_control_systemd.py`) — a faithful, behavior-unchanged
  extraction of the service-control and uptime/memory reads the engine and monitor already do,
  behind an interface a future non-systemd host could implement. Not yet used by anything;
  landed as tested, inert groundwork, not a behavior change.

### Fixed
- **A test could overwrite live monitoring data if the suite ever ran inside a deployed
  checkout instead of a sandboxed clone.** `config.STATE_DIR` defaults relative to `config.py`'s
  own file location, not to a test's `CASA_CONFIG` — one test's mocked snapshot wrote straight
  over the real `state/latest_monitor.json` this way during this release's own validation.
  Isolated with an autouse fixture in the two affected test files.

### CI
- **Python version matrix widened from 3.11/3.12 to 3.11/3.12/3.13/3.14.** Nothing in the
  dependencies or the codebase actually required 3.12 specifically; this makes "does Planet
  Express run on something newer" a continuously-verified fact instead of a one-off local
  observation, ahead of a planned host OS upgrade.

## [2.5.1] - 2026-10-01

### Fixed
- **The Other hosts screen is reachable.** 2.5.0 shipped the screen and its route with no
  link to either, so `/hosts` could only be reached by typing the URL. It is a nav item now.
  Adding it also fixed the tab click handler, which bound every `.tab` and would have passed
  `undefined` for a link, deactivating every panel and racing the navigation.
- **The header stopped clipping its right-hand controls.** The single-row topbar wraps below
  1560px rather than 1180px. Measured, not guessed: the row needs 1536px for nine tabs and
  needed 1465px for eight, so every viewport between 1181 and 1465 was already pushing the
  log button off the right edge before this release added a tab.

## [2.5.0] - 2026-10-01

### Added
- **Other hosts, observed through the existing Beszel hub.** Planet Express can now show the
  configured hosts on the LAN with their current stats and container lists, and link out to
  each host's own UI. Those cards are deliberately read-only: the host running Planet Express
  remains the one local card, read from its Docker socket, with all of its existing controls.
- **A host inventory in `multi_host`.** A configured entry supplies the stable Beszel system id,
  the display name and the optional outbound link, so a host still has a name, a row and a link
  when the collector cannot answer. The new `BESZEL_USER` and `BESZEL_PASSWORD` credentials
  live only in the root-only `/etc/planetexpress-dashboard.env`, never in `config.yaml` and
  never in the browser.

### Changed
- **Which Beszel system is local is derived from evidence, not declared in configuration.**
  Planet Express compares every reported container-name set with the names from its local Docker
  socket, with a minimum evidence threshold and a margin over the runner-up, so the system it
  already controls cannot appear again as a remote card. `multi_host.local_system_id` is an
  optional pin for an inconclusive derivation, but an apply is refused when that pin disagrees
  with conclusive Docker evidence instead of letting configuration silently override it.
- **A host that cannot be read is unknown, not absent and not zero.** Configured entries keep
  their identity and render the reason when the hub cannot be reached, when the host's timestamp
  cannot be trusted, or when the account cannot see it. Setup failures are equally explicit:
  no credentials, refused credentials, and an account that authenticated but is listed on no
  system are different conditions with different fixes; the last returns HTTP 200 with an empty
  list and is otherwise indistinguishable from an empty fleet. A real host with no containers
  remains a real empty list rather than an unreadable one.

### Security
- **Remote data cannot become a control.** Remote container labels are not ingested, no remote
  value reaches the action layer, and this observation-only slice adds no action or execution
  capability.

## [2.4.0] - 2026-09-29

### Added
- **Stack controls in the dashboard.** The drawer can bring a stack UP or DOWN and restart an
  individual service, using the typed steps that already existed instead of asking an operator
  to phrase the same request in chat. The surface asks core what it costs rather than carrying
  its own list of actions or risk classes, so policy cannot quietly drift between the two.
- **An elevated dashboard session for direct R2 and R3 requests.** Re-entering the operator
  passphrase grants a short, sliding window bound to that browser's device token, the current
  operator epoch and the stored passphrase fingerprint; a reset therefore invalidates it. The
  window renews only when an action actually spent elevation, rather than whenever a request
  happened to succeed.

### Changed
- **The direct-request ceiling is now per origin.** The dashboard may default to R1–R3 because
  requests above R1 require elevation there, while Telegram remains at R1 because a chat message
  cannot prove the same elevated session. Changing that ceiling is itself checked in core under
  the mutation lock, so an unelevated config edit cannot grant the authority it then uses.

### Fixed
- **A QR rendering failure no longer leaves a credential reset half-done or unexplained.** A
  failed `qrencode` is non-fatal after the new credentials are written, and both a command that
  cannot start and one that starts but exits nonzero now tell the operator that the QR code was
  not drawn instead of abandoning the reset or silently omitting the result.

## [2.3.0] - 2026-09-28

### Added
- **Widgets for every locally running app that has a measured API.** The dashboard grew from five
  widgets to fourteen, using the live applications rather than guessed documentation and keeping
  unverified image matches out of the registry. Numeric values are normalised through one bounded
  path so malformed JSON cannot turn a panel into a plausible but wrong count or byte total.
- **Application icons across the dashboard.** Core resolves an icon for each container, warms a
  cache outside the scan's critical path, and records the result for the drawer, detail view,
  widget headers and router pills. A slow or stuck icon server therefore cannot hold a monitoring
  scan indefinitely, and a detail page can still render its icon map without a live core RPC.

### Security
- **An icon label may select a sanctioned slug, never make the dashboard fetch a URL.** Icon
  downloads are restricted to the pinned HTTPS source, bounded for the whole exchange and size,
  verified as PNG by their bytes, and served only after core has cached them. This keeps the
  project's first outbound internet path from becoming a label-controlled request or script
  surface.

## [2.2.1] - 2026-09-28

### Fixed
- **A host with paths carved out of it now links to its root.** A router whose rule is
  `Host(…) && !(PathPrefix(`/a`) || PathPrefix(`/b`))` serves that host's root — the negation
  only excludes those prefixes, usually because a sibling router sends them to another
  container. 2.2.0 refused the whole shape and lost the link (adventurelog: `travel.casalan.com`
  and `travel.casaalmida.com` had no button, while the sibling served `/admin` and `/media`).
  Read now, narrowly: a trailing negated group of Path/PathPrefix terms, none of which covers
  the root. A negated Header, a positive path group, or anything after the negation still
  emits nothing.

## [2.2.0] - 2026-09-28

### Added
- **Launch links.** Overview stack tiles show `↗ n` launchable containers and open a stack
  drawer (LAN ↗ / WEB ↗ per container, ◉ where a widget file names the image). Network
  router pills are links; a router with a LAN and a public host is a split pill; a DOWN pill
  opens the container's detail view instead. Container detail has OPEN ↗ / WEB ↗ in the
  header (the phone's bottom bar on mobile). Only a plain `Host()` hostname becomes a link.
- **Container widgets, server-side.** `GET /api/containers/<stack>/<service>/widget` returns a
  container's live app stats (Sonarr, Radarr, Prowlarr, Immich, AdGuard) fetched by the dashboard from the app's own
  API. Keys live in `/etc/planetexpress-dashboard.env` and never reach the page. A key goes
  only to an image pulled from a registry the widget names, on a docker bridge network, never
  across a shared network namespace; answers are size-, time- and shape-bounded. See
  INSTALL.md, "Container widget keys".
- **SCAN ✈ scans.** The header control was a link to `/` that reloaded the page; the Backups
  tab carried a line of copy admitting the dashboard could not trigger a scan. It now runs
  the same full pipeline Telegram's `/check` runs and answers in the request: "started", or
  "host busy (…)" with the reason. A scan started from Telegram or the scheduler dims the
  button too.
- **The widget on the container view.** Second after the verdict: live stats (and a queue or
  a line), a "needs an API key" card naming the env vars, or the API's failure with the last
  good values dimmed. A container without a widget shows nothing. When the widget is working
  the logs fold away behind a "show logs" toggle.

### Changed
- **Launch links are keyed by container, joined through the container's own Traefik
  labels.** The router's service name matched a compose service for 27 of 64 routes, and
  compose service names repeat across stacks, so a link could land on another stack's `web`.
  Core reads which container declares each router and service (`containers.routers`, one
  `docker ps -a` per call, `docker inspect` only when a container changed), and a link is
  offered only when one container declares both. Config `links:` `name` is now a container
  name (`CASA_ADVENTURELOG`, not `adventurelog`).

### Fixed
- **A canary update could retag another service's image.** `docker compose config --images
  <service>` returns every image in the related set, in a non-deterministic order, and the
  canary took the first line. On 2026-09-27 that was Traefik's during a *gluetun* update: the
  automatic rollback ran `docker tag <gluetun's image> traefik:v3.6.25` and Traefik spent four
  hours exiting with "command is unknown: --configFile". A canary now takes its reference from
  the container it is updating, requires compose to configure that same image for that same
  service, and re-checks the binding immediately before the tag.
- **The VPN port-forwarding check alerted on a port that was merely rotating.** ProtonVPN
  hands out a new forwarded port every two hours, and a refused NAT-PMP renewal leaves it
  empty until the next cycle — 7 of 24 renewals over 48h. The check fired on a single sample
  of "no port", three times on 2026-09-26 alone, each proposing a plan for something that
  fixes itself. It now asks gluetun's log how long the forward has actually been gone and
  alerts only past a renewal cycle. Inside the grace the fault is still reported, never as
  healthy.
- **A widget key could follow a reused address.** The container is inspected, then the
  fetcher opens a socket to one of its addresses; in between, a recreate can hand that bridge
  address to another container. The target is re-read immediately before the key leaves the
  process, and the request is abandoned unless it is the same container, still running, on
  the same address.
- **The dashboard showed stale config after an activated edit.** Activation re-execs core
  only, so `paused_containers`, `backup_jobs` and `links` on the dashboard were whatever it
  last imported. It now asks core what is enforced (`config.enforced`), and a pause edit moves
  the fleet cells and the healthy and unhealthy counts together.
- **The Traefik router list stopped at 100.** Traefik's API pages; the Network tab now
  follows `X-Next-Page`.

## [2.1.0] - 2026-09-25

A layout pass over all eight tabs, implementing `docs/designs/archive/planet_express_design_v21/handoffs/
V2.1-ABOVE-THE-FOLD.md`. The design system itself is unchanged — `static/cockpit.css`'s first 582
lines stay byte-identical to the v20 package. Every tab's primary content now sits above the fold
at 1440×900; measurements are in `docs/handoff/T45-brief.md`.

### Added
- **A Crew tab.** The eight crew cards and Farnsworth's per-tab commentary used to be a ~150px
  sidebar on Overview, Backups and Network. They have a tab; the other three got the width back.
- **Overview summary tiles.** FLEET, HULL, BACKUPS, NETWORK and SYSTEM, each showing the worst
  state it summarises and opening the tab it belongs to.
- **A line-number gutter and locked-line tints in the config editor**, so a key the core will
  refuse to change is visible in the file rather than only in a chip list above it.
- **Static assets carry their file mtime.** After a deploy a browser holding the previous
  `cockpit.css` rendered new markup with the old stylesheet, which is indistinguishable from a
  broken release.

### Changed
- **The chrome is one 54px row.** A header, a status rail repeating it and a tab row used ~110px
  before any content; the rail and the header sparkline (a duplicate of the System tile) are gone.
- **Backups** is a verdict strip over two columns, with the weekly pod laid out horizontally
  instead of one 120px pod floating in a full-width panel.
- **Network** leads with AdGuard, and the routing matrix is four labelled zones of one-line pills
  instead of 78 two-line cards in a 20-column wall. LAN twins merge, `docker` is untagged.
- **Actions** is two columns: what wants a decision on the left, what is wrong on the right.
  Incidents are rows with the evidence on click, behind an OPEN/RESOLVED filter.
- **History** is run cards beside a sticky detail pane, replacing full-width rows in which one
  service's dot floated in 2,000px of timeline.
- **Chat** is ask-left, answer-right. Evidence cards lead with what was checked rather than with
  an argv, which opens behind the disclosure.

### Fixed
- **Summary tiles that claimed the host was healthier than it was.** Thirteen of them, all one of
  two mistakes: one sensor gating another's reading (services gated the fleet, AdGuard gated the
  router count, uptime gated the memory bar, certificates gated the backup jobs), or an unknown
  count rendered as zero. The Overview PLANS count in particular read a field the retired shell
  planner wrote and nothing writes now, so it was structurally always zero.
- **Approval receipts reported failed executions as PASSED.** The field is `execution.status`, not
  `execution.state`, so the comparison was `undefined !== "failed"` and every approved item went
  green.
- **The routing matrix lost routes.** Entries were keyed by short name, so two providers defining
  the same name overwrote one another.

## [2.0.5] - 2026-09-24

### Fixed
- **Chat reported that a running container did not exist.** Asked about "TubeArchivist" it searched
  `docker ps --filter name=`, found nothing, and said so — while `CASA_TA`, the `tubearchivist`
  service of the `media` stack, was up and had been inspected one question earlier. Containers here
  are `CASA_<SOMETHING>` and Compose service names are different again, so a name filter misses
  constantly. The prompt now shows the model how to list every container with its project, service
  and image labels and match against all of them, and forbids concluding absence from a filtered
  search: that is a fact about the search, not about the host. A test asserts the command the
  prompt recommends is one the read-only allowlist actually permits.
- **Chat asked questions nobody could answer.** Each question is an independent investigation with
  no memory of the last, but the transcript UI looks like a conversation — so a model that ended
  with "what exactly do you want to check?" invited a reply that arrived as a new investigation
  knowing nothing about the exchange. The prompt now states plainly that the operator cannot reply,
  and requires naming the missing fact and answering under a stated assumption instead.

## [2.0.4] - 2026-09-24

### Fixed
- **Actions and History opened with a screen of empty space.** A tab whose panel is a sibling of
  the replaceable dashboard snapshot leaves the live region's two-column grid with nothing in its
  main column, so it stood at the height of the sidebar with the real content below the fold. Chat
  and Config had each solved this with their own rule — a per-tab fix a new detached tab silently
  does not get. One list, one rule, and a test that reads the detached tabs out of the template so
  the next one cannot be forgotten.

## [2.0.3] - 2026-09-24

### Changed
- **The Actions tab holds only what wants a decision.** It used to open with four full-width cards
  of canary update history — each with a timeline, each reading "all clean" — while the approve and
  deny buttons sat below the fold. Actions now shows, in the order they ask something of you:
  Flight Authorisation, the Incident Console, and open canary rollback windows. Open windows stay
  here on purpose: one means an update is still in flight or its automatic inverse failed and is
  waiting for a human.
- **New History tab** for the deployment manifest — what already happened, and the one thing on the
  old tab you could never act on. It keeps its 60-second refresh: the panel sits outside
  `#dashboard-live` (it has to follow the docks, which must stay outside it so a snapshot swap
  cannot wipe an in-flight decision), so the refresh swaps it by id instead.

## [2.0.2] - 2026-09-24

### Fixed
- **A truncated diagnostic no longer reads as a complete one.** Tool output is bounded before it
  reaches the model, because it is re-sent every turn of the loop. Handed the first 2,000 characters
  of a 40,000-character `docker ps` with no marker, the model reported that the containers it could
  not see did not exist and told the operator to investigate a container that was running fine.
  Truncation now says so in-band, gives the full size, and states that absence cannot be concluded
  from a partial view; the cap is 8,000 characters. Affects chat investigations and the planner's
  diagnostic pre-check, which share the path.
- `/help` still described `/rollback` as taking a plan id and `/install` as diff-approve. Both have
  been wrong since the 2.0 rework: rollback takes an execution id and undoes what a run applied,
  and `/install` is one approval covering the compose write and bringing the stack up.

## [2.0.0] - 2026-09-24

Every change to the host is now a typed step in an approved runbook. There is no shell.

### Changed
- **Typed execution replaces LLM-written shell plans.** A plan used to be a list of shell command
  strings an LLM wrote, run through `subprocess` with `shell=True` and vetted by a pattern-matching
  `_safety_check()`. A plan is now a **runbook**: a list of steps chosen from a fixed catalogue,
  each with a schema-validated parameter model, a risk class, a verifier and — where one exists —
  an inverse. A model chooses which step to run; it never writes what runs.
- **Every step is bound to its target when proposed and re-checked before it acts.** A compose file
  edited, a container recreated, or a stack's service set changed between approval and execution
  fails the step without running it, rather than acting on something else.
- **Outcomes come from the host, not from exit codes.** A restart is "verified good" only after the
  container is healthy; a stop only after it is really stopped; a compose write only after the file
  holds the approved content.
- **Approvals moved into the database** with the plan and its fingerprint, so a card cannot be
  replayed, a stale card cannot be approved, and the dashboard and Telegram see the same thing.
- **Bender's role narrowed** to the argv runner and the sudo allowlist. It no longer executes plans.

### Added
- **Multi-step runbooks** with per-step state, plus **ABORT** (between steps and during a wait,
  never killing a dispatched command) and **ROLL BACK**, which reverses only steps whose recorded
  pre-state proves they changed something, and reports the ones it cannot reverse.
- **`update.canary`** — the weekly canary as a two-phase typed step: resolve and pull, then deploy
  exactly that image, verify the container is running it, and watch it. A failed deploy or watch
  retags the previous image and watches that too. Its rollback window lives in the database, and a
  failed inverse pins the window open so a prune can never remove the image needed to recover.
- **`compose.write`** — compose edits as compare-and-swap writes: no symlink on any path component,
  temp file, fsync, mode/owner/ACL preserved, atomic rename. `/install` and Amy's edits are one
  approval covering the write *and* bringing the stack up. The undo proves the file is the one the
  step wrote (device + inode, re-checked immediately before deleting) rather than trusting content.
- **Incident history**, a **config editor** with compare-and-swap saves, and a **chat** interface,
  all behind the same approval model.
- **A throwaway VM rehearsal harness** (`tests/homelab/`) with fixture stacks and a local registry,
  used before every deployment.

### Removed
- `_run_command()`, `shell=True`, `_safety_check()` and its forbidden-command list, the plan
  executor and its CLI, the compose diff-approval flow, `/skip`, the `legacy_plans_enabled` switch,
  `state/pending_plan.json`, `state/pending_diffs.json` and `state/rollback_candidates.json`.
  A plan or diff left pending by the old flow is announced once at startup and retired, not run.

### Fixed
- An operator's **rollback could be refused by a cooldown** — the attempt limits applied to the undo
  as well as the action, and you always roll back something that just happened.
- A read-only diagnostic naming a forbidden stack stayed refused; that rule was moved out of the
  deleted `_safety_check()` rather than lost with it.

## [1.1.0] - 2026-07-23

### Added
- **Redesigned Scruffy dashboard: Backups, Network, and Actions tabs.** Borg daily/weekly
  backup status moves out of a raw `<pre>` dump into a proper table; a new Certificates
  table surfaces Traefik ACME cert data (`check_certs()`) that was collected every scan but
  never rendered anywhere; a new live Network tab polls Traefik's routers API and AdGuard's
  stats API (`casa_scruffy_net.py`, 2s timeouts, never raises — AdGuard degrades to "not
  configured" without `ADGUARD_USERNAME`/`ADGUARD_PASSWORD` in the new optional
  `/etc/planetexpress-dashboard.env`); Actions tab reorganizes the existing pending-plan/
  update-history/rollback views — no new execution paths, dashboard stays read-only.
- `config.telegram_bot_username()` — optional `TELEGRAM_BOT_USERNAME` (also in
  `/etc/planetexpress-dashboard.env`, not the main secrets file, since a bot's `@username`
  is public) drives the dashboard's "Approve via Telegram" deep link, which previously
  hardcoded this project's own bot handle and would have opened the wrong bot for every
  other installation.

### Fixed
- `/skip` and other bare `state.transition(PipelineState.IDLE)` calls in
  `casa_farnsworth.py` never cleared `pending_plan_id`, so the dashboard could keep showing
  a "pending plan" pill for a plan that was no longer awaiting approval. `transition()` now
  always clears pending-plan state on any transition to `IDLE`, regardless of caller.
- Dashboard fleet matrix/sidebar copy could report a container with a failing/starting
  healthcheck as fully healthy when no Hermes finding existed for it yet, and separately
  counted deliberately-paused containers (`config.PAUSED_CONTAINERS`) as "online" instead
  of a distinct "paused" state.
- Tab selection didn't resync on browser Back/Forward (hash changed without the visible
  tab updating); pending-plan card dismissal didn't survive the 60s auto-refresh.
- Recent-errors diagnosis and "+N more" count used the 25-item-capped `recent_errors` list
  length instead of Leela's real `recent_error_count`, understating totals past 25.
- All found and fixed via the standing independent Codex review gate
  (`codex review --uncommitted`) per `CLAUDE.md`.

## [1.0.0] - 2026-07-20

### Added
- **Spec 8: docs/packaging polish, CI, first tagged release.** `.github/workflows/ci.yml` runs
  `ruff check .` + the full pytest suite on every push/PR against Python 3.11 and 3.12 — scoped
  honestly to what's actually CI-testable: the pure-logic suite built up across Specs 2-4 (state
  round-trips, safety-check allow/deny, notifier/dashboard/template rendering against faked
  collaborators), never real Docker/sudo/systemd behavior. New `requirements-dev.txt` (runtime
  deps + `ruff`), and 9 pre-existing lint findings (unused imports, unnecessary f-string prefixes,
  one ambiguous single-letter variable name) fixed across `casa_bender.py`, `casa_farnsworth.py`,
  `casa_leela.py`, `config.py` — none behavioral, all cosmetic/dead-code. New `CONTRIBUTING.md`
  with dev setup, lint/test commands, and a pointer to the standing second-review gate in
  `CLAUDE.md`. README gains a Mermaid architecture diagram and an explicit "What's tested, what
  isn't" section stating plainly that CI covers pure logic only, with a manual pre-release
  checklist for everything else (deploy, full pipeline run, Telegram approval, Amy diagnosis,
  Zoidberg canary/rollback, dashboard/widget). 88/88 tests passing, 0 ruff findings. First semver
  git tag once dogfooded — closes out the 9-spec public-release roadmap.
  An independent Codex review found **2 real issues**, both fixed: (1) the CI workflow as
  originally written would fail on a clean checkout — several tests point `CASA_CONFIG` at the
  gitignored, host-specific `config.yaml`, which doesn't exist on a fresh runner, so the pytest
  step now sets `CASA_CONFIG` to the tracked `config.example.yaml`; (2) the README's architecture
  section overstated the approval model, implying every host mutation goes through Farnsworth's
  Telegram approval — corrected to state that Zoidberg's canary updates and safe-prune are both
  automated, notify-after rather than approval-before, bounded by their own watch/rollback and
  safety-gate logic instead.
- **Spec 7: Homepage-widget-compatible endpoint.** One new route, `GET /api/widget` on
  `casa_scruffy.py`, returning `jsonify(dashboard_data.summarize_health())` — no new
  summarization logic needed, since Spec 6 deliberately shaped `summarize_health()` to
  already match gethomepage.dev's `customapi` widget contract (a `url` + a `mappings`
  array of `{field, label, format}`, no fixed top-level response key required). Inherits
  the dashboard's existing "never 500, even with zero state files present" behavior for
  free (`status: "unknown"`/`state_available: false` on a fresh install). No new systemd
  unit, no auth — same LAN-trust posture as the rest of the dashboard. `INSTALL.md` gains
  a "Homepage widget" section with a copy-pasteable `services.yaml` snippet, and its
  "Systemd units"/"What this does not cover" sections are corrected to reflect that the
  dashboard (Spec 6) has actually shipped, rather than still describing it as upcoming.
  88/88 tests passing (2 new). Live-verified on this host against the real pipeline's
  current status, and wired into this host's actual Homepage instance.
- **Spec 6: minimal read-only web dashboard (`casa_scruffy.py`).** New, standalone
  systemd unit (`casa-dashboard.service`) — deliberately separate from
  `casa_farnsworth.py`, the security/execution-adjacent daemon, so a bug in a glance
  dashboard can never touch anything that executes a command. Reads the six Spec 3
  state files through a new `dashboard_data.py` (zero Flask import, pure summarization
  functions returning JSON-primitive dicts), built so Spec 7's future Homepage-widget
  JSON endpoint can reuse it directly — `summarize_health()` is already shaped to match
  that contract. Flask + Jinja2 (the first web-framework dependency in this repo,
  deliberately not FastAPI/uvicorn — every data source is a synchronous local file
  read), no JS, `<meta http-equiv="refresh">` for auto-updating. No auth — LAN-trust
  model, matching how Homepage itself is exposed; `deploy.sh` makes enabling it an
  explicit interactive opt-in rather than a silent default, since even read-only
  access is real information disclosure on the LAN. `casa-dashboard.service.template`
  deliberately omits `Requires=docker.service` and `EnvironmentFile=/etc/planetexpress.env`
  — this process needs neither Docker access nor any LLM/Telegram secret in its
  environment, the concrete embodiment of "don't conflate blast radii."

  An independent Codex review found **4 real issues**, all now fixed: (1) the health
  indicator only consulted Hermes' findings, so a monitor snapshot already showing real
  crash loops/disk-critical/incomplete stacks stayed "ok" for the entire window between
  Leela writing state and Hermes finishing analysis (every pipeline run has one), and
  indefinitely if Hermes ever failed outright — monitor-derived severity is now a
  first-class input to the status calculation; (2) `/status` and `/updates` each
  overwrite the shared monitor state file with a partial snapshot (`/updates` writes
  none of containers/disk/stacks/system at all), and the dashboard was treating the
  resulting empty pydantic defaults as confirmed real data ("0 containers healthy")
  instead of "not collected this run" — sections now check `MonitorSnapshot.mode`
  before trusting fields that mode doesn't populate, and show an explicit
  not-available message instead; (3) a pending plan kept displaying as "still pending"
  indefinitely after being approved, executed, or cancelled, since `pending_plan.json`
  is never deleted — now cross-references `RunStatus.state`/`pending_plan_id`, the one
  live signal that's actually authoritative; (4) update-history alert styling checked
  for `status` values ("stable"/"success") that don't exist in `casa_zoidberg.py`'s
  real vocabulary, so every real successful update rendered with red alert styling —
  fixed with the actual status set, decided in Python not guessed at in the template.
  86/86 tests passing (24 new). Live-verified on this host both before and after the
  fix pass, against real pipeline data, not fixtures.
- Repo scaffold: LICENSE (MIT), README, this CHANGELOG, and `CLAUDE.md` establishing a standing
  independent Codex-review gate for security/release-relevant work — same convention used on the
  author's other public project (Billarr), applied here from the very first commit rather than
  bolted on later.
- Initial commit of the existing pipeline (Leela/Hermes/Farnsworth/Bender/Zoidberg/Amy) as it runs
  today — hardcoded to the author's own host. This is the real starting baseline the generalization
  work happens against, not a rewritten-from-scratch v1.
- **Spec 1: config-driven topology.** `config.py`'s hardcoded `STACKS_ROOT`/`FORBIDDEN_STACKS`/
  `MOUNT_UNITS`/`PAUSED_CONTAINERS` are now loaded from a validated config file (`CASA_CONFIG` env
  var, default `/etc/planetexpress/config.yaml`) instead of being literal Python constants —
  `config.example.yaml` ships with generic placeholder values for anyone installing this for
  themselves. Bad or missing config now fails fast with a clear, field-level error. Unknown config
  keys are rejected outright (an independent Codex review caught that a misspelled key would
  otherwise silently vanish and quietly disable whatever safety list the operator thought they'd
  set) and `stacks_root` must be an absolute path. `casa_zoidberg.py`'s `EXCLUDE_SERVICES` moved
  into the same config, closing a drift gap where it lived as a local constant instead of the
  shared source of truth. The long-dead `casa-sysadmin-context.yaml` (a leftover design doc from
  before the real pipeline existed — confirmed via grep that nothing had called its loader in
  months, and its content had gone materially stale with nothing to catch it) is retired, not
  migrated.
- **Spec 2: Notifier interface abstraction.** `casa_farnsworth.py`'s 57 direct `TelegramClient`
  call sites are now split behind a `Notifier` interface (`notify`, `request_approval`,
  `interpret_decision`, `resolve`) — outbound notifications and the plan/diff approve-or-cancel
  flow are channel-agnostic in shape now, backed by `TelegramNotifier` for v1 and a `FakeNotifier`
  for tests. Deliberately does not cover the `/stacks`/`/up`/`/down`/`/mounts`/`/help` remote-control
  command parsing — a genuinely different interaction model, left on `TelegramClient` directly.
  Known gap: `casa_bender.py`/`casa_zoidberg.py` still talk to `TelegramClient` directly for their
  own step-status/rollback notifications — deferred rather than tripling this spec's size. Verified
  live against the real bot: a real approve tap ran a real (harmless, read-only) plan through Bender
  end to end, and a real cancel tap was exercised twice, including on one genuine organic finding.
- **Spec 3: state schema stabilization.** The 6 state files (`latest_monitor.json`,
  `latest_findings.json`, `pending_plan.json`, `run_status.json`, `rollback_candidates.json`,
  `update_history.json`) now carry a `schema_version` and are validated at the write boundary via
  new `state_models.py`, instead of each producer writing an ad hoc dict literal — so a future shape
  change trips a version check instead of a silent `KeyError` in a consumer (the planned read-only
  dashboard). Internally-produced files are strict; `Findings`/`PlanSet` (LLM-produced) tolerate
  extra fields rather than crash the pipeline over unexpected LLM output shape. Consolidated a
  duplicated `ROLLBACK_CANDIDATES_FILE` definition (independently defined in both
  `casa_farnsworth.py` and `casa_zoidberg.py`) into `config.py`, and fixed `casa_leela.run_full()`
  never setting a `mode` key unlike `run_status()`/`run_updates()`. `update_history.json`'s on-disk
  shape changes from a bare list to an enveloped `{"schema_version":1,"entries":[...]}` — not
  migrated, since that history is low-stakes. An independent Codex review caught that
  `UpdateHistoryEntry.old_id`/`new_id` were required strings when the real code legitimately
  produces `None` for a stopped service — fixed to `Optional[str]`.
- **Spec 4: sudo/execution allowlist enforcement.** `casa_bender.py`'s `_safety_check()` was a pure
  blocklist with **no allowlist check at all** for sudo-scoped commands — the only things stopping
  an out-of-scope `sudo` were Farnsworth's planning-prompt text (soft) and the OS-level sudoers.d
  grant itself (hard, but only blocks actual escalation, not the attempt). Now a config-declared
  allowlist (`config.yaml`'s `sudo_allowlist`, empty by default) is enforced in code, independent of
  whatever a plan's LLM-generated commands claim to need — anything other than
  `sudo systemctl start|stop|restart <unit>` matching a declared unit or glob grant is rejected
  outright, before ever reaching a shell. An independent Codex review found and this fixed **three**
  real bypasses in sequence: (1) the check only looked at segments starting with literal `sudo`, so
  a shell wrapper (`env sudo ...`, `sh -c '...'`) or a later line in a multi-line command skipped the
  check entirely; (2) a since-reverted attempt to tolerate an absolute-path `sudo` invocation used a
  regex permissive enough (`\S*/`) to let a command substitution disguised as a "path prefix" through
  while the shell still executed the embedded sudo call; (3) the unit-name capture itself (`\S+`)
  admitted a command substitution disguised as a unit name, which also happened to satisfy the
  `*.mount` glob's suffix match — fixed by constraining it to a strict systemd-unit-name character
  class. This host's real `config.yaml` now declares its actual existing grant so nothing that
  worked before stops working. Verified live: a real allowed action executes through Bender exactly
  as before; every bypass variant found, plus the exact historical near-miss command
  (`sudo mount -a`, once actually proposed by a real Farnsworth plan), is rejected with a clear
  `SafetyError` before `subprocess.run` is ever called.
- **Spec 5: setup wizard, install docs, sudoers.d generation.** `scripts/setup_wizard.py` is an
  interactive topology wizard built directly on `PlanetExpressConfig` (split out into a new
  `config_schema.py` so it can be imported before a config file exists) — stacks/forbidden
  stacks/paused containers/mounts/sudo scope, with Tab-completion on path prompts. It also
  generates and installs the matching `/etc/sudoers.d/planetexpress` grant from the same
  `sudo_allowlist` data, single source of truth with what `casa_bender.py` enforces in code.
  `deploy.sh` is generalized off this host (dynamic `INSTALL_DIR`/`RUN_USER`, no more hardcoded
  `casaroot`), drops the dead `CONTEXT_FILE` reference, gains real preflight checks (Docker daemon
  reachability, `docker compose` plugin, Python 3.11+), and now actually prompts for
  `LLM_PROVIDER`/API key/Telegram bot token+chat id (previously only `ANTHROPIC_API_KEY` was ever
  asked for, despite `TG_BOT_TOKEN`/`TG_CHAT_ID` being required for the bot to start at all).
  Systemd units become `$INSTALL_DIR`/`$RUN_USER`/`$RUN_GROUP`/`$CONFIG_FILE` templates rendered by
  a new `scripts/render_template.py`, rather than hardcoded to one host. New `INSTALL.md` walks a
  from-scratch install end to end. `config.py`'s `STATE_DIR`/`LOG_DIR` defaults drop their last
  hardcoded absolute path.

  This is the spec that most stress-tested the standing Codex-review gate: **9 review rounds, each
  finding real, previously-unfound issues**, not diminishing returns on a clean diff. Roughly in
  order of severity: (1) a sudoers wildcard bypass — a `*.mount`-style glob grant was written into
  sudoers as a literal wildcard, but sudoers matches `*` via `fnmatch()` against the *entire*
  remaining command-line string, crossing whitespace, so the rule also matched
  `systemctl stop ssh.service data.mount` — fixed by expanding globs to exact discovered unit names
  at generation time, never a raw wildcard; (2) the unit-name prompt in the sudo-allowlist flow had
  *zero* input validation, so a value like `"foo.service, /bin/bash"` (comma starts a second Cmnd in
  sudoers syntax) flowed straight into a NOPASSWD rule — fixed by validating against the same
  character class `casa_bender.py`'s own regex enforces; (3) running `deploy.sh` as root (or via
  `sudo bash deploy.sh`) would make the generated service run Bender as root, at which point bare
  commands already have full root access, completely bypassing Spec 4's entire sudo-allowlist model
  (which only ever inspects segments containing the literal word `sudo`) — now a hard preflight
  error; (4) a predictable-`/tmp`-path TOCTOU race on the generated sudoers/config candidate files —
  fixed with `tempfile.mkstemp`; (5) redeploying unconditionally overwrote `casa-stacks.service`,
  silently destroying a custom mount-readiness gate (`Requires=`/`After=`) an operator had added —
  now asks before overwriting; (6) `sed`-based template rendering corrupted values containing
  `&`/`\`/the delimiter, and separately could silently produce a broken (unquoted) unit file on a
  path containing a space — replaced with `scripts/render_template.py` (`string.Template`, no
  metacharacter risk), which also validates against space/quote/backslash/dollar/backtick/`%`
  up front; (7) a systemd unit name containing `:` (valid syntax, e.g. template/instance units) broke
  the generated sudoers file, since sudoers treats an unescaped `:` as a delimiter — fixed with a
  `_sudoers_escape()` helper, verified with a real `visudo -c` round-trip in the test suite; (8) two
  separate `~` (tilde) expansion bugs — bash never expands a literal `~` typed into a variable read
  at runtime, and `os.listdir()` never expands it either, so a config path or mount path typed with
  a leading `~` was silently stored/used wrong; (9) `deploy.sh` skipped the wizard *entirely* when
  `config.yaml` already existed (e.g. an upgrade), which also skipped the only code path that
  reconciles `/etc/sudoers.d/planetexpress` with `sudo_allowlist` — split into a
  `reconcile_sudoers()` that now always runs regardless of whether the config was just collected or
  reused. Also fixed along the way: a missing `network-online.target` dependency on
  `casa-stacks.service.template` (a real regression from generalizing away the reference
  deployment's host-specific mount-readiness unit, which had provided that transitively), a
  `getpass.getuser()`/`whoami` mismatch that could generate a sudoers grant for the wrong account, an
  unvalidated `LLM_PROVIDER` value that would pass install but fail every LLM call at runtime, an
  unresolved `visudo` `PATH` lookup, credentials echoed to the terminal during setup, and an empty
  actions list silently accepted mid-wizard. Two real usability bugs (not security issues) were also
  found via this session's own live dogfooding on a real terminal, before Codex was ever involved: an
  unregistered Tab key silently leaking a literal tab character into a path prompt, and typing
  "none" instead of pressing Enter producing garbage config entries — both fixed with readline path
  completion and blank-sentinel handling. **How to apply:** for an installer/wizard spec
  specifically — which touches far more real-world variation (paths, usernames, PATH environments,
  re-run/upgrade states) than a single pipeline's own code — budget for several review rounds as the
  default expectation, not the exception; this spec's fixes came in nine passes, each surfacing a
  genuinely distinct issue, not the same one restated.

---
