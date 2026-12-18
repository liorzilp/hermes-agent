# Live-gateway activation receipt (E1+E2 landing, card t_82f0d456, 2026-12-10)

## What the gateway runs

The gateway runs as the launchd service `ai.hermes.gateway` (the default-profile
multiplexer; `hermes gateway status` → "✓ Gateway is running via the default-profile
multiplexer"). The service executes from the LIVE install tree
`/Users/user/.hermes/hermes-agent` — the tree this landing committed. A running
Python process does not re-read its modules: the landed bytes are picked up at the
next service start.

The landing worker did NOT restart the gateway: the service hosts the standing chat
and the kanban dispatcher that ran this very card (and the M2 worker), and the owner's
personal gateway test follows this card by design. The restart is crash-safe and
reversible (launchd auto-restarts on crash; sessions resume from the session store).

## The activation step (the owner runs, one line)

    hermes gateway restart

(equivalently: `launchctl kickstart -k gui/$(id -u)/ai.hermes.gateway`)

## The 3-line smoke test

1. `hermes gateway status` — the service is green (running, no crash loop) after the restart.
2. Send the gateway a real message (e.g. via Telegram) and get the reply — one full
   chat turn exercises E1's converted admission → pending-publish → result path
   (the off-loop conversion) end to end.
3. `cd /Users/user/.hermes/hermes-agent && .venv/bin/python -m pytest -q -p no:cacheprovider
   tests/gateway/test_no_onloop_sqlite.py planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py`
   — tail line `4 passed` + `10 passed`: the landed E1 oracle (no state.db door on the
   loop thread) and the landed E2 watchdog law both prove out on the live tree.

Optional (E2's sink, only if a >1 s loop stall ever fires): a named-thread dump
appears under `~/.hermes/logs/loop-lag/` and the gateway log carries
"Gateway loop lag … ms > … ms threshold on thread … — dumped". No process exit, by law.
