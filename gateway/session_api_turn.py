"""Trusted API preparation and observation of the canonical durable FIFO."""
import asyncio
import contextvars
from contextvars import ContextVar
from contextlib import contextmanager, suppress
from functools import partial
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
import weakref
from typing import Optional

from gateway.config import Platform, TURN_PIPELINE_BOUND_DEFAULT
from gateway.session_api import bind_api_steps, restore_api_session, run_steps, run_steps_off_loop
from gateway.session_authority import admission_row
from gateway.session_persistence import authority_persistence
from gateway.session_results import admission_result
from persistence.authority.vocabulary import STEERING
from persistence.core.canonical import canonical_json
from persistence.core.errors import AuthorityRefusal

api_execution: ContextVar[dict | None] = ContextVar('api_execution', default=None)
_SETTINGS_PREFIX = 'gateway.api.settings.v1.'
# Request-owned sinks an API observer may register for its admission's execution.
_OBSERVER_KEYS = ('stream_delta_callback', 'tool_start_callback', 'tool_complete_callback',
                  'reasoning_callback', 'status_callback', 'interim_assistant_callback')
_TOOL_SINKS = {'tool_start_callback', 'tool_complete_callback'}
_SETTING_KEYS = ('ephemeral_system_prompt', 'requested_model', 'requested_provider',
                 'model_options', 'route', 'session_model', 'confirmed_runtime_lock',
                 'requested_runtime', 'route_source', 'room_dispatch', 'room_execution_policy',
                 'session_history_delivery')
_OWNER_SCOPE_RE = re.compile(r'[0-9a-f]{64}')


class AdmissionQueued(AuthorityRefusal):
    """The owner retired while this API admission was still queued. Unlike a refused request, the
    input is committed: the row stays queued and the next owner runs it exactly once, so a client
    that resends it submits the work twice. ``str()`` is the message every API surface shows."""

    MESSAGE = 'Hermes is restarting. Your input is saved and will run once when it is back; do not resend it.'

    def __init__(self):
        super().__init__('admission_queued')
        self.args = (self.MESSAGE,)


def api_settings(authority, ref):
    saved = authority_persistence(authority).state_meta.get(_SETTINGS_PREFIX + ref.session_id)
    return json.loads(saved) if saved else {}


def check_api_turn(authority, ref, payload):
    live = authority.sessions[ref.session_id]
    if live.source.platform == Platform.API_SERVER:
        restore_api_session(authority, ref.session_id)
    adapter = authority.runner._adapter_for_source(live.source)
    if adapter is None or getattr(adapter, 'gateway_runner', None) is not authority.runner:
        raise AuthorityRefusal('runtime_draining')
    if 'api_turn_v1' in payload:
        data = payload['api_turn_v1']
        # 'browser_control' is accepted and ignored: admissions persisted while the removed
        # browser-extension control existed may carry it and must still recover.
        if (set(data) - {'history', 'settings', 'turn_author', 'media', 'run_owner_scope', 'browser_control',
                         'relay_metadata', 'resume_unanswered', 'durable_approvals'}
                or data.get('resume_unanswered', True) is not True
                or data.get('durable_approvals', True) is not True
                or not {'history', 'settings'} <= set(data)
                or not isinstance(data.get('relay_metadata', {}), dict)
                or (data['history'] is not None and not isinstance(data['history'], list))
                or ('run_owner_scope' in data and not _valid_owner_scope(data['run_owner_scope']))):
            raise AuthorityRefusal('invalid_params')
        if set(data['settings']) - set(_SETTING_KEYS):
            raise AuthorityRefusal('invalid_params')
    settings = payload.get('api_turn_v1', {}).get('settings') or api_settings(authority, ref)
    check_api_settings(adapter, settings)
    return adapter


def _valid_owner_scope(value):
    return isinstance(value, str) and _OWNER_SCOPE_RE.fullmatch(value) is not None


def api_session_vars():
    """Session-context fields an executing API admission binds beyond the shared source:
    #98619 history-delivery provenance. ``{}`` when no API admission is executing."""
    current = api_execution.get()
    if current is None:
        return {}
    return {'session_history_delivery': current['settings'].get('session_history_delivery') or ''}


def check_api_settings(adapter, settings):
    dispatch = settings.get('room_dispatch')
    # A room policy is only ever issued with the dispatch it was verified for; a policy-only
    # blob (e.g. queued by an older build) would otherwise widen the operator's API config.
    if dispatch is None and settings.get('room_execution_policy') is not None:
        raise AuthorityRefusal('permission_denied')
    if dispatch is None and getattr(adapter, 'room_turns_only', False):
        raise AuthorityRefusal('runtime_draining')  # no api_server platform is running here
    if dispatch is not None:
        from gateway.hosted_room_peer import HostedMemberDispatch, GatewayRoomCatalog
        from gateway.platforms.api_server_room_grants import _local_room_catalog
        from gateway import hosted_rooms
        bound = HostedMemberDispatch.from_mapping(dispatch)
        if bound.target_install_id != hosted_rooms.local_authority_gateway_id():
            raise AuthorityRefusal('permission_denied')
        _, catalog = _local_room_catalog(adapter, bound.target_profile, bound.target_install_id)
        current = GatewayRoomCatalog.from_mapping(catalog)
        if (current.catalog_digest != bound.capability_digest
                or current.execution_policy.as_mapping() != settings.get('room_execution_policy')):
            raise AuthorityRefusal('permission_denied')
    return adapter


@contextmanager
def api_policy_scope():
    current = api_execution.get()
    policy = current['settings'].get('room_execution_policy') if current else None
    token = None
    if policy is not None:
        from gateway.hosted_room_execution_policy import RoomExecutionPolicy, bind_room_execution_policy
        token = bind_room_execution_policy(RoomExecutionPolicy.from_mapping(policy))
    try:
        yield
    finally:
        if token is not None:
            from gateway.hosted_room_execution_policy import reset_room_execution_policy
            reset_room_execution_policy(token)


def admit_api_turn(adapter, **kwargs):
    """Admit inline (sync callers and tests); the HTTP doors use ``admit_api_turn_async``."""
    return run_steps(admit_api_steps(adapter, **kwargs))


# --- The turn-admission semaphore (hermes-gil E3) -----------------------------------------
# One process, one GIL: the authority turn pipelines' Python work shares it with the API loop,
# and enough overlapping CPU-bound admissions starve /api/status — the residual stall class
# once the on-loop storage reads are gone (E1's off-loop conversion). ``admit_api_turn_async``
# below is the admission this semaphore bounds, under the release-ownership contract
# (OQ-1): the permit is taken at that door and rides the admitted result — the admission's
# row keeps it referenced through every observer's window — so at most
# ``gateway.turn_pipeline_bound`` (default 4, ``semaphore_default_bound``) turn pipelines are
# in flight per gateway; the excess queues at the admission door in arrival order and drains
# as pipelines complete. A drive that raises releases its permit before the raise propagates;
# a carrier abandoned without a release is reclaimed by the permit's finalizer; no path
# double-releases, and none can wedge the bound. No starvation: every queued admission
# completes, and the release log line below proves it.

_TURN_PIPELINE_LOG = logging.getLogger(__name__)


class TurnPipelineSemaphore:
    """``asyncio.Semaphore`` with the admission-queue depth observable: the depth is logged at
    the door (``queue-depth logged``) and the repro harness samples it for its drain ledger."""

    def __init__(self, bound: int):
        self.bound = bound
        self._semaphore = asyncio.Semaphore(bound)
        self.waiting = 0  # admissions queued at the door

    async def acquire(self) -> float:
        """Take a permit; returns the seconds spent queued (0.0 when it passed immediately)."""
        waited = 0.0
        if self._semaphore.locked():
            self.waiting += 1
            _TURN_PIPELINE_LOG.info(
                'turn-pipeline admission queueing at the bound (bound=%d, queue depth now %d)',
                self.bound, self.waiting)
            started = time.monotonic()
            try:
                await self._semaphore.acquire()
            finally:
                waited = time.monotonic() - started
                self.waiting -= 1
        else:
            await self._semaphore.acquire()
        return waited

    def release(self):
        self._semaphore.release()

    async def acquire_permit(self) -> "TurnPipelinePermit":
        """Take one permit and return its release-once handle (OQ-1 clause 2's handoff): the
        handle is weakref-reclaimable — a carrier abandoned without a release is reclaimed by
        its finalizer at the next collection — and ``release_once`` never double-releases."""
        waited = await self.acquire()
        return self.attach_release_once(waited)

    def attach_release_once(self, waited: float = 0.0) -> "TurnPipelinePermit":
        """Bind a permit just acquired through ``acquire()`` to its release-once handle."""
        return TurnPipelinePermit(self, waited)


class _PermitReleaser:
    """One permit's one-shot release, shared by the explicit path and the finalizer: the first
    call wins, the second is a no-op (OQ-1 clause 4 — the handle never double-releases).
    Loop-aware: a finalizer firing off the owning loop hands the permit back to it rather than
    touching the asyncio.Semaphore from a foreign thread (a lost wakeup would wedge the bound)."""

    __slots__ = ('loop', 'released', 'semaphore')

    def __init__(self, semaphore: "TurnPipelineSemaphore"):
        self.semaphore = semaphore
        self.released = False
        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = None

    def release_once(self):
        if self.released:
            return
        self.released = True
        loop = self.loop
        if loop is None:
            self.semaphore.release()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self.semaphore.release()  # the owning loop: direct
        elif not loop.is_closed():
            loop.call_soon_threadsafe(self.semaphore.release)  # a foreign thread: hand it back
        # else: the owning loop is closed — the gateway is gone; the permit dies with it


class TurnPipelinePermit:
    """One admission's turn-pipeline permit handle (the E3 release-ownership contract):
    ``release_once()`` is idempotent, a handle abandoned without a release is reclaimed by its
    finalizer (weakref-reclaimable — the carrier dropping is the reclamation event), and the
    two paths never double-release."""

    __slots__ = ('__weakref__', '_finalizer', '_releaser', 'waited')

    def __init__(self, semaphore: "TurnPipelineSemaphore", waited: float):
        self._releaser = _PermitReleaser(semaphore)
        self.waited = waited
        self._finalizer = weakref.finalize(self, self._releaser.release_once)

    def release_once(self):
        """Release this permit exactly once; the finalizer stands down."""
        self._finalizer.detach()
        self._releaser.release_once()

    def ride(self, admitted) -> bool:
        """OQ-1 clause 2's handoff: the permit rides the admitted result. The admission's row
        (``admitted[2]`` — a plain dict in every admitted shape this door returns) keeps the
        handle referenced through every observer's window, so a carrier dropped without an
        explicit release is reclaimed by the finalizer at the next collection."""
        row = admitted[2] if isinstance(admitted, tuple) and len(admitted) >= 3 else None
        if isinstance(row, dict):
            row['_turn_pipeline_permit'] = self
            return True
        return False


_turn_pipeline_semaphores = weakref.WeakKeyDictionary()
# Runners that can neither carry the semaphore attribute nor be weakly referenced (a test
# double frozen behind slots): keyed by identity WITH the runner held alongside the entry —
# an id is never reused while its entry lives, so a stale runner can never hand its semaphore
# to a successor. Production runners are plain classes and never reach this table.
_turn_pipeline_semaphores_by_id: dict = {}


def turn_pipeline_bound(runner) -> int:
    """The per-gateway concurrent-turn-pipeline bound: ``HERMES_TURN_PIPELINE_BOUND`` wins
    (0 disables it — the repro harness's RED run; a negative or unparsable value falls to
    the configured bound), else the runner's configured ``gateway.turn_pipeline_bound``
    (default 4, ``semaphore_default_bound``)."""
    raw = os.environ.get('HERMES_TURN_PIPELINE_BOUND')  # health: allow HX002 -- internal turn-pipeline bound pinned by gateway tests; env-only by design
    if raw is not None and raw.strip():
        try:
            parsed = int(raw)
        except ValueError:
            _TURN_PIPELINE_LOG.warning('Ignoring unparsable HERMES_TURN_PIPELINE_BOUND=%r', raw)
        else:
            if parsed >= 0:
                return parsed
            _TURN_PIPELINE_LOG.warning('Ignoring negative HERMES_TURN_PIPELINE_BOUND=%r', raw)
    config = getattr(runner, 'config', None)
    bound = getattr(config, 'turn_pipeline_bound', None)
    return bound if isinstance(bound, int) and bound >= 0 else TURN_PIPELINE_BOUND_DEFAULT


def turn_pipeline_semaphore(adapter) -> Optional[TurnPipelineSemaphore]:
    """The adapter's gateway turn-admission semaphore, or ``None`` when the bound is off (<= 0).

    The semaphore lives on the runner (one per gateway; it dies with it). Runners that cannot
    carry attributes fall back to a weak registry, and runners that are also unreferenceable
    weakly (test doubles) to the identity table — never to a fresh semaphore, which would
    quietly unbound the pipeline.
    """
    runner = getattr(adapter, 'gateway_runner', None)
    if runner is None:
        return None
    bound = turn_pipeline_bound(runner)
    if bound <= 0:
        return None
    semaphore = getattr(runner, '_turn_pipeline_admission_semaphore', None)
    if semaphore is not None and semaphore.bound == bound:
        return semaphore
    semaphore = TurnPipelineSemaphore(bound)
    try:
        runner._turn_pipeline_admission_semaphore = semaphore
        return semaphore
    except AttributeError:
        pass
    try:
        cached = _turn_pipeline_semaphores.get(runner)
        if cached is not None and cached.bound == bound:
            return cached
        _turn_pipeline_semaphores[runner] = semaphore
        return semaphore
    except TypeError:
        pass
    entry = _turn_pipeline_semaphores_by_id.get(id(runner))
    if entry is not None and entry[1].bound == bound:
        return entry[1]
    _turn_pipeline_semaphores_by_id[id(runner)] = (runner, semaphore)
    return semaphore


async def admit_api_turn_async(adapter, steps=None, **kwargs):
    """``admit_api_turn`` (or *steps*, a generator ending in ``admit_api_steps``) with every SQLite
    write off the owner loop, in admission order. This is the admission the turn-admission
    semaphore bounds, under the release-ownership contract (OQ-1): the permit is taken at this
    door; a drive that raises releases it before the raise propagates; on success the permit
    rides the admitted result (weakref-reclaimable) through the observation."""
    semaphore = turn_pipeline_semaphore(adapter)
    permit = None
    if semaphore is not None:
        permit = await semaphore.acquire_permit()
    try:
        from gateway.session_authorities import require_active_authority
        from gateway.session_runtime_workers import cancel_turn_warmup
        authority = require_active_authority(adapter.gateway_runner)
        cancel_turn_warmup(adapter.gateway_runner)
        admitted = await run_steps_off_loop(authority, steps or admit_api_steps(adapter, **kwargs),
                                            orphaned=schedule_orphan)
    except BaseException:
        if permit is not None:
            permit.release_once()
        raise
    if permit is not None and semaphore is not None and not permit.ride(admitted):
        # An admitted shape with no row to carry the permit: hold nothing (fail-safe —
        # never a wedge, never a leak), and say so.
        permit.release_once()
        _TURN_PIPELINE_LOG.warning('turn-pipeline permit could not ride the admitted result; '
                                   'released at the door (bound=%d)', semaphore.bound)
    return admitted


def schedule_orphan(admitted):
    """A caller cancelled while its admission committed never observes it: its drain runs anyway."""
    authority, ref, row = admitted[:3]
    if row['status'] == 'queued':
        authority._schedule(ref)


def admit_api_steps(adapter, **kwargs):
    # ``/p/<profile>/`` middleware scoped this request; the routed home's authority admits it.
    from gateway.session_authorities import require_active_authority
    authority = require_active_authority(adapter.gateway_runner, lambda: adapter._ensure_store())
    store = authority_persistence(authority)
    sid = kwargs.get('session_id') or uuid.uuid4().hex
    declared_key = kwargs.get('gateway_session_key') if kwargs.get('bind_declared_conversation') else None
    if declared_key:
        from gateway.session_api import declared_api_session
        sid = declared_api_session(store, declared_key) or sid
    # Every API door (chat header, runs session_id, /api/sessions/{id}/chat, Responses chain) may
    # name a compression continuation; the binding, FIFO and retry identity live on its root.
    sid = authority.logical_owner(sid)
    authority._require_admission_open()
    settings = {key: kwargs.get(key) for key in _SETTING_KEYS}
    # Route credentials remain in the server's configuration, never admission JSON.
    route = settings.get('route')
    if route and route.get('api_key'):
        alias = settings.get('requested_model')
        configured = adapter._model_routes.get(alias)
        if configured != route:
            raise AuthorityRefusal('permission_denied')
        settings['route'] = {k: v for k, v in route.items() if k != 'api_key'}
    payload = json.loads(canonical_json({'text': kwargs['user_message'], 'api_turn_v1': {
        'history': None if kwargs.get('history_from_session') else kwargs['conversation_history'], 'settings': settings}}))
    run_owner_scope = kwargs.get('run_owner_scope')
    if run_owner_scope is not None:
        if not _valid_owner_scope(run_owner_scope):
            raise AuthorityRefusal('invalid_params')
        # This opaque namespace is persisted in the same row/transaction as
        # admission. It is never a bearer credential or execution input.
        payload['api_turn_v1']['run_owner_scope'] = run_owner_scope
    # Refuse a foreign-surface target before committing any media for it (a refused
    # admission otherwise retains its image bytes under native-inputs/ forever).
    existing = store.sessions.get(sid)
    if existing is not None and existing.source not in ('api_server', 'bot_room'):
        raise AuthorityRefusal('permission_denied')
    if kwargs.get('turn_author') is not None:
        from agent.turn_author import parse_turn_author
        author = parse_turn_author(kwargs['turn_author'])
        if author is None:
            raise AuthorityRefusal('invalid_params')
        payload['api_turn_v1']['turn_author'] = author
    if kwargs.get('resume_unanswered_turn'):
        # The session-chat door's one policy-gated re-run (#115325): its failed attempt left this text as
        # the transcript's unanswered tail, which the turn adopts instead of appending it again.
        payload['api_turn_v1']['resume_unanswered'] = True
    if kwargs.get('durable_approvals'):
        # /v1/runs admissions stay answerable through GET/POST /v1/runs/{id}/approval even across restart recovery.
        payload['api_turn_v1']['durable_approvals'] = True
    if kwargs.get('relay_metadata'):
        # The request's Relay metadata rides the admission to the turn it describes (main passed it
        # to ``run_conversation``); it is client JSON, so it is part of the exact-retry identity.
        payload['api_turn_v1']['relay_metadata'] = kwargs['relay_metadata']
    request_id = kwargs.get('request_id') or kwargs.get('active_run_id') or uuid.uuid4().hex
    if not isinstance(kwargs['user_message'], list):
        return (yield from _admit_api_payload(authority, adapter, sid, request_id, payload, settings, declared_key, kwargs))
    from gateway.session_api_media import commit_api_images
    from gateway.session_ingress_media import capture_lease, drop_capture_lease, release_unheld_media
    # Content-addressed bytes another admission may name are held from capture until this one
    # commits or is refused: a concurrent release would otherwise unlink them in between.
    with capture_lease():
        payload['api_turn_v1']['media'] = commit_api_images(kwargs['user_message'])
        # Retained bytes belong to an accepted admission. A refused request (or an exact retry of a
        # retired one, whose references were erased) owns nothing, so its bytes are collected unless
        # another admission holds them.
        release = partial(release_unheld_media, store, payload['api_turn_v1']['media'])
        try:
            admitted = yield from _admit_api_payload(authority, adapter, sid, request_id, payload, settings, declared_key, kwargs)
        except Exception:
            drop_capture_lease()
            yield release
            raise
    yield release
    return admitted


def _admit_api_payload(authority, adapter, sid, request_id, payload, settings, declared_key, kwargs):
    from persistence.authority.admissions import ApiTargetClaim
    store = authority_persistence(authority)
    row = store.admissions.retired_replay(epoch=authority.epoch, principal_id='api',
        session_id=sid, request_id=request_id, payload=payload)
    if row is not None:
        check_api_settings(adapter, settings)
        from gateway.session_contract import SessionRef
        return authority, SessionRef(authority.profile_id, sid), admission_row(row)
    ref = yield from bind_api_steps(authority, sid, hosted_dispatch=kwargs.get("room_dispatch"), declared_key=declared_key,
                                    caller_key=kwargs.get('gateway_session_key'), walked_from=kwargs.get('walked_from'))
    check_api_turn(authority, ref, payload)
    # In the admission's own off-loop transaction: one target per request id (an Idempotency-Key; a
    # deleted session's tombstone still spends a client key), and the session's settings for its later
    # payload-less (internal) turns, committed with the admitted turn rather than by the drain (N50).
    target = ApiTargetClaim(settings=payload['api_turn_v1']['settings'], client_key=bool(kwargs.get('request_id')))
    try:
        row, _created = yield lambda: store.admissions.admit(
            epoch=authority.epoch, principal_id='api', session_id=sid, request_id=request_id, payload=payload,
            gate=authority.gate_refusal(), api_target=target)
    except AuthorityRefusal as exc:
        if _has_running_loop():  # the inline ``admit_api_turn`` may run with no loop to drain on
            authority._wake_full_fifo(ref, exc)
        raise
    return authority, ref, admission_row(row)


def _has_running_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def owns_api_run(adapter, run_id, owner_scope):
    """Match a caller scope against one canonical API admission, failing closed."""
    if not _valid_owner_scope(owner_scope):
        return False
    from gateway.platforms.api_server_authority_runs import run_admission
    try:
        owned = run_admission(adapter, run_id)
    except AuthorityRefusal:
        # Duplicate admissions for one run are an unanswered ownership question.
        return False
    if owned is None:
        return False
    try:
        stored = owned[1]['payload']['api_turn_v1']['run_owner_scope']
    except (KeyError, TypeError):
        return False
    return _valid_owner_scope(stored) and hmac.compare_digest(stored, owner_scope)


def recover_api_turns(adapter):
    """Recover committed work only after the real API adapter is published. A parked profile's
    retained (retiring) authority is not served: its store is never read here."""
    from gateway.session_authorities import owner_scope, serving_authorities
    for authority in serving_authorities(adapter.gateway_runner):
        # Startup is unscoped (the launch profile's home): each profile's media root, config and
        # API bindings must pair with its own state.db, never the launch profile's.
        with owner_scope(authority):
            recover_authority_api_turns(adapter, authority)


# Profile dir -> the startup image sweep still running for that store (one in flight per store).
_STARTUP_SWEEPS: dict = {}
_STARTUP_SWEEPS_LOCK = threading.Lock()


def _collect_unheld_api_images_off_loop(store, authority):
    """Startup's retained-image sweep reads every transcript row (``_history_mentions``): on a large
    store that is minutes of CPU, and run inline it blocked the event loop past the liveness
    watchdog, so every restart was killed with exit 75 and retried until the page cache was warm.
    Run it on a daemon thread instead, in the caller's owner scope (``copy_context`` carries the
    profile's home override). Concurrent turns are safe: ``release_unheld_media`` re-checks holders
    under the write lock, as the post-delete sweep in ``api_server`` already relies on; a store
    failure is logged inside ``collect_unheld_api_images``. An adapter reconnect re-runs recovery:
    while this store's sweep is still running, it is not started again. The sweep is the profile's
    work (``track_owner_thread``): retirement waits for it before releasing the store, and a
    retiring profile starts none. A sweep the host cannot start is dropped from both registries (the
    files wait for the next sweep), so it never holds retirement or blocks a later sweep."""
    from gateway.session_ingress_media import collect_unheld_api_images
    from gateway.session_runtime_workers import track_owner_thread, untrack_owner_thread
    if getattr(authority, 'retiring', False):
        return
    key = str(store.scope.profile_dir)
    with _STARTUP_SWEEPS_LOCK:
        running = _STARTUP_SWEEPS.get(key)
        if running is not None and running.is_alive():
            return
        ctx = contextvars.copy_context()
        sweep = _STARTUP_SWEEPS[key] = threading.Thread(
            target=ctx.run, args=(collect_unheld_api_images, store), name='api-image-startup-sweep', daemon=True)
        track_owner_thread(authority, sweep)
        try:
            sweep.start()
        except RuntimeError:
            del _STARTUP_SWEEPS[key]
            untrack_owner_thread(authority, sweep)
            logging.getLogger(__name__).warning('Startup API image sweep could not start; files stay for the next sweep', exc_info=True)


def recover_authority_api_turns(adapter, authority):
    import logging
    store = authority_persistence(authority)
    try:
        from gateway.session_api_media import compact_settled_api_payloads
        compact_settled_api_payloads(store)
        targets = sorted(store.admissions.pending_targets(statuses=frozenset({'queued'}), principal_id='api'))
        for sid in targets:
            try:
                ref = restore_api_session(authority, sid)
                pending = store.admissions.list(session_id=sid)
                if any(row.status == 'unknown' for row in pending):
                    continue
                for row in pending:
                    if row.status == 'queued':
                        check_api_turn(authority, ref, row.payload)
                authority._schedule(ref)
            except AuthorityRefusal as exc:
                from gateway.session_local_recovery import _refused_check
                logging.getLogger(__name__).warning('API session %s paused: %s', sid, _refused_check(exc))
    finally:
        # Started after this pass's own reads: on a store without a pooled reader the scan holds the
        # read path, and recovery here must not queue behind it.
        _collect_unheld_api_images_off_loop(store, authority)


def release_admitted_permit(admitted):
    """Release the permit an admitted result carries (the observation's end): a no-op when the
    admission carries none. Returns the door-queue wait the permit recorded, or ``None``.

    The carrier contract: a door that observes its admission through ``run_api_turn`` gets
    this called in its ``finally`` (the permit spans admission-through-observation). A door
    that keeps the admitted result WITHOUT observing it through ``run_api_turn`` (the
    ``/v1/runs`` launch carrier and the Responses ``run_agent`` partial both hold the
    admitted tuple directly) does not call this — its permit returns through the handle's
    FINALIZER when the carrier is dropped, which is the release-ownership contract's
    clause-2 reclamation path (weakref-reclaimable by design; verified: the carrier dropping
    frees the permit even with ``gc.disable()`` — plain refcounting)."""
    row = admitted[2] if isinstance(admitted, tuple) and len(admitted) >= 3 else None
    permit = row.pop('_turn_pipeline_permit', None) if isinstance(row, dict) else None
    if permit is None:
        return None
    permit.release_once()
    return permit.waited


async def run_api_turn(adapter, *, approval_notify_callback=None, approval_session_key=None,
                       stop_on_cancel=False, **kwargs):
    """The authority turn pipeline: the admission's permit is taken at the door by
    ``admit_api_turn_async`` (the E3 release-ownership contract — it rides the admitted result)
    and spans the admission through this observation; the finally below releases it through
    the admitted handle, and a carrier abandoned without a release is reclaimed by the permit's
    finalizer — never double-releasing, never wedging the bound."""
    semaphore = turn_pipeline_semaphore(adapter)
    pipeline_started = time.monotonic()
    admission, cancelled = admit_api_turn_async(adapter, **kwargs), False
    if stop_on_cancel:
        # A streaming chat request is cancelled only when its client left (#145750): its turn stops
        # instead of running on. An in-flight admission is waited out, not orphaned, so the row it
        # commits is stopped below. Every other cancelled observer only detaches.
        admission = asyncio.ensure_future(admission)
        try:
            admitted = await asyncio.shield(admission)
        except asyncio.CancelledError:
            admitted, cancelled = await admission, True
    else:
        admitted = await admission
    try:
        if approval_notify_callback is None or not approval_session_key:
            return await observe_api_turn(admitted, **kwargs)
        # A streaming surface advertises its own run id (``chatcmpl-*`` / ``run_*``): bind it to this
        # exact admission so ``/v1/runs/{id}/approval`` answers the shared, generation-fenced prompt,
        # and hand that prompt to the stream's notifier in the event shape it already emits.
        aliases = adapter._run_admission_aliases
        aliases[approval_session_key] = admitted[2]['admission_id']

        def sink(event_type, prompt):
            if event_type == 'approval.request':
                choices = prompt.get('choices') or ()
                approval_notify_callback({
                    **{k: v for k, v in prompt.items() if k not in ('kind', 'prompt_id', 'choices')},
                    'request_id': prompt['prompt_id'], 'allow_session': 'session' in choices,
                    'allow_permanent': 'always' in choices})
        try:
            if cancelled:
                raise asyncio.CancelledError
            with observe_api_controls(admitted, sink):
                return await observe_api_turn(admitted, **kwargs)
        except asyncio.CancelledError:
            if stop_on_cancel and not getattr(admitted[0], 'api_observers', {}).get(admitted[2]['admission_id']):
                # The same generation-fenced Stop as POST /v1/runs/{id}/stop, on this exact admission.
                from gateway.platforms.api_server_authority_runs import stop_run
                try:
                    await stop_run(adapter, approval_session_key)
                except AuthorityRefusal:
                    pass  # already settled, or its execution is unknown: nothing to stop
                adapter._stopping_run_ids.discard(approval_session_key)  # no run outlives this stream
            raise
        finally:
            if aliases.get(approval_session_key) == admitted[2]['admission_id']:
                aliases.pop(approval_session_key)
    finally:
        waited = release_admitted_permit(admitted)
        if waited is not None and waited > 0.0 and semaphore is not None:
            # The starvation-freedom proof: a queued admission completed, and this line says so.
            _TURN_PIPELINE_LOG.info(
                'queued turn admission completed: %.3fs at the door + %.3fs in the pipeline '
                '(bound=%d, queue depth now %d)', waited, time.monotonic() - pipeline_started,
                semaphore.bound, semaphore.waiting)


async def observe_api_turn(admitted, **kwargs):
    authority, ref, row = admitted
    store = authority_persistence(authority)
    # The admission-time snapshot is stale once a drain already running ahead claims and settles
    # (or a stop cancels) the row; a waiter registered after that is never resolved. The current
    # row decides, read with no suspension before the waiter is registered.
    current = store.admissions.get(admission_id=row['admission_id'])
    status = row['status'] if current is None else current.status
    if status == 'unknown':
        raise AuthorityRefusal('unknown_execution')
    # A row handed to the running claim (``transfer_to_running``) settles with that claim: wait for it.
    if status == 'terminal' and (current is None or current.outcome != STEERING):
        result, usage = _settled_api_result(authority, row['admission_id'])
        callback = kwargs.get('stream_delta_callback')
        if callback:
            callback(result.get('final_response') or '')
        return result, usage
    waiter = authority.waiters.setdefault(row['admission_id'], asyncio.get_running_loop().create_future())
    observers = getattr(authority, 'api_observers', None)
    if observers is None:
        observers = authority.api_observers = {}
    observer = {key: kwargs[key] for key in _OBSERVER_KEYS if kwargs.get(key) is not None}
    if kwargs.get('tool_progress_callback') is not None and not observer.keys() & _TOOL_SINKS:
        # Progress-only (the session chat stream): the producer's own tool.started / tool.completed
        # events with its preview and failure verdict. Structured observers keep only theirs.
        observer['tool_progress_callback'] = kwargs['tool_progress_callback']
    registered = observers.setdefault(row['admission_id'], [])
    registered.append(observer)
    try:
        authority._publish_pending(ref)
        authority._schedule(ref)
        await asyncio.shield(waiter)
    except AuthorityRefusal as exc:
        # Retirement releases every observer with runtime_draining, the same reason a refused
        # request gets. This one's input is admitted: say so while the row is still queued.
        current = store.admissions.get(admission_id=row['admission_id'])
        if exc.reason == 'runtime_draining' and current is not None and current.status == 'queued':
            raise AdmissionQueued() from exc
        raise
    finally:
        # Shielding keeps the canonical turn alive past a cancelled request; only this
        # request's observer leaves, and the entry itself goes once the last one is gone.
        registered.remove(observer)
        if not registered:
            observers.pop(row['admission_id'], None)
    return _settled_api_result(authority, row['admission_id'])


def _settled_api_result(authority, admission_id):
    store = authority_persistence(authority)
    saved = admission_result(store, admission_id)
    if saved is None:
        current = store.admissions.get(admission_id=admission_id)
        if current.outcome in ('cancelled', 'interrupted'):
            # ``interrupted``: its text was steered into a turn that then did not complete.
            return {'final_response': '', 'interrupted': True, 'completed': False}, {}
        if current.outcome == 'steered':
            # Delivered into the running turn (``if_busy: steer``): that turn's run carries the answer.
            return {'final_response': '', 'completed': True, 'steered': True}, {}
        raise AuthorityRefusal('unknown_execution')
    return saved['result'], saved['usage']


_CONTROL_EVENTS = frozenset({'approval.request', 'approval.settled', 'clarify.request', 'clarify.settled'})


@contextmanager
def observe_api_controls(admitted, sink):
    """Project the same approval/clarify prompts WS viewers receive to ``sink(type, payload)``
    for the admission's lifetime; ``sink`` runs under the stream lock.

    An exact retry joins an admission whose prompt may already be pending: it was published
    before this observer existed, so it is replayed from the shared pending controls (the
    source ``GET /v1/runs/{id}`` reports). Subscribing and snapshotting in ONE stream-lock hold
    is the consistent cut: prompts are registered and answered under that lock, so each one is
    either in the snapshot or arrives live (never both), and one already answered is absent."""
    authority, ref, row = admitted
    from gateway.session_retirement import restore_retired
    restore_retired(authority, ref.session_id)  # idle between its bind and this admission's commit
    live = authority.sessions.get(ref.session_id)
    if live is None:
        # Deleted or pruned: only an exact retry of a settled (retired) receipt reaches here,
        # and a settled admission has no prompts left to project.
        yield
        return
    events = live.event_stream

    seen_requests: set[str] = set()

    class _Observer:
        _api_admission_id = row['admission_id']

        def __call__(self, frame):
            params = frame['params']
            if params.get('admission_id') == row['admission_id'] and params.get('type') in _CONTROL_EVENTS:
                payload = params.get('payload') or {}
                if params['type'].endswith('.request') and payload.get('prompt_id'):
                    seen_requests.add(payload['prompt_id'])
                sink(params['type'], payload)

    observer = _Observer()

    # Register live observer first (under events.lock, zero storage I/O), read admission status outside
    # the lock, then replay any already-open prompt not yet delivered live: unrelated tool frames
    # cannot invalidate setup or block scheduling an already-admitted turn.
    with events.lock:
        events.observers.add(observer)
    try:
        current = admission_row(authority_persistence(authority).admissions.get(admission_id=row['admission_id'])) or row
        if current['status'] == 'started':
            with events.lock:
                for prompt in live.controls.snapshot(ref.session_id, current['generation']):
                    pid = prompt.get('prompt_id')
                    if pid and pid in seen_requests:
                        continue
                    if pid:
                        seen_requests.add(pid)
                    sink(prompt['kind'] + '.request', prompt)
    except BaseException:
        with events.lock:
            events.observers.discard(observer)
        raise
    try:
        yield
    finally:
        with events.lock:
            events.observers.discard(observer)


def prepare_api_execution(authority, ref, payload):
    adapter = check_api_turn(authority, ref, payload)
    data = payload.get('api_turn_v1')
    settings = data['settings'] if data else api_settings(authority, ref)
    content = payload['text']
    if data and isinstance(content, list):
        from gateway.session_api_media import restore_api_images
        content = restore_api_images(content, data.get('media') or [])
    return {'adapter': adapter, 'settings': settings, 'history': data['history'] if data else None,
            'content': content, 'turn_author': data.get('turn_author') if data else None,
            'relay_metadata': data.get('relay_metadata') if data else None,
            'resume_unanswered': bool(data and data.get('resume_unanswered')),
            'durable_approvals': bool(data and data.get('durable_approvals')),
            'live': authority.sessions[ref.session_id]}


def _api_observers(authority, session_id):
    execution = authority.sessions[session_id].event_stream.execution
    admission_id = execution.get('admission_id') if execution else None
    return tuple(getattr(authority, 'api_observers', {}).get(admission_id, ()))


def _notify_observers(authority, session_id, key, *args, **kwargs):
    """Observer callbacks are request-owned sinks; one that raises (closed socket, torn-down
    loop) must not abort canonical execution or starve the other observers. Returns whether
    any observer accepted the event."""
    import logging
    accepted = False
    for observer in _api_observers(authority, session_id):
        callback = observer.get(key)
        if callback:
            try:
                callback(*args, **kwargs)
                accepted = True
            except Exception:
                logging.getLogger(__name__).warning('API observer %s failed for %s', key, session_id, exc_info=True)
    return accepted


def observed_status_callback(owner, status):
    """*status* (may be None) with this admission's API observers ahead of it, fenced like the rest."""
    authority, session_id, generation = owner

    def status_callback(kind, message=None):
        with suppress(AuthorityRefusal):
            authority.with_running_generation(
                session_id, generation,
                lambda: _notify_observers(authority, session_id, 'status_callback', kind, message))
        if status is not None:
            status(kind, message)
    return status_callback


def wire_api_observers(agent, owner, want_interim):
    """Hand this admission's API observers (Chat/Responses SSE, runs) the agent's reasoning,
    status, commentary and tool progress callbacks, the ones the direct API path gave the agent
    itself. Each event is fenced to the exact running claim, so a settled worker's late callback is inert;
    the turn's own status/commentary sinks keep running after the observers."""
    authority, session_id, generation = owner

    def publish(key, *args, **kwargs):
        try:
            return authority.with_running_generation(
                session_id, generation, lambda: _notify_observers(authority, session_id, key, *args, **kwargs))
        except AuthorityRefusal:
            return False

    interim = agent.interim_assistant_callback

    def interim_assistant_callback(text, *, already_streamed=False):
        publish('interim_assistant_callback', text, already_streamed=already_streamed)
        if interim is not None:
            interim(text, already_streamed=already_streamed)
    progress = agent.tool_progress_callback

    def tool_progress_callback(event_type, *args, **kwargs):
        if event_type in ('tool.started', 'tool.completed'):
            publish_api_tool_progress(authority, session_id, generation, event_type, *args, **kwargs)
        if progress is not None:
            return progress(event_type, *args, **kwargs)
    agent.reasoning_callback = lambda text: publish('reasoning_callback', text)
    agent.status_callback = observed_status_callback(owner, agent.status_callback)
    agent.tool_progress_callback = tool_progress_callback
    if want_interim:
        agent.interim_assistant_callback = interim_assistant_callback


def publish_api_event(authority, session_id, event_type, payload):
    if event_type == 'message.delta' and payload['text'] is not None:  # a None segment boundary is viewer-only
        return _notify_observers(authority, session_id, 'stream_delta_callback', payload['text'])
    return False


def publish_api_tool_progress(authority, session_id, generation, *args, **kwargs):
    """A ``tool_progress_callback`` tool event as its producer emitted it, for the admission's
    progress-only observers; never inferred again from formatted or bounded result text."""
    try:
        authority.with_running_generation(
            session_id, generation, lambda: _notify_observers(authority, session_id, 'tool_progress_callback', *args, **kwargs))
    except AuthorityRefusal:
        return


def publish_api_tool_event(authority, session_id, generation, event_type, call_id, tool_name, args, result=None):
    """Real tool arguments/results for the admission's API observers (Responses streaming,
    runs SSE); never part of the shared viewer event stream."""
    def emit():
        if event_type == 'tool.start':
            _notify_observers(authority, session_id, 'tool_start_callback', call_id, tool_name, args or {})
        elif event_type == 'tool.complete':
            _notify_observers(authority, session_id, 'tool_complete_callback', call_id, tool_name, args or {}, result)

    try:
        authority.with_running_generation(session_id, generation, emit)
    except AuthorityRefusal:
        return


def api_runtime_locked():
    """The executing API admission's settings when they carry a confirmed Browser model lock, else
    None. Main's ``_create_agent`` passes ``fallback_model=None`` under the lock and refuses a
    settled turn whose served runtime differs from it (``_turn_runtime_metadata``)."""
    current = api_execution.get()
    return current if current and current['settings'].get('confirmed_runtime_lock') else None


def prepare_api_runtime(model, runtime_kwargs):
    current = api_execution.get()
    if current is None:
        return model, runtime_kwargs
    options = current['settings']
    route = options.get('route')
    configured = current['adapter']._model_routes.get(options.get('requested_model'))
    if configured and {k: v for k, v in configured.items() if k != 'api_key'} == route:
        route = configured
    model, _, _, _ = current['adapter']._select_agent_runtime(runtime_kwargs, model,
        requested_model=options.get('requested_model'), requested_provider=options.get('requested_provider'),
        route=route, session_model=options.get('session_model'),
        confirmed_runtime_lock=bool(options.get('confirmed_runtime_lock')),
        gateway_session_key=None, session_id=None)
    if options.get('confirmed_runtime_lock'):
        # The lock's provider as the catalog resolved it (a named ``providers:`` entry -> ``custom``):
        # the settled turn is checked against this, not the request's alias (#148601).
        current['resolved_runtime'] = {'provider': runtime_kwargs.get('provider') or ''}
    return model, runtime_kwargs
