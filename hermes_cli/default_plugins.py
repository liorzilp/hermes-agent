"""Catalog plugins every home gets: entries marked ``default: true`` (official or verified tier).

Each home gets each default plugin installed at its catalog pin and enabled exactly once. The home
records it under ``_default_plugins_installed`` in its config.yaml (the left-core migrator records its
one-time install the same way), so a user who removes or disables a default plugin keeps that choice
through every later update. A default the home already has, enabled or disabled by the user, is
recorded without reinstalling; one left on disk but never enabled (a refused enable leaves the tree)
is enabled on the next attempt.

When it runs: at the end of every source install and ``hermes update`` (``update_cmd_maint``'s
maintenance tail, in the foreground, for every profile home). Installs that never run that tail
(bundled Desktop, Docker, Nix, Termux) and a newly created profile start a detached child instead
(:func:`spawn_install`), so neither a start nor a create waits on git and dependency installs: the
boot bootstrap starts it once per installed revision and on later starts until a child reports every
default settled. Any launch that finishes an owed interrupted-update repair tail (``--finish-update``)
installs no catalog default: the tail records a repair settlement for that boot step
(:func:`settle_revision`) in two independent places -- the repair-settled marker and the settled
stamp, both keyed by this installation's root (like the boot bootstrap's record and the launcher's
pending-completion marker), so another installation sharing the dependency home neither reads nor
overwrites this one's deferral. While either records this readable, unchanged install identity, no
restart of that revision spawns an installer or builds a dependency generation (#123340) -- until a
profile is created (its boot starts an installer by design: :func:`spawn_install` ends the
deferral), a foreground pass provisions the default, or the state is unlinked. While the repair
tail is itself still owed -- the launcher's ``source-completion-pending`` marker is armed until a
tail completes, including when the settlement recorded nothing at all -- the boot step defers the
default whatever its own records say, so a launch that skips an owed repair (the retry backoff, the
spent retry budget) provisions nothing either. The boot bootstrap consults the step's own
provisioning state besides its per-revision record (when that record holds the default-plugin step
and does not already flag it owed), so a default left owed by a foreground pass (a fresh install,
``hermes update``), including one whose pass raised, is retried by a later boot once its backoff
expires. Nothing is fetched where ``security.allow_lazy_installs`` is off, and a failed attempt
backs the next one off (an hour, doubling to a week).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_INSTALLED_KEY = "_default_plugins_installed"
_BACKOFF = "default-plugins"  # memory_provider_migration failure-stamp name, in the default home


def default_entries() -> list:
    """Catalog entries marked default that this OS and this Hermes can run (live catalog, else in-tree).
    The tier is checked here too: the live/in-tree merge can carry ``default`` onto a community entry."""
    from hermes_cli.plugin_catalog import DEFAULT_TIERS, load_catalog_live
    from hermes_cli.plugins_cmd import PluginOperationError
    from hermes_cli.plugins_cmd_catalog import refuse_incompatible_catalog_entry

    def runs_here(entry) -> bool:
        try:
            refuse_incompatible_catalog_entry(entry)  # the install gate's own platform/version verdict
        except PluginOperationError:
            return False
        return True
    return [entry for entry in load_catalog_live() if entry.default and entry.tier in DEFAULT_TIERS and runs_here(entry)]


def _recorded(home: Path) -> set[str]:
    from hermes_cli.left_core_migration import _read_config
    done = _read_config(home).get(_INSTALLED_KEY)
    return set(map(str, done)) if isinstance(done, list) else set()


def _record(home: Path, names: set[str]) -> None:
    """Set only the marker key: a one-key write re-reads the file as it writes, so another process's
    edit to the rest of *home*'s config (a running gateway, the user) is never overwritten."""
    from hermes_cli.config import atomic_config_write, read_user_config_raw
    from hermes_cli.config_backend import config_exists, write_config_key
    from hermes_cli.left_core_migration import _stamp_created
    path = home / "config.yaml"
    done = _recorded(home)
    marker = sorted(done | names)
    if config_exists(path):
        write_config_key(path, _INSTALLED_KEY, marker)
        return
    config = read_user_config_raw(path)
    config[_INSTALLED_KEY] = marker
    _stamp_created(home, config)
    atomic_config_write(path, config)


def _installed_dir(home: Path, entry) -> Optional[Path]:
    """*home*'s install of *entry*: the dir its install record ties to the catalog name, in either record
    shape (``catalog.name``, or the older top-level ``catalog_name``), else the dir of that name. Read by
    path, not by binding *home* (the installer's lookup reads the bound home only, and a bind at boot would
    freeze the launch environment)."""
    from hermes_cli.plugins_provenance import read_sidecar_rows
    plugins = home / "plugins"
    for name, row in read_sidecar_rows(plugins).items():
        block = row.get("catalog") if isinstance(row, dict) else None
        named = block.get("name") if isinstance(block, dict) else (row.get("catalog_name") if isinstance(row, dict) else None)
        if named == entry.name and (plugins / name).is_dir():
            return plugins / name
    return plugins / entry.name if (plugins / entry.name).is_dir() else None


def _settled(home: Path, entry) -> bool:
    """*home* already has *entry*: a tree the user put there (enabled or not, it is theirs), or one an
    earlier automatic attempt left that someone has since enabled or disabled. A tree a refused enable
    left behind (stamped by that attempt, in neither list) is retried."""
    from hermes_cli.left_core_migration import _plugins_listed
    from hermes_cli.memory_provider_migration import _failure_stamp
    target = _installed_dir(home, entry)
    if target is None:
        return _placed(home, entry).exists()  # the tree a failed attempt left is gone: the user removed it
    if not _failure_stamp(home, _attempt(entry)).exists():
        return True
    names = {entry.name, target.name}
    try:
        from hermes_yaml import safe_load
        names.add(str((safe_load((target / "plugin.yaml").read_text(encoding="utf-8-sig")) or {}).get("name") or ""))
    except (OSError, ValueError, AttributeError):  # no or malformed manifest: the dir names count
        pass
    enabled, disabled = _plugins_listed(home, tuple(names - {""}))
    return enabled or disabled


def _attempt(entry) -> str:
    """Failure-stamp name of this home's automatic install of *entry*."""
    return f"default-{entry.name}"


def _placed(home: Path, entry) -> Path:
    """Written when a failed automatic attempt left *entry*'s tree on disk (a refused enable)."""
    return home / "cache" / f"default-plugins.placed-{entry.name}"


def fetch_policy(home: Path) -> str:
    """``"allowed"``, ``"denied"`` (``security.allow_lazy_installs`` off, or the env opt-out) or
    ``"unreadable"`` for *home* (managed overlay applied). Nothing is fetched unless allowed, but an
    unreadable config keeps the home owed, so a repaired file is picked up. Read without binding the
    profile: a whole-profile bind at boot would freeze the launch environment before boot sets it up."""
    if os.environ.get("HERMES_DISABLE_LAZY_INSTALLS", "").strip().lower() in ("1", "true", "yes"):
        return "denied"
    from gateway.config_loader import read_yaml_layers
    try:
        security = read_yaml_layers(home).get("security")
    except Exception:  # health: allow BLE001 -- a malformed or unreadable config never grants a fetch
        logger.debug("default plugins: unreadable config for %s", home, exc_info=True)
        return "unreadable"
    allowed = (security if isinstance(security, dict) else {}).get("allow_lazy_installs", True) is True
    return "allowed" if allowed else "denied"


def fetch_allowed(home: Path) -> bool:
    return fetch_policy(home) == "allowed"


def install_defaults(home: Path, *, say: Callable[[str], None] = logger.info,
                     entries: Optional[list] = None) -> dict:
    """Install and enable every default plugin *home* never had. ``installed`` lists what this call
    installed, ``owed`` what is still to fetch (a failed install). One plugin's failure never raises."""
    from hermes_cli.left_core_migration import _first_cause, _install_into
    from hermes_cli.memory_provider_migration import _home_label, _note_failure, _note_success
    result: dict = {"installed": [], "owed": []}
    policy = fetch_policy(home)
    if policy == "unreadable":
        return {**result, "owed": [str(home)]}
    if policy == "denied":
        return {**result, "skipped": "lazy-installs-disabled"}
    done = _recorded(home)
    pending = [entry for entry in (default_entries() if entries is None else entries) if entry.name not in done]
    have = {entry.name for entry in pending if _settled(home, entry)}
    install = _install_into(home, consent=True)  # a reviewed default: its dependencies come with it
    for entry in pending:
        if entry.name in have:
            continue
        try:
            # A tree still on disk here is one an earlier automatic attempt left and nobody chose since
            # (_settled): discarded first, so a re-pin cannot wedge the retry at "already exists". Its
            # placed marker goes with it, since a tree missing because WE removed it is not the user's
            # removal. The install runs at this home's catalog pin, never an explicit ref (a ref off that
            # pin is recorded as a user's ``--ref`` hold that unattended updates never move), and
            # unforced, so it never overwrites another plugin already at the destination.
            leftover = _installed_dir(home, entry)
            if leftover is not None:
                _placed(home, entry).unlink(missing_ok=True)
            outcome = install(entry.name, discard=leftover)
        except Exception as exc:  # health: allow BLE001 -- network, uv or kill list: reported per plugin, never raised
            outcome = {"ok": False, "error": str(exc)}
        if outcome.get("ok"):
            _note_success(home, _attempt(entry))
            _placed(home, entry).unlink(missing_ok=True)
            have.add(entry.name)
            result["installed"].append(entry.name)
            say(f"  ✓ Installed default plugin '{entry.name}' for {_home_label(home)}")
            continue
        result["owed"].append(entry.name)
        _note_failure(home, _attempt(entry))  # marks a tree it left as ours to retry, not the user's
        if _installed_dir(home, entry) is not None:
            _placed(home, entry).parent.mkdir(parents=True, exist_ok=True)
            _placed(home, entry).touch()
        say(f"  ⚠ Default plugin '{entry.name}' could not be installed for {_home_label(home)}: "
            f"{_first_cause(str(outcome.get('error') or ''))}. Hermes retries at a later start; "
            f"`hermes plugins install {entry.name}` installs it now.")
    if have:
        _record(home, have)
    return result


def install_defaults_all_homes(*, say: Callable[[str], None] = print, wait: float = 900.0) -> dict:
    """Every profile home sharing this install (the default home plus each live profile). The catalog is
    read once; one home's failure never stops the next. Waits up to *wait* seconds for another installer
    to finish (``TimeoutError`` past that)."""
    from hermes_cli.plugin_catalog import fetch_live_catalog
    from pm.plugins_state import dependency_homes
    summary: dict = {"installed": [], "owed": []}
    policies = {home: fetch_policy(home) for home in dependency_homes()}
    summary["owed"] += [str(home) for home, policy in policies.items() if policy == "unreadable"]
    homes = [home for home, policy in policies.items() if policy == "allowed"]
    entries = default_entries() if homes else []  # no catalog read (or fetch) where nothing may install
    if homes and not (fetch_live_catalog() or {}).get("entries"):  # an expired offline cache has none
        # Offline: the in-tree defaults still install, but one the live catalog added since this release
        # is unknown, so the pass is owed until the live catalog is read.
        summary["owed"].append("live catalog")
    if not entries:
        return summary
    with _machine_lock(wait):  # never two installers in one home (an update tail beside a detached child)
        for home in homes:
            try:
                outcome = install_defaults(home, say=say, entries=entries)
            except Exception:  # health: allow BLE001 -- one home (unreadable config.yaml) never stops the rest; retried next run
                logger.warning("default plugins skipped for %s", home, exc_info=True)
                outcome = {"installed": [], "owed": [str(home)]}
            summary["installed"] += outcome["installed"]
            summary["owed"] += outcome["owed"]
    return summary


def _machine_lock(wait: float):
    """The OS-held lock every installer of the default set holds (the kernel frees it when its holder dies).
    Raises ``TimeoutError`` when another holder keeps it past *wait* seconds."""
    from hermes_cli.auth import _file_lock
    from pm.environments import dependency_home_root
    return _file_lock(_state(Path(dependency_home_root()), "lock"), threading.local(), wait,
                      "another default plugin install is running")


# ── detached child: first start, profile create ──────────────────────────────

_SETTLEMENTS = ("settled", "repair-settled")  #: settlement records of ONE installation


def _state(root: Path, name: str) -> Path:
    """A default-plugin state path in *root*'s shared cache. ``settled`` and ``repair-settled`` are
    settlement records of one installation and are keyed by its installation root (like the boot
    bootstrap's record and the launcher's pending-completion marker), so installations sharing a
    dependency home never read or overwrite each other's deferral; ``lock`` and ``rerun`` stay
    shared across the dependency home."""
    if name in _SETTLEMENTS:
        from pm.environments import install_key
        from pm.paths import install_root
        return root / "cache" / f"default-plugins.{name}.{install_key(install_root())}"
    return root / "cache" / f"default-plugins.{name}"


def _identity() -> str:
    from hermes_cli.boot_bootstrap import current_install_identity
    from pm.paths import install_root
    return current_install_identity(install_root()) or ""


def spawn_install(home: Optional[Path] = None) -> bool:
    """Start the detached child that installs the defaults for every home (*home*, when given, must allow
    fetching), unless the last attempt failed recently. A running child sees the request when it finishes
    and scans again. Never waits."""
    from hermes_cli._launchers import runtime_command
    from hermes_cli._subprocess_compat import windows_detach_flags_without_breakaway, windows_detach_popen_kwargs
    from hermes_cli.memory_provider_migration import _failed_recently
    from hermes_cli._subprocess_compat import IS_WINDOWS
    from pm.environments import dependency_home_root
    from pm.paths import install_root
    root = Path(dependency_home_root())
    if home is not None and fetch_policy(home) == "denied":
        return False
    _state(root, "settled").unlink(missing_ok=True)  # unsettled until a pass installs it, so every boot re-checks
    _state(root, "repair-settled").unlink(missing_ok=True)  # provisioning is requested: the repair deferral ends
    if _failed_recently(root, _BACKOFF):
        return False
    rerun = _state(root, "rerun")
    rerun.parent.mkdir(parents=True, exist_ok=True)
    rerun.touch()
    argv = runtime_command(install_root(), module="hermes_cli.default_plugins")
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    try:
        # detached-spawn: ok — git and dependency installs must neither delay a boot or a create nor die with it; one installer at a time (OS lock)
        subprocess.Popen(argv, **kwargs, **windows_detach_popen_kwargs())
    except OSError:
        if not IS_WINDOWS:
            raise
        # A job object without BREAKAWAY_OK refuses CREATE_BREAKAWAY_FROM_JOB; retry without it.
        subprocess.Popen(argv, **kwargs, creationflags=windows_detach_flags_without_breakaway())
    return True


def _run_child() -> int:
    """The detached child; one that finds another installer running leaves its request to that one."""
    from pm.environments import dependency_home_root
    root = Path(dependency_home_root())
    (root / "logs").mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s default-plugins %(message)s",
                        filename=str(root / "logs" / "default-plugins.log"))
    try:
        return 1 if install_and_record(say=logger.info, wait=1.0)["owed"] else 0
    except TimeoutError:
        return 0
    except Exception:  # health: allow BLE001 -- a detached child has no stderr: log the cause; install_and_record recorded the backoff
        logger.exception("default plugin install failed")
        return 1


def install_and_record(*, say: Callable[[str], None] = print, wait: float = 900.0) -> dict:
    """The one coordinator (update tail and detached child): :func:`install_defaults_all_homes` again until
    no rescan was requested meanwhile (a profile created during the pass), then the outcome the boot step
    reads: a failure begins the backoff, a clean pass marks this revision settled. A foreground pass owns
    provisioning from its start, so it also ends this installation's repair settlement whichever way the
    pass comes out: an owed pass leaves the backoff governing the next attempt and no settlement behind,
    and a pass that raises records the failure and invalidates the previous settled stamp before it
    re-raises; the boot bootstrap -- which also consults the step's provisioning state -- retries the
    installer on a later start once that backoff expires, unless a repair tail is itself still owed (its
    pending-completion marker defers provisioning until the tail completes)."""
    import time
    from hermes_cli.memory_provider_migration import _note_failure, _note_success
    from pm.environments import dependency_home_root
    root = Path(dependency_home_root())
    rerun = _state(root, "rerun")
    try:
        # The repair deferral is repair-only. Provisioning is requested now, so the boot step reads
        # this revision as unsettled from here on: an owed outcome below leaves the backoff -- not a
        # lingering deferral -- governing the next attempt, and a later boot retries the installer
        # once it expires.
        _state(root, "repair-settled").unlink(missing_ok=True)
        while True:
            started = time.time()
            outcome = install_defaults_all_homes(say=say, wait=wait)
            if not (rerun.exists() and rerun.stat().st_mtime >= started):
                break
    except BaseException:
        # A pass that raises (a broken profiles dir, a lost lock, an interrupt) still owns
        # provisioning: the previous settlement -- a repair deferral's plain stamp -- must not
        # survive it, or provisioning_owed() would stay False and no later boot would retry. The
        # failure backoff governs the next attempt, as it does for an owed outcome.
        _note_failure(root, _BACKOFF)
        try:
            _state(root, "settled").unlink(missing_ok=True)
        except OSError:  # a cache that cannot be unlinked: the failure recorded above is the outcome
            logger.debug("default plugins: could not invalidate the settled stamp", exc_info=True)
        raise
    if outcome["owed"]:
        _note_failure(root, _BACKOFF)
        # A later pass (a profile created after this revision settled) can fail too: owed again.
        _state(root, "settled").unlink(missing_ok=True)
        return outcome
    _note_success(root, _BACKOFF)
    _state(root, "settled").parent.mkdir(parents=True, exist_ok=True)
    _state(root, "settled").write_text(_identity(), encoding="utf-8")
    return outcome


def _state_text(path: Path) -> Optional[str]:
    """The trimmed text of a state file, None when it is missing; an unreadable file raises."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    return text.strip()


def _write_atomic(path: Path, text: str) -> None:
    """Write a marker atomically: a reader sees the old or the new text, never a torn one, and on
    POSIX a read-only marker file is replaced (its directory is what must stay writable; on Windows
    ``os.replace`` over a read-only destination can fail, leaving the settlement partial -- deferred
    through the owed repair's pending-completion marker)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # a directory or a vanished tmp path: never mask the write's own outcome
            pass


#: Second line of a settled stamp recording a repair settlement whose ``repair-settled`` marker
#: could not be written: the boot step reads it as settled-but-owed, exactly like the marker.
_REPAIR_OWED = "repair-settled"


def _repair_tail_owed() -> bool:
    """Whether this install still owes an interrupted-update repair tail: the launcher arms its
    ``source-completion-pending`` marker before the tail runs and clears it only when a tail
    finishes, so while it exists the repair owns provisioning -- even on a launch that skips the
    repair (its retry backoff, its spent retry budget) and whatever the settlement records say."""
    from hermes_cli.venv_sync import completion_pending_path
    from pm.paths import install_root
    return completion_pending_path(install_root()).is_file()


#: :func:`settle_revision` outcomes. Every one but ``SETTLE_UNRECORDED`` is a durable deferral the
#: boot step reads as settled-but-owed (or, for ``SETTLE_RECORDED`` with a readable identity, as the
#: plain settled stamp); ``SETTLE_UNRECORDED`` means neither record names the repair launch, so only
#: the owed repair tail itself (:func:`_repair_tail_owed`) keeps provisioning deferred.
SETTLE_RECORDED = "recorded"
SETTLE_PARTIAL = "partial"
SETTLE_UNRECORDED = "unrecorded"


def _settled_text(identity: str, *, owed: bool) -> str:
    """A settled stamp's text: the identity, plus :data:`_REPAIR_OWED` when the repair-settled
    marker could not carry the deferral itself."""
    return f"{identity}\n{_REPAIR_OWED}" if owed and identity else identity


def _read_settled(text: Optional[str]) -> tuple[Optional[str], bool]:
    """(identity, owed) of a settled stamp's text; (None, False) when the stamp is missing."""
    if text is None:
        return None, False
    identity, _, owed = text.partition("\n")
    return identity.strip(), owed.strip() == _REPAIR_OWED


def settle_revision() -> str:
    """Record this revision settled for the boot step without provisioning anything.

    The repair tail that finishes an interrupted update (``--finish-update``) installs no catalog
    default plugin: a default installed at launch time is a new plugin workspace member (a new
    dependency generation), and finishing an owed tail must build none (#123340). The boot
    bootstrap's own step would otherwise find this revision unsettled and spawn the detached
    installer on that same launch.

    The deferral is recorded in two independent places, each attempted on its own so that one
    failed write cannot take the other down with it. Both belong to this installation: they are keyed
    by its installation root (:func:`_state`), so another installation sharing the dependency home
    neither reads nor overwrites them:

    * the ``repair-settled`` marker (atomic), naming this install's identity -- empty when the
      identity is unreadable. The boot step reads a marker naming this revision (or an empty one,
      scoped to the first readable boot) as settled-but-owed: ``{"ok": True, "owed": True}`` with
      no installer spawned, on this launch and on every later start of the revision;
    * the ``settled`` stamp (atomic too: on POSIX a read-only stamp is replaced, its directory being
      what must stay writable), naming the same identity, and carrying :data:`_REPAIR_OWED` when the
      marker could not be written: the boot step reads that as settled-but-owed too, so a failed
      marker write still leaves the default owed and nothing spawned. With both records written the
      stamp is the plain identity, the boot step returns ``{"ok": True}`` outright, and no restart of
      this revision spawns an installer until a foreground pass provisions the default (the next
      install, ``hermes update``) or a profile is created (:func:`spawn_install` ends the deferral).

    Returns :data:`SETTLE_RECORDED` when both records were written, :data:`SETTLE_PARTIAL` when
    only one was (a durable deferral all the same: the boot step spawns nothing and the default
    stays owed), and :data:`SETTLE_UNRECORDED` when neither was -- then the boot step has no sign
    of this repair launch, and the caller must leave the repair tail owed rather than report it
    done: the owed repair's own marker keeps the boot step deferring on the launches that follow
    (:func:`step_install_default_plugins`).
    """
    from pm.environments import dependency_home_root
    root = Path(dependency_home_root())
    try:
        identity = _identity()
    except (OSError, ValueError):  # a broken tree's identity is unknown, not a reason to skip the marker
        logger.debug("default plugins: could not read the install identity", exc_info=True)
        identity = ""
    marker_ok = False
    try:
        _write_atomic(_state(root, "repair-settled"), identity)
        marker_ok = True
    except OSError:
        logger.debug("default plugins: could not write the repair-settled marker", exc_info=True)
    stamped = False
    if identity:  # no identity, no stamp to name: the marker (empty) is the whole deferral
        try:
            _write_atomic(_state(root, "settled"), _settled_text(identity, owed=not marker_ok))
            stamped = True
        except OSError:
            logger.debug("default plugins: could not write the settled stamp", exc_info=True)
    if marker_ok and stamped:
        return SETTLE_RECORDED
    return SETTLE_PARTIAL if marker_ok or stamped else SETTLE_UNRECORDED


def provisioning_owed(identity: Optional[str] = None) -> bool:
    """Whether this installation still owes default-plugin provisioning at boot: False when its own
    settled stamp is a plain one (no repair-owed line) naming this readable revision and no repair
    tail is owed -- the state in which :func:`step_install_default_plugins` answers a plain
    ``{"ok": True}``. (With ``security.allow_lazy_installs`` off for every home the step answers the
    ``"skipped"`` dict instead while this still reads False: the step is idempotent there and spawns
    nothing; a boot record that holds no ``install_default_plugins`` result is not consulted.)
    Anything else is owed: no stamp, one naming another revision, a repair-owed one, an unreadable
    state, or an owed repair tail.

    The boot bootstrap asks this besides trusting its own per-revision record of the step: a
    foreground pass that comes back owed -- or raises -- clears this installation's settled stamp,
    and a record of the step's earlier plain ``{"ok": True}`` would otherwise keep every later start
    from retrying it."""
    from pm.environments import dependency_home_root
    try:
        if identity is None:
            identity = _identity()
        if _repair_tail_owed():
            return True
        settled, owed = _read_settled(_state_text(_state(Path(dependency_home_root()), "settled")))
    except (OSError, ValueError):  # unreadable state: the boot step reports it, never settles it
        return True
    return settled != identity or owed


def step_install_default_plugins() -> dict:
    """Boot-bootstrap step, never blocking the start: owed (later starts re-check, without network) until a
    child reports every default settled for this revision, or a repair tail settles it
    (:func:`settle_revision`). Settled-but-owed -- ``{"ok": True, "owed": True}``, spawning nothing --
    while the repair tail is owed (:func:`_repair_tail_owed`: the launcher's pending-completion
    marker keeps the repair owing provisioning, whatever this installation's settlement records say),
    while this installation's repair-settled marker names this revision (or is empty, scoped here to
    this readable identity), or while its settled stamp carries its :data:`_REPAIR_OWED` line; a
    plain settled stamp of this installation naming this revision returns ``{"ok": True}``. An owed
    start outside the backoff starts one detached installer."""
    from pm.environments import dependency_home_root
    from pm.plugins_state import dependency_homes
    try:
        if all(fetch_policy(home) == "denied" for home in dependency_homes()):
            return {"ok": True, "skipped": "lazy-installs-disabled"}
        if _repair_tail_owed():
            return {"ok": True, "owed": True}
        root = Path(dependency_home_root())
        identity = _identity()
        settled, owed = _read_settled(_state_text(_state(root, "settled")))
        if settled is not None and settled == identity:
            return {"ok": True, "owed": True} if owed else {"ok": True}
        marker = _state(root, "repair-settled")
        repair = _state_text(marker)
        if repair is not None and repair in ("", identity):
            if not repair and identity:  # scope the deferral to this revision now that it is readable
                try:
                    _write_atomic(marker, identity)
                except OSError:  # an unwritable cache keeps the empty marker matching any revision
                    logger.debug("default plugins: could not scope the repair-settled marker", exc_info=True)
            return {"ok": True, "owed": True}
        return {"ok": True, "spawned": spawn_install(), "owed": True}
    except (OSError, ValueError) as exc:  # unreadable profiles dir, failed spawn: still owed, retried next boot
        return {"ok": False, "error": str(exc), "owed": True}


if __name__ == "__main__":
    sys.exit(_run_child())
