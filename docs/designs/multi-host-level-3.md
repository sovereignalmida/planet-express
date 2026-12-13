# Multi-host level 3: PE acts on other hosts (design, draft 1, 2026-12-13)

Status: release 3A built 2026-12-13, released as 4.11.0 (see "As built" at the end); 3B not started. The four decisions in §2 were taken on
2026-12-13. This touches execution scope (a new
transport that changes hosts, the step catalogue, policy, the mutation lock), so every release in it gets the second
review (CLAUDE.md).

Background: `docs/designs/multi-host.md` (levels 1 to 2b, built rc14.9 to rc14.12; its §7 was the starting position
for this doc). TODOS.md entry: "PE acts on other hosts".

## 1. The problem

PE sees every Docker host and changes only one. Problems on the other three Docker hosts reach the incident list, NEEDS
YOU and Telegram, and every card says "This is on another host. PE reads it but does not change it: fix it there"
(`application/command_service.py:581-584`). A stopped Sonarr on CASALAB means opening a terminal. The repair PE would do
locally (a typed restart, verified, recorded) is exactly the repair that is wanted there.

## 2. Decisions (operator, 2026-12-13)

1. **Authorisation is the same as local.** A remote step keeps its local risk tier. A change you start yourself (dashboard
   direct, Telegram direct) runs at once, as it does here; an incident proposal gets an approval card. Nothing remote runs
   automatically. This replaces §7's "every remote change R3".
2. **Updates are manual first.** Release 3B adds `update.canary` for remote services through an approval card. The weekly
   pass gets a per-host opt-in, off by default, to be turned on after live use.
3. **Typed steps only.** Console sessions stay on this host. Remote Repair missions are a later release with their own
   design (§11).
4. **Non-compose containers get a plain restart.** A new step, `container.restart` (`docker restart <id>`), for remote
   containers with no compose labels (homepage on Unraid, run from an Unraid template).

## 3. Current state (verified 2026-12-13, `v4-next` at `c80ad91`)

**The SSH channel is read-only by construction.**
- `integrations/ssh_hosts.py:77-87` `READ_COMMANDS` is a closed dict of three fixed remote strings (`info`, `containers`,
  `metrics`). `ssh_argv(alias, name)` (`:98-101`) looks one up by name and puts the alias after `--`.
- ssh options (`:32-33`): `BatchMode=yes`, `ConnectTimeout=5`, `StrictHostKeyChecking=yes`, `ServerAliveInterval=5`,
  `ServerAliveCountMax=2`, `-T`. No ControlMaster. 20 s timeout, 4 MiB output cap. Environment reduced to HOME, PATH and
  LANG (`:104-106`). User, address and key come from Core's `~/.ssh/config`.
- `tests/test_fleet_ssh.py:86-95` pins the three names and that no command contains `restart`, `stop`, `pull`, `compose`
  and so on ("an addition is a reviewed change").

**What PE knows about a remote container.** `application/fleet_collector.py` runs in Core (a `fleet-collector` thread,
`agents/farnsworth.py:3316-3325`) every 60 s and writes one file, `state/hosts.json`, keyed by alias. Per container:
`name, image, state, health, restarts, started, exit_code, labels, ports`. Labels keep the `com.docker.compose.*` prefix,
so the project, service, working directory and config files are already there. The engine ID is in each host record. No
image ID or digest is read.

Live, from `state/hosts.json` and the hosts themselves:

| Host (alias) | Docker / compose | Compose projects live in | Notes |
|---|---|---|---|
| CASA UNRAID (`unraid`, root) | 29.5.3 / v2.40.3 | `/boot/config/plugins/compose.manager/projects/<Name>/` | Project label is lowercase (`adguardsecondary`), directory is not (`AdGuardSecondary`). Runs the secondary AdGuard. `homepage` has no compose labels. |
| CASA MAC MINI (`casamacmini`, casamac) | 28.1.1 / v2.35.1 | `/opt/<project>/` | Runs Linux now (6.14), not macOS; `multi-host.md` §3 is out of date. |
| CASALAB (`casalab`, casaroot) | 29.9.3 / v5.7.1 | `/home/casaroot/stacks/<project>/` | Same layout as this host. |

**Remote incidents.** `remote_container` (resource `<alias>/<name>`) and `remote_host` (`core/incidents.py:90-119`),
kept apart from `container_health`. Only `container_health` is restart-eligible (`command_service.py:552`); `propose`
refuses other kinds (`:694-695`); the dashboard shows no PROPOSE button for them (`static/incidents.js:133`). Hermes and
the planner never see other hosts (`remote_health.py:3-5`, pinned by a test). Telegram's other-hosts block is headed
"PE reads these, it does not change them" (`farnsworth.py:1616-1626`).

**How PE changes this host** (the path level 3 extends):
- Step catalogue `execution/runbook.py:261-303`; bindings `:135-200` carry local compose paths and no host. Binding at
  proposal is `execution/binding.py`; the re-check before acting is `engine._bound_target` (`engine.py:272-297`), which
  refuses a changed compose hash, container name or container ID.
- Every Docker call is a local argv through `bender.run_argv` (`agents/bender.py:210-242`) or `svc._run_argv`. The
  compose prefix is `config.compose_argv()`.
- Policy `execution/policy.py:113-201`: origins, tiers, `automatic` only for `zoidberg`/`update.canary` and
  `system`/`prune.safe`, never for a network-guarded step. Network guard: `actions.is_network_guarded` (substring
  `traefik`/`adguard`), with `allow_guarded_update` only for `update.canary`.
- One host-wide mutation slot in `PipelineState` (`farnsworth.py:1006-1064`); `end_mutation` fires the quiet re-scan.
- Outcome is read from the host after each step; `effect ∈ {applied, not_applied, unknown}`. Crash and restart
  reconcile: `engine.settle_crashed_execution`, `startup_reconcile`, `_reconcile_canary` (`engine.py:813-889`).
- Records: `approvals`, `executions`, `execution_steps`, `attempts`, `rollback_candidates` (`core/store.py:144-255`).
  None has a host column; target keys (`stack/service`, `stack:X`) assume one host.
- Approval: the plan is stored with `plan_sha256`, re-verified at decide and at run (`command_service.py:723-822`).

`multi-host.md` drifted from the code in three places. This doc's first release fixes the text: the snapshot is one
`state/hosts.json`, not one file per host; the engine-ID locality check runs at collect time, not config apply; there is
no per-host boot settle (the remote rule uses a fixed 300 s grace instead).

## 4. What level 3 does

| Release | Steps on another host | Origins |
|---|---|---|
| 3A | `service.restart`, `service.start`, `service.stop`, `stack.up`, `stack.down`, `container.restart` (new), `check.container` | dashboard-direct, dashboard, telegram-direct, telegram, incident |
| 3B | `update.canary` | telegram (`/update`), dashboard; `zoidberg` only for opted-in hosts |
| Later | Repair missions on another host | own design (§11) |

Never remote: `compose.write`, `compose.restore`, `unit.action`, `prune.safe`, `stack.up_all`, `stack.down_all`,
`stack.down_ingress`, the reads that exec into a container (`read.qbittorrent_session_port`, `check.log_since_start`).
Never remote origins: `planner`, `chat`, `amy`, `install`, `mission`, `system`. The planner and Hermes still never see
other hosts.

## 5. A host in the plan

**`HostRef{alias, engine_id}`** is the identity a remote step is bound to. The alias says how to reach the host; the
engine ID says which machine answered. Both are recorded at proposal; the engine ID is re-read before every mutating step,
and a different one refuses the step ("that alias now reaches a different Docker engine").

**Params.** The remote-capable step types gain an optional `host` param (an alias, validated with
`config_schema._SSH_ALIAS_RE` and required to be a configured Docker host that is not this one). Absent means local, and
a local plan's canonical JSON, and so its `plan_sha256`, is byte-identical to today. A characterization test pins that
before anything else changes.

**Bindings.** `StepType` gains `remote_binding: type | None`. `None` means the step cannot run on another host and
validation refuses `host` for it. That one field is the list of what may go remote: the reviewed surface in the catalogue.

- `RemoteServiceBinding{host, project, service, config_files[], working_dir, compose_sha256, container, container_id}`.
- `RemoteStackBinding{host, project, config_files[], working_dir, compose_sha256, services[]}`.
- `RemoteContainerBinding{host, container, container_id}` (for `container.restart`: no compose).

`config_files` come from the container's `com.docker.compose.project.config_files` label, all of them, in order (an
override file is part of the project). Each must be absolute, contain no `..`, and live under `working_dir`.
`compose_sha256` is the sha256 of the files' own sha256s in order. The local rule that the compose file sits directly
under `STACKS_ROOT/<stack>` does not apply: remote layouts differ (Unraid's compose.manager), and PE writes no file on
another host. The project name comes from the label, never from the directory.

**Target keys** gain the host: `@<alias>/<project>/<service>`, `@<alias>/stack:<project>`, `@<alias>/container:<name>`.
T24 limits, the one-pending-card index and supersession then work per host with no other change.

**Binding at proposal** (`binding.RemoteBinder`). It starts from the `hosts.json` record (the container's labels) and
then reads the host live, through the act channel's read shapes (§6):
1. `docker info` engine ID equals the snapshot's.
2. `docker inspect` of the container: full ID, name, labels (the labels must still name the same project and service).
3. `sha256sum` of each config file.
4. `docker compose -p <project> -f … config --services` includes the service.
5. `docker compose -p <project> -f … ps -a -q <service>` is exactly one container, the one inspected.

**Re-check before acting** repeats 1 to 5 and refuses on any difference (engine ID, container recreated, compose
changed, service gone), like `_bound_target` locally.

**Network guard.** The same rule as here, on `project/service`: a guarded target (Unraid's `adguardhome-secondary`) is
refused for every step except `update.canary` through a card in 3B. `FORBIDDEN_STACKS` and `PAUSED_CONTAINERS` stay
local-only. A per-host list can come later if one is needed.

## 6. The act channel

The engine builds the same argv for a remote step as for a local one, with `-p <project>` and one `-f` per config file.
A per-step executor sends it:

- **Local:** `bender.run_argv`, unchanged.
- **Remote:** `integrations/ssh_act.py` `run(alias, argv, timeout)`. It matches the argv against a closed table of shapes,
  refuses anything else before SSH is touched, then runs
  `ssh <the same options as reads> -- <alias> <shlex.join(argv)>`. The remote shell gets one quoted command line; no
  part of it is built from free text.

Shapes. `P` is a project name (`[a-z0-9][a-z0-9_-]{0,63}`, compose's own rule); `S` is a service or container name
(the catalogue's name regex); `F` is an absolute path matching `^/[A-Za-z0-9._/@+-]+$` with no `..` component; `ID` is
64 hex. No element may start with `-` unless it is a literal in the table.

| Kind | Shape | Release |
|---|---|---|
| read | `docker info --format <fixed>` | 3A |
| read | `docker inspect --format <fixed> <ID or S>` | 3A |
| read | `sha256sum -- F…` | 3A |
| read | `docker compose -p P (-f F)+ config --services` | 3A |
| read | `docker compose -p P (-f F)+ ps -a -q [S]` | 3A |
| act | `docker compose -p P (-f F)+ restart S` / `start S` / `stop S` | 3A |
| act | `docker compose -p P (-f F)+ up -d` / `down` | 3A |
| act | `docker restart ID` | 3A |
| read | `docker compose -p P (-f F)+ images -q S`, `docker image inspect --format <fixed> <ref or ID>` | 3B |
| act | `docker compose -p P (-f F)+ pull S`, `docker tag ID <ref>`, `docker compose -p P (-f F)+ up -d --pull never S` | 3B |
| act | `docker tag ID pe-hold/<P>-<S>:<exec8>`, `docker image rm pe-hold/<P>-<S>:<exec8>` (hold tag only) | 3B |

`down` takes no flags: `-v`, `--rmi` and `--remove-orphans` cannot be expressed. The `<fixed>` formats are constants in
`ssh_act.py` and never include `.Config.Env`. Every remote command prepends the same `PATH` as the reads.

Timeouts: reads 20 s, restart/start/stop 120 s, up/down 300 s, pull 600 s. Output cap 4 MiB, as the reads.

`READ_COMMANDS` and its test stay as they are: the collector's channel remains read-only. The new table is a second,
separate surface with its own test (every shape listed, every refusal listed), and an addition to it is a reviewed change.

**What this grants, said plainly.** Nothing new: the key that reads these hosts already grants root-equivalent Docker
access on them (`multi-host.md` §3). Level 3 is PE choosing to use it, through a closed table, for operator-authorised
steps.

## 7. Policy and locking

**Policy.** `decide_runbook` gains one rule: a runbook with any remote step is never `automatic`, except a `zoidberg`
`update.canary` on a host with `updates: weekly` (3B). Remote origins outside the §4 list are refused. Tiers, direct
requests, elevation and limits are otherwise as local (decision 1).

**Lock per host.** `PipelineState` keeps its local slot and gains `try_begin_host_mutation(alias, owner)` /
`end_host_mutation(alias, owner)`: one slot per alias, under the same `threading.Lock`.
- A remote change does not block local scans or local changes, and a local change does not block a remote one.
- Both are refused during a maintenance window.
- Config apply (`require_idle`) also requires every host slot free, because it can change `multi_host`.
- A runbook's steps all name one host (validation refuses a mix), so a run takes exactly one slot. Cross-host runbooks are
  out of scope.
- `end_host_mutation` asks the collector for an immediate read of that host (`collector.poke(alias)`), instead of the
  local quiet re-scan.

**The collector during a change.** While a host slot is held, the host record carries `changing: [<container>…]` and
`remote_health` leaves those containers unjudged. A restart in progress does not open an incident about itself.

## 8. Outcome, verification and the host that vanishes

**Verification** reads the host over the act channel's read shapes, as locally:
- `service.restart` and `container.restart`: a later `StartedAt` than `pre_state`, running, not restarting.
- `start` / `stop`: the state.
- `stack.up`: every service's container running and stable 15 s with no new restarts. `stack.down`: none left.

**`pre_state` is the checkpoint.** Before the first mutating command PE records, in Core, the engine ID, container ID,
image ID, state and `StartedAt` of each target, and the compose hash. In 3A nothing is written on the remote host, and
the steps keep their local rollback kinds (start↔stop are conditional; the rest are `none`).

**Unknown.** An SSH failure after dispatch (exit 255, timeout, a dropped connection) leaves the step `unknown`. It never
counts as failed-and-not-applied. Telegram says "outcome unknown on CASALAB: PE checks again when it answers". The step
row is marked for reconcile.

**Reconcile on return.** On the first good collector read of that host, Core settles each unknown remote step from the
fresh facts against `pre_state`. A changed `StartedAt` (restart), or the expected state (start/stop/up/down), means
`applied`. Unchanged means `not_applied`. A missing container or a different engine ID leaves it `unknown`: it goes on
NEEDS YOU and is never guessed. `startup_reconcile` does the same for remote steps that were dispatched when Core
stopped.

## 9. Records and surfaces

**Records.** Additive migration: a nullable `host` column (alias) on `approvals`, `executions` and
`rollback_candidates`, for listing and display. The binding JSON stays the source of truth and is inside the plan hash.
Old rows read as local.

**Surfaces.**
- **Incidents:** a `remote_container` with compose labels gets PROPOSE RESTART (`service.restart`); one without them
  gets `container.restart`. The hint changes from "fix it there" to the local wording plus the host. `remote_host`
  incidents still offer nothing.
- **Hosts tab:** container rows get Restart, Start and Stop, and stack rows get Up and Down, as dashboard-direct
  requests (the elevation rules as local).
- **Cards and Telegram** always name the host first: "Restart · CASALAB · arr4k/sonarr4k". The other-hosts heading
  becomes "🌐 Other hosts".
- **Telegram commands:** `/restart`, `/up` and `/down` accept a leading `@<alias>`
  (`/restart @casalab arr4k sonarr4k`). Without it they stay local.
- **Console:** the INVENTORY.md header changes to say PE can restart these through the dashboard, and that a plan must
  still not name them (sessions stay local, decision 3).
- **Docstrings that say otherwise** are updated: `remote_health.py:3-5` and `core/hosts.py` `RemoteContainer`.

## 10. Release 3B: remote updates

- `update.canary` gets a `RemoteServiceBinding` and runs the local sequence over the 3B shapes. The sequence is:
  reference from `Config.Image`, which must equal the compose image and pass `is_canary_reference`; running and
  reference image IDs; pull; drift re-check; tag and `up -d --pull never`; a 90 s watch; on failure the automatic
  inverse.
- **Holding the old image.** Locally PE's own prune respects `rollback_candidates`. A remote host may clean dangling
  images itself, so before the pull PE tags the running image `pe-hold/<project>-<service>:<exec8>` on that host. The
  tag is removed when the window closes. The inverse checks the old image ID still exists before relying on it and
  fails loudly if it does not. `rollback_candidates.host` lets NEEDS YOU's held windows and `canary.settle` work per host.
- **Origins:** `/update @<alias> <project> <service>` and the dashboard, through a card at R2. The AdGuard preface
  applies to Unraid's secondary.
- **Weekly:** `multi_host.hosts[].updates: off | weekly`, default `off`. With `weekly`, that host's eligible services
  join the weekly pass after this host's, one host slot at a time. Discovery uses the compose labels, minus guarded
  names and `EXCLUDE_SERVICES`.

## 11. Later: Repair missions on another host

Not in level 3 (decision 3). What it needs, so 3A and 3B leave room:
- how a session reaches the host (an SSH alias in the session, or a Core-brokered tool);
- a remote checkpoint (the compose chain and container facts, taken over SSH and stored in Core);
- verification against the remote host;
- leases keyed by host;
- the hard-block list applied to remote commands.

3A's `HostRef`, host-keyed target keys and host slots are the parts that design reuses.

## 12. Tests

**Characterization first** (they must pass before and after):
- a local plan's JSON and `plan_sha256` are unchanged;
- the local engine's argv for every step type is unchanged;
- `READ_COMMANDS` is unchanged.

**3A:**
- **The act shapes:** a table of accepted argv and of refused ones:
  - `;`, `$(…)`, a backquote, a newline;
  - a relative or `..` path; a name starting with `-`;
  - `down -v`, `--rmi`; an exec; an unknown verb.
  The alias comes after `--`, and `shlex.join` round-trips. A refused shape never runs `ssh`.
- **Bind and re-check:** each drift refuses (engine ID, container ID, compose hash, a label naming another project, the
  service gone). A guarded target is refused. Every refused step or origin in §4 is refused, and so is a runbook that
  mixes hosts.
- **Policy:** a remote runbook is never automatic in 3A; the target keys carry the host; limits count per host.
- **Locks:** a host slot does not block local scans or changes; config apply waits for host slots; the maintenance window
  refuses both.
- **Outcome:** ssh 255 after dispatch gives `unknown`. Reconcile on return gives applied, not_applied or still unknown,
  as §8 says. `startup_reconcile` covers remote steps.
- **Collector:** containers in `changing` are not judged.
- **Surfaces:** a remote incident with labels offers `service.restart`, one without offers `container.restart`; cards
  name the host; `/restart @alias` parses.
- **Fake host:** a stub `ssh` on PATH that checks the `--` and hands the command to a fake `docker`/`sha256sum`, so the
  engine runs end to end without a network.

**3B:** the canary sequence over the stub, the hold tag set and removed, a missing old image failing loudly, the weekly
opt-in, and `canary.settle` per host.

**Live acceptance (3A, before tagging):**
1. From the Hosts tab, restart `CASA4K_SONARR` on CASALAB. It passes with a new start time and is recorded with the
   host.
2. Stop it from the Hosts tab. An incident opens on the next read. PROPOSE RESTART, approve the card, and it passes.
3. Restart `homepage` on Unraid (`container.restart`).
4. `stack.up` of `paperless` on the Mac mini after stopping one of its services.
5. Ask to restart Unraid's secondary AdGuard: refused by the network guard.
6. Break the connection during a restart on CASALAB, by blocking the dev box's route or stopping sshd on the VM. The
   step is `unknown`; when the host answers, it settles.

## 13. Effort and review

| Release | Content | Effort |
|---|---|---|
| 3A | `HostRef`, remote bindings and binder, `ssh_act` shapes, executor per step, policy rule, host slots, collector `changing` and poke, unknown and reconcile, migration, incidents, Hosts tab, cards, Telegram `@alias`, doc fixes | L |
| 3B | Remote canary, hold tags, per-host weekly opt-in, held windows per host | M |

Second review on each release: Codex plus `/code-review`. The parts that must be checked are:
- the `ssh_act` shape table and its matcher;
- `remote_binding` in the catalogue;
- the remote binder and its re-check;
- the policy rule;
- the host slots against the local slot and config apply;
- the reconcile rules.

## As built (3A, 2026-12-13)

**Where it lives.**
- `integrations/ssh_act.py`: the shape table (`classify`) and `run`.
- `execution/remote.py`: `RemoteDocker`, binding, re-check, executors, verification, reconcile.
- `execution/runbook.py`: `HostRef`, the remote params and bindings, `StepType.remote_params` / `remote_binding` /
  `remote_only`, `container.restart`, one host per runbook, host-prefixed target keys.
- `execution/policy.py`: `REMOTE_ORIGINS`, `_decide_remote`.
- `agents/farnsworth.py` `PipelineState`: host slots, plus the Telegram `@<host>` forms.
- `application/command_service.py`: `request_remote`, `propose_remote`, `build_remote_runbook`, lock routing by owner
  (`@<alias>:<owner>`), `remote_incident_step`, `remote_changing`.
- `application/fleet_collector.py`: `changing`, `poke`, `on_host_read`.
- Dashboard: `/api/hosts/<host>/containers/<c>/<restart|start|stop|restart-plain>`, `/api/hosts/<host>/stacks/<p>/<up|down>`,
  RPC `action.remote` (15 s budget), and CONTROLS on the Hosts tab (`static/remote_controls.js`).

**Different from the draft above:**
- **No `host` column (§9).** The host is in the step params and binding (inside the plan hash) and in the target key
  (`@<alias>/…`). A schema bump with its snapshot gate bought nothing 3A needs. Listing by host can add one later.
- **Unknown steps and NEEDS YOU (§8).** A step still unknown after its host answers is recorded as checked, its reason
  says "check it by hand", and it is announced once on Telegram. It is not counted on NEEDS YOU yet (TODOS).
- **Where `stack.up` gets its compose files (§5).** From a container's labels. When no container is left (after a
  `down`), from the binding of PE's last step on that project (`Store.last_remote_compose_files`), checked live: every
  file hashed and `config --services` answered. A project PE never saw running cannot be brought up. PE writes no compose
  file on another host.
- **Every compose command names its project directory** (`--project-directory`, the `working_dir` label), so `.env`
  and relative paths resolve as they did for the running containers. A container started with an explicit `--env-file`
  (the `environment_file` label) is refused at binding and at re-check.
- **This host is refused live.** Besides the collector's `this_host`, binding and every re-check compare the engine
  behind the alias with PE's own (`remote.local_engine_id`). They refuse when the two match, when PE's own is
  unreadable, or when the last read could not check locality.
- **A poke reads every host**, not just the one whose slot was released. It is the same pass, a minute early. After a
  pass that read a poked host well, the collector asks for a scan (`after_poke`), so a fixed remote incident closes then.
- **A remote incident's PROPOSE** checks the incident under this host's incident lock (`incident:<id>`), then releases
  it and binds over SSH outside the lock. The store re-checks that the incident is still current when the card is
  written. The RPC gives it the 15 s remote budget.
- **A compose container with a project name PE does not act on** gets no controls on the Hosts tab, and no plain
  restart.
- **Telegram `/restart @<host>` always gives a card** (origin `telegram`), as the local command does.
- **Dashboard requests for another host get 15 s, not the local 4 s.** Binding is about five fresh SSH connections
  (measured 0.2 to 0.5 s each from the server), plus compose's own time.

**Tests.** `tests/test_multi_host_level3.py` (about 100 tests) runs every step through the real act channel against a fake host
behind a fake `ssh`. It covers the shape table both ways, the catalogue, policy, binding drift, the engine, unknown and
reconcile, the slots, the collector and incidents. The local plan hash is pinned to the value computed at `d3bb26e`. The
route and RPC tests are in `tests/test_scruffy_routes.py` and `tests/test_local_rpc.py`.

**Review.** Codex was unavailable (usage limit), so the gate ran Claude's `/code-review high` only. All ten findings
were fixed: the Amy hook on remote failures, the incident lock held over SSH, the collector's results race, locality,
the project directory and env file, the incident staying open after a fix, stack up after a down, the button for an
unusable project name, the settled reason, and the hint ignoring forbidden risks.

**Live acceptance (§12), 2026-12-13, CASALAB and UNRAID.** Steps 1 to 5 passed on 4.11.x and 4.12.0: a drawer
restart (Sonarr), the card path (Radarr killed, incident card approved, the incident resolved by the post-poke scan),
a plain restart (Homepage), a stack up (Paperless with tika stopped) and a guarded AdGuard with no buttons. Step 6 (PE's
SSH to CASALAB dropped for 45 s once `docker compose restart` started) found a gap. The restart's answer got out, so
the act said yes, and then the first unanswered read ended verification as a failure on a healthy host. Fixed in 4.12.2.
Only a read with no answer (`RemoteUnreachable`, ssh exit 255, or `TargetTimeout`) is retried, until the verify
timeout. An error the host answers is still a verdict. `_watch`, `_stack_up` and `_stack_down` return None (effect
`unknown`, for the host's next good read to settle) when PE could not see enough of the window: no answer to the end,
an answer too late to fill the stability window, or a gap before the first good read with a restart count that moved
against the one recorded before the act (a container), or at all (a stack, whose pre-act counts are not recorded).
Codex was unavailable (usage limit); `/code-review high` found six, all fixed. Step 6 re-run on 4.12.2, both
directions dropped so the act itself was cut: the step went `unknown` ("restart on casalab failed (exit 255): no SSH
contact"), and 36 s after the drop lifted the host's next good read settled it as `applied` (it restarted). All six
steps have passed. 3B: `docs/designs/multi-host-level-3b.md`.
