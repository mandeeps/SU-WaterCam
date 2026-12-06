"""A cross-process lock that gives up after a deadline.

The capture graph runs its steps in series up to call_shutdown(). A step that
waits forever on a lock (because a previous holder hung) blocks every later step,
so the unit stays awake and never uploads or shuts down. Waiting with a deadline
turns that into one skipped step.
"""
import contextlib
import fcntl
import os
import time


@contextlib.contextmanager
def flock_deadline(path, timeout_s, poll_s=0.5):
    """Hold an exclusive flock on path; raise TimeoutError after timeout_s."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} still locked after {timeout_s:.0f} s") from None
                time.sleep(poll_s)
        yield
    finally:
        os.close(fd)                    # closing releases the lock


# Heavy CPU work and cellular transmission take turns. Together they drew
# 2.5-2.6 A from the V50 and pulled the Pi under-voltage (006, 2026-10-15,
# docs/POWER_ANALYSIS.md): within a capture iteration the IP upload already
# follows segmentation, but the next iteration's capture starts on its clock and
# can segment while the previous iteration's cellular upload is still going.
POWER_LOCK = "/tmp/watercam_power.lock"


@contextlib.contextmanager
def power_exclusive(what, timeout_s):
    """Run the body while no other heavy step (coregistration, segmentation, a
    cellular bring-up or upload) holds the power lock. Waits up to timeout_s,
    then goes ahead anyway: a stuck holder must never stall the cycle."""
    started = time.monotonic()
    cm = flock_deadline(POWER_LOCK, timeout_s)
    try:
        cm.__enter__()
    except TimeoutError:
        print(f"⚡ {what}: the power lock was still held after {timeout_s:.0f} s, going ahead")
        cm = None
    except OSError as e:    # lock file unusable: never stop a heavy step over it
        print(f"⚡ {what}: power lock unavailable ({e}), going ahead")
        cm = None
    waited = time.monotonic() - started
    if cm is not None and waited >= 1:
        print(f"⚡ {what} waited {waited:.0f} s for a heavy step or cellular upload to finish")
    try:
        yield
    finally:
        if cm is not None:
            cm.__exit__(None, None, None)


class PowerHold:
    """power_exclusive() held across a stretch of code with several exits, such as
    ip_uplink_transmit while cellular is up: acquire() once, release() in finally."""

    def __init__(self):
        self._cm = None

    def acquire(self, what, timeout_s):
        if self._cm is None:
            cm = power_exclusive(what, timeout_s)
            cm.__enter__()
            self._cm = cm

    def release(self):
        if self._cm is not None:
            cm, self._cm = self._cm, None
            cm.__exit__(None, None, None)


CELLULAR_USERS_LOCK = "/tmp/watercam_cellular_users.lock"
CELLULAR_TEARDOWN_OWED = "/tmp/watercam_cellular_teardown_owed"


class CellularUsers:
    """Who is using the cellular session, so the last upload to finish takes it
    down (#337). Two IP uploads can run in one wake; before, the one that brought
    cellular up took it down when it finished, even while the other was sending.

    Each upload calls join() when it starts and leave(started) when it ends. join()
    takes a shared flock on CELLULAR_USERS_LOCK for the upload's lifetime. leave()
    releases it and tries for an exclusive lock without waiting: if that succeeds,
    no other upload is running, and it returns True when this upload started
    cellular or another one left a teardown owed. If another upload is still
    running, an upload that started cellular leaves the teardown owed (a marker
    file) and returns False. Both files are in /tmp, so a boot starts clean."""

    def __init__(self, lock_path=None, owed_path=None):
        self.lock_path = lock_path or CELLULAR_USERS_LOCK
        self.owed_path = owed_path or CELLULAR_TEARDOWN_OWED
        self._fd = None

    def join(self):
        if self._fd is not None:
            return
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
        except OSError:
            try:                # made by another user: a read-only fd locks just as well
                fd = os.open(self.lock_path, os.O_RDONLY)
            except OSError:
                return          # no coordination: leave() falls back
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
        except OSError:
            os.close(fd)
            return
        self._fd = fd

    def leave(self, started, teardown=None):
        """Release; return True if this upload should take cellular down now.
        teardown, if given, is called then while the exclusive lock is still
        held, so no upload can join and start using cellular in between."""
        fd, self._fd = self._fd, None
        if fd is None:
            # no coordination: still honor a teardown requested by this or any upload
            return self._finish(started, teardown)
        try:
            if started:
                # Marked before letting go, so an upload finishing at the same
                # moment that wins the exclusive lock below sees it
                self._mark_owed()
            fcntl.flock(fd, fcntl.LOCK_UN)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False    # another upload is still running: the last one out takes it down
            return self._finish(started, teardown)
        finally:
            os.close(fd)

    def leave_keep_up(self, started):
        """Release without taking cellular down: another upload of this wake comes
        after this one (tools/wake_gate.py, #359). The teardown stays owed, so the
        last upload (or call_shutdown, before powering off) takes it down."""
        if started:
            self._mark_owed()
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _finish(self, started, teardown):
        """Run the teardown if one is due, and clear the request only after it, so
        a teardown that raises leaves the request for the next upload."""
        owed = os.path.exists(self.owed_path)
        down = owed or bool(started)
        if down and teardown:
            try:
                teardown()
            except Exception:
                if started:
                    self._mark_owed()
                return down
        if owed:
            self._take_owed()
        return down

    def _take_owed(self):
        """Whether a teardown was requested; clears the request."""
        if not os.path.exists(self.owed_path):
            return False
        try:
            os.unlink(self.owed_path)
        except OSError:
            pass
        return True

    def request_teardown(self):
        """Ask for cellular to go down without cutting off another upload using
        it: leave() then returns True for whichever upload finishes last."""
        self._mark_owed()

    def _mark_owed(self):
        try:
            with open(self.owed_path, "w"):
                pass
        except OSError:
            pass


# ── Captures before uploads (#381) ─────────────────────────────────────────
# A capture whose steps run past the graph's 60 s period is lost: the next
# iteration overtakes it. So a capture that has started coregistration keeps
# uploads (and the cellular warm-up) off the power lock until its segmentation
# is done: one lease file per capture, holding the uptime when it was written.
# A lease counts until segmentation removes it or it is CAPTURE_LEASE_MAX_S
# old (age only, no PID check: the steps may run in other processes, and a PID
# can be reused), so a crashed step can't block uploads for long. Files in
# /tmp (cleared at boot); shared across processes.
CAPTURE_LEASE_DIR = "/tmp/watercam-capture-leases"
CAPTURE_LEASE_MAX_S = 90
#: How long an upload POST or the warm-up waits for captures and the power
#: lock together before going ahead anyway
UPLOAD_TURN_WAIT_S = 30


def _uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return time.monotonic()


def _lease_path(key):
    import hashlib
    return os.path.join(CAPTURE_LEASE_DIR, hashlib.sha1(str(key).encode()).hexdigest()[:16])


def capture_lease_start(key):
    """Coregistration is starting for capture `key` (its folder). Never raises."""
    try:
        os.makedirs(CAPTURE_LEASE_DIR, exist_ok=True)
        try:
            os.chmod(CAPTURE_LEASE_DIR, 0o1777)
        except OSError:
            pass
        tmp = _lease_path(key) + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{_uptime():.3f}")
        os.replace(tmp, _lease_path(key))
    except OSError:
        pass


def capture_lease_end(key):
    """Capture `key` is done with its heavy steps (or gave up). Never raises."""
    try:
        os.unlink(_lease_path(key))
    except OSError:
        pass


def capture_active():
    """Whether a capture holds a live lease; stale leases are removed."""
    try:
        names = os.listdir(CAPTURE_LEASE_DIR)
    except OSError:
        return False
    now = _uptime()
    live = False
    for name in names:
        if name.endswith(".tmp"):
            continue
        path = os.path.join(CAPTURE_LEASE_DIR, name)
        try:
            with open(path) as f:
                t = float(f.read().split()[-1])
            fresh = -5 <= now - t < CAPTURE_LEASE_MAX_S     # small slack for rounding
        except (OSError, ValueError, IndexError):
            fresh = False
        if fresh:
            live = True
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    return live


@contextlib.contextmanager
def upload_power_turn(what, wait_s=UPLOAD_TURN_WAIT_S, poll_s=0.5):
    """The power lock for one cellular POST attempt (or the warm-up), after any
    capture in progress: waits while a capture lease is live, takes the lock,
    and checks again (a capture may have started meanwhile; then it lets go and
    waits again). After wait_s in all it goes ahead without the lock, as
    power_exclusive does. Yields whether the lock is held (the warm-up skips
    without it). Logs how long the lock was held."""
    deadline = time.monotonic() + wait_s
    started = time.monotonic()
    cm = None
    while True:
        while capture_active() and time.monotonic() < deadline:
            time.sleep(poll_s)
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"⚡ {what}: still waiting for a capture or the power lock after {wait_s:.0f} s, going ahead")
            break
        cand = flock_deadline(POWER_LOCK, left)
        try:
            cand.__enter__()
        except TimeoutError:
            print(f"⚡ {what}: the power lock was still held after {wait_s:.0f} s, going ahead")
            break
        except OSError as e:    # lock file unusable (owner, permissions): never stop the upload
            print(f"⚡ {what}: power lock unavailable ({e}), going ahead")
            break
        if capture_active() and time.monotonic() < deadline:
            cand.__exit__(None, None, None)     # a capture started meanwhile: it goes first
            continue
        cm = cand
        break
    waited = time.monotonic() - started
    if waited >= 1:
        print(f"⚡ {what} waited {waited:.0f} s for a capture or the power lock")
    held_from = time.monotonic()
    try:
        yield cm is not None
    finally:
        if cm is not None:
            cm.__exit__(None, None, None)
            held = time.monotonic() - held_from
            if held >= 20:
                print(f"⚡ {what} held the power lock {held:.0f} s")


# ── One cellular bring-up at a time ────────────────────────────────────────
# cellular_up and the tailnet wait run without the power lock (they draw
# little next to a data upload), so this keeps two uploads from bringing the
# modem up at once: the second waits, then finds the session up and uses it.
# Never held while waiting for the power lock.
CELLULAR_CONNECT_LOCK = "/tmp/watercam_cellular_connect.lock"


def cellular_connect_lock(timeout_s):
    """flock_deadline on CELLULAR_CONNECT_LOCK: raises TimeoutError after timeout_s."""
    return flock_deadline(CELLULAR_CONNECT_LOCK, timeout_s)
