"""The checkout this package runs from, without loading the config (docs/designs/v4.9-packaging.md).

The install is an editable install of a git checkout: templates, static files, unit templates and scripts are read from
the checkout (`config.REPO_ROOT`, the same directory as ROOT here). A copy of the package in site-packages (a plain
`pip install .`, or a built wheel) would put that root inside the venv, where none of those files are. The commands that
read them refuse to start there, with the fix, instead of serving 500s."""

import sys
from pathlib import Path

ROOT = Path(__file__).absolute().parent.parent          # the same directory as config.REPO_ROOT, computed the same way


def is_checkout(root: Path = ROOT) -> bool:
    return (root / "templates").is_dir() and (root / "planet_express").is_dir()


class NotACheckout(RuntimeError):
    """This package is not running from its checkout."""


def check_checkout(root: Path = ROOT) -> None:
    """Raise NotACheckout, with the fix, when this package is not running from its checkout. The dashboard uses this form:
    gunicorn halts on an exception from the app factory ("Worker failed to boot"), but re-raises a SystemExit from a worker
    and spawns the next one, forever."""
    if not is_checkout(root):
        raise NotACheckout(f"planet-express: {root} is not a Planet Express checkout (no templates/ next to planet_express/). "
                           "Install the checkout itself, editable: venv/bin/pip install -e <checkout>")


def require_checkout(root: Path = ROOT) -> None:
    """Exit with the fix when this package is not running from its checkout (the commands)."""
    try:
        check_checkout(root)
    except NotACheckout as exc:
        sys.exit(str(exc))
