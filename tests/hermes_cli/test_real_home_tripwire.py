"""Real-home guards are exercised against disposable protected roots only."""
from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import textwrap

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def protected_home(tmp_path, monkeypatch):
    from tests import conftest

    root = tmp_path / "protected"
    root.mkdir()
    (root / "file.txt").write_text("unchanged", encoding="utf-8")
    (root / "empty").mkdir()
    monkeypatch.setattr(conftest, "_REAL_HERMES_ROOT_CANDIDATES", [root])
    yield root
    # Restore access before tmp_path/pytest cleanup even when an assertion fails.
    monkeypatch.setattr(conftest, "_REAL_HERMES_ROOT_CANDIDATES", [])


def _open_close(path):
    with open(path, encoding="utf-8"):
        pass


def _io_open_close(path):
    # io.open is a separate guarded entry point from builtins.open (HomeIOGuard wraps both);
    # bare `open` would only re-exercise the builtin-open case above.
    with io.open(path, encoding="utf-8"):  # noqa: UP020 — exercise io.open separately
        pass


def _os_open_close(path):
    descriptor = os.open(path, os.O_RDONLY)
    os.close(descriptor)


_OPERATIONS = {
    "builtin-open": _open_close,
    "io-open": _io_open_close,
    "os-open": _os_open_close,
    "read-text": lambda path: path.read_text(encoding="utf-8"),
    "write-text": lambda path: path.write_text("changed", encoding="utf-8"),
    "read-bytes": lambda path: path.read_bytes(),
    "write-bytes": lambda path: path.write_bytes(b"changed"),
    "stat": lambda path: path.stat(),
    "lstat": lambda path: path.lstat(),
    "unlink": lambda path: path.unlink(),
    "remove": lambda path: os.remove(path),
    "rename-out": lambda path: path.rename(path.parent.parent / "moved.txt"),
    "replace-out": lambda path: path.replace(path.parent.parent / "replaced.txt"),
    "mkdir": lambda path: (path.parent / "new").mkdir(),
    "makedirs": lambda path: os.makedirs(path.parent / "deep" / "child"),
    "rmdir": lambda path: (path.parent / "empty").rmdir(),
    "rmtree": lambda path: shutil.rmtree(path.parent),
    "listdir": lambda path: os.listdir(path.parent),
    "scandir": lambda path: list(os.scandir(path.parent)),
    "sqlite": lambda path: sqlite3.connect(path.parent / "state.db").close(),
}


@pytest.mark.parametrize("operation", _OPERATIONS, ids=_OPERATIONS)
def test_io_guard_denies_protected_roots_before_mutation(protected_home, operation):
    with pytest.raises((AssertionError, pytest.fail.Exception), match="REAL hermes home"):
        _OPERATIONS[operation](protected_home / "file.txt")


@pytest.mark.platforms("macos")
def test_foreign_holder_scan_is_system_inspection_not_home_io(tmp_path, monkeypatch):
    """The holder scan must complete even when a foreign process holds a guarded file.

    psutil's open_files() existence filter stats every kernel-reported path of
    every process, so a foreign process holding a file under the guarded home
    makes the scan's own inspection the thing being refused - the macOS shape
    of the /proc descriptor inspection the guard already exempts. Refusing it
    defers every structural maintenance (repairs, FTS rebuilds, vacuum) on any
    machine whose real home has live open files, which is the standing macOS
    persistence census failure (2026-12).
    """
    import time

    import psutil

    from persistence.sqlite._state import holders as holders_module
    from tests import conftest

    root = tmp_path / "protected"
    root.mkdir()
    held = root / "held-open.pma"
    held.write_bytes(b"probe")
    holder = subprocess.Popen(
        [sys.executable, "-c", f"import time; f = open({str(held)!r}, 'rb'); time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10.0
        while True:
            try:
                open_paths = {o.path for o in psutil.Process(holder.pid).open_files()}
            except psutil.Error:
                open_paths = set()
            if str(held) in open_paths:
                break
            if time.monotonic() > deadline:
                pytest.fail("probe subprocess never opened the held file")
            time.sleep(0.05)
        monkeypatch.setattr(conftest, "_REAL_HERMES_ROOT_CANDIDATES", [root])
        db_path = tmp_path / "state.db"
        db_path.touch()
        holders = holders_module.foreign_state_db_holders(db_path)
        assert not any(pid == -1 for pid, _ in holders)
    finally:
        holder.terminate()
        holder.wait(timeout=30)


def test_rename_cannot_overwrite_a_protected_destination(protected_home, tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("external", encoding="utf-8")
    with pytest.raises((AssertionError, pytest.fail.Exception), match="REAL hermes home"):
        source.replace(protected_home / "file.txt")
    assert source.read_text(encoding="utf-8") == "external"


def test_installed_desktop_app_can_be_read_but_never_changed(tmp_path, monkeypatch):
    from tests import conftest

    app = tmp_path / "Applications" / "Hermes.app"
    (app / "Contents").mkdir(parents=True)
    plist = app / "Contents" / "Info.plist"
    plist.write_text("unchanged", encoding="utf-8")
    replacement = tmp_path / "Hermes.app.new"
    replacement.mkdir()
    changes = [lambda: shutil.rmtree(app), plist.unlink, lambda: replacement.replace(app),
               lambda: plist.write_text("clobbered", encoding="utf-8")]
    try:  # Windows without Developer Mode cannot create symlinks
        (tmp_path / "linked").symlink_to(app.parent, target_is_directory=True)
        changes.append(lambda: shutil.rmtree(tmp_path / "linked" / "Hermes.app"))
    except OSError:
        pass
    monkeypatch.setattr(conftest, "_REAL_INSTALLED_GUI_APPS", [os.path.normcase(os.path.realpath(app))])
    assert plist.read_text(encoding="utf-8") == "unchanged"
    for change in changes:
        with pytest.raises(pytest.fail.Exception, match="REAL installed Hermes desktop app"):
            change()
    assert plist.read_text(encoding="utf-8") == "unchanged"


def test_unprotected_paths_and_open_descriptors_still_work(protected_home, tmp_path):
    target = tmp_path / "allowed" / "file.txt"
    target.parent.mkdir()
    target.write_text("ok", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == "ok"
    fd = os.open(target, os.O_RDONLY)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        assert stream.read() == "ok"
    moved = target.replace(target.with_name("moved.txt"))
    assert list(moved.parent.iterdir()) == [moved]
    moved.unlink()
    moved.parent.rmdir()
    connection = sqlite3.connect(tmp_path / "allowed.db")
    connection.close()


@pytest.mark.allow_real_home_io
def test_explicit_opt_out_allows_only_the_disposable_canary(protected_home):
    target = protected_home / "file.txt"
    target.write_text("opted out", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == "opted out"


def test_close_keeps_a_reused_descriptors_new_owner(tmp_path, monkeypatch):
    from tests.home_io_guard import HomeIOGuard

    first, second = tmp_path / "first", tmp_path / "second"
    first.touch()
    second.touch()
    original_close = os.close
    reopened = []

    def close_and_reopen(fd):
        original_close(fd)
        reopened.append(os.open(second, os.O_RDONLY))

    guard = HomeIOGuard(list)
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(os, "close", close_and_reopen)
            guard.install(patcher)
            fd = os.open(first, os.O_RDONLY)
            os.close(fd)
            assert reopened == [fd], "the test must exercise descriptor reuse"
            assert guard.directories[fd] == second
    finally:
        for fd in reopened:
            original_close(fd)


def test_path_metadata_exemption_tracks_path_changes(protected_home, monkeypatch):
    from tests.home_io_guard import HomeIOGuard

    target = protected_home / "file.txt"
    guard = HomeIOGuard(lambda: [protected_home])
    monkeypatch.setenv("PATH", str(protected_home))
    guard.check(target, metadata=True)  # executable lookup, not a state read
    monkeypatch.setenv("PATH", str(protected_home.parent))
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(target, metadata=True)


def test_relative_path_metadata_exemption_tracks_working_directory(protected_home, tmp_path, monkeypatch):
    from tests.home_io_guard import HomeIOGuard

    target = protected_home / "file.txt"
    guard = HomeIOGuard(lambda: [protected_home])
    other = tmp_path / "other"
    other.mkdir()
    (other / "nested").mkdir()
    monkeypatch.setenv("PATH", "../protected")
    monkeypatch.chdir(other)
    guard.check(target, metadata=True)
    monkeypatch.chdir(other / "nested")
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(target, metadata=True)


def test_resolving_a_path_entry_under_the_home_is_command_lookup(protected_home, monkeypatch):
    """Command resolution realpath()s a PATH entry under the home (``~/.hermes/tools/<tool>``)
    to tell Hermes-managed bin dirs apart; that lstats the entry and each of its ancestors."""
    from tests.home_io_guard import HomeIOGuard

    entry = protected_home / "tools" / "npm" / "bin"
    guard = HomeIOGuard(lambda: [protected_home])
    monkeypatch.setenv("PATH", str(entry))
    guard.check(entry, metadata=True)
    guard.check(entry.parent, metadata=True)
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(protected_home / "tools" / "other", metadata=True)
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(entry.parent, metadata=False)


def test_checkout_inside_a_guarded_root_is_not_hermes_state():
    """The default install checks the repo out INSIDE the home (install.sh:
    INSTALL_DIR=$HERMES_HOME/hermes-agent): the checkout, its .venv and test
    data are exempt even when the guarded root contains them; siblings under
    that root are still refused."""
    from tests.home_io_guard import HomeIOGuard

    guard = HomeIOGuard(lambda: [PROJECT_ROOT.parent])
    guard.check(PROJECT_ROOT / "tests" / "home_io_guard.py")
    guard.check(PROJECT_ROOT / ".venv" / "bin" / "python", metadata=True)
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(PROJECT_ROOT.parent / "config.yaml")


@pytest.mark.parametrize("kind", ["environments", "test-environment"])
def test_pm_generation_dir_around_the_running_venv_is_the_interpreter(tmp_path, kind):
    """scripts/run_tests.sh runs ``<home>/installs/<key>/<kind>/<gen>/venv`` with HOME pointed at the
    run's fake home, so that venv sits under the guarded root. `hermes update` probes
    ``<venv>/../hermes_cli/main.py`` (update_owning_install) and must not trip the guard."""
    from tests.home_io_guard import _pm_generation_dirs

    generation = tmp_path / ".hermes" / "installs" / "0123456789abcdef" / kind / "gen-1"
    venv = generation / "venv"
    venv.mkdir(parents=True)
    assert _pm_generation_dirs([venv]) == {generation.resolve()}
    # Only a generation venv: a checkout's .venv or a venv elsewhere adds nothing new.
    assert _pm_generation_dirs([tmp_path / "checkout" / ".venv", tmp_path / "other" / "venv"]) == set()


def test_linked_worktree_git_dirs_honor_only_worktrees_area_pointers(tmp_path):
    """A linked worktree's ``gitdir:`` pointer is honored only when it resolves
    inside a ``.git/worktrees/`` area: a corrupt or hostile pointer naming an
    arbitrary tree must add nothing, or it would exempt that tree from the
    guard's roots."""
    from tests.home_io_guard import _linked_worktree_git_dirs

    def checkout_with(line):
        checkout = tmp_path / f"checkout-{len(list(tmp_path.iterdir()))}"
        checkout.mkdir()
        (checkout / ".git").write_text(line, encoding="utf-8")
        return checkout

    worktrees = tmp_path / "main-repo" / ".git" / "worktrees"
    worktrees.mkdir(parents=True)
    absolute_target = worktrees / "wt-1"
    absolute_target.mkdir()
    assert _linked_worktree_git_dirs(checkout_with(f"gitdir: {absolute_target}\n")) == {
        absolute_target.resolve()}

    nested_target = tmp_path / "nested-repo" / ".git" / "worktrees" / "wt-2"
    nested_target.mkdir(parents=True)
    relative = checkout_with("gitdir: ../nested-repo/.git/worktrees/wt-2\n")
    assert _linked_worktree_git_dirs(relative) == {nested_target.resolve()}

    hostile_tree = tmp_path / "innocent-tree"
    hostile_tree.mkdir()
    hostile = checkout_with(f"gitdir: {hostile_tree}\n")
    assert _linked_worktree_git_dirs(hostile) == set(), \
        "a gitdir: pointer outside a .git/worktrees area exempted an arbitrary tree"

    main_checkout = tmp_path / "main-checkout"
    main_checkout.mkdir()
    (main_checkout / ".git").mkdir()
    assert _linked_worktree_git_dirs(main_checkout) == set()

    plain_export = tmp_path / "plain-export"
    plain_export.mkdir()
    assert _linked_worktree_git_dirs(plain_export) == set()


def test_holder_scan_exemption_fires_only_at_a_refusal(protected_home, tmp_path, monkeypatch):
    """The foreign-holder-scan exemption exempts the refusal, not every guarded
    check made while a scan runs: a metadata check the guard would allow never
    consults the stack walk, while the scan's own stat of a guarded path stays
    exempt and a write against it stays refused."""
    from tests import home_io_guard
    from tests.home_io_guard import HomeIOGuard

    target = protected_home / "file.txt"
    outside = tmp_path / "outside.txt"
    outside.write_text("ok", encoding="utf-8")
    guard = HomeIOGuard(lambda: [protected_home])

    walks = []
    real_walk = home_io_guard._in_foreign_holder_scan

    def counting():
        walks.append(True)
        return real_walk()

    monkeypatch.setattr(home_io_guard, "_in_foreign_holder_scan", counting)
    guard.check(outside, metadata=True)  # an allowed check pays no stack walk
    assert walks == [], "the stack walk ran for a check the guard would allow"

    monkeypatch.setattr(home_io_guard, "_in_foreign_holder_scan", lambda: True)
    guard.check(target, metadata=True)  # the scan's own stat of a guarded path: exempt
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(target, metadata=False)  # writes are never exempt, scan or not
    monkeypatch.setattr(home_io_guard, "_in_foreign_holder_scan", lambda: False)
    with pytest.raises(AssertionError, match="REAL hermes home"):
        guard.check(target, metadata=True)  # control: the same stat outside a scan


def test_hermes_exported_scratch_tmp_is_not_the_test_temp_root(tmp_path):
    """A Hermes-launched shell hands pytest TMPDIR=<home>/cache/scratch (tagged by
    HERMES_SCRATCH_DIR). With that home guarded, honoring it would put the session
    sandbox, basetemp and every tempfile default inside the guarded root; the
    conftest must drop Hermes' own export before anything allocates temp space."""
    home = tmp_path / "home"
    scratch = home / "cache" / "scratch"
    scratch.mkdir(parents=True)
    probe = tmp_path / "test_probe.py"
    probe.write_text(textwrap.dedent(f"""
        import tempfile
        from pathlib import Path

        def test_temp_root_is_outside_the_honored_home():
            home = Path({str(home)!r}).resolve()
            assert not Path(tempfile.gettempdir()).resolve().is_relative_to(home)
            with tempfile.TemporaryDirectory() as made:
                assert not Path(made).resolve().is_relative_to(home)
        """), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMPDIR", "TMP", "TEMP", "HERMES_SCRATCH_DIR", "HERMES_TEST_SANDBOX_HOME")}
    env.update(HERMES_HOME=str(home), TMPDIR=str(scratch), HERMES_SCRATCH_DIR=str(scratch))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-p", "no:cacheprovider", "-q", str(probe)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_a_hermes_rooted_pythonpath_entry_is_hermes_owned(tmp_path):
    """Ownership is by provenance: an entry under a guarded Hermes root is Hermes', one outside it is the
    developer's, and this checkout is never Hermes' even when the default install put it under the home."""
    from tests.conftest import PROJECT_ROOT, _hermes_exported_pythonpath

    home = tmp_path / "home"
    install = home / "installs" / "0123456789abcdef" / "hermes-agent"
    install.mkdir(parents=True)
    developer = tmp_path / "developer" / "lib"
    developer.mkdir(parents=True)
    entries = [str(install), str(developer), str(PROJECT_ROOT)]
    assert _hermes_exported_pythonpath(entries, [home]) == [str(install)]
    assert _hermes_exported_pythonpath(entries, []) == []


def test_the_guarded_root_itself_stays_on_pythonpath(tmp_path):
    """``scripts/run_tests.sh`` exports ``PYTHONPATH=~/.hermes`` with ``PYTEST_PLUGINS=pytest_live_guard``
    when the developer has that guard; a child pytest of any test inherits both and must still import it."""
    from tests.conftest import _hermes_exported_pythonpath

    home = tmp_path / "home"
    home.mkdir()
    assert _hermes_exported_pythonpath([str(home)], [home]) == []


def test_hermes_exported_pythonpath_is_not_the_test_search_path(tmp_path):
    """A Hermes-hosted shell exports its own install on PYTHONPATH so its interpreter can import the
    installed copy. Handed to pytest, those entries shadow the checkout for every child of a test and put
    reads of the guarded home on the import path, where the tripwire's ``TEST BUG: file I/O against the REAL
    hermes home`` reads as a product bug. The conftest drops Hermes' entries and keeps the developer's."""
    home = tmp_path / "home"
    install = home / "installs" / "0123456789abcdef" / "hermes-agent"
    install.mkdir(parents=True)
    developer = tmp_path / "developer" / "lib"
    developer.mkdir(parents=True)
    probe = tmp_path / "test_probe.py"
    probe.write_text(textwrap.dedent(f"""
        import os
        import sys

        def test_only_the_developer_entry_survives():
            assert {str(install)!r} not in os.environ.get("PYTHONPATH", "").split(os.pathsep)
            assert {str(developer)!r} in os.environ.get("PYTHONPATH", "").split(os.pathsep)
            assert {str(install)!r} not in sys.path
        """), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    # Append, don't replace: the runner may export ``~/.hermes`` for the PYTEST_PLUGINS env keeps.
    inherited = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    env.update(HERMES_HOME=str(home), PYTHONPATH=os.pathsep.join([str(install), str(developer), *inherited]))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-p", "no:cacheprovider", "-q", str(probe)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "dropped Hermes-owned PYTHONPATH entries" in result.stdout
