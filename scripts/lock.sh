#!/usr/bin/env bash
# Write requirements.lock and requirements-dev.lock, the hashed dependency locks (4.14,
# docs/designs/v4.14-locked-install.md). The only way to change either file.
#
#   scripts/lock.sh                         re-resolve after a pyproject.toml change; every pin that still fits stays
#   scripts/lock.sh --upgrade               the newest release of everything
#   scripts/lock.sh --upgrade-package NAME  one package (repeatable), e.g. a security fix
#   scripts/lock.sh --check                 exit 1 if the locks are not what this script would write now (no network
#                                           changes: pins are kept, only the inputs are re-read)
#
# requirements.lock is what a host installs: pyproject.toml's dependencies plus requirements-build.in.
# requirements-dev.lock adds the dev extra (ruff, pytest-xdist, the setup extra), constrained by requirements.lock, so
# every package the two share has the same pin and the tests run on exactly what a host runs.
# Needs uv. Prints the version changes (old -> new) for the CHANGELOG.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

command -v uv >/dev/null || { echo "lock.sh: uv is not installed (https://docs.astral.sh/uv/)" >&2; exit 2; }

check=0
extra=()
while (($#)); do
    case "$1" in
        --upgrade) extra+=(--upgrade); shift ;;
        --upgrade-package) [[ $# -ge 2 ]] || { echo "lock.sh: --upgrade-package needs a name" >&2; exit 2; }
                           extra+=(--upgrade-package "$2"); shift 2 ;;
        --check) check=1; shift ;;
        *) echo "lock.sh: unknown argument $1" >&2; exit 2 ;;
    esac
done
if ((check)) && ((${#extra[@]})); then
    echo "lock.sh: --check does not upgrade" >&2; exit 2
fi

common=(--universal --python-version 3.11 --generate-hashes --quiet --custom-compile-command "scripts/lock.sh")

pins() {  # name==version per line, lowercased, from a lock file (missing file: nothing)
    [[ -f "$1" ]] || return 0
    sed -nE 's/^([A-Za-z0-9._-]+)==([^ ;\\]+).*/\1==\2/p' "$1" | tr 'A-Z_' 'a-z-' | LC_ALL=C sort -u
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# The committed pins seed the resolve (uv keeps a pin from the output file it is writing when it still fits), but only as
# name==version: uv would also carry the old file's hashes over, so a hand-edited hash would survive and --check would
# pass it. Every hash is read from the index on every run.
for f in requirements.lock requirements-dev.lock; do
    if [[ -f "$f" ]]; then sed -nE 's/^([A-Za-z0-9._-]+==[^ ;\\]+).*/\1/p' "$f" > "$work/$f"; fi
done
before="$work/before.txt"
pins requirements-dev.lock > "$before"

# Both into a scratch directory first, starting from the committed pins; moved into place only when both resolved, so
# a failed run never leaves one lock changed and the other not.
uv pip compile pyproject.toml requirements-build.in "${common[@]}" "${extra[@]}" -o "$work/requirements.lock"
uv pip compile pyproject.toml requirements-build.in --extra dev -c "$work/requirements.lock" "${common[@]}" "${extra[@]}" \
    -o "$work/requirements-dev.lock"
# uv notes the constraint file by the path it was given: name it as committed, so the file does not change run to run.
sed -i "s|-c $work/requirements.lock|-c requirements.lock|" "$work/requirements-dev.lock"

if ((check)); then
    # The whole files, hashes and markers included: a hand-edited hash or marker fails as surely as a version.
    status=0
    for f in requirements.lock requirements-dev.lock; do
        if [[ ! -f "$f" ]]; then
            echo "lock.sh: $f is missing; run scripts/lock.sh" >&2
            status=1
        elif ! cmp -s "$f" "$work/$f"; then
            echo "lock.sh: $f is not what scripts/lock.sh writes; run scripts/lock.sh" >&2
            diff -u "$f" "$work/$f" | head -40 >&2 || true
            status=1
        fi
    done
    exit "$status"
fi
mv "$work/requirements.lock" requirements.lock
mv "$work/requirements-dev.lock" requirements-dev.lock

# What changed, in CHANGELOG form. Runtime packages first; dev-only ones are marked.
python3 - "$before" <<'PY'
import re, sys
def read(path):
    out = {}
    for line in open(path):
        name, _, version = line.strip().partition("==")
        if version:
            out[name] = version
    return out
def lock(path):
    out = {}
    for line in open(path):
        m = re.match(r"([A-Za-z0-9._-]+)==([^ ;\\]+)", line)
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out
old, new, runtime = read(sys.argv[1]), lock("requirements-dev.lock"), lock("requirements.lock")
changes = []
for name in sorted(set(old) | set(new)):
    a, b = old.get(name), new.get(name)
    if a == b:
        continue
    tag = "" if name in runtime else " (dev)"
    changes.append(f"- {name}: {a or 'new'} -> {b or 'removed'}{tag}")
print("\n".join(changes) if changes else "lock.sh: no version changes")
PY
