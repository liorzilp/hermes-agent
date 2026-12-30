"""Stage I loop-stall instruments (plan Rev 38 §5 I1, I2, I6, I7, I8, I9) — no behaviour change.

One import-only module the gateway arms once from ``GatewayRunner._start_loop_liveness_guards``
(``gateway/run_startup.py``).  Everything here is an INSTRUMENT: it observes and logs, it
never changes what the gateway serves.  Each piece is independently guarded, so a failure in
one instrument can never break startup or a request.

Contents
--------
I8  LoopTickProbe      bare loop callback on the 100 ms monotonic deadline grid
                       (next_deadline = max(prev + 100 ms, now)); every tick appended to a
                       250 ms-flushed JSONL file by an OS thread (the loop never does I/O).
                       Seq numbers + heartbeat lines: a gap > 1 s is a blind period.
I2  install_gc_callbacks  gc.callbacks: logs every collection > 250 ms (generation, phase,
                       duration) and keeps the last collection's start/end/duration for I1.
I1  snapshot()         header data for the loop-lag dump: requests in flight by route, last GC,
                       thread count, ws clients, RSS, swap (the monotonic block start is written
                       by the watchdog's own _fire payload, not here).
I9  StallDxHttpMiddleware  logs one line per gateway HTTP request with the desktop's
                       X-Hermes-Request-Id: arrival (mono + wall), first-byte ms, total ms,
                       status, error and whether the client had already given up.
I6  install_resource_warnings  turns ResourceWarning on (default filter ignores them) and
                       routes warnings to the log.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import itertools
import json
import logging
import os
import sys
import threading
import time
import uuid
import warnings
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

GC_LOG_THRESHOLD_MS = 250.0
I8_PERIOD_S = 0.1
I8_HEARTBEAT_S = 0.25

# ----------------------------------------------------------------------------- I1 / I9 HTTP


class _HttpInFlight:
    """Requests in flight by path/route (the I1 dump header's ``requests_in_flight``)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[int | None, str] = {}
        self._counts: dict[str, int] = collections.Counter()
        self._ids = itertools.count(1)
        self.requests_total = 0

    def begin(self, label: str = "(routing)") -> int:
        token = next(self._ids)
        with self._lock:
            self._tokens[token] = label
            self._counts[label] += 1
            self.requests_total += 1
        return token

    def set_route(self, token: int | None, route: str) -> None:
        with self._lock:
            old = self._tokens.get(token)
            if old is None or old == route:
                return
            self._counts[old] -= 1
            if self._counts[old] <= 0:
                self._counts.pop(old, None)
            self._tokens[token] = route
            self._counts[route] += 1

    def end(self, token: int | None) -> None:
        with self._lock:
            old = self._tokens.pop(token, None)
            if old is not None:
                self._counts[old] -= 1
                if self._counts[old] <= 0:
                    self._counts.pop(old, None)

    def snapshot(self) -> dict:
        with self._lock:
            by_route = dict(sorted(self._counts.items(), key=lambda kv: -kv[1])[:8])
            return {"total": sum(self._counts.values()), "by_route": by_route,
                    "requests_total": self.requests_total}


HTTP_IN_FLIGHT = _HttpInFlight()

# ----------------------------------------------------------------- I9 delayed-outcome episode keys
# Delayed outcomes (plan Rev 38 5 I9): a worker receipt, a session-lease renewal/release and a cron
# claim each start on one log line and finish (or fail late) on another.  Both lines print the SAME
# episode key (request/session id + worker/claim id), so the join is provable from the logs.
# Observation only: episode_key never raises and episode_log never raises.

EPISODE_FIELD_MAX = 160


def episode_key(*parts) -> str:
    """One whitespace-free episode key from id parts ('|'-joined; empty parts dropped)."""
    try:
        tokens = ["_".join(str(part).split()) for part in parts if part not in (None, "")]
        return "|".join(tokens) or "-"
    except Exception:
        return "-"


def _episode_token(value) -> str:
    try:
        return "_".join(str(value).split())[:EPISODE_FIELD_MAX] or "-"
    except Exception:
        return "-"


def episode_log(log, level, kind: str, phase: str, key: str, **fields) -> None:
    """Log one ``stall-dx episode`` line: kind, phase, key and sorted key=value fields."""
    try:
        extra = "".join(f" {name}={_episode_token(value)}" for name, value in sorted(fields.items()))
        log.log(level, "stall-dx episode kind=%s phase=%s key=%s%s", kind, phase, key, extra)
    except Exception:
        pass


def worker_receipt_key(params, kind: str) -> str:
    """Episode key for a worker receipt (owner and worker compute the same key): session id +
    worker execution id + the request sequence (register/adopt carry no sequence: the call kind)."""
    try:
        scope = params if isinstance(params, dict) else {}
        seq = scope.get("sequence")
        return episode_key(scope.get("session_id"), scope.get("execution_id"),
                           seq if seq not in (None, "") else kind)
    except Exception:
        return "-"


def cron_run_claim_key(job_id, claim) -> str:
    """Episode key for a one-shot run_claim. Its owner names only host:pid (no per-acquisition
    token), so the claim's ``at`` stamp is part of the key: two acquisitions in one process differ."""
    try:
        scope = claim if isinstance(claim, dict) else {}
        return episode_key(job_id, scope.get("by"), scope.get("at"))
    except Exception:
        return "-"


# I1 'ws clients': every WebSocket the gateway has ACCEPTED (ws accepted), removed at `ws closed` --
# including peers still in setup before gateway.ready and peers never attached to a session.
_WS_PEERS: set[int] = set()
_WS_PEERS_LOCK = threading.Lock()


def register_ws_peer(transport) -> None:
    with _WS_PEERS_LOCK:
        _WS_PEERS.add(id(transport))


def unregister_ws_peer(transport) -> None:
    with _WS_PEERS_LOCK:
        _WS_PEERS.discard(id(transport))


class StallDxHttpMiddleware:
    """I9 HTTP correlation + I1 in-flight counter.  Pure ASGI (NOT BaseHTTPMiddleware).  The
    downstream app's own ``receive()`` calls are wrapped so ``http.disconnect`` is noticed; the
    middleware itself initiates NO receive while the app is served, and only ONE non-blocking
    peek -- just before the final response body is forwarded -- skipped for ``Expect: 100-continue``
    requests, which are therefore never walked into a 100 Continue before the handler decides.  The response is never altered.

    Log line (gateway.log, INFO gateway.stall_instruments), one per completed request:
      stall-dx http id=<desktop id or gw-<id>> route=<path> status=<code> arrived_mono=<t>
                 dispatch_ms=<arrival -> inner app entry> service_ms=<inner entry -> done>
                 first_byte_ms=<response start> total_ms=<all> client_gone=<bool>
                 arrived_wall=<iso> error=<exc type or None>
    ``client_gone`` is TRI-STATE: ``True`` when a disconnect was observed (app receive, a failing
    send, or the pre-body peek) and ``none`` when no disconnect was seen -- ``none`` is "not
    observed", not a claim that the client was still there (ASGI cannot tell after the response is
    complete, so a reset during the final body drain is not observable).
    ``dispatch_ms`` is stamped by the inner (dashboard) instance when an outer instance exists
    (a readiness 503 or a dashboard-mount wait is QUEUE time, not service); ``none`` when no inner
    stamp was made (the request never reached the dashboard app).
    ``arrived_mono``/``arrived_wall`` are stamped at ASGI scope entry (the earliest instant the
    application can observe).  ``first_byte_ms`` is arrival -> ``http.response.start``;
    ``total_ms`` is arrival -> response body complete.  ``client_gone`` is True when the app saw
    an ``http.disconnect`` message while the request was being served, or when a non-blocking
    peek on the receive channel sees one just BEFORE the final response body is forwarded (a real
    server answers ``http.disconnect`` only while the response is unfinished -- uvicorn returns it
    unconditionally once ``response_complete`` -- so peeking after the response would call every
    normal request "gone").  The peek is SKIPPED for ``Expect: 100-continue`` requests so this
    middleware never walks uvicorn into sending a 100 Continue the handler did not ask for.
    KNOWN BLIND SPOT: the peek runs before the final body is forwarded, so a client that resets
    while that final send is blocked on socket drain is logged ``client_gone=none`` (unobserved).
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        if scope.get("hermes.stall_dx_http"):
            # Instrumented by an outer layer (gateway ingress): stamp the instant the request
            # reaches this inner app so the OUTER line can split queue/mount wait from service.
            with contextlib.suppress(Exception):
                scope.setdefault("hermes.stall_dx_dispatch_mono", time.monotonic())
            return await self.app(scope, receive, send)
        with contextlib.suppress(Exception):
            scope["hermes.stall_dx_http"] = True
        t0 = time.monotonic()
        arrived_wall = datetime.now(timezone.utc).isoformat()
        path = scope.get("path") or "(routing)"
        try:
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in (scope.get("headers") or [])}
            rid = (hdrs.get("x-hermes-request-id") or "").strip() or f"gw-{uuid.uuid4().hex[:16]}"
        except Exception:
            rid = f"gw-{uuid.uuid4().hex[:16]}"
        try:
            expect_100 = (hdrs.get("expect", "").strip().lower() == "100-continue")
        except Exception:
            expect_100 = False
        try:
            token = HTTP_IN_FLIGHT.begin(path)   # path at once: the dump reads it mid-flight
        except Exception:
            token = None
        state = {"status": "?", "first_byte": None, "disconnected": False, "error": None,
                 "stash": []}   # messages the peek read that the app has not asked for yet

        async def _peek_disconnect() -> None:
            """Non-blocking receive-channel peek: take a message only if it is already there.
            Cancellation of THIS request is never swallowed: the peek task is cancelled and the
            CancelledError propagates to the caller."""
            peek = asyncio.ensure_future(receive())
            try:
                await asyncio.sleep(0)
                if peek.done() and not peek.cancelled():
                    msg = peek.result()
                    if isinstance(msg, dict) and msg.get("type") == "http.disconnect":
                        state["disconnected"] = True
                    elif isinstance(msg, dict):
                        state["stash"].append(msg)   # hand it back to the app's next receive()
            finally:
                if not peek.done():
                    peek.cancel()
                    # asyncio.wait, not `await peek`: the child's own CancelledError is absorbed
                    # by wait(), while a cancellation of THIS request still propagates.  Bounded so
                    # a receive() that ignores cancellation cannot hold the final send.
                    with contextlib.suppress(Exception):
                        await asyncio.wait({peek}, timeout=0.05)
                if not peek.cancelled():
                    with contextlib.suppress(Exception):
                        peek.exception()

        async def wrapped_receive():
            if state["stash"]:
                return state["stash"].pop(0)
            message = await receive()
            with contextlib.suppress(Exception):
                if message.get("type") == "http.disconnect":
                    state["disconnected"] = True
            return message

        async def wrapped_send(message):
            with contextlib.suppress(Exception):
                if message.get("type") == "http.response.start":
                    state["first_byte"] = time.monotonic()
                    state["status"] = message.get("status", "?")
            if (message.get("type") == "http.response.body" and not message.get("more_body", False)
                    and not state["disconnected"] and not expect_100):
                # Before the final body goes out: the response is still unfinished, so the peek
                # only sees a disconnect a real server already knows about.  An instrument
                # failure (never a cancellation -- that propagates) must not stop the send.
                with contextlib.suppress(Exception):
                    await _peek_disconnect()
            try:
                await send(message)
            except BaseException:
                # A send that fails (the socket is gone) means the client gave up on this request.
                state["disconnected"] = True
                raise

        try:
            await self.app(scope, wrapped_receive, wrapped_send)
        except BaseException as exc:  # logged, then re-raised unchanged (cancellation included)
            state["error"] = type(exc).__name__
            raise
        finally:
            t_done = time.monotonic()
            with contextlib.suppress(Exception):
                route = path
                r = scope.get("route")
                route = getattr(r, "path", route) or route
                HTTP_IN_FLIGHT.set_route(token, route)
                fb = state["first_byte"]
                d_mono = scope.get("hermes.stall_dx_dispatch_mono")
                logger.info("stall-dx http id=%s route=%s status=%s arrived_mono=%.6f "
                            "dispatch_ms=%s service_ms=%s first_byte_ms=%s total_ms=%.1f "
                            "client_gone=%s arrived_wall=%s error=%s", rid, route,
                            state["status"], t0,
                            ("%.1f" % ((d_mono - t0) * 1000.0)) if d_mono is not None else "none",
                            ("%.1f" % ((t_done - d_mono) * 1000.0)) if d_mono is not None else "none",
                            ("%.1f" % ((fb - t0) * 1000.0)) if fb is not None else "none",
                            (t_done - t0) * 1000.0,
                            True if state["disconnected"] else "none", arrived_wall,
                            state["error"])
            with contextlib.suppress(Exception):
                HTTP_IN_FLIGHT.end(token)


# ------------------------------------------------------------------------------- I2 gc


_GC_STATE: dict = {"start_mono": None, "end_mono": None, "duration_ms": None, "generation": None,
                   "collected": None, "installed": False}


def _gc_callback(phase: str, info: dict) -> None:
    """gc.callbacks: 'start' stamps the clock; 'stop' logs a collection > 250 ms.

    Under CPython 3.14's incremental collector the callback pair brackets the collection's
    work (``info['generation']`` is the generation being collected, ``info['collected']`` /
    ``info['uncollectable']`` the resulting counts — the same keys as the traditional
    collector).
    """
    needs_gc = getattr(_gc_callback, "_needs_gc", False)
    if phase == "start":
        _gc_callback._start = time.monotonic()
        # A collection in progress: clear the previous collection's end/duration/collected so
        # last_gc() read mid-collection (exactly the dump-header path) shows this collection's
        # start + generation, never a stale end from the last one.
        _GC_STATE.update({"start_mono": _gc_callback._start, "end_mono": None,
                          "duration_ms": None, "generation": info.get("generation"),
                          "collected": None})
        _gc_callback._gen = info.get("generation")
        return
    start = getattr(_gc_callback, "_start", None)
    if start is None:
        return
    dur_ms = (time.monotonic() - start) * 1000.0
    _GC_STATE.update({"end_mono": time.monotonic(), "duration_ms": dur_ms,
                      "generation": info.get("generation"), "collected": info.get("collected")})
    if dur_ms > GC_LOG_THRESHOLD_MS:
        logger.warning("stall-dx gc collection: generation=%s phase=stop duration_ms=%.1f "
                       "threshold_ms=%.0f state=collected:%s uncollectable:%s",
                       info.get("generation"), dur_ms, GC_LOG_THRESHOLD_MS,
                       info.get("collected"), info.get("uncollectable"))


def install_gc_callbacks() -> bool:
    if _gc_callback in gc.callbacks:
        return True
    gc.callbacks.append(_gc_callback)
    _GC_STATE["installed"] = True
    return True


def last_gc() -> dict:
    st = _GC_STATE
    return {"start_mono": st.get("start_mono"), "end_mono": st.get("end_mono"),
            "duration_ms": st.get("duration_ms"), "generation": st.get("generation"),
            "collected": st.get("collected")}


# -------------------------------------------------------------------- I6 ResourceWarning


def install_resource_warnings() -> None:
    """ResourceWarning is ignored by default; enable it and route warnings into the log."""
    warnings.simplefilter("default", ResourceWarning)
    logging.captureWarnings(True)


# ----------------------------------------------------------------------- I7 memory / swap


def memory_snapshot() -> dict:
    """RSS + swap (MiB) for the dump header.  psutil when importable, else a best-effort
    platform fallback; never raises."""
    out = {"rss_mb": None, "swap_mb": None, "swap_used_mb": None}
    try:
        import psutil  # type: ignore
        p = psutil.Process(os.getpid())
        out["rss_mb"] = round(p.memory_info().rss / 1048576.0, 1)
        sm = psutil.swap_memory()
        out["swap_mb"] = round(sm.total / 1048576.0, 1)
        out["swap_used_mb"] = round(sm.used / 1048576.0, 1)
        return out
    except Exception:
        pass
    try:
        import resource
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        out["rss_mb"] = round(ru / 1048576.0, 1)   # macOS: bytes (peak RSS)
    except Exception:
        pass
    try:
        import subprocess
        txt = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True,
                             timeout=1).stdout
        import re
        m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", txt)
        if m:
            out["swap_mb"] = round(float(m.group(1)), 1)
            out["swap_used_mb"] = round(float(m.group(2)), 1)
    except Exception:
        pass
    return out


def ws_client_count() -> int | None:
    """Live WebSocket connections (I1 'ws clients'): peers the gateway has ACCEPTED
    (``register_ws_peer`` at ``ws accepted``, ``unregister_ws_peer`` at ``ws closed``) --
    including peers still in setup before gateway.ready and peers not attached to a session."""
    try:
        with _WS_PEERS_LOCK:
            return len(_WS_PEERS)
    except Exception:
        return None


# ------------------------------------------------------------------------ I1 header snapshot


def snapshot() -> dict:
    """Everything the I1 dump header adds besides the monotonic start this call stamps."""
    snap: dict = {"monotonic_start": time.monotonic(),
                  "thread_count": threading.active_count(),
                  "requests_in_flight": HTTP_IN_FLIGHT.snapshot(),
                  "last_gc": last_gc(),
                  "ws_clients": ws_client_count()}
    snap.update(memory_snapshot())
    return snap


# ---------------------------------------------------------------------------- I8 loop probe


class LoopTickProbe:
    """I8 loop probe — the law grid (100 ms), every tick, non-blocking, loss detected."""

    def __init__(self, path: str, period_ms: float = I8_PERIOD_S * 1000.0,
                 heartbeat_ms: float = I8_HEARTBEAT_S * 1000.0) -> None:
        self.path = path
        self.period_s = period_ms / 1000.0
        self.heartbeat_s = heartbeat_ms / 1000.0
        self.pid = os.getpid()
        #: Bounded: if the writer thread cannot open the file (OSError) nothing drains this, so
        #: the cap keeps a dead sink from growing memory.  Tick seq numbers still expose a gap.
        self._deque: collections.deque = collections.deque(maxlen=30000)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._seq = 0
        self.lost_batches = 0
        self.evicted = 0
        #: Span of the records lost since the last successful flush (seq + monotonic bounds).
        self.lost_seq_from = None
        self.lost_seq_to = None
        self.lost_mono_from = None
        self.lost_mono_to = None
        self.lost_deadline_from = None
        self.lost_deadline_to = None
        self._next_deadline = None
        self._thread: threading.Thread | None = None
        self._handle = None

    def _note_loss(self, seq_from=None, seq_to=None, mono_from=None, mono_to=None,
                   deadline_from=None, deadline_to=None) -> None:
        """Widen the pending loss span (min/max) so a loss record can name exactly which ticks
        were dropped and the DEADLINES they missed, wherever in the window they sit."""
        for name, val, fn in (("lost_seq_from", seq_from, min), ("lost_seq_to", seq_to, max),
                              ("lost_mono_from", mono_from, min), ("lost_mono_to", mono_to, max),
                              ("lost_deadline_from", deadline_from, min),
                              ("lost_deadline_to", deadline_to, max)):
            if val is None:
                continue
            cur = getattr(self, name)
            setattr(self, name, val if cur is None else fn(cur, val))

    def stop(self) -> None:
        """Stop the tick timer; the writer drains its deque and returns (not called by the
        gateway: the probe lives for the process lifetime, its thread is a daemon)."""
        self._stop.set()
        if self._handle is not None:
            with contextlib.suppress(Exception):
                self._handle.cancel()

    def install(self, loop) -> None:
        now = time.monotonic()
        self._next_deadline = now + self.period_s
        if self._thread is None:
            self._thread = threading.Thread(target=self._writer, name="i8-loop-tick-writer", daemon=True)
            self._thread.start()
        self._deque.append(("start", self.pid, now, time.time(), self.period_s))
        self._handle = loop.call_at(loop.time() + (self._next_deadline - now), self._tick, loop)

    def _tick(self, loop) -> None:
        now = time.monotonic()
        deadline = self._next_deadline
        lateness = max(0.0, now - deadline)
        self._seq += 1
        if self._deque and len(self._deque) >= (self._deque.maxlen or 1 << 62):
            # The bounded deque is about to evict its oldest record (the writer is not draining):
            # note that record's span so the loss record covers it.
            self.evicted += 1
            _head = self._deque[0]
            if _head[0] == "tick":
                self._note_loss(_head[1], _head[1], _head[2], _head[2], _head[4], _head[4])
        self._deque.append(("tick", self._seq, now, time.time(), deadline, lateness * 1000.0))
        nxt = deadline + self.period_s
        self._next_deadline = now if now > nxt else nxt
        self._wake.set()
        self._handle = loop.call_at(loop.time() + (self._next_deadline - now), self._tick, loop)

    def _writer(self) -> None:
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        last_write = time.monotonic()
        last_seq = 0
        try:
            fh = open(self.path, "a", encoding="utf-8")
        except OSError:
            self.lost_batches += 1
            logger.warning("I8 tick file cannot be opened: %s", self.path)
            return
        with fh:
            while True:
                self._wake.wait(self.heartbeat_s)
                self._wake.clear()
                out = []
                batch_last_seq = None
                b_first_seq = b_last_seq = b_first_mono = b_last_mono = None
                b_first_dl = b_last_dl = None
                while True:
                    try:
                        rec = self._deque.popleft()
                    except IndexError:
                        break
                    if rec[0] == "start":
                        out.append(json.dumps({"t": "start", "pid": rec[1], "mono": rec[2], "wall": rec[3],
                                               "period_ms": rec[4] * 1000.0,
                                               "clock": "time.monotonic"}) + "\n")
                    else:
                        batch_last_seq = rec[1]
                        if b_first_seq is None:
                            b_first_seq, b_first_mono, b_first_dl = rec[1], rec[2], rec[4]
                        b_last_seq, b_last_mono, b_last_dl = rec[1], rec[2], rec[4]
                        out.append(json.dumps({"t": "tick", "pid": self.pid, "seq": rec[1], "mono": rec[2],
                                               "wall": rec[3], "deadline": rec[4],
                                               "lateness_ms": round(rec[5], 3)}) + "\n")
                now = time.monotonic()
                if not out and now - last_write >= self.heartbeat_s:
                    out.append(json.dumps({"t": "hb", "pid": self.pid, "mono": now,
                                           "wall": time.time(), "seq": last_seq}) + "\n")
                if out or self.lost_batches or self.evicted:
                    if self.lost_batches or self.evicted:
                        # Persist the loss signal AHEAD of the data, with the SPAN of the dropped
                        # ticks (seq + monotonic bounds), so a reader can invalidate every window
                        # that overlaps it -- first batch, tail batch or interior.
                        out.insert(0, json.dumps({"t": "loss", "pid": self.pid, "mono": now,
                                                  "batches": self.lost_batches,
                                                  "evicted": self.evicted,
                                                  "seq_from": self.lost_seq_from,
                                                  "seq_to": self.lost_seq_to,
                                                  "mono_from": self.lost_mono_from,
                                                  "mono_to": self.lost_mono_to,
                                                  "deadline_from": self.lost_deadline_from,
                                                  "deadline_to": self.lost_deadline_to}) + "\n")
                    try:
                        fh.writelines(out)
                        fh.flush()
                    except Exception:
                        # Nothing was persisted: keep last_seq BEHIND the lost batch (the next hb /
                        # tick shows a seq gap the reader reports as a blind period), count the
                        # loss and write a loss record on the next successful flush.
                        with contextlib.suppress(Exception):
                            self.lost_batches += 1
                            self._note_loss(b_first_seq, b_last_seq, b_first_mono, b_last_mono,
                                            b_first_dl, b_last_dl)
                    else:
                        last_write = now
                        self.lost_batches = 0
                        self.evicted = 0
                        self.lost_seq_from = self.lost_seq_to = None
                        self.lost_mono_from = self.lost_mono_to = None
                        self.lost_deadline_from = self.lost_deadline_to = None
                        if batch_last_seq is not None:
                            last_seq = batch_last_seq
                if self._stop.is_set() and not self._deque:
                    return


def i8_tick_path(home=None) -> str:
    """The tick file lives beside the loop-lag dumps (same ``logs/loop-lag/`` sink).  The
    process home is resolved the way the dump sink resolves it (``get_process_hermes_home``:
    ``HERMES_HOME`` or the platform default), never from a per-request profile scope."""
    if home:
        base = str(home)
    else:
        try:
            from hermes_constants import get_process_hermes_home
            base = str(get_process_hermes_home())
        except Exception:
            base = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(base, "logs", "loop-lag", f"i8-ticks-{os.getpid()}.jsonl")


_LOOP_PROBE: LoopTickProbe | None = None


def install_loop_tick_probe(loop, home=None) -> LoopTickProbe | None:
    """I8: arm the tick probe on ``loop`` (call from the loop thread).  Never raises.  Once only:
    a second call returns the armed probe instead of starting a second tick timer + writer."""
    global _LOOP_PROBE
    if _LOOP_PROBE is not None:
        return _LOOP_PROBE
    try:
        probe = LoopTickProbe(i8_tick_path(home))
        probe.install(loop)
        _LOOP_PROBE = probe
        return probe
    except Exception:
        logger.debug("I8 loop tick probe install failed", exc_info=True)
        return None


def install_all(loop, home=None) -> dict:
    """Install I2 + I6 + I8 (I1/I7/I9 are pull/import-time: the dump header reads snapshot(),
    the middleware is registered by web_server.py when this module is importable)."""
    out = {"gc_callbacks": False, "resource_warnings": False, "loop_probe": None}
    with contextlib.suppress(Exception):
        out["gc_callbacks"] = install_gc_callbacks()
    with contextlib.suppress(Exception):
        install_resource_warnings()
        out["resource_warnings"] = True
    out["loop_probe"] = install_loop_tick_probe(loop, home)
    return out
