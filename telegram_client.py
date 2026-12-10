"""Moved to planet_express.integrations.telegram_client in 4.7 (docs/designs/v4.7-package-the-shared-modules.md).

This name is kept for scripts, units and habits until v5, as an alias: `import telegram_client` gives the moved module itself, so
setting an attribute through either name changes what both see. Import the new path in new code."""
import sys

from planet_express.integrations import telegram_client as _module

sys.modules[__name__] = _module
