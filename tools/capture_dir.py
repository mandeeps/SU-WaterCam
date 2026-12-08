"""A new, empty capture directory for each capture cycle.

get_time names the directory after the second it fired (images/YYYYmmdd-HHMMSS).
Two captures in the same second (a held capture next to the graph, or a quick
retrigger) used to share that folder, and later steps skip work whose outputs
already exist, so one capture could pick up the other's files. This helper never
returns a directory that existed before: it adds -2, -3, ... when the name is taken.
"""

import os

MAX_TRIES = 100


def make_fresh(parent: str, name: str) -> str:
    """Create and return parent/name, or parent/name-N (N = 2, 3, ...) if taken.

    os.makedirs with exist_ok=False makes the check and the creation one step, so
    two processes cannot both get the same directory. Raises OSError if no free
    name is found in MAX_TRIES attempts or the directory cannot be created.
    """
    os.makedirs(parent, exist_ok=True)
    for n in range(1, MAX_TRIES + 1):
        directory = os.path.join(parent, name if n == 1 else f"{name}-{n}")
        try:
            os.makedirs(directory)
            return directory
        except FileExistsError:
            continue
    raise OSError(f"no free capture directory for {name} in {parent}")
