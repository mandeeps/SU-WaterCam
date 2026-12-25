"""The steps of a field installation, for tools/field_setup.py.

Each step is a function step_<name>(ctx) -> StepResult. It talks to the person
only through ctx.ui (say, ask, yes_no, number, pause), runs commands through
ctx.run, and makes every change to the unit through ctx.change, which records
it (with what was there before) and, in a dry run, only says what it would do.
So the same functions can sit behind the planned setup web page
(docs/SETUP_MODE_DESIGN.md section 8): only the UI object changes.

The order is by what the person is doing with the unit (phases):
  A. before mounting, unit in hand near the site
  B. mounting
  C. at the final position
The compass (magnetometer) calibration needs the box in hand, so it comes
before it is fixed in place. The power wiggle test is a bench check
(BENCH_STEPS: field_setup.py --step wiggle), done before the trip.

Text is plain ASCII: it must read on a serial console as well as over SSH.
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO = os.environ.get("WATERCAM_REPO") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
#: Where this file is: field_setup.py and held_capture.sh sit next to it (a copy
#: being tried out may live outside the checkout, with WATERCAM_REPO set)
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
VENV_PY = os.path.join(REPO, "venv", "bin", "python")
CONFIG = os.path.join(REPO, "runtime_config.json")
CALIBRATION = os.path.join(REPO, "config", "camera_calibration.json")
HOLD_FLAG = "/etc/watercam/hold-awake"
#: Marks a bench unit for the hardware tests (docs/BENCH_HARDWARE_TESTS.md): never
#: on a deployed unit, so finish removes it
BENCH_FLAG = "/etc/watercam/bench-unit"
#: pi's, as in tools/witty_pi_4.py and tools/powerlog.py: not "~", which is /root
#: when this runs under sudo (007: finish found no schedule there and left the unit
#: with no wake alarm)
WITTYPI_DIR = "/home/pi/wittypi"
WITTYPI_LOG = os.path.join(WITTYPI_DIR, "wittyPi.log")
POWERLOG = "/home/pi/powerlog/powerlog.csv"

#: Witty Pi output voltage a healthy supply holds (docs/POWER_ANALYSIS.md, #228)
MIN_VOUT = 4.7
#: LoRa link margin the node calls healthy (tools/lora_health.py)
MIN_LORA_MARGIN_DB = 5.0
#: The capture workflow's frame size (tools/take_photo.py); the camera
#: calibration is for this size, so the reference photo is taken at it
PHOTO_W, PHOTO_H = 2592, 1944
#: Variance of the Laplacian of the gray photo at a quarter size: under this the
#: photo is probably out of focus or fogged. Measured on 006's reference photo:
#: about 4000 sharp, 190 with a 4 px blur, 45 through a fogged window, 19 badly
#: out of focus. It only warns: a very dim scene can score low too.
MIN_SHARPNESS = 100.0
WIGGLE_S = 60
#: The background Wi-Fi test, worst case: leave the setup network (20 s), join the
#: site's (60 s), reach the server (40 s), then up to 3 tries back (3 x 65 s).
#: systemd stops the job only well after that, so it never cuts the way back.
WIFI_TEST_MAX_S = 330
WIFI_TEST_KILL_S = 600


class Abort(Exception):
    """The person quit (end of input, or 'q' at a prompt)."""


class Skip(Exception):
    """The person skipped the current step ('s' at a prompt, where the step allows it)."""

class Hangup(BaseException):
    """The run is ending: its terminal went away (SIGHUP, a dropped SSH session) or it
    was told to stop (SIGTERM). A BaseException, so a step's own "except Exception"
    doesn't take it for a failure and carry on with nobody there; the step's finally
    blocks still run (tools/field_setup.py saves the session and exits)."""

    def __init__(self, signame: str = "SIGHUP"):
        super().__init__(signame)
        self.signame = signame


#: saving: saves in progress; pending: a hangup held until they end; signalled: the
#: signal that ended the run, so a later prompt (in a step's clean-up) is a hangup too
_HANGUP: Dict[str, Any] = {"saving": 0, "pending": None, "signalled": None}


def hangup(signame: str) -> None:
    """Raise Hangup for a signal now, or, in the middle of a save, as soon as it ends."""
    _HANGUP["signalled"] = signame
    if _HANGUP["saving"]:
        _HANGUP["pending"] = signame
        return
    raise Hangup(signame)


#: Answers that skip the current step
SKIP_ANSWERS = ("s", "skip")


@dataclass
class StepResult:
    status: str                       # pass | warn | fail | skip
    message: str
    values: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Step:
    id: str
    phase: str
    title: str
    fn: Callable[["Context"], StepResult]
    #: Can the person skip it ('s')? Not start and finish (they hold and release the unit),
    #: nor mount (later steps use what it records)
    skippable: bool = True


# ── the person ──────────────────────────────────────────────────────────────

class TerminalUI:
    """Plain numbered prompts on stdin/stdout (SSH or a serial console)."""

    def __init__(self, inp=input, out=None):
        # Flushed every line: over SSH stdout is a pipe, and a command run in
        # between (the health check) writes straight to it
        self._input, self._print = inp, out or (lambda text: print(text, flush=True))
        #: Set by field_setup.run_step: 's' at a prompt skips the step
        self.can_skip = False

    #: How long end of input waits for a SIGHUP that may follow it
    hangup_grace_s = 0.5

    def say(self, text: str = "") -> None:
        self._print(text)

    def heading(self, text: str) -> None:
        self._print("")
        self._print(text)
        self._print("-" * min(len(text), 72))

    def _ask(self, prompt: str) -> str:
        try:
            answer = self._input(prompt + " ")
        except (EOFError, OSError) as e:
            # A dropped SSH session can show as end of input (or EIO) just before its
            # SIGHUP: give the signal a moment, so the run ends as a hangup and not as
            # a stop on purpose (q), which power at the mount reads as a planned power-off
            if not _HANGUP["signalled"] and self.hangup_grace_s:
                time.sleep(self.hangup_grace_s)     # the handler raises Hangup in here
            if _HANGUP["signalled"] or isinstance(e, OSError):
                _HANGUP["signalled"] = _HANGUP["signalled"] or "SIGHUP"   # EIO: the terminal is gone
                raise Hangup(_HANGUP["signalled"]) from None
            raise Abort() from None
        answer = (answer or "").strip()
        if answer.lower() in ("q", "quit"):
            raise Abort()
        if self.can_skip and answer.lower() in SKIP_ANSWERS:
            raise Skip()
        return answer

    def ask(self, prompt: str, default: str = "") -> str:
        a = self._ask(f"{prompt}" + (f" [{default}]" if default else ""))
        return a or default

    def yes_no(self, prompt: str, default: Optional[bool] = None) -> bool:
        hint = {True: "[Y/n]", False: "[y/N]", None: "[y/n]"}[default]
        while True:
            a = self._ask(f"{prompt} {hint}").lower()
            if not a and default is not None:
                return default
            if a in ("y", "yes"):
                return True
            if a in ("n", "no"):
                return False
            self.say("  Please answer y or n (or q to stop here).")

    def number(self, prompt: str, lo: float, hi: float, allow_blank: bool = False) -> Optional[float]:
        while True:
            a = self._ask(f"{prompt}" + (" (Enter to skip)" if allow_blank else ""))
            if not a and allow_blank:
                return None
            try:
                v = float(a)
            except ValueError:
                self.say(f"  Please type a number between {lo:g} and {hi:g}.")
                continue
            if lo <= v <= hi:
                return v
            self.say(f"  Please type a number between {lo:g} and {hi:g}.")

    def pause(self, prompt: str = "Press Enter to continue.") -> None:
        self._ask(prompt)


class ScriptedUI(TerminalUI):
    """Answers given in advance, output collected (tests, and --answers for rehearsals).

    answers: a list, taken in order; or a dict from a piece of the prompt's text
    to the answer, where a prompt that matches nothing gets Enter (its default),
    which doesn't depend on how many warnings a unit happens to give."""

    hangup_grace_s = 0      # running out of answers is a stop (q), with no signal to wait for

    def __init__(self, answers):
        self.answers = answers if isinstance(answers, dict) else list(answers)
        self.output: List[str] = []
        self._seen: Dict[str, int] = {}
        super().__init__(inp=self._next, out=self.output.append)

    def _next(self, prompt: str) -> str:
        self.output.append(prompt)
        if isinstance(self.answers, dict):
            self._seen[prompt] = self._seen.get(prompt, 0) + 1
            if self._seen[prompt] > 5:            # asked again and again: no usable answer
                raise EOFError
            return next((a for key, a in self.answers.items() if key in prompt), "")
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


# ── the session record ──────────────────────────────────────────────────────

#: Under sudo, pi's home, not "~" (/root): a session started under sudo must be found
#: by a plain run, and read by the site Wi-Fi test, which runs as pi. Any other user
#: keeps their own ~/field_setup.
PI_HOME = "/home/pi"
SESSIONS_DIR = os.path.normpath(os.path.expanduser(os.environ.get("FIELD_SETUP_DIR") or "")
                                or os.path.join(PI_HOME if os.geteuid() == 0 else os.path.expanduser("~"),
                                                "field_setup"))


def scp_path(path: str) -> str:
    """path as scp from a laptop names it: relative to the home of the user who owns the
    sessions (pi under sudo), or absolute when it isn't under that home."""
    home = PI_HOME if os.geteuid() == 0 else os.path.expanduser("~")
    rel = os.path.relpath(path, home)
    return path if rel.startswith("..") else rel


def hand_to_pi(path: str) -> None:
    """Under sudo, give pi the session folder and everything in it (and the sessions
    folder itself), so a later plain run can write it and pi's jobs can read it.
    Nothing as any other user, or where there is no pi."""
    if os.geteuid() != 0:
        return
    try:
        import pwd
        pi = pwd.getpwnam("pi")
    except (ImportError, KeyError):
        return
    parent = os.path.dirname(os.path.normpath(path))
    paths = [parent] if parent == SESSIONS_DIR else []
    for root, dirs, files in os.walk(path):
        paths.append(root)
        paths.extend(os.path.join(root, n) for n in dirs + files)
    for p in paths:
        try:
            os.chown(p, pi.pw_uid, pi.pw_gid, follow_symlinks=False)
        except OSError:
            pass


class Session:
    """SESSIONS_DIR/<YYYYmmdd-HHMMSS>/session.json: progress, recorded values and
    every change, so a dropped connection or a Ctrl-C loses nothing."""

    def __init__(self, path: str, data: Optional[Dict[str, Any]] = None):
        self.path = path
        self.data = data or {"started": _now(), "finished": None, "dry_run": False,
                             "steps": {}, "values": {}, "changes": []}

    @classmethod
    def new(cls, dry_run: bool = False) -> "Session":
        name = time.strftime("%Y%m%d-%H%M%S") + ("-dry-run" if dry_run else "")
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        path, n = os.path.join(SESSIONS_DIR, name), 1
        while True:
            try:
                os.mkdir(path)          # never an existing session's folder (two in one second)
                break
            except FileExistsError:
                n += 1
                path = os.path.join(SESSIONS_DIR, f"{name}-{n}")
        s = cls(path)
        s.data["dry_run"] = dry_run
        s.save()
        return s

    @classmethod
    def load(cls, path: str) -> "Session":
        with open(os.path.join(path, "session.json")) as f:
            return cls(path, json.load(f))

    @classmethod
    def latest_unfinished(cls) -> Optional["Session"]:
        for d in sorted(glob.glob(os.path.join(SESSIONS_DIR, "2*")), reverse=True):
            try:
                s = cls.load(d)
            except (OSError, ValueError):
                continue
            if (not s.data.get("finished") and not s.data.get("dry_run") and not s.data.get("bench")
                    and not s.data.get("set_aside")):
                return s
        return None

    def done_steps(self) -> List[str]:
        """The steps finished in this session (pass, skip or warn), in order."""
        return [i for i in STEP_IDS if (self.data["steps"].get(i) or {}).get("status") in ("pass", "skip", "warn")]

    def next_step(self) -> Optional[str]:
        return next((i for i in STEP_IDS if i not in self.done_steps()), None)

    def start_step(self, step_id: str) -> None:
        """Saved before a step runs, so a run killed during it (a dropped SSH session,
        kill) leaves a note of which step was cut short."""
        self.data["running"] = {"step": step_id, "at": _now()}
        self.save()

    def carry_over(self, old: "Session", steps: bool) -> List[str]:
        """Start from an unfinished session: always its values (what the unit was like
        before setup, "initial", which putting it back depends on); with steps, its
        finished steps too. The old one is set aside (kept, never offered again).
        The steps carried."""
        carried = old.done_steps() if steps else []
        for i in carried:
            self.data["steps"][i] = dict(old.data["steps"][i], carried_from=os.path.basename(old.path))
        self.values.update({k: v for k, v in old.values.items() if steps or k == "initial"})
        if steps:       # what those steps changed on the unit, for the summary's count
            self.data["changes"] = [dict(c, carried_from=os.path.basename(old.path))
                                    for c in old.data.get("changes", [])] + self.data["changes"]
        self.data["carried_from"] = os.path.basename(old.path)
        self.save()
        # Every unfinished session before this one is set aside, not only the one carried
        # over: an older one must not be offered once this one is finished
        aside = {"at": _now(), "for": os.path.basename(self.path)}
        for d in glob.glob(os.path.join(SESSIONS_DIR, "2*")):
            if os.path.normpath(d) == os.path.normpath(self.path):
                continue
            try:
                s = Session.load(d)
            except (OSError, ValueError):
                continue
            if not s.data.get("finished") and not s.data.get("dry_run") and not s.data.get("set_aside"):
                s.data["set_aside"] = aside
                s.save()
        return carried

    def save(self) -> None:
        # A temporary file of its own each time: one left by a killed run (perhaps
        # root's, under sudo) is never written into, and two runs saving at once
        # (an old one still alive after the connection dropped) don't share one
        # A hangup arriving mid-save (tools/field_setup.py's handler calls hangup()) is
        # raised once the file is in place, so it never leaves the save half done
        _HANGUP["saving"] += 1
        try:
            self._save()
        finally:
            _HANGUP["saving"] -= 1
            pending = _HANGUP["pending"]
            if pending and not _HANGUP["saving"]:
                _HANGUP["pending"] = None
                raise Hangup(pending)

    def _save(self) -> None:
        import tempfile
        fd, tmp = tempfile.mkstemp(dir=self.path, prefix="session.json.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=2, default=str)
            os.replace(tmp, os.path.join(self.path, "session.json"))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        hand_to_pi(self.path)

    @property
    def values(self) -> Dict[str, Any]:
        return self.data["values"]

    def record(self, step_id: str, result: StepResult) -> None:
        self.data["steps"][step_id] = {"status": result.status, "message": result.message,
                                       "at": _now(), "boot_id": boot_id()}
        self.values.update(result.values)
        self.data.pop("running", None)
        self.save()

    def log(self, text: str) -> None:
        # Never through a symlink (root appends here under sudo, in a folder pi owns)
        fd = os.open(os.path.join(self.path, "setup.log"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "a") as f:
            f.write(f"{_now()} {text}\n")
        # Every command run is logged: under sudo, hand pi whatever was written since the
        # last save, so a run killed now leaves nothing pi can't write (nothing as pi)
        hand_to_pi(self.path)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


# ── running things ──────────────────────────────────────────────────────────

#: What a command prints when it lacks the privileges (nmcli without a polkit session,
#: sudo without a password)
NEEDS_PRIVILEGES = re.compile(r"insufficient privileges|not authorized|a password is required|"
                              r"is not allowed to (?:run|execute)", re.I)


class Context:
    def __init__(self, ui: TerminalUI, session: Session, dry_run: bool = False,
                 upload: bool = True, runner: Optional[Callable] = None):
        self.ui, self.session, self.dry_run, self.upload = ui, session, dry_run, upload
        self._run = runner or (lambda *a, **k: subprocess.run(*a, **k))

    def run(self, argv: List[str], timeout: Optional[float] = 60, interactive: bool = False,
            cwd: str = REPO) -> subprocess.CompletedProcess:
        """Run a command that changes nothing. interactive: it talks to the person
        directly (inherits the terminal), its output isn't captured."""
        self.session.log("run: " + " ".join(argv))
        try:
            if interactive:
                sys.stdout.flush()
                return self._run(argv, cwd=cwd, timeout=timeout)
            return self._run(argv, cwd=cwd, timeout=timeout, capture_output=True, text=True)
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return subprocess.CompletedProcess(argv, 124, out, "timed out")
        except OSError as e:
            return subprocess.CompletedProcess(argv, 127, "", str(e))

    def tool(self, name: str, *args: str, **kw) -> subprocess.CompletedProcess:
        return self.run([VENV_PY, os.path.join(REPO, "tools", name), *args], **kw)

    def py(self, code: str, timeout: Optional[float] = 120) -> subprocess.CompletedProcess:
        return self.run([VENV_PY, "-c", code], timeout=timeout)

    def change(self, what: str, argv: Optional[List[str]] = None, fn: Optional[Callable[[], Any]] = None,
               before: Any = None, timeout: Optional[float] = 120, interactive: bool = False,
               privilege_hint: bool = False) -> bool:
        """Make one change to the unit, recorded in the session; True if it worked.
        In a dry run, only say what would be done. privilege_hint: if the command
        fails for lack of privileges, say "not done (needs privileges)" with the
        command to run, instead of FAILED (it still counts as not done)."""
        entry = {"at": _now(), "what": what, "before": before, "dry_run": self.dry_run}
        if self.dry_run:
            self.ui.say(f"  (dry run) would {what}")
            entry["ok"] = None
        else:
            ok = True
            detail = ""
            if argv is not None:
                r = self.run(argv, timeout=timeout, interactive=interactive)
                ok = r.returncode == 0
                detail = ((r.stderr or "") + (r.stdout or "")).strip()[-300:] if not interactive else ""
            if fn is not None and ok:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001 - recorded and reported
                    ok, detail = False, str(e)
            entry["ok"] = ok
            if detail:
                entry["detail"] = detail
            if not ok and privilege_hint and argv is not None and NEEDS_PRIVILEGES.search(detail or ""):
                entry["not_done"] = "needs privileges"
                self.ui.say(f"  not done (needs privileges): {what}")
                plain = list(argv)
                while plain and plain[0] in ("sudo", "-n"):
                    plain.pop(0)                    # sudo is what just failed: give the plain command
                self.ui.say("  To do it yourself from an SSH session on the unit, run: "
                            + " ".join(shlex.quote(a) for a in plain) + " (or ask the team)")
            else:
                self.ui.say(f"  {'done' if ok else 'FAILED'}: {what}" + (f" ({detail})" if not ok and detail else ""))
        self.session.data["changes"].append(entry)
        self.session.save()
        return bool(entry["ok"]) or self.dry_run

    def set_parameter(self, name: str, value: Any, before: Any = None) -> bool:
        code = ("from tools.lora_runtime_integration import set_parameter; "
                f"import sys; sys.exit(0 if set_parameter({name!r}, {value!r}) is not False else 1)")
        return self.change(f"set {name} = {value}", [VENV_PY, "-c", code], before=before)


# ── small readers ───────────────────────────────────────────────────────────

def read_config() -> Dict[str, Any]:
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def clock_offset_s() -> Optional[float]:
    """Server time minus this clock, from the API's X-Server-Time header (seconds), or None
    (no server, or its own clock isn't synchronized: it then leaves the header out).

    Units don't run NTP. At boot the Witty Pi daemon sets the system time from
    its real-time clock, then SU-WaterCam's config/wittypi/syncTime.sh (run from
    beforeScript.sh) applies network time, or GPS time, and writes it back to
    the RTC; after an IP uplink transmit_ip.correct_clock fixes a clock that is
    still off. So compare with the server instead of asking NTP."""
    try:
        import requests
        from tools import transmit_ip
        url = transmit_ip.IPTransmitter().server_url
        if not url:
            return None
        t0 = time.time()
        r = requests.get(url.rstrip("/") + "/health", timeout=10)
        t1 = time.time()
        server = float(r.headers["X-Server-Time"])
        if not math.isfinite(server):
            return None
        return server - (t0 + t1) / 2
    except Exception:  # noqa: BLE001 - no server, no comparison
        return None


def throttled(ctx: Context) -> Optional[int]:
    r = ctx.run(["vcgencmd", "get_throttled"], timeout=10)
    m = re.search(r"0x([0-9a-fA-F]+)", r.stdout or "")
    return int(m.group(1), 16) if m else None


THROTTLE_BITS = {0: "under-voltage now", 1: "CPU speed capped now", 2: "throttled now",
                 3: "soft temperature limit now", 16: "under-voltage since boot",
                 17: "CPU speed capped since boot", 18: "throttled since boot",
                 19: "soft temperature limit since boot"}


def describe_throttled(value: Optional[int]) -> str:
    if value is None:
        return "could not read the throttle flags"
    if value == 0:
        return "no power or temperature problems (0x0)"
    return f"0x{value:x}: " + ", ".join(t for b, t in THROTTLE_BITS.items() if value & (1 << b))


def witty_vout(ctx: Context) -> Optional[float]:
    r = ctx.py("from tools import powerlog as p; print(p.reading(p.REG_VOUT))", timeout=20)
    try:
        return float((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def restarts_logged() -> int:
    try:
        with open(WITTYPI_LOG, "rb") as f:
            return f.read().count(b"System starts up")
    except OSError:
        return 0


def last_powerlog_vout() -> Optional[float]:
    try:
        with open(POWERLOG) as f:
            lines = f.read().strip().splitlines()
        header = lines[0].split(",")
        return float(lines[-1].split(",")[header.index("vout")])
    except (OSError, ValueError, IndexError):
        return None


def unit_config_args() -> List[str]:
    """-u unit_config_*.json for bno055_calibration.py, if the unit has exactly one."""
    found = sorted(glob.glob(os.path.join(REPO, "unit_config_*.json")))
    return ["-u", found[0]] if len(found) == 1 else []


def lora_assess(ctx: Context, probe_mdot: bool = False) -> Dict[str, Any]:
    r = ctx.py("import json; from tools import lora_health as h; "
               f"print(json.dumps(h.assess(force=True, probe_mdot={probe_mdot!r})))", timeout=120)
    try:
        return json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"healthy": False, "reason": (r.stderr or r.stdout or "no answer").strip()[-200:]}


def mdot_answers(ctx: Context) -> Optional[bool]:
    """Whether the mDot answers on its serial port (tools/lora_health.mdot_answers):
    False when it is silent (not connected, no power), None when that can't be told."""
    r = ctx.py("import json; from tools import lora_health as h; "
               "from tools.lora_handler_concurrent import get_lora_handler; "
               "print(json.dumps(h.mdot_answers(get_lora_handler())))", timeout=120)
    try:
        v = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return v if isinstance(v, bool) else None


def cellular_profile(cfg: Dict[str, Any]) -> str:
    """The cellular connection the unit uses, read as tools/transmit_ip.py reads it
    (missing: "Quectel"); "" for a Wi-Fi-only unit."""
    ip = cfg.get("ip_upload")
    cell = ip.get("cellular_connection", "Quectel") if isinstance(ip, dict) else "Quectel"
    return cell if isinstance(cell, str) else ""


MDOT_SILENT_HELP = ("check the mDot's power and serial wiring (readiness_check.py reads it too). "
                    "LoRa won't work until it answers")


def nm(ctx: Context, *args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return ctx.run(["nmcli", *args], timeout=timeout)


def wifi_profiles(ctx: Context) -> List[str]:
    r = nm(ctx, "-t", "-f", "NAME,TYPE", "connection", "show")
    out = []
    for line in (r.stdout or "").splitlines():
        name, _, typ = line.rpartition(":")
        if typ == "802-11-wireless" and name:
            out.append(name.replace("\\:", ":"))
    return out


def active_wifi(ctx: Context) -> List[str]:
    r = nm(ctx, "-t", "-f", "NAME,TYPE", "connection", "show", "--active")
    return [line.rpartition(":")[0].replace("\\:", ":") for line in (r.stdout or "").splitlines()
            if line.endswith(":802-11-wireless")]


def ssid_of(ctx: Context, profile: str) -> str:
    return (nm(ctx, "-g", "802-11-wireless.ssid", "connection", "show", profile).stdout or "").strip()


def visible_networks(ctx: Context) -> Dict[str, int]:
    r = nm(ctx, "-t", "-f", "SSID,SIGNAL", "device", "wifi", "list", "--rescan", "yes", timeout=40)
    seen: Dict[str, int] = {}
    for line in (r.stdout or "").splitlines():
        ssid, _, signal = line.rpartition(":")
        try:
            seen[ssid.replace("\\:", ":")] = max(seen.get(ssid, 0), int(signal))
        except ValueError:
            pass
    return seen


def site_profiles(ctx: Context) -> List[str]:
    setup = ctx.session.values.get("setup_connection")
    return [p for p in wifi_profiles(ctx) if p != setup]


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing from point 1 to point 2, degrees from true north."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def sharpness(path: str) -> Optional[float]:
    """Variance of the Laplacian of the photo, gray at a quarter size."""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as im:
            g = np.asarray(im.convert("L").resize((im.width // 4, im.height // 4)), dtype=np.float64)
    except Exception:  # noqa: BLE001
        return None
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(lap.var())


# ── A. before mounting ──────────────────────────────────────────────────────

def step_start(ctx: Context) -> StepResult:
    ui, values = ctx.ui, ctx.session.values
    cfg = read_config()
    device = (cfg.get("ip_upload") or {}).get("device_id") or "unknown"
    release = (ctx.tool("node_version.py", timeout=30).stdout or "").strip().splitlines()
    # node_version prints "software: v2026.11.5 (commit ...)"; the label is ours
    release = [re.sub(r"^software:\s*", "", line) for line in release]
    ui.say(f"  Unit: {device}   Software: {release[0] if release else 'unknown'}")
    offset = clock_offset_s()
    ui.say(f"  Clock: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}"
           + (f", {abs(offset):.0f} s {'behind' if offset > 0 else 'ahead of'} the server" if offset is not None
              else " (no server time to compare: server unreachable or not synchronized)"))

    if "initial" not in values:
        enabled = (ctx.run(["systemctl", "is-enabled", "ticktalk"], timeout=10).stdout or "").strip()
        values["initial"] = {"ticktalk_enabled": enabled == "enabled", "hold_awake": cfg.get("hold_awake"),
                             "hold_flag": os.path.exists(HOLD_FLAG)}
        ctx.session.save()

    ui.say("  Keeping the unit awake for setup (it would otherwise power off after its capture):")
    if cfg.get("hold_awake") is not True:
        ctx.set_parameter("hold_awake", True, before=cfg.get("hold_awake"))
    if (ctx.run(["systemctl", "is-active", "ticktalk"], timeout=10).stdout or "").strip() == "active":
        ctx.change("stop the capture service (ticktalk)", ["sudo", "systemctl", "stop", "ticktalk"])
    if (ctx.run(["systemctl", "is-enabled", "ticktalk"], timeout=10).stdout or "").strip() == "enabled":
        ctx.change("disable the capture service until setup is finished",
                   ["sudo", "systemctl", "disable", "ticktalk"], before="enabled")

    out = {"device_id": device, "release": release[0] if release else ""}
    active = active_wifi(ctx)
    if active:
        ui.say(f"  You are connected over the Wi-Fi network '{active[0]}'.")
        if ui.yes_no("  Is that your setup hotspot (your phone), not the site's own Wi-Fi?", default=True):
            out["setup_connection"] = active[0]
        else:
            out["setup_connection"] = None
    out["clock_offset_s"] = offset
    if offset is not None and abs(offset) > 120:
        ui.say(f"  The clock is {abs(offset):.0f} s off. The unit sets it from network time at boot when it is")
        ui.say("  online, so it probably had no internet then.")
        sync = os.path.join(WITTYPI_DIR, "syncTime.sh")
        if os.path.exists(sync) and ui.yes_no("  Set it from network time now (and the Witty Pi's clock)?", default=True):
            ctx.change("set the clock and the Witty Pi's RTC from network time (syncTime.sh)",
                       ["sudo", "bash", sync], timeout=120)
            if not ctx.dry_run:
                offset = clock_offset_s()
                out["clock_offset_s"] = offset
        if offset is not None and abs(offset) > 120:
            return StepResult("warn", f"The unit's clock is still {abs(offset):.0f} s off the server's: captures "
                                      "would carry the wrong time. It is fixed at the next boot with internet, or "
                                      "after the first IP upload.", out)
    return StepResult("pass", "The unit stays awake until setup is finished.", out)


HEALTH_GPS_ONLY = 3     # initial_health_check.py --gps-soft: GPS is the only failure
FINISH_GRACE_MIN = 20   # time for the installer's last checks before max-awake may power off
FINISH_SHUTDOWN_MARGIN_MIN = 10   # the Witty Pi's shutdown time this long after the grace


def finish_grace(ctx: Context) -> None:
    """Leave the installer about FINISH_GRACE_MIN for the readiness report and the data
    check (guide sections H and I) before the unit powers off by itself: once the hold
    is off, max-awake.timer would power off a unit that has been up over an hour within
    5 minutes, and a schedule applied mid-slot arms the Witty Pi to cut power at the
    slot's end. Writes the max-awake grace, and moves the Witty Pi's shutdown time to
    FINISH_SHUTDOWN_MARGIN_MIN after the grace, so the hardware still ends the wake if
    the Pi hangs (the next schedule slot is armed on the way down either way). Only
    with the max-awake backstop running and its limit above 0, and not in emergency
    mode (its own hardware backstop holds the shutdown alarm). If the Pi hangs and the
    moved alarm cuts power without a clean halt, a schedule slot starting inside these
    30 minutes is missed until the mDot watchdog or the next matching day."""
    ui = ctx.ui
    from tools import max_awake
    enabled = (ctx.run(["systemctl", "is-enabled", "max-awake.timer"], timeout=10).stdout or "").strip()
    active = (ctx.run(["systemctl", "is-active", "max-awake.timer"], timeout=10).stdout or "").strip()
    if read_config().get("emergency_mode"):
        ui.say("  Emergency mode is on: its own shutdown backstop stays as it is.")
        return
    if enabled != "enabled" or active != "active" or max_awake.max_minutes(read_config()) <= 0:
        ui.say("  The max-awake backstop isn't running (timer not enabled and active, or max_awake_minutes")
        ui.say("  0), so the unit keeps the Witty Pi's own shutdown time and may power off at the end")
        ui.say("  of this schedule slot.")
        return
    now = time.time()
    until = now + FINISH_GRACE_MIN * 60
    off_at = until + FINISH_SHUTDOWN_MARGIN_MIN * 60

    def write():
        os.makedirs(os.path.dirname(max_awake.GRACE_STATE), exist_ok=True)
        with open(max_awake.GRACE_STATE, "w") as f:
            json.dump({"until": until, "by": "field_setup finish", "at": _now()}, f)
    if not ctx.change(f"keep the unit on for {FINISH_GRACE_MIN} minutes for your last checks", fn=write):
        ui.say("  Could not save that: the unit may power off within 5 minutes. Do section H quickly.")
        return
    code = ("import sys; from tools import wittypi_control as w; "
            f"sys.exit(0 if w.set_shutdown_at({off_at!r}) else 1)")
    ok = ctx.change(f"move the Witty Pi's shutdown time to {time.strftime('%H:%M', time.localtime(off_at))} "
                    "(the schedule's next wake stays armed)", [VENV_PY, "-c", code], timeout=60)
    if ctx.dry_run:
        ui.say(f"  (dry run) the unit would stay on about {FINISH_GRACE_MIN} to "
               f"{FINISH_GRACE_MIN + FINISH_SHUTDOWN_MARGIN_MIN} minutes for your last checks.")
        return
    if not ok:
        ui.say("  Could not move the Witty Pi's shutdown time: the unit may power off at the end of")
        ui.say("  this schedule slot. Do section H quickly.")
        return
    ui.say(f"  The unit stays on about {FINISH_GRACE_MIN} to {FINISH_GRACE_MIN + FINISH_SHUTDOWN_MARGIN_MIN} "
           "minutes for your last checks, then")
    ui.say("  powers itself off and wakes on its schedule.")


def step_health(ctx: Context) -> StepResult:
    ctx.ui.say("  Checking battery, radio, GPS, IMU and camera. The GPS part can take up to 2 minutes.")
    r = ctx.tool("initial_health_check.py", "--no-alert", "--gps-soft", timeout=420, interactive=True)
    t = throttled(ctx)
    ctx.ui.say(f"  Power flags: {describe_throttled(t)}")
    vals = {"throttled_at_start": t}
    if t and t & 0x1:
        return StepResult("fail", "The supply is under-voltage right now: check the battery and the power cable.", vals)
    if r.returncode == HEALTH_GPS_ONLY:
        return StepResult("warn", "Everything is fine except the GPS, which has no position yet. That is "
                                  "normal indoors and for a few minutes after a cold start outdoors; the "
                                  "first capture waits for it. Carry on.", vals)
    if r.returncode != 0:
        return StepResult("fail", "The health check found a problem (see above). Fix it before mounting.", vals)
    return StepResult("pass", "The unit is healthy.", vals)


def step_new_site(ctx: Context) -> StepResult:
    ui = ctx.ui
    ui.say("  A unit remembers where it is mounted: its GPS home, the camera orientation")
    ui.say("  reference and the normal water level (flood baseline).")
    if not ui.yes_no("  Is this a new site, or is the camera being re-aimed?", default=None):
        return StepResult("skip", "Same site and angle: kept what the unit learned there.", {"new_site": False})
    from tools import flood_baseline, gps_home  # paths only
    backup = os.path.join(ctx.session.path, "backup")
    files = [gps_home.HOME_PATH, flood_baseline.DEFAULT_STATE_PATH,
             os.path.join(REPO, "images", "registration_transform.json")]
    if not ctx.dry_run:
        os.makedirs(backup, exist_ok=True)
    for f in files:
        if os.path.exists(f):
            ctx.change(f"back up {os.path.relpath(f, REPO)}", fn=lambda f=f: shutil.copy2(f, backup))
    ok = all([
        ctx.change("forget the GPS home (it learns the new mount position)", [VENV_PY, "tools/gps_home.py", "--reset"]),
        ctx.change("forget the flood baseline (set again after the first capture)",
                   [VENV_PY, "tools/flood_baseline.py", "--reset"]),
        ctx.change("forget the camera orientation reference (adopted again at the first capture)",
                   [VENV_PY, "tools/registration_orientation.py", "--forget"], timeout=120),
    ])
    if not ok:
        return StepResult("fail", "Some of the old position's data could not be cleared (see above).", {"new_site": True})
    return StepResult("pass", "Cleared what the unit learned at its old position (backed up in this session).",
                      {"new_site": True})

# ── time zone (bench configuration and phase A; docs/TIME_SYNC.md) ─────────

#: Read back after a zone change, in a fresh process (it reads the new zone): the RTC
#: against the system clock, the armed alarms, and schedule.wpi's next slot
_ZONE_READBACK = r"""
import json, os, sys, time
from tools import recovery_boot as rb
from tools.ensure_next_wake import armed_startup
from tools.timezone_setting import report
now = time.time()
out = {"zone": report()}
try:
    out["rtc_offset_s"] = rb.rtc_now() - now
except Exception as e:  # noqa: BLE001
    out["rtc_offset_s"], out["rtc_error"] = None, str(e)
try:
    out["armed"] = armed_startup([rb.i2c_get(r) for r in rb.ALARM1_REGS], now)
    out["shutdown_armed"] = any(rb.i2c_get(r) for r in rb.ALARM2_REGS)
except Exception as e:  # noqa: BLE001 - i2cget errors and timeouts: reported, not a traceback
    out["armed"], out["shutdown_armed"], out["alarm_error"] = None, None, str(e)
try:
    with open(os.path.join(sys.argv[1], "schedule.wpi")) as f:
        sched = rb.parse_schedule(f.read())
    out["schedule"] = True
except OSError:
    sched, out["schedule"] = None, False
# The slot the re-arm chose: the first after its own time + 120 s (wittypi_control.REARM_MARGIN_S),
# not after now: the service restarts in between can take minutes, and a slot may start meanwhile
rearmed_at = float(sys.argv[2]) if len(sys.argv) > 2 else now
out["expected"] = rb.next_on_start(sched, rearmed_at + 120) if sched else None
print(json.dumps(out))
"""
#: The Python services read the zone when they start: restarted after a change
ZONE_RESTART_UNITS = ["lora_daemon.service", "segformer_daemon.service", "ticktalk.service",
                      "powerlog.service", "button.service"]
#: try-restart waits for ticktalk: TimeoutStopSec 60 + TimeoutStartSec 180 (config/ticktalk.service)
ZONE_RESTART_TIMEOUT_S = 300
#: The RTC and the system clock agree to within this after the rewrite
ZONE_RTC_TOLERANCE_S = 5
#: With the zone already right, an RTC this far off the clock, and near a whole number of
#: quarter hours (ZONE_QUARTER_S +- ZONE_QUARTER_SLACK_S), is still in an old zone: a change cut
#: short after timedatectl but before the RTC rewrite, from before the pending marker below.
#: Zones differ by quarter hours; ordinary RTC drift is seconds
ZONE_RTC_STALE_S = 10 * 60
ZONE_QUARTER_S = 15 * 60
ZONE_QUARTER_SLACK_S = 120
#: Written when a zone change starts and removed once it has passed: a rerun that finds it
#: finishes the change, wherever it was cut short (the services still on the old zone, say)
ZONE_PENDING = "zone_change_pending.json"


def _zone_pending_path() -> str:
    return os.path.join(REPO, "data", ZONE_PENDING)


def _wittypi_shell(commands: str) -> List[str]:
    """Run Witty Pi utilities.sh functions as pi (i2c group). utilities.sh calls i2cget from
    /usr/sbin, which isn't on pi's PATH."""
    return ["bash", "-c", f'PATH="$PATH:/usr/sbin:/sbin"; cd {shlex.quote(WITTYPI_DIR)} && '
                          f". ./utilities.sh >/dev/null 2>&1 && {commands}"]


def _zone_report(ctx: Context) -> Dict[str, Any]:
    from tools import timezone_setting as tz
    return tz.report(run=lambda argv, timeout=10: ctx.run(argv, timeout=timeout),
                     wanted_path=tz.WANTED_FILE, localtime=tz.LOCALTIME)


def _held() -> bool:
    return read_config().get("hold_awake") is True or os.path.exists(HOLD_FLAG)


def change_zone(ctx: Context, zone: str) -> StepResult:
    """The zone-change procedure, with the unit held (docs/TIME_SYNC.md). The RTC and the
    Witty Pi alarms are local time, so a new zone shifts every armed alarm: clear both
    alarms, set the zone, rewrite the RTC in it, rewrite (15 95) and re-arm the schedule,
    restart the services that cached the old zone, then read it all back."""
    ui = ctx.ui
    if not ctx.dry_run:
        try:
            os.makedirs(os.path.dirname(_zone_pending_path()), exist_ok=True)
            tmp = _zone_pending_path() + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"zone": zone, "started": time.time()}, f)
            os.replace(tmp, _zone_pending_path())
        except OSError as e:
            ui.say(f"  (could not note the change as pending: {e}; a rerun may not see it was cut short)")
    # The alarms first: once the RTC is rewritten in the new zone, an alarm set in the old
    # zone matches at a different moment, possibly in the next minutes (a shutdown mid-procedure)
    steps = [
        ctx.change("clear the Witty Pi's shutdown alarm (set in the old zone)",
                   _wittypi_shell("clear_shutdown_time"), timeout=30),
        ctx.change("clear the Witty Pi's startup alarm (set in the old zone)",
                   _wittypi_shell("clear_startup_time"), timeout=30),
    ]
    if not all(steps) and not ctx.dry_run:
        # An old-zone alarm still armed would fire at another moment once the RTC moves
        return StepResult("fail", "The Witty Pi's alarms could not be cleared (see above): the zone was not "
                                  "changed. Keep the unit held and repeat this step.", {"zone": zone})
    ok = ctx.change(f"set the system time zone to {zone}", ["sudo", "-n", "timedatectl", "set-timezone", zone],
                    privilege_hint=True)
    if not ok:
        return StepResult("fail", f"The time zone could not be set to {zone} (see above). The Witty Pi's alarms "
                                  "are cleared: keep the unit held and repeat this step.", {"zone": zone})
    # The system clock is UTC and stays right; the RTC holds local fields, now in the new zone
    steps.append(ctx.change("rewrite the Witty Pi's clock (RTC) in the new zone", _wittypi_shell("system_to_rtc"),
                            timeout=30))
    rearmed_at = time.time()          # Unix time: the same in either zone
    if os.path.exists(os.path.join(WITTYPI_DIR, "schedule.wpi")):
        from tools import schedule_control
        try:
            set_by_dashboard = schedule_control.current() is not None
        except Exception:  # noqa: BLE001 - no runtime config: a schedule.wpi installed by hand
            set_by_dashboard = False
        if set_by_dashboard:
            # Rewrites schedule.wpi when the UTC offset (or the sun window) changed
            steps.append(ctx.change("rewrite the dashboard's schedule for the new zone",
                                    [VENV_PY, os.path.join(REPO, "tools", "schedule_control.py"), "--refresh"]))
        rearmed_at = time.time()
        steps.append(ctx.change(
            "re-arm the startup alarm from schedule.wpi (the shutdown alarm stays clear while held)",
            [VENV_PY, "-c", "from tools.wittypi_control import rearm_schedule_unprivileged as r; "
                            f"import sys; sys.exit(0 if r(now={rearmed_at:.3f}) != '-' else 1)"]))
    else:
        ui.say("  No schedule.wpi (pre-deployment mode parks it): the alarms stay clear until the")
        ui.say("  schedule comes at field_setup's finish, in the new zone.")
    steps.append(ctx.change("restart the services that read the zone when they start",
                            ["sudo", "-n", "systemctl", "try-restart", *ZONE_RESTART_UNITS],
                            timeout=ZONE_RESTART_TIMEOUT_S, privilege_hint=True))
    vals: Dict[str, Any] = {"zone": zone, "changed": True}
    if ctx.dry_run:
        return StepResult("pass", f"(dry run) would set the time zone to {zone}.", vals)
    r = ctx.run([VENV_PY, "-c", _ZONE_READBACK, WITTYPI_DIR, f"{rearmed_at:.3f}"], timeout=60)
    try:
        back = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return StepResult("fail", "The zone was changed, but the clock and alarms could not be read back: "
                                  "check them by hand (docs/TIME_SYNC.md).", vals)
    vals["readback"] = back
    problems = []
    if (back.get("zone") or {}).get("zone") != zone:
        problems.append(f"the system zone reads {(back.get('zone') or {}).get('zone')}")
    off = back.get("rtc_offset_s")
    if off is None or abs(off) > ZONE_RTC_TOLERANCE_S:
        problems.append("the RTC " + (f"is {off:+.0f} s off the clock" if off is not None
                                      else f"could not be read ({back.get('rtc_error')})"))
    if back.get("schedule"):
        armed, expected = back.get("armed"), back.get("expected")
        shown = time.strftime("%Y-%m-%d %H:%M", time.gmtime(armed + 60 * back["zone"]["utc_offset_min"])) \
            if armed else "nothing"
        ui.say(f"  Startup alarm: {shown} (local, {zone})")
        if armed is None or expected is None or abs(armed - expected) > 1:
            problems.append("the startup alarm doesn't match schedule.wpi's next slot")
    elif back.get("armed") is not None:
        problems.append("a startup alarm is armed with no schedule.wpi")
    if back.get("shutdown_armed"):
        problems.append("a shutdown alarm is still armed")
    if any(ok is False for ok in steps) or problems:
        return StepResult("fail", f"Time zone set to {zone}, but: " + "; ".join(
            problems or ["a step failed (see above)"]) + ". Fix it before the unit leaves (docs/TIME_SYNC.md).", vals)
    try:
        os.unlink(_zone_pending_path())
    except OSError:
        pass
    return StepResult("pass", f"Time zone set to {zone}; RTC rewritten and alarms re-armed in it.", vals)


def _stale_rtc_offset(ctx: Context) -> Optional[float]:
    """The RTC's offset from the system clock when it looks like an old zone's (at least
    ZONE_RTC_STALE_S, and near a whole number of quarter hours), else None (also when it can't
    be read: the zone step then passes as before, and the clock checks elsewhere still see a
    wrong RTC or clock)."""
    r = ctx.run([VENV_PY, "-c", _ZONE_READBACK, WITTYPI_DIR], timeout=60)
    try:
        off = json.loads((r.stdout or "").strip().splitlines()[-1]).get("rtc_offset_s")
    except (IndexError, ValueError, AttributeError):
        return None
    if isinstance(off, bool) or not isinstance(off, (int, float)):
        return None
    quarters = round(off / ZONE_QUARTER_S)
    if abs(off) < ZONE_RTC_STALE_S or quarters == 0 or abs(off - quarters * ZONE_QUARTER_S) > ZONE_QUARTER_SLACK_S:
        return None
    return float(off)


def _zone_change_pending() -> Optional[str]:
    """The zone of a change that started and didn't pass, or None."""
    try:
        with open(_zone_pending_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    zone = data.get("zone") if isinstance(data, dict) else None
    return zone if isinstance(zone, str) and zone else "an unknown zone"


def step_timezone(ctx: Context, zone: Optional[str] = None) -> StepResult:
    """Set this unit's time zone (field_setup.py --step timezone, unit held): records the
    wanted zone and, when the system zone differs (or a change was cut short), runs the
    zone-change procedure. zone: already chosen (phase A), so not asked again."""
    from tools import timezone_setting as tz
    ui = ctx.ui
    if not _held() and not ctx.dry_run:     # a dry run changes nothing (and its start step holds nothing)
        return StepResult("fail", "The unit isn't held awake, and changing the zone moves its Witty Pi alarms. "
                                  "Hold it first (hold_awake true, as in bench mode), then repeat.", {})
    r = _zone_report(ctx)
    ui.say(f"  Time zone now: {tz.describe(r)}")
    if zone is None:
        zone = ui.ask("  Time zone for this unit's site (IANA name)", default=r["wanted"] or tz.DEFAULT_ZONE).strip()
    if not tz.known_zone(zone, tz.ZONEINFO):
        return StepResult("fail", f"'{zone}' is not a time zone on this unit (e.g. {tz.DEFAULT_ZONE}).", {})
    if r["wanted"] != zone:
        ok = ctx.change(f"record {zone} as this unit's time zone ({tz.WANTED_FILE})",
                        ["sudo", "-n", "sh", "-c", 'mkdir -p "$(dirname "$2")" && printf "%s\\n" "$1" > "$2"',
                         "_", zone, tz.WANTED_FILE], before=r["wanted"], privilege_hint=True)
        if not ok:
            return StepResult("fail", "The wanted time zone could not be recorded (see above).", {"zone": zone})
    if r["zone"] == zone:
        pending = _zone_change_pending()
        off = None if pending else _stale_rtc_offset(ctx)
        if pending is None and off is None:
            return StepResult("pass", f"The unit is in {zone}, as wanted.", {"zone": zone, "changed": False})
        # The zone is right but the change behind it didn't finish: it stopped after timedatectl
        # (a failed step, or the session dropped), and a plain rerun saw the zone match
        if pending:
            ui.say(f"  The system zone is {zone}, but a change to {pending} started and didn't finish: the")
            ui.say("  Witty Pi's clock, its alarms or the services may still be on the old zone.")
            why = f"a change to {pending} didn't finish"
        else:
            ui.say(f"  The system zone is {zone}, but the Witty Pi's clock is {off / 3600:+.2f} h off the system")
            ui.say("  clock: an earlier zone change was probably cut short before the clock was rewritten.")
            why = f"the Witty Pi's clock is {off / 3600:+.2f} h off (still in an old zone)"
        if not ui.yes_no(f"  Finish it now (rewrite the Witty Pi's clock in {zone}, re-arm its alarms)?",
                         default=True):
            return StepResult("fail", f"The zone change isn't finished: {why}, so the unit may wake at the wrong "
                                      "hours. Repeat this step to finish it.",
                              {"zone": zone, "rtc_offset_s": off, "pending": pending})
        return change_zone(ctx, zone)
    ui.say(f"  The system zone is {r['zone'] or 'unknown'}. Changing it rewrites the Witty Pi's clock and")
    ui.say("  clears and re-arms its alarms, which are kept in local time.")
    if not ui.yes_no(f"  Change the system time zone to {zone} now?", default=True):
        return StepResult("fail", f"The unit's zone ({r['zone']}) differs from its site's ({zone}): it would wake "
                                  "at the wrong hours. Repeat this step to change it.", {"zone": zone})
    return change_zone(ctx, zone)


def step_timezone_check(ctx: Context) -> StepResult:
    """Phase A: nothing to ask when the unit is already in its wanted zone."""
    from tools import timezone_setting as tz
    r = _zone_report(ctx)
    if not r["match"]:
        return step_timezone(ctx)
    if _zone_change_pending() is None and _stale_rtc_offset(ctx) is None:
        ctx.ui.say(f"  Time zone: {tz.describe(r)}")
        return StepResult("pass", f"The unit is in {r['zone']}, as wanted.", {"zone": r["zone"], "changed": False})
    return step_timezone(ctx, zone=r["zone"])    # a change cut short: finish it, without asking the zone again


def step_wiggle(ctx: Context) -> StepResult:
    """A bench check before the trip (field_setup.py --step wiggle): the power wiring
    holds while the box is handled. Not part of the site sequence."""
    ui = ctx.ui
    # It doesn't run start, which holds the unit: one on its schedule could power off
    # in the middle of the 60 s and be taken for a wiring fault
    if read_config().get("hold_awake") is not True and not os.path.exists(HOLD_FLAG):
        return StepResult("fail", "The unit isn't held awake, so it may power off during the test. Hold it "
                                  "first (hold_awake true, as in bench mode), then repeat.", {})
    ui.say("  This checks the power wiring while you can still handle the box.")
    ui.say(f"  For {WIGGLE_S} seconds: gently tug the power cable at the Witty Pi, nudge the")
    ui.say("  mDot wiring, and tilt the box a few times. The unit must not restart or dip.")
    ui.pause("  Press Enter, then start.")
    start_restarts, start_t = restarts_logged(), throttled(ctx)
    low, readings = None, 0
    end = time.monotonic() + WIGGLE_S
    while time.monotonic() < end:
        v = witty_vout(ctx)
        if v is not None:
            readings += 1
            low = v if low is None else min(low, v)
        t = throttled(ctx)
        if t is not None and start_t is not None and (t & 0x1 or (t & 0x10000 and not start_t & 0x10000)):
            return StepResult("fail", f"The supply dipped during the test ({describe_throttled(t)}): "
                                      "a loose or thin power connection. Fix it and repeat.", {})
        ui.say(f"  {int(end - time.monotonic()):3d} s left   output {v if v is not None else '?'} V")
        time.sleep(2)
    if restarts_logged() != start_restarts:
        return StepResult("fail", "The Witty Pi logged a restart during the test: check the power wiring.", {})
    vals = {"wiggle_min_vout": low}
    if low is not None and low < MIN_VOUT:
        return StepResult("fail", f"The output fell to {low:.2f} V (needs {MIN_VOUT} V or more): check the "
                                  "battery and the power cable.", vals)
    if not readings:
        return StepResult("warn", "No restart or dip seen, but the output voltage could not be read.", vals)
    return StepResult("pass", f"No restart or dip; the output stayed at {low:.2f} V or more.", vals)


def _imu_log_check(ctx: Context, seconds: int = 60) -> Optional[Dict[str, int]]:
    """Run the IMU log for a while; the last cal= reading as {sys, gyro, accel, mag}."""
    r = ctx.tool("bno055_calibration.py", "--mode", "log", *unit_config_args(), timeout=seconds)
    found = re.findall(r"cal=(\d)/(\d)/(\d)/(\d)", r.stdout or "")
    if not found:
        return None
    s, g, a, m = (int(x) for x in found[-1])
    return {"sys": s, "gyro": g, "accel": a, "mag": m}


def imu_calibration_file() -> str:
    """Where bno055_calibration.py keeps the IMU offsets (the unit config may say)."""
    args = unit_config_args()
    if args:
        try:
            with open(args[1]) as f:
                name = json.load(f).get("imu_calibration_file")
            if name:
                return name if os.path.isabs(name) else os.path.join(REPO, name)
        except (OSError, ValueError):
            pass
    return os.path.join(REPO, "bno055_calibration.json")


def step_magnetometer(ctx: Context) -> StepResult:
    ui = ctx.ui
    calib = imu_calibration_file()
    if not os.path.exists(calib):
        return StepResult("fail", "This unit's IMU has never been calibrated: the gyroscope and accelerometer "
                                  "are calibrated at the bench before the trip (FIELD_DEPLOYMENT_GUIDE.md 1.7, "
                                  f"tools/bno055_calibration.py), and {os.path.basename(calib)} is missing. "
                                  "Without it the compass calibration can't be kept.", {})
    ui.say("  Calibrate the compass (magnetometer) before the unit is fixed in place: the")
    ui.say("  pole, brackets and screws spoil it, and the box must turn freely.")
    if not ui.yes_no("  Is the unit still loose (not yet tightened or fixed on its mount)?", default=True):
        return StepResult("skip", "Skipped: the unit is already fixed in place, where the compass can't be "
                                  "calibrated. It keeps its earlier compass calibration; calibrate it at the "
                                  "next visit, before tightening the mount.", {"magnetometer": "secured"})
    ui.say("  Calibrate it now, before tightening anything.")
    ui.say("  Stand at least 10 m from vehicles, the pole, fences and cables, with the box")
    ui.say("  closed as it will be deployed. The tool will ask you to move it in a slow")
    ui.say("  figure-eight; keep going for 30 s after it shows mag=3.")
    ui.pause("  Press Enter when you are at a clear spot.")
    if ctx.dry_run:
        ui.say("  (dry run) would run the compass calibration (it saves new compass offsets)")
    else:
        r = ctx.tool("bno055_calibration.py", "--mode", "calibrate", "--stages", "mag", *unit_config_args(),
                     timeout=900, interactive=True)
        ctx.session.data["changes"].append({"at": _now(), "what": "calibrate the magnetometer",
                                            "ok": r.returncode == 0, "dry_run": False})
        ctx.session.save()
        if r.returncode != 0:
            return StepResult("fail", "The compass calibration did not finish. Repeat it at a clear spot.", {})
    ui.say("  Checking it for a minute: keep the box still, then turn it slowly.")
    cal = _imu_log_check(ctx)
    if cal is None:
        return StepResult("warn", "Could not read the IMU calibration status to check it.", {})
    vals = {"imu_cal": cal}
    good = cal["mag"] == 3 and cal["sys"] == 3 and cal["gyro"] == 3 and cal["accel"] >= 2
    msg = f"IMU calibration sys={cal['sys']} gyro={cal['gyro']} accel={cal['accel']} mag={cal['mag']}"
    if good:
        return StepResult("pass", msg + " (good).", vals)
    return StepResult("warn", msg + ": should be 3/3/3/3 (accel 2 is OK). Repeat the figure-eight if mag < 3.", vals)


def step_coverage(ctx: Context) -> StepResult:
    ui = ctx.ui
    ui.say("  Hold the unit where it will be mounted, about as high, so you don't mount it")
    ui.say("  somewhere without a signal.")
    ui.pause("  Press Enter when you are there.")
    lora = lora_assess(ctx, probe_mdot=True)
    ui.say(f"  LoRa: {'healthy' if lora.get('healthy') else 'not healthy'}"
           f"  margin {lora.get('margin_db', '?')} dB, gateways {lora.get('gateways', '?')}"
           + (f" ({lora.get('reason')})" if not lora.get("healthy") and lora.get("reason") else ""))
    seen = visible_networks(ctx)
    wifi = {}
    for p in site_profiles(ctx):
        ssid = ssid_of(ctx, p)
        wifi[p] = seen.get(ssid)
        ui.say(f"  Site Wi-Fi '{p}': " + (f"seen, signal {seen[ssid]}%" if ssid in seen else "not seen"))
    vals = {"coverage_lora": lora, "coverage_wifi": wifi}
    fallback = ("the unit will rely on cellular" if cellular_profile(read_config()) else
                "this unit is Wi-Fi only (no cellular), so it would have no way to send data from here")
    if lora.get("healthy"):
        return StepResult("pass", "LoRa reaches a gateway from here.", vals)
    if lora.get("mdot_answers") is False:
        return StepResult("warn", "Can't reach the LoRa transceiver (mDot), so LoRa wasn't tested here: "
                                  + MDOT_SILENT_HELP + "."
                                  + (" The site Wi-Fi is seen." if any(v for v in wifi.values()) else
                                     f" No known Wi-Fi is good here either: {fallback}."),
                          vals)
    if any(v for v in wifi.values()):
        return StepResult("warn", "LoRa is weak here; the unit will send over the site Wi-Fi instead. "
                                  "A higher or more open spot may help LoRa.", vals)
    return StepResult("warn", "Neither LoRa nor a known Wi-Fi network is good here. Try another spot; "
                              f"otherwise {fallback}.", vals)


# ── B. mounting ─────────────────────────────────────────────────────────────

def step_mount(ctx: Context) -> StepResult:
    ui = ctx.ui
    ui.say("  Mount the unit rigidly: it must not sway or turn. Aim the camera at the area")
    ui.say("  to monitor. Don't seal the case yet.")
    # Power at the mount checks against this: a restart while the unit is handled and
    # mounted is a power fault. Taken here, not at start, so a deliberate power-off
    # between visits (a session resumed another day) isn't taken for one.
    ctx.session.values["mount_boot_id"] = boot_id()
    ctx.session.values["restarts_before_mount"] = restarts_logged()
    ctx.session.values.pop("stopped_after_mount", None)     # a stop before this doesn't count
    ctx.session.save()
    ui.pause("  Press Enter when it is fixed in place.")
    site: Dict[str, Any] = {}
    site["mount_height_m"] = ui.number("  Mount height above the water or ground, in meters:", 0.1, 50)
    site["compass_heading_deg"] = ui.number("  Phone compass heading the camera faces, in degrees:", 0, 360,
                                            allow_blank=True)
    site["pole"] = ui.ask("  What is it mounted on (wood post, metal pole, wall...)?")
    site["magnetic_sources"] = ui.ask("  Any metal or cables close by? (Enter for none)")
    if ui.yes_no("  Do you have an RTK position for the camera?", default=False):
        site["camera_lat"] = ui.number("    Camera latitude (decimal degrees):", -90, 90)
        site["camera_lon"] = ui.number("    Camera longitude (decimal degrees):", -180, 180)
        site["camera_alt_m"] = ui.number("    Camera altitude (m):", -500, 9000, allow_blank=True)
    ui.say("  These stay on the unit, in this session's folder.")
    ok = ctx.change("start a new pose reference (the next 3 steady captures become it)",
                    [VENV_PY, "tools/pose_monitor.py", "--reset"])
    if not ok:
        return StepResult("fail", "Could not reset the pose reference (see above).", {"site": site})
    return StepResult("pass", "Mount recorded.", {"site": site})


# ── C. at the final position ────────────────────────────────────────────────

# The cellular check (tools/cellular_mtu_check.py): a detached job, as root, takes Wi-Fi
# off, starts cellular from cold, finds the largest link MTU at which Tailscale's
# relay connection carries 256 KiB each way, and waits for the operator's confirm
# over SSH from a laptop. This session drops while it runs; a rerun shows the result.

def unit_tailnet_name(ctx: "Context") -> str:
    """The unit's tailnet name (for the laptop's ssh command), or its host name."""
    r = ctx.run(["tailscale", "status", "--json"], timeout=20)
    try:
        name = (json.loads(r.stdout or "{}").get("Self") or {}).get("DNSName") or ""
    except ValueError:
        name = ""
    return name.rstrip(".") or socket.gethostname()


def mtu_confirm_command(host: str, nonce: str) -> str:
    """What the operator runs on the laptop: a status check that sends nothing; once
    the unit is ready, 256 KiB each way with the one-time code; then a report of how
    many bytes came back, which the unit needs to count the confirm."""
    from tools.cellular_mtu_check import MTU_CHECK_BYTES
    tool = f"{VENV_PY} {os.path.join(REPO, 'tools', 'cellular_mtu_check.py')}"
    return (f"ssh pi@{host} '{tool} status' && n=$(head -c {MTU_CHECK_BYTES} /dev/urandom | "
            f"ssh pi@{host} '{tool} confirm {nonce}' | wc -c) && ssh pi@{host} \"{tool} received {nonce} $n\"")


def _say_confirm_steps(ui, command: str) -> None:
    ui.say("  When this session drops, wait about 5 minutes, then run this in bash or zsh on your laptop (it")
    ui.say("  must reach the unit over the internet, not over the unit's own Wi-Fi; a phone hotspot is fine):")
    ui.say("")
    ui.say("    " + command)
    ui.say("")
    ui.say("  While the unit is still checking it prints 'not ready yet': run it again every minute until it")
    ui.say("  prints 'ready' and then 'Done'. The unit waits up to 5 minutes once it is ready. Its Wi-Fi")
    ui.say("  comes back by itself within 20 minutes; then run field_setup.py again to see the result.")


def _mtu_job_running(ctx: "Context", unit: str) -> bool:
    """True while the job's unit runs; also when systemctl gave no answer (a timeout),
    so a slow answer isn't taken for a job that ended."""
    r = ctx.run(["systemctl", "is-active", unit], timeout=15)
    state = (r.stdout or "").strip()
    return not state or state in ("active", "activating", "deactivating", "reloading")


def _cellular_mtu_test(ctx: "Context", conn: str) -> Optional[Dict[str, Any]]:
    """Start the cellular check (or show the one started earlier); its result, or None
    if it wasn't started."""
    from tools import cellular_mtu_check as mtu
    ui = ctx.ui
    job = os.path.join(ctx.session.path, "mtu_check")
    unit = ctx.session.values.get("mtu_job_unit") or ""
    if not ctx.dry_run and unit:
        if _mtu_job_running(ctx, unit) and not os.path.exists(mtu.result_path(unit)):
            ui.say("  Cellular check: the check started earlier is still running; waiting for it.")
            if ctx.session.values.get("mtu_confirm_command"):
                _say_confirm_steps(ui, ctx.session.values["mtu_confirm_command"])
        res = wait_mtu_result(ctx, unit)
        stuck = bool(res and res.get("no_result"))
        if not ui.yes_no("  Check cellular again? (this drops your connection again for up to 20 minutes)",
                         default=stuck):
            return res
    ui.say("  The cellular check runs from a background job, because it turns the unit's Wi-Fi off: it")
    ui.say("  starts cellular as a scheduled wake does, finds the largest packet size the cellular path")
    ui.say("  carries for remote access, and then needs one SSH session from your laptop to confirm it.")
    ui.say("  This session will drop. Wi-Fi comes back within 20 minutes. It uses about 4 MB of the SIM's data.")
    ui.say("  You need a laptop that may SSH to the unit (a tailnet admin). Before starting, run")
    host = unit_tailnet_name(ctx)
    ui.say(f"    ssh pi@{host} true")
    ui.say("  on it and approve the login in the browser if asked, so the confirm later doesn't wait for that.")
    if not ui.yes_no("  Start the cellular check?", default=True):
        return None
    if ctx.dry_run:
        ui.say("  (dry run) would start the background cellular check")
        return None
    os.makedirs(job, exist_ok=True)
    nonce = secrets.token_hex(8)
    with open(os.path.join(job, "job.json"), "w") as f:
        json.dump({"conn": conn, "setup": ctx.session.values.get("setup_connection") or "",
                   "nonce_hash": mtu.nonce_hash(nonce)}, f)
    unit = f"field-setup-mtu-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"
    command = mtu_confirm_command(host, nonce)
    ctx.session.values["mtu_job_unit"] = unit
    ctx.session.values["mtu_confirm_command"] = command
    ctx.session.save()
    _say_confirm_steps(ui, command)
    if not ctx.change(f"start the background cellular check ({unit})",
                      ["sudo", "systemd-run", f"--unit={unit}", "-p", f"RuntimeMaxSec={mtu.JOB_KILL_S}",
                       "-p", f"TimeoutStopSec={mtu.JOB_STOP_S}", "-p", f"Environment=WATERCAM_REPO={REPO}",
                       "--collect", VENV_PY, os.path.join(TOOLS_DIR, "cellular_mtu_check.py"), "job", job, unit]):
        ctx.session.values.pop("mtu_job_unit", None)
        ctx.session.save()
        return {"error": "the background check couldn't be started"}
    return wait_mtu_result(ctx, unit)


def wait_mtu_result(ctx: "Context", unit: str) -> Optional[Dict[str, Any]]:
    """The job's result once it is written; a result with no_result if the job ended
    without one (killed, or the unit lost power); None if it is still running."""
    from tools.cellular_mtu_check import JOB_KILL_S, JOB_STOP_S, result_path
    path = result_path(unit)
    end = time.monotonic() + JOB_KILL_S + JOB_STOP_S + 60
    while True:
        if os.path.exists(path):
            try:
                with open(path) as f:
                    return json.load(f)
            except ValueError:
                return {"error": "the check's result couldn't be read"}
        if not _mtu_job_running(ctx, unit):
            if os.path.exists(path):
                continue
            return {"error": "the check ended without a result (it was killed, or the unit lost power)",
                    "no_result": True}
        if time.monotonic() >= end:
            break
        time.sleep(5)
    ctx.ui.say("  Cellular check: no result yet. Run field_setup.py again later to see it.")
    return None


def _apply_mtu_result(ctx: "Context", conn: str, res: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """Save what the check found to the cellular profile (cellular_mtu_check.decide);
    (status, message)."""
    from tools.cellular_mtu_check import decide
    ui = ctx.ui
    current = (ctx.run(["nmcli", "-g", "gsm.mtu", "connection", "show", conn], timeout=15).stdout or "").strip()
    status, size, msg = decide(res, current)
    ui.say(f"  Cellular MTU: {msg}.")
    restore = (res or {}).get("restore") or {}
    if res and not restore.get("setup_restored", True):
        ui.say(f"  Warning: the check couldn't reconnect to '{res.get('setup')}' afterwards.")
    if size and str(size) != current:
        if not ctx.change(f"set '{conn}' MTU to {size}",
                          ["sudo", "-n", "nmcli", "connection", "modify", conn, "gsm.mtu", str(size)],
                          before=current or None, privilege_hint=True):
            return "fail", f"{msg}, but the profile couldn't be changed"
    return status, msg


def _lora_rejoin_and_check(ctx: Context, results: Dict[str, Any]) -> None:
    """The rejoin, if wanted, then three link checks 15 s apart (results: lora_healthy,
    lora_checks)."""
    ui = ctx.ui
    # A rerun after the Wi-Fi test dropped the session: the rejoin was already done
    rejoined = ctx.session.values.get("lora_rejoined")
    if rejoined:
        ui.say("  LoRa was already rejoined in this session.")
    if not ui.yes_no("  Rejoin the LoRa network now? (recommended after a move)", default=not rejoined):
        ui.say("  Not rejoining: checking the link as it is now.")
    else:
        ctx.change("stop the LoRa service for the rejoin", ["sudo", "systemctl", "stop", "lora_daemon"])
        ctx.change("check the mDot's sub-band and rejoin", [VENV_PY, "tools/mdot_subband.py", "--rejoin"],
                   timeout=240)
        ctx.change("start the LoRa service again", ["sudo", "systemctl", "start", "lora_daemon"])
        if not ctx.dry_run:
            ctx.session.values["lora_rejoined"] = True
            ctx.session.save()
        if not ctx.dry_run:
            time.sleep(10)
    checks = []
    for i in range(3):
        a = lora_assess(ctx)
        checks.append(a)
        ui.say(f"  LoRa check {i + 1}/3: {'healthy' if a.get('healthy') else 'not healthy'}, "
               f"margin {a.get('margin_db', '?')} dB, gateways {a.get('gateways', '?')}")
        if i < 2 and not ctx.dry_run:
            time.sleep(15)
    good = [a for a in checks if a.get("healthy") and (a.get("margin_db") or 0) >= MIN_LORA_MARGIN_DB]
    results["lora_healthy"] = len(good) >= 2
    results["lora_checks"] = checks


def step_connectivity(ctx: Context) -> StepResult:
    ui, cfg = ctx.ui, read_config()
    results: Dict[str, Any] = {}

    ui.say("  LoRa: the right sub-band and a fresh join from the final position.")
    mdot = mdot_answers(ctx)
    results["mdot_answers"] = mdot
    if mdot is False:
        # Neither a rejoin nor a link check can work: don't ask, and don't spend 45 s on checks
        ui.say("  LoRa: can't reach the LoRa transceiver (mDot): it doesn't answer. Skipping the")
        ui.say("  rejoin and the LoRa checks; " + MDOT_SILENT_HELP + ".")
        results["lora_healthy"], results["lora_checks"] = False, []
    else:
        _lora_rejoin_and_check(ctx, results)

    results["wifi"] = _site_wifi_test(ctx)

    conn = cellular_profile(cfg)
    mtu_check: Optional[Tuple[str, str]] = None
    if not conn:
        ui.say("  Cellular: this unit is set to Wi-Fi only (ip_upload.cellular_connection is empty); skipped.")
    elif ui.yes_no("  Check cellular and its MTU now? Required before leaving a unit that uses cellular.",
                   default=True):
        res = _cellular_mtu_test(ctx, conn)
        if res is None:
            results["cellular"] = None
            mtu_check = ("warn", "not checked: cellular and remote access over it are untested")
        else:
            if "server_ok" in res:
                results["cellular"] = bool(res["server_ok"])
                ui.say(f"  Cellular: {'reaches the server' if results['cellular'] else 'did not reach the server'}.")
            else:
                results["cellular"] = None
                ui.say("  Cellular: not tested (the check stopped before it).")
            mtu_check = _apply_mtu_result(ctx, conn, res)
        results["cellular_mtu"] = {"status": mtu_check[0], "message": mtu_check[1]}
    else:
        mtu_check = ("warn", "not checked: cellular and remote access over it are untested")
        results["cellular_mtu"] = {"status": mtu_check[0], "message": mtu_check[1]}

    paths = [n for n, ok in (("LoRa", results["lora_healthy"]), ("site Wi-Fi", (results["wifi"] or {}).get("ok")),
                             ("cellular", results.get("cellular"))) if ok]
    vals = {"connectivity": results}
    silent = mdot is False
    if not paths and not ctx.dry_run:
        status, message = "fail", "No way to send data from here works. " + (
            "The LoRa transceiver (mDot) doesn't answer: " + MDOT_SILENT_HELP + "."
            if silent else "Check the antennas and the spot.")
    elif silent and not ctx.dry_run:
        status, message = "warn", (f"Can't reach the LoRa transceiver (mDot): {MDOT_SILENT_HELP}. "
                                   f"Until then the unit sends over {', '.join(paths)}.")
    elif not results["lora_healthy"] and not ctx.dry_run:
        status, message = "warn", f"LoRa is weak here; the unit will mostly use {', '.join(paths)}."
    else:
        status, message = "pass", "Working: " + (", ".join(paths) or "(dry run)") + "."
    # The cellular MTU check counts too: a unit that uses cellular is only done when it passed
    if mtu_check and not ctx.dry_run:
        rank = {"pass": 0, "warn": 1, "fail": 2}
        if rank[mtu_check[0]] > rank[status]:
            status = mtu_check[0]
        message += f" Cellular MTU: {mtu_check[1]}."
    return StepResult(status, message, vals)


def _site_wifi_test(ctx: Context) -> Optional[Dict[str, Any]]:
    ui = ctx.ui
    sites = site_profiles(ctx)
    setup = ctx.session.values.get("setup_connection")
    if not sites:
        ui.say("  Site Wi-Fi: none configured on this unit; skipped.")
        return None
    site = sites[0]
    if len(sites) > 1:
        for i, p in enumerate(sites, 1):
            ui.say(f"    {i}. {p}")
        site = sites[int(ui.number("  Which one is the site's Wi-Fi? Number:", 1, len(sites))) - 1]
    if not setup or site in active_wifi(ctx):
        ui.say(f"  Site Wi-Fi: already connected to '{site}', checking it in place.")
        from tools import transmit_ip
        ok = transmit_ip.IPTransmitter().is_reachable()
        ui.say(f"  Site Wi-Fi: {'reaches the server' if ok else 'does NOT reach the server'}.")
        return {"site": site, "ok": ok, "in_place": True}
    job = os.path.join(ctx.session.path, "wifi_test")
    # Rerun after the test dropped this session: show that test's result (or wait for
    # it) instead of starting another one and dropping the session again
    if not ctx.dry_run and os.path.exists(os.path.join(job, "job.json")):
        if not os.path.exists(os.path.join(job, "result.json")):
            ui.say("  Site Wi-Fi: the test started earlier is still running; waiting for it.")
            return wait_wifi_result(ctx, job)
        res = wait_wifi_result(ctx, job)
        if not ui.yes_no("  Test the site Wi-Fi again? (this drops your connection again)", default=False):
            return res
    ui.say(f"  Site Wi-Fi: '{site}' is tested from a background job, because switching to it")
    ui.say(f"  cuts this connection: it leaves '{setup}', tries '{site}' and the server,")
    ui.say(f"  then comes back to '{setup}', usually within 2 minutes (at most about 6).")
    ui.say("  If this session drops, reconnect and run field_setup.py again: it shows the result.")
    if not ui.yes_no("  Start the test?", default=True):
        return None
    if ctx.dry_run:
        ui.say("  (dry run) would start the background Wi-Fi test")
        return None
    os.makedirs(job, exist_ok=True)
    for f in ("result.json",):
        try:
            os.remove(os.path.join(job, f))
        except FileNotFoundError:
            pass
    with open(os.path.join(job, "job.json"), "w") as f:
        json.dump({"setup": setup, "site": site}, f)
    hand_to_pi(ctx.session.path)            # the job runs as pi
    unit = f"field-setup-wifi-{time.strftime('%H%M%S')}"
    ctx.change(f"start the background Wi-Fi test ({unit})",
               ["sudo", "systemd-run", f"--unit={unit}", "-p", "User=pi", "-p", f"RuntimeMaxSec={WIFI_TEST_KILL_S}",
                "-p", f"Environment=WATERCAM_REPO={REPO}", "--collect", VENV_PY,
                os.path.join(TOOLS_DIR, "field_setup.py"), "--wifi-test-job", job])
    return wait_wifi_result(ctx, job)


def wait_wifi_result(ctx: Context, job: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(job, "result.json")
    end = time.monotonic() + WIFI_TEST_MAX_S + 60
    while time.monotonic() < end:
        if os.path.exists(path):
            with open(path) as f:
                res = json.load(f)
            ctx.ui.say(f"  Site Wi-Fi '{res.get('site')}': "
                       + ("reaches the server" if res.get("ok") else f"did NOT reach the server ({res.get('reason')})")
                       + (f", signal {res['signal']}%" if res.get("signal") is not None else "")
                       + ("" if res.get("setup_restored") else f"; WARNING: could not reconnect to '{res.get('setup')}'"))
            return res
        time.sleep(3)
    ctx.ui.say("  Site Wi-Fi: no result yet. Run field_setup.py again later to see it.")
    return None


def wifi_test_job(job: str) -> int:
    """The background job (field_setup.py --wifi-test-job DIR): leave the setup
    network, try the site's, then always go back to the setup network."""
    with open(os.path.join(job, "job.json")) as f:
        spec = json.load(f)
    setup, site = spec["setup"], spec["site"]
    res: Dict[str, Any] = {"site": site, "setup": setup, "ok": False, "started": _now()}

    def nmcli(*args, timeout=60):
        try:
            return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            return subprocess.CompletedProcess(args, 1, "", str(e))
    try:
        time.sleep(3)                       # let the interactive session print its notice
        nmcli("connection", "down", setup, timeout=20)
        up = nmcli("--wait", "45", "connection", "up", site, timeout=60)
        if up.returncode != 0:
            res["reason"] = (up.stderr or up.stdout).strip()[-200:] or "could not connect"
        else:
            sig = nmcli("-t", "-f", "IN-USE,SIGNAL", "device", "wifi", timeout=20).stdout or ""
            for line in sig.splitlines():
                if line.startswith("*:"):
                    try:
                        res["signal"] = int(line.split(":")[1])
                    except ValueError:
                        pass
            from tools import transmit_ip
            tx = transmit_ip.IPTransmitter()
            res["ok"] = tx.wait_reachable(40)
            if not res["ok"]:
                res["reason"] = "connected, but the server could not be reached"
    except Exception as e:  # noqa: BLE001 - recorded, then the setup network comes back
        res["reason"] = f"test failed: {e}"
    finally:
        restored = False
        for _ in range(3):
            if nmcli("--wait", "45", "connection", "up", setup, timeout=60).returncode == 0:
                restored = True
                break
            time.sleep(5)
        res["setup_restored"] = restored
        res["finished"] = _now()
        tmp = os.path.join(job, "result.json.tmp")
        with open(tmp, "w") as f:
            json.dump(res, f, indent=2)
        os.replace(tmp, os.path.join(job, "result.json"))
    return 0 if res["ok"] else 1


def step_power_mount(ctx: Context) -> StepResult:
    t = throttled(ctx)
    v = witty_vout(ctx)
    before = ctx.session.values.get("restarts_before_mount")
    restarted = before is not None and restarts_logged() > before
    ctx.ui.say(f"  Power flags: {describe_throttled(t)}; output {v if v is not None else '?'} V")
    vals = {"vout_at_mount": v, "throttled_at_mount": t}
    started = ctx.session.values.get("mount_boot_id") or ctx.session.values.get("wiggle_boot_id")
    if restarted or started not in (None, boot_id()):
        stop = ctx.session.values.get("stopped_after_mount") or {}
        # Only stops after mounting are recorded: in the mount's boot, or chained from an
        # earlier one across the single restart it allowed (field_setup.py's stop path)
        if (started is not None and stop.get("boot") not in (None, "", boot_id())
                and stop.get("restarts") is not None
                and restarts_logged() - stop["restarts"] == 1):     # 0 or less: the log was reset
            # Setup was stopped (q) after mounting, and the unit has
            # started once since: that may be the power-off the stop message suggests,
            # which can't be told from a wiring fault
            return StepResult("warn", "The unit restarted once since setup was stopped after mounting. If you "
                                      "switched it off, that was it. If you didn't, treat this as a loose power "
                                      "connection. Either way, tug the power cable gently and watch for a "
                                      "restart before sealing the case.", vals)
        return StepResult("fail", "The unit restarted while it was being mounted: check the power wiring "
                                  "before sealing the case.", vals)
    if t and t & 0x1:
        return StepResult("fail", "The supply is under-voltage now: check the battery and the cable.", vals)
    if v is not None and v < MIN_VOUT:
        return StepResult("fail", f"The output is {v:.2f} V (needs {MIN_VOUT} V or more).", vals)
    return StepResult("pass", "Power is good at the mount.", vals)


def step_heading(ctx: Context) -> StepResult:
    ui = ctx.ui
    site = ctx.session.values.get("site") or {}
    if site.get("camera_lat") is None:
        return StepResult("skip", "No RTK camera position: the mount heading isn't calibrated, so the pose "
                                  "stays provisional until a visit with RTK.", {"pose": "provisional"})
    ui.say("  Pick a surveyed point near the center of the camera's view.")
    lat = ui.number("  Its latitude (Enter to skip this step):", -90, 90, allow_blank=True)
    if lat is None:
        return StepResult("skip", "Skipped: the pose stays provisional.", {"pose": "provisional"})
    lon = ui.number("  Its longitude:", -180, 180)
    b = bearing_deg(site["camera_lat"], site["camera_lon"], lat, lon)
    ui.say(f"  True bearing from the camera to it: {b:.2f} degrees.")
    if ctx.dry_run:
        ui.say(f"  (dry run) would calibrate the mount heading to {b:.2f} degrees and save the correction")
        return StepResult("pass", "(dry run)", {"known_bearing_deg": b})
    r = ctx.tool("bno055_calibration.py", "--mode", "mount", "--known-bearing", f"{b:.2f}", "--save-correction",
                 *unit_config_args(), timeout=600, interactive=True)
    ctx.session.data["changes"].append({"at": _now(), "what": f"save the mount heading correction ({b:.2f} deg)",
                                        "ok": r.returncode == 0, "dry_run": False})
    ctx.session.save()
    if r.returncode != 0:
        return StepResult("fail", "The mount heading calibration did not finish.", {"known_bearing_deg": b})
    v = ctx.tool("bno055_calibration.py", "--mode", "validate", *unit_config_args(), timeout=300, interactive=True)
    if v.returncode != 0:
        return StepResult("warn", "Saved, but the check afterwards failed: repeat this step.", {"known_bearing_deg": b})
    return StepResult("pass", "Mount heading calibrated.", {"known_bearing_deg": b, "pose": "rtk"})


def step_reference_photo(ctx: Context) -> StepResult:
    ui = ctx.ui
    ui.say("  A full-size photo from the camera, as it is aimed now. The dashboard draws the")
    ui.say("  water maps on it through the camera's lens calibration.")
    if (ctx.run(["systemctl", "is-active", "ticktalk"], timeout=10).stdout or "").strip() == "active":
        return StepResult("fail", "The capture service is running and using the camera; run step 0 again.", {})
    path = os.path.join(ctx.session.path, "reference.jpg")
    # Taken the way the capture pipeline takes its NIR-OFF frame (IR-cut filter IN, the
    # same camera setup, exposure and white balance locked after a warmup): rpicam-still
    # with auto exposure gave nearly white photos on some units (#357).
    r = ctx.tool("take_reference_photo.py", path, timeout=90)
    if r.returncode != 0 or not os.path.exists(path):
        return StepResult("fail", "The camera did not take the photo: " + ((r.stderr or "").strip()[-200:] or "no file"), {})
    vals: Dict[str, Any] = {"reference_photo": path}
    try:
        shot = json.loads((r.stdout or "").strip().splitlines()[-1])
        vals.update(reference_photo_exposure_us=shot.get("exposure_us"), reference_photo_gain=shot.get("analogue_gain"))
    except (ValueError, IndexError, AttributeError):
        pass
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as im:
            size = im.size
            mean = float(np.asarray(im.convert("L").resize((im.width // 8, im.height // 8))).mean())
    except Exception as e:  # noqa: BLE001
        return StepResult("fail", f"The photo can't be read: {e}", vals)
    sharp = sharpness(path)
    vals.update({"reference_photo_size": list(size), "reference_photo_brightness": round(mean, 1),
                 "reference_photo_sharpness": None if sharp is None else round(sharp, 1)})
    ui.say(f"  Photo: {size[0]}x{size[1]}, brightness {mean:.0f}/255, sharpness {sharp:.0f}" if sharp is not None
           else f"  Photo: {size[0]}x{size[1]}, brightness {mean:.0f}/255")
    problems = []
    if size != (PHOTO_W, PHOTO_H):
        problems.append(f"it is {size[0]}x{size[1]}, not {PHOTO_W}x{PHOTO_H}")
    if mean < 15:
        problems.append("it is nearly black (lens covered, or too dark)")
    if mean > 240:
        problems.append("it is nearly white (pointing at the sky or the sun)")
    if sharp is not None and sharp < MIN_SHARPNESS:
        problems.append("it looks blurred (fogged window, or out of focus)")
    host = os.uname().nodename
    ui.say(f"  Saved as {path}")
    ui.say(f"  To look at it on your laptop: scp {host}:{scp_path(path)} .")
    if problems:
        return StepResult("warn", "Check the photo: " + "; ".join(problems) + ". Fix it and repeat this step.", vals)

    uploaded = upload_reference(ctx, path) if ctx.upload and not ctx.dry_run else None
    if ctx.dry_run or not ctx.upload:
        ui.say("  (not uploaded in this run)")
        return StepResult("pass", "Photo taken.", vals)
    vals["uploaded"] = uploaded
    if uploaded.get("photo") and uploaded.get("calibration"):
        return StepResult("pass", "Photo and camera calibration uploaded to the server.", vals)
    return StepResult("warn", "Photo taken but not all of it reached the server: " + uploaded.get("message", "")
                              + " Upload the photo in the dashboard (Management, Reference photo) and paste "
                                "config/camera_calibration.json into the Georeference page.", vals)


def _refusal(what: str, code: int) -> str:
    if code in (404, 405):
        return f"the server doesn't take {what}s from units yet"
    if code == 401:
        return (f"the server refused the unit's token for the {what}: check ip_upload.api_key "
                "(tools/set_ip_token.py)")
    if code == 429:
        return f"too many uploads for now ({what}); try again in an hour"
    return f"the server refused the {what} ({code})"


def upload_reference(ctx: Context, photo: str) -> Dict[str, Any]:
    """Send the photo and config/camera_calibration.json to the server with the
    unit's own API token (WaterCam-Team/API: POST /ip/devices/{id}/reference-photo,
    PUT /ip/devices/{id}/calibration)."""
    import requests
    from tools import transmit_ip
    tx = transmit_ip.IPTransmitter()
    out: Dict[str, Any] = {"photo": False, "calibration": False}
    headers = tx._auth_headers()
    if not tx.server_url or not tx.device_id:
        out["message"] = "the unit has no server or device id configured."
        return out
    if not headers:
        out["message"] = ("the unit's token is only sent to an https or tailnet server, or it has none "
                          "(tools/set_ip_token.py).")
        return out
    base = f"{tx.server_url.rstrip('/')}/ip/devices/{tx.device_id}"
    msgs = []
    try:
        with open(photo, "rb") as f:
            r = requests.post(f"{base}/reference-photo", headers=headers, timeout=60,
                              files={"file": ("reference.jpg", f, "image/jpeg")})
        out["photo"] = r.status_code == 200
        if not out["photo"]:
            msgs.append(_refusal("photo", r.status_code))
        with open(CALIBRATION) as f:
            cal = json.load(f)
        r = requests.put(f"{base}/calibration", headers=headers, timeout=30,
                         json={k: cal[k] for k in ("K", "D", "img_size")})
        out["calibration"] = r.status_code == 200
        if not out["calibration"]:
            msgs.append(_refusal("calibration", r.status_code))
    except (OSError, ValueError, KeyError, requests.RequestException) as e:
        msgs.append(f"upload failed: {e}")
    out["message"] = "; ".join(msgs) + ("." if msgs else "")
    ctx.ui.say(f"  Upload: photo {'sent' if out['photo'] else 'NOT sent'}, "
               f"calibration {'sent' if out['calibration'] else 'NOT sent'}")
    return out


def step_first_capture(ctx: Context) -> StepResult:
    ui = ctx.ui
    ui.say("  One normal capture cycle from the final position (usually 2-4 minutes). The")
    ui.say("  shutdown at its end is intercepted, so the unit stays up.")
    if ctx.dry_run:
        ui.say("  (dry run) would run one held capture cycle (tools/held_capture.sh)")
        return StepResult("pass", "(dry run)", {})
    for svc in ("lora_daemon", "segformer_daemon"):
        if (ctx.run(["systemctl", "is-active", svc], timeout=10).stdout or "").strip() != "active":
            ctx.change(f"start {svc}", ["sudo", "systemctl", "start", svc])
    out = os.path.join(ctx.session.path, f"capture-{time.strftime('%H%M%S')}")
    unit = f"field-setup-capture-{time.strftime('%H%M%S')}"
    ctx.change(f"run one held capture cycle ({unit})",
               ["sudo", "systemd-run", f"--unit={unit}", "--collect",
                "-p", f"Environment=WATERCAM_REPO={REPO}", os.path.join(TOOLS_DIR, "held_capture.sh"),
                "--keep-schedule", out])   # at installation the wake's schedule is the one to keep
    start = time.monotonic()
    shown = 0
    while time.monotonic() - start < 1000 and not os.path.exists(os.path.join(out, "result.json")):
        time.sleep(5)
        elapsed = int(time.monotonic() - start)
        if elapsed - shown >= 30:
            shown = elapsed
            ui.say(f"  ... still capturing ({elapsed} s)")
    res = check_capture(out)
    vals = {"first_capture": res}
    for line in res["lines"]:
        ui.say("  " + line)
    if not res["ok"]:
        return StepResult("fail", "The capture cycle didn't complete: " + res["problem"], vals)
    model_warning = old_model_warning(ctx)
    if model_warning:
        ui.say("  WARNING: " + model_warning)
        vals["model_warning"] = model_warning

    ui.say("")
    ui.say("  The flood baseline is the normal amount of water in view; a flood is judged")
    ui.say("  against it.")
    if ui.yes_no("  Is the water at its normal level right now (no flooding, no unusual rain)?", default=True):
        ctx.change("set the flood baseline from this capture", [VENV_PY, "tools/flood_baseline.py", "--set-from-latest"])
    else:
        n = ui.number("  Usual water in view, in percent (0-100):", 0, 100, allow_blank=True)
        if n is not None:
            ctx.change(f"set the flood baseline to {int(n)}%", [VENV_PY, "tools/flood_baseline.py", "--set", str(int(n))])
    shown = ctx.tool("flood_baseline.py", "--show", timeout=30)
    ui.say("  " + (shown.stdout or "").strip().replace("\n", "\n  "))
    return StepResult("pass", "First capture done. Check the dashboard: a new reading, the mask and water %.", vals)


def check_capture(out: str) -> Dict[str, Any]:
    """What a held capture's folder (tools/held_capture.sh) says about the wake."""
    def read(name):
        try:
            with open(os.path.join(out, name), errors="replace") as f:
                return f.read()
        except OSError:
            return ""
    res: Dict[str, Any] = {"ok": False, "problem": "", "lines": []}
    try:
        status = json.loads(read("result.json") or "{}")
    except ValueError:
        status = {}
    journal = read("wake.journal")
    captures = [c for c in read("captures.txt").split() if c]
    ip_ok = journal.count("IP uplink OK")
    lora_sent = read("lora_last_sent.before") != read("lora_last_sent.after") and bool(read("lora_last_sent.after"))
    tracebacks = journal.count("Traceback (most recent call last)")
    shutdown_reached = "shutdown" in read("doas.log")
    # The first capture of the wake is where a new orientation reference is adopted
    adopted = None
    for cap in captures:
        try:
            with open(os.path.join(cap, "registration_check.json")) as f:
                adopted = json.load(f).get("status")
            break
        except (OSError, ValueError):
            continue
    res.update(captures=len(captures), ip_uplinks=ip_ok, lora_sent=lora_sent, tracebacks=tracebacks,
               shutdown_reached=shutdown_reached, registration=adopted, status=status.get("status"))
    res["lines"] = [f"captures: {len(captures)}",
                    f"sent: {ip_ok} IP uplink(s)" + (", LoRa" if lora_sent else ", no LoRa send seen"),
                    f"camera registration: {adopted or 'unknown'}",
                    f"errors in the log: {tracebacks}",
                    f"reached its normal end (shutdown intercepted): {'yes' if shutdown_reached else 'no'}"]
    if status.get("status") != "done":
        res["problem"] = status.get("reason") or "it did not finish"
    elif not captures:
        res["problem"] = "no capture was saved"
    elif not (ip_ok or lora_sent):
        res["problem"] = "nothing was sent (no IP uplink, no LoRa send)"
    elif tracebacks:
        res["problem"] = f"{tracebacks} error(s) in the log ({os.path.join(out, 'wake.journal')})"
    elif not shutdown_reached:
        res["problem"] = "it stopped before its normal end"
    else:
        res["ok"] = True
    return res


def schedule_file() -> str:
    return os.path.join(WITTYPI_DIR, "schedule.wpi")


def parked_schedule() -> str:
    """Where a unit shipped in pre-deployment mode keeps its schedule (guide 1.14)."""
    return os.path.join(WITTYPI_DIR, "schedule.wpi.deploy")


def ensure_schedule(ctx: Context) -> str:
    """Make sure the unit ends with a wake schedule; the state: "installed" (one is
    there), "restored" (the parked schedule was put back), or "none" (it has no
    schedule). Run after the dashboard's schedule, if any, was collected. With no
    schedule.wpi and a parked schedule.wpi.deploy (a unit shipped in pre-deployment
    mode), offers to restore it (#358)."""
    ui = ctx.ui
    from tools import witty_pi_4 as wp4
    if wp4._usable_schedule(schedule_file()):
        return "installed"
    if os.path.exists(schedule_file()):
        ui.say("  The installed schedule (schedule.wpi) is empty or damaged.")
    parked = parked_schedule()
    usable = wp4._usable_schedule(parked)
    if usable:
        ui.say("  The unit has no wake schedule installed, but one is parked on it (set aside for")
        ui.say("  shipping). Restoring it puts the unit on that schedule; the dashboard can change it later.")
        if ui.yes_no("  Restore the parked schedule (schedule.wpi.deploy)?", default=True):
            def put_back():
                with open(parked, encoding="utf-8") as f:
                    wp4.write_schedule_file(f.read(), schedule_file())
            if ctx.change("restore the parked schedule (schedule.wpi.deploy as schedule.wpi)", fn=put_back):
                return "restored"
    elif os.path.exists(parked):
        ui.say("  A parked schedule (schedule.wpi.deploy) is there, but it can't be used (empty or damaged).")
    return "none"


def segmentation_model(ctx: Context) -> Dict[str, Any]:
    """What the segmentation daemon runs: {"name", "path", "bands", "model_name", "source"}
    from /run/segformer/model.json (written by segformer_daemon when it loads a model),
    else from the --model argument of the daemon's running command. {} if neither can
    be read (the daemon is not running, say)."""
    from tools import node_version
    info = node_version.model_info()
    if info:
        return {**info, "source": "model.json"}
    r = ctx.run(["systemctl", "show", "segformer_daemon", "-p", "ExecStart", "--value"], timeout=10)
    m = re.search(r"--model[= ]+(\S+?)[ ;]", (r.stdout or "") + " ")
    if m:
        return {"path": m.group(1), "name": os.path.basename(m.group(1)), "source": "service"}
    return {}


def old_model_warning(ctx: Context) -> Optional[str]:
    """A warning if the loaded model is the old 5-band iter_100 checkpoint, else None.

    That checkpoint ships as segformer_5band_{int8,fp32,dyn}.onnx, declares no model
    name or version, and reads 5 bands. Its masks run along the frame edges and in
    specks and are not usable (docs/FIELD_DEPLOYMENT_GUIDE.md section 2.2.1). A model
    that declares a name (model_name in its metadata, e.g. the RGB type_pool model) is
    never flagged, whatever its file is called. Not a failure: the team picks the model
    per unit."""
    m = segmentation_model(ctx)
    if not m or m.get("model_name"):
        return None
    name = (m.get("name") or "").lower()
    old_file = bool(re.search(r"iter_?100|segformer_5band", name))
    if old_file or (m.get("bands") == 5 and not m.get("model_version")):
        return (f"The segmentation model is the old 5-band one ({m.get('name') or 'unknown file'}): its masks "
                "are not usable. Tell the team: it needs the RGB model before this unit is left in the field.")
    return None


def step_finish(ctx: Context) -> StepResult:
    ui, values = ctx.ui, ctx.session.values
    ui.say("  On the dashboard, set this unit's wake schedule now (the unit's page, Wake")
    ui.say("  Schedule), or check the one it has.")
    if ui.yes_no("  Have you saved a schedule on the dashboard just now?", default=True):
        # Collecting applies the waiting commands (the schedule among them): a change
        if ctx.dry_run:
            ui.say("  (dry run) would collect and apply the commands waiting on the server")
        else:
            r = ctx.py("import json; from tools import last_downlink_check as l; "
                       "print(json.dumps(l.check(), default=str))", timeout=120)
            got = ((r.stdout or "").strip().splitlines() or ["(nothing)"])[-1]
            ctx.session.data["changes"].append({"at": _now(), "what": "collect and apply the waiting commands",
                                                "ok": r.returncode == 0, "detail": got[-300:], "dry_run": False})
            ctx.session.save()
            ui.say("  Collected from the server: " + got[:300])
    sched = ensure_schedule(ctx)
    if sched == "none":
        ui.say("  WARNING: this unit will have NO wake schedule: it will not wake by itself after")
        ui.say("  it powers off. Set one on the dashboard (Wake Schedule) before you leave, or tell the team.")
    elif sched == "restored" and not ctx.dry_run:
        ui.say("  The unit is on its parked schedule from now on (the next shutdown arms the next wake).")

    ui.say("  Putting the unit back on its schedule:")
    cfg = read_config()
    ctx.set_parameter("hold_awake", False, before=cfg.get("hold_awake"))
    if os.path.exists(HOLD_FLAG):
        ctx.change("remove the old hold-awake flag file", ["sudo", "rm", "-f", HOLD_FLAG], before="present")
    if os.path.exists(BENCH_FLAG):
        ui.say(f"  This unit is marked as a bench unit ({BENCH_FLAG}): that must never stay on a deployed")
        ui.say("  unit. Keep it only for a rehearsal on a bench unit.")
        if ui.yes_no("  Remove the bench-unit marker?", default=True):
            ctx.change("remove the bench-unit marker (never on a deployed unit)", ["sudo", "rm", "-f", BENCH_FLAG],
                       before="present")
        else:
            ui.say("  Kept: remove it before this unit is deployed.")
    ctx.change("enable the capture service", ["sudo", "systemctl", "enable", "ticktalk"])

    # A deployed unit always gets recovery boot and the Witty Pi settings it relies on to
    # come back after a flat battery: installers aren't asked (docs/FIELD_INSTALL_STEP_BY_STEP.md)
    rec = (ctx.run(["systemctl", "is-enabled", "wittypi-recovery.service"], timeout=10).stdout or "").strip()
    ui.say("  Recovery boot: after a power cut the unit restarts by itself once the battery has")
    ui.say("  recovered (it then stays off for at least 2 hours).")
    if rec == "disabled":
        ctx.change("enable recovery boot", ["sudo", "systemctl", "enable", "wittypi-recovery.service"], before=rec)
    elif rec != "enabled":
        ui.say(f"  Recovery boot is {rec or 'not installed'}: the team must install it (guide 1.9).")
    # Its other switch: a bench may have turned it off in runtime_config.json (guide 1.9)
    rb = read_config().get("recovery_boot")
    if isinstance(rb, dict) and rb.get("enabled") is False:
        new = dict(rb, enabled=True)
        code = ("import sys; from tools.lora_runtime_integration import get_runtime_manager; "
                f"sys.exit(0 if get_runtime_manager().save_parameters({{'recovery_boot': {new!r}}}, merge=True) else 1)")
        ctx.change("turn recovery boot back on in runtime_config.json (save_parameters)",
                   [VENV_PY, "-c", code], before=rb)
    from tools import wittypi_settings as wps
    wp_run = lambda argv: ctx.run(argv, timeout=15)  # noqa: E731
    wp = wps.read(wp_run)
    for st in wps.differences(wp):
        ctx.change(f"set the Witty Pi's {st.name} to {st.value} (was {wp[st.reg]})", wps.set_command(st),
                   before=wp[st.reg], timeout=15)
    if not ctx.dry_run:
        wp = wps.read(wp_run)
    if len(wps.unread(wp)) == len(wps.SETTINGS):
        ui.say("  Witty Pi settings: could not be read (is the Witty Pi connected?)")
    else:
        ui.say("  Witty Pi settings" + (" (dry run: as they are now)" if ctx.dry_run else "") + ": "
               + wps.describe(wp))

    setup = values.get("setup_connection")
    if setup:
        ui.say(f"  The unit should stop preferring your hotspot '{setup}' once you leave.")
        if ui.yes_no(f"  Stop it connecting to '{setup}' automatically?", default=True):
            # sudo, like the other privileged changes here: nmcli alone needs a polkit
            # session, which a systemd-run job has none of (#358)
            ctx.change(f"turn off autoconnect for '{setup}'",
                       ["sudo", "-n", "nmcli", "connection", "modify", setup, "connection.autoconnect", "no"],
                       before="yes", privilege_hint=True)

    checks = {}
    for unit in ("ticktalk", "wittypi-next-wake", "wittypi-recovery.service", "max-awake.timer", "remote-debug.timer"):
        checks[unit] = (ctx.run(["systemctl", "is-enabled", unit], timeout=10).stdout or "").strip() or "missing"
    # utilities.sh calls i2cget from /usr/sbin, which isn't on pi's PATH: without it
    # every read fails (the Witty Pi log fills with "I2C read ... failed") and the
    # alarms print as garbage (tools/remote_debug.py and witty_pi_4.py do the same)
    alarms = ctx.run(["bash", "-c", 'PATH="$PATH:/usr/sbin:/sbin"; '
                                    f"cd {shlex.quote(WITTYPI_DIR)} && . ./utilities.sh >/dev/null 2>&1 && "
                                    "echo startup $(get_startup_time) && echo shutdown $(get_shutdown_time)"],
                     timeout=30, cwd=PI_HOME)
    held = read_config().get("hold_awake") is True or os.path.exists(HOLD_FLAG)
    for unit, state in checks.items():
        ui.say(f"  {unit}: {state}")
    ui.say("  Witty Pi alarms: " + " | ".join((alarms.stdout or "").strip().splitlines()))
    ui.say(f"  Held awake: {'YES' if held else 'no'}")

    logs = os.path.join(ctx.session.path, "logs")
    if not ctx.dry_run:
        os.makedirs(logs, exist_ok=True)
        for f in (WITTYPI_LOG, POWERLOG):
            if os.path.exists(f):
                try:
                    shutil.copy2(f, logs)
                except OSError:
                    pass
    vals = {"final_services": checks, "wittypi_settings": {str(k): v for k, v in wp.items()}}
    problems = [u for u in ("ticktalk", "wittypi-next-wake", "wittypi-recovery.service") if checks.get(u) != "enabled"]
    # Only the settings a unit can't come back without block the install; a delay that
    # didn't take is reported (readiness_check warns about it too)
    rb = read_config().get("recovery_boot")
    if isinstance(rb, dict) and rb.get("enabled") is False:
        problems.append("recovery_boot in runtime_config.json")
    problems += [f"Witty Pi {st.name}" for st in wps.differences(wp) if st.severity == "fail"]
    problems += [f"Witty Pi {st.name} (unreadable)" for st in wps.unread(wp) if st.severity == "fail"]
    for st in wps.differences(wp):
        if st.severity != "fail":
            ui.say(f"  Note: the Witty Pi's {st.name} is {wp[st.reg]}, not {st.value}: tell the team.")
    if (held or problems) and not ctx.dry_run:
        return StepResult("fail", "Not ready: " + ("still held awake; " if held else "")
                                  + (f"not right: {', '.join(problems)}" if problems else ""), vals)
    model_warning = old_model_warning(ctx)
    if model_warning:
        ui.say("  WARNING: " + model_warning)
        vals["model_warning"] = model_warning
    vals["schedule"] = sched
    finish_grace(ctx)
    note = (" WARNING: no wake schedule." if sched == "none" else "") + (" WARNING: old 5-band model." if model_warning else "")
    return StepResult("pass", "The unit is back on its schedule." + note, vals)


STEPS: List[Step] = [
    Step("start", "A", "Start: keep the unit awake for setup", step_start, skippable=False),
    Step("health", "A", "Check the node", step_health),
    Step("timezone_check", "A", "Time zone", step_timezone_check),
    Step("new_site", "A", "New site or new angle", step_new_site),
    Step("magnetometer", "A", "Compass (magnetometer) calibration, before tightening", step_magnetometer),
    Step("coverage", "A", "Signal at the chosen spot", step_coverage),
    # Not skippable: it records the site and resets the pose reference, which heading
    # and power at the mount rely on
    Step("mount", "B", "Mount and record", step_mount, skippable=False),
    Step("connectivity", "C", "Connectivity from the final position", step_connectivity),
    Step("power_mount", "C", "Power at the mount", step_power_mount),
    Step("heading", "C", "Mount heading (with RTK)", step_heading),
    Step("reference_photo", "C", "Reference photo", step_reference_photo),
    Step("first_capture", "C", "First capture and flood baseline", step_first_capture),
    Step("finish", "C", "Finish: back on the schedule", step_finish, skippable=False),
]
STEP_IDS = [s.id for s in STEPS]
#: Checks done at the bench before the trip, run one at a time with --step
BENCH_STEPS: List[Step] = [
    Step("wiggle", "bench", "Power wiggle test (bench, before the trip)", step_wiggle),
    Step("timezone", "bench", "Set the time zone (bench, unit held)", step_timezone),
]
BENCH_STEP_IDS = [s.id for s in BENCH_STEPS]

PHASES = {
    "A": "Phase A: before mounting. Keep the unit in hand, near the site.",
    "B": "Phase B: mount the unit.",
    "C": "Phase C: at the final position. Keep the case open until the install guide says to seal it.",
}


def restore_normal(ctx: Context) -> None:
    """Quitting before the end: put back what step 'start' changed, so the unit
    isn't left awake draining its battery."""
    initial = ctx.session.values.get("initial") or {}
    cfg = read_config()
    if cfg.get("hold_awake") is True and initial.get("hold_awake") is not True:
        ctx.set_parameter("hold_awake", initial.get("hold_awake") or False, before=True)
    if initial.get("ticktalk_enabled"):
        ctx.change("enable the capture service again", ["sudo", "systemctl", "enable", "ticktalk"])
