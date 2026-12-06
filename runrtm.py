# Copyright 2022 Carnegie Mellon University
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to
# deal in the Software without restriction, including without limitation the
# rights to use, copy, modify, merge, publish, distribute, sublicense, and/or
# sell copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
# DEALINGS IN THE SOFTWARE.

import argparse
import hashlib
import os
import pickle
import subprocess
import time
#import timedinput
import logging

from typing import Dict, Any, TYPE_CHECKING

from ticktalkpython import DebugLogger
from ticktalkpython import RuntimeManager
from ticktalkpython import Graph
from ticktalkpython.IPC import *
from ticktalkpython.Constants import get_readable_time

from output_functions import get_applied_output_func


def _sha256_file(path: str) -> str:
    """Return the hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_graph_checksum(filename: str) -> None:
    """Write a SHA-256 sidecar for filename (call this after building the .pkl)."""
    sidecar = filename + ".sha256"
    digest = _sha256_file(filename)
    with open(sidecar, 'w') as f:
        f.write(digest + "\n")


def _verify_graph_checksum(filename: str) -> None:
    """Raise RuntimeError if the .pkl.sha256 sidecar is missing or does not match."""
    sidecar = filename + ".sha256"
    if not os.path.exists(sidecar):
        raise RuntimeError(
            f"Graph checksum sidecar not found: {sidecar}. "
            "Run write_graph_checksum() after building the .pkl file."
        )
    with open(sidecar, 'r') as f:
        expected = f.read().strip()
    actual = _sha256_file(filename)
    if actual != expected:
        raise RuntimeError(
            f"Graph file integrity check failed: {filename}\n"
            f"  expected {expected}\n"
            f"  got      {actual}"
        )


def unpack_graph(filename):
    _verify_graph_checksum(filename)
    with open(filename, 'rb') as inpickle:
        graph = pickle.load(inpickle)
    assert isinstance(graph, Graph.TTGraph)
    return graph


def _lines_since(log_text: str, since: float, stamp_re: str) -> str:
    """The Witty Pi log lines stamped at or after `since` (unstamped lines dropped)."""
    import re as _re
    from datetime import datetime as _dt
    keep = []
    for line in log_text.splitlines():
        m = _re.match(stamp_re, line)
        try:
            if m and _dt.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp() >= since:
                keep.append(line)
        except ValueError:
            pass
    return "\n".join(keep) + ("\n" if keep else "")


def _wittypi_daemon_ready(timeout_s=None, poll_s=1.0) -> bool:
    """The Witty Pi daemon has sent SYS_UP and armed its alarms this boot (waits up to
    timeout_s, by default wait_for_wittypi_schedule's 120 s). Without the boot mark,
    this boot's lines are told by their stamps against the boot time from the RTC.
    False when it can't be told: no RTC either, an import failure, an unreadable log."""
    import time as _time
    try:
        from tools import recovery_boot as _rb
        ws = _rb.ws
        timeout_s = ws.TIMEOUT_S if timeout_s is None else timeout_s
        log_path = os.path.join(_rb.WITTYPI_DIR, "wittyPi.log")
        offset = ws.boot_offset()
        if offset is not None:
            return _rb.wait_until_daemon_ready(log_path, offset, timeout_s, poll_s)
        # No boot mark: this boot's lines are the ones stamped after the boot time by the
        # RTC (right from power-on; the system clock can be stale until the daemon or
        # rtc-early-clock sets it). Both the SYS_UP line and the schedule line must be there.
        print(f"No {ws.BOOT_OFFSET_FILE}: telling this boot's Witty Pi log lines by their time",
              flush=True)
        try:
            since = _rb.boot_time_from_rtc() - ws.BOOT_SLACK_S
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            print(f"Can't read the Witty Pi RTC ({e}): can't tell this boot's log lines", flush=True)
            return False
        deadline = _time.monotonic() + timeout_s
        while True:
            if _rb.daemon_ready(_lines_since(ws.read_tail(log_path), since, ws.STAMP)):
                return True
            if _time.monotonic() >= deadline:
                return False
            _time.sleep(poll_s)
    except Exception as e:      # noqa: BLE001 - can't tell: don't halt with the power on
        print(f"Could not check the Witty Pi daemon ({e})", flush=True)
        return False


def shutdown_after_graph_load_failure(error, commands=None, now=None) -> bool:
    """The graph can't be loaded (checksum mismatch, damaged pickle): power off
    rather than exit for systemd to restart, which repeats the failure until the
    Witty Pi cuts power at the end of the slot, every wake, all winter (SD wear,
    energy). wittypi-next-wake.service arms the next wake on the way down
    (tools/ensure_next_wake.py, which arms a fallback wake if no slot fits).

    Stays up, as before, while the unit is held for bench work (hold_awake), in
    a remote debug session or in the installer's grace after field setup, and
    until the Witty Pi daemon has reported ready (SYS_UP) this boot.
    Returns True once a shutdown command succeeded."""
    import time as _time
    print(f"ERROR: the graph could not be loaded: {error}", flush=True)
    try:
        from tools import max_awake as _ma
        cfg = _ma._read_json(_ma.RUNTIME_CONFIG)
        held = cfg.get("hold_awake") is True or os.path.exists(_ma.HOLD_FLAG)
        session = _ma.remote_debug.session_in_force(_ma._read_json(_ma.SESSION_STATE))
        grace = _ma.grace_left_min(_ma._read_json(_ma.GRACE_STATE),
                                   _time.time() if now is None else now)
        commands = commands or _ma.SHUTDOWN_COMMANDS
    except Exception as e:      # noqa: BLE001 - can't tell: a field unit must still power off
        print(f"Could not read the hold state ({e}); powering off", flush=True)
        held, session, grace = False, False, None
        commands = commands or (["doas", "/usr/sbin/shutdown", "-h", "now"],
                                ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"])
    if held or session or grace is not None:
        why = "held (hold_awake)" if held else ("a remote debug session" if session
                                                 else "the installer's grace")
        print(f"Not powering off: {why}; exiting with the error", flush=True)
        return False
    if not _wittypi_daemon_ready():
        # Halting before the daemon's SYS_UP leaves the Pi off with the power on: the
        # Witty Pi never cuts it, so no wake comes and the battery drains. Exit with the
        # error instead; Restart=on-failure tries again once wait_for_wittypi_schedule
        # has waited for the daemon, and max_awake's backstop still applies.
        print("Not powering off: the Witty Pi daemon has not reported ready this boot "
              "(SYS_UP and its alarms); exiting with the error", flush=True)
        return False
    print("Powering off; the next wake is armed on the way down", flush=True)
    for cmd in commands:
        try:
            if subprocess.call(cmd, timeout=30) == 0:
                return True
        except (OSError, subprocess.SubprocessError) as e:
            print(f"{cmd[0]} shutdown failed: {e}", flush=True)
    return False


# TODO: input values should be modifiable by the user.
# What format should this be in? perhaps JSON? {input: val}
def send_input_tokens(graph: Graph.TTGraph,
                      logger,
                      runtime_manager: RuntimeManager.TTRuntimeManager,
                      inputs: Dict[str, Any] = None):
    if inputs is not None:
        graph_inputs = inputs
    else:
        graph_inputs = {}
        for input_var in graph.source_var_names():
            graph_inputs[input_var] = 0xdeadbeef

    execute_graph_message = Message(RuntimeMsg.ExecuteGraphOnInputs,
                                    (graph, graph_inputs),
                                    Recipient.ProcessRuntimeManager)

#    logger.info('Sending token inputs\n\n\n')

    runtime_manager.send_to_runtime(execute_graph_message)


def run_application_rtm(name,
                        pickled_graph_file_path,
                        ip,
                        port,
                        output_func,
                        log_file_name,
                        logger,
                        timeout,
                        subscription_time,
                        in_jupyter=False):

    try:
        #        with open(log_file_name, 'a') as logfile:
#            logfile.write(f'\nstart execution of phy ({name}) at '
#                          f'{get_readable_time(time.time())}\n')

        rtm = RuntimeManager.TTRuntimeManagerPhysical(ip, port, port + 1,
                                                      log_file_name,
                                                      output_func)

#        time.sleep(0.5)
        # timedinput doesn't play nice with jupyter notebooks, hack around it
        # It also doesn't work when running runrtm.py through a systemd unit file
        #if in_jupyter:
#        time.sleep(subscription_time)
        #else:
        #    timedinput.timedinput(
        #        f'wait for {subscription_time} secs for devices '
        #        'to connect... hit enter\n\n', subscription_time, ' ')

        # Reset iteration_count once per boot, so a fresh power-on begins at
        # cycle 0. A restart within the same boot (Restart=on-failure after a
        # crash, or after a shutdown that failed) keeps the count: resetting it
        # there made the unit run extra cycles, or loop, until the Witty Pi cut
        # power. To start over by hand within one boot, set iteration_count to 0.
        # All other parameters in runtime_config.json are permanent operator
        # config and are left as-is.
        # Boot is when brownouts hit, so this write must be power-cut-safe
        # (tools/config_io.py), and it takes the same lock as the daemons.
        try:
            import os as _os
            from tools import config_io as _config_io
            _cfg_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                      "runtime_config.json")
            if _os.path.exists(_cfg_path) or _os.path.exists(_cfg_path + ".bak"):
                _config_io.reset_iteration_count_once_per_boot(_cfg_path)
        except Exception as _e:
            print(f"Warning: could not reset iteration_count: {_e}")
        # Count this runtime's captures afresh (tools/wake_gate.py, #354/#359), from
        # the iteration_count just kept or reset
        try:
            from tools import wake_gate as _wake_gate
            _wake_gate.reset()
        except Exception as _e:
            print(f"Warning: could not reset the wake gate: {_e}")

        try:
            graph = unpack_graph(pickled_graph_file_path)
        except Exception as e:      # noqa: BLE001 - checksum, unpickling, a wrong type
            if shutdown_after_graph_load_failure(e):
                return              # powering off; a success, so systemd doesn't restart it
            raise
        instantiate_graph_msg = Message(RuntimeMsg.InstantiateAndMapGraph,
                                        graph, Recipient.ProcessRuntimeManager)
        rtm.send_to_runtime(instantiate_graph_msg)

 #       time.sleep(2)
        # An emergency wake boots between schedule slots, and runScript.sh may
        # have armed a shutdown a minute away: put the emergency backstop back
        # before capturing (tools/emergency_sleep.py)
        try:
            from tools.emergency_sleep import rearm_backstop_at_boot
            _note = rearm_backstop_at_boot()
            if _note:
                print(_note)
        except Exception as e:
            print(f"Warning: emergency backstop not re-armed: {e}")

        # Start capturing as soon as the sensors are up (get_time fires on
        # arrival, TTStartOnArrival) rather than at the next minute boundary.
        try:
            from tools.wait_for_sensors import wait_for_sensors
            _ready = wait_for_sensors()
            if _ready["ready"]:
                print(f"Sensors ready after {_ready['waited_s']} s")
            else:
                print(f"Warning: not ready after {_ready['waited_s']} s: "
                      f"{', '.join(_ready['missing'])}; capturing anyway")
        except Exception as e:
            print(f"Warning: sensor wait failed: {e}")

        send_input_tokens(graph, logger, rtm)

        # photo_interval (seconds) in runtime_config.json drives the capture
        # loop's period while the graph runs.
        try:
            from tools.photo_interval_watcher import start_photo_interval_watcher
            start_photo_interval_watcher(
                rtm, graph,
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime_config.json"))
        except Exception as e:
            print(f"Warning: photo_interval watcher not started: {e}")

        if timeout <= 0:
            rtm.manager_ensemble.enter_steady_state()
        else:
            rtm.manager_ensemble.enter_steady_state(timeout)

    except KeyboardInterrupt:
        print('KB interrupt; exit physical test')


def main():
    parser = argparse.ArgumentParser(
        description='instantiate the runtime manager for a TTPython program')

    parser.add_argument('file',
                        metavar='F',
                        type=str,
                        help='the pickled dataflow graph to execute')
    parser.add_argument(
        '--ip',
        default='127.0.0.1',
        help='the ip of the runtime manager (default: localhost:127.0.0.1)')
    parser.add_argument('port', help='the port of the runtime manager')
    parser.add_argument(
        '--timeout',
        default=60,
        type=float,
        help='runtime manager timeout (default: 60 (sec), 0 for infty)')
    parser.add_argument(
        '-o',
        '--output_func',
        type=str,
        default=['log_msg_to_file', './output.log'],
        nargs='*',
        help='the str name of the function found in module '
        '"output_functions" used to send tokens with no correponding '
        'downstream SQ (default: -o log_msg_to_file ./output.log). You '
        'mustprovide the argument list to execute said function. '
        'The function assumes the last argument is a class type Msg '
        '(in IPC.py) to write, which should not be included in the provided '
        'arg list.')
    parser.add_argument(
        '--log',
        default='./output.log',
        help='specify the log file used to capture runtime behavior')
    parser.add_argument(
        '-d',
        '--debug',
        nargs='?',
        const=logging.DEBUG,
        default=logging.INFO,
        help='set level for Python logger. '
        'Add an additional argument to only get function call profiling')
    parser.add_argument(
        '-s',
        '--sub_time',
        default=3600,
        type=int,
        help='how many seconds to wait for devices to connect (default 1 hr)')
    parser.add_argument(
        '-j',
        '--jupyter_compat',
        action='store_true',
        help='set this argument if you use this in a Jupyter Notebook.')

    args = parser.parse_args()
    file_path = args.file
    ip = args.ip
    port = int(args.port)
    timeout = args.timeout
    output_list = args.output_func
    log_file_name = args.log
    debug_level = args.debug
    subscription_time = args.sub_time
    in_jupyter = args.jupyter_compat

    # get partially applied output function
    output_func_args = output_list[1:]
    output_func_name = output_list[0]
    applied_func = get_applied_output_func(output_func_name, output_func_args)

    # remove .pickle file extension
    name = file_path.split('/')[-1][:-7]

    logger = DebugLogger.get_logger(name)

    DebugLogger.set_base_logger_info()
    if debug_level is logging.DEBUG:
        DebugLogger.set_base_logger_debug()
    elif debug_level is not logging.INFO:
        DebugLogger.set_base_logger_profiling()

    run_application_rtm(name, file_path, ip, port, applied_func, log_file_name,
                        logger, timeout, subscription_time, in_jupyter)

    print("runtime shutdown. program output using "
          f"output function '{output_func_name}'")


if __name__ == "__main__":
    main()
