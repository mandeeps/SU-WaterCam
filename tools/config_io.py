"""Power-cut-safe JSON config files (runtime_config.json, lora_config.json).

A unit can lose power at any moment, and brownouts cluster around boot, when these
files are written. Writing in place (truncate, then dump) can leave an empty or
half-written file, which used to make the unit fall back to defaults and then save
those defaults over its real config.

- write_json(): write a temp file, fsync it, keep the current good file as
  <name>.bak (a hard link, so no extra data is written), rename the temp file over the
  original, fsync the directory. Readers see the old file or the new one, never a part.
- read_json(): read the file; if it is unreadable, set it aside as <name>.corrupt-<time>,
  restore <name>.bak and return that. Raises if neither is usable, so callers never
  mistake a damaged file for an empty one.
- locked(): an exclusive flock on <name>.lock for read-modify-write. The lock is a
  separate file because the config file itself is replaced on every write. It waits
  at most LOCK_TIMEOUT_S (tools/lock_utils.flock_deadline) and then raises
  ConfigLockTimeout: a holder that hung must not stall every later step.
- watch_not_saved(): collects the writes in this thread that failed for a reason that
  may pass (a lock timeout, an OSError), even ones the writer caught and only logged.
  A server command uses it to tell "could not apply now" from "refused"
  (tools/transmit_ip.apply_command_frame).
"""
import contextlib
import json
import os
import threading
import time

try:
    from tools.lock_utils import flock_deadline
except ImportError:     # run from tools/ as a script
    from lock_utils import flock_deadline

# Writers hold the lock for a read and an atomic write, well under a second
LOCK_TIMEOUT_S = 30


class ConfigUnreadable(ValueError):
    """Neither the config file nor its backup could be parsed."""


_watch = threading.local()


@contextlib.contextmanager
def watch_not_saved():
    """Collect in a list the errors of writes in this thread that failed and may work
    later: lock timeouts and OSErrors in locked() and write_json(), and whatever a
    writer passes to note_not_saved(). Nested watches also report to the outer one."""
    outer = getattr(_watch, "errors", None)
    errors = []
    _watch.errors = errors
    try:
        yield errors
    finally:
        _watch.errors = outer
        if outer is not None:
            outer.extend(errors)


def note_not_saved(exc):
    """Report a write that failed and may work later to this thread's watch, if any."""
    errors = getattr(_watch, "errors", None)
    if errors is not None:
        errors.append(exc)


class ConfigLockTimeout(TimeoutError):
    """Another process held the config's lock for longer than the timeout."""


def _parse(path):
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object")
    return data


def _fsync_dir(dirpath):
    try:
        fd = os.open(dirpath or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@contextlib.contextmanager
def locked(path, timeout_s=None):
    """Hold an exclusive lock for a read-modify-write of path.

    Raises ConfigLockTimeout after timeout_s (LOCK_TIMEOUT_S) without the lock."""
    timeout_s = LOCK_TIMEOUT_S if timeout_s is None else timeout_s
    cm = flock_deadline(path + ".lock", timeout_s, poll_s=0.05)
    try:
        cm.__enter__()
    except TimeoutError:
        exc = ConfigLockTimeout(
            f"{path}: another process has held {path}.lock for {timeout_s:g} s; "
            "not changing the file")
        note_not_saved(exc)
        raise exc from None
    except OSError as e:     # the lock file can't be opened (full or read-only disk)
        note_not_saved(e)
        raise
    try:
        yield
    finally:
        cm.__exit__(None, None, None)   # closing the fd releases the lock


def read_json(path):
    """Return the config at path as a dict, recovering from <path>.bak if it is damaged.

    Raises FileNotFoundError if neither exists and ConfigUnreadable if neither parses.
    """
    try:
        return _parse(path)
    except FileNotFoundError:
        if not os.path.exists(path + ".bak"):
            raise
        problem = "missing"
    except (ValueError, UnicodeDecodeError) as e:
        problem = f"unreadable ({e})"
    try:
        data = _parse(path + ".bak")
    except (OSError, ValueError, UnicodeDecodeError):
        raise ConfigUnreadable(f"{path} is {problem} and has no usable backup") from None
    print(f"⚠️ {path} is {problem}; restoring it from {path}.bak")
    if os.path.exists(path):
        try:
            os.replace(path, f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
        except OSError:
            pass
    try:
        write_json(path, data)
    except OSError as e:
        print(f"⚠️ could not restore {path}: {e}")
    return data


def write_json(path, data, mode=0o600, indent=2):
    """Atomically replace path with data, keeping the previous good file as <path>.bak.
    indent=None writes compact JSON (one line), for a long log."""
    dirpath = os.path.dirname(os.path.abspath(path))
    tmp = f"{path}.tmp.{os.getpid()}"
    st = None
    try:
        st = os.stat(path)
        mode = st.st_mode & 0o777
    except OSError:
        pass
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    except OSError as e:
        note_not_saved(e)
        raise
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=indent, separators=None if indent else (',', ':'))
            f.flush()
            os.fsync(f.fileno())
        if st is not None and os.geteuid() == 0 and (st.st_uid, st.st_gid) != (0, 0):
            os.chown(tmp, st.st_uid, st.st_gid)     # a root writer must not take pi's file
        # Keep the current file as the backup, but only if it is good: a damaged file
        # must never replace a good backup.
        try:
            _parse(path)
            os.link(path, tmp + ".bak")
            os.replace(tmp + ".bak", path + ".bak")
        except (OSError, ValueError, UnicodeDecodeError):
            pass
        os.replace(tmp, path)
    except BaseException as e:
        if isinstance(e, OSError):
            note_not_saved(e)
        for leftover in (tmp, tmp + ".bak"):
            try:
                os.unlink(leftover)
            except OSError:
                pass
        raise
    _fsync_dir(dirpath)


def current_boot_id():
    """The kernel's random ID for this boot, or None off Linux."""
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None


def reset_iteration_count_once_per_boot(path, boot_id=None):
    """Zero runtime_config's iteration_count on the first run of each boot only.

    A restart within the same boot (systemd Restart=on-failure after a crash or
    a failed shutdown) keeps the count, so the unit doesn't start its cycles
    over. Returns True if it reset the count.
    """
    boot_id = boot_id if boot_id is not None else current_boot_id()
    with locked(path):
        cfg = read_json(path)
        if boot_id is not None and cfg.get("iteration_boot_id") == boot_id:
            print(f"Restart within this boot: keeping iteration_count={cfg.get('iteration_count', 0)}")
            return False
        if cfg.get("iteration_count", 0) != 0 or cfg.get("iteration_boot_id") != boot_id:
            cfg["iteration_count"] = 0
            cfg["iteration_boot_id"] = boot_id
            write_json(path, cfg)
            print("iteration_count reset to 0")
        return True
