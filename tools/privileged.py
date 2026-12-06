"""Root-only helpers, from a process that may already be root.

pi runs the root-only helpers (uhubctl, the clock helper) through doas with
the rules in config/doas.conf. Those rules name only :pi, and doas has no
exception for root: a root process that calls doas gets "command not permitted
for root" and nothing runs. A process that is already root (field_setup.py
started with sudo, say) runs the helper directly instead.
"""
import os
from typing import List


def as_root(*argv: str) -> List[str]:
    """The command line that runs argv as root: argv itself when this process
    is root, else through doas."""
    return list(argv) if os.geteuid() == 0 else ["doas", *argv]
