"""Startup loop guards, separate from the gateway startup coordinator."""
import asyncio
import logging

from gateway.run_shutdown import _log_suppressed
from gateway.shutdown_watchdog import (
    DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS, DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS,
    DEFAULT_LOOP_WATCHDOG_INTERVAL_S, DEFAULT_LOOP_WATCHDOG_MAX_STRIKES,
    DEFAULT_LOOP_WATCHDOG_TIMEOUT_S, start_loop_lag_watchdog,
)

logger = logging.getLogger("gateway.run")


def start_loop_liveness_guards(self, loop: asyncio.AbstractEventLoop) -> None:
    """Arm the selector floor and out-of-loop watchdog before adapters. Disabled entirely with
    ``gateway.loop_watchdog: false`` in config.yaml (config-only knob).

    See #69089.
    """
    # The loop-lag diagnostic watcher (hermes-gil E2) is armed BEFORE the loop-liveness
    # delegation: a diagnostic must survive an operator disabling the hard-exit backstop
    # (``gateway.loop_watchdog: false`` returns early inside the guard stack).
    self._start_loop_lag_watchdog(loop, getattr(self, "config", None))
    from gateway.shutdown_watchdog import _arm_loop_floor_timer, start_loop_liveness_watchdog
    from gateway.run import _load_gateway_config
    from hermes_state_loop_guard import install_from_config
    install_from_config(_load_gateway_config())  # gateway.sessiondb_loop_guard (debug, default off)
    config = getattr(self, "config", None)
    if config is not None and not getattr(config, "loop_watchdog", True):
        return
    if getattr(self, "_loop_floor_timer_handle", None) is None:
        with _log_suppressed(logging.DEBUG, "Failed to arm gateway loop floor timer", exc_info=True):
            self._loop_floor_timer_handle = _arm_loop_floor_timer(loop)
    watchdog = getattr(self, "_loop_liveness_watchdog", None)
    if watchdog is None or not watchdog.is_alive():
        try:
            # getattr defaults cover config=None test paths; loaded values are already clamped.
            self._loop_liveness_watchdog = start_loop_liveness_watchdog(
                loop,
                probe_interval=float(getattr(
                    config, "loop_watchdog_probe_interval_s", DEFAULT_LOOP_WATCHDOG_INTERVAL_S
                )),
                probe_timeout=float(getattr(
                    config, "loop_watchdog_probe_timeout_s", DEFAULT_LOOP_WATCHDOG_TIMEOUT_S
                )),
                max_strikes=int(getattr(
                    config, "loop_watchdog_max_strikes", DEFAULT_LOOP_WATCHDOG_MAX_STRIKES
                )),
            )
        except Exception:
            logger.debug("Failed to start gateway loop liveness watchdog", exc_info=True)


def start_loop_lag_watchdog_guard(self, loop: asyncio.AbstractEventLoop, config) -> None:
    """Arm the loop-lag diagnostic watcher (hermes-gil E2 law: schedule-vs-run heartbeat every
    ``heartbeat_period_ms``; a lag above ``lag_dump_threshold_ms`` writes a named-thread dump
    under ``logs/loop-lag/`` plus one ``lag_dump_records`` row — log + dump, never exits).

    The period/threshold are the committed law values, not config: moving them off the law
    would surface as V12 finding rows on the evidence query. Opt out entirely with
    ``gateway.loop_lag_watchdog: false``; independent of ``gateway.loop_watchdog`` because a
    diagnostic must survive an operator disabling the hard-exit backstop.
    """
    if config is not None and not getattr(config, "loop_lag_watchdog", True):
        return
    existing = getattr(self, "_loop_lag_watchdog", None)
    if existing is not None and existing.is_alive():
        return
    try:
        self._loop_lag_watchdog = start_loop_lag_watchdog(
            loop,
            heartbeat_period_ms=DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS,
            lag_dump_threshold_ms=DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS,
        )
    except Exception:
        logger.debug("Failed to start gateway loop lag watchdog", exc_info=True)
