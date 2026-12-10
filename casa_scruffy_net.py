"""Moved to planet_express.web.scruffy_net in 4.8 (docs/designs/v4.8-package-the-agents.md).

This name is kept for scripts and habits until v5, as an alias: `import casa_scruffy_net` gives the moved module itself, so setting
an attribute through either name changes what both see. Import the new path in new code."""
import sys

from planet_express.web import scruffy_net as _module

sys.modules[__name__] = _module
