"""The test settings of tools/held_capture.sh, written and put back under the config lock.

    held_capture_config.py apply CONFIG MODE OUT_DIR
    held_capture_config.py restore CONFIG OUT_DIR

apply saves the config as it is (OUT_DIR/runtime_config.json.orig) and the
test's version of it (OUT_DIR/runtime_config.json.test), then writes the test
settings: iteration_count 0 and, for MODE ip, ip_upload.enabled on.

restore puts back only what the test owns: iteration_count, iteration_boot_id
(the wake sets both) and ip_upload.enabled, as they were before. Every other
setting stays as it is now, so a command applied during the run (a downlink
raising the data cap, say) is kept; each setting that changed during the run
is logged. Copying the whole file back, as the script did before, lost those.

Both take config_io.locked(), as every other read-modify-write of the config
does, and write with config_io.write_json (atomic, owner and mode kept).
Exit status 0 on success, 1 if the config was not changed (a lock timeout, an
unreadable config, or one that is not a settings object).
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config_io  # noqa: E402

#: Top-level keys the test owns; ip_upload.enabled is handled on its own
OWN_KEYS = ("iteration_count", "iteration_boot_id")
#: Restoring waits longer than a normal write: giving up leaves the test settings
RESTORE_LOCK_TIMEOUT_S = 120
_MISSING = object()


def _snapshots(out_dir):
    return (os.path.join(out_dir, "runtime_config.json.orig"),
            os.path.join(out_dir, "runtime_config.json.test"))


def _own_lock_file(path):
    """Run as root, make the lock file the config owner's, not root's.

    flock_deadline creates a missing lock file under the caller's umask: made by
    root it would be root's 0644, which pi's processes cannot open to lock."""
    if os.geteuid() != 0:
        return
    lock = path + ".lock"
    try:
        st = os.stat(path)
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            if (os.fstat(fd).st_uid, os.fstat(fd).st_gid) != (st.st_uid, st.st_gid):
                os.fchown(fd, st.st_uid, st.st_gid)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"could not give {lock} to the config's owner: {e}")


def apply(path, mode, out_dir):
    orig_path, test_path = _snapshots(out_dir)
    for old in (orig_path, test_path):     # a reused OUT_DIR: never restore an older run's
        for p in (old, old + ".bak"):
            if os.path.exists(p):
                os.unlink(p)
    _own_lock_file(path)
    with config_io.locked(path):
        cfg = config_io.read_json(path)
        if not isinstance(cfg, dict):
            print(f"{path} is not a settings object; not changed")
            return 1
        test = json.loads(json.dumps(cfg))
        test["iteration_count"] = 0
        if mode == "ip":
            ip = test.setdefault("ip_upload", {})
            if not isinstance(ip, dict):
                print(f"{path}: ip_upload is not a settings object; not changed")
                return 1
            ip["enabled"] = True
        # The snapshots first: restore needs the original even if the write below fails
        config_io.write_json(orig_path, cfg, mode=0o600)    # holds the IP token
        config_io.write_json(test_path, test, mode=0o600)
        config_io.write_json(path, test)
    return 0


def _put(d, key, value):
    if value is _MISSING:
        d.pop(key, None)
    else:
        d[key] = value


def changed_during_run(test, now):
    """Settings other than the test's own that differ between test and now."""
    names = []
    for key in sorted(set(test) | set(now)):
        if key in OWN_KEYS:
            continue
        a, b = test.get(key, _MISSING), now.get(key, _MISSING)
        if key == "ip_upload" and isinstance(a, dict) and isinstance(b, dict):
            names += [f"ip_upload.{k}" for k in sorted(set(a) | set(b))
                      if k != "enabled" and a.get(k, _MISSING) != b.get(k, _MISSING)]
        elif a != b:
            names.append(key)
    return names


def restore(path, out_dir, lock_timeout_s=RESTORE_LOCK_TIMEOUT_S):
    orig_path, test_path = _snapshots(out_dir)
    orig = config_io.read_json(orig_path)
    try:
        test = config_io.read_json(test_path)
    except (OSError, ValueError):
        test = orig
    _own_lock_file(path)
    with config_io.locked(path, timeout_s=lock_timeout_s):
        try:
            now = config_io.read_json(path)
        except (OSError, ValueError) as e:
            now = None
            print(f"{path} unreadable ({e})")
        if not isinstance(now, dict):
            print(f"{path} is not a settings object: putting the whole original back")
            config_io.write_json(path, orig)
            return 0
        for name in changed_during_run(test, now):
            print(f"kept {name} as it is now (changed during the run)")
        new = json.loads(json.dumps(now))
        for key in OWN_KEYS:
            _put(new, key, orig.get(key, _MISSING))
        orig_ip = orig.get("ip_upload", _MISSING)
        new_ip = new.get("ip_upload")
        if isinstance(new_ip, dict):
            if isinstance(orig_ip, dict):
                _put(new_ip, "enabled", orig_ip.get("enabled", _MISSING))
            elif orig_ip is _MISSING:
                new_ip.pop("enabled", None)
                if not new_ip:
                    del new["ip_upload"]    # the test made it; nothing else went in
        if new != now:
            config_io.write_json(path, new)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) == 4 and argv[0] == "apply":
            return apply(argv[1], argv[2], argv[3])
        if len(argv) == 3 and argv[0] == "restore":
            return restore(argv[1], argv[2])
    except (config_io.ConfigLockTimeout, OSError, ValueError) as e:
        print(f"{argv[0]}: {e}; {argv[1]} not changed")
        return 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
