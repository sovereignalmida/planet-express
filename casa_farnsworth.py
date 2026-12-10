"""Moved to planet_express.agents.farnsworth in 4.8 (docs/designs/v4.8-package-the-agents.md). Kept until v5: units, scripts and habits run
and import this name. Run, it runs the moved module's main(), so the module is loaded once, under its package name;
imported, it is the moved module itself (setting an attribute through either name changes what both see).
Not `python -m planet_express.agents.farnsworth`: that would run a second copy as __main__."""
import sys

from planet_express.agents import farnsworth as _module

if __name__ == "__main__":
    sys.exit(_module.main())
sys.modules[__name__] = _module
