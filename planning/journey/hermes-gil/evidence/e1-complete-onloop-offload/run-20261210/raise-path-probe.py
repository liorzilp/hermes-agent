"""Raise-path demonstration (the oracle's production teeth): the committed guard module in
``raise`` mode refuses a state.db storage door opened on the event-loop thread and leaves
worker threads alone. This is the t1-live row's raise half — the same refusal the suite's
census records per flow, demonstrated directly against the store door.

Run from the repo root:
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210/raise-path-probe.py
Expected: prints RAISE_MODE_REFUSES_ON_LOOP / WORKER_THREAD_CLEAN and exits 0.
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[6]))

import hermes_state_loop_guard as guard


def main():
    from persistence_assembly import open_persistence, profile_scope

    tmp = Path(tempfile.mkdtemp())
    store = open_persistence(profile_scope(home=tmp))
    guard.install('raise')
    try:
        async def on_loop_read():
            # A storage door opened on the event-loop thread: the guard must refuse it
            # (the same repository read the committed guard test flags).
            return store.sessions.get("missing")

        try:
            asyncio.run(on_loop_read())
        except guard.LoopSessionDBCall as exc:
            print(f"RAISE_MODE_REFUSES_ON_LOOP: {exc}")
        else:
            raise SystemExit("the guard did not refuse an on-loop storage door")

        async def worker_read():
            # The identical read on a worker thread (the M1 law's lawful shape) is clean.
            return await asyncio.to_thread(store.sessions.get, "missing")

        value = asyncio.run(worker_read())
        assert value is None, value
        print("WORKER_THREAD_CLEAN: the same door on a worker thread passes")
    finally:
        guard.uninstall()
        store.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
