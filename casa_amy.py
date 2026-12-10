"""Moved to planet_express.agents.amy in 4.8 (docs/designs/v4.8-package-the-agents.md).

This name is kept for scripts and habits until v5, as an alias: `import casa_amy` gives the moved module itself, so setting
an attribute through either name changes what both see. Import the new path in new code."""
import sys

from planet_express.agents import amy as _module

sys.modules[__name__] = _module
