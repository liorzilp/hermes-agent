"""Out-of-loop shutdown and event-loop liveness backstops.

A frozen asyncio loop takes every asyncio-based recovery path down with it, and launchd/systemd
KeepAlive only restarts a *dead* process. Hence: (1) an OS-thread shutdown watchdog that dumps
stacks and ``os._exit``s past ``restart_drain_timeout + grace``; (2) a heartbeat file at
``<HERMES_HOME>/state/gateway.heartbeat`` so supervisors can tell "process alive" from "loop
frozen"; (3) a lifetime thread watchdog that hard-exits when the loop is too frozen to run its
own callbacks; (4) a self-rescheduling floor timer that keeps the selector timeout finite."""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import itertools
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

# Top-level, not lazy: at fire time the host may be thrashing, and a first import reads disk.
from gateway.lifecycle_ledger import sample_memory, sample_oom_kills, sample_pressure_stall
from gateway.memory_status import PRESSURE_CRITICAL, _mb, classify_pressure
from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE
from hermes_constants import get_hermes_home, get_process_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# Extra leash beyond ``agent.restart_drain_timeout`` so a slow-but-progressing drain survives.
# Matches the issue #66892 suggested hardening.
DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S = 60.0
DEFAULT_HEARTBEAT_INTERVAL_S = 30.0
DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S = 5.0
DEFAULT_LOOP_WATCHDOG_INTERVAL_S = 30.0
DEFAULT_LOOP_WATCHDOG_TIMEOUT_S = 10.0
# 3 sustained misses (~90-120s of loop block) escalate; stays tight because the heartbeat write is
# off-loop. Slow loops tune gateway.loop_watchdog_* in config.yaml.
# The false-positive class that motivated raising this (the watchdog's own on-loop heartbeat fsync stalling
# the loop it monitors) is fixed at the root by the off-loop heartbeat write + two-witness probe (#90502),
# so the default stays tight for genuine wedges.
DEFAULT_LOOP_WATCHDOG_MAX_STRIKES = 3
# Liveness-kill forensics (log lines, memory sample, dump, stamp, log drain) run in a worker the kill
# waits on for at most _FIRE_FORENSICS_BUDGET_S; inside it the memory sample gets at most
# _FIRE_SAMPLE_BUDGET_S so a stalled procfs read still leaves time for the dump and stamp (#148527).
_FIRE_FORENSICS_BUDGET_S = 5.0
_FIRE_SAMPLE_BUDGET_S = 2.0
_DECISION_LOCK_S = 0.1  # commit-vs-stand-down lock: held only for a flag check
# Bound on the pre-``os._exit`` drain of the async file-log queue (both watchdogs).
_LOG_DRAIN_S = 1.0
# Thread and frame counts for the Python-rendered stacks, the same counts faulthandler's file copy
# stops at: the stderr copy then grows with these caps, not with how many threads the gateway runs.
_STDERR_STACK_THREADS = 100
_STDERR_STACK_FRAMES = 100
_HEARTBEAT_RELATIVE = ("state", "gateway.heartbeat")
_WATCHDOG_DUMP_RELATIVE = ("logs", "gateway-shutdown-watchdog.log")

# Loop-lag diagnostic (hermes-gil epic E2-loop-lag-watchdog, committed spec 04fbd853…). The law
# values (heartbeat_period_ms=250, lag_dump_threshold_ms=1000) live only in the spec's
# law_parameters; these defaults ARE those values. A schedule-vs-run heartbeat runs on the loop's
# cadence and a lag above the dump threshold writes a named-thread dump under logs/loop-lag/ plus
# one lag_dump_records row — log + dump, NO process exit. Unlike the liveness watchdog above,
# this one diagnoses and keeps running: a transient stall must leave its stacks behind, not a
# supervised restart. The in-code knobs stay law-shaped (period/threshold are not runtime-tunable
# config; moving them off the law values would surface as V12 finding rows on the evidence query).
DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS = 250.0
DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS = 1000.0
_LOOP_LAG_DUMP_RELATIVE = ("logs", "loop-lag")


def _coerce_float(value: Any, default: float, floor: float = 0.0) -> float:
    """``max(float(value), floor)``, or ``default`` when not coercible."""
    try:
        return max(float(value), floor)
    except (TypeError, ValueError):
        return default


class _LoopFloorTimerHandle:
    """Cancelable owner for the currently scheduled selector floor timer."""
    def __init__(self, loop: asyncio.AbstractEventLoop, interval: float):
        self._loop, self._interval, self._cancelled = loop, interval, False
        self._timer: Optional[asyncio.TimerHandle] = None
        self._tick()

    def _tick(self) -> None:
        if not self._cancelled:
            self._timer = self._loop.call_later(self._interval, self._tick)

    def cancel(self) -> None:
        self._cancelled = True
        if self._timer is not None:
            self._timer.cancel()


class _LoopLivenessWatchdogHandle:
    def __init__(self, stop_event: threading.Event, thread: threading.Thread):
        self._stop_event = stop_event
        self.stop, self.join, self.is_alive = stop_event.set, thread.join, thread.is_alive


def _arm_loop_floor_timer(
    loop: asyncio.AbstractEventLoop, interval: float = DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S
) -> _LoopFloorTimerHandle:
    """Keep at least one timer pending so selector waits remain bounded."""
    iv = _coerce_float(interval, 0.0)
    return _LoopFloorTimerHandle(loop, iv if iv > 0 else DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S)


def start_loop_liveness_watchdog(
    loop: asyncio.AbstractEventLoop, *, probe_interval: float = DEFAULT_LOOP_WATCHDOG_INTERVAL_S,
    probe_timeout: float = DEFAULT_LOOP_WATCHDOG_TIMEOUT_S,
    max_strikes: int = DEFAULT_LOOP_WATCHDOG_MAX_STRIKES,
    exit_code: int = GATEWAY_SERVICE_RESTART_EXIT_CODE,
) -> Optional[_LoopLivenessWatchdogHandle]:
    """Start an out-of-loop watchdog that hard-exits after missed probes. The caller
    (``GatewayRunner._start_loop_liveness_guards``) enforces the ``gateway.loop_watchdog: false``
    opt-out."""
    stop_event = threading.Event()
    # The thread a post-mortem has to read first is the loop's own. ``BaseEventLoop`` records it
    # while the loop runs, and this starter runs on the loop thread, so its own ident covers the
    # mock and not-yet-running cases.
    loop_thread_id = getattr(loop, "_thread_id", None)
    if not isinstance(loop_thread_id, int):
        loop_thread_id = threading.get_ident()

    def _watchdog() -> None:
        strikes = 0
        while not stop_event.wait(timeout=probe_interval):
            probe_event = threading.Event()
            try:
                loop.call_soon_threadsafe(probe_event.set)
            except RuntimeError:  # normally closed loop: nothing left to backstop
                return
            except Exception:
                logger.debug("Failed to schedule gateway loop liveness probe", exc_info=True)
                return
            deadline = time.monotonic() + probe_timeout
            while not stop_event.is_set():  # poll so a stop() mid-wait is honoured within ~50ms
                remaining = deadline - time.monotonic()
                if remaining <= 0 or probe_event.wait(timeout=min(remaining, 0.05)):
                    break
            else:
                return
            if probe_event.is_set():
                strikes = 0
                continue
            if stop_event.is_set():  # re-checked before each irreversible step: a late stop() wins
                return
            strikes += 1
            if strikes < max_strikes:
                continue
            if stop_event.is_set():
                return
            if _run_liveness_forensics(stop_event, strikes=strikes, exit_code=exit_code,
                                       probe_interval=probe_interval, probe_timeout=probe_timeout,
                                       loop_thread_id=loop_thread_id):
                _hard_exit(exit_code)
    thread = threading.Thread(target=_watchdog, daemon=True, name="gateway-loop-liveness-watchdog")
    try:
        thread.start()
    except Exception:
        logger.debug("Failed to start gateway loop liveness watchdog", exc_info=True)
        return None
    return _LoopLivenessWatchdogHandle(stop_event, thread)


def _run_liveness_forensics(stop_event: threading.Event, *, strikes: int, exit_code: int,
                            probe_interval: float, probe_timeout: float,
                            loop_thread_id: Optional[int] = None) -> bool:
    """Log, sample, dump, stamp and drain in one daemon worker the kill waits on for at most
    ``_FIRE_FORENSICS_BUDGET_S``, so a Python-level stall (wedged log handler, stalled disk) costs
    the forensics, not the exit (#148527).  Returns False when a ``stop()`` won the race against
    the worker's commit point (the caller stands down); True otherwise, including when the worker
    stalled or could not start and no ``stop()`` arrived.  Never raises."""
    decided = threading.Lock()  # commit vs stand-down: exactly one wins; no I/O while held
    committed = False

    def work() -> None:
        nonlocal committed
        with contextlib.suppress(Exception):
            logger.critical(
                "Gateway event loop missed %d consecutive liveness probes; dumping all thread "
                "stacks and exiting with code %d so the service supervisor can restart it.",
                strikes, exit_code)
        memory = _sample_fire_memory()  # bounded, never raises; {} when sampling failed or stalled
        # File + stderr: a console-less launcher (Windows .vbs login item) discards stderr, so a
        # liveness death used to leave no stack anywhere (#120356, #91097).
        _write_watchdog_dump(
            get_shutdown_watchdog_dump_path(), delay_s=probe_timeout * strikes,
            snapshot={"strikes": strikes, "probe_interval_s": probe_interval, **memory},
            event="loop_liveness_watchdog_fired", loop_thread_id=loop_thread_id)
        with decided:
            if stop_event.is_set():  # the last stand-down point
                return
            committed = True  # from here the kill happens
        # Stamp before the drain: the stamp is what the next boot reads, the drain only flushes logs.
        _mark_exited_quietly(exit_code, "loop_liveness_watchdog",
                             host_memory_pressure=memory.get("host_memory_pressure"))
        _drain_log_queue_quietly()

    # A worker that cannot even be built still leaves the exit to the decision below.
    _run_bounded_worker(work, "gateway-liveness-forensics", _FIRE_FORENSICS_BUDGET_S)
    # Bounded: a worker descheduled inside the critical section must not hold up the kill.  When
    # the decision can't be taken, exit; standing down needs the lock, so the worker can't stamp
    # a process that keeps running.
    if not decided.acquire(timeout=_DECISION_LOCK_S):
        return True
    try:
        return committed or not stop_event.is_set()
    finally:
        decided.release()


def _sample_fire_memory() -> dict[str, Any]:
    """Run :func:`_liveness_memory_snapshot` in a short-lived daemon worker and wait at most
    ``_FIRE_SAMPLE_BUDGET_S``; return whatever snapshot it published by then (``{}`` if none), so
    the kill proceeds even when procfs or a log handler stalls.  Never raises."""
    out: dict[str, Any] = {}
    _run_bounded_worker(lambda: _liveness_memory_snapshot(out), "gateway-liveness-memory-sample",
                        _FIRE_SAMPLE_BUDGET_S)
    return dict(out.get("snapshot") or {})


def _run_bounded_worker(target: Callable[[], None], name: str, timeout: float) -> None:
    """Run ``target`` in a named daemon thread and wait at most ``timeout`` for it.  Building or
    starting a thread allocates, so on a starved host either can raise: the caller then goes on
    without the worker.  No logging: the kill must not wait on a handler.  Never raises."""
    with contextlib.suppress(MemoryError, RuntimeError):
        worker = threading.Thread(target=target, daemon=True, name=name)
        worker.start()
        worker.join(timeout)


def _liveness_memory_snapshot(out: dict[str, Any]) -> None:
    """Publish fresh host-memory evidence ``{mem, psi, host_memory_pressure}`` as
    ``out["snapshot"]``, then, at critical pressure only, log one ERROR line saying a restart may
    not help.  Sampled in the watchdog's worker from procfs, not read from the heartbeat, which the
    wedged loop has left stale by at least the strike window.  The line prints the gateway's own
    RSS because the gateway itself may be the hog.  Never raises (#148527)."""
    try:
        mem = sample_memory()
        psi = sample_pressure_stall()
        pressure = classify_pressure(mem.get("mem_available_kib"), mem.get("mem_total_kib"))
        out["snapshot"] = {"mem": mem, "psi": psi, "host_memory_pressure": pressure}
        if pressure != PRESSURE_CRITICAL:
            return
        mib = [_mb(mem.get(key)) for key in ("mem_available_kib", "mem_total_kib", "rss_kib")]
        logger.error(  # ERROR, not CRITICAL: the kill itself is the one CRITICAL line
            "Host memory pressure is critical at the liveness-watchdog kill (MemAvailable %s MiB "
            "of %s MiB, gateway RSS %s MiB, PSI memory full avg10=%s): a restart frees only the "
            "gateway's own memory; if other processes hold the rest, the next gateway will be "
            "starved the same way.",
            *("n/a" if value is None else value for value in mib),
            psi.get("memory", {}).get("full_avg10", "n/a"))
    except Exception:
        with contextlib.suppress(Exception):
            logger.debug("Fire-time memory snapshot failed", exc_info=True)


def _drain_log_queue_quietly() -> None:
    """Bounded flush of the async file-log queue so queued lines land before ``os._exit`` skips
    atexit.  Never raises."""
    with contextlib.suppress(Exception):
        from hermes_logging import drain_log_queue
        drain_log_queue(timeout=_LOG_DRAIN_S)


def _hard_exit(exit_code: int) -> None:
    """``os._exit`` skips every cleanup: SIGKILL in-flight foreground commands first, they run in their
    own process group and would outlive the gateway, reparented to init."""
    # Only if already imported: a first import on a thrashing host could stall the kill, and a
    # process that never imported it has no foreground children to reap.
    base = sys.modules.get("terminal_backends.environment_foreground")
    if base is not None:
        with contextlib.suppress(Exception):
            base.kill_live_foreground_processes(now=True)
    os._exit(exit_code)


def _mark_exited_quietly(exit_code: int, reason: str, *, host_memory_pressure: Optional[str] = None) -> None:
    """Best-effort terminal stamp on BOTH lifecycle records before ``os._exit`` skips teardown:
    the lifecycle ledger (so the next boot names the watchdog, not SIGKILL/OOM) and
    ``gateway_state.json`` (so ``hermes gateway status`` and every other reader of that file stop
    seeing ``running`` for a process the watchdog killed — #113372). The runtime-status write goes
    LAST: it is the record housekeeping refreshes, so nothing may overwrite it after we stamp it."""
    with contextlib.suppress(Exception):
        from gateway.lifecycle_ledger import mark_exited
        mark_exited(exit_code, reason=reason, host_memory_pressure=host_memory_pressure)
    with contextlib.suppress(Exception):  # os._exit skips atexit: stamp the exit-metrics marker now
        from hermes_cli.observability.shared_metrics_process import stamp_exit
        stamp_exit("watchdog")
    with contextlib.suppress(Exception):
        from gateway.status import write_runtime_status
        # Only the supervisor-restart code asserts a restart; other codes leave the recorded
        # operator intent (a restart-drain that wedged is still a requested restart) untouched.
        restart = {"restart_requested": True} if exit_code == GATEWAY_SERVICE_RESTART_EXIT_CODE else {}
        write_runtime_status(
            gateway_state="degraded", exit_reason=reason, wait_timeout=0.25, **restart)


def _process_hermes_home() -> Path:
    """HERMES_HOME for process-level identity files (ignore profile overrides)."""
    return get_process_hermes_home() if os.environ.get("HERMES_HOME", "").strip() else get_hermes_home()


def _home(home: Optional[Path]) -> Path:
    return home if home is not None else _process_hermes_home()


def get_loop_heartbeat_path(home: Optional[Path] = None) -> Path:
    return _home(home).joinpath(*_HEARTBEAT_RELATIVE)


def get_loop_tick_socket_path(home: Optional[Path] = None, pid: Optional[int] = None) -> Path:
    """``<HERMES_HOME>/state/gateway.loop-tick.<pid>.sock`` — PID-suffixed so a stale node from a
    dead process is never mistaken for this gateway's witness. Served by the loop itself
    (``_tick_socket_handler``), so an answer proves the loop dispatches; the heartbeat cannot.

    Served by the gateway loop itself (see ``_tick_socket_handler``): an answer is direct proof that the
    loop is dispatching, which is exactly the property the heartbeat file lost when its write moved off-loop
    (#90502).
    """
    pid = int(pid if pid is not None else os.getpid())
    return _home(home) / "state" / f"gateway.loop-tick.{pid}.sock"


def get_shutdown_watchdog_dump_path(home: Optional[Path] = None) -> Path:
    return _home(home).joinpath(*_WATCHDOG_DUMP_RELATIVE)


def _thread_name(ident: Optional[int]) -> Optional[str]:
    """Name of the live thread with this ident, or None once it has exited."""
    return next((thread.name for thread in threading.enumerate() if thread.ident == ident), None)


def write_loop_heartbeat(
    *, pid: Optional[int] = None, start_time: Optional[float] = None,
    home: Optional[Path] = None, extra: Optional[dict[str, Any]] = None) -> Path:
    """Atomically rewrite the loop-liveness heartbeat file; never raises.
    ``start_time`` (process start, epoch seconds) lets supervisors detect PID reuse."""
    path = get_loop_heartbeat_path(home)
    payload: dict[str, Any] = {"pid": int(pid if pid is not None else os.getpid()),
                               "updated_at": datetime.now(UTC).isoformat(),
                               "monotonic": time.monotonic()}
    if start_time is not None:
        payload["start_time"] = float(start_time)
    with contextlib.suppress(Exception):  # after an unclean death this is the last memory record
        if mem := sample_memory():
            payload["mem"] = mem
    with contextlib.suppress(Exception):  # lets the next boot see kernel OOM-kill activity after this life
        if oom := sample_oom_kills():
            payload["oom"] = oom
    if extra:
        payload.update(extra)
    try:
        atomic_json_write(path, payload, indent=None)
    except Exception:
        logger.debug("Failed to write gateway loop heartbeat", exc_info=True)
    return path


def resolve_shutdown_watchdog_delay(
    drain_timeout: float, *, grace_s: float = DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S) -> float:
    """Return the wall-clock leash for the shutdown watchdog thread."""
    grace = _coerce_float(grace_s, DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S)
    return _coerce_float(drain_timeout, 0.0) + grace


def _write_watchdog_dump(dump_path: Path, *, delay_s: float, snapshot: Optional[dict[str, Any]],
                         event: str = "shutdown_watchdog_fired",
                         loop_thread_id: Optional[int] = None) -> None:
    """Best-effort metadata + all-thread stack dump before hard-exit: the file copy via
    faulthandler, then the stderr copy rendered in Python (``_format_thread_stacks``).

    ``loop_thread_id`` names the monitored event loop's thread, whose own stack is written before
    the all-threads dump: that dump does not say which thread runs the loop, which is the first
    thing a post-mortem of a liveness death needs.
    """
    header: dict[str, Any] = {"event": event, "pid": os.getpid(), "delay_s": delay_s,
                              "fired_at": datetime.now(UTC).isoformat(), "snapshot": snapshot or {}}
    loop_section = ""
    if loop_thread_id is not None:
        header["monitored_loop_thread_id"] = loop_thread_id
        header["monitored_loop_thread_name"] = _thread_name(loop_thread_id)
        loop_section = _format_loop_thread_section(loop_thread_id)
    with contextlib.suppress(OSError):  # unwritable dir: skip only the file copy, stderr still runs
        dump_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception), open(dump_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(header, default=str) + "\n" + loop_section)
        fh.flush()
        fh.write("--- faulthandler dump (all threads) ---\n")
        fh.flush()
        try:
            faulthandler.dump_traceback(file=fh, all_threads=True)
        except Exception:
            fh.write("(faulthandler.dump_traceback failed)\n")
        fh.write("--- end dump ---\n")
        fh.flush()
    with contextlib.suppress(Exception):  # stderr too: journald/launchd get it if disk is wedged
        # The loop section goes to stderr as well: with the disk wedged, journald/launchd keep only
        # this copy.
        sys.stderr.write(f"Gateway {event.replace('_', ' ')} after {delay_s:.0f}s "
                         f"(pid={os.getpid()}); dumping all thread stacks.\n" + loop_section)
        sys.stderr.flush()
        # Not faulthandler: it writes with the GIL held, so a full supervisor pipe would freeze
        # every thread, the deadline that bounds this worker included. Python stream writes
        # release the GIL while they block (#148853).
        sys.stderr.write(_format_thread_stacks())
        sys.stderr.flush()


def _format_frame_stack(frame: Any) -> str:
    """``File "<path>", line N, in <function>`` lines, innermost frame last, for at most
    ``_STDERR_STACK_FRAMES`` innermost frames. File, line and function only: never frame locals
    (no token or message text a frame holds), and no source line, since a linecache read of
    every frame's source is more disk I/O on a host stalled enough to fire the watchdog."""
    lines = []
    while frame is not None and len(lines) < _STDERR_STACK_FRAMES:
        code = frame.f_code
        lines.append(f'  File "{code.co_filename}", line {frame.f_lineno}, in {code.co_name}\n')
        frame = frame.f_back
    return "".join(reversed(lines))


def _format_thread_stacks() -> str:
    """Every thread's stack (``_format_frame_stack``) for the stderr copy, at most
    ``_STDERR_STACK_THREADS`` threads, like the file copy's faulthandler dump. Never raises."""
    try:
        frames = sys._current_frames()
        names = {thread.ident: thread.name for thread in threading.enumerate()}  # one snapshot
        out = ["--- Python thread stacks (innermost frame last) ---\n"]
        for ident, frame in itertools.islice(frames.items(), _STDERR_STACK_THREADS):
            out.append(f"\nThread {ident:#x} ({names.get(ident)}):\n" + _format_frame_stack(frame))
        if len(frames) > _STDERR_STACK_THREADS:
            out.append(f"\n({len(frames) - _STDERR_STACK_THREADS} more threads not shown)\n")
        return "".join(out)
    except Exception as exc:  # health: allow BLE001 -- a hard-exit diagnostic path must never raise
        return f"(thread stacks unavailable: {type(exc).__name__})\n"


def _format_loop_thread_section(loop_thread_id: int) -> str:
    """The monitored loop thread's stack (``_format_frame_stack``), formatted once for both dump
    copies. ``faulthandler`` cannot be asked for one thread, and its all-threads list stops after
    100 threads, newest first: the loop thread, started before every worker, is the one it drops."""
    try:
        frame = sys._current_frames().get(loop_thread_id)
        stack = (_format_frame_stack(frame) if frame is not None
                 else "(monitored loop thread stack unavailable: thread may have exited)\n")
    except Exception as exc:  # health: allow BLE001 -- a hard-exit diagnostic path must never raise
        stack = f"(monitored loop thread stack unavailable: {type(exc).__name__})\n"
    return "--- monitored gateway loop thread stack ---\n" + stack


def arm_shutdown_watchdog(
    delay_s: float, *, done_event: Optional[threading.Event] = None,
    snapshot_fn: Optional[Callable[[], dict[str, Any]]] = None, exit_code: int = 1,
    dump_path: Optional[Path] = None, name: str = "gateway-shutdown-watchdog") -> threading.Event:
    """Arm a daemon-thread hard-exit backstop for a wedged shutdown path: exits quietly if
    ``done_event`` is set within ``delay_s``, else dumps diagnostics and ``os._exit(exit_code)``.
    Never raises; returns ``done_event`` for disarming."""
    done = done_event if done_event is not None else threading.Event()
    delay = _coerce_float(delay_s, DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S)
    if delay <= 0:
        return done

    def _watchdog() -> None:
        deadline = time.monotonic() + delay  # chunked wait so a late disarm is observed within ~1s
        while time.monotonic() < deadline:
            if done.wait(timeout=min(deadline - time.monotonic(), 1.0)):
                return
        if done.is_set():
            return
        try:
            snapshot = snapshot_fn() if snapshot_fn is not None else None
        except Exception as exc:
            snapshot = {"snapshot_error": repr(exc)}
        target = dump_path if dump_path is not None else get_shutdown_watchdog_dump_path()
        _write_watchdog_dump(target, delay_s=delay, snapshot=snapshot)
        with contextlib.suppress(Exception):
            logger.critical("Shutdown watchdog fired after %.0fs — forcing process exit "
                            "(asyncio drain path appears wedged; see %s)", delay, target)
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        # Mirror _exit_after_graceful_shutdown: release PID file + runtime lock BEFORE the log drain
        # (never strand locks), then drain the log queue so logger.critical lands before os._exit.
        with contextlib.suppress(Exception):
            # Mirror _exit_after_graceful_shutdown: release PID file + runtime lock BEFORE the log drain
            # (locks must never be stranded), then drain the async log queue so the logger.critical above
            # actually reaches the file before os._exit bypasses atexit. (#66892)
            from gateway.status import remove_pid_file, release_gateway_runtime_lock
            remove_pid_file()
            release_gateway_runtime_lock()
        _drain_log_queue_quietly()
        _mark_exited_quietly(exit_code, "shutdown_watchdog")
        _hard_exit(exit_code)
    try:
        threading.Thread(target=_watchdog, daemon=True, name=name).start()
    except Exception:
        logger.debug("Failed to arm shutdown watchdog", exc_info=True)
    return done


@contextlib.contextmanager
def disarm_after_teardown(done_event: threading.Event, shutdown_event: Optional[asyncio.Event] = None,
                          owner: Any = None) -> Iterator[None]:
    """Disarm the shutdown watchdog only once the teardown it guards has run to completion.

    A teardown that raises, or is cancelled, before ``shutdown_event`` is set leaves the stop as
    unfinished as one that hangs: nothing releases ``wait_for_shutdown()``, so the process would stay
    up holding its lock until SIGKILL (#158360). The watchdog stays armed and forces the exit on its
    leash. Once ``shutdown_event`` is set the caller runs the shutdown tail and exits on its own, as
    after a completed teardown, so a later raise disarms too. Either ending is logged here, because
    the watchdog's later stack dump cannot show an exception that has unwound. ``owner`` (the runner)
    gets ``_stop_guard_entered``, so a caller can tell a failure this guard logged from one before it."""
    if owner is not None:
        owner._stop_guard_entered = True
    try:
        yield
    except Exception:
        if shutdown_event is not None and shutdown_event.is_set():
            logger.exception("Gateway stop failed after the shutdown began; the shutdown tail still runs")
            done_event.set()
        else:
            logger.exception("Gateway stop failed; the shutdown watchdog stays armed to force the exit")
        raise
    except BaseException as exc:
        logger.warning("Gateway stop interrupted (%s); the shutdown watchdog stays armed to force the exit",
                       type(exc).__name__)
        raise
    done_event.set()


async def _tick_socket_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer a liveness ping with one byte; never raises. Runs on the gateway loop, so a reply
    witnesses loop schedulability; the write is a socket-buffer copy (no fsync), immune to the
    stalls that age the heartbeat."""
    try:
        writer.write(b"1")
        await writer.drain()
    except Exception:
        pass
    finally:  # close even on CancelledError (BaseException), as on BASE
        with contextlib.suppress(Exception):
            writer.close()


def _sweep_stale_tick_sockets(own_path: Path) -> None:
    """Unlink loop-tick socket nodes left by dead PIDs (POSIX only; never raises).
    create_unix_server removes a leftover node at OUR path (os._exit / SIGKILL skip the
    finally-unlink) but not SIBLING nodes from other dead PIDs. os.kill(pid, 0) is a liveness
    probe only on POSIX (Windows would TerminateProcess)."""
    try:
        for stale in (p for p in own_path.parent.glob("gateway.loop-tick.*.sock") if p != own_path):
            try:
                os.kill(int(stale.name.split(".")[-2]), 0)  # windows-footgun: ok — POSIX-only
            except (ValueError, IndexError, OSError):
                stale.unlink(missing_ok=True)
    except Exception:
        logger.debug("stale loop-tick socket sweep failed", exc_info=True)


async def loop_heartbeat_forever(
    *, interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S, start_time: Optional[float] = None,
    home: Optional[Path] = None, should_continue: Optional[Callable[[], bool]] = None) -> None:
    """Rewrite the loop heartbeat file on a cadence until cancelled / gated off. Runs on the
    gateway loop so a frozen loop lets the file age for monitors. The fsync write goes to a thread
    (inline, a stalled filesystem blocked the loop inside its own heartbeat and the liveness
    watchdog killed it: WSL2 fsync stalls p99 31s / max 112s vs a ~90-120s budget) but is *awaited*,
    never fire-and-forget: an unawaited task would keep the file fresh while the loop was wedged,
    and one in-flight write at a time keeps a long stall from queuing a thread per interval.
    Off-loop, file freshness no longer proves loop schedulability, so this task also arms a
    loop-scheduling witness (``_tick_socket_handler``, flagged as ``loop_tick_socket``); probes must
    require the witness to agree before classifying WEDGED."""
    interval = _coerce_float(interval_s, DEFAULT_HEARTBEAT_INTERVAL_S, floor=1.0)
    # The witness exposes only a scheduling ping, not control/auth operations. Reuse its
    # loopback transport when AF_UNIX is unavailable or the encoded address will not fit;
    # consumers already discover this port in the heartbeat, independent of their TMPDIR.
    from gateway.control_socket import _fits_sun_path
    tick_server = tick_socket_path = tick_tcp_port = None
    try:
        unix_path = get_loop_tick_socket_path(home) if os.name == "posix" else None
        if unix_path is not None and _fits_sun_path(unix_path):
            tick_socket_path = unix_path
            tick_socket_path.parent.mkdir(parents=True, exist_ok=True)
            _sweep_stale_tick_sockets(tick_socket_path)
            tick_server = await asyncio.start_unix_server(_tick_socket_handler,
                                                          path=str(tick_socket_path))
        else:
            tick_server = await asyncio.start_server(_tick_socket_handler, host="127.0.0.1", port=0)
            for _s in tick_server.sockets or []:
                with contextlib.suppress(Exception):
                    if isinstance(_sname := _s.getsockname(), tuple) and len(_sname) >= 2:
                        tick_tcp_port = int(_sname[1])
                        break
    except Exception:
        tick_server = tick_tcp_port = None
        logger.warning("Loop tick socket unavailable — liveness probes will have no "
                       "loop-scheduling witness and will not escalate on a stale heartbeat",
                       exc_info=True)
    extra = {"loop_tick_socket": tick_server is not None, "loop_tick_tcp_port": tick_tcp_port}
    try:
        while True:  # first write is immediate so monitors see a fresh file at once
            try:
                await asyncio.to_thread(write_loop_heartbeat, start_time=start_time, home=home,
                                        extra=extra)
            except Exception:  # write_loop_heartbeat never raises: executor problem, keep the task
                logger.debug("Loop heartbeat write failed off-loop", exc_info=True)
            if should_continue is not None and not should_continue():
                return
            await asyncio.sleep(interval)
            if should_continue is not None and not should_continue():
                return
    finally:
        if tick_server is not None:
            tick_server.close()
            with contextlib.suppress(Exception):
                await tick_server.wait_closed()
            if tick_socket_path is not None:
                with contextlib.suppress(Exception):
                    tick_socket_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Loop-lag diagnostic watcher (hermes-gil E2: M3-lag-watchdog-law + M4-lag-watchdog-engine)
# ---------------------------------------------------------------------------

#: Exact committed-spec DDL bytes (spec 04fbd853…, ``module_ddl.lag_dump_records``). The row-level
#: CHECKs ARE the law's red case (spec proof refusals R1–R4): a sub-threshold lag, an unnamed
#: thread, an invalid-JSON payload or a process exit are refused by the schema itself. The evidence
#: seed script asserts these bytes byte-equal against the committed spec artifact before trusting
#: any DB built from them. Executed verbatim (never "IF NOT EXISTS") so ``sqlite_master.sql``
#: stays byte-equal to the spec DDL; re-creating an existing table is the accepted "already
#: exists" no-op.
LAG_DUMP_RECORDS_DDL = """CREATE TABLE lag_dump_records (
  dump_id TEXT PRIMARY KEY,
  lag_ms INTEGER NOT NULL,
  lag_threshold_ms INTEGER NOT NULL CHECK (lag_threshold_ms > 0),
  named_thread TEXT NOT NULL CHECK (length(named_thread) > 0),
  window_start TEXT NOT NULL CHECK (julianday(window_start) IS NOT NULL),
  dump_payload_json TEXT NOT NULL CHECK (json_valid(dump_payload_json)),
  process_exited INTEGER NOT NULL CHECK (process_exited = 0),
  CHECK (lag_ms > lag_threshold_ms)
);"""

_LOOP_LAG_DUMP_SEQ = itertools.count(1)


def _as_int_ms(value: Any) -> int:
    """Milliseconds as an INTEGER (SQLite INTEGER column), ceiling-rounded so a float just above
    the threshold can never round DOWN into the schema's ``lag_ms > lag_threshold_ms`` refusal."""
    return math.ceil(float(value))


def get_loop_lag_dump_dir(home: Optional[Path] = None) -> Path:
    """``<HERMES_HOME>/logs/loop-lag/`` — the law's named-thread dump sink for the lag diagnostic."""
    return _home(home).joinpath(*_LOOP_LAG_DUMP_RELATIVE)


def _loop_lag_dump_id() -> str:
    return (f"loop-lag-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}"
            f"-pid{os.getpid()}-{next(_LOOP_LAG_DUMP_SEQ)}")


def _loop_lag_instrument_header() -> dict[str, Any]:
    """Stage I I1/I7 header extras: monotonic start, requests in flight by route, last GC
    start/end/duration, thread count, ws clients, RSS/swap.  Best effort and BOUNDED: the snapshot
    runs on a helper thread and is abandoned after 0.25 s, so a registry lock held by the stalled
    loop (or a slow memory read) can never hold the watchdog thread."""
    out: dict[str, Any] = {}
    def _run() -> None:
        try:
            from gateway.stall_instruments import snapshot
            out.update(snapshot())
        except Exception:
            out.update({"monotonic_start": time.monotonic(),
                        "thread_count": threading.active_count()})
    worker = threading.Thread(target=_run, name="loop-lag-snapshot", daemon=True)
    try:
        worker.start()
        worker.join(0.25)
    except Exception:
        pass
    return out if worker.is_alive() is False else {}


def _format_loop_thread_section_for(header: dict[str, Any]) -> str:
    """I1: the dump writes the LOOP thread's stack FIRST.  ``_loop_traceback_dump``
    (faulthandler, all threads) stops after 100 threads, newest first, so on a 100+ thread
    gateway the loop thread — the one that matters — is the thread it drops."""
    loop_thread_id = header.get("loop_thread_id")
    if not isinstance(loop_thread_id, int):
        return ""
    return _format_loop_thread_section(loop_thread_id)


def _append_loop_lag_recovery(dump_file: Any, *, recovered_monotonic: float,
                              lag_ms: float) -> None:
    """I1 'monotonic recovery': the probe that fired the dump runs when the loop breathes
    again; that instant closes the block in the same dump file."""
    if not dump_file:
        return
    with contextlib.suppress(Exception), open(str(dump_file), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "loop_lag_recovered", "pid": os.getpid(),
                             "recovered_monotonic": recovered_monotonic,
                             "lag_ms": round(lag_ms, 3),
                             "recovered_at": datetime.now(UTC).isoformat()}, default=str) + "\n")
        fh.flush()


def _write_loop_lag_dump(dump_dir: Path, header: dict[str, Any]) -> Path:
    """Best-effort named-thread dump under the loop-lag sink: a JSON header naming the blocked
    loop thread and the law values, the LOOP thread's stack first (I1), then an all-thread
    faulthandler dump.  Mirrors ``_write_watchdog_dump``'s file format so stack-dump readers
    parse both; never raises past the caller's own suppression."""
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = dump_dir / f"loop-lag-{ts}-pid{os.getpid()}-{next(_LOOP_LAG_DUMP_SEQ)}.log"
    # I1: the loop-thread section is captured FIRST, before the snapshot (which may take a lock
    # or run the bounded sysctl fallback), so the stack is as close to the stall as possible.
    loop_section = ""
    with contextlib.suppress(Exception):  # a section failure must not cost the all-thread dump
        loop_section = _format_loop_thread_section_for(header)
    with contextlib.suppress(OSError):  # unwritable dir: skip only the file copy
        dump_dir.mkdir(parents=True, exist_ok=True)
    # The payload header + loop-thread stack + all-thread dump are persisted FIRST: the optional
    # instrument extras (snapshot(): registry locks, memory read) are appended AFTER, so a held
    # instrument lock can never delay the stack dump while the stall is live.
    with contextlib.suppress(Exception), open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(header, default=str) + "\n")
        if loop_section:
            fh.write(loop_section)
            fh.flush()
        fh.write("--- faulthandler dump (all threads) ---\n")
        fh.flush()
        try:
            faulthandler.dump_traceback(file=fh, all_threads=True)
        except Exception:  # health: allow BLE001 -- best-effort diagnostics dump: a failing write must not mask shutdown
            fh.write("(faulthandler.dump_traceback failed)\n")
        fh.write("--- end dump ---\n")
        with contextlib.suppress(Exception):
            _extras = _loop_lag_instrument_header()
            fh.write(json.dumps({"event": "loop_lag_dump_extras", "pid": os.getpid(), **_extras},
                                default=str) + "\n")
            fh.flush()
        fh.flush()
    return path


def record_loop_lag_dump(
    record_path: str | Path | sqlite3.Connection, *, lag_ms: float,
    lag_threshold_ms: float, named_thread: str, window_start: str | datetime,
    dump_payload: str | dict[str, Any] | list, dump_id: Optional[str] = None,
    process_exited: int = 0,
) -> str:
    """M4 op ``record_loop_lag_dump`` — write exactly one ``lag_dump_records`` row (spec DDL).

    Fail-closed refusals in the spec's own order: a lag at or below the threshold (refusal R1's
    clause), an empty ``named_thread`` (R2), an invalid-JSON payload (R3), ``process_exited != 0``
    (R4). A dump recorded while the ``lag_dump_threshold_ms`` law parameter row is absent from the
    target DB is NOT refused here — the spec's fail-closed arm for a missing law row is the V12
    finding-row query, not a write refusal. Returns the ``dump_id`` written; raises ``ValueError``
    on every refusal and ``sqlite3.IntegrityError`` if the schema itself rejects the row.
    """
    threshold = _as_int_ms(lag_threshold_ms)
    if threshold <= 0:
        raise ValueError(f"lag_threshold_ms must be > 0 (got {lag_threshold_ms!r})")
    lag = _as_int_ms(lag_ms)
    if lag <= threshold:
        raise ValueError(f"lag_ms {lag} <= lag_threshold_ms {threshold}: sub-threshold lag refused")
    if not isinstance(named_thread, str) or not named_thread:
        raise ValueError("named_thread must be a non-empty string: unnamed thread refused")
    if isinstance(dump_payload, str):
        try:
            json.loads(dump_payload)
        except ValueError as exc:
            raise ValueError(f"dump_payload is not valid JSON: {exc}") from exc
        payload_json = dump_payload
    else:
        payload_json = json.dumps(dump_payload, default=str)
    if int(process_exited) != 0:
        raise ValueError(f"process_exited must be 0 (got {process_exited!r}): the lag watcher never exits")
    if isinstance(window_start, datetime):
        window_start = window_start.isoformat()
    if not isinstance(window_start, str) or not window_start:
        raise ValueError("window_start must be a non-empty ISO-8601 timestamp")
    dump_id = dump_id if dump_id is not None else _loop_lag_dump_id()
    if not isinstance(dump_id, str) or not dump_id:
        raise ValueError("dump_id must be a non-empty string")

    owns_conn = not isinstance(record_path, sqlite3.Connection)
    conn = sqlite3.connect(str(record_path), timeout=5.0) if owns_conn else record_path
    try:
        try:  # exact spec bytes first (sqlite_master.sql stays byte-equal to the spec DDL)
            conn.execute(LAG_DUMP_RECORDS_DDL)
            conn.commit()
        except sqlite3.OperationalError as exc:
            if "already exists" not in str(exc):
                raise
        if not conn.execute("SELECT julianday(?) IS NOT NULL", (window_start,)).fetchone()[0]:
            raise ValueError(f"window_start {window_start!r} is not julianday-parseable: refused")
        conn.execute(
            "INSERT INTO lag_dump_records (dump_id, lag_ms, lag_threshold_ms, named_thread, "
            "window_start, dump_payload_json, process_exited) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (dump_id, lag, threshold, named_thread, window_start, payload_json))
        conn.commit()
    finally:
        if owns_conn:
            conn.close()
    return dump_id


class _LoopLagWatchdogHandle:
    """Cancelable owner of the loop-lag diagnostic thread plus its in-memory probe/dump records
    (the probe deltas are the law's observable heartbeat; T2 asserts them)."""

    def __init__(self, stop_event: threading.Event, thread: threading.Thread, state: dict[str, Any]):
        self._state = state
        self.stop, self.join, self.is_alive = stop_event.set, thread.join, thread.is_alive

    def probe_records(self) -> tuple[dict[str, Any], ...]:
        """Snapshot of every completed schedule-vs-run probe: the scheduled wall time, the
        measured ``delta_ms`` (schedule → run) and whether that probe fired a lag dump."""
        with self._state["lock"]:
            return tuple(self._state["probes"])

    def dump_records(self) -> tuple[dict[str, Any], ...]:
        """Snapshot of every fired lag dump (payload + written ``dump_id``)."""
        with self._state["lock"]:
            return tuple(self._state["dumps"])

    def heartbeat_deltas_ms(self) -> tuple[float, ...]:
        """``delta_ms`` per completed probe — the law's heartbeat deltas; outside a deliberate
        block these stay ``<= heartbeat_period_ms``."""
        return tuple(p["delta_ms"] for p in self.probe_records())


def start_loop_lag_watchdog(
    loop: asyncio.AbstractEventLoop, *,
    heartbeat_period_ms: float = DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS,
    lag_dump_threshold_ms: float = DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS,
    home: Optional[Path] = None, dump_dir: Optional[Path] = None,
    record_path: Optional[str | Path | sqlite3.Connection] = None,
    probe_poll_s: float = 0.05, name: str = "gateway-loop-lag-watchdog",
) -> Optional[_LoopLagWatchdogHandle]:
    """Start the M3 loop-lag diagnostic watcher on an OS thread beside the loop.

    Schedule-vs-run heartbeat: every ``heartbeat_period_ms`` a probe callback is scheduled on the
    loop (``call_soon_threadsafe``) and the watcher measures scheduled→run. Outside a stall the
    delta stays well under the period; a delta crossing ``lag_dump_threshold_ms`` writes a
    named-thread dump under ``<HERMES_HOME>/logs/loop-lag/`` plus one ``lag_dump_records`` row at
    ``record_path`` (when given) — log + dump, and the process NEVER exits on it. The dump fires
    while the block is live (the blocked thread's stacks are the payload), at most once per
    pending probe, so a single stall records exactly one row. Arm from the loop thread: the
    blocked-thread name is captured at arm time and refined by every probe that runs.
    """
    period_ms = _coerce_float(heartbeat_period_ms, DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS, floor=1.0)
    threshold_ms = _coerce_float(lag_dump_threshold_ms, DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS, floor=1.0)
    poll_s = _coerce_float(probe_poll_s, 0.05, floor=0.005)
    stop_event = threading.Event()
    _loop_thread_id = getattr(loop, "_thread_id", None)
    state: dict[str, Any] = {"lock": threading.Lock(), "probes": [], "dumps": [],
                             "loop_thread_name": threading.current_thread().name,
                             "loop_thread_id": _loop_thread_id if isinstance(_loop_thread_id, int)
                             else threading.get_ident()}
    dump_root = dump_dir if dump_dir is not None else get_loop_lag_dump_dir(home)

    def _probe(ran: dict[str, Any]) -> None:  # ON the loop thread: its dispatch IS the measurement
        ran["thread_name"] = threading.current_thread().name
        ran["ran_at"] = time.monotonic()
        ran["done"].set()

    def _fire(scheduled_wall: str, elapsed_s: float) -> None:
        named = state["loop_thread_name"]
        lag = _as_int_ms(elapsed_s * 1000.0)  # crossed the threshold already: strictly above it
        fired_monotonic = time.monotonic()
        payload = {"event": "loop_lag_dump", "pid": os.getpid(), "named_thread": named,
                   "lag_ms": lag, "lag_threshold_ms": _as_int_ms(threshold_ms),
                   "heartbeat_period_ms": period_ms, "probe": "schedule-vs-run",
                   "window_start": scheduled_wall, "fired_at": datetime.now(UTC).isoformat(),
                   "loop_thread_id": state.get("loop_thread_id"),
                   "block_started_monotonic": fired_monotonic - elapsed_s,
                   "fired_monotonic": fired_monotonic,
                   "process_exited": 0}
        try:
            payload["dump_file"] = str(_write_loop_lag_dump(dump_root, payload))
        except Exception:
            logger.debug("Loop-lag dump file write failed", exc_info=True)
        with contextlib.suppress(Exception):  # the law's "log + dump, no process exit"
            logger.warning("Gateway loop lag %d ms > %d ms threshold on thread %r — dumped "
                           "all-thread stacks under %s; continuing (no process exit).",
                           lag, _as_int_ms(threshold_ms), named, dump_root)
        dump_id = None
        if record_path is not None:
            try:
                dump_id = record_loop_lag_dump(
                    record_path, lag_ms=lag, lag_threshold_ms=_as_int_ms(threshold_ms),
                    named_thread=named, window_start=scheduled_wall, dump_payload=payload)
            except Exception:
                logger.error("Gateway loop-lag dump row refused at %s", record_path, exc_info=True)
        with state["lock"]:
            state["dumps"].append({**payload, "dump_id": dump_id})

    def _watchdog() -> None:
        period_s, threshold_s = period_ms / 1000.0, threshold_ms / 1000.0
        while not stop_event.wait(timeout=period_s):
            scheduled_mono = time.monotonic()
            scheduled_wall = datetime.now(UTC).isoformat()
            ran: dict[str, Any] = {"done": threading.Event()}
            try:
                loop.call_soon_threadsafe(_probe, ran)
            except RuntimeError:  # loop closed for good: nothing left to diagnose
                return
            except Exception:
                logger.debug("Failed to schedule loop-lag probe", exc_info=True)
                return
            dumped = False
            while not ran["done"].wait(timeout=poll_s):  # chunked wait: a stop() mid-block is honoured
                if stop_event.is_set():
                    return
                elapsed = time.monotonic() - scheduled_mono
                if not dumped and elapsed > threshold_s:  # fire while the block is LIVE
                    dumped = True
                    with contextlib.suppress(Exception):
                        _fire(scheduled_wall, elapsed)
            if stop_event.is_set():
                return
            if dumped:
                # I1 monotonic recovery: the probe ran, so the loop is breathing again -- the wait
                # above only returns once ran["done"] is set, i.e. ran["ran_at"] is the loop's own
                # monotonic clock at dispatch.  One recovery line per dump.
                recovered_monotonic = ran.get("ran_at")
                if recovered_monotonic is not None:
                    with state["lock"]:
                        last_dump = state["dumps"][-1] if state["dumps"] else None
                    if last_dump is not None:
                        _append_loop_lag_recovery(
                            last_dump.get("dump_file"), recovered_monotonic=recovered_monotonic,
                            lag_ms=(recovered_monotonic - scheduled_mono) * 1000.0)
            with state["lock"]:  # probes refine the loop-thread name (arm-time capture is the fallback)
                if "thread_name" in ran:
                    state["loop_thread_name"] = ran["thread_name"]
                state["probes"].append(
                    {"scheduled_at": scheduled_wall,
                     "delta_ms": (ran["ran_at"] - scheduled_mono) * 1000.0,
                     "lag_dump_fired": dumped})

    from agent.memory_provider import spawn_context_thread
    thread = spawn_context_thread(_watchdog, daemon=True, name=name)
    try:
        thread.start()
    except Exception:
        logger.debug("Failed to start gateway loop lag watchdog", exc_info=True)
        return None
    return _LoopLagWatchdogHandle(stop_event, thread, state)
