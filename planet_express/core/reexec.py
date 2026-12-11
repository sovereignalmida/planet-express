"""D18: Restart=on-failure would leave core stopped after a clean exit.

Re-exec preserves the same PID, so systemd never sees an exit.

4.9 (docs/designs/v4.9-packaging.md): the new image gets the interpreter's own command line, `sys.orig_argv`, not
`sys.argv`. Core starts three ways: the shim (`python casa_farnsworth.py`), the console script (`python
/.../venv/bin/pe-farnsworth`, from its shebang) and `python -m planet_express farnsworth`. The last rewrites `sys.argv`
for the command's own argparse, and that rewritten argv[0] is not a file Python can run. `orig_argv` is the same in all
three, and also keeps interpreter flags such as -u.
"""

import logging
import os
import sys
from typing import NoReturn


def reexec(argv: list[str] | None = None) -> NoReturn:
    sys.stdout.flush()
    sys.stderr.flush()
    # Include unattached handlers as well as handlers on root and named loggers.
    for ref in list(logging._handlerList):
        handler = ref()
        if handler is not None:
            handler.flush()
    os.execv(sys.executable, [sys.executable, *(argv or sys.orig_argv[1:])])
