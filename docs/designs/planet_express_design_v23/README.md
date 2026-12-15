# Planet Express — Design (v2.3)

Everything the dashboard's visual layer needs, in one place. Built against `sovereignalmida/planet-express`.

Start here, then read `system/README.md`.

## Status: what is built, what is not
- **Shipped:** V1, V2.1, V2.2 (`v2.2.0`), V2.3 app icons (`v2.3.0`), V2.4 stack control (`v2.4.0`, `handoffs/V2.4-STACK-CONTROL.md`), V2.5 other hosts (`v2.5.0`/`v2.5.1`), and the cockpit re-skin, services stack cards and backups-tab fixes (`V3-COCKPIT-RESKIN.md`, `SERVICES-STACK-CARDS.md`, `BACKUPS-TAB-FIXES.md`).
- **V3.1 Hosts in the dashboard shell** (`handoffs/V3.1-HOSTS.md`) is built and live on the `v3-production` branch. It supersedes `V2.5-OTHER-HOSTS.md`, which is kept for provenance.
- **Crew avatars** (`assets/characters/futurama/avatar/`) are built: every portrait in the app uses them.
- **Not built yet:** `V3.2-SETUP-WIZARD.md` (first-run browser setup; spec source `../installer-brief.md`).
- **Branches:** v3 work lives on `v3-next` and is promoted to `v3-production`; `main` is still the v2.x line.
- **The code is authoritative.** Three decisions in the V2.2/V2.3 handoffs were reverted for security and are now corrected in the handoffs themselves (PNG-only icons, slug-only `planetexpress.icon`, the four-part widget-key guard). Each cites the code that enforces it.
- **The seal.** The first 585 lines of `static/cockpit.css` are sealed (sha256 `33d9a1fd0e361e4a`; re-cut in 5.1 for the readable inks and the type scale, `docs/designs/v5.1-overview-bridge.md`). When a design copy and the repo disagree, the design copy is changed to match the repo, never the reverse.

## What's in the box

```
system/           the design system — this is what you implement against
  cockpit.css       ← the deliverable. Copy to static/cockpit.css
  README.md         install, the 11 rules, type scale, contrast
  COMPONENTS.md     Jinja markup recipes for the dashboard components
  ACTION-SCREENS.md the v4 action surfaces (login, container, approval, execution)
  DATA-CONTRACT.md  context keys the templates need, and what's missing today

handoffs/         point-in-time specs, newest first
  V3.2-SETUP-WIZARD.md   first-run browser setup wizard: ten stages, four stories (not built)
  V3.1-HOSTS.md          Hosts tab in the dashboard shell (built; supersedes V2.5-OTHER-HOSTS.md)
  V2.5-OTHER-HOSTS.md    read-only fleet view (shipped as v2.5.0; superseded by V3.1)
  V2.4-STACK-CONTROL.md  stack up/down from the dashboard (shipped as v2.4.0)
  V2.3-APP-ICONS.md      app icons (shipped as v2.3.0)
  V2.2-LAUNCH-LINKS-AND-WIDGETS.md  ↗ links from Traefik routes + server-side app widgets; retires homepage
  V2.1-ABOVE-THE-FOLD.md   layout pass on every tab — control-panel Overview, Crew tab, 2-col layouts
  SERVICES-STACK-CARDS.md  Overview services panel → stack cards (88 containers / 15 stacks)
  BACKUPS-TAB-FIXES.md   corrections to the v3 Backups tab — 7 faults, 3 Python diffs
  V3-COCKPIT-RESKIN.md   the original cockpit re-skin spec
  V1-ORIGINAL.md         first-pass dashboard spec, kept for provenance

assets/           logo, crew portraits, and the avatar/ set (256px head-and-shoulders). Copy to static/
reference/        live design references — open in a browser
```

## Install

```html
<head>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Chakra+Petch:wght@500;600;700&family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="{{ url_for('static', filename='cockpit.css') }}">
</head>
```

```
cp -r assets/* static/
cp system/cockpit.css static/
```

Load `cockpit.css` **instead of** the legacy `dashboard.css`, not alongside — the old `.cols-*` grid classes conflict.

## About `reference/`

These are design artefacts, not source. Open them in a browser to read exact spacing, colour and state treatment — they're the ground truth when the prose is ambiguous. **Don't lift their markup:** they're inline-styled for the design tool, and the whole point of `cockpit.css` is that templates carry no hex values. Each needs `support.js` and `static/` beside it, which is why they ship as a folder.

| File | What it shows |
| --- | --- |
| `Dashboard v2.2 - Launch Links and Widgets` | Stack drawer, link pills, container detail with live widget, widget states, mobile |
| `Dashboard v2.1 - Above the Fold` | **Start here.** All 8 tabs at 1440×900 with the fold marked. Click the tabs inside the frame |
| `Services Grid - Stack Cards` | The services panel as stack cards. **Interactive** — DEMO flips incident/all-green, NAMED/DOTS and ATTENTION are live |
| `Cockpit v4 - Action Screens` | Login, container detail, approval card, execution progress — 20 states + desktop split |
| `Dashboard v3 - Cockpit` | The four main tabs as shipped |
| `Backups Tab - Corrected` | The Backups tab as it should be, both data states, with the fault list |
| `Explorations - 4 directions` | The four original directions. Cockpit Console won. Kept for context on what was rejected |
| `Dashboard v1 - Original` | Pre-cockpit baseline |

## Suggested order of work

0. `handoffs/V2.1-ABOVE-THE-FOLD.md` — the current layout target for every tab. Supersedes tab layouts in older handoffs.
0b. `handoffs/V2.2-LAUNCH-LINKS-AND-WIDGETS.md` — builds on v2.1. Links + widgets, then remove the homepage container.
1. `system/DATA-CONTRACT.md` — the backend keys. Several screens can't be honest until these exist.
2. `handoffs/SERVICES-STACK-CARDS.md` — the Overview panel that doesn't survive 88 containers.
3. `handoffs/BACKUPS-TAB-FIXES.md` — the outstanding correction to shipped code.
4. `system/cockpit.css` + `COMPONENTS.md` — re-skin the existing tabs.
5. `system/ACTION-SCREENS.md` — build the four new surfaces.

## Two things that hold across all of it

**No shell command ever reaches the UI.** Fix steps render `description` only. The `assert "command" not in json.dumps(result)` guard test stays green.

**No hardcoded hex in templates.** Everything is a `var(--pe-*)`. If you're reaching for a literal, the token is missing — add it to `:root`.

## Deferred: optional token cleanup
`design-system/components/23-elevation.css` hardcodes a hex border and an rgba backdrop. Two tokens
would replace them: `--pe-warn-line-deep` and `--pe-scrim`. Deliberately not done: it changes
`static/cockpit.css` (outside the sealed first 585 lines, so allowed) and the design system with it,
and nothing needs it yet. Do it if a new screen reuses either value, then regenerate the split and run
`scripts/check_design_system.py`.
