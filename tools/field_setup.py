#!/home/pi/SU-WaterCam/venv/bin/python
"""Guided installation of a HazMapper unit at its site, one numbered step at a time.

Run it on the unit, over SSH (the phone hotspot your laptop is also on) or the
serial console:

    cd ~/SU-WaterCam && venv/bin/python tools/field_setup.py

It walks through the field procedure (docs/FIELD_DEPLOYMENT_GUIDE.md Phase 2,
docs/SETUP_MODE_DESIGN.md section 8) in the order you handle the unit:
A. before mounting (health check, compass calibration, signal check),
B. mounting, C. at the final position (connectivity, reference photo, first
capture, back on the schedule). Each step checks something or changes
something, says plainly whether it passed, and what to do if not.

Progress is saved in ~/field_setup/<date-time>/ (pi's, also under sudo) (session.json, setup.log, the
reference photo, the first capture's logs). Run it again to continue where it
stopped: a dropped connection or Ctrl-C loses nothing. Type q at any prompt to
stop; it then offers to put the unit back on its schedule.

Options:
    --dry-run       check everything, change nothing (says what it would do)
    --step NAME     run one step (see --list), e.g. --step reference_photo; the bench
                    checks before the trip run this way too: --step wiggle
    --list          the steps, in order
    --new           start a new session instead of continuing the last one
    --no-upload     don't send the reference photo and calibration to the server
    --answers FILE  answers for a rehearsal: one per line, or a JSON object from a
                    piece of each prompt's text to its answer (others get Enter)
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import field_setup_steps as fs  # noqa: E402

MARK = {"pass": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]", "skip": "[SKIP]"}


def run_step(ctx: fs.Context, step: fs.Step, number: Optional[int]) -> str:
    """Run one step until it passes, or the person moves on; its final status.
    number: its place in the site sequence (None for a bench check)."""
    ui = ctx.ui
    while True:
        ui.heading(f"Step {number} of {len(fs.STEPS)}: {step.title}" if number is not None else step.title)
        ui.can_skip = step.skippable
        try:
            ctx.session.start_step(step.id)
            result = step.fn(ctx)
        except fs.Abort:
            # Stopped on purpose (q): the resume note says so, not that it was cut short
            ctx.session.data.setdefault("running", {})["stopped"] = True
            ctx.session.save()
            raise
        except (fs.Hangup, KeyboardInterrupt) as e:
            # Not stopped on purpose: the resume note says the run ended here
            ctx.session.data.setdefault("running", {})["ended"] = getattr(e, "signame", "Ctrl-C")
            try:
                ctx.session.save()
            except OSError:
                pass            # a full card: the hangup still ends the run cleanly
            raise
        except fs.Skip:
            result = fs.StepResult("skip", "Skipped (s at a prompt).")
        except Exception as e:  # noqa: BLE001 - a bug in one step must not end the session
            result = fs.StepResult("fail", f"The step stopped with an error: {e}")
        finally:
            ui.can_skip = False
        ctx.session.record(step.id, result)
        ctx.session.log(f"{step.id}: {result.status}: {result.message}")
        ui.say(f"{MARK[result.status]} {result.message}")
        if result.status in ("pass", "skip"):
            return result.status
        # A warning carries on unless asked to repeat; a failure repeats unless told to carry on.
        # c keeps the result (a failure is offered again when the session is resumed);
        # s records the step as skipped, so it isn't
        default = "c" if result.status == "warn" else "r"
        choice = ui.ask("  r = repeat this step, c = carry on"
                        + (", s = skip it (not offered again)" if step.skippable else "")
                        + ", q = stop here.", default=default).lower()
        if choice in fs.SKIP_ANSWERS and step.skippable:
            skipped = fs.StepResult("skip", f"Skipped after: {result.message}")
            ctx.session.record(step.id, skipped)
            ctx.session.log(f"{step.id}: skip: {skipped.message}")
            ui.say(f"{MARK['skip']} {skipped.message}")
            return "skip"
        if choice.startswith("c"):
            return result.status


def summary(session: fs.Session) -> str:
    lines = [f"Field setup {os.path.basename(session.path)}" + (" (dry run)" if session.data.get("dry_run") else "")]
    for i, step in enumerate([] if session.data.get("bench") else fs.STEPS):
        st = session.data["steps"].get(step.id)
        lines.append(f"  {i:2d}. {MARK.get(st['status'], '[    ]') if st else '[    ]'} {step.title}"
                     + (f": {st['message']}" if st else ""))
    for step in fs.BENCH_STEPS:                 # only the bench checks run in this session
        st = session.data["steps"].get(step.id)
        if st:
            lines.append(f"      {MARK.get(st['status'], '[    ]')} {step.title}: {st['message']}")
    changes = [c for c in session.data["changes"] if c.get("ok") or c.get("dry_run")]
    lines.append(f"  Changes made: {len(changes)} (all listed in session.json)")
    return "\n".join(lines)


def pick_session(ui: fs.TerminalUI, args) -> fs.Session:
    """The session to work in: the unfinished one (asked, unless --new), or a new one.
    A new one started while an unfinished one is saved says what that one has, and
    offers to carry its finished steps over (007, 2026-12-06: a restart started over
    and silently dropped four finished steps)."""
    if args.dry_run:
        return fs.Session.new(dry_run=True)
    last = fs.Session.latest_unfinished()
    if last:
        done, nxt = last.done_steps(), last.next_step()
        ui.heading("AN UNFINISHED SETUP IS SAVED")
        ui.say(f"  Started {last.data['started']}: {len(done)} of {len(fs.STEPS)} steps done"
               + (f" ({', '.join(done)})" if done else "") + ".")
        cut = (last.data.get("running") or {}).get("step")
        if cut:
            ended = last.data["running"].get("ended")
            how = ("You stopped it" if last.data["running"].get("stopped")
                   else "The connection dropped" if ended == "SIGHUP"
                   else f"It was ended ({ended})" if ended else "It stopped")
            ui.say(f"  {how} during '{cut}' (at {last.data['running'].get('at')}): "
                   + (f"its earlier result is kept (field_setup.py --step {cut} redoes it)." if cut in done
                      else "that step runs again."))
        if nxt:
            ui.say(f"  Next step: {nxt}.")
        if not args.new and ui.yes_no("  Continue it? (Enter = yes)", default=True):
            fs.hand_to_pi(last.path)        # under sudo: anything a killed run left as root's
            return last
        if done:
            # Asked before the new session exists: q here leaves the old one as it was
            ui.say(f"  A new setup would do all {len(fs.STEPS)} steps again, including {', '.join(done)}.")
            steps = ui.yes_no(f"  Keep the {len(done)} finished steps in the new setup?", default=not args.new)
        else:
            steps = False
        new = fs.Session.new()
        carried = new.carry_over(last, steps)
        new.log(f"new session; set aside {os.path.basename(last.path)}"
                + (f", carried over {', '.join(carried)}" if carried else ""))
        ui.say(f"  The old setup is kept in {last.path} and won't be offered again"
               + (f"; carried over: {', '.join(carried)}." if carried else "; its steps run again."))
        return new
    return fs.Session.new()


def _on_signal(ui: fs.TerminalUI):
    """SIGHUP (the terminal or SSH session went away) and SIGTERM end the run through
    Hangup, so the session is saved, the step's clean-up runs and, under sudo, pi gets
    its files: Python's default for these ends the process with none of that (007,
    2026-12-06). Output after a hangup goes nowhere: there is no terminal to write to."""
    def handler(signum, frame):
        for s in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(s, signal.SIG_IGN)        # one is enough: let the clean-up finish
        if signum == signal.SIGHUP:
            ui._print = lambda text: None
            try:
                devnull = open(os.devnull, "w")
                sys.stdout = sys.stderr = devnull
            except OSError:
                pass
        fs.hangup(signal.Signals(signum).name)
    return handler


def _ended(session: fs.Session, e: BaseException) -> int:
    """Close a run ended by a hangup, SIGTERM or Ctrl-C: save, log and hand to pi; no
    questions (nobody may be there to answer). The exit status of the signal."""
    name = getattr(e, "signame", "Ctrl-C")
    # A second Ctrl-C, or a hangup after a Ctrl-C, must not cut the close short
    # (main puts the handlers back)
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)

    def log(text: str) -> None:
        try:
            session.log(text)
        except OSError:
            pass                # a full card: nothing more to be done, but exit cleanly

    log(f"ended by {name}" + (f" during {session.data['running']['step']}"
                              if (session.data.get("running") or {}).get("step") else ""))
    cause = e.__context__
    if cause is not None and not isinstance(cause, (fs.Hangup, KeyboardInterrupt)):
        # A hangup held during a save that then failed (a full SD card, say) replaces
        # the error: keep it in the log, or the real fault is never seen
        log(f"  while handling: {cause!r}")
    try:
        session.save()
    except OSError as err:
        log(f"  final save failed: {err!r}")
    try:
        with open(os.path.join(session.path, "summary.txt"), "w") as f:
            f.write(summary(session) + "\n")
    except OSError:
        pass
    try:
        fs.hand_to_pi(session.path)
    except OSError:
        pass
    return 128 + {"SIGHUP": 1, "SIGTERM": 15}.get(name, 2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Guided installation of a HazMapper unit at its site.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--step", choices=fs.STEP_IDS + fs.BENCH_STEP_IDS)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--new", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--answers")
    ap.add_argument("--wifi-test-job", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.wifi_test_job:
        return fs.wifi_test_job(args.wifi_test_job)
    if args.list:
        for i, s in enumerate(fs.STEPS):
            print(f"{i:2d}. {s.id:16s} {s.title}  (phase {s.phase})")
        print("Bench checks, before the trip (--step NAME):")
        for s in fs.BENCH_STEPS:
            print(f"    {s.id:16s} {s.title}")
        return 0

    if args.answers:
        with open(args.answers) as f:
            text = f.read()
        try:
            answers = json.loads(text)          # {"piece of a prompt": "answer"}
        except ValueError:
            answers = text.splitlines()          # one answer per line, in order
        ui: fs.TerminalUI = fs.ScriptedUI(answers)
        ui._print = lambda text: print(text, flush=True)  # rehearsals show their output
    else:
        ui = fs.TerminalUI()

    ui.say("HazMapper field setup" + ("  -- DRY RUN: checks only, nothing on the unit is changed" if args.dry_run else ""))
    ui.say("Type q at any prompt to stop, or s to skip the current step. Progress is saved;")
    ui.say("run this again to continue.")
    bench = args.step in fs.BENCH_STEP_IDS
    fs._HANGUP.update(pending=None, signalled=None)
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    out, err = sys.stdout, sys.stderr
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, _on_signal(ui))
    try:
        return _run(ui, args, bench)
    finally:
        for sig, h in saved.items():
            signal.signal(sig, h)
        sys.stdout, sys.stderr = out, err
        fs._HANGUP.update(pending=None, signalled=None)     # a caller's later prompts are its own


def _run(ui: fs.TerminalUI, args, bench: bool) -> int:
    try:
        # A bench check before the trip gets a session of its own, closed when it ends,
        # so it is never offered at the site and never lands in a site session
        session = fs.Session.new(dry_run=args.dry_run) if bench else pick_session(ui, args)
    except fs.Abort:
        return 1
    except (fs.Hangup, KeyboardInterrupt) as e:
        return 128 + {"SIGHUP": 1, "SIGTERM": 15}.get(getattr(e, "signame", ""), 2)
    try:
        return _work(ui, args, bench, session)
    except (fs.Hangup, KeyboardInterrupt) as e:
        return _ended(session, e)


def _work(ui: fs.TerminalUI, args, bench: bool, session: fs.Session) -> int:
    if bench:
        session.data["bench"] = True
        session.save()
    stop = session.values.get("stopped_after_mount") or {}
    if stop.get("boot") and stop.get("boot") == fs.boot_id():
        # Continued in the boot it was stopped in: the unit wasn't switched off, so a
        # restart from here on is a power fault, not the power-off a stop may be for
        session.values.pop("stopped_after_mount")
        session.save()
    ctx = fs.Context(ui, session, dry_run=args.dry_run, upload=not args.no_upload)
    ui.say(f"Session folder: {session.path}")

    steps = [s for s in fs.STEPS + fs.BENCH_STEPS if s.id == args.step] if args.step else fs.STEPS
    try:
        phase = None
        for step in steps:
            st = (session.data["steps"].get(step.id) or {}).get("status")
            if not args.step and st in ("pass", "skip", "warn"):
                continue
            if step.phase != phase and not args.step:
                phase = step.phase
                ui.heading(fs.PHASES[phase])
            run_step(ctx, step, fs.STEP_IDS.index(step.id) if step.id in fs.STEP_IDS else None)
        if (not args.step and "finish" in session.data["steps"]) or bench:
            session.data["finished"] = fs._now()
            session.save()
    except fs.Abort:
        ui.say("")
        if bench:
            ui.say("Stopped the bench check (nothing to continue: run it again with --step).")
        else:
            ui.say("Stopped. Progress is saved; run field_setup.py again to continue.")
            # Power at the mount then knows one restart after this may be a deliberate
            # power-off: for a stop after mounting in the mount's boot, or in the boot
            # after the one restart an earlier such stop allowed (stopped again on a
            # later visit), so each restart is matched by a stop before it
            prev = session.values.get("stopped_after_mount") or {}
            chained = (prev.get("boot") not in (None, "", fs.boot_id()) and prev.get("restarts") is not None
                       and fs.restarts_logged() - prev["restarts"] == 1)
            if session.values.get("mount_boot_id") == fs.boot_id() or chained:
                session.values["stopped_after_mount"] = {"boot": fs.boot_id(), "restarts": fs.restarts_logged()}
                session.save()
        held = fs.read_config().get("hold_awake") is True
        initial = session.values.get("initial") or {}
        shipped_held = ((initial.get("hold_awake") is True or initial.get("hold_flag"))
                        and not initial.get("ticktalk_enabled"))
        # A bench check never held the unit: what it is like is the bench's business
        if held and not args.dry_run and not bench and "finish" not in session.data["steps"]:
            ui.say("The unit is still held awake: it will drain its battery if you leave it like this.")
            if shipped_held:
                # Pre-deployment mode (guide 1.14): putting back the initial state would
                # change nothing, so say what does
                ui.say("It arrived held for setup (pre-deployment mode). To leave it for another day,")
                ui.say("switch it off: sudo poweroff. To put it on its schedule as it is now, run")
                ui.say("field_setup.py --step finish.")
            else:
                try:
                    if ui.yes_no("Put it back on its normal schedule now?", default=False):
                        fs.restore_normal(ctx)
                except fs.Abort:
                    pass
    ui.say("")
    ui.say(summary(session))
    with open(os.path.join(session.path, "summary.txt"), "w") as f:
        f.write(summary(session) + "\n")
    fs.hand_to_pi(session.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
