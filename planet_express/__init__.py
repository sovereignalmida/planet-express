"""Planet Express. Every module lives in this package since 4.8; the top-level casa_*.py and the other old names are
compatibility shims until v5. Installed editable from its checkout (docs/designs/v4.9-packaging.md)."""

# The one version number: pyproject.toml reads it (hatch), and the code reads it without an install. Bumped with CHANGELOG.md.
__version__ = "4.10.0"
