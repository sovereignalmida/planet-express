"""`python -m planet_express <name> [args...]`: run one of Planet Express's commands (docs/designs/v4.9-packaging.md).

The same eight commands the venv has as `pe-<name>` console scripts, for a venv whose bin/ is not on PATH or a checkout
before its install. Each runs that module's main() with the remaining arguments, exactly as its console script does."""

import importlib
import sys

from planet_express import __version__
from planet_express.checkout import require_checkout

# name -> "module:function". The same targets as pyproject.toml's [project.scripts] (`pe-<name>`); tests/test_packaging.py
# keeps the two equal.
COMMANDS = {
    "farnsworth": "planet_express.agents.farnsworth:main",
    "leela": "planet_express.agents.leela:main",
    "bender": "planet_express.agents.bender:main",
    "zoidberg": "planet_express.agents.zoidberg:main",
    "hermes": "planet_express.agents.hermes:main",
    "stackctl": "planet_express.agents.stackctl:main",
    "boot": "planet_express.agents.boot:main",
    "scruffy": "planet_express.web.scruffy:main",
}


def usage() -> str:
    lines = [f"planet-express {__version__}", "", "usage: python -m planet_express <command> [args...]", "",
             "commands (each is also a console script in the venv):"]
    lines += [f"  {name:<11} pe-{name}" for name in COMMANDS]
    lines += ["", "python -m planet_express <command> --help shows a command's own options.",
              "python -m planet_express deps says whether this venv matches requirements.lock.",
              "python -m planet_express units says whether a unit still runs a file 5.0 removed."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help"):
        print(usage())
        return 0
    if args[0] == "--version":
        print(f"planet-express {__version__}")
        return 0
    if args[0] == "units":
        # Not a console script: whether a unit or init script still runs a file 5.0 removed (5.0).
        if args[1:] in (["-h"], ["--help"]):
            print("usage: python -m planet_express units\n\nSays whether casa-planetexpress, casa-dashboard or "
                  "casa-stacks (or a MOS init script) still runs a file 5.0 removed; exits 1 when one does.")
            return 0
        if args[1:]:
            print("planet_express units: takes no arguments", file=sys.stderr)
            return 2
        from planet_express import units
        return units.main()
    if args[0] == "deps":
        # Not a console script: a check of this venv against the checkout's requirements.lock (4.14).
        if args[1:] in (["-h"], ["--help"]):
            print("usage: python -m planet_express deps\n\nSays whether this venv has exactly the versions "
                  "requirements.lock names; exits 1 when it does not.")
            return 0
        if args[1:]:
            print("planet_express deps: takes no arguments", file=sys.stderr)
            return 2
        from planet_express import deps
        return deps.main()
    name, rest = args[0], args[1:]
    if name not in COMMANDS:
        print(f"planet_express: unknown command {name!r}\n\n{usage()}", file=sys.stderr)
        return 2
    require_checkout()
    module_name, function = COMMANDS[name].split(":")
    # The command parses sys.argv itself (argparse, or sys.argv[1] for Hermes), so it sees its own arguments only. A
    # re-exec of Core replays sys.orig_argv, the interpreter's real command line, not this.
    sys.argv = [f"planet_express {name}", *rest]
    return getattr(importlib.import_module(module_name), function)()


if __name__ == "__main__":
    sys.exit(main())
