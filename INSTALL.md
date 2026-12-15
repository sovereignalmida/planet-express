# Installing Planet Express

This walks through a fresh install on your own Docker Compose homelab. It assumes you're
comfortable with `sudo`, systemd, and editing a YAML file if something needs a tweak after
the wizard runs.

## Prerequisites

- Linux with systemd, Docker, and the `docker compose` plugin (`docker compose version`
  should work — the standalone `docker-compose` binary is not enough).
- Python 3.11+. Tested on Ubuntu 24.04 (Python 3.12, sudo) and Ubuntu 26.04 (Python 3.14, sudo-rs, the default
  there). PE's sudoers rules behave the same under sudo and sudo-rs.
- The `acl` package (`setfacl`): `deploy.sh` uses it to give the dashboard's separate
  `planetexpress-web` user read-only access to exactly the files it needs.
- One or more stacks under a single directory, each with its own `docker-compose.yml`
  (e.g. `~/stacks/media/docker-compose.yml`, `~/stacks/network/docker-compose.yml`, ...).
  Planet Express discovers stacks this way — it doesn't manage stacks that live elsewhere.
- An API key for an LLM provider: either an Anthropic key (`ANTHROPIC_API_KEY`) or an
  OpenAI key (`OPENAI_API_KEY`). Planet Express uses this for finding-analysis and
  plan-generation calls; costs are bounded by the pipeline's own schedule (a status pass
  every 6h by default, deeper diagnosis only on an already-failed remediation).
- A Telegram bot token and a chat id (see below) — Telegram is how you approve/deny
  everything Planet Express proposes, and the only control surface in v1.

### Getting a Telegram bot token and chat id

1. Message [@BotFather](https://t.me/BotFather) on Telegram, send `/newbot`, follow the
   prompts. You'll get back a token that looks like `123456789:AAF...`.
2. Send your new bot any message (e.g. "hi") so Telegram has a chat to report.
3. Visit `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser — the JSON
   response includes `"chat":{"id": ...}`. That number is your chat id.

(The browser wizard does this lookup for you with its *Find my chat* button. The scripted
`deploy.sh` path does not, so use the manual steps above there.)

## Install with the wizard (recommended)

```bash
git clone https://github.com/sovereignalmida/planet-express.git
cd planet-express
sudo ./setup.sh
```

Open the HTTPS link it prints in a browser on your LAN (one-time link, 15 minutes; the certificate is
self-signed, so accept the warning once, and compare the fingerprint the terminal printed if you want to
be careful). The wizard works the same on Ubuntu (systemd) and on MOS. On MOS, clone onto a pool (for
example `/mnt/data/pe/planet-express`), because MOS keeps `/` in RAM.

What it does for you, in order: **scan** (it tells you what is missing and how to fix it; it does not
install Docker or create storage pools), **where it lives**, **what it may do**, **Telegram** (paste the
bot token, send your bot any message, press *Find my chat*, then *Send test message*), an **operator
account** for the dashboard (scan the QR code with an authenticator app and type a code to prove it works;
there are no recovery codes, another operator can re-enrol you), an optional **LLM key** (checked against
the provider), and a **review** of the exact plan. Approving it installs; every step is read back from the
host to confirm, and it stops at the first thing that is not right.

- **Undo** puts back what the install changed. It only touches what it can prove it made, and refuses
  the moment anything has changed since (a file you edited, a directory that now has your files in it).
  Accounts and the pre-install snapshot are left in place and named.
- **Repair** re-checks an existing install against the host and lists only what would change.
- **Uninstall** removes the services, units, MOS boot hooks and sudo grant after taking a snapshot, and
  keeps your configuration, secrets, state, data and the checkout. It can be undone too.
- **Preview.** `sudo ./setup.sh` is the real thing. To only look at the screens, run
  `python -m planet_express.setup serve --preview` as a normal user from a checkout that has
  `requirements-bootstrap.txt` installed. It shows everything and installs nothing.

The wizard needs internet access once, to build its own small virtualenv from hash-pinned packages.

## Install with the scripted path

The older installer, still supported:

```bash
git clone https://github.com/sovereignalmida/planet-express.git
cd planet-express
bash deploy.sh
```

`deploy.sh` walks through, in order:

1. **Preflight** — checks `docker`, `docker compose`, and `python3` are present.
2. **Runtime directories** — creates `state/` and `logs/` under the repo (already
   gitignored).
3. **Python virtualenv** — creates `venv/` and installs exactly the dependency versions `requirements.lock` names,
   hash-checked, then the checkout itself, editable (`scripts/install_deps.sh venv/bin/python`; since 4.14). That gives the venv the commands the units run: `pe-farnsworth` (Core), `pe-boot` (stacks at
   boot), and `pe-leela`, `pe-bender`, `pe-stackctl`, `pe-zoidberg`, `pe-hermes` for use by hand. `python -m
   planet_express <name>` runs the same commands. Editable is the only supported install: the code reads `templates/`,
   `static/` and `scripts/` from the checkout.
4. **Configuration wizard** — runs `scripts/setup_wizard.py`, split into two parts:
   - **Basics** (always asked): your stacks directory (auto-discovers stacks under it) and
     any stacks to leave alone entirely. This alone is enough for a working install.
   - **Advanced** (one yes/no gate, defaults to skip): any containers intentionally stopped
     right now, any mounts to track, whether Bender (the executor) should be allowed to
     restart specific systemd/mount units as part of an approved remediation, and the
     LAN-only domain the `/install` command uses for its auto-router feature. Skipping this
     is safe — every advanced field defaults to off/empty. Note that re-running the wizard
     later will **not** revisit these answers (it reuses an existing `config.yaml`
     unchanged) — to add any of this after the fact, hand-edit `config.yaml` directly (see
     `config.example.yaml`).

   Writes `config.yaml` (default `/etc/planetexpress/config.yaml`). If you opted into any
   sudo-scoped actions, it also generates and (with your confirmation) installs the matching
   `/etc/sudoers.d/planetexpress` grant — generated from the same data you just declared, so
   the OS-level permission and the code-level allowlist Bender enforces can never drift apart.
5. **Secrets setup** — prompts for your LLM provider choice + API key, and your Telegram
   bot token/chat id, writing them to `/etc/planetexpress.env` (mode 600, outside the repo).
6. **Systemd units** — renders `systemd/casa-planetexpress.service.template` (the always-on
   agent) and `systemd/casa-stacks.service.template` (boot-time `docker compose up -d` for
   every discovered stack) with your install path/user/config location, installs them under
   `/etc/systemd/system/`. Also prompts for a dashboard port and, if you opt in, renders
   `systemd/casa-dashboard.service.template` (the read-only web dashboard, `planet_express/web/scruffy.py`)
   the same way.
7. **Smoke test** — runs Leela (the monitor) once in status mode against your new config, so
   you see real container counts before anything is enabled.
8. **Enable and start** — optionally enables and starts `casa-planetexpress.service` right
   away.

No step requires editing a file by hand for a standard install — if you need something the
wizard doesn't ask about (e.g. `exclude_services`, to keep specific stack services out of
canary auto-updates), edit `config.yaml` directly; see `config.example.yaml` for the shape.

## What the sudo grant is for

By default Bender (the executor) can run `docker compose`/`docker` commands but nothing
privileged at all — `sudo_allowlist` in `config.yaml` is empty until you declare something.
If you opt in during the wizard, it's scoped to exactly `sudo systemctl <start|stop|restart>
<unit>` for the specific unit names/glob patterns you declared — nothing else. This is
enforced twice: once in code (Bender's `_check_sudo_allowlist()`, in `planet_express/agents/bender.py`, independent of whatever a
generated remediation plan claims it needs) and once by the OS-level `NOPASSWD` sudoers.d
grant itself. Skipping this step is safe — Planet Express still monitors, diagnoses, and
proposes remediations, it just can't execute anything that needs `sudo`.

## Verifying it's running

```bash
journalctl -u casa-planetexpress -f
```

You should see a startup banner, the scheduler intervals it registered, and (once its first
scheduled pass runs) a monitor → findings → idle cycle with no tracebacks. In Telegram, try:

- `/status` — quick health check
- `/check` — run a full scan + plan immediately (don't wait for the schedule)

If a `/check` produces a finding, you'll get an approve/cancel prompt — nothing executes
without you tapping approve.

## Homepage widget

If you use [gethomepage.dev](https://gethomepage.dev), the dashboard also exposes a
`customapi`-compatible JSON endpoint at `/api/widget`. Add an entry like this to your
`services.yaml`:

```yaml
- Planet Express:
    icon: mdi-rocket-launch
    href: http://<dashboard-host>:8420/
    description: Sysadmin agent status
    widget:
      type: customapi
      url: http://<dashboard-host>:8420/api/widget
      mappings:
        - field: status
          label: Status
        - field: open_findings
          label: Findings
          format: number
        - field: last_scan
          label: Last Scan
          format: relativeDate
```

## Container widget keys

A container's detail view can show live stats from the app's own API (Sonarr's and
Radarr's queues, Prowlarr's failing indexers, Immich's library size, AdGuard's query counts). The dashboard fetches them server-side; the keys stay on the host
and never reach the page. Put each key in `/etc/planetexpress-dashboard.env` (root-owned,
read by `casa-dashboard.service`), then `sudo systemctl restart casa-dashboard`:

```sh
SONARR_API_KEY=...                  # Sonarr → Settings → General → API Key
RADARR_API_KEY=...                  # Radarr → Settings → General → API Key
PROWLARR_API_KEY=...                # Prowlarr → Settings → General → API Key
IMMICH_API_KEY=...                  # Immich, signed in as an admin → Account Settings → API Keys,
                                    # with the server.statistics permission (or "all")
ADGUARD_USERNAME=...                # the same pair the Network tab already uses
ADGUARD_PASSWORD=...
```

Radarr's widget needs Radarr 5.6 or later. A widget reads only `<WIDGET>_API_KEY`, `_TOKEN`, `_USERNAME` or `_PASSWORD`, named after
itself. A key is sent only to a container whose image was pulled, as that app, from a
registry the widget names (Docker Hub, `lscr.io`, `ghcr.io`), over a docker bridge network,
and never across a shared network namespace. Treat that as hardening, not a guarantee: a
compose file you approve decides what a container runs, so only approve compose files you
would trust with the key.

## Other hosts over SSH

Planet Express reads your other Docker hosts over SSH (docs/designs/multi-host.md). Core, as the
user it runs as, connects to an alias in its own `~/.ssh/config` and sends only three fixed,
read-only commands: `docker info`, a `docker inspect` of every container (never their
environment variables) and a short metrics script (load, memory, CPU, disk, temperature). It
never changes another host. Problems there are reported in the scan's Telegram message ("Other
hosts"), recorded as incidents and listed in NEEDS YOU and on the host's row on Overview; they are never planned, because PE
acts on this host only.

For each host, as the user Core runs as (for example `casaroot`):

1. Give it a key and an alias in `~/.ssh/config`:

   ```
   Host casalab
       HostName 192.0.2.80
       User casaroot
       IdentityFile ~/.ssh/casalab_deploy_key
       IdentitiesOnly yes
   ```

2. Put the key's public half in that user's `authorized_keys` on the host. The user must be
   able to run `docker` there (in the `docker` group, or root on Unraid).
3. Connect once by hand so the host key is pinned in `known_hosts`: PE connects with
   `StrictHostKeyChecking=yes` and stops collecting from a host whose key changes.
4. Check: `ssh casalab docker info --format '{{.ID}}'` prints an ID that is not this host's.

Then declare the hosts in `config.yaml`:

```yaml
multi_host:
  hosts:
    - name: CASALAB
      ssh: casalab
      link: https://casalab.casalan.com   # optional: that host's own UI
    - name: SOLAR ASSISTANT               # SSH and no Docker: metrics only
      ssh: solar
      docker: false
      link: http://192.0.2.154
```

A host with SSH and no Docker (an appliance) takes `docker: false`: Core reads its metrics only, and a
failed read is that host not reading. Say it in config: PE never guesses it from a failed `docker
info`, because a Docker host whose Docker stopped must read as failing, not as "no containers". A
host with no `ssh` at all is shown with its link only.

### Routes for the other hosts (optional, off by default)

Traefik's Docker provider sees this host's containers only. With

```yaml
multi_host:
  ingress:
    enabled: true
    directory: /home/casaroot/apps/network/proxy/dynamic   # Traefik's File-provider directory, as seen from this host
    traefik_api: http://127.0.0.1:8079                     # Traefik's API on this host's loopback
```

PE turns the other hosts' `traefik.*` labels into routes in one generated file, `pe-remote.yml`, in that
directory (your own files there are never written). A route is written only if it cannot take traffic from
anything that already works: its rule names a `Host(...)` that nothing here already serves, every entry
point, middleware and certificate resolver it names exists here, and the port is published on the host.
Router names are prefixed `pe-<alias>-`. Each change is checked against Traefik's API and put back if
Traefik refuses it, and announced on Telegram. Each host's drawer on Overview shows its routes and every labelled
router that was not routed, with why ("port 8080 is not published on the host", "already served on this
host: ...").

An alias that reaches this host's own Docker engine is refused ("THIS HOST"). An empty `hosts`
list turns the feature off. `system_id` and `local_system_id`, from the Beszel collector this
replaced, are still accepted and ignored.

## Mission control (v4, off by default)

Mission control lets a supervised agent session investigate (Observe, Propose) and, with your approval, repair
(Repair tier) inside a scope you approved, with Planet Express checking the result itself. Nothing in this section is
needed for the v3 behaviour: with `missions.enabled` false (the default) no v4 code runs, no thread starts, no account,
socket or sudoers rule exists, and every mission and memory call answers "disabled".

### Moving an existing uid range

Releases before this one defaulted to 61000-61999, which overlaps systemd's DynamicUser range (61184-65519): a session uid
could collide with another service's. A config with `missions.enabled: true` whose range overlaps it is now **refused at load**; it is never rewritten for you,
and a config with missions off still loads. An account or group already using the range is a failed launcher preflight check
(not a load error), as is any session that still holds a uid outside the configured range. A config that spelled out
61000-61999 fails with a message naming the fix. A config that relied on the old default now resolves to 200000-200063, which no longer matches the `launch.conf` setup
wrote: the launcher preflight sees the mismatch and missions refuse to start (fail closed). To move: stop any live mission
(or let it finish), set the new `session_uid_min`/`session_uid_max`, re-run the setup launcher steps (`session-uid-range`,
then `launcher-helper` and `session-access`) so the helper and Core agree, and confirm the preflight passes. Do not change the range while a
session holds a uid in the old one.

### Enabling it

1. **Setup answers.** In the wizard (or an answer file) say yes to mission control. The answers are
   `missions.enabled`, `session_uid_min`/`session_uid_max` (default 200000-200063: one uid and a private group per session,
   never a shared worker account; the range must not contain Core's uid, an account that is not PE's own, or systemd's
   DynamicUser range 61184-65519), `session_groups` (default `docker`, `pe-session`, `adm`, `systemd-journal`), `sock_root`
   (`/run/planetexpress-sessions`), `cgroup_root` and `workspace_root`. The plan lists every step below and its risk; each
   is reversible.
2. **Launcher steps** (root, in this order, journalled so undo and repair work): `session-uid-range`, `launcher-helper`
   (`/usr/libexec/planetexpress/pe-launch`, the only code that starts a session), `launcher-sudoers`
   (`/etc/sudoers.d/planetexpress-launch`, systemd hosts only; MOS has no sudo), `session-access` (systemd hosts only,
   below), `cgroup-tree` (a `Delegate=yes` drop-in
   for `casa-planetexpress.service`, or on MOS `launcher-boot.sh`), `workspace-root`, `socket-root` and
   `socket-root-boot` (systemd hosts only: `/etc/tmpfiles.d/planetexpress-sessions.conf`, which makes `sock_root` again at
   every boot, because `/run` is emptied on reboot and Core runs unprivileged; on MOS `launcher-boot.sh` makes it). They can be run by
   hand: `python3 -m planet_express.missions.launcher.setup_steps probe|repair|undo --core-user USER --workspace-root DIR`.
   An install from before trust mode may also have `sudoers-readable` (a read-only ACL for Core on the sudoers files, for the
   Repair gate that trust mode removed). New plans no longer make it; `undo` and uninstall still take it away.

   **Upgrading from 4.2.0 or earlier:** those releases made `sock_root` once and nothing made it again, so after a reboot
   the preflight failed with `Core can make and bind a per-session socket: /run/planetexpress-sessions: No such file or
   directory` and the host was proposal-only. Run the launcher setup again as root (the wizard, or `setup_steps repair`):
   it adds `socket-root-boot` and remakes the directory. Then restart `casa-planetexpress`.

   **Session access (trust mode).** Every session has real access, as you have at a terminal: the real Docker socket, the
   host's logs and passwordless sudo. sudo refuses a uid with no account, so `session-access` creates a system group
   `pe-session` (its gid outside the session range) and, for every uid N in the range, a system account `pe-s<N>` with a
   private group `pe-s<N>` (gid N, no members), home `/nonexistent`, shell `/usr/sbin/nologin`, a member of `pe-session`.
   It writes `/etc/sudoers.d/planetexpress-sessions` (root, 0440), checked with `visudo -c` before it is moved into place,
   containing exactly `%pe-session ALL=(ALL:ALL) NOPASSWD: ALL`. The launcher gives every session the groups in
   `launch.conf` (`missions.session_groups`) whatever its tier, and no longer sets `no_new_privs` (it would disable sudo).
   It refuses a group whose gid is 0, Core's own, or inside the session range, and a uid whose account is anything but
   PE's own `pe-s<N>`. The launcher preflight fails, naming this step, until every uid in the range has its account.
3. **Config.** Put the same values in `config.yaml` under `missions:` and set `enabled: true`, then restart
   `casa-planetexpress` (Core reads the flag once, at startup; the `Delegate=yes` drop-in also takes effect only at a
   restart). The agent is whatever command you configure under `missions.runtime.argv` (an absolute argv; there is no
   bundled agent or required vendor). Other keys, all optional: `budgets`, `checkpoint` (`root`, retention), `verify`
   (`exec_allowlist`: the binaries a verification `exec_probe` may run, empty by default), `windows`, `tool_sites` and
   `tool_secret_env` (brokered tools) and `hooks`. `config.example.yaml` shows the shape. Trust mode removed the protected
   set, the Docker proxy, scoped worker sudo and the backup floor: `checkpoint.backup_sources`, `protected`,
   `protected_overrides`, `protected_absent`, `live_trees`, `cross_host`, `package_paths`, `docker_socket`,
   `docker_label_allow`, `docker_proxy_ports`, `worker_sudo_rules`, `worker_sudo_all_sessions` and the `tripwire_*` keys are
   accepted in an existing file and ignored.
4. **Check it.** Before the first Repair mission run the launcher preflight (Core runs it before it starts a session and a failure keeps the
   mission waiting) and `scripts/mission_containment_rehearsal.py` as the Core user; both fail closed. A host that fails them stays
   proposal-only: it never falls back to an unmanaged session. Rehearsals for a fresh host are in
   `docs/handoff/v4/rehearsals.md`.

**MOS.** Root is RAM, so PE lives under `PE_HOME` on the data pool and Core runs as root with the `direct` launcher
strategy. `launch.conf`, the helper copy and `launcher-boot.sh` are under `PE_HOME`, and the helper refuses to trust a
file whose parent directories are not root-owned and not group/world writable. **Required:** `chown root:root /mnt/data
&& chmod 755 /mnt/data` (the plan and the preflight print this exact fix when it is needed). The boot hook
(`/boot/optional/scripts/post-start.sh`, merged between markers, never replaced) runs `launcher-boot.sh` before Core
starts: it recreates the sessions cgroup and puts the helper back at its real path from the persistent copy, only if
the copy's checksum is the one recorded at setup. If it fails, missions stay proposal-only and say so. Set
`missions.launch_conf` to the pool path.

### The model broker (an LLM agent without a key in the session)

A session holds no secret, so an agent that calls a hosted model needs a way to do it that does not put the API key in the
session. With `missions.model_broker.enabled`, Core holds the key (in its own environment, named by `key_env`) and each
session gets its own loopback listener, a random per-session access code and `ANTHROPIC_BASE_URL` pointing at it. The agent
talks to the listener as to the vendor's API (`ANTHROPIC_API_KEY` in the session is the access code, worth nothing anywhere
else). The broker checks the code, relays only `POST /v1/messages` and `/v1/messages/count_tokens`, only for the models you
list, swaps in the real key, streams the answer back and counts tokens from the vendor's own `usage` fields. Per session it
refuses past `max_requests` and `max_tokens` (with a 403, so the CLI does not retry), and it refuses at once when the session
is revoked or the mission is paused. It logs one `model.request` event per call (path, model, status, token counts, duration:
never a request or response body). The listener closes when the session ends.

What it does not do: protect the key from Core's own process (it is in Core's memory like every Core secret), cap spend in
money (only requests and tokens), or stop the agent sending the model whatever it can read (the egress policy still applies).
The broker only covers the vendor's `/v1/messages` API; an agent that needs another API is not served.

**Which credential.** The broker holds an **API key**: an Anthropic Console key, or a gateway key such as OpenRouter's. It must not
be a Claude subscription (Pro/Max) login. Anthropic's terms do not allow a developer to "collect, store, or intermediate Claude.ai
credentials or session tokens", and a broker that injects a subscription's OAuth token for a sandboxed CLI would be doing exactly
that; the documented subscription route (`claude setup-token`) puts the token in the agent's own environment, which v4's
no-secret-in-a-session rule forbids. Use an API key, ideally one with its own credit limit.

To run the **Claude Code CLI** as the agent, through **OpenRouter** (the key has its own limit; verified with the real `claude`
2.1.310 against a scripted stand-in for the upstream: a plain request, and a tool call that writes `result.json`; a real mission
with the real model is the next thing to try):

```yaml
missions:
  enabled: true
  model_broker:
    enabled: true
    upstream_host: openrouter.ai
    upstream_path_prefix: /api          # the Messages API is served at https://openrouter.ai/api/v1/messages
    auth_scheme: bearer                 # OpenRouter takes the key as a Bearer token
    key_env: OPENROUTER_API_KEY         # set it in /etc/planetexpress.env; Core reads it, no session does
    models: ["~anthropic/claude-sonnet-latest", "~anthropic/claude-haiku-latest"]
    session_env:                        # what the CLI should call its models, so it asks for ids the gateway knows
      ANTHROPIC_DEFAULT_SONNET_MODEL: "~anthropic/claude-sonnet-latest"
      ANTHROPIC_DEFAULT_HAIKU_MODEL: "~anthropic/claude-haiku-latest"
      ANTHROPIC_SMALL_FAST_MODEL: "~anthropic/claude-haiku-latest"
  runtime:
    argv: ["/usr/bin/claude", "-p",
           "Read BRIEF.md in the current directory and carry out the mission it describes. Finish by writing result.json in the current directory in the format the brief specifies.",
           "--model", "~anthropic/claude-sonnet-latest", "--max-turns", "60",
           "--allowedTools", "Bash,Read,Grep,Glob,Write,Edit",
           "--disallowedTools", "WebFetch,WebSearch"]
  hooks:
    install_claude_code: true
    command: ["/usr/bin/python3"]       # the interpreter that runs the hook; Core copies the hook itself in at every launch
    root: /var/lib/planetexpress/mission-hooks
```

For the vendor's own API instead, use `upstream_host: api.anthropic.com`, no prefix, `auth_scheme: x-api-key` (the default) and
Anthropic model ids. `scripts/model_broker_smoke.py` runs the real CLI through a real broker to the real upstream with one short
request and prints whether it worked and whether the key reached the session's environment: run it before a first mission.
OpenRouter's own documentation says Claude Code "is only guaranteed to work with the Anthropic first-party provider": route to an
Anthropic model.

Things to get right: sessions run as their own uids, so the `claude` binary and the hook interpreter must be executable by them
(install the CLI with `sudo npm install -g @anthropic-ai/claude-code`). There is no hook script to install: Core copies
`planet_express/missions/hooks.py` into each session's hook directory as `pe_hook.py` at every launch, so it is always the version
Core runs (an older config's script path after the interpreter in `hooks.command` is ignored). `missions.workspace_root` must be outside any home directory
(`/var/lib/planetexpress/mission-workspaces`). `-p` mode denies any tool call that would need a prompt, so the tools it may use are
named in `--allowedTools`. Trust mode: a session has your access (the Docker socket, sudo, the logs); what answers for it is the
plan you confirm, the checkpoint, the full record, PE's own verification and rollback, with the PE hooks refusing the short
hard-block list (wiping disks, deleting Docker data, PE's own secrets and files). `WebFetch` is disallowed because its domain check
talks to the vendor directly, around the broker. Telemetry, updates and feedback traffic are switched off by the environment the
broker sets. Name every model the CLI may request in `models`; a request for any other is refused and logged.


**PE's own model calls through the broker (rc14.8).** Hermes (findings analysis), Farnsworth (planning), Amy (failure diagnosis)
and Fry (`/install`) call a model too. Whenever the broker runs (missions enabled, the broker on, its key set), they go through it
by themselves: the same key, the same usage record, so the credit and spend PE shows include them. There is nothing to switch on.
They use a channel of their own (a loopback listener whose access code exists only in Core's memory), on the broker's models: the
small tier is `ANTHROPIC_SMALL_FAST_MODEL` (or `ANTHROPIC_DEFAULT_HAIKU_MODEL`) from `session_env`, the large tier
`ANTHROPIC_DEFAULT_SONNET_MODEL` (or `ANTHROPIC_MODEL`); with neither named, a Haiku for small and a Sonnet or Opus for large.
Each call is logged as a `core.model.request` event naming who asked (`hermes`, `farnsworth`, `amy`, `fry`). That channel,
unlike a session, may use the vendor's web search and fetch (Amy's and Fry's research); if the gateway in front of the vendor
refuses them, the call is made once more without them, and the answer is marked unresearched (Fry's then proposes no install).
Its budget is `core_max_requests_per_day` and `core_max_tokens_per_day` (UTC). While the broker is not running, they call the
provider named by `LLM_PROVIDER` (`openai` or `anthropic`) directly, as before; once the broker carries them, that key can go.
### What v4 adds to the host

| Kind | What | Where | Removed by |
| --- | --- | --- | --- |
| Accounts | none shared; one system account `pe-s<N>` (private group `pe-s<N>`, no home, no login shell) per uid in `session_uid_min..max`, all in group `pe-session` (allocated per session, released when the session is provably empty) | `/etc/passwd`, `/etc/group` (systemd hosts; MOS has no sudo and needs none) | undo of `session-access`; uninstall leaves the accounts (no login, no sudo once the rule is gone) |
| Root helper | `pe-launch` and its trust file `launch.conf` | `/usr/libexec/planetexpress/pe-launch`, `/etc/planetexpress-launch/launch.conf` (MOS: under `PE_HOME`) | uninstall / undo (only if it is exactly what setup wrote) |
| Sudoers | `planetexpress-launch` (Core may run the helper), `planetexpress-sessions` (`%pe-session ALL=(ALL:ALL) NOPASSWD: ALL`) | `/etc/sudoers.d/` | uninstall / undo; the preflight fails closed on an unmanaged rule that reaches Core |
| Cgroup | delegated `sessions` subtree | systemd drop-in, or MOS `launcher-boot.sh` | uninstall / undo |
| Socket root at boot | `d <sock_root> 0711 <Core uid> <Core gid> -`, so `sock_root` exists again after every reboot | `/etc/tmpfiles.d/planetexpress-sessions.conf` (systemd), or MOS `launcher-boot.sh` | uninstall / undo (only if it is exactly what setup wrote) |
| Sockets | one directory per session with `worker.sock` (the worker's RPC; it can never reach approval or decision methods); sessions use the host's own Docker socket through the `docker` group | `missions.sock_root/<session id>/` (`sock_root` is owned by Core, mode 0711; each session directory is 0750 for that session's private group) | removed when the session ends |
| State | mission, memory, approval, lease and checkpoint tables (schema 6); checkpoint store; per-mission artifacts and workspaces | the state database, `missions.checkpoint.root`, `missions.workspace_root` | state snapshot restore; uninstall keeps data |
| Secrets | none in a session. Brokered tool keys live only in Core's environment, named by `tool_secret_env` (a secret ref to an environment variable NAME, never a value) | Core's environment / `/etc/planetexpress.env` | you |
| Grants | a hash-bound grant per mission (what it works on, budgets, brokered-tool credentials, verification plan); approvals bind to the grant's hash, so any change needs a new approval. An approval made before trust mode is refused, in words, and never runs. Standing grants were removed in 4.2: every run needs your approval | the state database | cancel / expiry |
| Boot | MOS `launcher-boot.sh` in the post-start hook; on systemd the unit drop-in only | see above | uninstall / undo |

### Upgrading to v4

Mission control changes the database schema (5 to 6). Take the snapshot first, exactly as for any upgrade (see
"Upgrading and rolling back" below), stop both units, `git checkout` the v4 tag, run `deploy.sh` (or the wizard in
"repair" mode), start the units. With `missions.enabled` false nothing else changes. Turn missions on only after the
steps above and a passing preflight.

**Take a second snapshot after the checkout.** The migration refuses to run without a snapshot marker younger than
120 minutes (`data/pe-snapshot.marker`), and only the v4 `scripts/state_snapshot.py` writes it: the snapshot you took
with the v3 script before the checkout does not. If you skip `deploy.sh` (it takes the snapshot itself), run
`venv/bin/python scripts/state_snapshot.py create --label pre-v4-marker` from the v4 checkout, with the units stopped,
before you start them. Otherwise core exits with `SnapshotRequiredError` and the database is left untouched. Keep the
first snapshot: it is the one a downgrade restores. If you only need to upgrade the code and nothing in `systemd/`,
`deploy.sh` or the init scripts changed, `git checkout`, `scripts/install_deps.sh venv/bin/python` (4.14 and later; before
4.14, `venv/bin/pip install -e .`), the second snapshot and a restart are enough.

### Downgrading from v4 to v3

A v3 build refuses a v4 database ("database schema is newer"), so the downgrade is a **snapshot restore**, not a
code-only checkout. Use the snapshot you took before upgrading: stop both units, run
`scripts/state_snapshot.py restore <snapshot> --yes` (before checking out the old tag, as described below), check out
the v3 tag, `pip install -r requirements.txt`, re-render the units with that tag's `deploy.sh` (units rendered by 4.9 or
later run `venv/bin/pe-farnsworth` and `planet_express.web.scruffy:create_app()`, which v3 does not have), start the units. Anything recorded after the snapshot (missions,
approvals, memory, events) is discarded. If you have missions on, first cancel or let finish any running mission, and run
the launcher `undo` (or the wizard's uninstall for mission control) so the helper, sudoers files and cgroup drop-in are
removed with a record; v3 ignores them but they are root-owned files you should not leave behind unmanaged.

### Uninstalling mission control

The wizard's uninstall (and `setup_steps undo`) removes, in reverse order, the tmpfiles.d entry, the sockets directory, workspace root,
cgroup drop-in or boot script, sudoers files, helper and `launch.conf`, taking a snapshot first and leaving your
configuration, secrets, state and data. A step removes a file only if it is exactly what setup wrote; anything you edited
is left and reported. Set `missions.enabled: false` (and restart) to turn the feature off without removing anything.

## What this does not cover

- **No authentication on the web dashboard.** It's read-only and meant for a LAN-trust
  environment, the same posture as most homelab dashboards (Homepage, etc.) — don't expose it
  to the open internet without putting your own reverse-proxy auth in front of it.
- **Single Telegram chat only.** `TG_CHAT_ID` is one recipient; there's no multi-user
  approval flow.
- **Docker Compose only.** No plain `docker run` fleets, no Portainer, no Kubernetes.
- **CI does not exercise real Docker/sudo behavior.** The automated test suite covers pure
  logic (safety-check allow/deny matching, config schema validation, state-schema
  round-trips) — the actual container/sudo behavior on your box is exactly what this install
  walkthrough and the smoke test above are for.

## Upgrading and rolling back

Run these commands as the unprivileged core user, from the repository, with `CASA_CONFIG`
and `CASA_DATA_DIR` set to the same paths used by the service if you changed their defaults
(`/etc/planetexpress/config.yaml` and the repository's `data/`). The snapshot tool does not
load or validate the config, so it also works with a config written by newer code.

`deploy.sh` automatically snapshots existing config and database state before the
configuration wizard runs, and aborts if the snapshot fails. Before a manual upgrade,
stop both units and take a snapshot before checking out the new tag:

```bash
sudo systemctl stop casa-dashboard casa-planetexpress
venv/bin/python scripts/state_snapshot.py create --label pre-upgrade
git checkout <tag>
bash deploy.sh
```

For a code-only upgrade (nothing in `systemd/`, `deploy.sh` or the init scripts changed),
`scripts/install_deps.sh venv/bin/python` after the checkout replaces `bash deploy.sh`. It installs exactly what that
release's `requirements.lock` names, hash-checked, and installs nothing when the lock did not change. Then
`venv/bin/python -m planet_express deps` should say `dependencies: match requirements.lock`; Core logs the same line at
start-up, as a warning when the venv does not match.

**Dependencies change only in a release (4.14).** `pyproject.toml` says what PE can work with; `requirements.lock` says what
it runs with, and every host, CI and the dev box install that lock. Upgrading a dependency means a new PE release
(`scripts/lock.sh --upgrade` or `--upgrade-package NAME`, the full suite, a CHANGELOG entry listing the changes). From 4.9 the units run the venv's `pe-*` commands
(`ExecStart=.../venv/bin/pe-farnsworth`). Units rendered before 4.9 run the old `casa_*.py` names, and **5.0 removed
those files**: such a unit fails the next time it starts (casa-stacks, which runs `casa_boot.py`, at the next boot). Before
moving to 5.0, run `venv/bin/python -m planet_express units` on the 5.0 checkout: it names any unit, drop-in or init script
that still runs a removed file and exits 1. Rerun `deploy.sh` and answer y when it asks to overwrite casa-stacks (it warns
if you keep a stale one), or edit the `ExecStart` line to the `pe-*` command (`systemctl edit` with an `ExecStart=` reset
works too) and `sudo systemctl daemon-reload`. Core runs the same check at start-up, logs an error and sends one Telegram alert.

**After an OS upgrade that changes Python** (Ubuntu 24.04 to 26.04 replaces 3.12 with 3.14), the venv still points at the
old interpreter and stops working. Rebuild it as the core user, with both units stopped, before the reboot if you can:

```bash
mv venv venv.old
python3 -m venv venv                      # needs the python3-venv package
scripts/install_deps.sh venv/bin/python   # before 4.14: venv/bin/pip install -e .
venv/bin/python scripts/web_access.py     # re-applies the dashboard's read access (asks for sudo)
```

Then start both units and check the journal's first line: `Planet Express <version> starting (Python <x.y.z>, ...)`.

Always stop **both** units before checking out another tag: the dashboard renders templates
from disk, so changing the checkout while it runs can mix old code with new templates.
Snapshots live in `DATA_DIR/snapshots/`; creation prints the path. List them with
`venv/bin/python scripts/state_snapshot.py list`. The database copy includes committed WAL
writes, and the manifest records file checksums, schema version and Git revision.

To roll back, select the snapshot taken before that upgrade:

```bash
sudo systemctl stop casa-dashboard casa-planetexpress
venv/bin/python scripts/state_snapshot.py restore <snapshot> --yes
git checkout <old-tag>
scripts/install_deps.sh venv/bin/python   # a tag from 4.14 on: its own lock, hash-checked
sudo systemctl start casa-planetexpress casa-dashboard
```

A tag from 4.14 on carries its own `requirements.lock`, so the line above puts back exactly the versions it shipped
with. A tag before 4.14 has no lock: install the versions the host ran on then, which the snapshot recorded
(`venv/bin/pip install -r <snapshot>/venv-freeze.txt`, then `venv/bin/pip install -e .`; snapshots from before 4.14 have
no such file, and `venv/bin/pip install -r requirements.txt` installs that tag's floors instead). Units rendered by 4.9 or later keep
working on a 4.8.x checkout: the commands they run call functions 4.8.0 already has, and the editable install follows
whatever the checkout holds. Before 4.8, re-render the units with that tag's `deploy.sh`.

Restore **before** checking out the old tag: older tags do not contain
`scripts/state_snapshot.py`. The script uses only the Python standard library and nothing from
this repository, so a copy kept outside the clone works too. A restore verifies checksums,
refuses unless systemd positively reports `casa-planetexpress` as `inactive` or `failed`, and
takes a `pre-restore` snapshot to make the operation reversible. If the service state cannot be
read (no systemctl, no bus), it refuses unless you add `--no-service-check`; only do that with
the core certainly stopped. Each restored file is replaced atomically, keeping the live file's
owner and access ACL. A database the snapshot recorded as absent is removed; a config it recorded
as absent makes the restore refuse, since the config probably lived at another path.

On a default install the config lives in root-owned `/etc/planetexpress`, which the core user
cannot write. Restore detects that before changing anything and refuses with the exact command.
Run it in two steps:

```bash
venv/bin/python scripts/state_snapshot.py restore <snapshot> --yes --skip-config
sudo cp --no-preserve=all data/snapshots/<snapshot>/config.yaml /etc/planetexpress/config.yaml
```

`cp` onto the existing file rewrites it in place, so its owner, mode and the dashboard's read ACL
are kept. The first command prints the second with the real paths.

If core already tried to start on the newer state (it refuses: "database schema is newer" or
"Invalid config"), systemd's start limit (5 starts in 300s) may be exhausted and the next start
fails with "Start request repeated too quickly" even though the restore worked. Clear it first:

```bash
sudo systemctl reset-failed casa-planetexpress
sudo systemctl start casa-planetexpress casa-dashboard
```

Restoring discards approvals and events recorded after the snapshot. If the core refuses
to start with “database schema is newer”, the pre-upgrade state restoration step was
skipped: restore the matching snapshot or upgrade the code again.
