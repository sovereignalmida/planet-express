"""Moved to planet_express.core.config_schema in 4.7 (docs/designs/v4.7-package-the-shared-modules.md).

This name is kept for scripts, units and habits until v5, as an alias: `import config_schema` gives the moved module itself, so
setting an attribute through either name changes what both see. Import the new path in new code."""
import sys

from planet_express.core import config_schema as _module

sys.modules[__name__] = _module
