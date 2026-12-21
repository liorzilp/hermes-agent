"""Behavioral tests for the state-holder and repair-admission authority."""

import os
from types import SimpleNamespace

import pytest

from persistence.sqlite._state import holders as holders_module


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("identity", ["alias", "different-inode", "different-device"])
def test_foreign_holder_uses_device_and_inode_not_path(
    tmp_path, monkeypatch, identity
):
    """Descriptor identity is authoritative even when /proc spells another path."""
    db_path = tmp_path / "state.db"
    db_path.touch()
    alias_path = tmp_path / "namespace-alias" / "state.db" if identity == "alias" else db_path

    proc_root = tmp_path / "proc"
    for pid in (111, 222):
        (proc_root / str(pid) / "fd").mkdir(parents=True)
    os.symlink(db_path, proc_root / "222" / "fd" / "3")

    # Keep the /proc projection local: patching os globally also intercepts
    # pytest's home guard and pathlib while they inspect these same symlinks.
    projected_os = SimpleNamespace(**vars(os))
    projected_os.getpid = lambda: 111
    monkeypatch.setattr(holders_module, "os", projected_os)
    real_listdir = os.listdir

    def _listdir(path):
        if isinstance(path, str):
            path = path.replace("/proc", str(proc_root))
        return real_listdir(path)

    monkeypatch.setattr(holders_module.os, "listdir", _listdir)

    def _readlink(path):
        if path == "/proc/222/fd/3":
            return str(alias_path)
        return os.readlink(path.replace("/proc", str(proc_root)))

    monkeypatch.setattr(holders_module.os, "readlink", _readlink)
    real_stat = os.stat

    def _stat(path, *args, **kwargs):
        mapped = str(path).replace("/proc", str(proc_root))
        result = real_stat(mapped, *args, **kwargs)
        if str(path) == "/proc/222/fd/3" and identity != "alias":
            values = list(result)
            values[1 if identity == "different-inode" else 2] += 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(holders_module.os, "stat", _stat)

    assert holders_module.foreign_state_db_holders(db_path) == (
        [(222, str(alias_path))] if identity == "alias" else []
    )


@pytest.mark.platforms("macos")
def test_psutil_scan_never_stats_the_open_file_paths_it_inspects(
    tmp_path, monkeypatch
):
    """The psutil holder scan must stay lexical: no stat of inspected paths.

    libproc reports kernel-resolved vnode paths, so a realpath() there
    resolves nothing and only stats every ancestor of every open file on
    the system. On a developer machine those stats land on the REAL hermes
    home (the live gateway's state.db, bridge browser profiles) - exactly
    what the home-io guard refuses - and the scan collapses into
    "open-file scan failed", deferring every structural maintenance: the
    standing macOS persistence census failure (2026-12). The comparison
    against `watched` must be lexical, so a stat of an inspected path must
    never happen at all.
    """
    db_path = tmp_path / "state.db"
    db_path.touch()
    inspected = str(tmp_path / "foreign-open-file.pma")
    # The sentinel is the property itself - independent of any guard: the
    # scan may not stat (or lstat/readlink) a path it merely inspects.
    def _sentinel(fn, name):
        def wrapper(path, *args, **kwargs):
            if os.fspath(path) == inspected:
                raise AssertionError(
                    f"holder scan stat'd an inspected open-file path via os.{name}"
                )
            return fn(path, *args, **kwargs)

        wrapper.__name__ = name
        return wrapper

    monkeypatch.setattr(holders_module.os, "stat", _sentinel(os.stat, "stat"))
    monkeypatch.setattr(holders_module.os, "lstat", _sentinel(os.lstat, "lstat"))
    monkeypatch.setattr(holders_module.os, "readlink", _sentinel(os.readlink, "readlink"))
    fake_process = SimpleNamespace(
        info={
            "pid": os.getpid() + 1,
            "open_files": [SimpleNamespace(path=inspected)],
        }
    )
    monkeypatch.setattr(
        holders_module,
        "psutil",
        SimpleNamespace(process_iter=lambda fields: [fake_process]),
    )

    assert holders_module.foreign_state_db_holders(db_path) == []


def test_windows_restart_manager_scan_sizes_then_excludes_self(monkeypatch, tmp_path):
    """The rstrtmgr lane sizes on ERROR_MORE_DATA, drops our own pid, and fails closed."""
    import ctypes

    db_path = tmp_path / "state.db"
    db_path.touch()
    (tmp_path / "state.db-wal").touch()
    calls = []

    class _Fn:
        def __init__(self, impl):
            self.impl = impl

        def __call__(self, *args):
            return self.impl(*args)

    def start(session, _flags, _key):
        session._obj.value = 7
        return 0

    def register(_session, count, names, *_rest):
        calls.append(("register", count, sorted(names)))
        return 0

    def get_list(_session, needed, count, apps, _reasons):
        needed._obj.value = 2
        if apps is None:
            return 234  # ERROR_MORE_DATA: sizing call
        apps[0].process.pid = os.getpid()
        apps[1].process.pid = 4242
        count._obj.value = 2
        return 0

    class _Api:
        RmStartSession = _Fn(start)
        RmRegisterResources = _Fn(register)
        RmGetList = _Fn(get_list)
        RmEndSession = _Fn(lambda _session: calls.append("end") or 0)

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: _Api(), raising=False)

    holders = holders_module._windows_restart_manager_holders(db_path)

    assert [pid for pid, _ in holders] == [4242]
    assert calls[0] == ("register", 2, sorted(str(p) for p in (db_path, tmp_path / "state.db-wal")))
    assert calls[-1] == "end"

    _Api.RmStartSession = _Fn(lambda *_args: 5)
    with pytest.raises(OSError):
        holders_module._windows_restart_manager_holders(db_path)
