#!/usr/bin/env python3.14
"""The E3 permit-leak / deadlock probe v3.3 — OQ-1 clause 4's release-ownership
contract, checked BEHAVIORALLY against the LANDED machinery (the landing
commits this file into planning/journey/hermes-gil/evidence/e3-turn-burst-bound/).

The contract, in four checkable fields:
  1. NO-WEDGE — acquire the full bound; the (bound+1)-th admission queues; after
     recovery it succeeds. The pipeline cannot wedge under bounded abandonment.
  2. PER-HANDLE RELEASE-ONCE IDEMPOTENCE — the HANDLE's release_once() twice
     must not free another handle's permit (per-handle idempotence, not a
     semaphore-level clamp at zero outstanding — the r4 Claude advisory).
  3. HANDLE FINALIZATION (Contract-c) — bound permits acquired through the
     landed handle contract, the bound ASSERTED EXHAUSTED (the non-vacuity
     check), then the bindings ABANDONED (handles.clear(), not `for h: del h`
     — the list holds the handles; the r4 blocker), gc.collect(), and the
     bound must be grantable again with zero door-code involvement.
  4. ADMIT-SIDE EXCEPTION RELEASE — DRIVEN THROUGH THE REAL ADMIT (v3.3): the
     structural leg requires a Try CONTAINING the awaited admission drive with a
     release-and-reraise except; the behavioral leg drives admit_api_turn_async
     itself through a stub adapter — the sentinel propagates, the runner's own
     semaphore re-grants the full bound and refuses the (BOUND+1)-th, and a CLEAN
     admission leaves exactly one permit held (the window arm).

Run (post-landing, one line, from the repo root):
cd /Users/user/.hermes/kanban/workspaces/t_5154e48b/e3-red-tree && /Users/user/.hermes/hermes-agent/.venv/bin/python
planning/journey/hermes-gil/evidence/e3-turn-burst-bound/permit_leak_probe.py
Expecting the literal verdict line:
PERMIT_LEAK_PROBE: PASS (no_wedge=True, handle_release_once=idempotent, handle_finalizer=reclaims, admit_exception_release=present)
Any other ending line — or a non-zero exit — FAILS the contract."""
import asyncio
import gc
import inspect
import sys

sys.path.insert(0, "/Users/user/.hermes/kanban/workspaces/t_5154e48b/e3-red-tree")

from gateway import session_api_turn as sat

BOUND = 2          # the exercised bound (small for determinism; the law value is 4)
ACQUIRE_TIMEOUT_S = 5.0


async def _acquire_handle(sem):
    """The landed handle contract: acquire_permit() (sync or awaited) or the
    acquire + attach_release_once composition."""
    if hasattr(sem, "acquire_permit"):
        r = sem.acquire_permit()
        if inspect.isawaitable(r):
            r = await asyncio.wait_for(r, timeout=ACQUIRE_TIMEOUT_S)
        return r
    if hasattr(sem, "attach_release_once"):
        await asyncio.wait_for(sem.acquire(), timeout=ACQUIRE_TIMEOUT_S)
        return sem.attach_release_once()
    return None


async def main() -> int:  # health: allow CC -- recorded probe linear main; splitting obscures the scenario
    results = {}

    # --- 1. NO-WEDGE ---
    sem = sat.TurnPipelineSemaphore(bound=BOUND)
    for _ in range(BOUND):
        await asyncio.wait_for(sem.acquire(), timeout=ACQUIRE_TIMEOUT_S)
    wedged = False
    try:
        await asyncio.wait_for(sem.acquire(), timeout=0.3)
        wedged = True  # should NOT happen: the bound holds
    except TimeoutError:
        wedged = False  # correct: at the bound, further admissions queue
    for _ in range(BOUND):
        sem.release_once() if hasattr(sem, "release_once") else sem.release()  # ty: ignore[not-callable]  # probe: release_once only on the handle-carrying semaphore
    await asyncio.wait_for(sem.acquire(), timeout=ACQUIRE_TIMEOUT_S)
    sem.release_once() if hasattr(sem, "release_once") else sem.release()  # ty: ignore[not-callable]  # probe: release_once only on the handle-carrying semaphore
    results["no_wedge"] = (wedged is False)

    # --- 2. PER-HANDLE RELEASE-ONCE IDEMPOTENCE ---
    # bound=2; acquire ONE handle; double-release it (idempotent => both slots free);
    # then TWO acquires must succeed and the THIRD must time out — if the double
    # release over-decremented, a slot is lost and one of the two acquires times out.
    sem2 = sat.TurnPipelineSemaphore(bound=BOUND)
    h_a = await _acquire_handle(sem2)
    if h_a is not None and hasattr(h_a, "release_once"):
        h_a.release_once()
        h_a.release_once()  # the sync-admitted/observe double path — a no-op
        ok2 = True
        try:
            for _ in range(BOUND):  # the full bound must still be grantable
                await asyncio.wait_for(sem2.acquire(), timeout=ACQUIRE_TIMEOUT_S)
            try:
                await asyncio.wait_for(sem2.acquire(), timeout=0.3)
                ok2 = False  # over-release would let a (BOUND+1)-th permit through
            except TimeoutError:
                ok2 = True
        except TimeoutError:
            ok2 = False  # the double-release lost a slot
        results["handle_release_once"] = "idempotent" if ok2 else "BROKEN_over_release"
    else:
        results["handle_release_once"] = "MECHANISM_ABSENT"

    # --- 3. HANDLE FINALIZATION (Contract-c): exhaust, abandon, reclaim ---
    sem3 = sat.TurnPipelineSemaphore(bound=BOUND)
    handles = [await _acquire_handle(sem3) for _ in range(BOUND)]
    if all(h is not None for h in handles):
        # non-vacuity: the bound IS exhausted before abandonment
        exhausted = False
        try:
            await asyncio.wait_for(sem3.acquire(), timeout=0.3)
            exhausted = False  # the bound did NOT hold — the handles are inert
        except TimeoutError:
            exhausted = True
        handles.clear()  # ABANDON every binding (the r4 blocker's cure — NOT `for h: del h`)
        gc.collect()
        ok3 = True
        try:  # EVERY bound slot must be grantable again (the r5 Claude blocker: a
             # single re-acquire passes with a partial leak — one finalizer reclaiming
             # of BOUND); then the (BOUND+1)-th must be refused.
            for _ in range(BOUND):
                await asyncio.wait_for(sem3.acquire(), timeout=ACQUIRE_TIMEOUT_S)
            try:
                await asyncio.wait_for(sem3.acquire(), timeout=0.3)
                ok3 = False  # over-reclamation would let an extra permit through
            except TimeoutError:
                ok3 = True
        except TimeoutError:
            ok3 = False  # the finalizers did not reclaim EVERY permit — partial leak
        results["handle_finalizer"] = ("reclaims" if (ok3 and exhausted)
                                       else ("VACUOUS_handles_inert" if not exhausted
                                             else "LEAKS_on_abandonment"))
    else:
        results["handle_finalizer"] = "MECHANISM_ABSENT"

    # --- 4. ADMIT-SIDE EXCEPTION RELEASE (v3.3: THE REAL-ADMIT DRIVE — the r10 seats'
    #     convergent prescription). Structural leg (GPT r10): a Try that CONTAINS the
    # awaited admission drive and carries an except-handler that releases and
    # reraises. Behavioral leg (Claude r10): drive the REAL admit_api_turn_async
    # through a stub adapter — the sentinel must propagate, the runner's semaphore
    # must re-grant the full bound and refuse the (BOUND+1)-th, and a CLEAN
    # admission must leave the permit HELD (an unconditional releasing finally
    # breaks the admission-through-observation window and fails here).
    import ast as _ast
    import types as _types
    import gateway.session_authorities as _gsa

    src = inspect.getsource(sat.admit_api_turn_async)
    tree = _ast.parse(src)
    handler_ok = False
    def _await_in_own_body(stmts):
        # the awaited ADMISSION DRIVE must sit in THIS try's own body — an await
        # inside a nested function/class definition does not count (the r11 GPT
        # blocker: the walk descended into nested defs)
        found = False
        stack = list(stmts)
        while stack:
            n = stack.pop()
            if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef,
                              _ast.ClassDef, _ast.Lambda)):
                continue
            if isinstance(n, _ast.Await):
                found = True
            stack.extend(_ast.iter_child_nodes(n))
        return found
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Try):
            if not _await_in_own_body(node.body):
                continue  # a release-bearing try NOT wrapping the drive does not count
            for h in node.handlers:
                body_src = _ast.unparse(h)
                releases = ".release_once(" in body_src or ".release(" in body_src
                reraises = body_src.rstrip().endswith("raise") or "\nraise" in body_src
                if releases and reraises:
                    handler_ok = True

    def _stub_adapter():
        return _types.SimpleNamespace(
            gateway_runner=_types.SimpleNamespace(
                config=_types.SimpleNamespace(turn_pipeline_bound=BOUND)))

    def _sentinel_steps():
        raise RuntimeError("E3_PROBE_SENTINEL")
        yield  # pragma: no cover — generator shape for run_steps_off_loop

    def _ok_steps():
        return ("stub-authority", None, {"status": "committed"})
        yield  # pragma: no cover

    _stub_authority = _types.SimpleNamespace()
    _orig_raa = _gsa.require_active_authority
    _gsa.require_active_authority = lambda *a, **k: _stub_authority  # ty: ignore[invalid-assignment]  # probe stub answers any signature
    try:
        # exception path, through the REAL admit: the sentinel must propagate
        sentinel_propagated = False
        _exc_adapter = _stub_adapter()
        try:
            await sat.admit_api_turn_async(_exc_adapter, steps=_sentinel_steps())
        except RuntimeError as exc:
            # THE SENTINEL specifically — not any RuntimeError (the r11 GPT blocker)
            sentinel_propagated = exc.args == ("E3_PROBE_SENTINEL",)  # EXACT args identity
        # the runner's own semaphore: the exception path must have released
        drive_ok = False
        try:
            _sem = sat.turn_pipeline_semaphore(_exc_adapter)
            assert _sem is not None  # probe: a configured bound always yields a semaphore
            for _ in range(BOUND):
                await asyncio.wait_for(_sem.acquire(), timeout=ACQUIRE_TIMEOUT_S)
            try:
                await asyncio.wait_for(_sem.acquire(), timeout=0.3)
                drive_ok = False  # over-release would grant a (BOUND+1)-th permit
            except TimeoutError:
                drive_ok = sentinel_propagated
        except Exception:  # health: allow BLE001 -- probe: a failing step must not abort the recorded scenario
            drive_ok = False
        # success path, through the REAL admit on a FRESH runner: the permit stays HELD
        hold_ok = False
        try:
            _ok_adapter = _stub_adapter()
            # BIND the admitted result and keep it REFERENCED through the window
            # check (Contract-c: the permit rides the handle; a dropped carrier
            # finalizes at the next gc point and would free the permit — the
            # abandonment path is FIELD 3's test, not this arm's)
            _admitted = await sat.admit_api_turn_async(_ok_adapter, steps=_ok_steps())
            _sem2 = sat.turn_pipeline_semaphore(_ok_adapter)
            assert _sem2 is not None  # probe: a configured bound always yields a semaphore
            # arithmetically correct window arm: one admission holds ONE permit, so
            # exactly BOUND-1 permits remain free — drain them, then the BOUND-th
            # acquire must TIME OUT (the admitted window holds the last permit).
            try:
                for _ in range(BOUND - 1):
                    await asyncio.wait_for(_sem2.acquire(), timeout=ACQUIRE_TIMEOUT_S)
                try:
                    await asyncio.wait_for(_sem2.acquire(), timeout=0.3)
                    hold_ok = False  # the full pool was free — no permit held
                except TimeoutError:
                    hold_ok = True   # exactly one short: the window holds it
            except TimeoutError:
                hold_ok = False  # fewer than BOUND-1 free: over-acquisition upstream
        except Exception:  # health: allow BLE001 -- probe: a failing step must not abort the recorded scenario
            hold_ok = False
    finally:
        _gsa.require_active_authority = _orig_raa

    results["admit_exception_release"] = ("present" if (handler_ok and drive_ok and hold_ok)
                                          else ("ABSENT" if not handler_ok
                                                else "BROKEN_drive" if not drive_ok
                                                else "BROKEN_window_leak"))

    ok = (results["no_wedge"] is True
          and results["handle_release_once"] == "idempotent"
          and results["handle_finalizer"] == "reclaims"
          and results["admit_exception_release"] == "present")
    print(f"PERMIT_LEAK_PROBE: {'PASS' if ok else 'FAIL'} "
          f"(no_wedge={results['no_wedge']}, handle_release_once={results['handle_release_once']}, "
          f"handle_finalizer={results['handle_finalizer']}, "
          f"admit_exception_release={results['admit_exception_release']})")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
