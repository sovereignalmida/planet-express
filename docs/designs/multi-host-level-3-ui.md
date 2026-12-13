# Multi-host level 3: other hosts in the existing UI

Status: built 2026-12-13 (see "As built" at the end). Follows 4.11.2. UI only: Core, the act channel, the routes and the RPC stay
as they are.

## 1. The problem

4.11.0 put the controls for other hosts in a block of its own on the Hosts tab. It is a second way to do what the
Overview's stack drawer already does, it looks nothing like the rest of the dashboard, and each new host makes the card
longer. Operator, live: "ideally ANY host we add should fold right into the existing UI, not have this weird one-off
control set."

Today the Overview already draws the other hosts' stacks (`multi_host.remote_stacks`, rc14.12), in a separate grid
headed ON OTHER HOSTS. Those tiles are read-only: no drawer, and every dot links to `/hosts`.

## 2. The design

**One stack grid.** The other hosts' tiles join the local tiles in one grid, sorted worst first by the same rule. The
ON OTHER HOSTS heading goes. A remote tile keeps its host line (`.pe-stack-host`, already drawn); a local tile has
none, because this host is the default. The summary line keeps "+ N stacks on other hosts".

**The same drawer.** A remote tile opens the same drawer from the same kind of `<template data-drawer-for>`, keyed
`<alias>/<project>` so that a project name used on two hosts cannot collide with a local one (a local key holds no
`/`). It has the same header, filters, rows and foot. The only difference is the host name in the title line
("paperless · CASA MAC MINI · 5 containers · 5/5 online").

**The same buttons, from the same file.** Every control carries `data-host` when it is on another host.
`static/stacks.js` builds the URL from it:

| Control | Local (unchanged) | With `data-host` |
|---|---|---|
| UP / DOWN | `/api/stacks/<stack>/<verb>` | `/api/hosts/<host>/stacks/<project>/<verb>` |
| row RESTART | `/api/containers/<stack>/<service>/restart` | `/api/hosts/<host>/containers/<name>/restart` |
| row RESTART, no Compose project | none | `/api/hosts/<host>/containers/<name>/restart-plain` |

The passphrase prompt, the confirm on DOWN and the foot message stay `stacks.js`'s own. `static/remote_controls.js` is
deleted.

**Parity, not more.** The drawer offers locally UP, DOWN and RESTART per row; a remote drawer offers the same. START and
STOP per container stay reachable from Telegram (`/up`, `/down @host`) and the incident card. Adding them to the drawer
would be a change to both drawers, a separate decision.

**What a remote drawer withholds, and says why** (as the local drawer does for the ingress stack):
- a stack with a network-guarded service (Unraid's secondary AdGuard): no UP or DOWN, and the note "guarded" with the
  title "PE does not change this stack";
- a container with no Compose project: no UP or DOWN on its tile (it is its own one-container card already), and its row
  RESTART is the plain restart;
- a Compose project whose name PE does not act on: no controls, and the note "name PE does not act on".

**Rows.** A remote row has the container's name, its status dot and, when release D routed it, a LAN ↗ or WEB ↗ from
`remote_routes.json`. Its name links to that host's card on the Hosts tab (`/hosts#host-<alias>`), as no remote container
detail page exists yet.

**The Hosts tab goes back to being the inventory.** The CONTROLS block is removed; the cards keep metrics, chips and
routes. The verdict and chip wording from 4.11.2 stays.

**Stale reads.** A host that is not reading now has no tiles (unchanged), so no button ever acts on a stale picture.

## 3. Data

`multi_host.remote_stacks` gains per member: `project`, `service`, `compose` (any project label), `guarded`
(`actions.is_network_guarded`), and `lan`/`web` from the routes file when release D is on. It gains per stack:
`key` (`<alias>/<project>`), `controls` (`compose` | `plain` | `none`) and `guarded`. The `none` case covers an unusable
project name. The tile's own fields are unchanged.

## 4. What does not change

Core, `ssh_act`, `remote.py`, the policy, the `/api/hosts/...` routes and `action.remote`: the drawer calls exactly the
routes the Hosts tab calls today, so the live acceptance of 4.11 still holds for them.

## 5. Tests

- `remote_stacks` fields: compose, plain, unusable-name and guarded members; the route links when release D is on.
- The Overview page: one grid; a remote tile has `data-drawer-open="<alias>/<project>"` and a matching template; a
  guarded stack's template has no `data-stack-act`; a plain container's row has `data-host` and the plain verb.
- `stacks.js` (the existing JS harness, `tests/test_console_js.py` style): with `data-host`, each control posts to the
  remote route; without it, to the local route, byte for byte as today.
- The Hosts page has no `data-remote-` controls; `static/remote_controls.js` is gone.

## 6. Effort and review

S to M: one template, one JS file, one data function, tests. It does not touch execution scope, so the second-review gate
is the ordinary one: Codex, if available, and `/code-review`.

## As built

- The host name sits on the tile's dots line (right-aligned), not on a line of its own, so a remote tile is as tall as
  its neighbours.
- A remote row's icon is the same monogram frame (`icon_monogram` of the service); app icons come from Core for this
  host's containers only, so remote rows have none yet.
- `stack_tiles` marks this host's stack dicts in place rather than copying them: the route attaches launch links to them
  after the context is built.
- The Hosts tab chip reads INVENTORY, and every card has an anchor `#host-<alias>` that a remote dot or row links to.
- Tests: `tests/js/stacks.test.js` (both addresses, encoding, the DOWN confirm), the rendered Overview with a remote
  compose, plain and guarded stack (`tests/test_scruffy_routes.py`), `remote_stacks`' new fields and route links
  (`tests/test_fleet_wide.py`), and the Hosts tab having no control set (`tests/test_multi_host_level3.py`).
- A remote row's LAN/WEB link is built from the route's hostnames and the scheme of its entry point, as this host's links
  are (`multi_host._launch_links`); `remote_ingress` now records `entry_points` on each route. The route's `url` is the
  backend address and is never a link (Codex). A route recorded before 4.12 has no entry points and gets no link until
  the next collector pass rewrites the record.
- Review: Claude `/code-review high` (6 findings, all fixed: the level and up rule shared with this host, a standalone
  container named like a project, no Compose restart without a service label, the attention count over every tile, the
  T34 rehearsal, dead CSS) and Codex (1 finding, fixed; re-review clean).
