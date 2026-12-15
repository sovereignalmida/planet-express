#!/usr/bin/env python3
"""Drift check: the design-system copy must agree with the repo, never the reverse.

static/cockpit.css is canonical. docs/designs/planet_express_design_v23/design-system/ is the
same CSS split by section for Claude Design. This fails if
  1. the sealed first SEAL_LINES lines of static/cockpit.css (or the design package's copy) change,
  2. a rule in static/cockpit.css is missing from the split, or
  3. the split carries anything the repo does not (beyond the structural wrappers the split adds),
  4. any font-size under 12px in static/*.css or in a template (5.1: no text under 12px), or
  5. a --pe-ink-* text token (except ghost, for no-data placeholders only) under 4.5:1 against
     --pe-bg, --pe-surface, --pe-panel or --pe-well.

When it fails, change the DESIGN copy to match the repo. Do not edit static/cockpit.css to make
this pass: that silently breaks the seal.
"""
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "docs/designs/planet_express_design_v23"
# Re-cut in 5.1 (docs/designs/v5.1-overview-bridge.md §2.7): label inks raised to 4.5:1, the type scale tokens added.
SEAL_LINES, SEAL_SHA = 585, "33d9a1fd0e361e4a"
MIN_FONT_PX = 12
MIN_CONTRAST = 4.5
SURFACES = ("--pe-bg", "--pe-surface", "--pe-panel", "--pe-well")
FONT_PX = re.compile(r"font(?:-size)?\s*:\s*(?:[^;\"'}]*?\s)?(\d+(?:\.\d+)?)px")
# Lines the split legitimately adds: :root wrappers around pulled-out tokens, the font import.
STRUCTURAL = re.compile(r"^(:root \{|\}|@import url\('https://fonts\.googleapis\.com/.*\);|--pe-[\w-]+: [^;]+;|@media .*\{ :root \{.*\} \})$")


def seal(path: Path) -> str:
    head = "".join(path.read_text().splitlines(keepends=True)[:SEAL_LINES])
    return hashlib.sha256(head.encode()).hexdigest()[:16]


def lines(css: str) -> Counter:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    return Counter(re.sub(r"\s+", " ", l).strip() for l in css.splitlines() if l.strip())


def _luminance(hex_colour: str) -> float:
    rgb = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def small_fonts() -> list[str]:
    """Every font-size under MIN_FONT_PX in the stylesheets and templates (inline styles), as 'path:line: size'."""
    out = []
    files = sorted((ROOT / "static").glob("*.css")) + sorted((ROOT / "templates").rglob("*.html"))
    for path in files:
        for n, line in enumerate(path.read_text().splitlines(), 1):
            for m in FONT_PX.finditer(line):
                if float(m.group(1)) < MIN_FONT_PX:
                    out.append(f"{path.relative_to(ROOT)}:{n}: font-size {m.group(1)}px is under {MIN_FONT_PX}px")
    return out


def weak_inks() -> list[str]:
    """Each --pe-ink-* token (ghost excepted) against each surface, from the first :root block of static/cockpit.css."""
    root = (ROOT / "static/cockpit.css").read_text().split(":root {", 1)[1].split("}", 1)[0]
    tokens = dict(re.findall(r"(--pe-[\w-]+):\s*(#[0-9a-fA-F]{6})\b", root))
    out = []
    for name, value in tokens.items():
        if not name.startswith("--pe-ink") or name == "--pe-ink-ghost":
            continue
        for surface in SURFACES:
            ratio = contrast(value, tokens[surface])
            if ratio < MIN_CONTRAST:
                out.append(f"{name} {value} on {surface} {tokens[surface]} is {ratio:.2f}:1, under {MIN_CONTRAST}:1")
    return out


def problems() -> list[str]:
    out = []
    for p in (ROOT / "static/cockpit.css", PKG / "system/cockpit.css"):
        if seal(p) != SEAL_SHA:
            out.append(f"seal broken: first {SEAL_LINES} lines of {p.relative_to(ROOT)} != {SEAL_SHA}")
    ds = PKG / "design-system"
    names = re.findall(r"@import url\('([^']+)'\)", (ds / "styles.css").read_text())
    split = lines("".join((ds / n).read_text() for n in names if not n.startswith("http")))
    repo = lines((ROOT / "static/cockpit.css").read_text())
    out += [f"in static/cockpit.css, missing from design-system: {l}" for l in (repo - split).elements()]
    out += [f"in design-system, not in static/cockpit.css: {l}"
            for l in (split - repo).elements() if not STRUCTURAL.match(l)]
    out += small_fonts()
    out += weak_inks()
    return out


if __name__ == "__main__":
    found = problems()
    print("\n".join(found) or "design-system matches static/cockpit.css; seal intact; no text under 12px; inks at 4.5:1")
    sys.exit(1 if found else 0)
