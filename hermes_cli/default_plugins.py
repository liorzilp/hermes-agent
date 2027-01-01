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
deferral), a foreground pass provisions the default, or the state is unlinked. A foreground pass
takes provisioning over durably: before it touches the settlement it records its request
(:func:`_request_provisioning`) with a fresh token, and until a settlement names that token
(:data:`_CONSUMED_PREFIX`) the request is an outstanding obligation -- a repair-settled marker or a
settled stamp it supersedes stops deferring the default, even one it cannot unlink (an immutable
record, a transient permission failure), and the retry a failed pass leaves reaches the installer. A
request a settlement does name is stale (left behind by a clear that failed) and supersedes nothing,
so a newer repair settlement keeps its deferral. A request is retired -- unlinked -- only by the
settlement that names its token, or by a repair settlement that could not read its token and removed
it, in the machine-lock section that also read the token it compared -- and every mint of a request
record either takes that same lock or creates a record only where none stands
(:func:`_mint_request_if_absent`: a hard link, or an exclusive create where the filesystem has no hard
links, whose write failure withdraws the record it created only while the path still names that
inode -- in the machine-lock section every replace of the record takes -- and otherwise leaves it
standing) -- so the record a retirement compared is never replaced or withdrawn under it: an older
pass settling after a newer pass minted its own request leaves that newer request and the failure
backoff it recorded standing, and a failed publication never withdraws another pass's record. A
request record whose bytes cannot be read at all, when it also cannot be removed, leaves the
settlement records marked :data:`_REQUEST_UNDECIDED` and the repair owed (:data:`SETTLE_OBSTRUCTED`):
its precedence over the settlement is undecided, so the boot step defers the default rather than
spawn an installer over it -- but only while the request record the settlement could not read is
still the record that is there (:func:`_undecided_standing`: the flag carries the observed inode,
modification time and size of that record as a change detector, an atomic mint gives a newer request
a new inode, and a record that is gone resolves the flag; a bare flag, recorded when not even the
stat could be taken, stands only while the record still cannot be read). A settlement record whose
own bytes cannot be read or decoded leaves that precedence unanswered as well: the boot step defers
the default rather than spawn over it, the state is owed, and a failed pass leaves the record
standing; each evidence snapshot a decision is taken from reads every settlement record once, so a
read that fails is the same answer to every question that snapshot answers (the boot step confirms a
verdict from a second snapshot and defers rather than spawn on one that changes under it). A record
whose bytes are readable but not UTF-8 is named by a
token derived from those bytes. A foreground pass that minted no request owns no record, stamp or
failure backoff: it leaves the repair-settled marker and any settlement record exactly as they stand,
publishes a plain stamp only where no settlement record exists -- by a non-replacing create, so a
settlement that lands after the observation is never replaced -- and clears no backoff while a
settlement record or another generation's request stands. Every settlement-path write, replacement and
removal -- a clean pass's publications and retirement, a repair settlement's records, a failed pass's
invalidation, a start's or a profile create's withdrawal of the settlement records, a foreground
pass's removal of the repair-settled marker, the withdrawal of a torn plain stamp and the boot step's
scoping of an empty marker -- runs in the machine-lock section every settlement publisher takes, and a
publisher that could not take that lock -- a pass whose wait timed out, a repair tail behind an
installer, a lock file that cannot be opened -- creates a record only where none stands, leaves one
that stands exactly as it is, writes over and removes nothing and retires nothing. Holding the lock
therefore excludes every other replacement and removal: a settlement record a lock holder writes,
compares or removes is never replaced, withdrawn or deleted under it. It does not exclude creation: a
publisher that could not take the lock may still create a record where none stands, naming the request
it read there, so a holder's own removal spares a record that names the token the holder just minted
and every record it did not observe standing before its mint -- an exclusive create's inode stands at
the path, empty or part-written, before its text exists (:func:`_create_record`) -- as does a failed
pass, which deletes only the records its decision snapshot proves deletable and that still stand as
the records it observed before it minted (:func:`_mint_request_and_unlink_settlement`,
:func:`_invalidate_settlement`). A pass that minted a token
leaves a newer generation's settlement evidence (a record naming its request, a repair-owed line, a
standing undecided flag) standing as well; an installation identity that cannot be read is unknown,
not evidence that a record names another revision. While the repair tail is itself still owed --
the launcher's ``source-completion-pending`` marker is armed until a tail completes, including when
the settlement recorded nothing at all -- the boot step defers the default whatever its own records
say, so a launch that skips an owed repair (the retry backoff, the spent retry budget) provisions
nothing either. The boot bootstrap consults the step's own provisioning state besides its
per-revision record (when that record holds the default-plugin step and does not already flag it
owed), so a default left owed by a foreground pass (a fresh install, ``hermes update``), including
one whose pass raised, is retried by a later boot once its backoff expires. Nothing is fetched where
``security.allow_lazy_installs`` is off, and a failed attempt backs the next one off (an hour,
doubling to a week).

The boot step's spawn is a *conditional publication* and refusal is non-destructive across its whole
lifecycle (:func:`_mint_request_and_unlink_settlement`, :func:`_commit_conditional_spawn`): the commit
takes the machine lock, requires a real kernel lock there (:func:`_settle_lock`: a helper with neither
``fcntl`` nor ``msvcrt`` excludes no other process and is no machine lock), commits only under the
pair and request generation its decision was taken on, mints the request and then verifies the mint --
the generation is still its own mark, the settlement pair still reads the marks it read before the mint,
and the request record the mint displaced is the generation the decision judged. The mint is one
publication boundary (:func:`_mint_request`): it replaces exactly the record it *kept* -- read once and
held, its bytes in memory, mirrored beside the path -- or, where nothing stands, it *creates* its own
record (a hard link, or an exclusive create where the filesystem cannot link) and replaces nothing, so
no lockless request another pass created in the mint window is ever replaced under it, and a record
another publisher is writing right now is not the mint's to displace at all (it publishes nothing). A
refused mint *restores* the record it displaced from the bytes it held -- the obligation stands again,
unchanged, never a torn copy and never a stale mirror's record -- and a mint that replaced nothing is
marked refused (:data:`_REQUEST_REFUSED`: no later boot reads it as an outstanding obligation over the
settlement that refused it) and withdrawn by the inode it wrote, so neither step reads a record that
may no longer be readable. A mint that displaced a record whose bytes could not be kept, or whose
restore cannot be written, stands as the obligation itself rather than destroying it. A mint that
cannot be written, or whose verification cannot read the generation or the pair, refuses as well
rather than reporting an unverified commit: the decision is taken again -- unless a settlement record
already names the token just minted (a repair that could not take the lock, having read this fresh
token): the obligation is spent, and the mint stands rather than being rolled back from under the
settlement that answered it. A decision taken over an unknown generation (a lost generation mark: a
failed bump, an unreadable generation record) commits on the pair and the request record and its own
successful mark clears the loss, so a transient generation loss never strands an installation. The
request record a boot commit replaces is never one another pass created in the mint window: the
exclusive create and the hard link both verify the inode they published is the record that stands
(:func:`_mint_request_if_absent`, :func:`_create_request_if_absent`), and a record that lost the path
reports no token. A settlement-path removal compares liveness (:func:`_unlink_request`: a record a
publisher holds the claim on stands), and an unreadable request is re-read under the lock before it is
judged or removed -- and a record the re-read finds absent is removed by nothing (the check and the
unlink are not two operations over a pathname a lockless writer can create between them). A failed
pass decides its outcome once, from one classification (:func:`_newer_outcome_detail`: settled,
unfinished, undecided or its own, with the token of the record the verdict rests on) over one read of
the request record and the pair -- the request record read before a live settlement publication is
weighed, one read repeated when it fails (a transient error is not uncertainty), and a pass that
could not take the machine lock records its own backoff rather than assume a request record naming
another pass is settled. Failure backoff is *owned*: the request token in ``.failed.owner`` owns the
counter (:func:`_record_failure`), so an older pass never grows or resets a newer pass's counter, a
pass that minted nothing (its mint declined over a record it did not publish) still owns the failure
over the settlement pair it observed before its pass (:func:`_settlement_is_stood`), and a clean pass
clears only the counter its own generation owns (:func:`_clear_backoff`). Ownership is *established*,
never assumed: ownership unknown leaves a settlement unsettled (:func:`_settlement_decline`), an absent
request record names no pass while a settlement record names another generation's token
(:func:`_request_is_current`), a refused mint is inert to every reader, and an undecided flag counts
only on a record that could be this revision's and only while it can be verified as still standing.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, NamedTuple, Optional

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


#: The machine lock's timeout message: another installer holds the lock, so the request is live with
#: that pass (not a provisioning failure, and no backoff is recorded for it).
_LOCK_HELD = "another default plugin install is running"


def _is_lock_timeout(exc: TimeoutError) -> bool:
    """Whether *exc* is the machine lock's timeout (another installer running) and not a pass's own
    network timeout."""
    return str(exc).startswith(_LOCK_HELD)


def _machine_lock(wait: float):
    """The OS-held lock every installer of the default set holds (the kernel frees it when its holder dies),
    and every state transition that retires a provisioning request takes. Raises ``TimeoutError`` when
    another holder keeps it past *wait* seconds -- and when no kernel lock module is importable at all
    (``fcntl`` on POSIX, ``msvcrt`` on Windows: :func:`hermes_cli.auth._file_lock_kernel_backend`),
    because ``_file_lock``'s depth-only fallback excludes no other process and is no machine lock: the
    installer scan waits for a lock no other process can be excluded from, like one held elsewhere."""
    from hermes_cli import auth
    from hermes_cli.auth import _file_lock
    from pm.environments import dependency_home_root
    if not auth._file_lock_kernel_backend():
        raise TimeoutError(_LOCK_HELD)
    return _file_lock(_state(Path(dependency_home_root()), "lock"), threading.local(), wait, _LOCK_HELD)


@contextmanager
def _settle_lock(wait: float):
    """The machine lock for one state transition, yielding whether it was taken. Every settlement-path
    write, replacement, removal and retirement runs in this section, so a holder's read-compare-unlink
    is exclusive against every other replacement and removal (not against a publisher that holds no
    lock and creates a record where none stands: :func:`_publish_record`). Another installer holding
    the lock past *wait* (its scan is running), an unusable lock file, or a lock helper that can take
    no kernel lock at all (neither ``fcntl`` nor ``msvcrt`` here: :func:`hermes_cli.auth._file_lock`'s
    depth-only fallback excludes no other process, so it is no machine lock) yields False: the caller
    then writes only where it cannot displace a settlement record -- a record that stands is left
    exactly as it is, and nothing is retired or deleted (:func:`_publish_record`) -- rather than hold a
    start or a repair tail on a running install. A conditional spawn commit refuses without it. A
    section this thread already holds is recorded (:func:`_machine_lock_held`), so a publication inside
    it knows the lock is taken and never reacquires it (the lock file refuses the same thread)."""
    from hermes_cli import auth

    if not auth._file_lock_kernel_backend():
        logger.debug("default plugins: no kernel lock backend; the state transition runs unserialized")
        yield False
        return
    lock = _machine_lock(wait)
    try:
        lock.__enter__()
    except OSError:  # TimeoutError included: the lock stayed held past *wait*
        logger.debug("default plugins: machine lock not taken; the state transition runs unserialized",
                     exc_info=True)
        yield False
        return
    _MACHINE_SECTIONS.depth = getattr(_MACHINE_SECTIONS, "depth", 0) + 1
    try:
        yield True
    finally:
        _MACHINE_SECTIONS.depth -= 1
        lock.__exit__(*sys.exc_info())


#: The machine-lock sections this thread took (:func:`_settle_lock`): the *depth* of the sections it is
#: inside, and the *wait* budget of the pass it is running (:func:`_pass_wait`). The lock file's holder is
#: per-call (a section is not reentrant: a second section of the same thread waits on the lock like any
#: other), so a publication that runs inside a section asks these instead of taking the lock again.
_MACHINE_SECTIONS = threading.local()


def _machine_lock_held() -> bool:
    """Whether this thread is inside a machine-lock section it took itself (:func:`_settle_lock`)."""
    return getattr(_MACHINE_SECTIONS, "depth", 0) > 0


@contextmanager
def _pass_wait(wait: float):
    """The wait budget of the pass whose sections run inside this: every exceptional wait the pass's
    publications take (a publication claim, a failed create's withdrawal) draws on the pass's own wait
    (:func:`_wait_budget`) rather than on the module default."""
    previous = getattr(_MACHINE_SECTIONS, "wait", None)
    _MACHINE_SECTIONS.wait = wait
    try:
        yield wait
    finally:
        _MACHINE_SECTIONS.wait = previous


def _wait_budget() -> float:
    """The wait a publication's own exceptional section may spend: the running pass's wait when a pass
    set one (:func:`_pass_wait`), :data:`_STATE_LOCK_WAIT` otherwise."""
    wait = getattr(_MACHINE_SECTIONS, "wait", None)
    return _STATE_LOCK_WAIT if wait is None else wait


# ── detached child: first start, profile create ──────────────────────────────

_SETTLEMENTS = ("settled", "repair-settled")  #: settlement records of ONE installation
_PROVISION_REQUESTED = "provision-requested"  #: a foreground pass owns provisioning for ONE installation
_INSTALL_RECORDS = _SETTLEMENTS + (_PROVISION_REQUESTED,)  #: every record keyed by installation root


def _state(root: Path, name: str) -> Path:
    """A default-plugin state path in *root*'s shared cache. The settlement records (``settled`` and
    ``repair-settled``) and the foreground ``provision-requested`` record are records of one
    installation and are keyed by its installation root (like the boot bootstrap's record and the
    launcher's pending-completion marker), so installations sharing a dependency home never read or
    overwrite each other's deferral; ``lock`` and ``rerun`` stay shared across the dependency home."""
    if name in _INSTALL_RECORDS:
        from pm.environments import install_key
        from pm.paths import install_root
        return root / "cache" / f"default-plugins.{name}.{install_key(install_root())}"
    return root / "cache" / f"default-plugins.{name}"


def _identity() -> str:
    from hermes_cli.boot_bootstrap import current_install_identity
    from pm.paths import install_root
    return current_install_identity(install_root()) or ""


def _identity_text() -> str:
    """This installation's identity as a state record spells it: empty when it cannot be read (a broken
    artifact, an unresolvable install root), which a record carries as an empty identity line."""
    try:
        return _identity()
    except (OSError, ValueError):  # health: allow BLE001 -- a broken tree's identity is unknown
        logger.debug("default plugins: could not read the install identity", exc_info=True)
        return ""


def _current_identity() -> Optional[str]:
    """This installation's identity, None when it cannot be read or is empty -- unknown, which is told
    apart from a known identity: a record is ruled out as another revision's only when this
    installation's identity is known to differ (:func:`_record_revision_matches`)."""
    return _identity_text() or None


# ── record text: an identity line, then flag lines ───────────────────────────

#: A settlement record's line naming the provisioning request it supersedes: that request's token
#: (:func:`_request_provisioning`). A request is outstanding until a settlement record names its token,
#: which is what orders a request against a settlement without a clock: a request that outlives a
#: failed clear is stale (the settlement is newer), and a settlement record that cannot be unlinked
#: cannot outlive a newer request (it cannot name the token that request minted later).
_CONSUMED_PREFIX = "request="

#: A provisioning request's extra line recording that its token is a *refused* speculative mint: the
#: boot step's conditional spawn commit minted it and then refused the commit (the state moved under
#: the mint), and could not withdraw it. Such a request is not an outstanding obligation
#: (:func:`_request_outstanding`, :func:`_provisioning_requested`): it was never published as one, so
#: no later boot may take it as authority to override the settlement that refused it.
_REQUEST_REFUSED = "spawn-refused"

#: A settled stamp's extra line recording a repair settlement whose ``repair-settled`` marker could not
#: be written: the boot step reads it as settled-but-owed, exactly like the marker.
_REPAIR_OWED = "repair-settled"

#: A settlement record's extra line recording a provisioning request it could neither name (its bytes
#: could not be read) nor remove: the request's precedence over the settlement is undecided, so the
#: boot step reads the deferral as settled-but-owed and spawns nothing, and :func:`settle_revision`
#: answers :data:`SETTLE_OBSTRUCTED` -- the repair stays owed. The flag names what the settlement
#: could still observe of that request record, its inode, modification time and size
#: (:func:`_request_fingerprint`), and stands only while the record still matches
#: (:func:`_undecided_standing`).
_REQUEST_UNDECIDED = "request-undecided"
_REQUEST_UNDECIDED_PREFIX = _REQUEST_UNDECIDED + "="

#: Prefix of the token of a request record whose bytes are not UTF-8 (:func:`_raw_request_token`): no
#: minted token (16 hex digits) carries it, and the boot step derives the same token from the bytes.
_RAW_TOKEN_PREFIX = "raw:"

#: A record's blank terminator: every state record of this installation (:func:`_marker_text`,
#: :func:`_settled_text`, :func:`_request_text`) ends with an empty line, and no record carries a
#: blank line before its end. A record is *complete* on disk only when the terminator is there
#: (:func:`_record_complete`), which tells a finished record from the prefix an exclusive create
#: shows at its path while its write is still running (:func:`_create_record`): the record naming no
#: revision and carrying no flag is ``"\n\n"`` once written, and ``""`` -- no record at all -- only
#: while its write has not begun. No participant that deletes, invalidates or rebuilds a record from
#: its text touches an incomplete one: its publisher is still writing it, and it stands.
_RECORD_END = "\n\n"

#: Seconds a state transition waits for the machine lock before it proceeds without retiring anything:
#: the lock serializes a settlement's read-then-retire -- so an older pass cannot delete a newer
#: pass's request -- and is held beyond that only by a running install's scan, which a start or a
#: repair tail must not wait on.
_STATE_LOCK_WAIT = 2.0

#: What reading a settlement record's text raises when its contents cannot be determined: a missing
#: record is None (:func:`_state_text`); a record whose bytes cannot be read raises ``OSError`` and one
#: that is not UTF-8 raises ``UnicodeDecodeError``. Both leave the record's contents unknown -- a
#: question the readers below answer apart from a missing record's.
_RECORD_UNREADABLE = (OSError, UnicodeDecodeError)

#: Suffix of a state record's publication-claim file: the file an exclusive-create publisher takes an
#: exclusive advisory lock on before it creates the record's inode, and holds until its write ends
#: (:func:`_take_claim`). An incomplete record whose claim is free has no publisher finishing it -- an
#: *abandoned* publication -- which a reader may recover (:func:`_record_read`); a live publisher's
#: claim tells its in-progress record from it (:func:`_publication_live`). The claim file is never
#: removed: a lock on a stable inode has no unlink-then-lock race, and the kernel drops the lock with
#: the descriptor that holds it.
_CLAIM_SUFFIX = ".claim"

#: Errnos a non-blocking claim attempt reports while another descriptor holds the claim: flock's
#: EWOULDBLOCK (EAGAIN) and msvcrt LK_NBLCK's EACCES/EDEADLOCK (``hermes_cli._early_recovery``).
_CLAIM_HELD = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK})

#: File name of the settlement-state generation record in the state directory (:func:`_generation`):
#: one token, replaced atomically -- always by a fresh random token, never one derived from the token
#: before it -- by every transition that creates, replaces or removes one of this installation's
#: settlement records or its provisioning request (:func:`_bump_generation`). It is the state's
#: *announcement* of transitions, dependency-home-wide (one record for every installation sharing the
#: state directory, so an unrelated installation's transition can only refuse a commit, never let one
#: through): the boot step decides at one generation and its spawn's commit refuses when the generation
#: moved -- or cannot be read, or a bump failed (:data:`_GENERATION_UNKNOWN`) -- since the decision
#: (:func:`_mint_request_and_unlink_settlement`). A transition that publishes an incomplete record
#: marks it before its inode becomes visible and again when its write has ended, so a decision that
#: read the generation while the publication was in flight finds a different one when it commits. A
#: token that is never derived from the previous one cannot repeat a value an earlier reader saw in
#: the practical case, though it is a random token, not a counter: replay is improbable, not impossible.
_GENERATION_NAME = "default-plugins.generation"

#: Suffix of the sidecar marking a generation whose last bump failed: while it stands the state
#: directory's generation is *unknown* (:data:`_GENERATION_UNKNOWN`), because a transition may have
#: happened without announcing itself. A later successful bump removes the sidecar.
_GENERATION_LOST_SUFFIX = ".lost"

#: The generation reading of a state record that cannot be read, or whose last bump failed: the
#: generation cannot be known, so a spawn commit cannot compare it: a decision taken at it commits on
#: the settlement pair and the request record, and clears the loss with its own mark (:func:`_commit_conditional_spawn`). Told apart from None: the
#: generation of a state directory that has no generation record yet (no transition has run there), a
#: generation a commit still compares.
_GENERATION_UNKNOWN = object()

#: The default of a commit's ``at_generation``: no decision generation to commit against. Told apart
#: from None -- the generation of a state directory that has no generation record yet, which is still a
#: generation a commit must not move past (:func:`_mint_request_and_unlink_settlement`).
_NO_GENERATION = object()

#: What a commit's settlement-pair snapshot carries when it records no request generation to compare
#: against (a plain mapping without :class:`_Snapshot`'s attribute: the non-decision callers).
_NO_REQUEST = object()


def _generation_file(path: Path) -> Path:
    """The generation record (:data:`_GENERATION_NAME`) of the state directory the record at *path*
    stands in."""
    return path.parent / _GENERATION_NAME


def _generation_lost(path: Path) -> Path:
    """The sidecar (:data:`_GENERATION_LOST_SUFFIX`) of the state directory the record at *path*
    stands in: it stands while the last transition's generation bump could not be written."""
    return _generation_file(path).with_name(_GENERATION_NAME + _GENERATION_LOST_SUFFIX)


def _generation(root: Path) -> object:
    """The generation this installation's settlement state is at: the token of
    :data:`_GENERATION_NAME`; None when no generation record stands there yet (no transition has run);
    or :data:`_GENERATION_UNKNOWN` when it cannot be known -- the record cannot be read, is empty, or a
    bump failed and left the lost sidecar (:data:`_GENERATION_LOST_SUFFIX`). Every transition of the
    settlement records or the provisioning request replaces it (:func:`_bump_generation`), and a
    transition that could not mark itself makes the generation unknown rather than leaving the older
    token standing as if nothing had happened."""
    state = _state(root, "generation")
    try:
        if _generation_lost(state).exists():
            return _GENERATION_UNKNOWN
    except OSError:
        return _GENERATION_UNKNOWN
    try:
        text = _state_text(state)
    except _RECORD_UNREADABLE:
        return _GENERATION_UNKNOWN
    if text is None:
        return None
    token = text.strip()
    return token or _GENERATION_UNKNOWN


def _bump_generation(path: Path, token: Optional[str] = None) -> bool:
    """Mark a transition of the settlement state beside the record at *path*: replace the state
    directory's generation (:data:`_GENERATION_NAME`) with a fresh token (*token* when the caller must
    recognize its own mark, as :func:`_mint_request` does), and report whether the mark was written.
    Never raises: a transition that cannot mark itself still happened. A failed mark is not left
    indistinguishable from an unchanged generation: the lost sidecar is written instead
    (:data:`_GENERATION_LOST_SUFFIX`), so the next reader sees :data:`_GENERATION_UNKNOWN` -- a
    decision taken before it refuses to compare it, and a decision taken after it commits on the
    settlement pair and the request record instead -- until a later bump succeeds and removes the
    sidecar. A publisher
    that holds no machine lock marks its transition before its record becomes visible and again when
    its write has ended, so a decision that read the generation while the publication was in flight
    finds a different one when it commits."""
    try:
        _write_atomic(_generation_file(path), token or os.urandom(8).hex())
    except OSError:
        logger.debug("default plugins: could not mark the settlement generation", exc_info=True)
        try:
            _generation_lost(path).write_bytes(b"lost\n")
        except OSError:  # the state directory cannot be written at all: the older token stands as it was
            logger.debug("default plugins: could not record the lost settlement generation", exc_info=True)
        return False
    try:
        _generation_lost(path).unlink(missing_ok=True)
    except OSError:
        logger.debug("default plugins: could not clear the lost settlement generation", exc_info=True)
    return True


def _temporary_for(path: Path) -> Path:
    """A temporary name for one publication of the record at *path*: in the record's own directory (the
    link or rename that publishes it stays on one filesystem) and unique to that publication -- the
    process id and a fresh nonce -- so two publishers of the same record in one process (threads)
    never write the same temporary file (:func:`_create_record`, :func:`_write_atomic`)."""
    return path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")


class _LiveText(str):
    """The text of a settlement record whose publication is still running (:func:`_record_read` with
    ``in_progress`` True): the prefix the record holds, marked as evidence of a record being published
    right now. It is a string (the prefix) and compares as one, and :func:`_record_live` tells it from
    a complete or abandoned record's text: a live prefix says a settlement record exists -- so every
    replacement, removal and invalidation spares it -- and settles nothing: its publisher may still
    add the line naming the request it supersedes, the repair-owed line or an undecided flag."""


def _record_live(contents: object) -> bool:
    """Whether a settlement snapshot's entry is a record a publisher is writing right now."""
    return isinstance(contents, _LiveText)


def _claim_path(path: Path) -> Path:
    """The publication-claim file of the record at *path* (:data:`_CLAIM_SUFFIX`)."""
    return path.with_name(path.name + _CLAIM_SUFFIX)


def _claim_try(fd: int, *, shared: bool = False) -> bool:
    """Whether the descriptor *fd* just took the publication claim on the file it is open on: an
    exclusive advisory lock (``flock`` on POSIX, one byte of ``msvcrt.locking`` on Windows) that the
    kernel drops with the descriptor. False while another descriptor holds it; raises where the
    filesystem cannot lock at all. A *shared* attempt (a reader testing the claim, never a publisher:
    :func:`_publication_live`) succeeds only while no publisher holds the exclusive claim and takes
    only a shared lock on POSIX, so two readers testing one free claim never see each other's test as
    a publisher's (on Windows the lock is exclusive either way: a reader's test is momentary there)."""
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)  # msvcrt locks from the file position
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except ImportError as exc:  # neither locking module is importable here: the claim cannot be tried
        raise OSError(errno.ENOSYS, "no kernel lock module for the publication claim") from exc
    except OSError as exc:
        if exc.errno in _CLAIM_HELD:
            return False
        raise
    return True


def _take_claim(path: Path, wait: float) -> Optional[int]:
    """Hold this publisher's claim on an exclusive create of the record at *path*: the claim file's
    descriptor, locked exclusively (:func:`_claim_try`), or None when another publisher holds it (it is
    creating that record now) or the filesystem cannot claim. The caller closes the descriptor when its
    write has ended (:func:`_release_claim`). A publisher that cannot claim publishes nothing: an
    incomplete record without a held claim is what an abandoned one looks like."""
    claim = _claim_path(path)
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(claim, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        logger.debug("default plugins: could not open the publication claim of %s", path, exc_info=True)
        return None
    try:  # the descriptor is open from here on: every interrupt past this point closes it
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                if _claim_try(fd):
                    return fd
            except OSError:  # cannot claim here: this publication publishes nothing
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    except BaseException:  # an interrupt while waiting: the descriptor is closed here too
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    try:
        os.close(fd)
    except OSError:
        pass
    return None


def _release_claim(fd: int) -> None:
    """Release a publication claim (:func:`_take_claim`): closing its descriptor drops the lock."""
    try:
        os.close(fd)
    except OSError:
        pass


def _publication_live(path: Path) -> bool:
    """Whether a publisher may hold the publication claim of the record at *path* -- an exclusive
    create is writing it right now, as far as a reader can tell. False only when the claim was
    *tested* free, or when no claim file stands (a record's publisher creates it only after its claim
    is taken, so no publisher holds a claim no file holds). True when the claim file cannot be opened
    and when the test itself fails (cannot be locked here): a failed test cannot establish that no
    publisher holds the claim, so the reader spares the record -- fail-closed, even where a
    filesystem that cannot lock at all holds no publisher's claim, because such a filesystem cannot
    publish an exclusive create either."""
    claim = _claim_path(path)
    try:
        fd = os.open(claim, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        try:
            fd = os.open(claim, os.O_RDONLY)
        except OSError:
            return True
    try:
        try:
            return not _claim_try(fd, shared=True)
        except OSError:
            return True  # the claim could not be tested: a publisher may still hold it
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _split_record(text: Optional[str]) -> tuple[Optional[str], list[str]]:
    """(identity, extra lines) of a state record's text; (None, []) when the record is missing, or when
    it is being published right now (:class:`_LiveText`: a live prefix spells no flag and names no
    identity yet -- it settles nothing). The identity is the first line -- empty when the record names
    none -- and the lines after it are the record's flags: :data:`_REPAIR_OWED`,
    :data:`_REQUEST_UNDECIDED`, a consumed-request line, or a request's token."""
    if text is None or _record_live(text):
        return None, []
    identity, _, rest = text.partition("\n")
    return identity.strip(), [line.strip() for line in rest.split("\n") if line.strip()]


def _consumed_of(extras: list[str]) -> Optional[str]:
    """The token of the provisioning request a settlement record names as superseded, None when it names none."""
    for line in extras:
        if line.startswith(_CONSUMED_PREFIX):
            return line[len(_CONSUMED_PREFIX):]
    return None


def _record_complete(text: object) -> bool:
    """Whether *text* is a complete record: one that carries its blank terminator
    (:data:`_RECORD_END`). A record whose text lacks it is a publication still in progress -- an
    exclusive create's inode stands at its path holding a prefix of its text, an empty one included,
    until its write ends (:func:`_create_record`) -- so its publisher's bytes are not all there yet
    and a participant that would delete, invalidate or rebuild the record from its text leaves it
    standing. No complete record carries a blank line before its terminator, and every builder of one
    (:func:`_marker_text`, :func:`_settled_text`, :func:`_request_text` -- whose tokenless record is
    the identity line alone) writes its lines before that terminator, so a prefix of a record is never
    itself complete."""
    return isinstance(text, str) and text.endswith(_RECORD_END)


def _record_read(path: Path, text: Optional[str]) -> tuple[Optional[str], bool]:
    """The record at *path*, whose text a participant read as *text* (None when the path stood absent),
    as a participant that would replace, delete, invalidate or rebuild it from its text reads it:
    ``(text, in_progress)``.

    ``in_progress`` is True while the record is a publication still running: its text is incomplete
    (:func:`_record_complete`) and its publisher still holds the publication claim it takes before it
    creates the inode (:func:`_publication_live`). Such a record stands, and its prefix settles
    nothing (:class:`_LiveText`): it may still gain the line that names a provisioning request. An
    incomplete record whose claim is gone is *abandoned* -- its publisher died inside its write -- and
    reads as the empty record ``""``, which a participant may scope, replace, invalidate or remove as
    it would an empty record; a publisher that finished its write and dropped its claim between the
    two reads left a complete record, which is read once more and returned as it stands. A record
    whose contents cannot be determined is never the empty one: when that recovery read fails the
    read raises (:data:`_RECORD_UNREADABLE`), so the caller classifies the record as unreadable -- an
    unknown verdict, not an abandoned empty record a publisher may be taken to replicate. An absent
    record stays absent."""
    if text is None or _record_complete(text):
        return text, False
    if _publication_live(path):
        return text, True
    fresh = _state_text(path)  # the claim is gone: whatever its publisher left is final (or unknown)
    if fresh is None:
        return None, False
    return (fresh if _record_complete(fresh) else ""), False


def _consumed_lines(consumed: Optional[str]) -> list[str]:
    return [] if consumed is None else [f"{_CONSUMED_PREFIX}{consumed}"]


def _undecided_line(fingerprint: Optional[str]) -> str:
    """The record line for an undecided-precedence flag: the observed fingerprint of the request
    record the settlement could neither name nor remove, or the bare flag when the settlement could
    not observe even that (:func:`_request_fingerprint`)."""
    return f"{_REQUEST_UNDECIDED_PREFIX}{fingerprint}" if fingerprint else _REQUEST_UNDECIDED


def _settled_text(identity: str, *, owed: bool, consumed: Optional[str] = None,
                  undecided: Optional[str] = None) -> str:
    """A settled stamp's text: the identity, :data:`_REPAIR_OWED` when the repair-settled marker
    could not carry the deferral itself, :data:`_REQUEST_UNDECIDED` (bounded to the fingerprint of the
    request record it could not read) when the settlement could not establish a request's precedence
    over it, and the provisioning request this settlement supersedes -- terminated by the record's
    blank end (:data:`_RECORD_END`)."""
    lines = [identity]
    if owed and identity:
        lines.append(_REPAIR_OWED)
    if undecided is not None:
        lines.append(_undecided_line(undecided))
    return "\n".join(lines + _consumed_lines(consumed)) + _RECORD_END


def _marker_text(identity: str, consumed: Optional[str] = None, *, undecided: Optional[str] = None) -> str:
    """A repair-settled marker's text: this install's identity (empty when unreadable), the undecided-
    request flag (bounded to the fingerprint of the request record it could not read), and the
    provisioning request this settlement supersedes -- terminated by the record's blank end
    (:data:`_RECORD_END`)."""
    lines = [identity] + ([_undecided_line(undecided)] if undecided is not None else [])
    return "\n".join(lines + _consumed_lines(consumed)) + _RECORD_END


def _read_settled(text: Optional[str]) -> tuple[Optional[str], bool, Optional[str], Optional[str]]:
    """(identity, settled-but-owed, consumed request, undecided fingerprint) of a settled stamp's
    text; (None, False, None, None) when the stamp is missing. The stamp is settled-but-owed when it
    carries :data:`_REPAIR_OWED` (the marker could not carry the deferral). The undecided item is None
    when the stamp carries no :data:`_REQUEST_UNDECIDED` flag, ``""`` for a bare flag and otherwise
    the fingerprint the flag names -- whether that flag still stands is
    :func:`_undecided_standing`'s question, not this parser's."""
    identity, extras = _split_record(text)
    return identity, _REPAIR_OWED in extras, _consumed_of(extras), _undecided_of(extras)


def _undecided_of(extras: list[str]) -> Optional[str]:
    """The undecided-precedence fingerprint a settlement record's extra lines carry: None when the
    record carries no flag, ``""`` for a bare flag, otherwise what the flag names."""
    for line in extras:
        if line == _REQUEST_UNDECIDED:
            return ""
        if line.startswith(_REQUEST_UNDECIDED_PREFIX):
            return line[len(_REQUEST_UNDECIDED_PREFIX):]
    return None


def _request_fingerprint(path: Path) -> Optional[str]:
    """What a settlement can still observe of a request record it could not read: its inode,
    modification time and size. A mint replaces the record atomically, so a newer request has a
    different inode (and a fresh modification time), and a record that is gone has none at all. A
    change detector, not proof of a newer generation: any observed change -- an inode, a bump of the
    modification time or a new size -- resolves the undecided flag (:func:`_undecided_holds`). None
    when the path cannot even be stat-ed."""
    try:
        observed = os.stat(path)
    except OSError:
        return None
    return f"{observed.st_ino}:{observed.st_mtime_ns}:{observed.st_size}"


def _undecided_state(root: Path, fingerprint: str) -> Optional[bool]:
    """Whether an undecided-precedence flag recorded with *fingerprint* still stands: True while the
    request record the settlement could not read is still the record that is there, False when it is
    resolved. The record gone, or replaced by a newer request (an atomic mint: a new inode), resolves
    the flag -- the newer obligation stands over the settlement. A bare flag (``""``: the settlement
    could not observe the record at all) stands only while that request record still cannot be read;
    once its bytes are readable the record itself decides its precedence (an unnamed request stands
    over the settlement, a named one is stale), and a record gone resolves the flag too.

    None when the flag cannot be *verified* right now: the request record could not be stat-ed (or, for
    a bare flag, read) twice running. None is not evidence that the flag still stands: a reader that
    merely decides not to spawn may take an unverifiable flag conservatively as standing
    (:func:`_undecided_holds`), but a reader that would retire a request or clear its protection on the
    flag's authority must treat None as unknown (:func:`_settlement_decline`)."""
    path = _state(root, _PROVISION_REQUESTED)
    observed = None
    for attempt in (0, 1):
        try:
            observed = os.stat(path)
            break
        except FileNotFoundError:
            return False
        except OSError:  # cannot tell whether the record is still there: look once more
            if attempt:
                return None
    if not fingerprint:
        for attempt in (0, 1):
            try:
                _request_state(root)
            except FileNotFoundError:
                return False
            except OSError:  # still unreadable: its precedence over the settlement is still undecided
                if attempt:
                    return None  # cannot be verified now: not evidence that the flag still stands
                continue
            return False  # readable (or gone): the request record itself decides its precedence
    return fingerprint == f"{observed.st_ino}:{observed.st_mtime_ns}:{observed.st_size}"


def _undecided_holds(root: Path, fingerprint: str) -> bool:
    """Whether an undecided-precedence flag recorded with *fingerprint* still stands, as far as a reader
    that only decides *not* to spawn can tell: :func:`_undecided_state`, with an unverifiable flag
    (None) taken as standing (fail-closed: the deferral is kept while the record cannot be checked)."""
    return _undecided_state(root, fingerprint) is not False


def _standing_record(path: Path) -> Optional[tuple]:
    """What a settlement record path was when it was observed: the one record that stood there, as its
    device, inode and status-change time -- None when no record stood there (or the path could not be
    stat-ed). It is a change detector, not an identity proof: a record created after the observation
    is another inode (and even a recycled inode number normally carries a fresh status-change time),
    so a record a publisher created since is told apart from the one observed
    (:func:`_is_standing_record`) -- on a filesystem whose status-change clock is coarse, a recycled
    inode number whose new record carries the observed time is not told apart, and is then treated
    as the observed one."""
    try:
        observed = os.stat(path)
    except OSError:
        return None
    return (observed.st_dev, observed.st_ino, observed.st_ctime_ns)


def _is_standing_record(path: Path, observed: tuple) -> bool:
    """Whether the record at *path* is still the one *observed* (:func:`_standing_record`): the same
    device, inode and status-change time, as far as stat tells them apart (a coarse status-change
    clock can leave a recycled inode number with the observed time)."""
    try:
        now = os.stat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino, now.st_ctime_ns) == observed


def _read_settlements(root: Path) -> dict[str, object]:
    """Read this installation's settlement records once, so every question one decision asks sees the
    same text of each record: the record's text (None when it is missing), or the exception that kept
    its contents from being determined (:data:`_RECORD_UNREADABLE`). A record whose bytes cannot be
    read at this instant and can be read a moment later must not answer one question as unknown and
    the next as absent: the decision reads the record once (:func:`_record_unreadable`,
    :func:`_undecided_standing`, :func:`_request_superseded`, :func:`_settlement_record_exists`). One
    read is one *collect* of the pair; the generation the decision is taken at, not a further collect,
    is what a spawn then commits against (:func:`_generation`). Each record's text is the one a
    participant may read (:func:`_record_read`): a complete record reads as itself, an abandoned
    incomplete one -- its publisher gone -- as the empty record it left, and one whose publisher is
    writing it right now (:class:`_LiveText`) as the prefix it holds, marked *live*: a live prefix
    says a settlement record exists -- so every replacement, removal and invalidation spares it, and
    it defers the boot rather than decide anything -- and settles nothing: it may still gain the line
    naming the request it supersedes, the repair-owed line or an undecided flag."""
    records: dict[str, object] = {}
    for name in _SETTLEMENTS:
        path = _state(root, name)
        try:
            text, live = _record_read(path, _state_text(path))
        except _RECORD_UNREADABLE as exc:
            logger.debug("default plugins: could not read the %s record", name, exc_info=True)
            records[name] = exc
            continue
        records[name] = _LiveText(text) if live and text is not None else text
    return records


class _Snapshot(dict):
    """The settlement pair one boot decision read (:func:`_read_settlements`), with the generation of
    the provisioning-request record the decision judged it against (:func:`_request_generation`): the
    authority a spawn decided from it is committed against
    (:func:`_mint_request_and_unlink_settlement`). It is the plain pair it maps -- equality, item
    access and comparison are the dict's -- and the request generation rides as an attribute, so a
    commit reads both halves of the snapshot from one object."""

    def __init__(self, records: dict, request_generation: tuple):
        super().__init__(records)
        self.request_generation = request_generation


def _record_mark(contents: object) -> tuple:
    """A comparable mark of one settlement record as a collect read it (:func:`_read_settlements`): its
    text, or that it was missing, could not be read, or is being published right now (a live prefix is
    its own mark: a record that stopped being live between two collects is not the same reading)."""
    if contents is None:
        return ("missing",)
    if isinstance(contents, BaseException):
        return ("unreadable", type(contents).__name__)
    if _record_live(contents):
        return ("live", str(contents))
    return ("text", contents)


def _settlements_held(root: Path, records: dict) -> bool:
    """Whether the settlement records *records* are still the records at their paths: each is read once
    more, in the opposite order, and reads the same mark -- the same text, the same live prefix, the
    same missing record, the same unreadable one. It is a second collect of the pair, bracketing the
    first: a settlement that landed, or was removed, while the snapshot read the two records leaves a
    different mark, which a spawn-authorising snapshot must reject
    (:func:`step_install_default_plugins`). It is not the authority a spawn commits against -- a
    finite sequence of text comparisons cannot be a transaction, since a record can always land after
    the last read: the generation a decision is taken at is (:func:`_generation`), checked in the
    machine-lock section that mints the spawn's request."""
    for name in reversed(_SETTLEMENTS):
        path = _state(root, name)
        try:
            text, live = _record_read(path, _state_text(path))
            again: object = _LiveText(text) if live and text is not None else text
        except _RECORD_UNREADABLE as exc:
            again = exc
        if _record_mark(again) != _record_mark(records[name]):
            return False
    return True


def _record_unreadable(contents: object) -> bool:
    """Whether a settlement snapshot's entry leaves that record's contents unknown."""
    return isinstance(contents, BaseException)


def _record_revision_matches(record_identity: Optional[str], identity: Optional[str]) -> bool:
    """Whether a settlement record's identity could be *identity*'s: a record naming none is scoped to
    the first readable boot, a record naming *identity* is this revision's, and an unknown *identity*
    (None: this installation's identity cannot be read) matches every record of this installation --
    an unknown identity is no reason to lose a record. A known identity still rules out a record that
    names another revision."""
    if identity is None:
        return True
    return (record_identity or "") in ("", identity)


def _undecided_evidence(root: Path, identity: Optional[str], records: Optional[dict] = None, *,
                        live_unknown: bool = True) -> tuple[bool, bool]:
    """What this installation's settlement records say about a provisioning request's precedence over
    them: ``(flag, unknown)`` -- *flag* whether a record carrying :data:`_REQUEST_UNDECIDED` that could
    name *identity* (or names none, or whose *identity* is unknown) stands with the request record it
    could not read still the one that is there (:func:`_undecided_holds`), and *unknown* whether any
    record's answer cannot be determined: one whose contents cannot be read, or one being published
    right now (:class:`_LiveText`: its flags are not written yet). *live_unknown* False keeps a live
    publication out of *unknown* -- an in-flight publication is not yet evidence of a newer *settled*
    outcome (:func:`_newer_outcome_stands`), though it is still an unanswered precedence for
    :func:`_undecided_standing`."""
    if records is None:
        records = _read_settlements(root)
    unknown = False
    for name in _SETTLEMENTS:
        contents = records[name]
        if _record_unreadable(contents):  # contents cannot be determined: unanswered, not missing
            unknown = True
            continue
        if _record_live(contents):  # a publication still running: its flags are not written yet
            if live_unknown:
                unknown = True
            continue
        record_identity, extras = _split_record(contents if isinstance(contents, str) else None)
        flag = _undecided_of(extras)
        if flag is None or not _record_revision_matches(record_identity, identity):
            continue
        if _undecided_holds(root, flag):
            return True, unknown
    return False, unknown


def _undecided_standing(root: Path, identity: Optional[str], records: Optional[dict] = None) -> bool:
    """Whether this installation's settlement records leave a provisioning request's precedence over
    them undecided for this revision: a record carrying :data:`_REQUEST_UNDECIDED` could name this
    revision -- it names *identity*, names none (scoped to the first readable boot, as the marker is),
    or *identity* is unknown (None) -- and the request record it could not read is still the record
    that is there (:func:`_undecided_holds`). A record whose contents cannot be determined (unreadable
    or not UTF-8) leaves the question unanswered as well: a missing record carries no flag, an
    unreadable one may, so the answer is undecided while any settlement record exists whose contents
    cannot be read -- a boot over it answers settled-but-owed and spawns nothing until the record is
    readable or gone. A record a publisher is writing right now (:class:`_LiveText`) answers the same
    way: it defers the boot until its write ends. *records* is one decision's snapshot
    (:func:`_read_settlements`): a record unreadable for one question is unreadable for every question
    that decision asks, and each settlement record is read on its own, so one that cannot be read
    never hides the other's flag. The boot step, :func:`provisioning_owed` and the failure publication
    all ask this, so they answer the same state the same way."""
    flag, unknown = _undecided_evidence(root, identity, records)
    return flag or unknown


def _request_text(identity: str, token: str, *, refused: bool = False) -> str:
    """A provisioning request's text: this install's identity (empty when unreadable) and, when it names
    one, its token line, terminated by the record's blank end (:data:`_RECORD_END`). A record that names
    no token -- written without a token line, its token the empty one -- carries the identity line
    alone, so no prefix of a request text is itself a complete record. *refused* adds the line marking
    the token a refused speculative mint (:data:`_REQUEST_REFUSED`): the record still names its token,
    and is no outstanding obligation."""
    lines = [identity] + ([token] if token else [])
    if refused and token:
        lines.append(_REQUEST_REFUSED)
    return "\n".join(lines) + _RECORD_END


class _ProvisionRequest(NamedTuple):
    """What this installation's provisioning-request record says. ``state`` is ``"absent"`` (there is
    no record), ``"readable"`` (``identity`` and ``token`` as the record spells them -- or, for bytes
    that are not UTF-8, an empty identity and a token derived from those bytes) or ``"unreadable"``
    (the record exists but its bytes could not be read: its precedence cannot be established).
    ``complete`` is whether a readable record carries its blank terminator (:func:`_record_complete`):
    an incomplete one is a publication still in progress -- an exclusive create whose write has not
    ended (:func:`_create_record`) -- so the identity and token it spells are a prefix of the request,
    not the request's own: no settlement may name them or retire the inode that holds them. ``refused``
    is whether the record carries :data:`_REQUEST_REFUSED`: its token is a refused speculative mint,
    which is no outstanding obligation."""
    state: str
    identity: Optional[str] = None
    token: Optional[str] = None
    complete: bool = True
    refused: bool = False


def _normalised_newlines(text: str) -> str:
    """*text* with universal newlines -- ``\\r\\n`` and a lone ``\\r`` read as ``\\n``, as
    :func:`_state_text` reads a file in text mode. The parsers here decode raw bytes
    (:func:`_request_state`, :func:`_record_text_lenient`), so a record a Windows text-mode writer
    left ends ``\\r\\n\\r\\n``: normalised, it carries the same blank terminator
    (:data:`_RECORD_END`) every writer here writes."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _raw_request_token(raw: bytes) -> str:
    """The token of a request record whose bytes are not UTF-8: derived from the bytes themselves, so a
    settlement can name it -- the record is superseded by name -- and the boot step derives the same
    token from the same bytes, while a later record with other bytes hashes differently."""
    return f"{_RAW_TOKEN_PREFIX}{hashlib.sha256(raw).hexdigest()}"


def _request_state(root: Path) -> _ProvisionRequest:
    """Read this installation's provisioning-request record. A missing record is ``"absent"``; one
    whose bytes cannot be read raises ``OSError`` (the caller decides between failing closed and
    reporting the state); one whose bytes are not UTF-8 is ``"readable"`` with an empty identity -- it
    matches this revision like an empty marker, scoped to the first readable boot -- and a token
    derived from its raw bytes (:func:`_raw_request_token`). A record written without a token line has
    the empty token and is superseded only by a settlement that names the empty token. A record whose
    text is incomplete is ``"readable"`` with ``complete`` False: its identity and token are the prefix
    its publisher has written so far, which no settlement names or retires
    (:func:`_settle_revision_locked`, :func:`_retire_request`)."""
    path = _state(root, _PROVISION_REQUESTED)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _ProvisionRequest("absent")
    return _request_record_of(raw)


def _request_record_of(raw: bytes) -> _ProvisionRequest:
    """The provisioning-request record *raw* bytes spell (:func:`_request_state`), so a kept copy of a
    request the mint replaced (:func:`_preserve_request`) reads as the record it was. Bytes that are
    not UTF-8 are ``"readable"`` with an empty identity and a token derived from those bytes
    (:func:`_raw_request_token`); the refused mark (:data:`_REQUEST_REFUSED`) is an extra line beside
    the token, so the token is the record's first line that is not that mark."""
    try:
        text: Optional[str] = _normalised_newlines(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        text = None
    if text is None:
        logger.debug("default plugins: provisioning request is not UTF-8")
        lenient = _normalised_newlines(raw.decode("utf-8-sig", errors="replace"))
        _identity, extras = _split_record(lenient)
        return _ProvisionRequest("readable", "", _raw_request_token(raw), _record_complete(lenient),
                                 _REQUEST_REFUSED in extras)
    identity, extras = _split_record(text)
    token = next((line for line in extras if line != _REQUEST_REFUSED), "")
    return _ProvisionRequest("readable", identity, token, _record_complete(text),
                             _REQUEST_REFUSED in extras)


def _request_provisioning(root: Path, wait: float = _STATE_LOCK_WAIT) -> Optional[str]:
    """Record this installation's provisioning request and return the token it minted: a foreground
    pass owns provisioning from here on, whichever way the pass comes out. None when another
    installer held the machine lock past *wait* and a request of this installation already stood: the
    pass then mints nothing and leaves that standing request to the holder.

    The boot step reads an outstanding request as the end of this installation's repair deferral and
    as an obligation over any older settlement: the obligation stands even when a repair-settled
    marker or a settled stamp still exists -- even one that cannot be unlinked (an immutable record, a
    transient permission failure) -- because only a settlement that names this token answers it
    (:data:`_CONSUMED_PREFIX`). The identity line is this revision's identity -- empty when it is
    unreadable, scoped to the first readable boot, as the repair-settled marker is. Written atomically
    before the pass touches the settlement, in the machine-lock section a settlement compares and
    retires a request in: a settlement's read-then-retire never sees a request minted after it read, so
    it only ever removes the record it compared. A lock another installer holds past *wait* does not
    stop the mint over an **absent** request record (it is created there without taking the lock,
    :func:`_mint_request_if_absent`), so a pass that yields the lock to a settlement which retired the
    request still leaves its own obligation outstanding; over an existing record it mints nothing, so
    the request the holder may be retiring is never replaced under it."""
    with _settle_lock(wait) as locked:
        if locked:
            with _pass_wait(wait):  # a publication's own exceptional waits draw on this pass's budget
                token = _mint_request(root)
            _drop_prior(_state(root, _PROVISION_REQUESTED))
            return token
        logger.debug("default plugins: machine lock busy; recording the provisioning request only if none stands")
        return _mint_request_if_absent(root, wait=wait)


#: Suffix of the copy a mint keeps of the request record it replaces (:func:`_preserve_request`): the
#: record a refused conditional mint restores, so refusing a mint never destroys the obligation the
#: mint replaced. The copy belongs to the mint that wrote it: every preserving mint rewrites it
#: completely and atomically before it displaces anything, and the record a refusal restores is the one
#: the mint holds itself (:class:`_KeptRequest`), never one re-read from this file a later reader could
#: confuse with another mint's.
_REQUEST_PRIOR_SUFFIX = ".prior"


def _prior_path(path: Path) -> Path:
    """Where a mint keeps the request record it replaces (:data:`_REQUEST_PRIOR_SUFFIX`), beside it: a
    mirror of the record the last preserving mint displaced. The copy a refusal restores is the one the
    mint holds (:class:`_KeptRequest`); this file is that record's durable copy, rewritten whole for
    every mint (:func:`_preserve_request`) and let go when its mint stands or when a refusal has
    restored the record from the bytes it held (:func:`_drop_prior`). A mirror whose write or removal
    fails, or which a mint that found nothing displaced leaves behind, is an orphan: no reader decides
    anything by it -- a restore reads the bytes held, never this file."""
    return path.with_name(path.name + _REQUEST_PRIOR_SUFFIX)


def _record_ident(path: Path) -> Optional[tuple]:
    """The device and inode the record at *path* is, right now: what a mint that wrote a record keeps to
    recognize its own record later without reading it (a read may fail; an inode it wrote is its own).
    None when the path cannot be stat-ed."""
    try:
        observed = os.stat(path)
    except OSError:
        return None
    return (observed.st_dev, observed.st_ino)


def _names_ident(path: Path, ident: tuple) -> bool:
    """Whether the record at *path* is the record *ident* (:func:`_record_ident`) names. False when the
    path cannot be stat-ed."""
    try:
        observed = os.stat(path)
    except OSError:
        return False
    return (observed.st_dev, observed.st_ino) == ident


class _KeptRequest(NamedTuple):
    """The request record a mint found at its path when it looked: what stands there, as the record it
    was. ``state`` is the parsed record (None when nothing stood there -- the mint then creates its own
    record and replaces nothing; ``unread`` tells a record that stands but could not be read), ``raw``
    its bytes exactly as they were read (the bytes a refusal restores), and ``displaceable`` whether
    this mint may replace it: False when another publisher is writing it right now (an incomplete
    record whose publication claim is held)."""
    state: Optional[_ProvisionRequest]
    raw: bytes = b""
    displaceable: bool = True
    unread: bool = False


class _Created(NamedTuple):
    """A create's answer (:func:`_create_request_if_absent`): the record it published stands at the
    path, and ``ident`` is that record's device and inode as the create itself saw it -- taken from the
    file or descriptor the create wrote, never from a second stat of the path (a stat that fails while
    the record stands is no reason to disown a record this pass published)."""
    ident: Optional[tuple]


class _MintedToken(str):
    """The token a mint published: a string -- it compares, formats and hashes as the token every
    record names -- carrying what the mint knows of the record it wrote: ``kept`` (what it found at the
    path, :class:`_KeptRequest`) and ``ident`` (its device and inode, :func:`_record_ident`), so a
    conditional commit verifies, restores, marks or withdraws the record by the identity of what it
    wrote rather than by reading the path again."""

    def __new__(cls, token: str, kept: Optional[_KeptRequest] = None,
                ident: Optional[tuple] = None):
        self = super().__new__(cls, token)
        self.kept = kept
        self.ident = ident
        return self


def _preserve_request(path: Path) -> _KeptRequest:
    """What stands at *path* right now, kept so a mint that replaces it can be undone: the record the
    mint displaces, read once and held in memory -- its bytes are the copy a refusal restores
    (:func:`_restore_request`), never re-read from a file a later reader could confuse -- and copied
    beside the path (:func:`_prior_path`) as its durable mirror, written completely and atomically.

    Three answers, told apart:
    * nothing stands there (no record): ``state`` None -- the mint creates its own record and replaces
      nothing, so a lockless publisher's request created in the window is never displaced;
    * a record stands and is preserved: ``state`` it, ``raw`` its bytes. A record that another
      publisher is writing right now (incomplete, its publication claim held: :func:`_publication_live`)
      is ``displaceable`` False -- a mint that may not displace a record does not mint at all rather
      than replace what a refusal could not restore. An incomplete record whose claim has gone free is
      read again before it is kept: a writer that finished between the read and the claim test
      completed its record, and a completed record is never kept as its prefix. A record that stands
      but cannot be read is preserved as *unread* (``unread`` True, no bytes): the mint replaces it,
      and a refusal keeps the mint standing rather than withdraw it, so the obligation the unreadable
      record was is never destroyed;
    * a read that fails: it is tried once more before the record is given up, and what stands is then
      established by the path itself (:func:`_path_stands`: an absent path holds nothing, so the mint
      creates its own record; a path that stands and is being published right now is not displaced; a
      record that is there and cannot be read is kept *unread*);
    * an incomplete record whose claim stays free through three reads is abandoned: it is kept as it
      stands (its prefix is the record) and the mint replaces it like any other record it read.

    A path that reads absent clears a leftover mirror: no record stands there for a mint to displace,
    so the copy belongs to no mint. Never raises."""
    backup = _prior_path(path)
    raw: Optional[bytes] = None
    record: Optional[_ProvisionRequest] = None
    absent = False
    for attempt in (0, 1, 2):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            absent = True
            break
        except OSError:
            raw = None
            if not attempt:
                continue  # a read that failed once is looked at again before the record is given up
            break
        record = _request_record_of(raw)
        if record.state != "readable" or record.complete:
            break  # a complete record, or bytes that are no prefix of any: kept as it stands
        if _publication_live(path):
            return _KeptRequest(record, raw, False)  # a publisher is writing it right now: not displaced
        if attempt == 2:
            break  # three reads of the same incomplete record with its claim free: an abandoned one
        # the claim has gone free: read again -- the writer may have finished the record since the read
    if absent:
        try:
            backup.unlink(missing_ok=True)  # no record stands: a leftover mirror belongs to no mint
        except OSError:
            logger.debug("default plugins: could not clear the kept request record %s", backup, exc_info=True)
        return _KeptRequest(None)
    if raw is None:
        if not _path_stands(path):
            return _KeptRequest(None)  # no record stands there either: the mint creates its own
        logger.debug("default plugins: could not read the request record %s to keep it", path, exc_info=True)
        if _publication_live(path):
            return _KeptRequest(_ProvisionRequest("unreadable"), unread=True, displaceable=False)
        return _KeptRequest(_ProvisionRequest("unreadable"), unread=True)  # stands, bytes unknown
    record = _request_record_of(raw)
    if record.state == "readable" and not record.complete and _publication_live(path):
        return _KeptRequest(record, raw, False)  # a publisher took it while it was read: not displaced
    kept = _KeptRequest(record, raw)
    try:  # the mirror: complete, atomic, rewritten whole by every preserving mint
        _write_atomic_bytes(backup, raw)
    except OSError:
        logger.debug("default plugins: could not keep the request record %s aside", path, exc_info=True)
    return kept


def _path_stands(path: Path) -> bool:
    """Whether the path may name an entry: False when it is absent (``FileNotFoundError``), True when
    it is there or cannot be stat-ed at all (an entry that cannot be stat-ed still names one -- a
    self-referential symlink, an unreadable directory -- and is not no record at all)."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _kept_request_now(path: Path) -> _KeptRequest:
    """What stands at *path* right now, as :func:`_preserve_request` answers it -- for a mint whose
    preservation was replaced by a wrapper that answers nothing: the path itself decides what stands. A
    record that cannot be read is taken as unread (the mint replaces it, and a refusal keeps the mint
    standing: :func:`_refuse_minted_request`), nothing there as absent, a record a publisher is writing
    right now as not displaceable. Never raises."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _KeptRequest(None)
    except OSError:
        if not _path_stands(path):
            return _KeptRequest(None)
        if _publication_live(path):
            return _KeptRequest(_ProvisionRequest("unreadable"), unread=True, displaceable=False)
        return _KeptRequest(_ProvisionRequest("unreadable"), unread=True)
    record = _request_record_of(raw)
    if record.state == "readable" and not record.complete and _publication_live(path):
        return _KeptRequest(record, raw, False)
    return _KeptRequest(record, raw)


def _kept_from_mirror(path: Path) -> _KeptRequest:
    """The record a mint kept beside *path* (:func:`_prior_path`), read back: its bytes -- the copy a
    refusal restores -- and the record they spell, for a mint whose own preservation was replaced by a
    wrapper that answered nothing (:func:`_commit_conditional_spawn`). A mirror that cannot be read
    kept no record this can restore: the mint then stands as an obligation it displaced nothing for.
    Never raises."""
    try:
        raw = _prior_path(path).read_bytes()
    except OSError:
        return _KeptRequest(None)
    return _KeptRequest(_request_record_of(raw), raw)


def _prior_standing(path: Path) -> Optional[_ProvisionRequest]:
    """The request record the mirror beside *path* (:func:`_prior_path`) holds, or None when it holds
    none. The copy a refusal restores is the one the mint holds (:class:`_KeptRequest`); the mirror is
    its durable copy beside the record it displaced."""
    return _kept_from_mirror(path).state


def _drop_prior(path: Path) -> None:
    """Let go of the request record a mint kept beside *path*: its mint stands."""
    try:
        _prior_path(path).unlink(missing_ok=True)
    except OSError:
        logger.debug("default plugins: could not drop the kept request record of %s", path, exc_info=True)


def _restore_request(path: Path, raw: bytes) -> bool:
    """Put the request record a mint displaced back at *path*, from the bytes the mint kept: the record
    the mint replaced stands again, unchanged, written whole or not at all (:func:`_write_atomic_bytes`)
    and marked as a transition. False when the write failed: the caller leaves the mint standing rather
    than lose the record it displaced. Never raises."""
    try:
        _write_atomic_bytes(path, raw)
    except OSError:
        logger.debug("default plugins: could not restore the request record %s", path, exc_info=True)
        return False
    _bump_generation(path)
    return True


def _mark_request_refused(root: Path, token: str, *, ident: Optional[tuple] = None,
                          text: Optional[str] = None) -> None:
    """Mark the request record naming *token* as a refused speculative mint (:data:`_REQUEST_REFUSED`):
    the mint's commit was refused and its record could not be withdrawn, so no later boot may read it
    as an outstanding obligation over the settlement that refused it.

    *ident* -- the device and inode of the record the mint wrote (:func:`_record_ident`) -- establishes
    that the record at the path is still that mint's own without reading it, and *text* is the record
    the mint wrote: a record that cannot be read a second time is still marked, while a record another
    publisher replaced stands unmarked. Without *ident* the record is read and compared by token (or,
    with *text*, compared by its own text: a read that fails over a record whose bytes are the mint's
    own text is still the mint's to mark). Never raises."""
    path = _state(root, _PROVISION_REQUESTED)
    if ident is not None:
        if not _names_ident(path, ident):
            return  # not the record this mint published: not this mint's to mark
        if text is None:
            try:
                current = _request_state(root)
            except OSError:
                return
            text = _request_text(current.identity or "", token, refused=True)
    else:
        try:
            current = _request_state(root)
        except OSError:
            if text is None:
                logger.debug("default plugins: could not read the request record to refuse %s", token,
                             exc_info=True)
                return
            if not _same_record_scoped(path, text):  # the bytes at the path are still the mint's own
                return  # cannot confirm it: a record that may be another pass's stands unmarked
            text = _request_text(_identity_text(), token, refused=True)
            _write_refused(root, path, text, token)
            return
        if current.state != "readable" or not current.complete or (current.token or "") != token:
            return  # not the record this mint published: not this mint's to mark
        text = _request_text(current.identity or "", token, refused=True)
    _write_refused(root, path, text, token)


def _write_refused(root: Path, path: Path, text: str, token: str) -> None:
    """Write the refused mark *text* at *path* (:func:`_mark_request_refused`). Never raises."""
    try:
        _write_atomic(path, text)
    except OSError:
        logger.debug("default plugins: could not mark the refused request %s", token, exc_info=True)
        return
    _bump_generation(path)


def _remove_request_token(root: Path, token: str, *, ident: Optional[tuple] = None) -> bool:
    """Withdraw the request record naming *token* -- and only that record: a record another pass
    published at the path meanwhile stands. *ident* (:func:`_mark_request_refused`) establishes that the
    record at the path is the mint's own without reading it. True when the mint's record is gone
    (withdrawn, or no record of the mint's stands there). Never raises: a path that cannot be stat-ed
    is no proof that the mint's record is gone, and a record that cannot be unlinked leaves the caller
    to mark it refused instead."""
    path = _state(root, _PROVISION_REQUESTED)
    if ident is not None:
        if not _names_ident(path, ident):
            try:
                return not path.exists()  # gone: nothing of this mint's to withdraw; another record stands
            except OSError:
                return False  # cannot tell: leaves the record to be marked refused
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        _bump_generation(path)
        return True
    try:
        current = _request_state(root)
    except OSError:
        return False
    if current.state != "readable" or not current.complete or (current.token or "") != token:
        return False
    return _unlink_request(root)


def _refuse_minted_request(root: Path, path: Path, token: Optional[str],
                           kept: Optional[_KeptRequest] = None, *,
                           ident: Optional[tuple] = None, text: Optional[str] = None) -> bool:
    """Undo a conditional mint whose commit refused, without destroying the obligation it replaced.
    True when the mint was undone by restoring the record it displaced.

    *kept* is what the mint found at its path (:func:`_preserve_request`), and a mint that displaced a
    record restores that record from the bytes it kept (:func:`_restore_request`): the obligation the
    mint replaced stands again, unchanged, its token with it, and the kept copy is let go. A restore that
    cannot be written leaves the mint standing with its kept copy beside the path rather than losing the
    record it displaced -- the minted token is an outstanding obligation either way. A mint that replaced
    nothing (the path stood absent) is marked refused (:data:`_REQUEST_REFUSED`) and withdrawn, by the
    inode the mint wrote (*ident*: neither step re-reads a record that may not be readable), so a refused
    token left behind is never an outstanding obligation over the settlement that refused it; a mark that
    cannot be written and a withdrawal that cannot be unlinked leave the mint standing as an ordinary
    obligation (it was published: the boot decided provisioning was owed). Never raises."""
    if token is None:
        _drop_prior(path)
        return False  # nothing was minted: whatever stands is the record that stood, or another publisher's
    if kept is not None and kept.state is not None:
        if kept.unread:
            return False  # bytes could not be kept: the mint stands, no restore to write
        if _restore_request(path, kept.raw):
            _drop_prior(path)
            return True
        return False  # the restore failed: the mint stands, its kept copy kept
    if _remove_request_token(root, token, ident=ident):
        _drop_prior(path)
        return False
    _mark_request_refused(root, token, ident=ident, text=text)
    _drop_prior(path)
    return False


def _mint_request(root: Path, *, token: Optional[str] = None) -> Optional[str]:
    """Write this installation's provisioning request and return the token it mints -- or None when it
    published nothing. The caller holds the machine lock (:func:`_request_provisioning` takes it), so
    this is the only kind of write that can replace an existing request record, and it replaces exactly
    the record it preserved (:func:`_preserve_request`):

    * a record stands at the path: it is kept, and the mint replaces it atomically, marked with a
      generation token equal to the request's token, so a conditional commit
      (:func:`_commit_conditional_spawn`) recognizes its own mark and sees a later mark that superseded
      it. A record another publisher is writing right now (incomplete, its publication claim held) is not
      displaced: the mint returns None rather than replace a publication still in progress, and a
      record that stands but cannot be read is replaced, its obligation kept by the mint (unreadable
      record, :func:`_refuse_minted_request`);
    * nothing stands there: the mint *creates* its record and replaces nothing
      (:func:`_create_request_if_absent`) -- by a hard link of the complete record, or an exclusive
      create where the filesystem cannot link -- so a lockless publisher that created a request in the
      window is never replaced under it: the mint loses the path and returns None, and the obligation
      that stands is the one that publisher created.

    The record the token names is the one this mint wrote (:class:`_MintedToken` carries its inode); the
    caller lets the kept copy go when its mint stands (:func:`_drop_prior`) or restores it when its mint
    is refused (:func:`_refuse_minted_request`), so a refused mint never destroys the obligation it
    replaced."""
    identity = _identity_text()
    token = token or os.urandom(8).hex()
    path = _state(root, _PROVISION_REQUESTED)
    text = _request_text(identity, token)
    kept = _preserve_request(path)
    if not isinstance(kept, _KeptRequest):  # a wrapper around the preservation that answered nothing
        kept = _kept_request_now(path)
    if not kept.displaceable:
        return None
    if kept.state is not None:
        _write_atomic(path, text)  # displaces exactly the record the mint preserved
        ident = _record_ident(path)
    else:
        created = _create_request_if_absent(root, path, text)
        if not created:
            return None  # a record was created there meanwhile, or nothing could create: nothing minted
        ident = created.ident  # the inode this mint created, taken without stat-ing the path again
    _bump_generation(path, token)
    return _MintedToken(token, kept, ident)


def _withdraw_created_request(root: Path, path: Path, fd: int, *, locked: Optional[bool] = None,
                              wait: Optional[float] = None) -> None:
    """Withdraw the request record this pass created exclusively (:func:`_mint_request_if_absent`),
    and only while *path* still names that same inode. The created inode is held open by *fd*, so it
    cannot be reused; a newer pass's atomic replace puts a different inode at the path. The compare
    and the unlink run in the machine-lock section every replace of the record takes, waiting *wait*
    for it (the pass's own remaining wait: an exceptional withdrawal is part of the pass; the lock
    helper floors it at one second) -- or, with *locked*, in the section its caller already holds
    (:func:`_create_request_if_absent` under the mint's lock: the lock is not reacquired, which the
    lock file would refuse the same thread); a newer record cannot land between the two; when the lock
    is held elsewhere the record is left standing rather than risk withdrawing another pass's. Never
    raises."""
    try:
        ours = os.fstat(fd)
    except OSError:
        return
    if locked is None:
        locked = _machine_lock_held()  # the caller's own section: reacquiring it would refuse this thread
    if wait is None:
        wait = _wait_budget()

    def compare_and_unlink() -> None:
        try:
            current = os.stat(path)
        except OSError:
            return
        if (current.st_dev, current.st_ino) != (ours.st_dev, ours.st_ino):
            return  # a newer pass replaced the path with its own record
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("default plugins: could not withdraw the created provisioning request", exc_info=True)
            return
        _bump_generation(path)

    if locked:
        compare_and_unlink()
        return
    with _settle_lock(wait) as taken:
        if not taken:  # cannot serialise the compare with a newer pass's replace: leave it standing
            logger.debug("default plugins: machine lock busy; leaving the created request record standing")
            return
        compare_and_unlink()


def _create_request_if_absent(root: Path, path: Path, text: str, *, locked: Optional[bool] = None,
                              wait: Optional[float] = None) -> Optional[_Created]:
    """Create the provisioning request *text* at *path* only where no record stands, never replacing
    one: the complete text is written to a temporary file that is hard-linked into place (``os.link``
    fails with ``FileExistsError`` rather than replacing a record), and the link is verified to name
    the inode written (:func:`_same_inode`, or the record it spells when the path cannot be stat-ed:
    :func:`_same_record_scoped` -- a replacement that took the path away meanwhile published nothing).
    Where the filesystem cannot hard-link it is published with an exclusive create
    (``os.open(O_CREAT | O_EXCL)``) under the record's publication claim (:func:`_take_claim`), taken
    before the inode is created and held until its write ends, so a reader tells the record's unfinished
    inode from an abandoned one (:func:`_record_read`); a claim another publisher holds (it is creating
    this request now) declines. A record a settlement is comparing and about to retire is therefore
    never replaced under it. An exclusive create whose write fails withdraws the record it created only
    while the path still names the created inode (:func:`_withdraw_created_request`, waiting *wait* for
    the lock, which the lock helper floors at one second, in the section the caller already holds with
    *locked*), never another pass's: when the withdrawal cannot be serialised under the machine lock it
    leaves its own (possibly torn) record standing and still answers None. That record is abandoned once
    the claim is released, so the next reader may recover it (:func:`_record_read`); while its write
    runs, the record stands unread for any settlement: its prefix is no token
    (:func:`_settle_revision_locked`), so the request stands outstanding -- scoped to the revision it
    names, or to every revision when it names none (:func:`_provisioning_requested`) -- and the boot
    step reads it as owed.

    The answer is the identity of the inode that stands at the path as this publication's record
    (:class:`_Created`): its device and inode taken from the file this create wrote -- never from a
    second stat of the path, which may fail while the record stands -- or None when nothing was
    published: a record already stands, the claim is another publisher's, nothing can create, or the
    write's withdrawal left the record it created standing. Never raises: a directory, temporary or
    descriptor that cannot be written or closed publishes nothing."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("default plugins: could not create the directory of %s", path, exc_info=True)
        return None
    if wait is None:
        wait = _wait_budget()  # the pass's own wait: its publication's claim and withdrawal draw on it
    if locked is None:
        locked = _machine_lock_held()  # the mint's own lock section: a withdrawal stands in it
    tmp = _temporary_for(path)  # one temporary file per publication: never another's
    try:
        try:
            tmp.write_bytes(text.encode("utf-8"))  # bytes: the record's newlines, whatever the platform
            _bump_generation(path)  # announced before the record stands: a decision taken at the older generation re-decides
            ident = _record_ident(tmp)  # the inode this create links: taken before it is linked
            os.link(tmp, path)  # atomic create: never replaces a record already there
            _bump_generation(path)
            # The record this create linked must be the one that stands: a replacement that took the
            # path away meanwhile published nothing (:func:`_create_record`'s own check).
            stood = _same_inode(tmp, path) or _same_record_scoped(path, text)
            return _Created(ident) if stood else None
        except FileExistsError:
            return None
        except OSError:  # no hard links here: publish with an exclusive create instead
            logger.debug("default plugins: could not link the provisioning request into place", exc_info=True)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    claim = _take_claim(path, wait)  # the record this publisher creates stands claimed until the write ends
    if claim is None:
        return None  # another publisher is creating this request now, or nothing can claim: create nothing
    try:
        try:
            _bump_generation(path)  # announced before the inode stands: an in-flight mint moves the generation
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return None
        except OSError:  # no exclusive create here either: decline rather than replace a standing record
            logger.debug("default plugins: could not exclusively create the provisioning request", exc_info=True)
            return None
        stood = False
        try:
            try:
                ours = os.fstat(fd)  # this create's own inode, taken from the descriptor it holds open
                ident = (ours.st_dev, ours.st_ino)
            except OSError:
                ident = None
            payload = text.encode("utf-8")
            try:
                written = 0
                while written < len(payload):
                    written += os.write(fd, payload[written:])
            except OSError:
                logger.debug("default plugins: could not write the provisioning request", exc_info=True)
                _release_claim(claim)  # the write has ended: release before the withdrawal waits for the lock
                claim = None
                # our inode only, never another pass's record; in the caller's own lock section if it holds it
                _withdraw_created_request(root, path, fd, locked=locked, wait=wait)
                return None
            # The record this create wrote must be the one that stands: a mint that replaced the path
            # (a lock holder's atomic replace) or a withdrawal took the inode away meanwhile, and the
            # token it would report names no record at the path (:func:`_create_record`'s own check).
            stood = _names_inode(path, fd) or _same_record_scoped(path, text)
        finally:
            try:
                os.close(fd)
            except OSError:
                logger.debug("default plugins: could not close the created provisioning request", exc_info=True)
        if not stood:
            return None  # a record that replaced the path meanwhile wins: this token never stands
        _bump_generation(path)
        return _Created(ident)
    finally:
        if claim is not None:
            _release_claim(claim)


def _mint_request_if_absent(root: Path, *, wait: float = _STATE_LOCK_WAIT) -> Optional[str]:
    """Mint this installation's provisioning request only where no request record stands, without the
    machine lock (another installer holds it), and return the token it minted -- or None when a record
    already stands (the holder's to retire) or when no non-replacing publication is available
    (:func:`_create_request_if_absent`). The token it returns is one whose record stands at the path: a
    publication that lost the path (a record created there meanwhile, or one a lock holder's replace put
    there) publishes nothing and reports None, never a token that names no record."""
    path = _state(root, _PROVISION_REQUESTED)
    token = os.urandom(8).hex()
    if not _create_request_if_absent(root, path, _request_text(_identity_text(), token), wait=wait):
        return None
    return token


def _unlink_request(root: Path, *, ident: Optional[tuple] = None) -> bool:
    """Remove this installation's provisioning-request record; True when none remains. A record a
    publisher is writing right now (:func:`_publication_live`: an unfinished exclusive create whose
    claim is held) stands: its inode is being written, and a removal that compared no inode would
    unlink the request that publisher is publishing -- so it is left standing and False is answered.
    With *ident* (the device and inode of the record the caller observed there: :func:`_record_ident`)
    only that record is removed: a record that replaced it since stands and False is answered, so an
    unlink never takes a record the caller did not observe. Never raises: a record that cannot be
    unlinked is either superseded by the token a settlement records name or leaves that settlement
    undecided (:data:`_REQUEST_UNDECIDED`), which the caller decides."""
    path = _state(root, _PROVISION_REQUESTED)
    if _publication_live(path):
        logger.debug("default plugins: the provisioning request is being published; leaving it standing")
        return False
    if ident is not None and not _names_ident(path, ident):
        return False  # not the record observed: a record that replaced it stands, or it is gone
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("default plugins: could not clear the provisioning request", exc_info=True)
        return False
    _bump_generation(path)
    return True


def _retire_request(root: Path, request: str) -> bool:
    """Retire this installation's provisioning request while it is still the request *request* minted,
    and report whether the record standing there was that request's: True when a complete record naming
    *request*'s token stood (its retirement is this pass's to claim and its backoff to clear, whether or
    not the unlink itself succeeded) or when the record is already gone and its absence confirms this
    pass (:func:`_request_is_current`), False when a newer pass's request stands in its place, a refused
    mint (:data:`_REQUEST_REFUSED`) stands there inert -- a refused record is no pass's obligation -- or
    the record cannot be read at all. Runs in a machine-lock section, and the only other write of a
    request record either takes that lock (:func:`_mint_request`) or creates a record only where none
    stands (:func:`_create_request_if_absent`, an atomic link or exclusive create), so no newer request
    can land between the read and the unlink and a retirement never removes another generation's record.
    Only a complete record retires: an incomplete one is a publication still in progress, its prefix no
    token a settlement could have named, and the inode it names is the one its publisher is writing --
    unlinking it would lose the request that pass mints (:func:`_settle_revision_locked`). Never
    raises."""
    try:
        current = _request_state(root)
    except OSError:  # unreadable: ownership cannot be verified, so the record is left standing
        logger.debug("default plugins: could not verify the provisioning request", exc_info=True)
        return False
    if current.state == "absent":
        return _request_is_current(root, request)
    if not current.complete or current.refused:
        return False
    if (current.token or "") != request:
        return False
    _unlink_request(root)
    return True


def _request_is_current(root: Path, request: str) -> bool:
    """Whether the provisioning-request record confirms this pass's ownership: it is a complete record
    naming *request*'s token (a retirement whose unlink failed leaves it standing for the settlement
    that names it) or is already gone while no settlement record positively names another token (a
    record naming another generation's request -- a repair that consumed that request -- says the
    record that is gone was not this pass's to answer). Reported apart from whether the physical
    unlink succeeded; an incomplete record is a publication in progress, which confirms no pass's
    ownership, a refused mint (:data:`_REQUEST_REFUSED`) is an inert record no pass's request stands
    in, and a settlement record whose contents cannot be read -- or that is being published right now
    (:class:`_LiveText`: its prefix names no token yet) -- leaves the absence unanswered."""
    try:
        current = _request_state(root)
    except OSError:
        logger.debug("default plugins: could not verify the provisioning request", exc_info=True)
        return False
    if current.state == "absent":
        try:
            records = _read_settlements(root)
        except OSError:
            return False
        for name in _SETTLEMENTS:
            contents = records[name]
            if _record_unreadable(contents) or _record_live(contents):
                return False  # cannot tell what the records name: absence confirms nothing
            _identity, extras = _split_record(contents if isinstance(contents, str) else None)
            consumed = _consumed_of(extras)
            if consumed is not None and consumed != request:
                return False  # a record names another generation's request: this pass is not the one in force
        return True
    if not current.complete or current.refused:
        return False
    return (current.token or "") == request


def _request_superseded(root: Path, token: str, records: Optional[dict] = None) -> bool:
    """Whether a settlement record of this installation names *token* as the provisioning request it
    superseded -- the record of a settlement newer than that request. Each record of the *records*
    snapshot (:func:`_read_settlements`) is read on its own: one whose contents cannot be read
    (unreadable or not UTF-8) is skipped rather than hiding the other -- whether it names *token* is
    unknown, which is not a settlement naming it -- and so is one being published right now
    (:class:`_LiveText`): its prefix says a record exists and names nothing yet. :func:`_undecided_standing`
    answers those unknowns for the same snapshot, and every reader that authorises a spawn or a
    destructive publication asks it first, so an unavailable read never becomes evidence of
    non-supersession."""
    if records is None:
        records = _read_settlements(root)
    for name in _SETTLEMENTS:
        contents = records[name]
        if _record_unreadable(contents):
            continue
        if _record_live(contents):
            continue  # a publication still running: the line naming the request it supersedes is not
            # written yet, so its prefix names no token
        _identity_text, extras = _split_record(contents if isinstance(contents, str) else None)
        if _consumed_of(extras) == token:
            return True
    return False


def _mint_answered(root: Path, token: str) -> Optional[bool]:
    """Whether a settlement record answers the minted *token*: True when one names it as superseded
    (:data:`_CONSUMED_PREFIX`); False when every settlement record could be read and none names it; None
    when that cannot be established -- a record is unreadable or a publication is in flight in it, or a
    read failed again on a second look (:func:`_request_superseded` skips exactly those records, so an
    unknown is never read as "unanswered")."""
    for attempt in (0, 1):
        unknown = False
        records = _read_settlements(root)
        for name in _SETTLEMENTS:
            contents = records[name]
            if _record_unreadable(contents) or _record_live(contents):
                unknown = True
                continue
            _identity_text, extras = _split_record(contents if isinstance(contents, str) else None)
            if _consumed_of(extras) == token:
                return True
        if not unknown:
            return False
        if attempt:
            return None
    return None


def _settlement_record_exists(root: Path, records: Optional[dict] = None) -> bool:
    """Whether either settlement record of this installation is present; a record whose contents
    cannot be read (unreadable or not UTF-8) counts: it is a settlement's record all the same."""
    if records is None:
        records = _read_settlements(root)
    for name in _SETTLEMENTS:
        if records[name] is not None:
            return True
    return False


def _request_outstanding(root: Path, records: Optional[dict] = None) -> bool:
    """Whether this installation has a provisioning request no settlement record of it names as
    superseded: a record that is readable and unnamed, a record still being published (incomplete: its
    prefix names no token yet, so no settlement has named it), or a record that is there but cannot be
    read (a request whose bytes cannot be read still stands). False when no request record is there --
    retired, even where its bytes can no longer be read -- or the only one is a stale leftover a
    settlement already named."""
    try:
        request = _request_state(root)
        if request.state == "absent":
            return False
        if not request.complete:
            return True  # still being published: nothing names its token yet
        if request.refused:
            return False  # a refused speculative mint: never an outstanding obligation
        return not _request_superseded(root, request.token or "", records)
    except OSError:  # unreadable: whether it stands is whether the record is there
        try:
            os.stat(_state(root, _PROVISION_REQUESTED))
        except FileNotFoundError:
            return False  # the record is gone: nothing stands outstanding
        except OSError:  # cannot tell whether the record is there: it may stand
            return True
        return True


def _read_request(root: Path) -> _ProvisionRequest | OSError:
    """The provisioning-request record as one decision's evidence holds it: its state
    (:func:`_request_state`), or the ``OSError`` reading its bytes raised -- reported by
    :func:`_provisioning_requested` as its own. A decision reads the request before its settlement
    records and once more after them (:func:`_request_generation`): the two reads are the snapshot's
    request generation, so a snapshot can tell whether the request record changed while its records
    were being read."""
    try:
        return _request_state(root)
    except OSError as exc:
        return exc


def _request_generation(state: _ProvisionRequest | OSError) -> tuple:
    """What one read of the provisioning-request record says about its generation: its state with the
    identity, token, completeness and refused mark it names, or that its bytes could not be read. Two
    reads of the same request record give the same generation; a mint (an atomic replace with a fresh
    token), a retirement or a refused mark (:data:`_REQUEST_REFUSED`) gives another."""
    if isinstance(state, OSError) or state.state == "unreadable":
        return ("unreadable",)
    return (state.state, state.identity or "", state.token or "", state.complete, state.refused)


def _snapshot_request(root: Path, request: _ProvisionRequest | OSError,
                      after: _ProvisionRequest | OSError,
                      records: dict) -> Optional[_ProvisionRequest | OSError]:
    """Which request record one evidence snapshot's settlement *records* can be judged against, when
    the request record changed while they were read -- None when they belong to no one generation.

    *request* is the request record as the snapshot read it before the records, *after* as it read it
    after them (:func:`_read_request`; :func:`_request_generation`). Two reads that agree are one
    generation: that record and the records are the snapshot's. Two reads that differ are two
    generations -- a pass minted (or a settlement retired) a request between them -- so the records
    are the generation of a request only while a record names its token
    (:func:`_request_superseded`: a settlement answered that request, so the records are newer than
    it): the request read after them is judged when the records name it, and the one read before them
    only when the records name it and the later read found it *retired* (absent): a later read that
    leaves a newer request standing is a generation the records do not answer -- even when they name
    the older request -- so the snapshot is rejected and taken again. When neither branch holds, the
    snapshot holds a request of one generation and records that answer neither, and the caller takes
    another snapshot or answers conservatively. An incomplete record is a publication in progress: its
    prefix names no token, so it is named by the records only when it is complete."""
    if _request_generation(request) == _request_generation(after):
        return request
    if isinstance(after, _ProvisionRequest) and after.state == "readable" and after.complete \
            and _request_superseded(root, after.token or "", records):
        return after  # the records answered the request the later read left behind: one generation
    if isinstance(request, _ProvisionRequest) and request.state == "readable" and request.complete \
            and isinstance(after, _ProvisionRequest) and after.state == "absent" \
            and _request_superseded(root, request.token or "", records):
        return request  # the records answered the request read first, and the later read found it retired
    return None


def _provisioning_requested(root: Path, identity: Optional[str], records: Optional[dict] = None, *,
                            wait: Optional[float] = None,
                            request: Optional[_ProvisionRequest | OSError] = None) -> bool:
    """Whether an outstanding provisioning request of this installation governs this revision: the
    ``provision-requested`` record is readable (an undecodable record included: its token is derived
    from its bytes), it names *identity* or is empty -- then scoped to this revision now that it is
    readable, as the marker is -- and no settlement record of this installation names its token as
    superseded (:func:`_request_superseded`, over the *records* snapshot when given). *request* is that
    record's state read earlier, for a decision that reads the request before the *records* snapshot it
    judges it against (:func:`_read_request`: what the request record was when the snapshot began --
    the snapshot judges the records against it only when the two reads and the records are one
    generation, :func:`_snapshot_request`); it is read here when not given. An unknown
    *identity* (None: this installation's identity cannot be read) matches every request record of
    this installation, as it matches every settlement record (:func:`_record_revision_matches`): a
    request naming the revision that could not be read still governs it. A record still being
    published (incomplete, :func:`_record_complete`) names no token and no revision: its prefix is read
    as neither, so no settlement has named it and it governs every revision until its write ends. A
    record that names no token (an empty record, or a torn write that stopped inside its identity) is
    a request no settlement has named unless it names the empty token, and it names no revision: it
    governs every revision too, so the boot step reads it as owed whatever identity it belongs to. An
    outstanding
    request supersedes a repair-settled marker and a settled stamp alike, even ones that could not be
    unlinked, except where a settlement record's still-standing undecided flag is asked first
    (:func:`_undecided_standing`: the boot step then defers over the undecided precedence rather than
    spawn); a request a settlement superseded is stale (left behind by a clear that failed) and
    supersedes nothing. A record that exists but cannot be read raises ``OSError``: its state is
    reported, never settled."""
    if request is None:
        request = _request_state(root)
    elif isinstance(request, OSError):
        raise request  # an unreadable request: reported here, where the question is asked
    if request.state == "absent":
        return False
    token = request.token or ""
    if request.complete:
        if _request_superseded(root, token, records) or request.refused:
            return False
        requested = "" if token == "" else (request.identity or "")
    else:
        # A publication still in progress: the prefix it has written names no token and no revision
        # yet, and the record is not this reader's to rebuild (it is not complete to scope below): it
        # governs every revision until its publisher's write ends.
        requested = ""
    if requested == "" and identity:
        path = _state(root, _PROVISION_REQUESTED)
        try:  # scope the empty request to this readable revision, keeping its token
            with _settle_lock(_STATE_LOCK_WAIT if wait is None else wait) as locked:
                # The record is rebuilt from its text, so only a record a participant may read is
                # scoped: an incomplete one whose publisher still holds its claim stands as it is
                # (:func:`_record_read`), and one whose contents cannot be determined is not rebuilt.
                reading, live = _record_read(path, _record_text_lenient(path))
                if locked and not live and reading is not None:
                    again = _request_state(root)
                    if again.identity == "" and (again.token or "") == token:
                        # An abandoned unfinished record reads as the empty record it left: what is
                        # rebuilt is that record (the identity alone), not a complete record naming
                        # the partial token its publisher stopped in (N19.9).
                        _write_atomic(path, _request_text(identity, token if again.complete else "",
                                                         refused=again.refused and again.complete))
                        _bump_generation(path)
                        requested = identity
        except _RECORD_UNREADABLE:  # unreadable or unwritable: keeps matching any revision
            logger.debug("default plugins: could not scope the provisioning request", exc_info=True)
    if identity is None:
        return True  # an unknown identity rules no request out: this one may be this revision's
    return requested in ("", identity)


def _unlink_settlement_superseded_by(root: Path, name: str, token: str, *,
                                     stood: Optional[tuple]) -> None:
    """Unlink the settlement record *name* that a start's fresh request *token* supersedes, and spare a
    record that answers it, one created since the observation, and one whose publication is still in
    progress. *stood* is the record the caller observed at this path before the mint, in the same
    machine-lock section (:func:`_standing_record`). The lock excludes replacement and removal, not
    creation: a publisher that could not take it creates a record only where none stood
    (:func:`_publish_record`), by a hard link or by an exclusive create whose inode stands there empty
    -- or holding a prefix of its text -- until its write ends (:func:`_create_record`), under the
    record's publication claim (:func:`_take_claim`). So a record at this path that is not the one
    observed was created since the observation: it may be naming *token* in a write still in progress,
    and it stands. A record whose publication is still in progress stands as well -- its text incomplete
    (:func:`_record_complete`) and its publisher still holding its claim (:func:`_record_read`) -- while
    an abandoned incomplete record (its publisher gone: the empty record ``""``) is removed like any
    empty record. A
    record whose contents cannot be read is spared too (it may name the token; it is removed by no
    start, so the boot defers over it -- settled-but-owed, spawning nothing; a stamp whose bytes cannot
    be read is reported by the boot as ``{"ok": False, "error": ..., "owed": True}`` -- for as long as
    it stays unreadable). Only a complete record observed standing before the mint, still standing as
    that same record, and naming no token this mint recorded, is removed. Never raises: a record that
    cannot be unlinked must never keep the installer from starting."""
    path = _state(root, name)
    try:
        text = _state_text(path)
    except _RECORD_UNREADABLE:
        logger.debug("default plugins: could not read the %s record to unlink it", name, exc_info=True)
        return  # contents unknown: it may name the fresh request, so it stands
    if text is None:
        return  # nothing stands here now: nothing this mint superseded to remove
    try:
        text, live = _record_read(path, text)
    except _RECORD_UNREADABLE:  # its contents became unknown: it may name the fresh request, so it stands
        logger.debug("default plugins: could not classify the %s record to unlink it", name, exc_info=True)
        return
    if live:
        return  # a publication still in progress: its publisher is writing it, so it stands
    if text is None:
        return  # gone since it was read: nothing to remove
    if stood is None:
        return  # nothing stood here before the mint: a record there now was created since, so it stands
    if not _is_standing_record(path, stood):
        return  # gone or replaced since the observation: not the record this mint superseded
    _record_identity, extras = _split_record(text)
    if _consumed_of(extras) == token:
        return  # a settlement that answered the fresh request: created since the observation, stands
    try:
        path.unlink(missing_ok=True)
    except OSError:  # the request above is outstanding, so a record left behind still defers nothing
        logger.debug("default plugins: could not unlink the %s record", name, exc_info=True)
        return
    _bump_generation(path)


def _commit_conditional_spawn(root: Path, *, stood: dict, observed: dict,
                              expected_request: object = _NO_REQUEST) -> bool:
    """The conditional publication of a boot decision's spawn (:func:`_mint_request_and_unlink_settlement`),
    run in the machine lock against what it read there. Refusal is non-destructive: the request record
    the mint displaced is restored from the bytes the mint kept (never from a file re-read: a copy that
    tore, a leftover copy of another mint and a completed writer's record are all told apart), and a
    mint that replaced nothing is marked refused and withdrawn by the inode it wrote
    (:func:`_refuse_minted_request`).

    1. mint the provisioning request (:func:`_mint_request`), which publishes by the one boundary that
       can neither destroy nor displace what it did not read: it keeps the record it displaces (its
       bytes, held), replaces exactly that record, and *creates* its record -- by a hard link or an
       exclusive create -- where nothing stands, so a lockless publisher's request created in the
       window is never replaced under it (the mint then loses the path and publishes nothing). The mint
       marks its own transition with a generation token equal to the request's token, and the token it
       returns names the record it wrote: the inode it wrote stands at the path;
    2. verify the mint changed nothing it should not have:
       * the generation is still the mint's own mark (no other transition announced after it);
       * the settlement pair still reads the marks it read before it (:func:`_record_mark`) -- a
         record that landed, was replaced, removed or became a live prefix between the pair read and
         the check (a non-holder publisher's create is not excluded by the machine lock) leaves a
         different mark;
       * the request record the mint displaced is the one the decision judged (*expected_request*, the
         snapshot's request generation): a request another pass created between the decision and the
         mint is not silently overwritten;
    3. when anything moved, the mint's authority is gone -- unless a settlement record already names
       the token just minted: a repair settlement that could not take the machine lock (it timed out
       while this boot held it) may have read this fresh token and completed, its records naming the
       mint (:data:`_CONSUMED_PREFIX`), which is the obligation spent rather than a reason to roll the
       mint back from under the settlement that answered it. An *unanswered* mint is refused
       (:func:`_refuse_minted_request`): the record it displaced is restored, or a mint that replaced
       nothing is marked refused (:data:`_REQUEST_REFUSED`) and withdrawn by the inode it wrote
       (:func:`_remove_request_token`) -- so a refused token that could not be removed is no
       outstanding obligation over the settlement that refused it. A settlement may answer the minted
       token once the refusal has restored the record it displaced (a repair that read that token
       before the restore landed): the answer is read again after the restore, and when it names the
       minted token the minted record is published again (:func:`_write_atomic`,
       :func:`_bump_generation`) so the request, both settlement records and the generation name one
       token -- an answered mint stands, its kept copy let go, rather than a request and its
       settlements naming two. Nothing else is left half-undone: the refusal returns False for the
       decision to be taken again, and a settlement record that answers a mint stays standing -- no
       settlement record is removed over an answered mint, and a repair settlement that completed
       before this mint keeps its deferral;
    4. a mint that cannot be written at all (a request-write ``OSError``) refuses the commit as well,
       and a mint that could not displace the record that stood (it could not be preserved) or that
       lost the path to a creator publishes nothing: nothing was minted, the obligation that stands is
       untouched, and the decision is taken again (False).

    True when the mint stands: the kept copy of the displaced record is let go (:func:`_drop_prior`) and
    the superseded settlement records the caller observed before the mint are unlinked
    (:func:`_unlink_settlement_superseded_by`)."""
    path = _state(root, _PROVISION_REQUESTED)
    try:
        token: Optional[str] = _mint_request(root)
    except OSError:
        logger.debug("default plugins: could not record the provisioning request", exc_info=True)
        _refuse_minted_request(root, path, None)
        return False
    if token is None:
        return False  # nothing minted: the record that stood was not displaceable, or a creator won the path
    kept: Optional[_KeptRequest] = getattr(token, "kept", None)
    ident: Optional[tuple] = getattr(token, "ident", None)
    if kept is None:  # a mint another module wrapped: the record it kept is the mirror beside the path
        kept = _kept_from_mirror(path)
    moved = _generation(root) != token
    if not moved and expected_request is not _NO_REQUEST \
            and _request_generation(kept.state if kept.state is not None else _ProvisionRequest("absent")) \
            != expected_request:
        moved = True  # the mint displaced a request the decision never judged: another pass's obligation
    if not moved:
        now = _read_settlements(root)
        for name in _SETTLEMENTS:
            if _record_mark(now[name]) != _record_mark(observed[name]):
                moved = True
    if moved:
        answered = _mint_answered(root, token)
        if answered is False:
            if not _refuse_minted_request(root, path, token, kept, ident=ident,
                                          text=_request_text(_identity_text(), token, refused=True)):
                return False
            # the record the mint displaced stands again: a settlement that named the minted token
            # while it was restored answered the mint after all, so the obligation it spent stands
            # (:data:`_CONSUMED_PREFIX`: a settlement naming the token supersedes the token's record)
            if _mint_answered(root, token) is False:
                return False  # still unanswered: the mint stays undone and the decision is taken again
            try:
                _write_atomic(path, _request_text(_identity_text(), token))
            except OSError:
                logger.debug("default plugins: could not re-publish the answered request", exc_info=True)
                return False
            _bump_generation(path, token)
    _drop_prior(path)
    for name in _SETTLEMENTS:
        _unlink_settlement_superseded_by(root, name, token, stood=stood[name])
    return True


def _mint_request_and_unlink_settlement(root: Path, *, at_generation: object = _NO_GENERATION,
                                        expected_records: Optional[dict] = None) -> bool:
    """A start's or a profile create's provisioning obligation: record this installation's
    provisioning request -- the durable half: a record that outlives its unlink does not name this
    request's token -- and then unlink the settlement records the mint supersedes, best-effort. The
    mint and the unlink run in one machine-lock section, so no settlement participant replaces or
    removes a settlement record between the two. The lock excludes replacement and removal, not
    creation: a settlement that could not take it publishes a record where none stands
    (:func:`_publish_record`) -- by a hard link or an exclusive create whose inode stands empty until
    its write ends (:func:`_create_record`) -- and one that read this fresh token names it
    (:data:`_CONSUMED_PREFIX`). So each settlement record is observed here before the mint
    (:func:`_standing_record`) and the unlink removes only the record observed standing that still
    stands as that same record and names no token the mint recorded: a record created there since the
    observation, one naming the token just minted, one whose write is still in progress (its text
    incomplete), and one that cannot be read, all stand
    (:func:`_unlink_settlement_superseded_by`).

    *at_generation* (with the optional *expected_records*, a :class:`_Snapshot` carrying the request
    generation the decision judged it against) is the boot decision's authority boundary -- what the
    decision was taken at and on (:func:`_generation`, :func:`_read_settlements`,
    :func:`_request_generation`). A decision's commit is a *conditional publication*: it runs in the
    machine lock and commits only under the state it read there:

    * the machine lock must be a real one (:func:`_settle_lock`). Another installer holding it past
      :data:`_STATE_LOCK_WAIT`, an unusable lock file, or a lock helper that can take no kernel lock
      (no ``fcntl`` and no ``msvcrt``: its depth-only guard excludes no other process) refuses the
      commit (False): a lock that excludes nothing cannot establish the authority, so the lock-busy
      and no-kernel-lock fallbacks are kept for the unconditional callers only (a profile create, a
      direct start);
    * the decision's generation must still be the state's: a transition announced a move since the
      decision -- a request minted, retired or withdrawn as well as a record published, in flight
      before its record stands (:func:`_bump_generation`) -- so nothing is minted. A decision taken
      over an unknown generation (:data:`_GENERATION_UNKNOWN`: a lost generation mark) commits on the
      pair and the request record instead, and its own successful mark clears the loss; a known
      decision generation compared with an unknown state generation refuses;
    * *expected_records*, when given, must still be the settlement pair: the pair is read once here
      and compared by :func:`_record_mark`; a record that landed, was replaced, was removed, or is
      now a live prefix since the decision (a marker-only repair settlement published after the
      decision's last collect included) leaves a different mark and nothing is minted;
    * the request record must still be the generation the decision judged its records against
      (:class:`_Snapshot`'s ``request_generation``): a request minted, retired, withdrawn or marked
      refused in the gap refuses the commit even when the pair reads the same text;
    * after the mint the commit reads the generation, the pair and the record the mint replaced once
      more (:func:`_commit_conditional_spawn`): a transition that raced the mint -- notably a
      non-holder repair that created its records while the lock was held -- refuses the commit
      (False) *without destroying the obligation the mint replaced*: the record the mint kept beside
      it is restored, or a mint that replaced nothing is marked refused and withdrawn. So the
      repair's deferral is not superseded by a token the repair never saw, and an obligation that
      stood before the mint still stands. The publication boundary is therefore the mint plus this
      verification, not a final read: a record that landed before the mint leaves a mark or a
      generation the verification sees, and one that lands after it is ordered after the fresh
      obligation the mint published.

    Without *at_generation* the call is unconditional: under the lock it observes, mints and unlinks;
    with the lock held elsewhere it mints only over an absent record (:func:`_mint_request_if_absent`)
    and leaves the settlement records standing (the outstanding request supersedes them in the boot
    decision, which spawns, and the next start's section removes them); a mint that could not be
    recorded removes nothing. False is returned only for a refused conditional commit (nothing minted
    and nothing removed -- or the request record the mint replaced restored, or the refused mint
    marked :data:`_REQUEST_REFUSED` where it could not be withdrawn -- and the decision is taken
    again); True otherwise."""
    conditional = at_generation is not _NO_GENERATION
    with _settle_lock(_STATE_LOCK_WAIT) as locked:
        token: Optional[str] = None
        stood: dict[str, Optional[tuple]] = {}
        if conditional:
            if not locked:
                return False  # the machine lock is needed to establish the authority
            expected_request: object = getattr(expected_records, "request_generation", _NO_REQUEST)
            try:
                for name in _SETTLEMENTS:
                    stood[name] = _standing_record(_state(root, name))
                observed = _read_settlements(root)
                if expected_records is not None:
                    for name in _SETTLEMENTS:
                        if _record_mark(observed[name]) != _record_mark(expected_records[name]):
                            return False  # a settlement record moved since the decision: taken again
                if expected_request is not _NO_REQUEST:
                    current_request = _request_generation(_read_request(root))
                    if current_request != expected_request:
                        return False  # the request record moved since the decision: taken again
                generation = _generation(root)
                if generation is _GENERATION_UNKNOWN:
                    if at_generation is not _GENERATION_UNKNOWN:
                        return False  # a known decision generation cannot be compared: taken again
                    # A decision taken over an unknown generation (a lost generation mark: a failed
                    # bump, an unreadable record) commits on the pair and the request record, which
                    # are the authority here, and its own successful mark below clears the loss: a
                    # transient generation loss never strands an installation with nothing to clear it
                    # (a generation that cannot be written still refuses: the mark check below fails).
                elif at_generation is not _GENERATION_UNKNOWN and generation != at_generation:
                    return False  # the state moved since the decision: taken again, nothing minted
            except OSError:  # the authority cannot be read: the decision is taken again
                logger.debug("default plugins: could not establish the spawn commit's authority", exc_info=True)
                return False
            return _commit_conditional_spawn(root, stood=stood, observed=observed,
                                             expected_request=expected_request)
        try:
            if locked:
                for name in _SETTLEMENTS:
                    stood[name] = _standing_record(_state(root, name))
                token = _mint_request(root)
                _drop_prior(_state(root, _PROVISION_REQUESTED))  # the mint stands: its kept copy is done
            else:
                logger.debug("default plugins: machine lock busy; recording the start's obligation only if none stands")
                token = _mint_request_if_absent(root)
        except OSError:  # the child records it again; a request that cannot be written never blocks a start
            logger.debug("default plugins: could not record the provisioning request", exc_info=True)
            if locked:
                _drop_prior(_state(root, _PROVISION_REQUESTED))
        if not locked or token is None:
            return True  # the lock or the request is not held: a removal here would not be exclusive
        for name in _SETTLEMENTS:
            _unlink_settlement_superseded_by(root, name, token, stood=stood[name])
    return True


def spawn_install(home: Optional[Path] = None, *, at_generation: object = _NO_GENERATION,
                  expected_records: Optional[dict] = None) -> Optional[bool]:
    """Start the detached child that installs the defaults for every home (*home*, when given, must allow
    fetching), unless the last attempt failed recently. A running child sees the request when it finishes
    and scans again. With the machine lock free it waits at most :data:`_STATE_LOCK_WAIT` (2 s) for the
    machine-lock section that records its request -- never on the running install the lock belongs to.
    Lock budgets are separate, not pooled: where the lock is held past that wait and the record has no
    hard link, the request's publication claim waits up to :data:`_STATE_LOCK_WAIT` more, and a failed
    exclusive-create write waits once more for its withdrawal's lock section. With *at_generation* or
    *expected_records* given (the boot decision's authority boundary,
    :func:`_mint_request_and_unlink_settlement`) the commit is conditional: without the machine lock it
    refuses at once. True when a child was started, False when the failure backoff held it back, and
    None when *at_generation* or *expected_records* was given and the commit refused -- the state moved
    since that decision, or could not be established under the lock: nothing was minted (a mint was
    withdrawn, or the request record it replaced was restored), nothing removed, and the decision is
    taken again.

    It records this installation's provisioning request first, as :func:`install_and_record` does --
    before the backoff check, so the identity read that request needs happens on every spawn, a
    profile's creation included -- and then unlinks the settlement records the mint supersedes,
    best-effort, in the one machine-lock section :func:`_mint_request_and_unlink_settlement` takes for
    the pair: a settlement that answered this fresh request in a record naming its token, one a record
    completed readable created between the observation and the mint (it did not stand when the section
    observed the paths, so it was created since), one a non-holder publisher created where none stood
    after the mint, one whose publication is still in progress (its text incomplete, its publisher's
    claim held: :func:`_record_read` -- an abandoned incomplete one, its publisher gone, is removed
    like an empty record), and one that cannot be read, all stand, a start whose lock wait times out
    leaves the settlement records standing (its minted request supersedes them), a standing request
    supersedes a record it could not unlink, and a record whose :data:`_REQUEST_UNDECIDED` flag still
    holds defers the boot before any spawn (:func:`_undecided_standing`); every boot re-checks this
    step until a child settles the revision."""
    from hermes_cli._launchers import runtime_command
    from hermes_cli._subprocess_compat import windows_detach_flags_without_breakaway, windows_detach_popen_kwargs
    from hermes_cli.memory_provider_migration import _failed_recently
    from hermes_cli._subprocess_compat import IS_WINDOWS
    from pm.environments import dependency_home_root
    from pm.paths import install_root
    root = Path(dependency_home_root())
    if home is not None and fetch_policy(home) == "denied":
        return False
    if not _mint_request_and_unlink_settlement(root, at_generation=at_generation,
                                                expected_records=expected_records):
        return None  # the state moved since the decision: it is taken again, no child started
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
    """The detached child. One that finds another installer holding the machine lock leaves its
    request to that pass -- it mints nothing while that pass's request record stands, no backoff is
    recorded for it, and the settlement that pass writes (or invalidates) stands -- so it exits 0
    without installing. Any other ``TimeoutError`` (a pass's own network timeout) recorded the backoff
    and exits 0 too: the status is only a log line, and the request that pass left still holds the
    next boot to this step."""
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


def _invalidate_settlement(root: Path, records: Optional[dict] = None,
                           stood: Optional[dict] = None) -> None:
    """End this installation's settlement for the boot step: unlink the settlement records this decision
    observed present and proven deletable in *records* (:func:`_read_settlements`; read now when not
    given), one on its own so a failed unlink cannot keep the other in place. Only what the decision
    observed decides what may go: a record the snapshot did not observe -- one a publisher that could
    not take the machine lock created after this decision -- is left standing, and so is a record whose
    contents the snapshot could not determine (it may name a provisioning request), and a record that
    names one (:data:`_CONSUMED_PREFIX`): that settlement consumed the request, so it is created since
    the request and survives the pass's failure. A record whose publication is still in progress
    (:func:`_record_read`: its text incomplete and its publisher still holding its claim, an empty
    inode included) stands as well, while an abandoned incomplete one is a record whose publisher is
    gone and is invalidated like any empty record. *stood*, when given, is each record as the pass
    observed it before it minted
    (:func:`_standing_record`): a record that is not that observed record was created since the
    observation -- by a publisher the lock did not exclude, whose inode may still be carrying its
    text -- and stands, whatever its text. The provisioning request
    the pass recorded (:func:`_request_provisioning`) is the durable obligation: a settlement record
    that cannot be unlinked does not name the request's token, so the boot step reads it as superseded
    by that request and the default stays owed. This is bookkeeping around the pass's own outcome and
    never decides it: an OSError here is logged, not raised."""
    if records is None:
        records = _read_settlements(root)
    for name in _SETTLEMENTS:
        contents = records[name]
        if contents is None:
            continue  # not observed: this decision proved nothing about a record that stands there now
        if _record_unreadable(contents):
            continue  # contents unknown: it may name a request, so it is not proven deletable
        try:
            text, live = _record_read(_state(root, name), contents if isinstance(contents, str) else None)
        except _RECORD_UNREADABLE:
            continue  # its contents became unknown: it may name a request, so it stands
        if live or text is None:
            continue  # its publication is still in progress (an empty inode included): it stands
        _record_identity, extras = _split_record(text)
        if stood is not None:
            observed = stood.get(name)
            if observed is None or not _is_standing_record(_state(root, name), observed):
                continue  # created since the pass observed the path: it stands, whatever it names
            # the record is the one the pass observed standing before its pass: older than its outcome
        elif _consumed_of(extras) is not None:
            continue  # a settlement that names a request consumed it: created since that request
        try:
            _state(root, name).unlink(missing_ok=True)
        except OSError:
            logger.debug("default plugins: could not invalidate the %s record", name, exc_info=True)
            continue
        _bump_generation(_state(root, name))


#: Suffix of the file beside the failure backoff (:func:`_backoff_stamp`) naming the request token the
#: counter belongs to (:func:`_backoff_owner`): the pass that recorded it, or the empty token for a pass
#: that minted none. A failure counter is owned the way a settlement record's consumed line is: it grows
#: only for the owner that recorded it, and a clean pass clears it only while no other token owns it --
#: so an older pass's failure never grows a newer pass's counter, and a clean pass that retired its
#: request can no longer erase a counter a newer pass recorded after the retirement.
_BACKOFF_OWNER_SUFFIX = ".owner"


def _backoff_stamp(root: Path) -> Path:
    """The failure backoff stamp of the default-plugin installer in *root*'s shared cache."""
    from hermes_cli.memory_provider_migration import _failure_stamp
    return _failure_stamp(root, _BACKOFF)


def _backoff_owner_path(root: Path) -> Path:
    """Where the request token that owns the failure backoff is recorded (:data:`_BACKOFF_OWNER_SUFFIX`)."""
    stamp = _backoff_stamp(root)
    return stamp.with_name(stamp.name + _BACKOFF_OWNER_SUFFIX)


def _backoff_owner(root: Path) -> Optional[str]:
    """The request token the failure backoff in *root* belongs to: its text; None when no owner is
    recorded (a counter written without one, or none at all). Never raises."""
    try:
        return _backoff_owner_path(root).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _record_failure(root: Path, owner: Optional[str] = None) -> None:
    """Begin or grow the failure backoff for this installation -- *owner*'s failure: its request token,
    the empty token for a pass that minted none, or None for a failure no token owns (it then grows
    whatever counter stands, as a bare failure stamp always did).

    The counter is owned (:func:`_backoff_owner`): it grows while it is this owner's, or for the next
    attempt of an installation whose previous attempt's request no longer stands (its record was
    superseded, :func:`_owner_request_gone`) -- and it is left exactly as it stands while another
    token's request is still the record in force: a newer pass recorded that counter, and an older
    pass's failure never grows it nor resets it. Never raises: a backoff counter that is malformed or
    cannot be written is bookkeeping, never the pass's own result."""
    from hermes_cli.memory_provider_migration import _note_failure
    try:
        if owner is None:  # no ownership claimed: grow the counter that stands, name no owner
            _note_failure(root, _BACKOFF)
            return
        previous = _backoff_owner(root)
        if previous not in (None, "", owner) and not _owner_request_gone(root, previous):
            return  # another pass's counter, its request still in force: not this failure's to grow
        _backoff_owner_path(root).parent.mkdir(parents=True, exist_ok=True)
        _backoff_owner_path(root).write_text(owner, encoding="utf-8")  # the owner first: clears read it
        _note_failure(root, _BACKOFF)
    except Exception:  # health: allow BLE001 -- backoff bookkeeping must not mask the pass's own outcome
        logger.debug("default plugins: could not record the failure backoff", exc_info=True)


def _record_failure_once(root: Path, owner: str) -> None:
    """Record a failure of *owner* only where no failure is recorded at all: a pass that could not verify
    its ownership (the machine lock is another publisher's, and a request record naming another token
    stands over it) leaves a backoff for the next start without growing a newer pass's counter. Never
    raises."""
    try:
        if _backoff_stamp(root).exists() or _backoff_owner_path(root).exists():
            return  # a failure already stands: it is not this pass's to grow
        _record_failure(root, owner)
    except Exception:  # health: allow BLE001 -- bookkeeping only
        logger.debug("default plugins: could not record the failure backoff", exc_info=True)


def _clear_backoff(root: Path, owner: Optional[str] = None) -> None:
    """A clean pass ends the backoff (a later failure starts from an hour again) -- only the backoff
    *owner* owns: a counter another request token recorded stands while that request still names the
    request record (:func:`_owner_request_gone`), so a pass that retired its own request can no longer
    clear a newer pass's failure; a counter whose owner token no longer names the record standing
    there is an older pass's and is spent. *owner* None clears whatever stands. Never raises, for the
    same reason as :func:`_record_failure`: the settlement is already written."""
    from hermes_cli.memory_provider_migration import _note_success
    try:
        if owner is not None:
            current = _backoff_owner(root)
            if current is not None and current not in ("", owner) and not _owner_request_gone(root, current):
                return  # a newer pass's failure, its request still standing: not this pass's to clear
        _note_success(root, _BACKOFF)
        try:
            _backoff_owner_path(root).unlink(missing_ok=True)
        except OSError:
            logger.debug("default plugins: could not clear the failure backoff's owner", exc_info=True)
    except Exception:  # health: allow BLE001 -- a stale counter cannot unsettle a plain settled stamp
        logger.debug("default plugins: could not clear the failure backoff", exc_info=True)


def _owner_request_gone(root: Path, token: str) -> bool:
    """Whether the request record that owns the failure counter (*token*) no longer stands in force: the
    request record is absent, or readable and complete naming another token. False when it still names
    *token* and when its contents cannot be read (a record that cannot be read may be the owner's)."""
    try:
        current = _request_state(root)
    except OSError:
        return False
    if current.state == "absent":
        return True
    return current.state == "readable" and current.complete and (current.token or "") != token


#: :func:`_newer_outcome_state` verdicts: a *settled* newer outcome stands over the pass (it records
#: nothing); only an *unfinished* publication stands over it (the pass records its own backoff and
#: leaves the records standing); or this pass owns its outcome (it invalidates its settlement and
#: records its backoff).
_NEWER_SETTLED = "settled"
_NEWER_UNFINISHED = "unfinished"
_NEWER_UNDECIDED = "undecided"
_NEWER_NONE = ""


def _request_path_present(root: Path) -> bool:
    """Whether a request record stands at its path (any entry, readable or not); False when the path is
    absent or cannot be stat-ed. Never raises: it is asked where the record itself cannot be read."""
    try:
        os.stat(_state(root, _PROVISION_REQUESTED))
    except OSError:
        return False
    return True


def _settlement_is_stood(root: Path, records: Optional[dict], stood: Optional[dict]) -> bool:
    """Whether the settlement records in *records* are the ones *stood* observed before the pass started:
    each settlement path still names the record observed there, and a path that was empty still is.
    Only then are the records older than the pass's own outcome (a pass that minted nothing can own
    the outcome over a settlement only when nothing newer landed during the pass)."""
    records = _read_settlements(root) if records is None else records
    for name in _SETTLEMENTS:
        observed = (stood or {}).get(name)
        path = _state(root, name)
        if observed is None:
            if records.get(name) is not None or _standing_record(path) is not None:
                return False  # a record stands there now that did not stand before the pass
        elif not _is_standing_record(path, observed):
            return False  # the record observed before the pass has been replaced or is gone
    return True


def _outcome_request_state(root: Path) -> _ProvisionRequest | OSError:
    """The provisioning-request record as the outcome classification reads it (:func:`_newer_outcome_state`):
    one read, and one more when the first could not read it -- a transient read error is looked at
    again rather than taken as uncertainty about whose request stands. An ``OSError`` that persists is
    returned (the record stays unread) so the caller can answer for it explicitly."""
    failure = OSError("the provisioning request could not be read")
    for _attempt in (0, 1):
        try:
            return _request_state(root)
        except OSError as exc:
            failure = exc
    return failure


def _newer_outcome_state(root: Path, request: Optional[str], records: Optional[dict] = None, *,
                         _recheck: bool = True) -> str:
    """What a newer outcome of this installation puts over the pass that minted *request* -- or, for
    None, over a pass that minted nothing: one coherent classification, read once
    (:data:`_NEWER_SETTLED`, :data:`_NEWER_UNFINISHED` or :data:`_NEWER_NONE`), so every question a
    failed pass asks about its own outcome is answered from the same evidence -- the request record's
    state, the settlement pair and the undecided flags are read once and decide together.

    The request record is read before the settlement pair's live prefixes are weighed: another pass's
    request record and a settlement being written over this pass's request are different evidence, and a
    publication in progress on the pair says nothing about whose request stands while another pass's
    complete request record is readable -- a live settlement record must not hide that another pass has
    minted its own request and so owns the outcome over this pass.

    :data:`_NEWER_SETTLED` -- a newer settled outcome stands, from positive evidence: a settlement
    record names *request*'s token as superseded (:func:`_request_superseded`); a settlement record
    leaves a request's precedence undecided or has contents that cannot be read
    (:func:`_undecided_evidence` over a request generation asked for the *settled* evidence: a record
    a publisher is writing right now is not settled evidence); the request record is readable and
    names another token, not refused (a newer pass minted its own request), is an unfinished
    publication in progress (its prefix names no token a settlement could have answered), or is absent
    (or cannot be read, even on a second look) with a settlement record standing -- a request this pass
    minted is retired only by a settlement that named it, or by a repair settlement that could not read
    it and removed it; a refused mint (:data:`_REQUEST_REFUSED`) standing there is an inert record, so
    it is no outstanding obligation of another pass's: with a settlement record standing it is that
    settlement's outcome, and without one this pass owns its outcome; and a pass that minted nothing
    owns nothing, so any settlement record or any request record still outstanding -- a refused mint is
    none -- is another generation's outcome.

    :data:`_NEWER_UNFINISHED` -- the only evidence over the pass is a settlement record a publisher is
    writing right now (:class:`_LiveText`: its claim held, the flags it may still write not there
    yet): the pass records its own failure backoff and leaves the records standing. It is confirmed
    once against a fresh read of the pair -- by this function, or by the caller that confirms it itself
    (:func:`_end_failed_pass`: *_recheck* False, one collection and one confirmation, never three): a
    publisher that finished while the pass looked and named *request*'s token has settled the pass's
    own outcome after all (:data:`_NEWER_SETTLED`).

    :data:`_NEWER_NONE` -- this pass owns its publication: it minted *request*, the request record
    still names it, and no settlement record stands over it.

    :func:`_newer_outcome_detail` is the same classification answering also *other*: the token of the
    other pass's request record the classification read over this pass (None when the settled outcome
    is a settlement record's, not a request record's), and a fourth answer, :data:`_NEWER_UNDECIDED`:
    the request record could not be read even on a second look, so it says nothing about ownership."""
    if records is None:
        records = _read_settlements(root)
    state, _other = _newer_outcome_detail(root, request, records, _recheck=_recheck)
    if state == _NEWER_UNDECIDED:
        return _NEWER_SETTLED if _settlement_record_exists(root, records) else _NEWER_NONE
    return state


def _newer_outcome_detail(root: Path, request: Optional[str], records: Optional[dict] = None, *,
                          _recheck: bool = True) -> tuple[str, Optional[str]]:
    """The one outcome classification (:func:`_newer_outcome_state`) as ``(verdict, other)``: *other* is
    the token of another pass's request record that stands over this pass when that is what the settled
    verdict rests on (None otherwise), and :data:`_NEWER_UNDECIDED` says the request record could not be
    read even on a second look.

    The request record is read before the settlement pair's live prefixes are weighed: another pass's
    request record and a settlement being written over this pass's request are different evidence, and a
    publication in progress on the pair says nothing about whose request stands while another pass's
    complete request record is readable -- a live settlement record must not hide that another pass has
    minted its own request and so owns the outcome over this pass.

    :data:`_NEWER_SETTLED` -- a newer settled outcome stands, from positive evidence: a settlement
    record names *request*'s token as superseded (:func:`_request_superseded`); a settlement record
    leaves a request's precedence undecided or has contents that cannot be read
    (:func:`_undecided_evidence` over a request generation asked for the *settled* evidence: a record
    a publisher is writing right now is not settled evidence); the request record is readable and
    names another token, not refused (a newer pass minted its own request), is an unfinished
    publication in progress (its prefix names no token a settlement could have answered), or is absent
    (or cannot be read, even on a second look) with a settlement record standing -- a request this pass
    minted is retired only by a settlement that named it, or by a repair settlement that could not read
    it and removed it; a refused mint (:data:`_REQUEST_REFUSED`) standing there is an inert record, so
    it is no outstanding obligation of another pass's: with a settlement record standing it is that
    settlement's outcome, and without one this pass owns its outcome; and a pass that minted nothing
    owns nothing, so any settlement record or any request record still outstanding -- a refused mint is
    none -- is another generation's outcome.

    :data:`_NEWER_UNFINISHED` -- the only evidence over the pass is a settlement record a publisher is
    writing right now (:class:`_LiveText`: its claim held, the flags it may still write not there
    yet): the pass records its own failure backoff and leaves the records standing. It is confirmed
    once against a fresh read of the pair -- by this function, or by the caller that confirms it itself
    (:func:`_end_failed_pass`: *_recheck* False, one collection and one confirmation, never three): a
    publisher that finished while the pass looked and named *request*'s token has settled the pass's
    own outcome after all (:data:`_NEWER_SETTLED`).

    :data:`_NEWER_UNDECIDED` -- the request record's bytes cannot be read even on a second look and no
    settlement record and no undecided flag answers the question: the classification has no ownership
    evidence either way, and :func:`_end_failed_pass` answers it from the backoff's own owner.

    :data:`_NEWER_NONE` -- this pass owns its publication: it minted *request*, the request record
    still names it, and no settlement record stands over it."""
    if records is None:
        records = _read_settlements(root)
    if request is None:
        current = _outcome_request_state(root)
        if isinstance(current, OSError):
            # a standing request that cannot be read is another pass's obligation all the same; a
            # request path that is not there holds no obligation at all
            if _request_path_present(root):
                return _NEWER_SETTLED, ""
            if _settlement_record_exists(root, records):
                return _NEWER_SETTLED, None
            return _NEWER_NONE, None
        if current.state != "absent" and not current.refused and current.complete:
            return _NEWER_SETTLED, current.token or ""  # another pass's complete request stands
        # nothing complete stands: a publication still in progress (an empty inode, its claim held)
        # is no obligation of another pass's -- only a settlement record can stand over this pass
        if _settlement_record_exists(root, records):
            return _NEWER_SETTLED, None
        return _NEWER_NONE, None
    if _request_superseded(root, request, records):
        return _NEWER_SETTLED, None
    flag, unknown = _undecided_evidence(root, _current_identity(), records, live_unknown=False)
    if flag or unknown:
        return _NEWER_SETTLED, None
    current = _outcome_request_state(root)
    if not isinstance(current, OSError) and current.state == "readable" and current.complete \
            and not current.refused and (current.token or "") != request:
        # another pass minted its own request: its outcome stands, live prefix or not
        return _NEWER_SETTLED, current.token or ""
    if not isinstance(current, OSError) and current.state == "readable" and not current.complete:
        # a publication in progress names no token yet: another pass's mint
        return _NEWER_SETTLED, current.token or ""
    if any(_record_live(records[name]) for name in _SETTLEMENTS):
        if _recheck:
            return _newer_outcome_detail(root, request, _read_settlements(root), _recheck=False)
        return _NEWER_UNFINISHED, None
    if isinstance(current, OSError):
        return _NEWER_UNDECIDED, None  # the record stays unread: no ownership evidence here
    if current.state == "readable" and current.complete and not current.refused \
            and (current.token or "") == request:
        return _NEWER_NONE, None  # this pass owns its publication
    # absent, a refused mint standing in its place, or the pass's own record marked refused: no newer outcome
    return (_NEWER_SETTLED if _settlement_record_exists(root, records) else _NEWER_NONE), None


def _newer_outcome_stands(root: Path, request: Optional[str], records: Optional[dict] = None, *,
                          live_unknown: bool = True, _recheck: bool = True) -> str:
    """The verdict of the one outcome classification :func:`_newer_outcome_state` -- :data:`_NEWER_SETTLED`
    and :data:`_NEWER_UNFINISHED` say a newer outcome stands over the pass (True), :data:`_NEWER_NONE`
    (empty, False) that this pass owns its publication. *live_unknown* False asks for a *settled* newer
    outcome only (a record a publisher is still writing is not one). *_recheck* False asks the
    classification for its first answer without its own confirmation of an unfinished publication; a
    caller that confirms it itself (:func:`_end_failed_pass`: one collection and one confirmation) passes
    it, so the pass classifies the state once and confirms it once, never three times."""
    state = _newer_outcome_state(root, request, records, _recheck=_recheck)
    if state == _NEWER_UNFINISHED and not live_unknown:
        return _NEWER_NONE
    return state


def _end_failed_pass(root: Path, request: Optional[str] = None, *, wait: float = _STATE_LOCK_WAIT,
                     stood: Optional[dict] = None) -> None:
    """The settlement a failed pass leaves: its previous settlement invalidated and the failure
    backoff recorded, in one machine-lock section -- decided by ONE classification of the outcome the
    pass leaves over it (:func:`_newer_outcome_state`: the request record, the settlement pair and the
    undecided flags are read once and decide together, never by two predicates with different evidence
    rules): a *settled* newer outcome stands and this older pass changes nothing -- not even its
    backoff (a newer pass's failure counter is never grown by an older pass that cannot confirm it
    still owns); an *unfinished* publication alone stands -- the pass records its own backoff and
    leaves the settlement records standing (a failure that a concurrent unfinished publication would
    otherwise leave without a backoff for the next start); this pass owns its outcome -- its previous
    settlement is invalidated and its backoff recorded. A pass that could not take the machine lock
    (:func:`_settle_lock`) and reads a request record naming another pass over it records its own
    backoff and leaves the records standing: the holder may be mid-way through a conditional mint whose
    record it will yet withdraw, so a request record it cannot confirm under the lock is not settled
    evidence (and an older pass never grows that pass's counter by assuming it is).

    The invalidation deletes only what its decision snapshot (:func:`_invalidate_settlement`) proves
    deletable: it leaves standing every settlement record that names a provisioning request (a
    settlement a publisher that could not take the lock created after the observation names the request
    it consumed -- this pass's own request -- so it is newer than that request and survives the pass's
    failure), every record the snapshot did not observe, every record whose contents the snapshot
    could not determine, and, when *stood* is given (the pass's observation of each record before it
    minted: :func:`_standing_record`), every record created after that observation. Only a publisher
    holding the machine lock deletes at all: a failed pass whose wait timed out (or whose lock is
    unusable) leaves the settlement records standing and records only its backoff. The pass's
    provisioning request still stands outstanding over whatever record survives, so the boot step
    neither settles nor spawns outside the backoff. Never raises, so the pass's own exception is the
    one that propagates."""
    try:
        with _settle_lock(wait) as locked:
            records = _read_settlements(root)
            outcome, other = _newer_outcome_detail(root, request, records, _recheck=False)
            if outcome == _NEWER_UNFINISHED:
                # An unfinished publication stands over the pass only while it is still unfinished:
                # a publisher that completed meanwhile and named this pass's request settled it.
                outcome, other = _newer_outcome_detail(root, request, _read_settlements(root), _recheck=False)
            if outcome == _NEWER_UNDECIDED:
                # the request record stays unread: the counter's own owner is the ownership evidence --
                # unless the record that stands no longer names that owner (it was spent)
                owner = _backoff_owner(root)
                if owner is not None and owner != (request or "") and not _owner_request_gone(root, owner):
                    return  # another token's failure is the newer one: nothing of this pass's to record
                outcome = _NEWER_NONE
            if request is None and stood is not None and outcome == _NEWER_SETTLED and other is None \
                    and _settlement_is_stood(root, records, stood):
                # a pass that minted nothing owns the outcome over a settlement record when the record
                # is the very one it observed before its pass: one that stood before it is older than
                # its outcome and this failure supersedes it; one that landed during the pass is newer
                outcome = _NEWER_NONE
            if outcome == _NEWER_SETTLED:
                if not locked and other is not None:
                    # the machine lock is another publisher's: a request record standing over this pass
                    # may be a speculative mint its holder will yet withdraw (a boot's conditional mint
                    # rolls back under the very record it minted), so it is not yet a settled outcome
                    # over the pass -- which records a backoff of its own and leaves the records standing
                    _record_failure_once(root, request or "")
                return  # a settled newer outcome stands: nothing of this pass's is left to record
            if outcome == _NEWER_UNFINISHED:
                _record_failure(root, request or "")  # only an unfinished publication stands: backoff
                return
            if locked or stood is not None:
                # a pass that holds no machine lock removes only the records its own observation
                # confirms unchanged since before its pass (:func:`_invalidate_settlement` with *stood*):
                # a record that landed meanwhile, and one naming a request, stand
                _invalidate_settlement(root, records, stood)
            else:
                logger.debug("default plugins: machine lock busy; the failed pass leaves the settlement "
                             "records standing")
            _record_failure(root, request or "")
    except Exception:  # health: allow BLE001 -- nothing recorded here may mask the pass's own exception
        logger.debug("default plugins: could not record the failed pass", exc_info=True)


def _names_inode(path: Path, fd: int) -> bool:
    """Whether *path* still names the inode *fd* holds. False when either cannot be stat-ed."""
    try:
        current, ours = os.stat(path), os.fstat(fd)
    except OSError:
        return False
    return (current.st_dev, current.st_ino) == (ours.st_dev, ours.st_ino)


def _same_inode(first: Path, second: Path) -> bool:
    """Whether *first* and *second* name the same inode: the record a create linked is the record that
    stands, not one another writer replaced meanwhile. False when either cannot be stat-ed."""
    try:
        one, other = os.stat(first), os.stat(second)
    except OSError:
        return False
    return (one.st_dev, one.st_ino) == (other.st_dev, other.st_ino)


def _withdraw_created(path: Path, fd: int, *, locked: bool,
                      wait: float = _STATE_LOCK_WAIT) -> None:
    """Withdraw the record created exclusively at *path* -- and only while the path still names the
    inode *fd* holds: a record that replaced the path meanwhile has another inode and stands. The
    compare and the unlink run in the machine-lock section every settlement record's write, replacement,
    removal and withdrawal takes (a start's or a foreground pass's removal, a failed pass's
    invalidation, a settlement's retirement, another withdrawal), so no participant can remove or
    replace the path between the two; a publisher that holds no lock takes it for the withdrawal,
    waiting *wait* (the pass's own remaining wait: an exceptional withdrawal is part of the
    pass -- the lock helper floors every wait it is asked for at one second), and leaves its own
    (possibly torn) record standing when the lock is held elsewhere rather
    than risk withdrawing another publisher's. Never raises."""
    try:
        ours = os.fstat(fd)
    except OSError:
        return

    def compare_and_unlink() -> None:
        try:
            current = os.stat(path)
        except OSError:
            return
        if (current.st_dev, current.st_ino) != (ours.st_dev, ours.st_ino):
            return  # a record that replaced the path meanwhile stands
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("default plugins: could not withdraw the created record %s", path, exc_info=True)
            return
        _bump_generation(path)

    if locked:
        compare_and_unlink()
        return
    with _settle_lock(wait) as taken:
        if not taken:  # cannot serialise the compare with a replace: leave the record standing
            logger.debug("default plugins: machine lock busy; leaving the created record %s standing", path)
            return
        compare_and_unlink()


def _create_record(path: Path, text: str, *, locked: bool,
                   wait: float = _STATE_LOCK_WAIT) -> bool:
    """Create the record *path* with *text* only where no record stands -- never replacing one that is
    there: the complete text goes to a temporary file that is hard-linked into place (``os.link``
    fails with ``FileExistsError`` rather than replacing a record), or is created exclusively
    (``os.O_CREAT | os.O_EXCL``) where the filesystem has no hard links. False when a record already
    stands (a settlement that landed after the caller observed none), when no create is available (no
    hard links and no exclusive create, or nothing can take the record's publication claim: the caller
    declines rather than replace a standing record -- an exclusive create writes under the record's
    claim, taken before the inode is created and held until its write ends,
    :func:`_take_claim`), and when the write fails: a failed write withdraws the inode it created and
    no other -- compared with the descriptor's own inode under the machine lock (*locked*: held by the
    caller), so a record that landed at the path meanwhile stands (:func:`_withdraw_created`, waiting
    *wait* for the lock, which the lock helper floors at one second; the claim is released before the
    withdrawal waits for the lock). A create whose inode is no longer the one at the path
    when its write completes has published nothing either (a record that arrived meanwhile wins) --
    unless the record standing there is its own record scoped to an identity (its empty identity line
    scoped by the boot step, its flags kept: :func:`_same_record_scoped`), which is the record it
    wrote. Never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("default plugins: could not create the directory of %s", path, exc_info=True)
        return False
    tmp = _temporary_for(path)  # one temporary file per publication: never another's
    try:
        try:
            tmp.write_bytes(text.encode("utf-8"))  # bytes: the record's newlines, whatever the platform
        except OSError:
            logger.debug("default plugins: could not write %s to create it", path, exc_info=True)
            return False
        try:
            _bump_generation(path)  # announced before the record stands: a decision taken at the older generation re-decides
            os.link(tmp, path)  # atomic create of the complete text: never replaces a record
            _bump_generation(path)
            return True
        except FileExistsError:
            return False
        except OSError:  # no hard links here: publish with an exclusive create instead
            logger.debug("default plugins: could not link %s into place", path, exc_info=True)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    # The claim is taken inside the machine lock too: its wait is bounded to one lock budget there, so a
    # contended claim never spends a caller's long wait while the lock is held (N19.1).
    claim = _take_claim(path, wait if not locked else min(wait, _STATE_LOCK_WAIT))
    if claim is None:
        return False  # another publisher is creating this record now, or nothing can claim
    try:
        try:
            _bump_generation(path)  # announced before the inode stands: an in-flight create moves the generation
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return False
        except OSError:  # no exclusive create here either: decline rather than replace a standing record
            logger.debug("default plugins: could not exclusively create %s", path, exc_info=True)
            return False
        try:  # the descriptor is owned from here on: one cleanup scope closes it on every path
            payload = text.encode("utf-8")
            try:
                written = 0
                while written < len(payload):
                    written += os.write(fd, payload[written:])
            except OSError:
                logger.debug("default plugins: could not write the record it created at %s", path, exc_info=True)
                _release_claim(claim)  # the write has ended: release before the withdrawal waits for the lock
                claim = None
                _withdraw_created(path, fd, locked=locked, wait=wait)  # the inode created exclusively above, and no other
                return False
            stood = _names_inode(path, fd) or _same_record_scoped(path, text)
            if stood:
                _bump_generation(path)
            return stood
        finally:
            os.close(fd)  # an interrupt mid-write closes the descriptor here too; the claim is released by
            # the outer finally; the torn record stands abandoned
    finally:
        if claim is not None:
            _release_claim(claim)


def _same_record_scoped(path: Path, text: str) -> bool:
    """Whether the record at *path* is the record *text* this publisher wrote: its own complete text, or
    that record scoped to a readable identity -- an identity line the record left empty, scoped by the
    boot step with the record's flags kept (:func:`step_install_default_plugins`) -- and complete
    (:func:`_record_complete`: an unfinished record is nobody's publication yet). A publisher whose
    inode the scoping replaced while its write was ending still published its record: the flags it
    wrote stand at the path. Publication accounting, not proof of ownership: the compare is the flags'
    and the identity's, and it says nothing about which publisher filled the identity line."""
    try:
        current = _state_text(path)
    except _RECORD_UNREADABLE:
        return False
    if current is None:
        return False
    if not _record_complete(current):
        return False
    if current == text:
        return True
    ours_identity, ours_extras = _split_record(text)
    theirs_identity, theirs_extras = _split_record(current)
    return ours_identity == "" and bool(theirs_identity) and theirs_extras == ours_extras


def _publish_record(path: Path, text: str, *, locked: bool,
                    wait: float = _STATE_LOCK_WAIT) -> bool:
    """Publish *text* as the settlement record at *path*: created where no record stands, replaced
    where one does and this publisher holds the machine lock (*locked*). A publisher that could not
    take the lock replaces nothing -- a record that stands is left exactly as it is -- and a create
    never replaces one that arrived meanwhile: a record that landed after this publication's decision
    wins, and this publication declines (False) rather than overwrite it. A record whose publication is
    still in progress (:func:`_record_read`: its text incomplete and its publisher's claim held, an
    empty inode included: :class:`_LiveText`) is left standing even by a lock holder -- the publisher
    is writing that inode, and replacing it would unlink its write; an abandoned incomplete record (its
    publisher gone) reads as the empty record it left and is replaced like one. A record whose contents
    cannot be read is left as it stands too. A create's failed write withdraws its inode under the
    machine lock waiting *wait*, which the lock helper floors at one second
    (:func:`_create_record`). Never raises for a record it could not publish."""
    try:
        standing = _state_text(path)
    except _RECORD_UNREADABLE:
        logger.debug("default plugins: could not read %s to publish it", path, exc_info=True)
        return False
    if standing is None:
        return _create_record(path, text, locked=locked, wait=wait)  # created, never replaced
    try:
        standing, live = _record_read(path, standing)
    except _RECORD_UNREADABLE:
        logger.debug("default plugins: could not classify %s to publish it", path, exc_info=True)
        return False
    if live:
        return False  # a publication is still running there: its publisher's inode stands
    if standing is None:
        return _create_record(path, text, locked=locked, wait=wait)  # gone: created, never replaced
    if not locked:
        return False  # a record stands and this publisher may not replace it
    try:
        _write_atomic(path, text)
    except OSError:
        logger.debug("default plugins: could not write %s", path, exc_info=True)
        return False
    _bump_generation(path)
    return True


def _record_names_revision(path: Path, identity: str) -> bool:
    """Whether the settlement record at *path* already carries this revision's deferral durably: it is
    a complete record (or an abandoned empty one, the record its publisher is gone from) that can be
    read, and its identity line names *identity* or is empty (scoped to the first readable boot, as an
    empty marker is). A record a publisher is writing right now (:func:`_record_read`, its claim held)
    names nothing yet -- its prefix is not the deferral it may still write -- so it counts for nothing
    here; an unreadable record counts for nothing either."""
    try:
        text = _state_text(path)
        if text is None:
            return False
        text, live = _record_read(path, text)
    except _RECORD_UNREADABLE:
        return False
    if live or text is None:
        return False
    record_identity, _extras = _split_record(text)
    return _record_revision_matches(record_identity, identity)


#: What :func:`_write_settled` did with its publication, reported through its *outcome* list: the stamp
#: was published; the publication was declined because *durable* newer settlement evidence stands (a
#: record naming another token, a repair-owed line, a standing undecided flag) while this pass's request
#: is still the one in force -- the evidence is settled and not the pass's to replace, so the pass's
#: request is retired; or the evidence is *uncertain* (a settlement record a publisher is still writing,
#: a live publication included, or an unreadable record -- a publication that may yet write anything,
#: never a settled outcome of its own): the stamp is not published and the pass's request is *kept*,
#: to be settled by a pass that can tell. A stamp that was not published at all (a record landed where
#: none was observed, the record's publication claim was held by another publisher, nothing can create,
#: or the write failed) is :data:`_DECLINED_UNSETTLED` too: no settlement record of this pass stands.
_PUBLISHED = "published"
_DECLINED_EVIDENCE = "declined-evidence"
_DECLINED_UNSETTLED = "declined-unsettled"


def _write_settled(root: Path, request: Optional[str] = None, *, locked: bool = True,
                   wait: float = _STATE_LOCK_WAIT, outcome: Optional[list] = None) -> bool:
    """Publish this revision's settled stamp plainly -- it names this installation's identity with no
    repair-owed line and, when the pass recorded a provisioning request, that request's token as
    superseded (the settlement is newer than the request it answers, whatever its unlink leaves
    behind) -- in one record write, committed only while the pass still owns the settlement.

    The records are read once more here, at commit time, so a publication decided on an earlier
    observation does not overwrite a settlement that landed since: the publication is committed only
    while :func:`_settlement_decline` answers None for *request* (no durable newer settlement evidence
    stands, and no record's publication is in flight or unreadable: an in-flight or unreadable record
    is *uncertain*, so the pass publishes nothing and keeps its request rather than treating an
    unfinished publication as a settled outcome that its own stamp may replace). The stamp is
    created where no stamp stands -- never replacing one that arrived meanwhile -- and replaced where
    one does only by a publisher that holds the machine lock (*locked*: a read-only stamp included,
    its directory is what must stay writable); a publisher that could not take the lock leaves a
    stamp that stands exactly as it is and declines (False, :func:`_publish_record`). Returns whether
    the publication committed; *outcome*, when given, receives what was done
    (:data:`_PUBLISHED`, :data:`_DECLINED_EVIDENCE` or :data:`_DECLINED_UNSETTLED`)."""
    records = _read_settlements(root)
    if request is not None:
        declined = _settlement_decline(root, request, records)
        if declined is not None:
            if outcome is not None:
                outcome.append(declined)
            return False
    text = _settled_text(_identity_text(), owed=False, consumed=request)
    if records["settled"] is None:
        published = _publish_plain_stamp(root, text, locked=locked, wait=wait)
    else:
        published = _publish_record(_state(root, "settled"), text, locked=locked, wait=wait)
    if outcome is not None:
        outcome.append(_PUBLISHED if published else _DECLINED_UNSETTLED)
    return published


def _settlement_decline(root: Path, request: str, records: dict) -> Optional[str]:
    """Whether a foreground pass that minted *request* must leave this installation's settlement as it
    stands, and why: None when the pass still owns the settlement and its clean publication may
    replace the settled stamp; :data:`_DECLINED_EVIDENCE` for *durable* newer settlement evidence -- a
    settlement record of a newer generation standing over the pass (a record naming another token, a
    stamp carrying the repair-owed line, a record whose undecided flag still holds) while the pass's
    own request is still the one in force; or :data:`_DECLINED_UNSETTLED` for evidence that is
    *uncertain*: a settlement record whose publication is still in flight (:func:`_record_read`: its
    text incomplete and its publisher's claim held, :class:`_LiveText`) -- whose prefix shows none of
    the flags it may still write -- or a record whose own contents cannot be read (the stamp this
    publication would replace included: contents unknown, left standing). The request record still
    naming *request*'s token (complete: an unfinished one names no token yet) means no record naming
    another token is newer than this pass, so a durable record does not stand over an in-force
    request: the pass's own settlement is the newer one. Ownership must be *established* for durable
    evidence to stand over the pass: a request record whose bytes cannot be read leaves it unknown, so
    the pass answers :data:`_DECLINED_UNSETTLED` (it publishes nothing, retires nothing and clears no
    backoff), and an undecided flag counts only on a settlement record that could be this revision's
    (:func:`_record_revision_matches`) and only while the flag can be verified as still standing
    (:func:`_undecided_state`): a flag whose standing cannot be verified -- the request record cannot be
    stat-ed twice running -- is *uncertain* evidence (:data:`_DECLINED_UNSETTLED`: a reader that cannot
    verify the flag may fail closed on it, but an unverifiable flag is no evidence to retire a request
    or clear its backoff by). An incomplete record whose publisher is gone is abandoned and
    reads as the empty record, which decides nothing here; a marker whose own contents cannot be read
    stands beside the stamp, leaving the stamp's answer to it."""
    try:
        current: Optional[_ProvisionRequest] = _request_state(root)
    except OSError:  # ownership cannot be established: confirm nothing, publish nothing, keep the request
        logger.debug("default plugins: could not read the provisioning request to decide a decline",
                     exc_info=True)
        return _DECLINED_UNSETTLED
    in_force = current.state == "readable" and current.complete \
        and not current.refused and (current.token or "") == request
    identity = _current_identity()
    uncertain = False
    for name in _SETTLEMENTS:
        contents = records[name]
        if _record_unreadable(contents):
            if name == "settled":  # the record this publication replaces: its contents unknown
                return _DECLINED_UNSETTLED
            continue  # a marker that cannot be read stands beside the stamp either way
        try:
            text, live = _record_read(_state(root, name), contents if isinstance(contents, str) else None)
        except _RECORD_UNREADABLE:  # its contents became unknown: not the record a stamp is replaced over
            if name == "settled":
                return _DECLINED_UNSETTLED
            continue
        if live:
            uncertain = True  # a settlement is being published in that record right now: it may still be newer
            continue
        record_identity, extras = _split_record(text)
        consumed = _consumed_of(extras)
        if consumed is not None and consumed != request and not in_force:
            return _DECLINED_EVIDENCE  # a newer generation's settlement names the request it superseded
        if _REPAIR_OWED in extras and not in_force:
            return _DECLINED_EVIDENCE  # a newer repair settlement could carry its deferral only in the stamp
        flag = _undecided_of(extras)
        if flag is not None and _record_revision_matches(record_identity, identity):
            holds = _undecided_state(root, flag)
            if holds is True:
                return _DECLINED_EVIDENCE  # a settlement's precedence over a provisioning request is still undecided
            if holds is None:
                uncertain = True  # the flag cannot be verified: an unverifiable flag is no evidence to retire by
    return _DECLINED_UNSETTLED if uncertain else None


def _publish_plain_stamp(root: Path, text: str, *, locked: bool = True,
                         wait: float = _STATE_LOCK_WAIT) -> bool:
    """Publish a settled stamp only where none stands, without replacing one that is there: the
    complete text is created by hard link, or by an exclusive create where the filesystem has no hard
    links (:func:`_create_record`). A failed write withdraws the inode it created only while the path
    still names it and only in the machine-lock section every settlement-path mutator takes (*locked*:
    the caller already holds it; a publisher that holds no lock takes it for the withdrawal, waiting
    *wait* (the lock helper floors it at one second), and leaves its own torn record standing when
    the lock is held elsewhere,
    :func:`_withdraw_created`). False when a stamp already stands -- a settlement that landed after the
    caller observed none is never replaced -- when its exclusive create lost the path to a record that
    replaced the torn inode while it wrote, and when no create is available (no hard links and no
    exclusive create: the publication declines rather than replace a record). Never raises for a stamp
    that is there."""
    return _create_record(_state(root, "settled"), text, locked=locked, wait=wait)


def _settle_clean(root: Path, request: Optional[str], *, wait: float) -> None:
    """Settle this revision after a clean pass: publish the stamp naming *request* (the token this pass
    minted; no token at all when the pass minted none, a standing request being another pass's), then
    -- in the machine-lock section every publication decision runs in -- retire the request and clear
    the failure backoff only while this pass's own outcome is the current one.

    The observation publication rests on and the publication itself run in that lock
    (:func:`settle_revision`, this function and :func:`_end_failed_pass` are its publishers, and every
    settlement-path write, replacement and removal runs in that section too), and the publication is
    committed against the records as they stand at commit time (:func:`_write_settled`), so a
    settlement that landed after the observation is not replaced by what the older observation decided.
    A pass that could not take the machine lock -- its wait timed out, or the lock file is
    unusable -- publishes only where it cannot displace a settlement record: it creates a stamp only
    where none stands, leaves a stamp that stands exactly as it is (another generation's, or this
    revision's own earlier settlement: the pass's request then stays outstanding and a later pass
    settles it), retires nothing and clears no backoff. A pass that holds the lock retires its request
    and clears the backoff only when its own outcome is settled: a publication declined for *durable*
    newer settlement evidence while the pass's request is still in force (an undecided flag still
    standing, a repair-owed line, a record naming another token) is the pass's own outcome -- the
    evidence is not its to replace -- while a pass whose settlement is *uncertain* or whose stamp was
    not created at all retires nothing and clears no backoff, its request staying outstanding so that
    the boot reads the install as owed and reaches a pass that settles: a record whose publication is
    in flight (:class:`_LiveText`), an unreadable record, a record that landed where the pass observed
    none, the record's publication claim held by another publisher, nothing able to create, or a
    failed write, all answer :data:`_DECLINED_UNSETTLED` (:func:`_settlement_decline`). A pass that
    minted a token owns the record that names it: a retirement whose unlink fails still leaves a record
    the stamp names, so the backoff is cleared (:func:`_retire_request` answers whether the record
    standing there was this pass's request -- apart from the unlink's answer), while a newer pass's
    record (another token) and the backoff it recorded are left standing, and so is the backoff when
    the record is gone but the marker a repair left names another request or cannot be read
    (:func:`_request_is_current`: the absence confirms nothing there, a conservative answer that keeps
    this pass's protection rather than clearing it on unknown ownership) -- and a
    newer generation's durable settlement evidence is left exactly as it stands, the stamp not
    published at all (:func:`_settlement_decline`). A pass that minted nothing owns nothing: it
    publishes a plain stamp only where no settlement record of this installation stands -- by a
    non-replacing create, so a record that lands after the check is never replaced (an existing
    record's token line, undecided flag and identity are left exactly as they are) -- and clears the
    backoff only when it holds the lock, published that stamp and no provisioning request is outstanding
    (:func:`_request_outstanding`), so a newer generation's retry protection stands."""
    with _settle_lock(wait) as locked:
        records = _read_settlements(root)
        if request is None:  # a pass that minted nothing owns nothing
            if _settlement_record_exists(root):  # a settlement record stands: no stamp to publish
                return
            if not _publish_plain_stamp(root, _settled_text(_identity_text(), owed=False), locked=locked,
                                        wait=wait):
                return  # a settlement landed after the observation: it stands
            if not locked:  # another installer holds the lock: the request stands until its own pass settles
                logger.debug("default plugins: machine lock busy; leaving the provisioning request standing")
                return
            if not _request_outstanding(root, records):
                _clear_backoff(root, "")  # a pass that minted nothing owns the counter it recorded
            return
        if locked:
            outcome: list = []
            # created where no stamp stands, replaced where one does: this pass holds the lock
            _write_settled(root, request, wait=wait, outcome=outcome)
            publication = outcome[0] if outcome else _DECLINED_UNSETTLED
        else:  # could not take the lock: a stamp that stands is left exactly as it is, one is created where none does
            _write_settled(root, request, locked=False, wait=wait)
            publication = _DECLINED_UNSETTLED
        if not locked:  # another installer holds the lock: the request stands until its own pass settles
            logger.debug("default plugins: machine lock busy; leaving the provisioning request standing")
            return
        if publication == _DECLINED_UNSETTLED:
            # No settlement record of this pass stands, or the evidence is not settled (a publication
            # in flight, an unreadable record, a record that landed, the claim held, a failed write):
            # it retires nothing and clears no backoff -- the request stays outstanding, and the boot
            # reads it as owed and reaches a pass that settles.
            logger.debug("default plugins: no settled publication; leaving %s standing", request)
            return
        if _retire_request(root, request):
            # the record standing there was this pass's request (a retirement whose unlink failed still
            # leaves the record the stamp names): the backoff this pass set beside it is spent with it --
            # only this pass's own: a counter a newer pass recorded stands (:func:`_clear_backoff`)
            _clear_backoff(root, request)


def _remove_marker_superseded_by(root: Path, request: str, *, wait: Optional[float] = None,
                                 stood: Optional[tuple]) -> None:
    """Remove the repair-settled marker a foreground pass that minted *request* superseded: the marker
    *stood* observed before the pass minted (:func:`_standing_record`), when it names no provisioning
    request of its own. Runs in the machine-lock section every settlement writer takes -- the mint, a
    repair settlement's publication and the withdrawal of a torn stamp included -- waiting *wait*
    (the caller's own lock budget; the pass's wait when it calls this; the lock helper floors it at
    one second) -- so a marker a newer
    settlement published is never removed: a marker that names a request (a settlement that answered
    this mint, or a stale one: not this pass's to remove), one whose :data:`_REQUEST_UNDECIDED` flag
    still holds (:func:`_undecided_holds`), one whose contents cannot be read, and one whose
    publication is still in progress (:func:`_record_read`: its text incomplete and its publisher
    still holding its claim) are left standing -- while an abandoned incomplete marker, its publisher
    gone, reads as the empty record and is removed like one -- and so
    is a marker that is not the record observed before the mint -- a non-holder repair publishes a
    marker where none stood (:func:`_publish_record`), by a hard link or an exclusive create whose
    inode may still be carrying its text, so a marker created since the observation stands. Also left
    standing: the marker when this pass's request is no longer the record
    in force (a newer pass minted its own, or a settlement retired this one) or the lock could not be
    taken. The minted request already supersedes the marker in the boot decision, so a marker left
    standing never keeps a deferred default deferred. Bookkeeping: never raises."""
    try:
        with _settle_lock(_STATE_LOCK_WAIT if wait is None else wait) as locked:
            if not locked:  # cannot exclude a settlement's publication: leave the marker standing
                logger.debug("default plugins: machine lock busy; leaving the repair-settled marker standing")
                return
            if stood is None:
                return  # nothing stood here before the mint: a marker there now was created since, so it stands
            marker = _state(root, "repair-settled")
            if not _is_standing_record(marker, stood):
                return  # gone, or created or replaced since the observation: not the one superseded
            try:
                text = _state_text(marker)
            except _RECORD_UNREADABLE:
                logger.debug("default plugins: could not read the repair-settled marker", exc_info=True)
                return
            if text is None:
                return
            try:
                text, live = _record_read(marker, text)
            except _RECORD_UNREADABLE:  # its contents became unknown: it may name a newer settlement
                return
            if live:
                return  # a publication still in progress: its publisher is writing it, so it stands
            if text is None:
                return  # gone since it was read: nothing to remove
            try:
                current = _request_state(root)
            except OSError:  # cannot confirm this pass's request is the one in force: leave it standing
                return
            if current.state != "readable" or not current.complete or (current.token or "") != request:
                return
            _marker_identity, extras = _split_record(text)
            if _consumed_of(extras) is not None:
                return  # a settlement that named a request: not this pass's to remove -- stands
            flag = _undecided_of(extras)
            if flag is not None and _undecided_holds(root, flag):
                return  # a settlement still obstructed by the request record that is there: stands
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                logger.debug("default plugins: could not unlink the repair-settled marker", exc_info=True)
                return
            _bump_generation(marker)
    except Exception:  # health: allow BLE001 -- bookkeeping never decides the pass's outcome
        logger.debug("default plugins: could not remove the superseded repair-settled marker", exc_info=True)


def install_and_record(*, say: Callable[[str], None] = print, wait: float = 900.0) -> dict:
    """The one coordinator (update tail and detached child): :func:`install_defaults_all_homes` again until
    no rescan was requested meanwhile (a profile created during the pass), then the outcome the boot step
    reads: a failure begins the backoff, a clean pass marks this revision settled.

    A foreground pass owns provisioning from its start, so it ends this installation's repair
    deferral whichever way the pass comes out: it records the provisioning request
    (:func:`_request_provisioning`) with a fresh token before it touches the settlement, and until a
    settlement record names that request's token (:data:`_CONSUMED_PREFIX`) the request stands over
    any settlement record -- a repair-settled marker or a settled stamp, even one that cannot be
    unlinked. It observes the settlement records before it mints (:func:`_standing_record`), then
    removes the repair-settled marker that stood before its mint, in the
    machine-lock section every settlement writer takes, when it minted a request -- sparing a marker
    that names a request, one carrying an undecided flag that still holds, one whose contents cannot
    be read, one that is not the record observed before the mint (a non-holder repair's publication
    created where none stood: its inode may still be carrying its text), and one standing once this
    pass's request is no longer in force
    (:func:`_remove_marker_superseded_by`): a pass that minted nothing owns no record. An owed pass leaves the request outstanding over whatever
    record survives and the backoff governing the next attempt; a clean pass writes the settled stamp
    naming the request it answers, and retires that request and the backoff only while the request
    record still names its token (:func:`_settle_clean`), so a pass that finished its scan after a
    newer pass had already minted its own request leaves that newer request -- and the backoff it
    recorded -- standing. A pass that minted nothing owns nothing: it leaves the marker and any
    settlement record standing, publishes a plain stamp only where no settlement record exists, and
    records no backoff while another generation's request or settlement stands.
    A pass that raises
    invalidates the previous settlement
    -- on its own, before the backoff is recorded, so bookkeeping can neither keep a completed stamp
    nor mask the raise -- before it re-raises, unless a newer pass's request stands; it deletes only
    while it holds the machine lock and only settlement records that name no provisioning request (a
    settlement that names one consumed it, so it is newer than that request and stands, including a
    repair settlement a publisher that could not take the lock created in the meantime); and a stamp it
    cannot unlink names no such token, so the request still governs. The boot bootstrap -- which also
    consults the step's provisioning state -- retries the installer on a later start once that backoff
    expires, unless a repair tail is itself still owed (its pending-completion marker defers
    provisioning until the tail completes). A pass that finds another installer holding the machine
    lock raises ``TimeoutError`` without recording a backoff: the request is live with that pass --
    this pass mints its own only over an absent request record, so it never replaces the one the
    holder may be retiring -- so the next boot retries this step once the lock is free."""
    import time
    from pm.environments import dependency_home_root
    root = Path(dependency_home_root())
    rerun = _state(root, "rerun")
    request: Optional[str] = None
    stood: dict[str, Optional[tuple]] = {}
    try:
        # Provisioning is requested now, and the repair deferral is repair-only: the request is
        # recorded first, so it stands even when the repair-settled marker or a settled stamp cannot
        # be unlinked, and the boot step reads this revision as unsettled from here on -- an owed
        # outcome below leaves the backoff, not a lingering settlement, governing the next attempt. A
        # clean pass answers its request in the settled stamp it writes.
        stood = {name: _standing_record(_state(root, name)) for name in _SETTLEMENTS}
        request = _request_provisioning(root, wait=wait)
        if request is not None:  # a pass that minted nothing owns no settlement record to touch
            _remove_marker_superseded_by(root, request, wait=wait, stood=stood["repair-settled"])
        while True:
            started = time.time()
            outcome = install_defaults_all_homes(say=say, wait=wait)
            if not (rerun.exists() and rerun.stat().st_mtime >= started):
                break
        if outcome["owed"]:
            # A later pass (a profile created after this revision settled) can fail too: owed again.
            _end_failed_pass(root, request, wait=wait, stood=stood)
            return outcome
        _settle_clean(root, request, wait=wait)
    except TimeoutError as exc:
        if not _is_lock_timeout(exc):
            _end_failed_pass(root, request, wait=wait, stood=stood)
        raise
    except BaseException:
        # A pass that raises (a broken profiles dir, an interrupt) still owns provisioning: the
        # previous settlement -- a repair deferral's plain stamp, or a stamp that cannot be unlinked --
        # must not survive it, or provisioning_owed() would stay False and no later boot would retry.
        # The settlement is invalidated before the backoff is recorded, so the failure stamp cannot
        # keep the completed stamp and cannot mask this exception.
        _end_failed_pass(root, request, wait=wait, stood=stood)
        raise
    return outcome


def _state_text(path: Path) -> Optional[str]:
    """The raw text of a state record, None when it is missing; a record whose contents cannot be
    determined raises (``OSError`` when its bytes cannot be read, ``UnicodeDecodeError`` when they are
    not UTF-8 -- :data:`_RECORD_UNREADABLE`). The record parsers strip each line
    (:func:`_split_record`), so a leading empty identity line survives."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None


def _record_text_lenient(path: Path) -> Optional[str]:
    """The record's text for a completeness check (:func:`_record_complete`): its bytes decoded as
    UTF-8 with undecodable bytes replaced and newlines normalised as :func:`_state_text` reads them --
    the record's terminator is ASCII either way -- or None when no record stands there or its bytes
    cannot be read at all."""
    try:
        return _normalised_newlines(path.read_bytes().decode("utf-8-sig", errors="replace"))
    except OSError:
        return None


def _write_atomic(path: Path, text: str) -> None:
    """Write a marker atomically: a reader sees the old or the new text, never a torn one, and on
    POSIX a read-only marker file is replaced (its directory is what must stay writable; on Windows
    ``os.replace`` over a read-only destination can fail, leaving the settlement partial -- deferred
    through the owed repair's pending-completion marker). The bytes are the record's text as written
    (UTF-8, the newlines the text carries: no platform translation), and each publication has its own
    temporary file (:func:`_temporary_for`), so two publishers of one record never share one."""
    _write_atomic_bytes(path, text.encode("utf-8"))


def _write_atomic_bytes(path: Path, raw: bytes) -> None:
    """Write *raw* bytes to *path* atomically: the same publication as :func:`_write_atomic`, for a
    record restored from the bytes a mint kept -- which need not decode as text (a record another
    writer left in another encoding is still restored byte for byte, exactly as it stood)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temporary_for(path)
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # a directory or a vanished tmp path: never mask the write's own outcome
            pass


def _repair_tail_owed() -> bool:
    """Whether this install still owes an interrupted-update repair tail: the launcher arms its
    ``source-completion-pending`` marker before the tail runs and clears it only when a tail
    finishes, so while it exists the repair owns provisioning -- even on a launch that skips the
    repair (its retry backoff, its spent retry budget) and whatever the settlement records say."""
    from hermes_cli.venv_sync import completion_pending_path
    from pm.paths import install_root
    return completion_pending_path(install_root()).is_file()


#: :func:`settle_revision` outcomes. :data:`SETTLE_RECORDED` and :data:`SETTLE_PARTIAL` are durable
#: deferrals the boot step reads as settled-but-owed (the marker) or as the plain settled stamp, and
#: only when no readable provisioning request stands unanswered by the records; :data:`SETTLE_OBSTRUCTED`
#: and :data:`SETTLE_UNRECORDED` leave the repair tail owed. ``SETTLE_UNRECORDED`` means no durable
#: deferral stands -- neither record carries this repair launch, or a readable request stands
#: unanswered by the records -- so only the owed repair tail itself (:func:`_repair_tail_owed`) keeps
#: provisioning deferred; ``SETTLE_OBSTRUCTED`` means a provisioning request whose precedence could not
#: be established may still stand over the records, and the tail's retry settles it again.
SETTLE_RECORDED = "recorded"
SETTLE_PARTIAL = "partial"
SETTLE_OBSTRUCTED = "obstructed"
SETTLE_UNRECORDED = "unrecorded"


def _settle_revision_locked(root: Path, identity: str, *, locked: bool) -> str:
    """Write the repair settlement's two records for *identity*.

    Under the machine lock (*locked*) each record is created where none stands and replaced where one
    does, and the provisioning request the records name is retired in the same section *once one of
    them carries the deferral* (so no mint can land between the read and the unlink, and a repair
    whose both publications failed leaves a readable request standing: its obligation is not
    discharged by a record that names nothing), while an unreadable request record no publisher is
    writing is removed. A record a publisher is writing right now (:func:`_record_read`) is left
    standing even by a lock holder and never counts as this revision's deferral: a live marker
    prefix names no revision and no token (:func:`_record_names_revision`), nor may a lock holder
    replace the stamp that publisher's inode is being written into. A request record still being
    published (incomplete, :func:`_record_complete`) is read
    again through :func:`_record_read`: while its publisher holds the record's claim it is in
    progress and stands, named by nothing and retired by nothing (its prefix is no token and no
    retirement authority: :func:`_retire_request`); a record whose publisher's write has ended reads
    as the complete record it is, naming the token the records then name and retire; and one
    abandoned -- its publisher gone, its claim free -- reads as the empty record and is removed like
    an unreadable one. A record that cannot be read is removed only when no publisher holds its claim
    (:func:`_publication_live`): one being published may still complete and name a token the records
    could not name, so it is left standing with the records carrying :data:`_REQUEST_UNDECIDED`.
    Without the
    lock (:func:`_settle_lock` yielded False: another installer holds it, or the lock file is
    unusable) this publisher displaces nothing: a record is *created* only where none stands and a
    record that stands is left exactly as it is, nothing is retired, and an unreadable request record
    can neither be named nor removed. A request record that exists but cannot be read cannot be
    named: when it also cannot be removed the records carry :data:`_REQUEST_UNDECIDED` and the answer
    is :data:`SETTLE_OBSTRUCTED` -- the repair obligation is not discharged. The outcome counts the
    records this repair's deferral rests on *and* whether a standing request is answered by them:
    :data:`SETTLE_RECORDED` when the marker and the stamp both carry it and no readable provisioning
    request stands unanswered, :data:`SETTLE_PARTIAL` when one does and none stands unanswered (a
    record of this revision that already stood and still answers the standing request counts -- a
    repair that could not take the machine lock replaces nothing), :data:`SETTLE_UNRECORDED` when
    neither carries it or a readable request still stands unanswered by the records on disk (this
    repair established no deferral the boot step reads as settled: it would spawn)."""
    superseded: Optional[str] = None
    undecided: Optional[str] = None
    try:
        request = _request_state(root)
    except OSError:  # exists but cannot be read: its precedence cannot be established by naming it
        request = _ProvisionRequest("unreadable")
    abandoned = False
    abandoned_ident: Optional[tuple] = None
    if request.state == "readable" and not request.complete:
        # An unfinished publication (:func:`_record_complete`) names no token yet, so neither record
        # can name it and no retirement authority is read from its prefix. It is read once more
        # through the reader that re-reads a record whose publisher's claim is gone
        # (:func:`_record_read`), so its completion is never missed: while the claim is held the
        # record is in progress and stands -- its token is nobody's yet; a record whose publisher's
        # write ended (the claim free) reads as the complete record it is, and is then named and
        # retired like any complete request; and one left unfinished by a publisher that is gone
        # reads as the abandoned empty record, removed below for the precedence its bytes cannot
        # state. An unfinished record's prefix names no revision either: it supersedes these records,
        # and the request stands outstanding (:func:`_request_outstanding`).
        path = _state(root, _PROVISION_REQUESTED)
        try:
            reading, live = _record_read(path, _state_text(path))
        except _RECORD_UNREADABLE:  # its bytes became unreadable: the unreadable rule below applies
            request = _ProvisionRequest("unreadable")
        else:
            if live:  # a publisher is writing it: stands, names nothing, retired by nothing
                reading = None
                request = _ProvisionRequest("readable", request.identity, request.token, False)
            elif reading is None:  # gone
                request = _ProvisionRequest("absent")
            elif _record_complete(reading):  # the write has ended: it names its token now
                request_identity, extras = _split_record(reading)
                request = _ProvisionRequest("readable", request_identity, extras[0] if extras else "", True,
                                            _REQUEST_REFUSED in extras)
            else:  # abandoned: read as the empty record it left
                abandoned = True
                abandoned_ident = _record_ident(path)
                request = _ProvisionRequest("absent")
    if request.state == "readable" and request.complete:
        superseded = request.token or ""
    elif request.state == "readable":
        pass  # a publication in progress: it stands unread, and names nothing
    elif request.state == "unreadable":
        # Naming it is impossible; a re-read under the lock may still establish what stands -- the
        # first read's OSError says nothing about which record (if any) is there -- and it is removed
        # only while no publisher holds its claim (:func:`_publication_live`; an unlink that compared
        # no inode would unlink a request a pass is creating right now). A record the re-read finds
        # *absent* names nothing and is removed by nothing: the check and the unlink are two operations
        # (B22.6), and unlinking a pathname it found absent would take whatever record a publisher
        # created there between them. Left standing, its precedence over these records is undecided and
        # the repair obligation is not discharged -- bounded to the record observed here (its inode,
        # modification time and size), so a newer request, or its removal, resolves the flag.
        path = _state(root, _PROVISION_REQUESTED)
        again = request
        if locked and not _publication_live(path):
            try:
                again = _request_state(root)
            except OSError:
                again = _ProvisionRequest("unreadable")
        if again.state == "readable" and again.complete:
            superseded = again.token or ""  # readable after all: named like any complete request
        elif again.state == "absent":
            pass  # gone: no token to name, no precedence left undecided and nothing to remove
        elif again.state == "readable":
            # an unfinished publication: classified by the reader that re-reads a record whose
            # publisher's claim is gone (:func:`_record_read`) -- never unlinked on the strength of a
            # prefix, and never unlinking a record that landed after it (by the identity seen here)
            try:
                reading, live = _record_read(path, _state_text(path))
            except _RECORD_UNREADABLE:
                reading, live = None, False
            if live:
                pass  # a publisher is writing it: stands, names nothing, retired by nothing
            elif reading is None:
                pass  # gone: no token to name, nothing to remove
            elif _record_complete(reading):
                _request_identity, extras = _split_record(reading)
                superseded = extras[0] if extras else ""  # the write ended: it names its token now
            else:  # abandoned: its publisher is gone, its prefix no token -- removed by its own identity
                ident = _record_ident(path)
                if not (locked and ident is not None and _unlink_request(root, ident=ident)):
                    undecided = _request_fingerprint(path) or ""
        elif again.state == "unreadable":
            if not _path_stands(path):
                pass  # nothing stands there: no token to name, no precedence left undecided
            elif locked and not _publication_live(path):
                ident = _record_ident(path)
                if ident is not None and _unlink_request(root, ident=ident):
                    pass  # still unreadable: removed -- the record observed here, and no other
                else:
                    undecided = _request_fingerprint(path) or ""
            else:
                undecided = _request_fingerprint(path) or ""
        else:
            pass  # gone: no token to name, no precedence left undecided and nothing to remove
    if abandoned and locked and abandoned_ident is not None:
        _unlink_request(root, ident=abandoned_ident)
    marker = _state(root, "repair-settled")
    marker_ok = _publish_record(marker, _marker_text(identity, superseded, undecided=undecided),
                                locked=locked)
    if not marker_ok and not locked:
        # a marker already stands and this publisher may not replace it: it carries this revision's
        # deferral durably already when it is a complete record naming this revision (or none and this
        # revision is the first readable boot's); a live prefix does not (:func:`_record_names_revision`)
        marker_ok = _record_names_revision(marker, identity)
    stamped = False
    if identity:  # no identity, no stamp to name: the marker (empty) is the whole deferral
        stamped = _publish_record(_state(root, "settled"),
                                  _settled_text(identity, owed=not marker_ok, consumed=superseded,
                                                undecided=undecided), locked=locked)
    if locked and (marker_ok or stamped):
        # A readable complete request is retired only once one of the records just published names it:
        # a repair whose both publications failed leaves the readable request standing (B20.8), so the
        # obligation it could not record is not silently discharged.
        if superseded is not None:
            _retire_request(root, superseded)  # the records above name it: one that outlives them is stale
    if undecided is not None:
        return SETTLE_OBSTRUCTED if (marker_ok or stamped) else SETTLE_UNRECORDED
    # The deferral is durable only while no readable provisioning request stands unanswered by the
    # records on disk: an older record of this revision that a non-holder repair could not replace
    # (non-replacement) answers nothing of a request minted since, and the boot step still spawns.
    answered = not _request_outstanding(root)
    if answered and marker_ok and stamped:
        return SETTLE_RECORDED
    if answered and (marker_ok or stamped):
        return SETTLE_PARTIAL
    return SETTLE_UNRECORDED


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

    The deferral also supersedes any earlier provisioning request of this installation
    (:func:`_request_provisioning`): both records name that request's token
    (:data:`_CONSUMED_PREFIX`), so the repair settlement governs this revision's deferral even when
    the request itself cannot be unlinked -- a request left behind is stale -- and a foreground pass
    that has since taken provisioning over cannot un-defer it. The retirement runs in the machine-lock
    section that read the token, so a request a newer pass minted meanwhile is left standing. A
    malformed request record (bytes that are not UTF-8) is named by a token derived from its bytes, so
    it neither blocks the settlement nor resurfaces. A request record whose bytes cannot be read at all
    cannot be named: it is removed when it can be, and when it cannot the records carry
    :data:`_REQUEST_UNDECIDED` -- the flag names the inode, modification time and size observed of that
    request record -- and the answer is :data:`SETTLE_OBSTRUCTED`. The records defer the boot step
    over that flag only while that same request record is still there
    (:func:`_undecided_standing`): a newer request (an atomic mint, so a new inode) outranks it, and
    the record gone resolves it; a bare flag, written when not even the stat could be taken, stands
    only while that request record still cannot be read. An empty-identity record carrying the flag
    is scoped to the first readable boot before the flag is read (:func:`step_install_default_plugins`).
    A settlement record whose own contents cannot be read (unreadable, or not UTF-8) leaves the
    request's precedence over it equally undecided while it stands: the boot step defers rather than
    spawn over it (:func:`_undecided_standing`).

    Returns :data:`SETTLE_RECORDED` when both records carry this repair's deferral and no readable
    provisioning request stands unanswered by them, :data:`SETTLE_PARTIAL` when only one record
    carries it and none is unanswered (a durable deferral all the same: the boot step spawns nothing
    and the default stays owed -- a record of this revision that already stood and still answers the
    standing request counts, a repair that could not take the machine lock replacing nothing),
    :data:`SETTLE_OBSTRUCTED` when the records were written but an unreadable request that could not be
    removed may still outrank them (the caller keeps the repair tail owed so a later tail settles
    again), and :data:`SETTLE_UNRECORDED` when no durable deferral stands -- neither record carries
    this repair launch, or a readable provisioning request stands unanswered by the records on disk
    (the boot step would spawn): the caller must leave the repair tail owed rather than report it
    done, and the owed repair's own marker keeps the boot step deferring on the launches that follow
    (:func:`step_install_default_plugins`)."""
    from pm.environments import dependency_home_root
    root = Path(dependency_home_root())
    identity = _identity_text()  # a broken tree's identity is unknown, not a reason to skip the marker
    with _settle_lock(_STATE_LOCK_WAIT) as locked:
        return _settle_revision_locked(root, identity, locked=locked)


def provisioning_owed(identity: Optional[str] = None) -> bool:
    """Whether this installation still owes default-plugin provisioning at boot: False when its own
    settled stamp is a plain one (no repair-owed line) naming this readable revision, no provisioning
    request of this installation is outstanding, no settlement record leaves a request's precedence
    undecided or has contents that cannot be read (:func:`_undecided_standing`), and no repair tail is
    owed -- the state in which
    :func:`step_install_default_plugins` answers a plain ``{"ok": True}``. (With
    ``security.allow_lazy_installs`` off for every home the step answers the ``"skipped"`` dict
    instead while this still reads False: the step is idempotent there and spawns nothing; a boot
    record that holds no ``install_default_plugins`` result is not consulted.) Anything else is owed:
    no stamp, one naming another revision, a repair-owed one, an undecided flag that still stands, an
    outstanding provisioning request (a pass that took provisioning over and has not settled, which
    supersedes a repair-settled marker and a settled stamp alike, even one that could not be
    unlinked; the undecided flag above is asked first, so a standing flag reads owed too), an
    unreadable state, or an owed repair tail.

    The boot bootstrap asks this besides trusting its own per-revision record of the step: a
    foreground pass that comes back owed -- or raises -- leaves this installation's provisioning
    obligation standing, and a record of the step's earlier plain ``{"ok": True}`` would otherwise
    keep every later start from retrying it. Its snapshot reads the provisioning-request record
    before the settlement records and once more after them, and judges the records against the
    request only when the two reads and the records are one generation (:func:`_snapshot_request`):
    a request minted (or retired) between them leaves it owing when neither read is the one the
    records answer. The settlement pair is read in two collects, the second in the opposite order
    (:func:`_settlements_held`): a settlement that landed, or was removed, while the snapshot read
    them leaves a torn snapshot, which owes. An installation identity that cannot be read is unknown
    (None): it confirms no
    stamp as this revision's and rules no record out as another revision's, so the state is owed."""
    from pm.environments import dependency_home_root
    try:
        if identity is None:
            identity = _current_identity()  # None: this installation's identity cannot be read
        if _repair_tail_owed():
            return True
        root = Path(dependency_home_root())
        request = _read_request(root)  # read before the settlement records it is judged against
        records = _read_settlements(root)
        if not _settlements_held(root, records):  # the records changed while they were read: owed
            return True
        judged = _snapshot_request(root, request, _read_request(root), records)
        if judged is None:  # the request record changed while its records were read: owed
            return True
        request = judged
        stamp = records["settled"]
        settled, owed, _consumed, _undecided = _read_settled(stamp if isinstance(stamp, str) else None)
        if _undecided_standing(root, identity, records):
            return True
        if _provisioning_requested(root, identity, records, request=request):
            return True
        if identity is None:
            return True  # an unknown identity confirms no stamp as this revision's: the state is owed
    except (OSError, ValueError, ImportError):  # unreadable or unresolvable state: reported, never settled
        return True
    return settled != identity or owed


def step_install_default_plugins() -> dict:
    """Boot-bootstrap step, never blocking the start: owed (later starts re-check, without network) until a
    child reports every default settled for this revision, or a repair tail settles it
    (:func:`settle_revision`). Settled-but-owed -- ``{"ok": True, "owed": True}``, spawning nothing --
    while the repair tail is owed (:func:`_repair_tail_owed`: the launcher's pending-completion
    marker keeps the repair owing provisioning, whatever this installation's settlement records say),
    while this installation's repair-settled marker names this revision (or is empty, scoped here to
    this readable identity before the undecided flag is read, so an undecided empty marker names this
    revision from the first readable boot on), while its settled stamp carries its :data:`_REPAIR_OWED`
    line, or while a settlement record leaves a provisioning request's precedence over it undecided
    and that request record is still there -- or while a settlement record's own contents cannot be
    read (unreadable, or not UTF-8) (:func:`_undecided_standing`, asked before an outstanding
    request: a newer request, or the request record gone, resolves the flag, while a request record
    that is readable again still matches a flag naming its inode, modification time and size).
    Each decision is taken from one evidence snapshot -- the provisioning-request record read first,
    then the settlement records (:func:`_read_settlements`), then the request record once more -- after
    an empty marker has been scoped and not before: the scoping is decided from an earlier read,
    re-reads the marker in its machine-lock section, and rebuilds it from that read, so it is done
    only for a record a reader may read (:func:`_record_read`): an exclusive create's inode stands at
    the path empty until its write ends, and the record its publisher is writing -- which may name a
    provisioning request -- is not replaced by text rebuilt from an empty read of it, while an
    abandoned empty record (a publisher gone inside its create, or the empty bytes an older writer
    left) is scoped and stops matching every revision. The two reads
    of the request are the snapshot's request generation (:func:`_snapshot_request`): the request read
    before the records is the one those records were read after, so a settlement in them that named
    it (a repair that wrote both records included) answered the request this snapshot saw, and a
    request record that changed while the records were read (a pass minted a newer one, or a
    settlement retired this one, in between)
    leaves a snapshot of two generations, judged against whichever of the two reads a record names
    and taken again when no record names either. The snapshot confirms its own settlement collect
    before it reads the request again, with a second collect in the opposite order
    (:func:`_settlements_held`): a record that landed, or was
    removed, between the stamp's read and the marker's -- a request minted, answered in the stamp alone
    and retired in that gap -- leaves a torn snapshot that confirms nothing and is
    taken again. A collect is a tear detector, not a transaction: a record can always land after the
    last read, so the spawn a decision authorises is a *conditional publication* committed under the
    machine lock against the generation the decision was taken at (:func:`_generation`), the
    settlement pair it read (:func:`_read_settlements`) and the request generation its records were
    judged against (:class:`_Snapshot`): a settlement, request or removal that moved since -- or is in
    flight, a publisher marking the generation before its record stands (:func:`_bump_generation`)
    -- refuses the commit, nothing is minted and nothing removed, and the decision is taken again.
    The commit requires the machine lock (a lock-busy commit establishes no authority and refuses),
    refuses a generation a decision cannot be compared against -- a known decision generation met with
    an unknown state generation (:data:`_GENERATION_UNKNOWN`: a lost generation mark, an unreadable
    generation record) -- while a decision itself taken over an unknown generation commits on the pair
    and the request record and clears the loss with its own mark, and the commit verifies the mint it
    published against the state it read before it: a settlement that landed during the mint, another
    pass's request record, or a minted token a settlement record already names (a non-holder repair
    that read the fresh token and completed) decides whether the mint is withdrawn -- the record it
    displaced restored, or a mint that replaced nothing marked refused and withdrawn -- or stands. A
    record that cannot be read at that instant answers
    every question of the decision the same way (a boot over it defers, spawning nothing, until the
    record is readable or gone: an unreadable settlement record, or an unreadable, un-unlinkable
    marker over a newer outstanding request, holds the boot at settled-but-owed for as long as it
    stays unreadable). A deferral's verdict is confirmed by a second snapshot taken after it, and
    re-taken while it changes (at most three), so a settlement that landed between the two decides the
    boot instead of the older observation; a spawn is confirmed by its commit instead. Three
    snapshots of which no two in a row agree, or a commit the state moved under (the loop allows at
    most one commit attempt), defer the boot (settled-but-owed, nothing spawned) rather than spawn
    unconfirmed. A plain settled stamp of
    this installation naming this revision returns ``{"ok": True}``.
    A settled stamp that cannot be read is reported (its ``OSError``, as the unusable-cache contract
    asks) as ``{"ok": False, "error": ..., "owed": True}``, after an empty marker has been scoped
    (which the earlier step raised before): the boot retries on a later start all the same.
    Its lock sections (the marker scoping, an empty request record's scoping, and an exceptional
    withdrawal inside one) draw on one :data:`_STATE_LOCK_WAIT` budget, requested: each asks for at
    most what is left of it, while the lock helper floors every wait it is asked for at one second, so
    a step that waits on a held lock takes that floor per wait -- its elapsed time can outlast the
    budget it asked for.
    An outstanding provisioning request (:func:`_provisioning_requested`: a pass that took provisioning
    over and has not settled) supersedes either record -- a repair-settled marker or a settled stamp,
    even one that could not be unlinked -- so the step falls through to the installer. An owed start
    outside the backoff starts one detached installer.

    This installation's identity is read as unknown (None) when it cannot be read or is empty: an
    unknown identity confirms no settled stamp as this revision's (so a stamp alone never settles it)
    and rules no record out as another revision's -- the undecided question and the request question
    match every record of this installation, and a repair-settled marker naming any revision defers
    the boot here (:func:`_record_revision_matches`, :func:`_provisioning_requested`). Readability of
    the request record alone does not resolve an undecided flag either: a flag naming the request
    record's inode, modification time and size still stands while that record is the one that is
    there (:func:`_undecided_holds`)."""
    import time

    from pm.environments import dependency_home_root
    from pm.plugins_state import dependency_homes
    try:
        if all(fetch_policy(home) == "denied" for home in dependency_homes()):
            return {"ok": True, "skipped": "lazy-installs-disabled"}
        if _repair_tail_owed():
            return {"ok": True, "owed": True}
        root = Path(dependency_home_root())
        identity = _current_identity()  # None: this installation's identity cannot be read (unknown)
        marker = _state(root, "repair-settled")
        deadline = time.monotonic() + _STATE_LOCK_WAIT  # this step's whole lock budget

        def wait_left() -> float:
            return max(0.0, deadline - time.monotonic())

        # The empty-marker scoping is decided from a first read of the settlement records; the decision
        # itself reads them again once, after the scoping.
        peek = _read_settlements(root)
        peek_text = peek["repair-settled"]
        # An unreadable marker decides nothing here either: the undecided flag below is asked.
        peek_repair, _peek_extras = _split_record(peek_text if isinstance(peek_text, str) else None)
        if peek_repair == "" and isinstance(peek_text, str) and identity:
            # The marker's text as a reader may read it: complete, or the empty record a publisher that
            # died inside its exclusive create left behind (:func:`_record_read`). A marker whose
            # contents cannot be classified now is left for a later start to scope.
            try:
                peek_reading, peek_live = _record_read(marker, peek_text)
            except _RECORD_UNREADABLE:
                peek_reading, peek_live = None, False
            if not peek_live and peek_reading is not None:
                # Scope an empty marker to this readable revision before anything reads it: a marker
                # that carries an undecided flag is read as undecided below, and would otherwise keep
                # naming no revision and defer every later one. The scoping rebuilds the record from
                # its reading, so a publication still in progress is not one of them
                # (:func:`_record_complete` is false, its claim held: an exclusive create's inode
                # stands at the path empty -- or holding a prefix of its text -- until its write ends,
                # and the record that publisher is writing, which may name a provisioning request, is
                # not replaced by text rebuilt from an empty read of it). An abandoned empty record --
                # the unsigned bytes a legacy writer left, or the inode of a publisher that died -- is
                # scoped like a marker that names no revision, so it stops matching every revision
                # (:func:`_record_read`). The re-read and the replacement run in the machine-lock
                # section every settlement writer takes, so a marker a
                # lock holder published since the snapshot is not overwritten; a lock that cannot be
                # taken leaves the empty marker (which matches every revision all the same) for a later
                # start.
                try:
                    with _settle_lock(wait_left()) as locked:
                        if locked:
                            scoped = _read_settlements(root)["repair-settled"]
                            try:
                                scoped_reading, scoped_live = _record_read(
                                    marker, scoped if isinstance(scoped, str) else None)
                            except _RECORD_UNREADABLE:  # cannot be classified now: a later start scopes it
                                scoped_reading, scoped_live = None, False
                            if scoped_reading is not None and not scoped_live:
                                scoped_repair, scoped_extras = _split_record(scoped_reading)
                                if scoped_repair == "":
                                    _write_atomic(marker, _marker_text(identity, _consumed_of(scoped_extras),
                                                                       undecided=_undecided_of(scoped_extras)))
                                    _bump_generation(marker)  # every transition of the records is announced
                except OSError:  # an unwritable cache keeps the empty marker matching any revision
                    logger.debug("default plugins: could not scope the repair-settled marker", exc_info=True)
        # A decision is taken from an evidence snapshot -- the provisioning-request record read first,
        # then the settlement records, then the request record once more -- and confirmed by a second
        # snapshot taken after it: the two reads of the request are the snapshot's request generation
        # (:func:`_snapshot_request`), so a snapshot whose request record changed while its records
        # were read (a pass minted a newer request, or a settlement retired this one, in between) is
        # judged only against the request those records answer, and is taken again when they answer
        # neither. At most three: the first verdict and the one that confirms it, re-taken while it
        # changes.
        mixed: dict = {"request": "two-generations"}  # a snapshot whose request record changed under it

        def decision() -> tuple[Optional[dict], Optional[str], dict]:
            """This step's verdict from one snapshot (None when the boot has to provision), the *mixed*
            marker when the snapshot is torn (two request generations its records answer neither, or
            settlement records that changed while the snapshot read them), the state's generation when
            the snapshot began (:func:`_generation`) and the settlement pair it read -- a
            :class:`_Snapshot` carrying the request generation the records were judged against: the
            authority a spawn decided here is committed at and against
            (:func:`_mint_request_and_unlink_settlement`)."""
            at_generation = _generation(root)  # read before anything this decision judges
            request = _read_request(root)
            records = _read_settlements(root)
            if not _settlements_held(root, records):
                # The pair is read in two collects, so a record that landed -- or was removed -- between
                # the two reads of it (the stamp's and the marker's) leaves the snapshot torn: an absent
                # -> minted -> answered -> retired request in between leaves both collects empty, and
                # the snapshot would authorise a spawn over a completed repair (settlement records are
                # read again in the opposite order: :func:`_settlements_held`). A settle that lands
                # after the last collect is the commit's to catch (:func:`_mint_request_and_unlink_settlement`).
                return mixed, at_generation, records
            judged = _snapshot_request(root, request, _read_request(root), records)
            if judged is None:  # two request generations: this snapshot authorises nothing
                return mixed, at_generation, records
            request = judged
            snapshot = _Snapshot(records, _request_generation(request))
            stamp = records["settled"]
            if isinstance(stamp, OSError):  # an unreadable stamp's error is reported (the unusable-cache contract)
                raise stamp
            # A stamp whose bytes are not UTF-8 decides nothing here; the undecided flag below is asked.
            settled, owed, _consumed, _undecided = _read_settled(stamp if isinstance(stamp, str) else None)
            marker_text = records["repair-settled"]
            # An unreadable marker decides nothing here either: the undecided flag below is asked.
            repair, _extras = _split_record(marker_text if isinstance(marker_text, str) else None)
            if _undecided_standing(root, identity, records):
                # A settlement that could not name the request it supersedes (an unreadable record it
                # could not remove), while that same record is still there: the request's precedence is
                # undecided, so the deferral stands. A settlement record whose own contents cannot be
                # read leaves the question unanswered as well: the boot defers over it --
                # settled-but-owed, spawning nothing -- until the record is readable or gone. A record a
                # publisher is writing right now (:class:`_LiveText`) is unknown too: it defers.
                return {"ok": True, "owed": True}, at_generation, snapshot
            if not _provisioning_requested(root, identity, records, wait=wait_left(), request=request):
                # an outstanding request supersedes either record
                if settled is not None and settled == identity:
                    return ({"ok": True, "owed": True} if owed else {"ok": True}), at_generation, snapshot
                if repair is not None and _record_revision_matches(repair, identity):
                    return {"ok": True, "owed": True}, at_generation, snapshot
            return None, at_generation, snapshot

        verdicts: list[Optional[dict]] = []
        for _ in range(3):
            verdict, at_generation, records = decision()
            if verdict is mixed:  # the request record changed under the snapshot: take another
                verdicts.clear()
                continue
            if not (verdicts and verdicts[-1] == verdict):
                verdicts.append(verdict)
                continue
            if verdict is not None:  # two agreeing deferrals: this is the boot's verdict
                return verdict
            # Owed, twice over: the spawn is committed under the machine lock at this decision's
            # authority -- the generation it was taken at and the settlement pair it read
            # (:func:`_mint_request_and_unlink_settlement`). A settlement, request or removal that
            # moved since -- or is in flight -- makes the commit refuse (None): the obligation the
            # mint replaced stands again (the mint keeps it: :func:`_preserve_request`), a mint that
            # replaced nothing is marked refused (:data:`_REQUEST_REFUSED`) where it cannot be
            # withdrawn, no settlement record is removed, and the decision is taken again. The
            # commit is a conditional publication verified after its mint; no finite sequence of
            # collects is relied on for it (B19.2), and the loop allows it at most one attempt
            # (B20.1/B20.2). A decision taken over an unknown generation (a lost generation mark)
            # is committed the same way: the pair and the request record are its authority there and
            # the commit's own mark clears the loss (:func:`_commit_conditional_spawn`).
            spawned = spawn_install(at_generation=at_generation, expected_records=records)
            if spawned is not None:
                return {"ok": True, "spawned": spawned, "owed": True}
            verdicts.clear()  # the state moved since the decision: it is taken again
        # three snapshots, no two in a row agreeing (or the state moving under every commit): defers
        return {"ok": True, "owed": True}
    except (OSError, ValueError) as exc:  # unreadable profiles dir, failed spawn: still owed, retried next boot
        return {"ok": False, "error": str(exc), "owed": True}


if __name__ == "__main__":
    sys.exit(_run_child())
