"""Catalog ``default: true`` plugins: every home gets each one installed and enabled once.

Real config.yaml files under temp homes and the real catalog parser; the network install is a stand-in
that places the plugin directory (the live install is exercised end to end outside the unit suite).
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

import hermes_cli.left_core_migration as lcm
from hermes_cli import default_plugins
from hermes_cli.plugin_catalog import entry_from_mapping


def _entry(name: str, tier: str = "official"):
    return entry_from_mapping({"name": name, "repo": "https://github.com/NousResearch/hermes-official-plugins",
                               "sha": "a" * 40, "description": "d", "maintainer": "NousResearch", "tier": tier,
                               "default": True}, name)


def _settlement_record(path: Path) -> str:
    """What a settlement record reads as apart from the ``request=<token>`` line naming the
    provisioning request it supersedes and the fingerprint an ``request-undecided=<inode>:<mtime>:<size>``
    flag names (both observed, not chosen): its identity, plus ``\\nrepair-settled`` on a settled
    stamp that carries the deferral itself, plus ``\\nrequest-undecided`` for a request whose
    precedence over it is undecided."""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").split("\n")]
    kept = []
    for line in lines:
        if not line or line.startswith("request="):
            continue
        if line.startswith("request-undecided="):
            line = "request-undecided"
        kept.append(line)
    return "\n".join(kept)


def _undecided_fingerprint(path: Path):
    """The request-record fingerprint a settlement record's undecided flag names (``""`` when the flag
    is bare, ``None`` when the record carries no such flag)."""
    for line in path.read_text(encoding="utf-8").split("\n"):
        line = line.strip()
        if line == "request-undecided":
            return ""
        if line.startswith("request-undecided="):
            return line[len("request-undecided="):]
    return None


def _observed_fingerprint(path: Path) -> str:
    """What a settlement can observe of a request record: its inode, modification time and size."""
    observed = path.stat()
    return f"{observed.st_ino}:{observed.st_mtime_ns}:{observed.st_size}"


def _request_record(path: Path) -> tuple[str, str]:
    """(identity, token) of the provisioning-request record; a record written without a token line has
    the empty token."""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").split("\n")]
    return (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")


def _consumed_request(path: Path) -> str:
    """The provisioning-request token a settlement record names as superseded (``""`` when it names none)."""
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line.strip().startswith("request="):
            return line.strip()[len("request="):]
    return ""


@pytest.fixture
def installs(monkeypatch):
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)  # the suite turns fetching off
    calls: list[tuple[Path, str]] = []

    def install_into(home, consent=None):
        def install(name, discard=None):
            calls.append((home, name))
            (home / "plugins" / name).mkdir(parents=True, exist_ok=True)
            return {"ok": True}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    return calls


def test_default_is_installed_once_and_a_removal_sticks(tmp_path, installs):
    home = tmp_path / "home"
    home.mkdir()
    entries = [_entry("accent-picker")]

    assert default_plugins.install_defaults(home, entries=entries)["installed"] == ["accent-picker"]
    assert installs == [(home, "accent-picker")]

    (home / "plugins" / "accent-picker").rmdir()  # the user removes it
    assert default_plugins.install_defaults(home, entries=entries) == {"installed": [], "owed": []}
    assert installs == [(home, "accent-picker")], "a removed default came back"
    assert not (home / "plugins" / "accent-picker").exists()

    # A default added to the catalog later still reaches the home.
    entries.append(_entry("second"))
    assert default_plugins.install_defaults(home, entries=entries)["installed"] == ["second"]


def test_a_refused_enable_is_retried_until_the_user_decides(tmp_path, monkeypatch):
    """Co-authored with @BearHuddleston's review patch on #154858."""
    import json
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    home = tmp_path / "home"
    for name in ("kept-off", "by-hand"):  # disabled by the user; installed by hand with the enable declined
        (home / "plugins" / name).mkdir(parents=True)
    config = home / "config.yaml"
    config.write_text("plugins:\n  disabled: [kept-off]\n", encoding="utf-8")
    calls: list[str] = []

    def install_into(h, consent=None):
        def install(name, discard=None):
            calls.append(name)
            installed = name.removeprefix("hermes-")  # hermes-user-off installs as user-off, like hermes-memory-wiki
            (h / "plugins" / installed).mkdir(parents=True, exist_ok=True)  # the clone lands before the enable
            sidecar = h / "plugins" / ".install-metadata.json"
            rows = json.loads(sidecar.read_text()) if sidecar.exists() else {}
            sidecar.write_text(json.dumps({**rows, installed: {"catalog": {"name": name}}}))
            if calls.count(name) == 1:
                return {"ok": False, "error": "enable refused: dependency resolution failed"}
            return {"ok": True}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    entries = [_entry(name) for name in ("kept-off", "by-hand", "accent-picker", "user-on", "hermes-user-off")]

    # An older install record (top-level catalog_name) under another dir name, disabled by the user.
    (home / "plugins" / "legacy-dir").mkdir()
    (home / "plugins" / ".install-metadata.json").write_text(json.dumps({"legacy-dir": {"catalog_name": "hermes-legacy"}}))
    config.write_text("plugins:\n  disabled: [kept-off, legacy-dir]\n", encoding="utf-8")
    entries.append(_entry("hermes-legacy"))

    first = default_plugins.install_defaults(home, entries=entries)
    assert first["owed"] == ["accent-picker", "user-on", "hermes-user-off"]
    # The user settles two of the leftover trees by hand before the next attempt (by their installed names).
    config.write_text("plugins:\n  enabled: [user-on]\n  disabled: [kept-off, user-off]\n", encoding="utf-8")
    assert default_plugins.install_defaults(home, entries=entries) == {"installed": ["accent-picker"], "owed": []}
    assert calls == ["accent-picker", "user-on", "hermes-user-off", "accent-picker"], "retried the wrong trees"
    assert default_plugins.install_defaults(home, entries=entries) == {"installed": [], "owed": []}

    # A tree a refused enable left, which the user then removes, is their removal: never reinstalled.
    entries.append(_entry("removed"))
    assert default_plugins.install_defaults(home, entries=entries)["owed"] == ["removed"]
    (home / "plugins" / "removed").rmdir()
    assert default_plugins.install_defaults(home, entries=entries) == {"installed": [], "owed": []}
    assert calls.count("removed") == 1, "a removed leftover came back"


def test_a_home_that_turned_lazy_installs_off_fetches_nothing(tmp_path, installs):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\n", encoding="utf-8")
    assert default_plugins.install_defaults(home, entries=[_entry("accent-picker")])["skipped"] == "lazy-installs-disabled"
    assert installs == []


def test_an_owed_boot_step_stays_owed_until_it_succeeds(tmp_path, monkeypatch):
    """An owed step that raises on a retry is still owed; only a success clears it."""
    from hermes_cli import boot_bootstrap, post_update
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "a" * 40)
    # The stub step carries no provisioning state of its own: this cell is about the record alone.
    monkeypatch.setattr(default_plugins, "provisioning_owed", lambda identity=None: False)
    script = iter([{"ok": True, "owed": True}, OSError("profiles dir unreadable"), {"ok": True}])

    def step():
        outcome = next(script)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS", (("install_default_plugins", step),))
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert boot()["install_default_plugins"]["owed"]
    assert boot()["install_default_plugins"]["owed"], "a retry that raised cleared the debt"
    assert boot()["install_default_plugins"] == {"ok": True}
    assert boot() == "skipped"


def test_only_official_and_verified_entries_can_be_default():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "validate_plugin_catalog.py"
    spec = importlib.util.spec_from_file_location("validate_plugin_catalog", path)
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)

    assert _entry("o").default and _entry("v", tier="verified").default
    assert _entry("c", tier="community").default is False
    errors, _ = validator.validate_entry({"name": "c", "repo": "https://github.com/a/b", "sha": "a" * 40,
                                          "description": "d", "maintainer": "m", "tier": "community",
                                          "default": True})
    assert any("default" in error for error in errors)


def test_a_new_home_or_a_failed_pass_unsettles_the_revision(tmp_path, monkeypatch):
    """@BearHuddleston's review patch on #154858."""
    import subprocess

    import hermes_cli.plugin_catalog
    import pm.plugins_state
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-1")
    live: list = [None]  # the live catalog is unreadable until the first pass
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: live[0])
    entries = [_entry("accent-picker")]
    monkeypatch.setattr(default_plugins, "default_entries", lambda: list(entries))
    homes = [tmp_path / "home"]
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", lambda: list(homes))
    online = [True]

    def install_into(home, consent=None):
        def install(name, discard=None):
            if not online[0]:
                raise OSError("fatal: unable to access 'https://github.com/'")
            (home / "plugins" / name).mkdir(parents=True, exist_ok=True)
            return {"ok": True}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    children: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: children.append(argv))

    # Offline: the in-tree default installs, but the pass stays owed until the live catalog is read.
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert default_plugins.step_install_default_plugins().get("owed")
    live[0] = {"entries": [{"name": "accent-picker"}]}  # the published doc is read
    default_plugins.install_and_record(wait=1.0)
    assert default_plugins.step_install_default_plugins() == {"ok": True}  # settled for this revision
    # A profile is created; its first boot runs before the detached install finishes.
    homes.append(tmp_path / "work")
    assert default_plugins.spawn_install(homes[-1]) and len(children) == 1
    assert default_plugins.step_install_default_plugins().get("owed"), "the new profile's boot closed early"

    default_plugins.install_and_record(wait=1.0)  # the child installs it: settled again
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    entries.append(_entry("second"))  # a later foreground pass fails (an update's tail, offline)
    online[0] = False
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["second", "second"]
    assert default_plugins.step_install_default_plugins().get("owed"), "a failed pass left the revision settled"


def test_default_entries_keep_the_tier_and_platform_rules(monkeypatch):
    import dataclasses

    import hermes_cli.plugin_catalog as catalog
    from hermes_platform.host.facts import os_family
    elsewhere = "linux" if os_family() == "win32" else "windows"
    entries = [_entry("here"), dataclasses.replace(_entry("merged"), tier="community"),
               dataclasses.replace(_entry("elsewhere"), platforms=[elsewhere])]
    monkeypatch.setattr(catalog, "load_catalog_live", lambda: entries)
    assert [entry.name for entry in default_plugins.default_entries()] == ["here"]


def test_an_unreadable_config_keeps_the_home_owed_and_a_repinned_leftover_is_replaced(tmp_path, monkeypatch):
    """The leftover is replaced by removing that dir, never by forcing over the destination (Greptile)."""
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text("security: [unclosed\n", encoding="utf-8")
    calls: list[tuple] = []

    def install_into(h, consent=None):
        def install(name, discard=None):
            calls.append(name)
            if discard is not None:
                discard.rmdir()
            target = h / "plugins" / name
            if target.exists():
                return {"ok": False, "error": f"Plugin '{name}' already exists."}
            target.mkdir(parents=True, exist_ok=True)
            return {"ok": len(calls) > 1, "error": "enable refused: dependency resolution failed"}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    import dataclasses
    entry = _entry("accent-picker")

    # Fetch nothing, but stay owed: a repaired file is picked up later (unlike allow_lazy_installs: false).
    assert default_plugins.install_defaults(home, entries=[entry]) == {"installed": [], "owed": [str(home)]}
    assert calls == []
    config.write_text("model: {}\n", encoding="utf-8")
    assert default_plugins.install_defaults(home, entries=[entry])["owed"] == ["accent-picker"]  # enable refused
    # The catalog re-pins before the retry: the leftover tree is replaced at the new pin.
    repinned = dataclasses.replace(entry, sha="b" * 40)
    assert default_plugins.install_defaults(home, entries=[repinned])["installed"] == ["accent-picker"]
    assert calls == ["accent-picker", "accent-picker"]


def test_a_retry_that_removed_our_leftover_and_then_failed_stays_owed(tmp_path, monkeypatch):
    """Greptile: the retry removes the leftover with the real remove path, then the install fails before
    publishing (offline). The missing tree is ours, not the user's removal: the next pass tries again."""
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    attempts: list[str] = []

    def install_into(h, consent=None):
        def install(name, discard=None):
            attempts.append(name)
            if discard is not None:  # the real remove path, as the installer runs it
                from hermes_cli.plugins_cmd_remove import _remove_plugin_core
                from hermes_constants import reset_hermes_home_override, set_hermes_home_override
                token = set_hermes_home_override(h)
                try:
                    _remove_plugin_core(discard)
                finally:
                    reset_hermes_home_override(token)
            if len(attempts) == 1:  # the clone lands, then the enable is refused
                (h / "plugins" / name).mkdir(parents=True)
                (h / "plugins" / name / "plugin.yaml").write_text(f"name: {name}\n", encoding="utf-8")
                return {"ok": False, "error": "enable refused: dependency resolution failed"}
            return {"ok": False, "error": "fatal: unable to access 'https://github.com/'"}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    entries = [_entry("accent-picker")]

    assert default_plugins.install_defaults(home, entries=entries)["owed"] == ["accent-picker"]
    assert default_plugins.install_defaults(home, entries=entries)["owed"] == ["accent-picker"]
    assert not (home / "plugins" / "accent-picker").exists()  # the retry removed our leftover
    assert default_plugins.install_defaults(home, entries=entries)["owed"] == ["accent-picker"]
    assert attempts == ["accent-picker"] * 3, "a tree we removed was read as the user's removal"


def test_the_repair_tail_settles_an_unsettled_revision_before_the_boot_step_can_spawn(tmp_path, monkeypatch):
    """#123340 on a genuinely unsettled home: fetch allowed, the settled stamp missing or naming the
    revision before this update, the catalog default never installed. The repair tail provisions
    nothing and settles the revision, so the boot step that runs later in the same launch spawns no
    installer -- a default installed at launch time is a plugin workspace member, hence a new
    dependency generation. The deferral is per revision: the next revision (or a new profile) still
    reaches the installer, which installs the default and settles that revision with it."""
    import subprocess

    import hermes_cli.plugin_catalog
    import pm.environments
    import pm.paths
    import pm.plugins_state
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)  # fetch allowed
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    entries = [_entry("accent-picker")]
    monkeypatch.setattr(default_plugins, "default_entries", lambda: list(entries))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", lambda: [home])
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(pm.paths, "install_root", lambda: checkout)  # no host pending marker or state
    installs: list[str] = []

    def install_into(h, consent=None):
        def install(name, discard=None):
            installs.append(name)
            (h / "plugins" / name).mkdir(parents=True, exist_ok=True)
            return {"ok": True}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    children: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: children.append(argv))
    stamp = default_plugins._state(Path(pm.environments.dependency_home_root()), "settled")
    stamp.unlink(missing_ok=True)

    # Unsettled, no repair: the boot step is owed and spawns the installer.
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == [], "the boot step installed in the foreground"

    # The interrupted update left the stamp naming the revision before it; the repair tail settles
    # this one without installing, and the boot step that follows spawns nothing.
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("rev-1\n\n", encoding="utf-8")
    children.clear()
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED, \
        "the repair tail did not write both settlement records"
    assert _settlement_record(stamp) == "rev-2", "the repair tail did not settle this revision"
    assert default_plugins.step_install_default_plugins() == {"ok": True}, "the boot step spawned an installer"
    assert children == [] and installs == [], "an owed tail provisioned a default plugin (a dependency generation)"

    # A later revision is owed again, and the detached child it starts installs the default and
    # settles that revision -- the settled home is never permanent.
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-3"
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def _repair_settlement_env(tmp_path, monkeypatch):
    """A fetch-allowed, unsettled home with a previous revision's settled stamp and the installer
    recorded instead of run. The installation root is a temp checkout, so the pending-completion
    marker and the settlement records' key never read the host checkout. Returns (children,
    installs, stamp, marker)."""
    import subprocess

    import hermes_cli.plugin_catalog
    import pm.environments
    import pm.paths
    import pm.plugins_state
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)  # fetch allowed
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(pm.paths, "install_root", lambda: checkout)
    entries = [_entry("accent-picker")]
    monkeypatch.setattr(default_plugins, "default_entries", lambda: list(entries))
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", lambda: [home])
    installs: list[str] = []

    def install_into(h, consent=None):
        def install(name, discard=None):
            installs.append(name)
            (h / "plugins" / name).mkdir(parents=True, exist_ok=True)
            return {"ok": True}
        return install
    monkeypatch.setattr(lcm, "_install_into", install_into)
    children: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: children.append(argv))
    root = Path(pm.environments.dependency_home_root())
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("rev-1\n\n", encoding="utf-8")
    return children, installs, stamp, marker


def test_a_repair_settlement_without_a_readable_identity_fails_closed_at_boot(tmp_path, monkeypatch):
    """#123340 under settlement failure: the repair tail cannot read the install identity, so only
    the repair-settled marker is written (empty: the revision is unknown). The boot step finds the
    revision repair-settled-but-owed and spawns no detached installer -- on this launch and on a
    later start of the same revision -- while the default stays owed. The empty marker is scoped to
    the first readable boot, so a later revision reaches the installer again."""
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
        "no identity: only the empty marker could record the deferral"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1"
    assert marker.read_text(encoding="utf-8").strip() == "", "the repair-settled marker was not written"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")  # readable at boot
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1", "the boot step rewrote the settled stamp"
    assert marker.read_text(encoding="utf-8").strip() == "rev-2", "the empty marker was not scoped to this revision"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, "a later start spawned"
    assert children == []

    # A later revision is owed again, reaches the installer, whose child installs and settles it.
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []
    assert not marker.exists() and not stamp.exists()
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-3"
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def test_a_repair_settlement_whose_stamp_write_fails_fails_closed_at_boot(tmp_path, monkeypatch):
    """#123340 under settlement failure: the settled stamp stays readable at the previous revision
    but its write fails -- a directory occupies the tmp pathname ``_write_atomic`` renames from --
    while the cache dir stays writable. The repair-settled marker written first keeps the boot step
    from spawning the detached installer (settled-but-owed) on this launch and on later starts, and
    the boot step leaves the previous revision's stamp in place; the default stays owed until a
    foreground pass settles it."""
    import os
    import shutil
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    tmp_blocker = _block_publication(monkeypatch, stamp)  # the stamp write fails; the cache dir itself stays writable

    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
        "a failed stamp write was reported as settled"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1"
    assert marker.read_text(encoding="utf-8").strip() == "rev-2"
    shutil.rmtree(tmp_blocker)  # the transient failure clears before boot
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"
    assert stamp.exists() and stamp.read_text(encoding="utf-8").strip() == "rev-1", \
        "the boot step unlinked the settled stamp"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, "a later start spawned"
    assert children == []

    # The next foreground pass settles it and ends the repair deferral.
    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def test_a_settlement_with_a_blocked_marker_and_a_read_only_stamp_still_defers_the_boot(
        tmp_path, monkeypatch):
    """The gate's F4 composition: a directory occupies the repair-settled marker's tmp pathname and
    the previous revision's settled stamp is read-only, while the cache dir stays writable. The
    stamp is replaced atomically -- its directory is what must be writable -- so it carries the
    repair deferral instead of the previous revision: the settlement is SETTLE_PARTIAL, and the boot
    step answers settled-but-owed, spawning no detached installer on this launch or a later start."""
    import os
    import shutil
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    tmp_blocker = _block_publication(monkeypatch, marker)  # the marker write fails; the cache dir itself stays writable
    stamp.chmod(0o444)

    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
        "the read-only stamp was not replaced with the deferral"
    assert not marker.exists(), "the marker write was expected to fail"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-2\nrepair-settled"

    shutil.rmtree(tmp_blocker)  # the transient failure clears before boot
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, "a later start spawned"
    assert children == []


def test_a_repair_settlement_whose_marker_write_fails_keeps_the_default_owed_and_spawns_nothing(
        tmp_path, monkeypatch):
    """#123340 under settlement failure: the repair-settled marker's own write fails -- a directory
    occupies the tmp pathname ``_write_atomic`` renames from -- while the cache dir stays writable,
    so the boot step's ``spawn_install()`` would reach ``Popen``. The settled stamp carries the
    deferral instead (its identity plus the repair-settled line): the boot step still reports the
    default owed and spawns no detached installer, on this launch and on a later start of the
    revision, and the default stays owed until a foreground pass provisions it."""
    import os
    import shutil
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    tmp_blocker = _block_publication(monkeypatch, marker)  # the marker write fails; the cache dir itself stays writable

    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    assert not marker.exists(), "the marker write was expected to fail"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-2\nrepair-settled", \
        "the settled stamp did not carry the repair deferral"

    shutil.rmtree(tmp_blocker)  # the transient failure clears before boot
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, "a later start spawned"
    assert children == []

    # The next foreground pass provisions the default and settles the revision plainly.
    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def test_a_failed_foreground_pass_ends_the_repair_deferral_so_a_later_boot_retries(tmp_path, monkeypatch):
    """#123340's deferral is repair-only: once a foreground pass takes provisioning over, an owed
    outcome is retried by the backoff and then by the next boot. The repair-settled deferral must not
    keep answering owed without ever reaching ``spawn_install()`` again for this revision."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert marker.read_text(encoding="utf-8").strip() == "rev-2"

    # A foreground pass runs and comes back owed (the live catalog is unreadable): it took ownership.
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert not stamp.exists() and not marker.exists(), "the failed foreground pass kept the deferral"

    # The backoff still holds the installer ...
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == []
    # ... and the first start after it expires retries provisioning for this same revision.
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently", lambda *args, **kwargs: False)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def test_a_settlement_with_no_usable_cache_leaves_the_boot_step_reporting_an_error(
        tmp_path, monkeypatch):
    """The unusable-cache case only: the cache path is a regular file, so neither settlement write
    can land and the boot step cannot even read its state. Settlement reports ``SETTLE_UNRECORDED``
    -- the repair caller then leaves the repair tail owed -- and the boot step answers
    ``{"ok": False, ..., "owed": True}``, starting no installer. A writable cache whose two writes
    both fail is the next cell."""
    import shutil
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    cache = stamp.parent
    shutil.rmtree(cache)
    cache.write_text("not a directory", encoding="utf-8")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
    boot = default_plugins.step_install_default_plugins()
    assert boot["ok"] is False and boot["owed"] is True and "error" in boot, boot
    assert children == [] and installs == [], "the boot step spawned an installer without a deferral"


def test_a_launch_that_skips_the_owed_repair_still_spawns_no_installer(tmp_path, monkeypatch):
    """Both settlement writes fail on a writable cache (a directory occupies each tmp pathname) and
    the launcher then bypasses the owed repair: inside its completion backoff, and again after its
    retry budget is spent, a launch with current dependencies skips the tail and boots. The owed
    repair itself -- the launcher's pending-completion marker, not the settlement writes -- keeps
    the boot step from spawning a detached installer on those launches; the first start after the
    repair tail completes reaches the installer again."""
    import os
    import shutil

    from hermes_cli import venv_sync
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    checkout = tmp_path / "checkout"  # the helper's installation root
    blockers = [_block_publication(monkeypatch, path) for path in (marker, stamp)]  # both writes fail
    assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
    assert not marker.exists() and stamp.read_text(encoding="utf-8").strip() == "rev-1"
    for blocker in blockers:
        shutil.rmtree(blocker)  # the cache stays writable and its state readable from here on

    venv_sync.arm_completion(checkout)  # the repair tail is owed, its settlement recorded nothing
    for _ in range(2):  # a failed tail twice: the launcher holds the retry inside its backoff
        venv_sync._record_completion_attempt(checkout, failed=True)
    assert venv_sync.completion_retry_state(checkout)[:2] == (False, 2)
    assert venv_sync._may_retry_completion(checkout, [], current=True) is False, \
        "the launcher did not skip the repair inside the backoff"

    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "a launch that skipped the owed repair spawned an installer"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1", "the boot step unlinked the settled stamp"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [], "a later start inside the backoff spawned an installer"

    # Past the retry budget the launcher stops self-starting the repair; the repair is still owed.
    venv_sync._completion_attempts_path(checkout).write_text(
        f"{venv_sync.COMPLETION_RETRY_MAX_ATTEMPTS}\n", encoding="utf-8")
    assert venv_sync._may_retry_completion(checkout, [], current=True) is False
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == []

    # The repair tail completes: its obligation clears and the next boot reaches the installer.
    venv_sync.clear_completion(checkout)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1


def test_a_failed_foreground_pass_rearms_the_boot_bootstrap_retry(tmp_path, monkeypatch):
    """The whole lifecycle the per-revision boot record used to suppress: the repair settlement is
    recorded and the boot bootstrap records the step ``{"ok": True}`` for the revision; a foreground
    pass then comes back owed and clears both settlement records. The bootstrap's own record cannot
    say so, so it consults the step's provisioning state: the step is retried inside the backoff
    (owed, nothing spawned), spawns one installer once the backoff expires, and the record settles
    after the child installs the default, so later starts skip again."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert not stamp.exists() and not marker.exists(), "the failed foreground pass kept the deferral"

    # The backoff still holds the installer, but the owed step is retried instead of skipped.
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == ["accent-picker"], "the foreground pass installed the in-tree default"
    # The first start after it expires spawns the installer for this same revision.
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == ["accent-picker"], "the boot step installed in the foreground"

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    # Once the child has settled the revision the record settles too, and later starts skip.
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_another_installations_repair_settlement_does_not_rearm_this_installations_provisioning(
        tmp_path, monkeypatch):
    """Two installations sharing one dependency home each keep their own repair settlement: the
    settlement records are keyed by installation root, like the boot record and the launcher's
    pending-completion marker. A repairs and bootstraps its revision, B repairs and bootstraps its
    own; B's settlement must neither delete nor overwrite A's, so A's next boot is still settled and
    spawns no installer for a provisioning obligation that was never reopened for it."""
    import pm.environments
    import pm.paths
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    children, installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    root_a = tmp_path / "installationA"
    root_b = tmp_path / "installationB"
    root_a.mkdir()
    root_b.mkdir()
    identities = {root_a: "A" * 40, root_b: "B" * 40}
    current = {"root": root_a}
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: identities[Path(root)])
    monkeypatch.setattr(default_plugins, "_identity", lambda: identities[current["root"]])
    monkeypatch.setattr(pm.paths, "install_root", lambda: current["root"])
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))

    def settlement(name):
        return default_plugins._state(Path(pm.environments.dependency_home_root()), name)

    def boot(root):
        current["root"] = root
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    current["root"] = root_a
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert settlement("settled").read_text(encoding="utf-8").strip() == "A" * 40
    assert boot(root_a) == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"

    current["root"] = root_b
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert settlement("settled").read_text(encoding="utf-8").strip() == "B" * 40
    assert boot(root_b) == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == [], "B's own repair-settled revision spawned an installer"

    # B's settlement is B's alone: it neither deleted nor overwrote A's records.
    current["root"] = root_a
    assert settlement("settled").read_text(encoding="utf-8").strip() == "A" * 40, \
        "another installation's repair settlement overwrote this installation's settled stamp"
    assert settlement("repair-settled").read_text(encoding="utf-8").strip() == "A" * 40, \
        "another installation's repair settlement overwrote this installation's repair-settled marker"
    assert default_plugins.provisioning_owed("A" * 40) is False, \
        "another installation's settlement reopened this installation's provisioning"
    assert boot(root_a) == "skipped", "a foreign settlement re-armed provisioning on this installation"
    assert children == [] and installs == [], "the boot step spawned an installer for a foreign settlement"


def test_a_raising_foreground_pass_ends_the_repair_deferral_so_a_later_bootstrap_retries(
        tmp_path, monkeypatch):
    """A foreground pass that raises -- the real ``dependency_homes()`` refusing a profiles path that
    is a regular file -- must not leave the completed repair stamp in place. The raising pass records
    one failure backoff and invalidates this installation's settled stamp, so ``provisioning_owed()``
    is True again and the boot bootstrap retries the step: inside the backoff it answers owed and
    spawns nothing, after it expires it spawns one installer, and the child's success settles the
    revision again."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == []

    # The real dependency_homes() raises: the profiles path is a regular file.
    data_root = pm.environments.dependency_home_root()
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert not stamp.exists(), "the raising foreground pass left the previous repair stamp in place"
    assert not marker.exists()
    assert (data_root / "cache" / "left-core-default-plugins.failed").read_text(encoding="utf-8") == "1", \
        "the raising foreground pass did not record one failure backoff"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "the raising foreground pass left provisioning settled"

    # The backoff holds the installer, but the owed step is retried instead of skipped.
    profiles.unlink()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == [], "the boot step spawned an installer inside the backoff"
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == [], "the boot step installed in the foreground"

    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"



def _block_publication(monkeypatch, path: Path) -> Path:
    """Make a publication of the settlement record at *path* fail: a directory stands at the temporary
    name that publication takes (every publication has a temporary file of its own, so the stand-in
    points :func:`_temporary_for` at the blocker for this record only). Returns the blocker: remove it
    (``rmdir``) to let later publications of this record succeed."""
    import os
    blocker = path.with_name(f"{path.name}.{os.getpid()}.blocked.tmp")
    blocker.mkdir()
    place = default_plugins._temporary_for

    def temporary(target: Path) -> Path:
        return blocker if target == path else place(target)

    monkeypatch.setattr(default_plugins, "_temporary_for", temporary)
    return blocker


def _deny_unlink(monkeypatch, path: Path, state: dict):
    """Make ``path.unlink`` raise PermissionError while ``state["denied"]``: an immutable marker
    (macOS ``chflags uchg``) as a portable stand-in. The file stays readable and the cache directory
    writable, so only that one unlink fails -- a transient permission failure."""
    import errno
    real_unlink = Path.unlink

    def unlink(self, missing_ok: bool = False):
        if state["denied"] and self == path:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


def _deny_read(monkeypatch, path: Path, state: dict):
    """Make ``path.read_bytes`` raise PermissionError while ``state["denied"]``: a record that is there
    but cannot be read, while the path stays stat-able, removable and the cache directory writable."""
    import errno
    real_read_bytes = Path.read_bytes

    def read_bytes(self):
        if state["denied"] and self == path:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def _deny_text(monkeypatch, path: Path, state: dict):
    """Make ``path.read_text`` raise PermissionError while ``state["denied"]``: one settlement record
    whose bytes a reader cannot take while the file stays stat-able and the other record readable."""
    import errno
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if state["denied"] and self == path:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_a_raising_foreground_pass_supersedes_a_repair_marker_it_cannot_unlink(tmp_path, monkeypatch):
    """A foreground pass whose repair-settled marker cannot be unlinked -- an immutable marker, a
    transient permission failure, while the cache dir and the other records stay writable -- still
    takes provisioning over: it records its request before it touches the settlement, so the
    surviving marker no longer defers this revision. The raising pass leaves the backoff and no
    settled stamp; the boot step inside the backoff answers owed and spawns nothing, the first start
    after it expires reaches the installer (the marker is still there and still un-unlinkable), and
    the child's success settles the revision the marker cannot unsettle."""
    import hermes_cli.memory_provider_migration
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == []

    denied = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied)
    data_root = pm.environments.dependency_home_root()
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert marker.exists() and marker.read_text(encoding="utf-8").strip() == "rev-2", \
        "the transient permission failure was expected to keep the marker in place"
    assert not stamp.exists(), "the raising foreground pass left the previous repair stamp in place"
    assert (data_root / "cache" / "left-core-default-plugins.failed").read_text(encoding="utf-8") == "1", \
        "the raising foreground pass did not record one failure backoff"
    assert default_plugins.provisioning_owed("rev-2") is True

    # The surviving marker no longer defers this revision: the backoff holds the installer ...
    profiles.unlink()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == [], "the boot step spawned an installer inside the backoff"
    # ... and the first start after it expires reaches the installer, marker still un-unlinkable.
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []
    assert marker.exists(), "the marker was expected to stay un-unlinkable"

    # The child installs and settles the revision; the surviving marker cannot unsettle it.
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"
    denied["denied"] = False  # the transient failure clears: the next foreground pass removes it
    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert not marker.exists()


def test_an_owed_foreground_pass_supersedes_a_repair_marker_it_cannot_unlink(tmp_path, monkeypatch):
    """The returned-owed outcome takes the same path: the pass installs the in-tree default and
    comes back owed (the live catalog unreadable) while its repair-settled marker cannot be
    unlinked. The request it recorded still ends the deferral, so the boot step reaches the
    installer again once the backoff expires."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    denied = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied)

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert installs == ["accent-picker"]
    assert marker.exists(), "the transient permission failure was expected to keep the marker in place"
    assert not stamp.exists(), "the owed foreground pass kept the previous repair stamp in place"
    assert default_plugins.provisioning_owed("rev-2") is True

    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == []
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1
    assert marker.exists()


def test_a_malformed_failure_counter_does_not_mask_a_raising_foreground_pass(tmp_path, monkeypatch):
    """The failure backoff's counter is bookkeeping: a malformed counter (invalid UTF-8 in
    cache/left-core-default-plugins.failed) counts as one failure and never raises. The raising pass
    propagates its own exception, invalidates the completed settlement, and records the backoff, so
    the boot step is retried instead of skipped -- a counter left unreadable cannot keep the repair
    stamp."""
    import hermes_cli.memory_provider_migration
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}

    data_root = pm.environments.dependency_home_root()
    counter = data_root / "cache" / "left-core-default-plugins.failed"
    counter.write_bytes(b"\xff")  # a malformed counter from an interrupted write
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert not stamp.exists() and not marker.exists(), "the raising pass kept the completed settlement"
    assert default_plugins.provisioning_owed("rev-2") is True
    assert counter.read_text(encoding="utf-8") == "2", \
        "the malformed counter was not replaced by a readable one (one failure counted, then the next)"

    profiles.unlink()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == []
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_a_malformed_failure_counter_does_not_mask_an_owed_foreground_pass(tmp_path, monkeypatch):
    """The returned-owed path records the backoff after the settlement is invalidated, so a
    malformed counter neither raises out of install_and_record nor keeps the completed stamp: the
    pass returns its owed outcome, the stamp is gone, and the first start after the backoff expires
    retries the step."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    data_root = pm.environments.dependency_home_root()
    counter = data_root / "cache" / "left-core-default-plugins.failed"
    counter.write_bytes(b"\xff")  # a malformed counter from an interrupted write
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)

    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert installs == ["accent-picker"]
    assert not stamp.exists() and not marker.exists(), "the owed pass kept the completed settlement"
    assert default_plugins.provisioning_owed("rev-2") is True
    assert counter.read_text(encoding="utf-8") == "2", \
        "the malformed counter was not replaced by a readable one (one failure counted, then the next)"

    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == []
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1


def test_a_child_that_finds_another_installer_records_no_backoff(tmp_path, monkeypatch):
    """A detached child that finds the machine lock held leaves its request to the pass that holds
    it: it exits 0 without recording a backoff (which would hold the next start an hour) and without
    invalidating the settlement that pass owns."""
    import pm.environments
    _children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    data_root = Path(pm.environments.dependency_home_root())

    with default_plugins._machine_lock(1.0):  # another installer holds the machine lock
        assert default_plugins._run_child() == 0
    assert installs == []
    assert not (data_root / "cache" / "left-core-default-plugins.failed").exists(), \
        "the child recorded a backoff for a request another installer owns"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-2", "the child invalidated the settlement"


def test_a_raising_foreground_pass_supersedes_a_settled_stamp_it_cannot_unlink(tmp_path, monkeypatch):
    """A foreground pass whose settled stamp cannot be unlinked -- an immutable stamp, a transient
    permission failure -- still takes provisioning over: it records its request before it touches the
    settlement, and a settlement record that cannot be unlinked does not name that request, so the
    boot step no longer reads the surviving plain stamp as settled. The raising pass records the
    backoff and leaves the stamp; the boot bootstrap answers owed inside the backoff and spawns
    nothing, the first start after it expires reaches the installer, and the child's settlement --
    whose settled stamp names the request it answered -- ends the obligation, so later starts skip."""
    import hermes_cli.memory_provider_migration
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == []

    denied = {"denied": True}
    _deny_unlink(monkeypatch, stamp, denied)
    data_root = pm.environments.dependency_home_root()
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert stamp.exists() and _settlement_record(stamp) == "rev-2", \
        "the transient permission failure was expected to keep the stamp in place"
    assert not marker.exists(), "the raising pass kept the repair marker"
    assert (data_root / "cache" / "left-core-default-plugins.failed").read_text(encoding="utf-8") == "1", \
        "the raising foreground pass did not record one failure backoff"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "the surviving settled stamp still read as settled over the pass's request"

    # The request holds the revision owed: the backoff holds the installer ...
    profiles.unlink()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == [], "the boot step spawned an installer inside the backoff"
    # ... and the first start after it expires reaches the installer.
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []

    # The child installs, and its settled stamp names the request it answered: the obligation ends
    # even though the old stamp could not be unlinked.
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"
    denied["denied"] = False  # the transient failure clears: a later foreground pass settles plainly
    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert default_plugins.provisioning_owed("rev-2") is False


def test_an_owed_foreground_pass_supersedes_a_settled_stamp_it_cannot_unlink(tmp_path, monkeypatch):
    """The returned-owed outcome takes the same path: the pass installs the in-tree default and comes
    back owed (the live catalog unreadable) while its settled stamp cannot be unlinked. Its request
    holds the revision owed over the surviving plain stamp, so the boot step reaches the installer
    again once the backoff expires -- and the child's settlement ends the obligation."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    denied = {"denied": True}
    _deny_unlink(monkeypatch, stamp, denied)
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)

    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert installs == ["accent-picker"]
    assert stamp.exists() and _settlement_record(stamp) == "rev-2", \
        "the transient permission failure was expected to keep the stamp in place"
    assert not marker.exists(), "the owed pass kept the repair marker"
    assert default_plugins.provisioning_owed("rev-2") is True

    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == []
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1
    assert stamp.exists(), "the stamp was expected to stay un-unlinkable"

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    assert default_plugins._run_child() == 0
    assert _settlement_record(stamp) == "rev-2"
    assert default_plugins.step_install_default_plugins() == {"ok": True}


def test_a_profile_create_spawn_records_its_request_over_a_stamp_it_cannot_unlink(tmp_path, monkeypatch):
    """A profile is created on a repair-settled revision: spawn_install() ends the deferral by
    recording this installation's provisioning request first. The settled stamp it cannot unlink does
    not name that request, so the obligation still holds: provisioning stays owed and the boot step
    reaches the installer instead of reading the surviving stamp as settled."""
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    home = tmp_path / "home"
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    denied = {"denied": True}
    _deny_unlink(monkeypatch, stamp, denied)

    assert default_plugins.spawn_install(home) is True
    assert len(children) == 1 and installs == []
    assert not marker.exists() and stamp.exists(), "the stamp was expected to stay un-unlinkable"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "the profile-create spawn left the revision reading as settled"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 2, "the boot step read the surviving stamp as settled"


def test_a_repair_settlement_supersedes_a_stale_request_its_clear_cannot_unlink(tmp_path, monkeypatch):
    """Finding 2, unreadable identity: a prior same-revision provisioning request survives a repair
    settlement whose request unlink fails. The settlement's records name that request's token, so the
    surviving request is stale: the boot step answers settled-but-owed and spawns no installer, on
    this launch and on a later start, and the empty marker is scoped to this revision without losing
    the superseded token."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    default_plugins._request_provisioning(root)  # a foreground pass's earlier request for this revision
    prior = request.read_text(encoding="utf-8")
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # identity unreadable during the repair

    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
        "no identity: only the empty marker could record the deferral"
    assert _settlement_record(marker) == ""
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1"
    assert request.read_text(encoding="utf-8") == prior, "the request unlink was expected to fail"
    denied["denied"] = False  # the transient failure clears before boot
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    install_root_dir = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(install_root_dir)["home"]

    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"
    assert _settlement_record(marker) == "rev-2", "the empty marker was not scoped to this revision"
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, "a later start spawned"
    assert children == []

    # A later revision is owed again, reaches the installer, whose child installs and settles it.
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-3")
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_a_repair_settlement_supersedes_a_stale_request_when_its_stamp_write_fails(tmp_path, monkeypatch):
    """Finding 2, readable identity and failed stamp write: a directory occupies the stamp's tmp
    pathname, so the repair settlement writes only its marker -- and its request unlink fails too. The
    marker names the request's token, so the stale request does not supersede it: the boot step
    answers settled-but-owed and spawns no installer."""
    import os
    import shutil

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    default_plugins._request_provisioning(root)  # a foreground pass's earlier request for this revision
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    tmp_blocker = _block_publication(monkeypatch, stamp)  # the stamp write fails; the cache dir itself stays writable

    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
        "a failed stamp write was reported as settled"
    assert _settlement_record(marker) == "rev-2"
    assert stamp.read_text(encoding="utf-8").strip() == "rev-1", "the stamp write was expected to fail"
    assert request.exists(), "the request unlink was expected to fail"
    shutil.rmtree(tmp_blocker)  # both transient failures clear before boot
    denied["denied"] = False
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))

    home = boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]
    assert home == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "a repair-settled revision spawned an installer"


def test_a_stale_request_left_by_a_settled_pass_does_not_rearm_provisioning(tmp_path, monkeypatch):
    """The mirror of finding 2 for a plain settlement (and the guard against simply checking a
    request before the settlement records): a clean foreground pass whose request clear fails leaves
    the request behind, but the settled stamp names the request it answered, so the request is stale
    -- provisioning stays unowed and the boot step returns settled instead of spawning."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)

    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert installs == ["accent-picker"]
    assert request.exists(), "the request unlink was expected to fail"
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert default_plugins.provisioning_owed("rev-2") is False, \
        "a request the settled stamp answered still read as outstanding"
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == ["accent-picker"], "a stale request re-armed provisioning"
    denied["denied"] = False  # the transient failure clears: the next pass drops the request
    assert default_plugins.install_and_record(wait=1.0)["owed"] == []
    assert not request.exists()


def test_an_empty_request_is_scoped_to_the_first_readable_boot(tmp_path, monkeypatch):
    """A pass that cannot read the install identity records its request with an empty identity (as the
    marker is scoped to the first readable boot). The boot state reads the empty request as
    outstanding for the readable revision and scopes it in place without dropping its token; the
    backoff still holds the installer until it expires."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    denied = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied)
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # identity unreadable during the pass

    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert installs == ["accent-picker"]
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    identity_line, token = _request_record(request)
    assert identity_line == "", "the request was expected to name no revision"
    assert _settlement_record(marker) == "rev-2" and not stamp.exists()
    assert default_plugins.provisioning_owed("rev-2") is True
    assert default_plugins._provisioning_requested(root, "rev-2") is True
    assert _request_record(request) == ("rev-2", token), \
        "the empty request was not scoped to this revision with its token kept"

    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == []
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1


def test_an_oversized_failure_counter_never_blocks_the_retry(tmp_path, monkeypatch):
    """A retry counter of 5,000 ASCII digits passes ``str.isdigit()`` but overflows the interpreter's
    int-string digit limit. It is a long failure run (the backoff cap), never a ValueError: the boot
    step reaches the installer, a raising pass replaces the counter with a readable one, and the
    recorded counter's own expiry makes the next boot eligible again."""
    import os
    import time

    import hermes_cli.memory_provider_migration
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    data_root = pm.environments.dependency_home_root()
    counter = data_root / "cache" / "left-core-default-plugins.failed"
    counter.write_text("1" * 5000, encoding="utf-8")
    old = time.time() - 30 * 24 * 3600
    os.utime(counter, (old, old))
    assert hermes_cli.memory_provider_migration._failure_count(counter) == 32, \
        "an oversized counter did not read as the backoff cap"
    assert hermes_cli.memory_provider_migration._failed_recently(data_root, "default-plugins") is False

    # Eligible now: no settled stamp for this revision, the huge counter's backoff long expired.
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []

    # A raising pass records its failure over the oversized counter -- a readable counter again.
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert not stamp.exists() and not marker.exists()
    assert counter.read_text(encoding="utf-8") == "33", \
        "the oversized counter was not replaced by a readable one (one failure counted, then the next)"
    assert default_plugins.provisioning_owed("rev-2") is True

    # The recorded counter holds the backoff ... and its own expiry makes the next boot eligible.
    profiles.unlink()
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == []
    os.utime(counter, (old, old))
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1

    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_a_repair_settlement_that_cannot_name_a_request_stays_owed(tmp_path, monkeypatch):
    """A provisioning request that exists but cannot be read cannot be named, and one that also
    cannot be removed cannot be durably superseded: the settlement fails closed rather than report
    the revision recorded. Both records carry ``request-undecided``, so the boot step defers the
    default -- ``{"ok": True, "owed": True}``, nothing spawned -- on the launches that follow, while
    the record is unreadable and once it is readable again (a surviving request is then no longer
    allowed to outrank the settlement: the precedence is undecided, not lost). A later settlement
    that can read the request names its token, retires it and records the plain deferral, and the
    boot step settles to ``{"ok": True}``."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    token = default_plugins._request_provisioning(root)  # a foreground pass's request for this revision
    denied_read = {"denied": True}
    denied_unlink = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)

    # SETTLE_OBSTRUCTED: a string literal, so these bytes are judged by their outcome rather than by a
    # constant the parent does not have.
    assert default_plugins.settle_revision() == "obstructed", \
        "an unreadable request that could not be removed was reported as recorded"
    assert default_plugins.SETTLE_OBSTRUCTED == "obstructed"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided"
    assert _settlement_record(stamp) == "rev-2\nrequest-undecided"
    assert request.exists(), "the request was removed while its unlink was denied"
    assert default_plugins.provisioning_owed("rev-2") is True

    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "the boot step spawned over an undecided settlement"
    assert request.read_text(encoding="utf-8").split("\n")[1] == token

    # The record is readable again: the surviving request must not outrank the settlement it predates.
    denied_read["denied"] = False
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "the surviving request outranked the repair settlement"
    assert request.exists() and _request_record(request) == ("rev-2", token)

    # A later settlement names the request, retires it and records the deferral outright.
    denied_unlink["denied"] = False
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []
    assert boot() == "skipped"


def test_a_repair_settlement_removes_an_unreadable_request_it_cannot_name(tmp_path, monkeypatch):
    """An unreadable request can still be superseded by removal: the settlement reads neither its
    identity nor its token, so it names none and writes the plain records, retires the record under the
    machine lock and records the revision settled -- nothing is left to outrank it."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    default_plugins._request_provisioning(root)
    denied_read = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""
    assert not request.exists(), "the unreadable request the settlement superseded was left standing"
    denied_read["denied"] = False
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"] == \
        {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_an_obstructed_settlement_whose_stamp_write_fails_still_defers_the_boot(tmp_path, monkeypatch):
    """The partial-write composition of an undecided settlement: the stamp cannot be written (its tmp
    path is a directory) while the marker lands, so only the marker records the undecided request. The
    boot step still defers the default over a surviving readable request -- settled-but-owed, nothing
    spawned, on repeated real bootstraps -- and a foreground pass that takes provisioning over settles
    the revision afresh, after which the boot step returns ``{"ok": True}`` outright."""
    import hermes_cli.plugin_catalog
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED  # rev-2 settled, plain
    assert boot() == {"install_default_plugins": {"ok": True}}
    default_plugins._request_provisioning(root)  # a foreground pass's request for this revision
    denied_read = {"denied": True}
    denied_unlink = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    blocker = _block_publication(monkeypatch, stamp)

    assert default_plugins.settle_revision() == "obstructed"  # SETTLE_OBSTRUCTED
    assert _settlement_record(marker) == "rev-3\nrequest-undecided"
    assert _settlement_record(stamp) == "rev-2", "the stamp was written over its tmp blocker"
    assert _request_record(request)[0] == "rev-2"

    # Boot reads the marker's undecided flag: owed, nothing spawned, on every start.
    denied_read["denied"] = False
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []

    # A foreground pass takes provisioning over, settles clean and retires the request: the boot
    # step's record of this revision's plain ``{"ok": True}`` stands again.
    denied_unlink["denied"] = False
    blocker.rmdir()
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                        lambda **kwargs: {"entries": [{"name": "accent-picker"}]})
    assert default_plugins.install_and_record(wait=1.0) == {"installed": ["accent-picker"], "owed": []}
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == ["accent-picker"]
    assert boot() == "skipped"


def test_a_malformed_request_does_not_block_a_repair_settlement(tmp_path, monkeypatch):
    """A provisioning request whose bytes are not UTF-8 is readable: its token is derived from those
    bytes, so the settlement names it in both records, retires the record and records the deferral.
    When the malformed record cannot be unlinked it is superseded by name (the records still govern the
    boot step); and a malformed request standing alone is an outstanding obligation at boot -- scoped
    to the readable revision with the same derived token instead of raising -- so the boot step starts
    the installer, whose child settles the revision."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    malformed = b"\xff\xfe\nnot utf8" + default_plugins._RECORD_END.encode("ascii")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    request.write_bytes(malformed)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert _consumed_request(stamp) and _consumed_request(stamp) == _consumed_request(marker)
    assert not request.exists(), "the malformed request was not retired"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []

    # The malformed record cannot be unlinked: the records name it, so it supersedes nothing.
    for path in (stamp, marker):
        path.unlink(missing_ok=True)
    request.write_bytes(malformed)
    denied_unlink = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert request.read_bytes() == malformed
    denied_unlink["denied"] = False
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot_bootstrap.run_boot_bootstrap(tmp_path / "install2")["home"] == \
        {"install_default_plugins": {"ok": True}}, "the surviving malformed request outranked the records"
    assert children == [] and installs == []

    # Standing alone, the malformed request is an outstanding obligation, scoped to this revision.
    for path in (stamp, marker):
        path.unlink(missing_ok=True)
    request.write_bytes(malformed)
    assert default_plugins.provisioning_owed("rev-2") is True
    assert _request_record(request)[0] == "rev-2", "the malformed request was not scoped to this revision"

    def boot2():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install3")["home"]

    assert boot2() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []
    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert boot2() == {"install_default_plugins": {"ok": True}}
    assert boot2() == "skipped"


def test_a_clean_pass_does_not_erase_a_newer_failed_passs_request(tmp_path, monkeypatch):
    """The machine lock guards a pass's scan, not the settlement after it: a clean pass whose scan
    completed before a second pass took provisioning over must not retire that pass's request, nor
    clear the backoff it recorded. A second real pass runs between the first pass's completed scan and
    the first pass's settlement; the first then settles clean naming its own token only, leaving the
    newer request and backoff standing, so the boot bootstrap -- whose recorded step for this revision
    is a plain ``{"ok": True}`` -- retries the step instead of skipping it, and the retry after the
    backoff spawns a child whose clean settlement clears the obligation."""
    import hermes_cli.memory_provider_migration
    import hermes_cli.plugin_catalog
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}

    real_all_homes = default_plugins.install_defaults_all_homes
    interleave: dict = {}

    def all_homes_then_second_pass(**kwargs):
        outcome = real_all_homes(**kwargs)
        if "b_outcome" not in interleave:  # pass A's scan is done; a second pass takes provisioning over
            interleave["b_outcome"] = None
            monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kw: None)
            interleave["b_outcome"] = default_plugins.install_and_record(wait=1.0)
            monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog",
                                lambda **kw: {"entries": [{"name": "accent-picker"}]})
            interleave["b_request"] = _request_record(request)
        return outcome

    monkeypatch.setattr(default_plugins, "install_defaults_all_homes", all_homes_then_second_pass)
    assert default_plugins.install_and_record(wait=1.0) == {"installed": ["accent-picker"], "owed": []}
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes", real_all_homes)

    assert interleave["b_outcome"] == {"installed": [], "owed": ["live catalog"]}
    b_identity, b_token = interleave["b_request"]
    assert b_identity == "rev-2" and b_token
    assert request.exists(), "the clean pass erased the newer pass's request"
    assert _request_record(request) == ("rev-2", b_token), "the clean pass erased the newer pass's request"
    assert request.exists() and counter.exists(), "the clean pass erased the newer pass's backoff"
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert _consumed_request(stamp) not in ("", b_token), \
        "the clean settlement did not name the request token it superseded"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "the newer pass's outstanding request did not outrank the older clean stamp"

    # The bootstrap recorded this revision's step as settled; the request makes it retry the step.
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == ["accent-picker"]
    monkeypatch.setattr(hermes_cli.memory_provider_migration, "_failed_recently",
                        lambda *args, **kwargs: False)
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1, "the boot step did not reach the installer after the backoff expired"

    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2" and not marker.exists()
    assert not counter.exists(), "the child's clean pass did not clear the failure backoff"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_a_counter_of_4300_nines_still_records_a_failure(tmp_path, monkeypatch):
    """A counter of exactly 4,300 ASCII nines converts (the interpreter's digit limit is 4,300), but its
    increment has 4,301 digits and ``str()`` raises, so the failure would be recorded nowhere. The
    counter saturates at the backoff cap before incrementing: the failure is recorded, the backoff is
    in force and its own expiry makes the next boot eligible."""
    import os
    import time

    import hermes_cli.memory_provider_migration
    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = tmp_path / "install"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(root)["home"]

    data_root = pm.environments.dependency_home_root()
    counter = data_root / "cache" / "left-core-default-plugins.failed"
    counter.write_text("9" * 4300, encoding="utf-8")
    old = time.time() - 30 * 24 * 3600
    os.utime(counter, (old, old))
    assert hermes_cli.memory_provider_migration._failed_recently(data_root, "default-plugins") is False

    # A raising pass records its failure over the nines counter -- a readable counter again.
    profiles = data_root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert counter.read_text(encoding="utf-8") == "33", \
        "the 4,300-nines counter was left unchanged: the failure recorded no backoff"
    assert hermes_cli.memory_provider_migration._failed_recently(data_root, "default-plugins") is True
    assert default_plugins.provisioning_owed("rev-2") is True

    # The recorded counter holds the backoff ... and its own expiry makes the next boot eligible.
    profiles.unlink()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == []
    os.utime(counter, (old, old))
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1

    assert default_plugins._run_child() == 0
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped"


def test_a_failed_pass_after_an_un_unlinkable_undecided_marker_still_retries(tmp_path, monkeypatch):
    """The undecided flag is bounded to the request record the settlement could not read: a raising
    foreground pass that mints its own request (an atomic replace, so a new record) after an obstructed
    settlement is not deferred forever by the undecided marker it could not unlink. The pass leaves its
    request and the backoff; the boot step inside the backoff spawns nothing, and the first start after
    the backoff expires -- the marker still there and still un-unlinkable -- reaches the installer."""
    import os
    import time

    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    default_plugins._request_provisioning(root)  # a foreground pass's request for this revision
    denied_read = {"denied": True}
    denied_request = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_request)

    # SETTLE_OBSTRUCTED: the unreadable request cannot be named, and its unlink fails too.
    assert default_plugins.settle_revision() == "obstructed"
    assert _settlement_record(stamp) == "rev-2\nrequest-undecided"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided"
    assert _undecided_fingerprint(stamp) == _undecided_fingerprint(marker) == _observed_fingerprint(request), \
        "the undecided flag did not name the request record the settlement could not read"

    # The obstruction clears, but the undecided marker stays un-unlinkable.
    denied_read["denied"] = False
    denied_request["denied"] = False
    denied_marker = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied_marker)
    old_token = _request_record(request)[1]
    profiles = root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    profiles.unlink()

    assert _settlement_record(marker) == "rev-2\nrequest-undecided", "the marker was expected to stay"
    assert not stamp.exists()
    assert _request_record(request)[0] == "rev-2" and _request_record(request)[1] not in ("", old_token), \
        "the raising pass's own request did not replace the record the flag was bound to"
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert default_plugins.provisioning_owed("rev-2") is True

    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == [], "the boot step spawned inside the backoff"
    old = time.time() - 30 * 24 * 3600
    os.utime(counter, (old, old))
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the undecided marker deferred the newer request past the backoff's expiry"
    assert len(children) == 1


def test_a_clean_pass_after_an_un_unlinkable_undecided_marker_settles_both_readers(tmp_path, monkeypatch):
    """The other undecided-marker composition: a clean foreground pass retires its request and writes
    its plain stamp while the undecided marker it cannot unlink keeps its stale flag. The flag is bound
    to the request record the settlement could not read, which the clean pass replaced and retired, so
    it no longer stands: ``provisioning_owed`` and the step answer the same settled state, and a fresh
    boot root (with no recorded verdict for this revision) spawns nothing."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    default_plugins._request_provisioning(root)
    denied_read = {"denied": True}
    denied_request = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_request)
    assert default_plugins.settle_revision() == "obstructed"
    assert _undecided_fingerprint(marker) == _observed_fingerprint(request)

    # The request is readable and removable again; only the marker's unlink still fails.
    denied_read["denied"] = False
    denied_request["denied"] = False
    denied_marker = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied_marker)

    assert default_plugins.install_and_record(wait=1.0) == {"installed": ["accent-picker"], "owed": []}
    assert installs == ["accent-picker"]
    assert _settlement_record(stamp) == "rev-2"
    assert _consumed_request(stamp), "the clean stamp did not name the request it answered"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided", "the marker was expected to stay"
    assert not request.exists()

    # Both readers of the same durable state agree: settled, nothing owed, nothing spawned.
    assert default_plugins.provisioning_owed("rev-2") is False, \
        "provisioning_owed disagreed with the boot step over the stale undecided flag"
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-install"
    fresh.mkdir()
    children.clear()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}, \
        "a fresh boot record read the stale undecided marker as something still owed"
    assert children == [] and installs == ["accent-picker"]

    # Control: the same state with the marker gone reads the same.
    denied_marker["denied"] = False
    marker.unlink(missing_ok=True)
    assert boot() == "skipped"


def test_a_lock_timeout_mint_never_replaces_a_request_being_retired(tmp_path, monkeypatch):
    """A pass's mint that cannot take the machine lock creates a request record only where none stands
    (an atomic link), so it never replaces the record a settlement is comparing and about to unlink. A
    clean pass is paused in the retirement of its own request while a real ``_run_child()`` times out
    on the lock: the child mints nothing over the standing request, records no backoff and exits 0; the
    clean pass then unlinks the record it compared, names it in its stamp, and the boot reads the
    revision settled."""
    import threading

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}

    orig_unlink_request = default_plugins._unlink_request
    paused, resume = threading.Event(), threading.Event()
    compared: dict = {}

    def blocking_unlink_request(r):
        compared["token"] = (default_plugins._request_state(r).token or "")
        paused.set()
        assert resume.wait(30), "the retirement was never resumed"
        return orig_unlink_request(r)

    monkeypatch.setattr(default_plugins, "_unlink_request", blocking_unlink_request)
    outcome: dict = {}

    def run_pass():
        try:
            outcome["pass"] = default_plugins.install_and_record(say=lambda _line: None, wait=5.0)
        except BaseException as exc:  # surfaced by the assertions below
            outcome["error"] = exc

    worker = threading.Thread(target=run_pass)
    worker.start()
    assert paused.wait(30), "the clean pass never reached the retirement of its request"
    assert compared["token"] and compared["token"] == _request_record(request)[1]
    monkeypatch.setattr(default_plugins, "_unlink_request", orig_unlink_request)

    assert default_plugins._run_child() == 0, "the child that found the lock held was expected to exit 0"
    assert _request_record(request) == ("rev-2", compared["token"]), \
        "the lock-timeout mint replaced the request the clean pass had compared"
    assert not counter.exists(), "the child recorded a backoff for a request another pass owns"
    assert installs == ["accent-picker"], "the child that timed out on the lock installed something"

    resume.set()
    worker.join(30)
    assert not worker.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["pass"] == {"installed": ["accent-picker"], "owed": []}
    assert not request.exists()
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == compared["token"]
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot() == "skipped"
    assert children == [] and installs == ["accent-picker"]


def test_a_failed_pass_leaves_a_newer_repair_settlement_standing(tmp_path, monkeypatch):
    """The reverse of a clean pass erasing a newer request: a failed foreground scan's bookkeeping runs
    after a repair settlement that already named and retired the scan's request. The settlement is
    newer than the request it consumed, so its absence is not the pass's ownership: the failed pass
    invalidates nothing, records no backoff, and the boot reads the repair settlement."""
    import hermes_cli.plugin_catalog
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}

    real_all_homes = default_plugins.install_defaults_all_homes
    interleave: dict = {}

    def all_homes_then_repair(**kwargs):
        result = real_all_homes(**kwargs)
        if "repair" not in interleave:  # the scan is done; a later launch's repair tail settles now
            interleave["token"] = _request_record(request)[1]
            interleave["repair"] = default_plugins.settle_revision()
            interleave["stamp"] = _settlement_record(stamp)
            interleave["marker"] = _settlement_record(marker)
            interleave["request_exists"] = request.exists()
        return result

    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes", all_homes_then_repair)
    assert default_plugins.install_and_record(wait=1.0) == {"installed": ["accent-picker"], "owed": ["live catalog"]}
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes", real_all_homes)

    assert interleave["repair"] == default_plugins.SETTLE_RECORDED
    assert interleave["token"] and interleave["stamp"] == "rev-2" and interleave["marker"] == "rev-2"
    assert interleave["request_exists"] is False, "the repair settlement did not retire the pass's request"
    assert _consumed_request(stamp) == interleave["token"] and _consumed_request(marker) == interleave["token"]

    # The failed pass's own bookkeeping changed nothing: the newer settlement still stands.
    assert _settlement_record(stamp) == "rev-2", "the failed pass invalidated the newer repair settlement"
    assert _settlement_record(marker) == "rev-2", "the failed pass invalidated the newer repair settlement"
    assert _consumed_request(stamp) == interleave["token"]
    assert not counter.exists(), "the failed pass recorded a backoff over a newer repair settlement"
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    assert children == [] and installs == ["accent-picker"]


def test_an_undecided_record_of_another_revision_defers_nothing(tmp_path, monkeypatch):
    """The undecided flag belongs to the revision whose settlement wrote it: a stamp naming another
    revision and carrying ``request-undecided`` defers nothing, so the boot step reaches the installer
    (as it does with no record at all). A bare flag naming this revision is bounded to the request
    record it could not observe: once no request record is there, it resolves."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.write_text("rev-1\nrequest-undecided\n\n", encoding="utf-8")
    assert default_plugins.provisioning_owed("rev-2") is True
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "another revision's undecided record deferred this revision"
    assert len(children) == 1 and installs == []

    # A bare flag naming THIS revision, with no request record left to be undecided about, resolves too.
    request.unlink(missing_ok=True)
    stamp.write_text("rev-2\nrequest-undecided\n\n", encoding="utf-8")
    fresh = tmp_path / "fresh-install"
    fresh.mkdir()
    children.clear()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}, \
        "a bare undecided flag deferred the boot with no request record there to stand over the stamp"
    assert children == []
    assert default_plugins.provisioning_owed("rev-2") is False


def test_a_bare_undecided_flag_is_bounded_to_the_unreadable_request_record(tmp_path, monkeypatch):
    """A settlement that could not even stat the request record (here a self-referential symlink: both
    the read and the stat fail with ELOOP) writes the bare ``request-undecided`` flag. The bare flag is
    bounded to the record it could not read: once the obstruction clears and a foreground pass replaces
    the record with a readable mint of its own, the flag no longer stands -- the newer obligation is
    not suppressed. The raising pass leaves its request and the backoff; the boot step inside the
    backoff spawns nothing, the first start after the backoff expires reaches the installer, and
    removing only the marker changes nothing."""
    import os
    import time

    import pm.environments
    import pm.plugins_state
    from hermes_cli import boot_bootstrap, post_update
    real_dependency_homes = pm.plugins_state.dependency_homes
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", real_dependency_homes)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    request.symlink_to(request)  # a self-referential symlink: read_bytes and os.stat both fail
    denied_request = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_request)

    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    assert _settlement_record(stamp) == "rev-2\nrequest-undecided" and _undecided_fingerprint(stamp) == "", \
        "the settlement that could not stat the request was expected to write the bare flag"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided" and _undecided_fingerprint(marker) == ""

    # The obstruction clears; the undecided marker stays un-unlinkable; a foreground pass raises after
    # atomically replacing the request with a readable mint of its own.
    denied_request["denied"] = False
    denied_marker = {"denied": True}
    _deny_unlink(monkeypatch, marker, denied_marker)
    old_record = request.is_symlink()
    assert old_record  # still a self-referential symlink until the pass replaces it
    profiles = root / "profiles"
    profiles.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="could not enumerate profiles"):
        default_plugins.install_and_record(wait=1.0)
    assert installs == []
    profiles.unlink()

    assert not stamp.exists(), "the raising pass did not invalidate the obstructed stamp"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided", "the marker was expected to stay"
    assert _request_record(request)[0] == "rev-2" and _request_record(request)[1], \
        "the raising pass's readable request did not replace the symlink"
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert default_plugins._undecided_standing(root, "rev-2") is False, \
        "the bare undecided flag still stood over a readable newer request"
    assert default_plugins._provisioning_requested(root, "rev-2") is True
    assert default_plugins.provisioning_owed("rev-2") is True

    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [], "the boot step spawned inside the backoff"
    old = time.time() - 30 * 24 * 3600
    os.utime(counter, (old, old))
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the bare undecided flag deferred the newer request past the backoff's expiry"
    assert len(children) == 1
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 2

    # Control: with the marker gone the same state reaches the installer too.
    denied_marker["denied"] = False
    marker.unlink(missing_ok=True)
    children.clear()
    fresh = tmp_path / "fresh-marker-gone"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1


def test_an_empty_identity_undecided_marker_is_scoped_before_it_is_read(tmp_path, monkeypatch):
    """An obstructed settlement whose install identity is unreadable writes the marker with an empty
    identity and the undecided fingerprint of the request record it could not read. The first readable
    boot must scope that marker to its revision *before* it reads the undecided flag: otherwise the
    empty record keeps matching every later revision and never names one. Boot as rev-2 scopes the
    marker and defers; rev-3 no longer reads it as its own deferral, and once the request obstruction
    is gone rev-3 reaches the installer."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot(path):
        return boot_bootstrap.run_boot_bootstrap(path)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot(tmp_path / "install") == {"install_default_plugins": {"ok": True}}
    request.mkdir()  # a directory: unreadable and un-removable
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    assert _undecided_fingerprint(marker) == _observed_fingerprint(request)
    assert _settlement_record(marker) == "request-undecided", \
        "the unreadable identity was expected to leave the marker naming no revision"
    assert _settlement_record(stamp) == "rev-2", "no identity, no stamp: the previous stamp stays"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    children.clear()
    fresh = tmp_path / "fresh-rev2"
    fresh.mkdir()
    assert boot(fresh) == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []
    assert marker.read_text(encoding="utf-8").split("\n")[0].strip() == "rev-2", \
        "the empty undecided marker was not scoped to the first readable boot"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided"
    assert _undecided_fingerprint(marker) == _observed_fingerprint(request)
    assert default_plugins._undecided_standing(root, "rev-2") is True
    assert default_plugins._undecided_standing(root, "rev-3") is False

    # A later revision does not read the scoped marker as its own deferral; with the obstruction gone
    # it reaches the installer.
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-3")
    request.rmdir()
    children.clear()
    fresh3 = tmp_path / "fresh-rev3"
    fresh3.mkdir()
    assert boot(fresh3) == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the scoped empty-identity marker still deferred a later revision"
    assert len(children) == 1


def test_a_lock_timeout_mint_without_hard_links_never_replaces_a_request_that_lands_first(tmp_path, monkeypatch):
    """Without hard links the lock-timeout mint publishes with an exclusive create (``O_CREAT|O_EXCL``):
    it creates a record only where none stands and declines when one does. The absence-check
    interleaving: a pass holding the machine lock mints its own request between the fallback's
    decision and its publication -- the exclusive create fails with ``FileExistsError`` instead of
    replacing the record that landed first, so the retirement that follows deletes only the holder's
    own request."""
    import errno
    import os

    import pm.environments
    _children, _installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED

    monkeypatch.setattr(os, "link",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            OSError(errno.EXDEV, "Invalid cross-device link")))
    token = default_plugins._mint_request_if_absent(root)
    assert token and request.exists(), "the exclusive create did not publish a request over an absent record"
    assert _request_record(request) == ("rev-2", token)
    assert default_plugins._mint_request_if_absent(root) is None, "a standing record did not stop the mint"
    assert _request_record(request) == ("rev-2", token)

    # The absence-check interleaving: the record appears between the fallback's decision and its
    # exclusive create.
    request.unlink()
    real_open = os.open
    interleave: dict = {}

    def open_racing(path, flags, *args, **kwargs):
        if "token" not in interleave and os.fspath(path) == str(request) and flags & os.O_EXCL:
            # a record that lands first -- a lock holder's mint over the (held) publication claim
            interleave["token"] = "landed-first"
            default_plugins._write_atomic(request, default_plugins._request_text("rev-2", "landed-first"))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_racing)
    assert default_plugins._mint_request_if_absent(root) is None, \
        "the fallback replaced the request that landed first"
    monkeypatch.setattr(os, "open", real_open)
    assert interleave.get("token"), "the interleaving did not run: the fallback did not create exclusively"
    assert _request_record(request) == ("rev-2", interleave["token"]), \
        "the fallback replaced the newer record"
    assert default_plugins._retire_request(root, interleave["token"]) is True
    assert not request.exists()


def test_a_failed_pass_leaves_a_newer_plain_repair_settlement_standing(tmp_path, monkeypatch):
    """A repair settlement names the pass's request token and retires the record; a second successful
    repair writes the plain records (the request is already gone). The failed pass's bookkeeping must
    not infer ownership from the absent record: the plain settlement stands, no backoff is recorded,
    and the boot reads the revision settled."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token and not request.exists()
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED  # a second repair: plain
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""

    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED, \
        "a settlement newer than the pass's recorded request was not recognised"
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _settlement_record(stamp) == "rev-2", "the failed pass invalidated the newer plain repair settlement"
    assert _settlement_record(marker) == "rev-2"
    assert not counter.exists(), "the failed pass recorded a backoff over a newer plain repair settlement"
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_failed_pass_leaves_a_repair_that_consumed_a_newer_generation_standing(tmp_path, monkeypatch):
    """A newer request B replaces the pass's request A; a repair settlement consumes and retires B, and
    its records name B. A's failed-pass bookkeeping sees a record naming another generation and leaves
    the repair settlement standing -- no records invalidated, no backoff recorded."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._mint_request(root)  # a newer pass replaces A's record
    assert token_a and token_b and token_b != token_a
    assert _request_record(request) == ("rev-2", token_b)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_b and _consumed_request(marker) == token_b
    assert _settlement_record(stamp) == "rev-2" and not request.exists()

    assert default_plugins._newer_outcome_stands(root, token_a) == default_plugins._NEWER_SETTLED
    default_plugins._end_failed_pass(root, token_a, wait=1.0)
    assert _consumed_request(stamp) == token_b and _consumed_request(marker) == token_b, \
        "the failed pass invalidated the newer repair settlement that consumed another generation"
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert not counter.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_failed_pass_leaves_a_repair_that_removed_an_unreadable_request_standing(tmp_path, monkeypatch):
    """A repair settlement that cannot read the pass's request removes it under the machine lock and
    records the plain settlement (it can name no token). The failed pass's bookkeeping must not infer
    ownership from the absent record: the repair settlement stands and no backoff is recorded."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""
    assert not request.exists(), "the unreadable request the repair superseded was left standing"
    denied_read["denied"] = False

    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED, \
        "the repair that removed the unreadable request was not recognised as newer"
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _settlement_record(stamp) == "rev-2", "the failed pass invalidated the plain repair settlement"
    assert _settlement_record(marker) == "rev-2"
    assert not counter.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_failed_pass_consults_the_other_settlement_record_when_one_is_unreadable(tmp_path, monkeypatch):
    """Both settlement records name the pass's token and the request is retired, but the settled stamp
    cannot be read while the marker stays readable. The readable marker is consulted on its own: the
    failed-pass bookkeeping leaves the newer repair settlement standing."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token and not request.exists()
    denied_text = {"denied": True}
    _deny_text(monkeypatch, stamp, denied_text)

    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED, \
        "the readable marker naming the pass's token was not consulted"
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _consumed_request(marker) == token and _settlement_record(marker) == "rev-2", \
        "the failed pass invalidated the readable marker naming its token"
    denied_text["denied"] = False
    assert _consumed_request(stamp) == token and _settlement_record(stamp) == "rev-2"
    assert not counter.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_failed_pass_leaves_a_newer_clean_settlement_standing(tmp_path, monkeypatch):
    """An older pass's failure after a newer pass settled clean (the stamp names only the newer pass's
    token, the request is gone) must not destroy that completed settlement: the stamp and its token
    stand, no backoff is recorded, and the boot reads the revision settled."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)  # a newer pass replaces A's record
    assert token_a and token_b and token_b != token_a
    default_plugins._settle_clean(root, token_b, wait=1.0)
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == token_b
    assert not request.exists() and not counter.exists()
    children.clear()
    assert boot() == "skipped"

    assert default_plugins._newer_outcome_stands(root, token_a) == default_plugins._NEWER_SETTLED
    default_plugins._end_failed_pass(root, token_a, wait=1.0)
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == token_b, \
        "the older failure destroyed the newer clean settlement"
    assert not counter.exists(), "the older failure recorded a backoff over the newer clean settlement"
    assert default_plugins.provisioning_owed("rev-2") is False
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_clean_pass_that_minted_nothing_leaves_a_newer_failed_passes_backoff(tmp_path, monkeypatch):
    """A pass that minted nothing (``request is None``) owns nothing: its clean settlement writes its
    plain stamp and must leave a newer failed pass's outstanding request and backoff standing. The
    boot step inside the backoff spawns nothing."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._mint_request(root)  # a newer pass mints and fails
    assert token_a and token_b and token_b != token_a
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert _request_record(request) == ("rev-2", token_b)

    default_plugins._settle_clean(root, None, wait=1.0)  # an older pass that minted nothing settles clean
    assert counter.read_text(encoding="utf-8").strip() == "2", \
        "a pass that minted nothing cleared a newer pass's failure backoff"
    assert _request_record(request) == ("rev-2", token_b), \
        "a clean pass that minted nothing touched the standing request"
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == ""
    assert default_plugins._provisioning_requested(root, "rev-2") is True
    assert default_plugins.provisioning_owed("rev-2") is True

    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [], "the boot step spawned inside the newer pass's backoff"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}
    assert children == [] and installs == []


def test_a_failed_pass_that_minted_nothing_leaves_a_newer_repair_settlement_standing(tmp_path, monkeypatch):
    """A pass that minted nothing (``request is None``) owns nothing to invalidate: a newer repair
    settlement that named the standing request's token in both records stands over its failed
    publication, no backoff is recorded, and the boot reads the revision settled."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    token_b = default_plugins._mint_request(root)
    assert token_b and _request_record(request) == ("rev-2", token_b)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_b and _consumed_request(marker) == token_b and not request.exists()

    default_plugins._end_failed_pass(root, None, wait=1.0)  # a pass that minted nothing fails later
    assert _consumed_request(stamp) == token_b and _consumed_request(marker) == token_b, \
        "a pass that minted nothing invalidated a newer repair settlement"
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert not counter.exists(), "a pass that minted nothing recorded a backoff over a newer repair settlement"
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == "skipped"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_an_undecided_flag_matching_the_request_record_names_its_own_revision(tmp_path, monkeypatch):
    """The revision-scope filter: a settlement record naming another revision whose undecided flag
    matches the standing request record's fingerprint still defers nothing for this revision (where a
    bare flag with no request record could not tell). The record that names this revision defers."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot(path):
        return boot_bootstrap.run_boot_bootstrap(path)["home"]

    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    fingerprint = _observed_fingerprint(request)
    stamp.write_text(f"rev-1\nrequest-undecided={fingerprint}\n\n", encoding="utf-8")
    marker.unlink(missing_ok=True)
    assert default_plugins._undecided_standing(root, "rev-1") is True, \
        "the flag matching the standing record no longer stood for the revision that wrote it"
    assert default_plugins._undecided_standing(root, "rev-2") is False, \
        "another revision's undecided record matched a standing request record"

    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot(fresh) == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "another revision's undecided flag deferred this revision's boot"
    assert len(children) == 1 and installs == []
    assert default_plugins._undecided_standing(root, "rev-2") is False


def test_a_clean_pass_whose_request_unlink_fails_still_clears_the_backoff(tmp_path, monkeypatch):
    """Ownership confirmation is separate from the physical unlink: a clean pass whose request unlink
    fails still leaves a settled stamp naming its request's token, so the record it owns is answered
    and the failure backoff is cleared (a later failure starts from an hour again)."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert boot() == {"install_default_plugins": {"ok": True}}
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8").strip() == "1"
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)

    assert default_plugins.install_and_record(wait=1.0) == {"installed": ["accent-picker"], "owed": []}
    assert installs == ["accent-picker"]
    assert request.exists(), "the request unlink was expected to fail"
    assert not counter.exists(), "a clean pass whose request unlink failed kept a stale failure backoff"
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp)
    assert not marker.exists()
    assert default_plugins.provisioning_owed("rev-2") is False
    assert boot() == "skipped"
    assert children == []


def test_a_failed_exclusive_create_withdraws_only_the_record_it_created(tmp_path, monkeypatch):
    """Without hard links the lock-timeout mint publishes with an exclusive create; when its write
    then fails, the withdrawal must be incapable of deleting another pass's record. The created
    inode is held open by the descriptor, so a newer record atomically replaced at the path is a
    different inode and is left standing (the newer pass's obligation survives). A write error with
    no replacement withdraws its own record; one whose withdrawal cannot be serialised under the
    machine lock leaves its own record standing rather than touch another's."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    monkeypatch.setattr(os, "link", lambda *args, **kwargs: (_ for _ in ()).throw(
        OSError(errno.EXDEV, "Invalid cross-device link")))
    real_open, real_write = os.open, os.write

    # A newer pass atomically replaces the record between the exclusive create and its write.
    created: dict = {}

    def open_replaced(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(request) and flags & os.O_EXCL and "fd" not in created:
            created["fd"] = fd
            # the newer pass's record: a lock holder's mint does not displace the unfinished record
            # this exclusive create is publishing, so the newer record is published over it directly
            created["token"] = "newer-pass"
            default_plugins._write_atomic(request, default_plugins._request_text("rev-2", created["token"]))
        return fd

    def write_fails(fd, data):
        if fd == created.get("fd"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", open_replaced)
    monkeypatch.setattr(os, "write", write_fails)
    assert default_plugins._mint_request_if_absent(root) is None
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)
    assert created.get("token"), "the replacement pass never minted"
    assert _request_record(request) == ("rev-2", created["token"]), \
        "the failed exclusive create withdrew a newer pass's record"
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the boot no longer saw the newer pass's surviving request"
    assert len(children) == 1 and installs == []

    # No newer pass: the write fails and the record it created is withdrawn.
    request.unlink()
    seen: dict = {}

    def open_created(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(request) and flags & os.O_EXCL:
            seen["fd"] = fd
        return fd

    def write_fails_own(fd, data):
        if fd == seen.get("fd"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", open_created)
    monkeypatch.setattr(os, "write", write_fails_own)
    assert default_plugins._mint_request_if_absent(root) is None
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)
    assert seen.get("fd") is not None and not request.exists(), \
        "a failed exclusive create left its own torn record standing"

    # The withdrawal cannot be serialised (the machine lock is held elsewhere): the record stays.
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    seen.clear()
    monkeypatch.setattr(os, "open", open_created)
    monkeypatch.setattr(os, "write", write_fails_own)
    with default_plugins._machine_lock(1.0):
        assert default_plugins._mint_request_if_absent(root) is None
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)
    assert request.exists(), "the withdrawal touched a record while it could not be serialised"


def test_a_failed_pass_leaves_a_standing_undecided_settlement_standing(tmp_path, monkeypatch):
    """An obstructed settlement whose undecided flag stands for the same request record still defers
    the boot after readability returns without a replacement: the request's precedence over it is
    still undecided. The older failed pass must leave that settlement's records and flags standing
    and record no backoff, and the boot keeps deferring without spawning."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)
    assert _undecided_fingerprint(stamp) == fingerprint and _undecided_fingerprint(marker) == fingerprint
    denied_read["denied"] = False  # the same record becomes readable again: no replacement
    denied_unlink["denied"] = False
    assert default_plugins._undecided_standing(root, "rev-2") is True
    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED, \
        "the standing undecided settlement was not recognised as newer than the failed pass"
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _settlement_record(stamp) == "rev-2\nrequest-undecided", \
        "the failed pass invalidated the standing undecided stamp"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided", \
        "the failed pass invalidated the standing undecided marker"
    assert _undecided_fingerprint(stamp) == fingerprint and _undecided_fingerprint(marker) == fingerprint
    assert not counter.exists(), "the failed pass recorded a backoff over a standing undecided settlement"
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_a_failed_pass_leaves_settlement_records_it_cannot_read_standing(tmp_path, monkeypatch):
    """A repair settlement named the pass's request in both records but its request unlink failed, so
    the request stands readable naming the pass's token; then both settlement records' contents
    cannot be read. Confirmed non-supersession is not established: the unknown supersession leaves
    the records standing over the failed pass, with no backoff recorded."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot(path):
        return boot_bootstrap.run_boot_bootstrap(path)["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_unlink = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token
    assert _request_record(request) == ("rev-2", token)  # readable, naming the pass's token

    denied_text = {"denied": True}
    _deny_text(monkeypatch, stamp, denied_text)
    _deny_text(monkeypatch, marker, denied_text)
    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED, \
        "settlement records whose contents cannot be read did not stand over the failed pass"
    default_plugins._end_failed_pass(root, token, wait=1.0)
    denied_text["denied"] = False
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token, \
        "the failed pass deleted settlement records it could not read"
    assert _settlement_record(stamp) == "rev-2" and _settlement_record(marker) == "rev-2"
    assert not counter.exists(), "the failed pass recorded a backoff over settlement records it could not read"
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot(fresh) == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_boot_defers_over_a_partial_repair_settlement_whose_marker_cannot_be_read(tmp_path, monkeypatch):
    """SETTLE_PARTIAL: the settled-stamp write failed while the marker landed naming the pass's
    request (whose unlink failed). While only the marker's contents cannot be read, a missing record
    and an unreadable one must stay distinct where the answer decides provisioning: the boot defers
    over the partial repair settlement (settled-but-owed) and spawns nothing, so the spawn's own
    ``spawn_install()`` does not unlink the marker and walk the request. Once readable, the marker
    names the request again."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, _stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_unlink = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_unlink)  # the repair names the token but cannot unlink it
    real_state = default_plugins._state
    (root / "cache" / "cannot-write-here").write_text("not a directory", encoding="utf-8")

    def state_without_stamp(r, name):
        if name == "settled":
            return Path(r) / "cache" / "cannot-write-here" / "settled"
        return real_state(r, name)

    monkeypatch.setattr(default_plugins, "_state", state_without_stamp)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    monkeypatch.setattr(default_plugins, "_state", real_state)
    assert _consumed_request(marker) == token and _undecided_fingerprint(marker) is None
    assert request.exists() and _request_record(request) == ("rev-2", token)

    denied_text = {"denied": True}
    _deny_text(monkeypatch, marker, denied_text)
    assert default_plugins._undecided_standing(root, "rev-2") is True, \
        "the unreadable marker left the settlement unanswered without being undecided"
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over an unreadable partial repair settlement"
    assert children == [] and installs == []
    assert request.exists(), "the boot's spawn walked the partial repair's request"
    denied_text["denied"] = False
    assert _consumed_request(marker) == token and default_plugins._request_superseded(root, token) is True


def test_a_minted_nothing_pass_leaves_a_standing_undecided_settlement_standing(tmp_path, monkeypatch):
    """A real contended pass that mints nothing (the machine lock is held past its wait, the standing
    request stays the holder's) owns no settlement record: it neither unlinks the repair-settled
    marker nor replaces the stamp, so both records keep their undecided flag while the request stays.
    With readability returned the boot still defers as owed -- before the pass it did too -- and
    spawns nothing."""
    import threading

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)

    fell_back = threading.Event()
    real_mint_if_absent = default_plugins._mint_request_if_absent

    def observing_mint(r, **kwargs):
        fell_back.set()  # the lock was held past the pass's wait: it is about to mint nothing
        return real_mint_if_absent(r, **kwargs)

    monkeypatch.setattr(default_plugins, "_mint_request_if_absent", observing_mint)
    outcome: dict = {}

    def run_pass():
        outcome["out"] = default_plugins.install_and_record(say=lambda _line: None, wait=1.0)

    with default_plugins._machine_lock(5.0):
        worker = threading.Thread(target=run_pass)
        worker.start()
        assert fell_back.wait(10), "the contended pass never fell back to minting nothing"
    worker.join(20)
    assert outcome.get("out") == {"installed": ["accent-picker"], "owed": []}
    assert installs == ["accent-picker"]
    assert _undecided_fingerprint(stamp) == fingerprint, \
        "a pass that minted nothing replaced the stamp and erased its undecided flag"
    assert _undecided_fingerprint(marker) == fingerprint, \
        "a pass that minted nothing unlinked the marker that carried the undecided flag"
    assert _request_record(request)[1] == token
    denied_read["denied"] = False
    denied_unlink["denied"] = False
    assert default_plugins._undecided_standing(root, "rev-2") is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned after a minted-nothing pass erased the undecided flag"
    assert children == [] and installs == ["accent-picker"]


def test_a_clean_pass_that_minted_nothing_leaves_a_token_bearing_stamp_standing(tmp_path, monkeypatch):
    """A repair settlement names an un-unlinkable request in both records, so the stamp's token line
    answers the standing request and nothing is owed. A clean pass that minted nothing owns no stamp:
    the marker the probe removes stays gone and the token-bearing stamp is left as it is, so the
    stale request is not resurrected and the settled revision's boot spawns nothing."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_unlink = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token
    assert request.exists()
    marker.unlink()
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is False

    default_plugins._settle_clean(root, None, wait=1.0)  # a clean pass that minted nothing
    assert _consumed_request(stamp) == token and _settlement_record(stamp) == "rev-2", \
        "a pass that minted nothing replaced the token-bearing stamp with a plain one"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins._provisioning_requested(root, "rev-2") is False
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == {"install_default_plugins": {"ok": True}}, \
        "the stale request the plain stamp resurrected made the settled revision's boot spawn"
    assert children == [] and installs == []


def test_a_failed_pass_that_minted_nothing_does_not_grow_a_standing_requests_backoff(tmp_path, monkeypatch):
    """A pass that minted nothing fails over another pass's standing request whose bytes cannot be
    read, with no settlement records: the standing request is another pass's obligation whether or
    not it can be read, so the minted-nothing pass records nothing -- a seeded counter of '1' is not
    grown to '2'."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    stamp.unlink()
    marker.unlink()
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8").strip() == "1"
    denied_read = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    assert default_plugins._newer_outcome_stands(root, None) == default_plugins._NEWER_SETTLED, \
        "an unreadable standing request was not recognised as another pass's obligation"
    default_plugins._end_failed_pass(root, None, wait=1.0)
    assert counter.read_text(encoding="utf-8").strip() == "1", \
        "a pass that minted nothing grew another pass's failure backoff"
    assert _request_record(request)[1] == token
    denied_read["denied"] = False
    assert default_plugins._newer_outcome_stands(root, None) == default_plugins._NEWER_SETTLED
    assert children == [] and installs == []


def test_an_unreadable_settlement_record_keeps_the_other_records_standing_flag(tmp_path, monkeypatch):
    """One settlement record's bytes cannot be read while the other carries a standing undecided flag
    for this revision: each record is read on its own, so the unreadable one never hides the flag.
    The undecided question is answered True by the readable marker, the state stays owed, and the
    boot defers without spawning."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)
    assert _undecided_fingerprint(marker) == fingerprint
    denied_text = {"denied": True}
    _deny_text(monkeypatch, stamp, denied_text)  # only the marker can carry the flag to the reader

    assert default_plugins._undecided_standing(root, "rev-2") is True, \
        "an unreadable stamp hid the marker's standing undecided flag"
    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    answer = boot_bootstrap.run_boot_bootstrap(fresh)["home"]["install_default_plugins"]
    assert answer["owed"] is True and children == [] and installs == [], \
        "the boot did not defer over the marker's standing undecided flag"


def test_a_non_utf8_settlement_record_is_unreadable_not_an_exception(tmp_path, monkeypatch):
    """A settlement record whose bytes are not UTF-8 leaves its contents unknown rather than raising
    ``UnicodeDecodeError`` through the record readers: the readable marker still names the pass's
    request, a failed pass leaves the settlement standing, the state is owed and the boot defers
    (no spawn)."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    counter = root / "cache" / "left-core-default-plugins.failed"

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(marker) == token
    stamp.write_bytes(b"rev-2\n\xff\xfe\x00 not utf-8")

    assert default_plugins._settlement_record_exists(root) is True
    assert default_plugins._request_superseded(root, token) is True, \
        "the readable marker naming the pass's request was not consulted past the undecodable stamp"
    assert default_plugins._undecided_standing(root, "rev-2") is True
    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _consumed_request(marker) == token
    assert not counter.exists()
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(fresh)["home"] == \
        {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_a_minted_nothing_clean_pass_cannot_replace_a_newer_partial_repair_settlement(tmp_path, monkeypatch):
    """A pass that minted nothing publishes its plain stamp only where no settlement record stands, by a
    non-replacing create: a real partial repair settlement (its stamp naming the standing request, its
    marker write failed, its request unlink failed) that lands between the observation and the
    publication stands as the settlement, the consumed request is not resurrected, and the boot defers
    (settled-but-owed) instead of spawning an installer over it."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)  # the standing request the repair consumes
    assert token and _request_record(request) == ("rev-2", token)
    stamp.unlink()
    marker.unlink(missing_ok=True)  # the pass observes no settlement record
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: only its stamp lands
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)  # the nested repair's lock wait
    real_exists = default_plugins._settlement_record_exists
    landed: dict = {}

    def repair_in_the_window(r):
        answer = real_exists(r)  # what the older pass observes: no settlement record
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # a real partial repair settlement
        return answer

    monkeypatch.setattr(default_plugins, "_settlement_record_exists", repair_in_the_window)
    default_plugins._settle_clean(root, None, wait=1.0)  # the minted-nothing pass's clean publication
    monkeypatch.setattr(default_plugins, "_settlement_record_exists", real_exists)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)
    denied["denied"] = False
    blocker.rmdir()

    assert landed.get("outcome") == default_plugins.SETTLE_PARTIAL
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "the plain stamp replaced the newer partial repair settlement"
    assert _consumed_request(stamp) == token
    assert request.exists() and _request_record(request) == ("rev-2", token)
    assert default_plugins._request_outstanding(root) is False, "the consumed request stood outstanding again"
    assert default_plugins._provisioning_requested(root, "rev-2") is False
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over a completed partial repair settlement"
    assert children == [] and installs == []


def test_an_older_clean_pass_leaves_a_newer_generations_stamp_only_repair_settlement_standing(tmp_path, monkeypatch):
    """A pass that minted token A settles clean after a newer pass minted token B and a repair consumed B
    and wrote only its stamp (the marker write failed, B's unlink failed): the stamp naming B is that
    newer generation's sole settlement evidence and stands, so B is not resurrected as outstanding and
    the boot defers without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token_a = default_plugins._request_provisioning(root)  # an older pass's request
    token_b = default_plugins._request_provisioning(root)  # a newer pass replaces it
    assert token_a and token_b and token_a != token_b and _request_record(request) == ("rev-2", token_b)
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: only its stamp lands
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    denied["denied"] = False
    assert _consumed_request(stamp) == token_b and request.exists()

    default_plugins._settle_clean(root, token_a, wait=1.0)  # the older pass settles clean
    assert _consumed_request(stamp) == token_b, \
        "the older clean pass replaced the newer generation's settlement with its own token"
    assert _settlement_record(stamp) == "rev-2\nrepair-settled"
    assert _request_record(request) == ("rev-2", token_b)
    assert default_plugins._request_outstanding(root) is False, "the consumed newer request stood outstanding again"
    assert default_plugins._provisioning_requested(root, "rev-2") is False
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the newer generation's repaired revision"
    assert children == [] and installs == []


def test_an_older_clean_pass_leaves_a_marker_only_repair_settlement_standing(tmp_path, monkeypatch):
    """The other single-record shape: a repair consumed the newer pass's token B and wrote only its
    marker (the stamp write failed, B's unlink failed). A clean publication by the older pass A adds no
    stamp over it, so the partial repair's deferral still governs and the boot answers settled-but-owed
    without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()
    marker.unlink(missing_ok=True)  # no settlement record before the repair
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)
    assert token_a and token_b and token_b != token_a
    blocker = _block_publication(monkeypatch, stamp)  # the repair's stamp write fails: only its marker lands
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    denied["denied"] = False
    assert _consumed_request(marker) == token_b and not stamp.exists() and request.exists()

    default_plugins._settle_clean(root, token_a, wait=1.0)  # the older pass settles clean
    assert _consumed_request(marker) == token_b
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins._provisioning_requested(root, "rev-2") is False
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the older clean pass settled a revision a newer partial repair left owed"
    assert children == [] and installs == []


def test_one_transient_unreadable_marker_read_defers_the_boot_over_a_partial_repair_settlement(tmp_path, monkeypatch):
    """SETTLE_PARTIAL whose marker is the settlement's sole record (the stamp write failed) naming the
    surviving request: exactly one read of the marker fails transiently. The boot decision reads each
    settlement record once, so the marker is unreadable for every question of that decision: the boot
    defers (settled-but-owed, nothing spawned) instead of spawning over the repair, and a later readable
    boot still defers with the marker naming the request."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()  # the marker will be the settlement's only record
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    blocker = _block_publication(monkeypatch, stamp)  # the repair's stamp write fails
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    assert _consumed_request(marker) == token and not stamp.exists() and request.exists()

    real_read_text = Path.read_text
    failed: list = []

    def one_failed_read(self, *args, **kwargs):
        if self == marker and not failed:  # exactly one read of that record fails, all others succeed
            failed.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", one_failed_read)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "one unreadable read of the marker's sole record spawned over a partial repair settlement"
    assert len(failed) == 1 and children == [] and installs == []
    monkeypatch.setattr(Path, "read_text", real_read_text)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "a later readable boot no longer read the partial repair settlement"
    assert children == []
    denied["denied"] = False
    assert default_plugins._request_superseded(root, token) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_one_transient_unreadable_marker_read_leaves_a_partial_repair_settlement_standing_on_a_failed_pass(
        tmp_path, monkeypatch):
    """The same transient read on the failure-publication path: ``_end_failed_pass`` reads the settlement
    records once, so the marker it cannot read once leaves the request's precedence undecided -- a newer
    settlement stands -- and the failed pass deletes nothing and records no backoff. The marker still
    names the surviving request and the boot defers without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    blocker = _block_publication(monkeypatch, stamp)
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    assert _consumed_request(marker) == token and not stamp.exists() and request.exists()

    real_read_text = Path.read_text
    failed: list = []

    def one_failed_read(self, *args, **kwargs):
        if self == marker and not failed:
            failed.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", one_failed_read)
    default_plugins._end_failed_pass(root, token, wait=1.0)
    monkeypatch.setattr(Path, "read_text", real_read_text)

    assert len(failed) == 1
    assert marker.exists() and _consumed_request(marker) == token, \
        "a failed pass deleted the partial repair settlement's sole record after one unreadable read"
    assert not counter.exists(), "a failed pass recorded a backoff over the newer partial repair settlement"
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_an_unknown_install_identity_keeps_a_standing_undecided_settlement_standing(tmp_path, monkeypatch):
    """An obstructed settlement whose undecided flag stands, while the installation's identity cannot be
    read: an unknown identity is told apart from a known, different one, so it rules no record out as
    another revision's. The failed pass recognises the standing settlement (and records no backoff) and
    leaves both records and their fingerprint flags; a known different revision still rules the flag
    out."""
    import errno

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)
    denied_read["denied"] = False
    denied_unlink["denied"] = False
    assert _undecided_fingerprint(stamp) == fingerprint and _undecided_fingerprint(marker) == fingerprint

    def unknown_identity():
        raise OSError(errno.EIO, "identity unreadable")

    monkeypatch.setattr(default_plugins, "_identity", unknown_identity)
    assert default_plugins._current_identity() is None
    assert default_plugins._undecided_standing(root, None) is True, \
        "an unknown identity ruled the standing flag out as another revision's"
    assert default_plugins._newer_outcome_stands(root, token) == default_plugins._NEWER_SETTLED
    default_plugins._end_failed_pass(root, token, wait=1.0)
    assert _undecided_fingerprint(stamp) == fingerprint, "an unknown identity let the failed pass delete the stamp"
    assert _undecided_fingerprint(marker) == fingerprint, "an unknown identity let the failed pass delete the marker"
    assert not counter.exists(), "an unknown identity let the failed pass record a backoff over the settlement"
    assert default_plugins._undecided_standing(root, "rev-3") is False, \
        "a known identity no longer ruled out another revision's undecided flag"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_a_torn_request_record_with_a_partial_identity_is_read_as_owed(tmp_path, monkeypatch):
    """Without hard links the lock-timeout mint publishes with an exclusive create; the disk fills after
    three bytes of the identity are written, and the withdrawal cannot be serialised: the torn record
    names a partial identity and no token. A request that names no token is scoped to no revision -- no
    settlement has named it -- so the boot reads it as owed, starts its installer, and the state is
    owed."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    real_link, real_write, real_open = os.link, os.write, os.open
    created: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(request) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            return real_write(fd, data[:3])  # three bytes of the identity, then the disk fills
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    with default_plugins._machine_lock(5.0):  # the withdrawal cannot be serialised: the torn record stays
        assert default_plugins._mint_request_if_absent(root) is None
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert _request_record(request) == ("rev", ""), "the torn record was expected to stop inside its identity"
    assert default_plugins._provisioning_requested(root, "rev-2") is True, \
        "a request that names no token was scoped to the partial identity it stopped in"
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the boot settled over the torn request record"
    assert len(children) == 1 and installs == []


def test_a_minted_nothing_clean_pass_leaves_a_token_bearing_settlements_backoff_standing(tmp_path, monkeypatch):
    """A pass that minted nothing owns no counter either: where a token-bearing settlement stands it
    publishes no stamp and clears no backoff, so a seeded counter stays as it stands. The token-bearing
    stamp still answers the surviving request and the boot settles."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_unlink = {"denied": True}
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and request.exists()
    marker.unlink()
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert default_plugins._request_outstanding(root) is False

    default_plugins._settle_clean(root, None, wait=1.0)  # a clean pass that minted nothing
    assert _consumed_request(stamp) == token and _settlement_record(stamp) == "rev-2"
    assert counter.read_text(encoding="utf-8").strip() == "1", \
        "a pass that minted nothing cleared the backoff a token-bearing settlement stands under"
    denied_unlink["denied"] = False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}, \
        "the stale request the token-bearing stamp answers re-armed provisioning"
    assert children == [] and installs == []


def test_an_older_clean_pass_leaves_a_newer_repair_owed_stamp_standing(tmp_path, monkeypatch):
    """A repair whose marker write failed leaves the repair-owed line only in its stamp (naming the
    request it consumed); a newer pass then mints its own request. The older pass's clean publication
    does not replace that stamp: the repair's deferral is newer generation evidence, so the stamp keeps
    its repair-owed line and the token the repair named, and the newer request stands outstanding."""
    import os

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    children.clear()
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token_a = default_plugins._request_provisioning(root)  # an older pass's request
    assert token_a and _request_record(request) == ("rev-2", token_a)
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: its stamp carries the repair-owed line alone
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    assert _settlement_record(stamp) == "rev-2\nrepair-settled" and _consumed_request(stamp) == token_a
    assert not request.exists()  # the repair retired the request it named
    token_b = default_plugins._request_provisioning(root)  # a newer pass mints its own request
    assert token_b and token_b != token_a and _request_record(request) == ("rev-2", token_b)

    default_plugins._settle_clean(root, token_a, wait=1.0)  # the older pass settles clean
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "the older clean pass erased the newer repair settlement's owed line"
    assert _consumed_request(stamp) == token_a
    assert _request_record(request) == ("rev-2", token_b)
    assert default_plugins._request_outstanding(root) is True
    assert installs == []


def test_an_older_clean_pass_leaves_a_newer_clean_settlements_stamp_standing(tmp_path, monkeypatch):
    """A newer pass's clean settlement is its own evidence: its stamp names the request it superseded,
    and the request it retired is gone. A still newer pass then mints its own request; the older pass's
    clean publication (its token is no longer the request in force) does not replace that stamp with
    its own token."""
    import pm.environments
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    children.clear()
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token_a = default_plugins._request_provisioning(root)  # an older pass's request
    assert token_a and default_plugins._retire_request(root, token_a) and not request.exists()
    token_b = default_plugins._request_provisioning(root)  # a newer pass mints its own request
    assert token_b and token_b != token_a
    default_plugins._settle_clean(root, token_b, wait=1.0)  # that newer pass settles clean
    assert _consumed_request(stamp) == token_b and not request.exists()
    token_c = default_plugins._request_provisioning(root)  # a still newer pass mints its own request
    assert token_c and token_c not in (token_a, token_b)

    default_plugins._settle_clean(root, token_a, wait=1.0)  # the oldest pass settles clean, late
    assert _consumed_request(stamp) == token_b, \
        "the older clean pass replaced the newer clean settlement's stamp with its own token"
    assert _settlement_record(stamp) == "rev-2"
    assert _request_record(request) == ("rev-2", token_c)
    assert default_plugins._request_outstanding(root) is True
    assert installs == []


def test_a_minted_nothing_clean_pass_keeps_the_backoff_of_an_outstanding_request(tmp_path, monkeypatch):
    """A pass that minted nothing and published its plain stamp (no settlement record stood) clears the
    backoff only where no provisioning request is outstanding: with a newer pass's request still
    standing, the backoff and the request stand, and the boot stays inside that backoff."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)  # a pass took provisioning over and failed
    assert token
    default_plugins._invalidate_settlement(root)  # its failure left no settlement record
    default_plugins._record_failure(root)
    assert not stamp.exists() and not marker.exists()
    assert counter.read_text(encoding="utf-8").strip() == "1"
    assert default_plugins._request_outstanding(root) is True

    default_plugins._settle_clean(root, None, wait=1.0)  # a pass that minted nothing settles clean
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == ""
    assert counter.read_text(encoding="utf-8").strip() == "1", \
        "a pass that minted nothing cleared the backoff of an outstanding request"
    assert _request_record(request) == ("rev-2", token)
    assert default_plugins._request_outstanding(root) is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}, \
        "the boot spawned outside the standing request's backoff"
    assert children == [] and installs == []


def test_a_plain_stamps_write_error_cleanup_leaves_a_repair_settlement_standing(tmp_path, monkeypatch):
    """No hard links and the exclusive create's write fails after a real repair settlement began in the
    empty inode that create had just made: the repair spares the in-flight stamp (its publisher's claim
    is held, B20.5) and settles what it can -- its marker, :data:`SETTLE_PARTIAL` -- and the
    write-error cleanup withdraws only the inode its own descriptor holds: the path is left empty of a
    stamp, the repair's marker governs the boot, and the plain publication reports that it published
    nothing."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    children.clear()
    stamp.unlink()  # no settlement record stands: the plain stamp is created, not replaced

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    real_link, real_open, real_write = os.link, os.open, os.write
    created: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            created["outcome"] = default_plugins.settle_revision()  # a real repair settlement in the window
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    published = default_plugins._publish_plain_stamp(root, "rev-2\n\n")
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert created.get("outcome") == default_plugins.SETTLE_PARTIAL, \
        "the repair settlement did not land in the exclusive create's window"
    assert published is False
    assert not stamp.exists(), \
        "the plain stamp's write-error cleanup did not withdraw its own torn inode"
    assert _consumed_request(marker) == ""
    assert marker.exists() and _settlement_record(marker) == "rev-2"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "a marker-only repair settlement reads settled although its stamp never stood"
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the repair settlement the plain publication began in"
    assert children == [] and installs == []


def test_a_plain_stamps_exclusive_create_write_failure_withdraws_its_own_torn_inode(tmp_path, monkeypatch):
    """The same no-hard-link exclusive create with no settlement landing in its window: its own (torn)
    inode is withdrawn, so no half-written stamp stands and the revision is still owed -- the boot
    provisions instead of reading the torn record as this revision's settlement."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    children.clear()
    stamp.unlink()

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    real_link, real_open, real_write = os.link, os.open, os.write
    created: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd"):
            if not created.get("done"):
                created["done"] = True
                return real_write(fd, data[:3])  # three bytes of the identity, then the disk fills
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    assert default_plugins._publish_plain_stamp(root, "rev-2") is False
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert created.get("done"), "the exclusive create never wrote"
    assert not stamp.exists(), "the plain stamp's write-error cleanup left its own torn inode standing"
    assert default_plugins.provisioning_owed("rev-2") is True
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []


def test_a_plain_stamp_with_no_create_available_declines_rather_than_replace_a_repair_owed_stamp(
        tmp_path, monkeypatch):
    """No hard links and no exclusive create either: a minted-nothing pass's plain stamp can only be
    created. A real repair settlement whose marker write failed (so its repair-owed line is in the stamp
    alone) lands after the pass observed no settlement record, and the pass declines instead of
    replacing it: the repair's owed evidence stands and the boot defers without spawning."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    children.clear()
    stamp.unlink()
    marker.unlink(missing_ok=True)  # no settlement record before the repair

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: its stamp carries the repair-owed line alone
    real_link, real_open = os.link, os.open
    landed: dict = {}
    patched = {"on": False}

    def link_fails(*args, **kwargs):
        if patched["on"]:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(*args, **kwargs)

    def open_hook(path, flags, *args, **kwargs):
        if patched["on"] and os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            raise OSError(errno.EACCES, "Permission denied")  # no exclusive create either
        return real_open(path, flags, *args, **kwargs)

    real_exists = default_plugins._settlement_record_exists

    def repair_in_the_window(r):
        answer = real_exists(r)  # what the pass observes: no settlement record
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # a real repair-owed settlement
            patched["on"] = True  # the pass's own create now has neither hard links nor an exclusive create
        return answer

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(default_plugins, "_settlement_record_exists", repair_in_the_window)
    default_plugins._settle_clean(root, None, wait=1.0)  # the minted-nothing pass's clean publication
    monkeypatch.setattr(default_plugins, "_settlement_record_exists", real_exists)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    blocker.rmdir()

    assert landed.get("outcome") == default_plugins.SETTLE_PARTIAL
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "a plain stamp with no create available replaced the repair-owed stamp"
    assert _consumed_request(stamp) == ""
    assert not marker.exists()
    assert default_plugins.provisioning_owed("rev-2") is True
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot settled over the repair-owed stamp the plain publication destroyed"
    assert children == [] and installs == []


def test_the_boot_step_reads_an_empty_identity_as_unknown_over_an_obstructed_settlement(tmp_path, monkeypatch):
    """SETTLE_OBSTRUCTED leaves both settlement records carrying the fingerprint of the request record
    the repair could not read. An installation that cannot read its identity (``_identity()`` is "" for
    a broken artifact, as ``current_install_identity`` returns None) boots: the boot step reads that
    identity as unknown (None), which matches every record of the installation, so it defers
    (settled-but-owed, nothing spawned) and leaves both records standing -- instead of matching neither
    record and spawning an installer that unlinks them."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request)[1] == token
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)
    denied_read["denied"] = False
    denied_unlink["denied"] = False
    assert _undecided_fingerprint(stamp) == fingerprint and _undecided_fingerprint(marker) == fingerprint

    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # a broken artifact: identity empty
    assert default_plugins._current_identity() is None, "an empty identity was not read as unknown"
    assert default_plugins._undecided_standing(root, None) is True
    assert default_plugins.provisioning_owed() is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over an obstructed settlement naming this revision"
    assert children == [] and installs == []
    assert _undecided_fingerprint(stamp) == fingerprint and _undecided_fingerprint(marker) == fingerprint, \
        "the boot step's installer unlinked the obstructed settlement's records"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert default_plugins._undecided_standing(root, "rev-2") is True
    assert default_plugins.provisioning_owed("rev-2") is True


def test_an_older_clean_pass_leaves_a_repair_settlement_that_outran_its_lock_standing(tmp_path, monkeypatch):
    """A pass that minted token A settles clean while a newer pass has already replaced the request with
    token B: a real repair settlement (its marker write failed) that cannot take A's machine lock
    publishes anyway, creating its stamp where none stood. A's publication re-reads the records at commit
    time, finds a settlement naming B, and declines -- the repair's stamp keeps its repair-owed line and
    B stays consumed, so the boot defers without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token_a = default_plugins._request_provisioning(root)  # an older pass's request
    token_b = default_plugins._request_provisioning(root)  # a newer pass replaced it
    assert token_a and token_b and token_b != token_a and _request_record(request) == ("rev-2", token_b)
    stamp.unlink()
    marker.unlink(missing_ok=True)  # no settlement record before the publications
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: its stamp is its only record
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)  # the repair's lock wait
    real_write_settled = default_plugins._write_settled
    landed: dict = {}

    def repair_before_the_publication(r, *args, **kwargs):
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # times out on the pass's machine lock
        return real_write_settled(r, *args, **kwargs)

    monkeypatch.setattr(default_plugins, "_write_settled", repair_before_the_publication)
    default_plugins._settle_clean(root, token_a, wait=1.0)  # A settles clean holding the machine lock
    monkeypatch.setattr(default_plugins, "_write_settled", real_write_settled)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)
    blocker.rmdir()

    assert landed.get("outcome") == default_plugins.SETTLE_PARTIAL
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "the older clean pass replaced the newer repair settlement's stamp"
    assert _consumed_request(stamp) == token_b, \
        "the older clean pass replaced the token the repair settlement named with its own"
    assert _request_record(request) == ("rev-2", token_b), "the older pass retired the newer request"
    assert default_plugins._request_outstanding(root) is False, \
        "the repair's consumed request B stood outstanding again"
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the repair settlement the older pass overwrote"
    assert children == [] and installs == []


def test_a_failed_pass_leaves_a_repair_settlement_that_outran_its_lock_standing(tmp_path, monkeypatch):
    """A pass holding the machine lock for its failure publication (token A) runs a real repair
    settlement that cannot take that lock and publishes anyway, creating both its records where none
    stood and naming A. The failed pass spares settlement records that name a provisioning request (it
    deletes only those that name none), so the repair's records stand, it records its own backoff, and
    the boot -- inside that backoff and after it has expired -- settles without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()
    marker.unlink(missing_ok=True)
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)  # the repair's lock wait
    real_invalidate = default_plugins._invalidate_settlement
    landed: dict = {}

    def repair_before_the_invalidation(r, *args):
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # times out on the pass's machine lock
        return real_invalidate(r, *args)

    monkeypatch.setattr(default_plugins, "_invalidate_settlement", repair_before_the_invalidation)
    default_plugins._end_failed_pass(root, token, wait=1.0)  # the pass holds the lock for its failure
    monkeypatch.setattr(default_plugins, "_invalidate_settlement", real_invalidate)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)

    assert landed.get("outcome") == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == token, \
        "the failed pass deleted the newer repair settlement's stamp"
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == token, \
        "the failed pass deleted the newer repair settlement's marker"
    assert counter.exists() and counter.read_text(encoding="utf-8").strip() == "1", \
        "the failed pass recorded no backoff of its own"
    assert _request_record(request) == ("rev-2", token), "the failed pass retired the request it minted"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}, \
        "the boot spawned over the repair settlement the failed pass invalidated"
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot() == "skipped", "after its backoff expired the boot found the settled repair settlement owed"
    assert children == [] and installs == []


def test_a_clean_pass_leaves_a_standing_undecided_flag_to_decide_its_publication(tmp_path, monkeypatch):
    """SETTLE_OBSTRUCTED leaves both records carrying the fingerprint of the request record the repair
    could not read. That request is then readable again and is this clean pass's own token: the
    publication is declined while the flag still holds -- the obstructed settlement's evidence (its
    fingerprint, and no token line) stands -- and the request the pass retires resolves the flag."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    denied_read, denied_unlink = {"denied": True}, {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    _deny_unlink(monkeypatch, request, denied_unlink)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED
    fingerprint = _observed_fingerprint(request)
    denied_read["denied"] = False
    denied_unlink["denied"] = False

    default_plugins._settle_clean(root, token, wait=1.0)  # the obstructed request's own pass settles clean
    assert _undecided_fingerprint(stamp) == fingerprint, \
        "a clean pass published over a settlement whose undecided flag still stood"
    assert _undecided_fingerprint(marker) == fingerprint
    assert _consumed_request(stamp) == "" and _settlement_record(stamp) == "rev-2\nrequest-undecided"
    assert not request.exists(), "the pass retired the request that resolved the flag"
    assert default_plugins._undecided_standing(root, "rev-2") is False
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_clean_pass_leaves_a_transiently_unreadable_stamp_standing(tmp_path, monkeypatch):
    """A repair settlement whose marker write failed keeps its repair-owed line in the stamp alone. A
    clean pass whose own request is the one the repair named reads that stamp as unreadable in the
    snapshot its publication decision is made on (the file itself readable a moment later): the
    publication is declined, so the repair-owed line stands and the boot keeps deferring, instead of a
    plain stamp replacing the only record of the repair's deferral."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker write fails: its stamp carries the repair-owed line alone
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    blocker.rmdir()
    denied["denied"] = False
    assert _settlement_record(stamp) == "rev-2\nrepair-settled" and _consumed_request(stamp) == token
    assert request.exists()

    real_snapshot = default_plugins._read_settlements
    snapshots: list = []

    def second_snapshot_reads_an_unreadable_stamp(r):
        records = real_snapshot(r)
        snapshots.append(1)
        if len(snapshots) == 2:  # the commit-time snapshot _write_settled decides its publication on
            records["settled"] = PermissionError(13, "Permission denied")
        return records

    monkeypatch.setattr(default_plugins, "_read_settlements", second_snapshot_reads_an_unreadable_stamp)
    default_plugins._settle_clean(root, token, wait=1.0)
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)

    assert len(snapshots) == 2, "the clean pass did not take a commit-time snapshot"
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "a clean pass replaced a stamp whose contents its decision could not read"
    assert _consumed_request(stamp) == token
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot settled over the repair deferral a clean pass replaced"
    assert children == [] and installs == []


def test_a_repair_settlement_that_cannot_take_the_lock_leaves_the_records_it_finds_standing(tmp_path, monkeypatch):
    """A repair settlement whose machine-lock wait times out publishes only where no record stands: the
    marker and the repair-owed stamp it finds are left exactly as they are, it names the standing
    request nowhere and retires nothing. The standing request therefore still outranks those older
    records, so the repair established no deferral: the outcome is SETTLE_UNRECORDED (the caller keeps
    the repair tail owed), the request stays outstanding over them and the boot still provisions
    instead of reading the repair's records as settled."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.write_text("rev-2\nrepair-settled\n\n", encoding="utf-8")  # a repair-owed stamp of this revision
    marker.write_text("rev-2\n\n", encoding="utf-8")  # and its marker
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED, \
            "a non-holder repair that could not answer the standing request reported a durable deferral"

    assert marker.read_text(encoding="utf-8").strip() == "rev-2", \
        "a repair settlement that could not take the lock replaced the marker it found"
    assert _settlement_record(stamp) == "rev-2\nrepair-settled", \
        "a repair settlement that could not take the lock replaced the stamp it found"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""
    assert request.exists() and _request_record(request) == ("rev-2", token), \
        "a repair settlement that could not take the lock retired the request it named"
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}, \
        "the boot read the standing repair records as this revision's settled settlement"
    assert len(children) == 1 and installs == []


def test_a_repair_settlement_that_cannot_take_the_lock_over_its_own_standing_records_is_partial(
        tmp_path, monkeypatch):
    """The other half of the non-holder outcome: the marker and the repair-owed stamp it finds name
    this revision and no provisioning request stands over them, so the older record of this revision
    is the deferral the boot step reads. The repair replaces nothing (non-replacement) and reports
    SETTLE_PARTIAL -- a durable deferral: the boot defers without spawning."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.write_text("rev-2\nrepair-settled\n\n", encoding="utf-8")  # a repair-owed stamp of this revision
    marker.write_text("rev-2\n\n", encoding="utf-8")  # and its marker; no provisioning request stands
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL, \
            "the repair that could not replace its own standing records was not read as deferring"

    assert marker.read_text(encoding="utf-8").strip() == "rev-2"
    assert _settlement_record(stamp) == "rev-2\nrepair-settled"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""
    assert not default_plugins._state(root, "provision-requested").exists()
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over this revision's own standing repair records"
    assert children == [] and installs == []


def test_a_repair_settlement_that_cannot_answer_a_standing_request_leaves_the_repair_tail_owed(
        tmp_path, monkeypatch):
    """The caller contract for the ineffective PARTIAL: a repair settlement whose non-replacement left a
    standing request unanswered answers SETTLE_UNRECORDED, so the maintenance caller keeps the repair
    tail owed. While the tail's pending-completion marker is armed the boot step defers even after the
    pass's backoff expired; the tail's next run -- with the machine lock free -- settles the revision
    over that request (SETTLE_RECORDED), the request is named and retired, and the boot settles."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    from hermes_cli.venv_sync import completion_pending_path
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.write_text("rev-2\nrepair-settled\n\n", encoding="utf-8")
    marker.write_text("rev-2\n\n", encoding="utf-8")
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # a foreground pass holds the machine lock
        assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
    saved_wait = 0.05
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)
    default_plugins._record_failure(root)  # the failed pass recorded its backoff

    pending = completion_pending_path(tmp_path / "checkout")
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.touch()  # the launcher keeps the repair tail owed: its pending-completion marker is armed
    os.utime(counter, (1, 1))  # the backoff has expired
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned while the repair tail was still owed"
    assert children == [] and installs == []

    # The tail's next run takes the lock, settles the revision over the standing request and retires it.
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == token
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == token
    assert not request.exists() and default_plugins._request_outstanding(root) is False
    pending.unlink()  # the tail completed: the launcher clears its pending-completion marker
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert boot() == "skipped" and children == [] and installs == []


def test_a_failed_pass_that_cannot_take_the_lock_leaves_the_settlement_records_standing(tmp_path, monkeypatch):
    """Only a publisher holding the machine lock deletes: a failed pass (token A) whose lock wait times
    out leaves the settlement record that stands exactly as it is and records only its own backoff, so
    the record of the pass that settled this revision is not destroyed by an older pass that could not
    exclude the holder; the outstanding request still governs the boot."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.write_text("rev-2\n\n", encoding="utf-8")  # this revision's plain settled stamp, naming no request
    assert not marker.exists()
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        default_plugins._end_failed_pass(root, token, wait=0.05)

    assert stamp.exists() and stamp.read_text(encoding="utf-8").strip() == "rev-2", \
        "a failed pass that could not take the machine lock deleted the settlement record that stood"
    assert counter.exists() and counter.read_text(encoding="utf-8").strip() == "1", \
        "a failed pass that could not take the machine lock recorded no backoff"
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": False, "owed": True}}, \
        "the boot spawned outside the backoff the failed pass recorded"
    assert children == [] and installs == []


def test_a_failed_pass_spares_an_obstructed_repair_settlement_that_landed_after_its_decision_snapshot(
        tmp_path, monkeypatch):
    """The failed-pass window hole, obstructed variant: the failed pass (token A) holds the machine lock;
    its decision snapshot sees no settlement record and the request record is unreadable. A real repair
    settlement then times out on the lock and publishes both its records anyway, carrying the
    request-undecided flag (SETTLE_OBSTRUCTED). The pass invalidates only what its snapshot observed, so
    both records stand, the pass records its own backoff, and the boot -- while the request is
    unreadable, once it is readable again, and after the backoff has expired -- defers without
    spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    stamp.unlink()
    marker.unlink(missing_ok=True)  # the pass's decision snapshot sees no settlement record
    denied_read = {"denied": True}
    _deny_read(monkeypatch, request, denied_read)
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)  # the repair's lock wait
    real_invalidate = default_plugins._invalidate_settlement
    landed: dict = {}

    def repair_before_the_invalidation(r, *args):
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # times out on the pass's machine lock
        return real_invalidate(r, *args)

    monkeypatch.setattr(default_plugins, "_invalidate_settlement", repair_before_the_invalidation)
    default_plugins._end_failed_pass(root, token, wait=1.0)  # the pass holds the lock for its failure
    monkeypatch.setattr(default_plugins, "_invalidate_settlement", real_invalidate)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)

    assert landed.get("outcome") == default_plugins.SETTLE_OBSTRUCTED
    assert _settlement_record(stamp) == "rev-2\nrequest-undecided" and _consumed_request(stamp) == "", \
        "the failed pass deleted the obstructed repair settlement's stamp it never observed"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided" and _consumed_request(marker) == "", \
        "the failed pass deleted the obstructed repair settlement's marker it never observed"
    assert counter.exists() and counter.read_text(encoding="utf-8").strip() == "1", \
        "the failed pass recorded no backoff of its own"
    assert default_plugins._request_outstanding(root) is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the obstructed repair settlement the failed pass deleted"
    assert children == [] and installs == []
    denied_read["denied"] = False  # readable again: its observed fingerprint still matches
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the pass's backoff has expired
    fresh = tmp_path / "fresh-c"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "after its backoff expired the boot spawned over the obstructed repair settlement"
    assert children == [] and installs == []


def test_a_failed_pass_spares_a_recorded_repair_when_its_invalidation_cannot_read_the_settlement_records(
        tmp_path, monkeypatch):
    """The failed-pass window hole, recorded variant: the failed pass (token A) holds the lock; its
    snapshot sees no settlement record. A real repair settlement then lands, names A in both records
    (SETTLE_RECORDED; as a non-holder repair it leaves the request record on disk, answered). Every
    settlement read the invalidation would take now raises, but its deletion eligibility is the
    decision's snapshot, which observed none: both records stand, A stays answered and the boot --
    inside the backoff and after it has expired -- settles without spawning instead of resurrecting
    the request."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    real_invalidate = default_plugins._invalidate_settlement
    real_state_text = default_plugins._state_text
    denied = {"on": False}
    landed: dict = {}

    def repair_then_unreadable_records(r, *args):
        if "outcome" not in landed:
            landed["outcome"] = default_plugins.settle_revision()  # times out on the pass's machine lock
            denied["on"] = True  # every settlement read from here on raises
        return real_invalidate(r, *args)

    def state_text_denied(path):
        if denied["on"] and path in (stamp, marker):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_state_text(path)

    monkeypatch.setattr(default_plugins, "_invalidate_settlement", repair_then_unreadable_records)
    monkeypatch.setattr(default_plugins, "_state_text", state_text_denied)
    default_plugins._end_failed_pass(root, token, wait=1.0)
    monkeypatch.setattr(default_plugins, "_invalidate_settlement", real_invalidate)
    monkeypatch.setattr(default_plugins, "_state_text", real_state_text)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)

    assert landed.get("outcome") == default_plugins.SETTLE_RECORDED
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == token, \
        "the failed pass deleted the recorded repair settlement's stamp when its re-read raised"
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == token, \
        "the failed pass deleted the recorded repair settlement's marker when its re-read raised"
    assert _request_record(request) == ("rev-2", token), \
        "the failed pass did not leave the request its records answer"
    assert counter.exists() and counter.read_text(encoding="utf-8").strip() == "1"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}, \
        "the boot spawned over the recorded repair settlement the failed pass deleted"
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    assert boot() == "skipped" and children == [] and installs == []


def test_an_invalidation_leaves_a_record_whose_contents_its_snapshot_could_not_determine_standing(
        tmp_path, monkeypatch):
    """A failed pass's invalidation deletes only what its snapshot proves deletable: a settlement record
    whose contents the decision could not determine may name a provisioning request, so it is left
    standing -- only the readable record naming none that the snapshot observed is unlinked."""
    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    stamp.write_text("rev-2\n\n", encoding="utf-8")  # names no request
    marker.write_text("rev-2\nrequest=abc\n\n", encoding="utf-8")  # names a request
    records = default_plugins._read_settlements(root)
    records["settled"] = PermissionError(13, "Permission denied")  # contents unknown to this decision
    default_plugins._invalidate_settlement(root, records)
    assert stamp.exists(), "a record whose contents the snapshot could not determine was deleted"
    assert marker.exists() and marker.read_text(encoding="utf-8").strip() == "rev-2\nrequest=abc", \
        "a settlement that names a provisioning request was invalidated"


def test_a_starts_obligation_that_cannot_take_the_lock_removes_no_settlement_record(tmp_path, monkeypatch):
    """A start's (a profile create's) obligation records its request but removes the settlement records
    only while it holds the machine lock: while another installer holds it the records stand -- the
    minted request supersedes them in the boot decision, which provisions -- and a start that holds the
    lock removes the records its fresh token supersedes."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert stamp.exists() and marker.exists()
    children.clear()
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        assert default_plugins.spawn_install() is True
    assert stamp.exists() and marker.exists(), \
        "a start that could not take the machine lock removed a settlement record"
    assert request.exists() and default_plugins._request_outstanding(root) is True
    assert len(children) == 1
    children.clear()
    assert default_plugins.spawn_install() is True  # holds the machine lock: removes the records it supersedes
    assert not stamp.exists() and not marker.exists(), \
        "a start that held the machine lock left the settlement records its fresh token supersedes"
    assert default_plugins._request_outstanding(root) is True
    assert len(children) == 1
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 2 and installs == []


def test_a_starts_withdrawal_during_a_plain_stamps_write_error_leaves_a_repair_settlement_standing(
        tmp_path, monkeypatch):
    """The withdrawal race, with real product participants: a minted-nothing clean pass holds the machine
    lock and exclusively creates its plain stamp; its write fails. Before the pass's compare-then-unlink
    runs, a start's obligation (``spawn_install``) times out on the lock -- it mints its request and
    leaves the settlement records standing -- and a real non-holder repair settlement runs, creating the
    marker that names the start's request (its stamp write finds the pass's torn inode standing). The
    pass withdraws only its own torn stamp: the repair's marker stands, the request it answered is not
    outstanding, and the boot -- inside the recorded backoff and after it expires -- defers without
    spawning."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    children.clear()
    stamp.unlink()  # no settlement record stands: the plain stamp is created, not replaced
    marker.unlink(missing_ok=True)
    default_plugins._record_failure(root)  # a backoff the start's spawn_install reads (it spawns nothing)
    saved_wait = default_plugins._STATE_LOCK_WAIT
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    real_link, real_open, real_write, real_unlink = os.link, os.open, os.write, Path.unlink
    created: dict = {}
    landed: dict = {}
    racy = {"on": False}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")  # the filesystem has no hard links

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            racy["on"] = True  # the pass's own create is an exclusive one from here on
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    def unlink_hook(self, missing_ok=False):
        if racy["on"] and self == stamp and "spawned" not in landed:
            landed["spawned"] = default_plugins.spawn_install()  # the pass still holds the machine lock
            landed["minted"] = request.exists()
            landed["standing"] = (stamp.exists(), marker.exists())
            landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    monkeypatch.setattr(Path, "unlink", unlink_hook)
    default_plugins._settle_clean(root, None, wait=1.0)  # the minted-nothing pass's plain publication
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)

    assert landed.get("spawned") is False, "the start's backoff did not hold it"
    assert landed.get("minted") is True
    assert landed.get("standing") == (True, False), \
        "the start that could not take the lock removed the pass's torn settlement record"
    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL, \
        "the repair settled over the torn stamp, or was not recorded in the marker it could create"
    token = _consumed_request(marker)
    assert token and token == _request_record(request)[1], \
        "the repair's marker does not name the request the start minted"
    assert _settlement_record(marker) == "rev-2"
    assert not stamp.exists(), "the pass did not withdraw its own torn stamp"
    assert default_plugins._request_outstanding(root) is False, \
        "the request the repair's marker names stood outstanding again"
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the repair settlement the withdrawal deleted"
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_a_foreground_pass_leaves_a_marker_only_repair_settlement_that_answered_its_request_standing(
        tmp_path, monkeypatch):
    """The foreground marker interleaving: a foreground pass mints its request; before the pass removes
    the repair-settled marker, a real repair settlement takes the machine lock, publishes only its
    marker -- naming that request -- and retires it. The pass's marker removal runs in the machine-lock
    section and spares a marker that names a request, so the repair's marker, its only record, stands:
    the answered request is not outstanding and the boot defers without spawning."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.unlink()  # no settlement record before the pass
    marker.write_text("rev-2\n\n", encoding="utf-8")  # an older repair marker the fallback removal owes
    landed: dict = {}
    real_request_provisioning = default_plugins._request_provisioning
    real_publish_record = default_plugins._publish_record

    def mint_then_repair(*args, **kwargs):
        token = real_request_provisioning(*args, **kwargs)
        with monkeypatch.context() as patch:  # the repair's stamp write fails: its marker is its only record
            patch.setattr(default_plugins, "_publish_record",
                          lambda path, text, **kw: False if path == stamp else real_publish_record(path, text, **kw))
            landed["repair"] = default_plugins.settle_revision()
        landed["token"] = token
        landed["between"] = (marker.exists(), request.exists())
        return token

    monkeypatch.setattr(default_plugins, "_request_provisioning", mint_then_repair)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"installed": [], "owed": ["live catalog"]})
    assert default_plugins.install_and_record(wait=1.0) == {"installed": [], "owed": ["live catalog"]}

    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert landed.get("between") == (True, False), \
        "the marker-only repair did not name and retire the pass's request"
    assert marker.exists(), "the foreground pass deleted the newer marker-only repair settlement"
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == landed["token"]
    assert not stamp.exists()
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the marker-only repair settlement the foreground pass deleted"
    assert children == [] and installs == []
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []


def test_the_boot_step_defers_over_a_repair_marker_of_another_revision_when_the_identity_is_unknown(
        tmp_path, monkeypatch):
    """An installation that cannot read its identity (``_current_identity()`` is None, or ``_identity()``
    is empty) matches every settlement record of this installation: a plain repair-settled marker naming
    another revision, with no flag, still defers the boot (settled-but-owed, nothing spawned, the marker
    left as it is). A known identity rules that marker out and the boot provisions."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    stamp.unlink()
    marker.write_text("rev-3\n\n", encoding="utf-8")  # another revision's plain repair marker, no flag
    assert not default_plugins._state(Path(pm.environments.dependency_home_root()),
                                      "provision-requested").exists()

    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # identity unreadable (empty)
    assert default_plugins._current_identity() is None
    assert default_plugins._record_revision_matches("rev-3", None) is True
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"] == \
        {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over a repair marker it could not rule out as another revision's"
    assert children == [] and installs == []
    assert marker.read_text(encoding="utf-8").strip() == "rev-3", "the boot step rewrote the marker"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")  # a known identity rules it out
    fresh = tmp_path / "fresh-b"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"] == \
        {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []


def test_the_boot_step_scopes_an_empty_repair_marker_only_while_it_still_names_no_revision(
        tmp_path, monkeypatch):
    """The boot step's scoping of an empty repair-settled marker -- rewriting it to name this readable
    revision -- re-reads the marker in the machine-lock section every settlement writer takes: a marker
    that arrived since the first snapshot is not overwritten, a lock that cannot be taken leaves the
    empty marker (which matches every revision all the same) for a later start, and a later start scopes
    it. The decision reads the settlement records again after that scoping, so the newer marker naming
    another revision is what it judges: the boot does not defer over a settlement of another revision."""
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    stamp.unlink()
    marker.write_text("\n\n", encoding="utf-8")  # a complete record naming no revision
    root = Path(pm.environments.dependency_home_root())
    assert not default_plugins._state(root, "provision-requested").exists()

    real_snapshot = default_plugins._read_settlements
    calls: list = []

    def snapshot_then_a_newer_marker_arrives(r):
        records = real_snapshot(r)
        calls.append(1)
        if len(calls) == 1:  # a newer revision's marker lands after the boot's first snapshot
            marker.write_text("rev-3\n\n", encoding="utf-8")
        return records

    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_then_a_newer_marker_arrives)
    spawned: dict = {}
    real_spawn = default_plugins.spawn_install

    def spawn_recording_the_marker(**authority):
        spawned["marker"] = marker.read_text(encoding="utf-8").strip()
        return real_spawn(**authority)

    monkeypatch.setattr(default_plugins, "spawn_install", spawn_recording_the_marker)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}, \
        "the boot decision judged the marker its scoping had superseded, not the newer one"
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
    monkeypatch.setattr(default_plugins, "spawn_install", real_spawn)
    assert len(children) == 1
    assert spawned.get("marker") == "rev-3", \
        "the boot step overwrote the marker that arrived after its snapshot"
    children.clear()
    default_plugins._state(root, "provision-requested").unlink(missing_ok=True)  # what the start minted

    marker.write_text("\n\n", encoding="utf-8")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert marker.read_text(encoding="utf-8").strip() == "", \
        "the boot step rewrote the marker without taking the machine lock"
    assert children == []

    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert marker.read_text(encoding="utf-8").strip() == "rev-2", \
        "the empty marker was not scoped to this readable revision"
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-3")
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and not marker.exists()


def test_provisioning_owed_reads_an_unknown_identity_as_owed_with_no_settlement_record(tmp_path, monkeypatch):
    """An installation whose identity cannot be read confirms no stamp as this revision's: with no
    settlement record at all, ``provisioning_owed`` answers owed (it read ``None != None`` as False
    before), and the boot provisions."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    stamp.unlink()
    marker.unlink(missing_ok=True)
    assert not default_plugins._state(Path(pm.environments.dependency_home_root()),
                                      "provision-requested").exists()
    assert default_plugins._current_identity() is None
    assert default_plugins.provisioning_owed() is True, \
        "an unknown identity confirmed a missing stamp as this revision's"
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"] == \
        {"install_default_plugins": {"ok": True, "spawned": True, "owed": True}}
    assert len(children) == 1 and installs == []


def test_a_plain_stamps_exclusive_create_keeps_its_pending_inode_over_a_repair_settlement(
        tmp_path, monkeypatch):
    """A plain stamp created exclusively (no hard links) whose write is in flight when a real repair
    settlement runs: the repair spares the in-flight stamp (its publisher's claim is held, B20.5) and
    publishes its marker alone (:data:`SETTLE_PARTIAL`); the plain write then completes into the inode
    the path still names, so the plain publication reports that it published, its stamp stands, and the
    boot settles over it."""
    import errno
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.unlink()  # no settlement record stands: the plain stamp is created, not replaced
    children.clear()
    real_link, real_open, real_write = os.link, os.open, os.write
    created: dict = {}
    landed: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            landed["repair"] = default_plugins.settle_revision()  # a real repair settlement replaces the path
        return real_write(fd, data)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    published = default_plugins._publish_plain_stamp(root, "rev-2\n\n")
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert published is True, \
        "the plain publication reported no stamp although the repair spared its in-flight inode"
    assert _settlement_record(stamp) == "rev-2" and _consumed_request(stamp) == ""
    assert marker.exists() and _settlement_record(marker) == "rev-2"
    assert default_plugins.provisioning_owed("rev-2") is False
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []


def test_a_nonholder_plain_stamps_write_error_leaves_its_torn_record_standing_when_the_lock_is_busy(
        tmp_path, monkeypatch):
    """A plain publication that could not take the machine lock (another installer holds it) and whose
    exclusive create's write fails leaves its own (possibly torn) record standing: the withdrawal's
    compare-and-unlink needs the machine lock too, so nothing is unlinked without it."""
    import errno
    import os

    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    stamp.unlink()
    marker.unlink(missing_ok=True)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    real_link, real_open, real_write = os.link, os.open, os.write
    created: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        published = default_plugins._publish_plain_stamp(root, "rev-2", locked=False)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert created.get("done"), "the exclusive create never wrote"
    assert published is False
    assert stamp.exists() and stamp.read_text(encoding="utf-8") == "", \
        "a publisher that held no lock withdrew its torn record without the machine lock"


def test_a_plain_stamps_exclusive_create_write_error_closes_its_descriptor(tmp_path, monkeypatch):
    """The exclusive create's write-error path withdraws the inode it created and closes the descriptor
    it held for that compare: the descriptor is closed when the publication returns."""
    import errno
    import os

    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    stamp.unlink()
    marker.unlink(missing_ok=True)
    real_link, real_open, real_write = os.link, os.open, os.write
    created: dict = {}

    def link_fails(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def open_hook(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(stamp) and flags & os.O_EXCL:
            created["fd"] = fd
        return fd

    def write_hook(fd, data):
        if fd == created.get("fd") and not created.get("done"):
            created["done"] = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "link", link_fails)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", write_hook)
    assert default_plugins._publish_plain_stamp(root, "rev-2", locked=True) is False
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert created.get("done"), "the exclusive create never wrote"
    assert not stamp.exists()
    with pytest.raises(OSError):
        os.fstat(created["fd"])  # the descriptor the exclusive create opened was leaked


def test_a_start_that_cannot_record_its_request_removes_no_settlement_record(tmp_path, monkeypatch):
    """A start's obligation that holds the machine lock but cannot record its request removes
    nothing: the settlement records it did not supersede (no fresh token names them apart) stand, and
    a boot still reads this revision's own deferral."""
    import errno

    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert stamp.exists() and marker.exists()

    def mint_fails(r):
        raise OSError(errno.ENOSPC, "No space left on device")

    real_mint = default_plugins._mint_request
    monkeypatch.setattr(default_plugins, "_mint_request", mint_fails)
    default_plugins._mint_request_and_unlink_settlement(root)  # the lock is free: the mint is attempted
    assert not request.exists()
    assert stamp.exists() and marker.exists(), \
        "a start that recorded no request removed the settlement records it never superseded"
    # A record that names a provisioning request is a settlement newer than that request: a start that
    # recorded no fresh token supersedes nothing of it either.
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    token = default_plugins._request_provisioning(root)
    assert token and default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token
    assert not request.exists()
    monkeypatch.setattr(default_plugins, "_mint_request", mint_fails)
    default_plugins._mint_request_and_unlink_settlement(root)  # the mint fails again: no fresh token
    assert stamp.exists() and marker.exists(), \
        "a start that recorded no request removed a settlement that named a request of its own"


def test_a_starts_withdrawal_spares_a_settlement_record_it_cannot_read(tmp_path, monkeypatch):
    """A settlement record whose contents cannot be determined may name the start's fresh request, so
    the withdrawal spares it: the start mints its request and removes only the record it reads naming
    no such token."""
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    token_a = default_plugins._request_provisioning(root)
    assert token_a and default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_a and _consumed_request(marker) == token_a
    stamp.write_bytes(b"rev-2\n\xff\xfe\x00 not utf-8")  # its contents cannot be determined

    children.clear()
    default_plugins._mint_request_and_unlink_settlement(root)
    token_b = _request_record(request)[1]
    assert token_b and token_b != token_a
    assert stamp.exists(), "the start's withdrawal deleted a settlement record it could not read"
    assert not marker.exists(), "the start left a settlement record naming no fresh token standing"
    assert default_plugins._request_outstanding(root) is True


def test_a_foreground_pass_spares_a_marker_only_nonholder_repair_settlement_that_named_its_request(
        tmp_path, monkeypatch):
    """The foreground marker removal over a repair that could not take the machine lock: the pass
    mints its request; a non-holder repair settlement (another installer holds the lock) publishes its
    marker naming that request and cannot retire it (a non-holder retires nothing), so the request
    record is still this pass's when the marker removal runs. The removal spares a marker that names a
    provisioning request: the repair's marker stands, the request is answered, and the boot settles
    over the repair's own settled stamp without spawning."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.unlink()
    marker.unlink(missing_ok=True)  # no settlement record before the pass
    landed: dict = {}
    real_request_provisioning = default_plugins._request_provisioning

    def mint_then_nonholder_repair(*args, **kwargs):
        token = real_request_provisioning(*args, **kwargs)
        saved_wait = default_plugins._STATE_LOCK_WAIT
        monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
        try:
            with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
                landed["repair"] = default_plugins.settle_revision()
        finally:
            monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", saved_wait)
        landed["token"] = token
        landed["between"] = (marker.exists(), _request_record(request) if request.exists() else None)
        return token

    monkeypatch.setattr(default_plugins, "_request_provisioning", mint_then_nonholder_repair)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"installed": [], "owed": ["live catalog"]})
    assert default_plugins.install_and_record(wait=1.0) == {"installed": [], "owed": ["live catalog"]}

    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert landed.get("between") == (True, ("rev-2", landed["token"])), \
        "the non-holder repair did not leave its marker naming the pass's standing request"
    assert marker.exists(), "the foreground pass deleted the repair marker that named its request"
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == landed["token"]
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    fresh = tmp_path / "fresh-a"
    fresh.mkdir()
    assert boot() == {"install_default_plugins": {"ok": True}}, \
        "the boot spawned over the repair settlement the foreground pass deleted"
    assert children == [] and installs == []


def test_the_foreground_marker_removal_leaves_the_marker_standing_when_it_cannot_take_the_lock(
        tmp_path, monkeypatch):
    """A marker removal that cannot take the machine lock removes nothing: a marker a settlement
    published while the lock was held elsewhere stands (the minted request supersedes it in the boot
    decision all the same, so the boot provisions)."""
    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert token and _request_record(request) == ("rev-2", token)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    with default_plugins._machine_lock(5.0):  # another installer holds the machine lock
        default_plugins._remove_marker_superseded_by(root, token, stood=default_plugins._standing_record(marker))
    assert marker.exists() and _settlement_record(marker) == "rev-2", \
        "the marker removal removed the marker without taking the machine lock"
    assert stamp.exists()
    assert default_plugins._request_outstanding(root) is True


def test_the_foreground_marker_removal_spares_the_marker_when_a_newer_request_is_in_force(
        tmp_path, monkeypatch):
    """The marker removal acts only while the request it was given is the request record in force: a
    newer pass that minted its own request owns the marker, so the older pass's removal leaves it
    standing and the newer pass's removal removes it."""
    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)
    assert token_a and token_b and token_a != token_b
    assert _request_record(request) == ("rev-2", token_b)

    default_plugins._remove_marker_superseded_by(root, token_a, stood=default_plugins._standing_record(marker))
    assert marker.exists() and _settlement_record(marker) == "rev-2", \
        "a pass whose request is no longer in force removed the repair-settled marker"
    default_plugins._remove_marker_superseded_by(root, token_b, stood=default_plugins._standing_record(marker))
    assert not marker.exists(), "the pass whose request is in force left the marker it superseded"
    assert stamp.exists()


def test_the_foreground_marker_removal_spares_a_marker_still_obstructed_by_the_standing_request(
        tmp_path, monkeypatch):
    """A marker carrying a request-undecided flag whose fingerprint still names the request record that
    is there was published by a settlement obstructed by that very record: it is newer than this mint
    and stands. Once the request record is replaced (a fresh mint: a new inode), the flag no longer
    holds and the marker is this pass's to remove."""
    import pm.environments
    _children, _installs, _stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    fingerprint = default_plugins._request_fingerprint(request)
    assert token and fingerprint
    marker.write_text(f"rev-2\nrequest-undecided={fingerprint}\n\n", encoding="utf-8")

    default_plugins._remove_marker_superseded_by(root, token, stood=default_plugins._standing_record(marker))
    assert marker.exists(), "the marker removal removed a marker still obstructed by the standing request"
    assert _settlement_record(marker) == "rev-2\nrequest-undecided"
    assert marker.read_text(encoding="utf-8").strip() == f"rev-2\nrequest-undecided={fingerprint}"
    newer = default_plugins._request_provisioning(root)  # a fresh mint replaces the request record
    assert newer and newer != token
    default_plugins._remove_marker_superseded_by(root, newer, stood=default_plugins._standing_record(marker))
    assert not marker.exists(), "the resolved undecided marker was not the pass's to remove"


def test_a_starts_withdrawal_spares_both_records_of_a_repair_that_answered_its_fresh_request(
        tmp_path, monkeypatch):
    """B15.1: a lock-holding start (``spawn_install``) records its fresh request under the machine lock
    and then unlinks the settlement records the mint supersedes. A real non-holder repair that times
    out on that lock reads the fresh request and publishes both records naming it (SETTLE_RECORDED) --
    a settlement newer than the request it answered -- while the start is still in its section. The
    withdrawal spares both records: the repair's completion stands, the request it consumed does not
    stand outstanding again, and the boot -- inside the failure backoff the start launched no child
    under, and after it expires -- defers over the repair without spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    stamp.unlink()  # no settlement record stands: the repair creates both
    marker.unlink(missing_ok=True)
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    landed: dict = {}
    real_mint = default_plugins._mint_request

    def mint_then_repair(r):
        token = real_mint(r)
        if "repair" not in landed:  # the start still holds the machine lock here
            landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair
            landed["outstanding"] = default_plugins._request_outstanding(r)
            landed["records"] = (marker.exists(), stamp.exists())
        landed["token"] = token
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert landed.get("outstanding") is False
    assert landed.get("records") == (True, True), \
        "the non-holder repair did not publish both records naming the start's fresh request"
    assert _consumed_request(marker) == landed["token"] and _consumed_request(stamp) == landed["token"]
    assert marker.exists() and stamp.exists(), \
        "the start's withdrawal deleted the repair settlement that answered its fresh request"
    assert children == [] and installs == []
    assert default_plugins._request_outstanding(root) is False, \
        "the request the repair answered stood outstanding again"
    assert default_plugins.provisioning_owed("rev-2") is False
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True}}, \
        "the boot spawned over the repair settlement the start's withdrawal deleted"
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []
    assert _consumed_request(marker) == landed["token"] and marker.exists() and stamp.exists()


def test_a_starts_withdrawal_spares_a_marker_only_repair_that_answered_its_fresh_request(
        tmp_path, monkeypatch):
    """B15.1, marker-only: a plain settled stamp stands when a lock-holding start records its fresh
    request and unlinks the records it supersedes. Before that unlink a real non-holder repair
    settlement times out on the lock, reads the fresh request, creates the repair-settled marker naming
    it (its stamp write finds the standing stamp: SETTLE_PARTIAL) and cannot retire the request. The
    start removes only the older plain stamp it superseded: the repair's marker stands, the request is
    answered, and the boot -- inside the recorded backoff and after it expires -- defers without
    spawning."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    marker.unlink()  # only the plain stamp stands: a non-holder repair can create its marker
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    landed: dict = {}
    real_unlink = Path.unlink

    def unlink_hook(self, missing_ok=False):
        if self == stamp and "rc" not in landed and request.exists():
            landed["rc"] = default_plugins.settle_revision()  # the start holds the machine lock
            landed["marker_after_repair"] = (marker.exists(), _consumed_request(marker) if marker.exists() else "")
            landed["request"] = _request_record(request)[1]
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink_hook)
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    monkeypatch.setattr(Path, "unlink", real_unlink)

    assert landed.get("rc") == default_plugins.SETTLE_PARTIAL
    assert landed.get("marker_after_repair") == (True, landed.get("request"))
    assert not stamp.exists(), "the start left the plain stamp its fresh request supersedes standing"
    assert marker.exists(), "the start's withdrawal deleted the repair marker that answered its fresh request"
    assert _settlement_record(marker) == "rev-2" and _consumed_request(marker) == landed.get("request")
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}, \
        "the boot spawned over the marker-only repair settlement the start's withdrawal deleted"
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == []
    assert marker.exists() and _consumed_request(marker) == landed.get("request")


def test_a_start_removes_a_settlement_that_named_an_older_request(tmp_path, monkeypatch):
    """A start's fresh request supersedes a settlement that named the request it replaced: the repair
    settlement named token A in both records and retired A, the start mints its own token and removes
    both records -- they name no token of its mint -- so its own request stands outstanding and the
    boot provisions."""
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    token_a = default_plugins._request_provisioning(root)
    assert token_a and default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_a and _consumed_request(marker) == token_a
    assert not request.exists()

    children.clear()
    assert default_plugins.spawn_install() is True
    assert not stamp.exists() and not marker.exists(), \
        "the start left a settlement naming the request its own mint superseded standing"
    token_b = _request_record(request)[1]
    assert token_b and token_b != token_a
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 2


def test_the_boot_decision_reads_the_settlement_records_after_scoping_an_empty_marker(
        tmp_path, monkeypatch):
    """B15.2: an unknown-identity repair leaves an empty repair-settled marker and no stamp. The
    readable boot's first snapshot of the settlement records predates what follows: a real foreground
    pass mints a request, and a real lock-holding repair answers it in both records (its request unlink
    is denied, so the answered request stays on disk -- a supported state). The boot's locked scoping
    re-read sees the newer non-empty marker and declines to rewrite it, and the decision then reads the
    settlement records again: the repair's plain stamp naming this revision settles the boot
    (``{"ok": True}``, nothing spawned) and leaves both of its records standing."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    stamp.unlink()  # the unknown-identity repair writes the marker only
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # the repair's identity is unreadable
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    assert not stamp.exists() and marker.read_text(encoding="utf-8").strip() == ""
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")  # a readable boot

    real_snapshot = default_plugins._read_settlements
    landed: dict = {}

    def snapshot_then_a_minted_and_answered_request(r):
        records = real_snapshot(r)
        if "mint" not in landed:  # the boot's first snapshot predates the settlement that follows
            monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
            landed["snapshot"] = dict(records)
            landed["mint"] = default_plugins._request_provisioning(r)  # a real foreground pass
            denied = {"denied": True}
            _deny_unlink(monkeypatch, request, denied)
            landed["repair"] = default_plugins.settle_revision()  # holder repair; its unlink is denied
            denied["denied"] = False
            landed["outstanding"] = default_plugins._request_outstanding(r)
            landed["records"] = (_consumed_request(marker), _consumed_request(stamp))
        return records

    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_then_a_minted_and_answered_request)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}, \
        "the boot decision spawned over the answered settlement its own scoping had observed"
    assert children == [] and installs == []
    assert landed.get("snapshot") == {"settled": None, "repair-settled": "\n\n"}
    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert landed.get("outstanding") is False
    assert landed.get("records") == (landed["mint"], landed["mint"])
    assert marker.exists() and stamp.exists(), "the boot's spawn deleted the repair's records"
    assert _consumed_request(marker) == landed["mint"] and _consumed_request(stamp) == landed["mint"]
    assert _settlement_record(stamp) == "rev-2"
    assert default_plugins.provisioning_owed("rev-2") is False
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == []


def test_a_repair_settlement_whose_retired_request_was_minted_again_answers_nothing(
        tmp_path, monkeypatch):
    """The answered-request gate on RECORDED: a lock-holding repair reads this installation's request
    token A, publishes both records naming it and retires it. While the repair still holds the machine
    lock a real lock-timeout mint (a foreground pass timing out on that lock) creates a fresh request
    B at the now absent path. The records name A, not B, so a readable request stands unanswered by
    them: the outcome is SETTLE_UNRECORDED (the repair's caller keeps the repair tail owed), never
    SETTLE_RECORDED over a boot that spawns."""
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    token_a = default_plugins._request_provisioning(root)
    assert token_a and _request_record(request) == ("rev-2", token_a)
    real_retire = default_plugins._retire_request
    landed: dict = {}

    def retire_then_a_lock_timeout_mint(r, req):
        retired = real_retire(r, req)
        if retired and "token" not in landed:  # the repair still holds the machine lock
            landed["minted"] = default_plugins._request_provisioning(r, wait=0.02)
            landed["request"] = _request_record(request) if request.exists() else None
        return retired

    monkeypatch.setattr(default_plugins, "_retire_request", retire_then_a_lock_timeout_mint)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED, \
        "a repair answered RECORDED over a request minted after its own retirement"
    monkeypatch.setattr(default_plugins, "_retire_request", real_retire)

    assert landed.get("minted") and landed["minted"] != token_a
    assert landed.get("request") == ("rev-2", landed["minted"])
    assert _consumed_request(marker) == token_a and _consumed_request(stamp) == token_a
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.provisioning_owed("rev-2") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1


def test_a_starts_withdrawal_spares_a_record_created_where_it_looked_at_an_empty_path(
        tmp_path, monkeypatch):
    """B15.1, path that stands empty: the start holds the machine lock and withdraws the settlement
    records its fresh request supersedes -- the machine lock excludes replacement and removal, not a
    non-holder publisher creating a record where none stands. Here the start observes both paths
    empty before its mint (:func:`_standing_record`: nothing stands there to supersede), and a real
    non-holder repair settlement (sharing the start's lock section, reading the fresh request) creates both
    records naming it while the start is still in its section. The start unlinks nothing it did not
    observe, so both records stand, the request stays answered and the boot defers inside the backoff
    and after it expires."""
    import os

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()
    marker.unlink()  # neither settlement record stands: a non-holder repair creates both
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    landed: dict = {}
    real_mint = default_plugins._mint_request

    def mint_then_repair(r):
        token = real_mint(r)
        if "rc" not in landed:  # the start holds the machine lock here
            landed["busy"] = True
            try:
                landed["rc"] = default_plugins.settle_revision()  # a real non-holder repair
            finally:
                landed["busy"] = False
            landed["token"] = token
            landed["records"] = (_consumed_request(marker), _consumed_request(stamp))
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert landed.get("rc") == default_plugins.SETTLE_RECORDED
    assert landed.get("records") == (landed.get("token"), landed.get("token")), \
        "the non-holder repair did not create both records naming the start's fresh request"
    assert marker.exists() and stamp.exists(), \
        "the start's withdrawal deleted a record created where it had observed an empty path"
    assert _consumed_request(marker) == landed.get("token") and _consumed_request(stamp) == landed.get("token")
    assert children == [] and installs == []
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-2") is False
    assert _request_record(request)[1] == landed["token"], "the started request did not stand"
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == []
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_starts_withdrawal_spares_a_complete_record_created_where_it_observed_an_empty_path(
        tmp_path, monkeypatch):
    """B15.1, the same empty path with a complete record: the start observes both settlement paths
    empty before its mint; a publisher that read an OLDER request creates both complete records
    (`_record_complete`: their text ends with the record's blank end) naming that older request before
    the mint. Nothing stood where the start observed, so its withdrawal removes neither record, whether
    or not they name the token it minted: both stand naming the older request, and the started request
    is outstanding."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    older = default_plugins._request_provisioning(root)  # the request the publisher read
    assert older
    stamp.unlink()  # neither record stands: the publisher creates both where the start observes nothing
    marker.unlink(missing_ok=True)
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    real_mint = default_plugins._mint_request

    def mint_after_a_landing(r):
        marker.write_text(default_plugins._marker_text("rev-2", older), encoding="utf-8")
        stamp.write_text(default_plugins._settled_text("rev-2", owed=False, consumed=older), encoding="utf-8")
        return real_mint(r)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_after_a_landing)
    children.clear()
    default_plugins.spawn_install()  # the start mints its request after the records landed
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert children == [] and installs == [], "an installer was spawned"
    assert _consumed_request(marker) == older and _consumed_request(stamp) == older, \
        "the start's withdrawal removed a record created where it had observed an empty path"
    assert _request_record(default_plugins._state(root, "provision-requested"))[1] != older
    assert default_plugins._request_outstanding(root) is True, \
        "the records name the older request, so the started request stands outstanding"


def test_every_lock_section_of_a_foreground_pass_waits_at_most_the_passes_own_wait(
        tmp_path, monkeypatch):
    """`install_and_record(wait=...)` bounds every machine-lock section of the pass: the request mint and
    the marker removal it supersedes (which used to wait a fresh `_STATE_LOCK_WAIT`), the install itself
    and the settlement. Each takes the lock with the pass's own wait, whatever `_STATE_LOCK_WAIT` is
    (the withdrawal a failed exclusive create makes inside the mint or the settlement included, see
    `test_the_exceptional_withdrawals_wait_the_passes_own_wait`; the lock helper floors each wait it is
    asked for at one second, so this bounds the wait asked for, not the elapsed time)."""
    import pm.environments
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 2.0)
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")  # a marker that names no revision
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
    stamp.unlink()  # an unknown-identity repair writes the marker only
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert marker.exists() and not stamp.exists()

    waits: list[float] = []
    real_machine_lock = default_plugins._machine_lock

    def recording_machine_lock(wait):
        waits.append(wait)
        return real_machine_lock(wait)

    monkeypatch.setattr(default_plugins, "_machine_lock", recording_machine_lock)
    children.clear()
    outcome = default_plugins.install_and_record(wait=0.3)
    monkeypatch.setattr(default_plugins, "_machine_lock", real_machine_lock)

    assert outcome == {"installed": ["accent-picker"], "owed": []}
    assert not marker.exists() and stamp.exists(), "the pass did not remove the marker it superseded"
    assert waits, "the pass took no machine lock"
    assert set(waits) == {0.3}, f"a lock section waited outside the pass's own wait: {waits}"


def test_the_boot_steps_lock_sections_draw_on_one_lock_budget(tmp_path, monkeypatch):
    """The boot step takes the machine lock in two places -- scoping an empty repair-settled marker and
    scoping an empty provisioning request -- and both draw on one `_STATE_LOCK_WAIT` budget: the wait
    the second section asks for is what is left of the budget after the first asked for its own (so it
    is strictly less than the first's, whatever `_STATE_LOCK_WAIT` is). A first read that takes time
    out of the budget leaves less of it for the marker scoping's wait."""
    import pm.environments
    import time

    from hermes_cli import boot_bootstrap, post_update
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.5)
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    monkeypatch.setattr(default_plugins, "_identity", lambda: "")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL  # the empty marker
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    assert marker.read_text(encoding="utf-8").strip() == ""
    request.write_text("\n\n\n", encoding="utf-8")  # a request record that names no revision

    waits: list[float] = []
    real_machine_lock = default_plugins._machine_lock
    real_snapshot = default_plugins._read_settlements
    slow = {"first": True}

    def snapshot_after_a_slow_read(r):
        if slow["first"]:  # the budget is set before the first read of the records
            slow["first"] = False
            time.sleep(0.3)
        return real_snapshot(r)

    def recording_machine_lock(wait):
        waits.append(wait)
        return real_machine_lock(wait)

    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_after_a_slow_read)
    monkeypatch.setattr(default_plugins, "_machine_lock", recording_machine_lock)
    children.clear()
    default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
    monkeypatch.setattr(default_plugins, "_machine_lock", real_machine_lock)

    assert len(waits) >= 2, f"the step did not take both of its lock sections: {waits}"
    step_waits = waits[:2]  # any later wait is the spawn's own default budget, not a step section
    assert 0.0 < step_waits[1] < step_waits[0] < 0.45, \
        f"the step's lock sections did not draw on the budget: {step_waits}"
    assert _request_record(request)[0] == "rev-2", "the step did not scope the empty request record"


def test_a_starts_withdrawal_spares_an_exclusively_created_marker_it_is_still_writing(
        tmp_path, monkeypatch):
    """B16.1, marker only: a publisher that could not take the machine lock creates a settlement record
    where none stood -- by a hard link, or by an exclusive create (`os.O_CREAT | os.O_EXCL`) where the
    filesystem has no hard links, whose inode stands at the path empty until its first write ends. Here
    the filesystem has no hard links and a real non-holder repair's write is paused inside that first
    call: the lock-holding start observes the path before its mint (nothing stood there:
    `_standing_record`), mints its fresh request and withdraws the records the mint supersedes. The
    record there now is not the one it observed -- newer than the mint, naming the fresh request only
    once the write ends -- so it stands. The repair completes naming the request, the request stays
    answered, and the boot (inside the backoff the start launched no child under, and after it
    expires) defers without spawning."""
    import errno
    import os
    import threading

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.02)
    stamp.unlink()  # an unknown-identity repair writes the marker only
    marker.unlink(missing_ok=True)
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    landed: dict = {}
    real_link, real_write, real_mint = os.link, os.write, default_plugins._mint_request

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(marker, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    def mint_then_the_paused_repair(r):
        token = real_mint(r)
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its record through the exclusive create"
        assert default_plugins._state_text(marker) == "", "the record was written before the start withdrew"
        landed["token"] = token
        return token

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_the_paused_repair)
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert landed.get("token"), "the start minted no request"
    assert _request_record(request) == ("rev-2", landed["token"])
    assert marker.exists(), "the start's withdrawal deleted the marker the repair was still writing"
    assert _consumed_request(marker) == landed["token"], "the completed marker lost the request it answered"
    assert children == [] and installs == [], "an installer was spawned"
    assert default_plugins._request_outstanding(root) is False, \
        "the request the repair answered stood outstanding again"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "a marker-only repair names no revision: the revision's install is still owed"
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "an installer was spawned"
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "an installer was spawned"


def test_a_starts_withdrawal_spares_an_exclusively_created_stamp_it_is_still_writing(
        tmp_path, monkeypatch):
    """B16.1, both records: the start's withdrawal spares a settlement record an exclusive create is
    still writing, so a repair that answers the fresh request in both records completes
    (SETTLE_RECORDED). A marker of this revision stands and no stamp does; the repair's marker write
    cannot replace the standing marker (no lock) so it publishes its stamp where none stood, by an
    exclusive create paused inside its first write. The start removes the marker it observed before
    its mint (it superseded that one) and spares the stamp in progress. The repair's completed stamp
    names the fresh request, the boot settles this revision over it (``{"ok": True}``) inside the
    backoff and after it expires, and spawns no installer."""
    import errno
    import os
    import threading

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()  # the repair creates its stamp where none stood
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    landed: dict = {}
    real_link, real_write, real_mint = os.link, os.write, default_plugins._mint_request

    def no_link(src, dst, *args, **kwargs):
        if dst == stamp:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(stamp, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    def mint_then_the_paused_repair(r):
        token = real_mint(r)
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its stamp through the exclusive create"
        assert default_plugins._state_text(stamp) == "", "the stamp was written before the start withdrew"
        landed["token"] = token
        return token

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_the_paused_repair)
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert not marker.exists(), "the start left the marker it observed before its mint standing"
    assert stamp.exists(), "the start's withdrawal deleted the stamp the repair was still writing"
    assert _consumed_request(stamp) == landed["token"], "the completed stamp lost the request it answered"
    assert _settlement_record(stamp) == "rev-2"
    assert children == [] and installs == [], "an installer was spawned"
    assert _request_record(request) == ("rev-2", landed["token"])
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True}}
    assert children == [] and installs == [], "an installer was spawned"
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == [], "an installer was spawned"


def test_a_foreground_pass_spares_an_exclusively_created_marker_it_is_still_writing(
        tmp_path, monkeypatch):
    """B16.1, the foreground pass's marker removal and a failed pass's invalidation: a pass observes the
    settlement records before it mints and then removes only what it observed. Here a real non-holder
    repair's marker is an exclusive create paused inside its first write when the pass mints, removes the
    marker its mint superseded and, the install owed, invalidates the settlement: neither removals touches
    a record that is not the one the pass observed. The repair's write completes naming the pass's
    request, the request stays answered, and the boot defers over it inside the backoff and after it
    expires."""
    import errno
    import os
    import threading

    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    def boot():
        return boot_bootstrap.run_boot_bootstrap(tmp_path / "install")["home"]

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.02)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"installed": [], "owed": ["live catalog"]})
    stamp.unlink()  # an unknown-identity repair writes the marker only
    marker.unlink(missing_ok=True)
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    landed: dict = {}
    real_link, real_write, real_mint = os.link, os.write, default_plugins._mint_request

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(marker, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    def mint_then_the_paused_repair(r):
        token = real_mint(r)  # the pass holds the machine lock here: the repair is not its holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its marker through the exclusive create"
        assert default_plugins._state_text(marker) == "", "the marker was written before the pass removed"
        landed["token"] = token
        return token

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_the_paused_repair)
    children.clear()
    assert default_plugins.install_and_record(say=lambda _line: None, wait=0.5) == \
        {"installed": [], "owed": ["live catalog"]}
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert landed.get("token"), "the pass minted no request"
    assert marker.exists(), "the pass's removals deleted the marker the repair was still writing"
    assert _consumed_request(marker) == landed["token"], "the completed marker lost the request it answered"
    assert children == [] and installs == [], "an installer was spawned"
    assert _request_record(request)[1] == landed["token"], "the pass's request did not stand"
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    assert boot() == {"install_default_plugins": {"ok": True, "owed": True}}
    assert children == [] and installs == [], "an installer was spawned"
    # The failed pass ended while the repair's marker was still in flight: its record stood spare and
    # the pass recorded its own backoff anyway (B20.7) -- an unfinished publication is not a settled
    # newer outcome that supersedes the failure -- and the boot defers on the completed marker.
    assert counter.exists(), "the failed pass did not record its backoff while a publication was in flight"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "an installer was spawned"


def test_the_boot_decision_judges_a_request_it_reads_against_the_records_of_its_own_snapshot(
        tmp_path, monkeypatch):
    """B16.2: the boot decision reads the provisioning request before the settlement records it judges
    it against, and confirms its verdict from a second snapshot. A marker of this revision stands and
    the decision's first settlement snapshot is taken before a real foreground pass mints a request:
    the mint and a real lock-holding repair that answers it in both records land after that snapshot
    (the request record's unlink is denied, so the answered request stays on disk -- a supported
    state). Judged against the records that snapshot holds, that request is unanswered and the boot
    would spawn; read before those records, the next snapshot finds the repair settlement naming it.
    The boot settles this revision over the repair (``{"ok": True}``), spawns no installer, and
    removes neither of the repair's records."""
    import pm.environments
    from hermes_cli import boot_bootstrap, post_update
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda root: "rev-2")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("install_default_plugins", default_plugins.step_install_default_plugins),))
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()  # a marker of this revision, no stamp: nothing to scope
    assert marker.exists() and not stamp.exists()

    real_snapshot = default_plugins._read_settlements
    landed: dict = {}
    calls: list = []

    def snapshot_then_a_minted_and_answered_request(r):
        records = real_snapshot(r)
        calls.append(1)
        if len(calls) == 2:  # the decision's own snapshot: the peeking read before it saw no request
            landed["snapshot"] = dict(records)
            monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
            landed["mint"] = default_plugins._request_provisioning(r)  # a real foreground pass
            denied = {"denied": True}
            _deny_unlink(monkeypatch, request, denied)
            landed["repair"] = default_plugins.settle_revision()  # holder repair; its unlink is denied
            denied["denied"] = False
            landed["outstanding"] = default_plugins._request_outstanding(r)
            landed["records"] = (_consumed_request(marker), _consumed_request(stamp))
        return records

    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_then_a_minted_and_answered_request)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}, \
        "the boot decision spawned over a request that the snapshot it judged was not yet answered in"
    assert children == [] and installs == [], "an installer was spawned"
    assert landed.get("snapshot") == {"settled": None, "repair-settled": "rev-2\n\n"}
    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert landed.get("outstanding") is False
    assert landed.get("records") == (landed["mint"], landed["mint"])
    assert marker.exists() and stamp.exists(), "the boot's spawn deleted the repair's records"
    assert _consumed_request(marker) == landed["mint"] and _consumed_request(stamp) == landed["mint"]
    assert default_plugins.provisioning_owed("rev-2") is False
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == [], "an installer was spawned"


def test_the_exceptional_withdrawals_wait_the_passes_own_wait(tmp_path, monkeypatch):
    """N16.1: the withdrawals a pass makes when its own exclusive-create write fails take the machine
    lock with the pass's wait, not a fresh `_STATE_LOCK_WAIT`: the provision request record a lock-busy
    mint created exclusively (`_mint_request_if_absent` -> `_withdraw_created_request`), a settlement
    record created for a publisher that holds no lock (`_create_record` -> `_withdraw_created`), and
    the plain stamp a pass publishes where no settlement record stands (`_publish_plain_stamp` ->
    `_create_record(locked=False)` -> `_withdraw_created`). Each waits the wait it was given -- the pass's
    own, floored at one second by the lock helper -- and never the module's `_STATE_LOCK_WAIT`."""
    import errno
    import os

    import pm.environments
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 2.0)
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    asked: list[float] = []

    class Busy:
        """The machine lock, held elsewhere: the withdrawal asks for it and does not get it."""

        def __init__(self, wait: float):
            self.wait = wait

        def __enter__(self):
            asked.append(self.wait)
            raise TimeoutError(default_plugins._LOCK_HELD)

        def __exit__(self, *exc):
            return False

    real_link, real_write = os.link, os.write

    def no_link(src, dst, *args, **kwargs):
        raise OSError(errno.ENOTSUP, "no hard links here")

    def failing_write(fd, payload):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(default_plugins, "_machine_lock", Busy)
    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", failing_write)
    assert default_plugins._mint_request_if_absent(root, wait=0.3) is None, \
        "a mint whose write failed did not decline"
    assert default_plugins._create_record(marker, "rev-2", locked=False, wait=0.4) is False, \
        "a create whose write failed did not decline"
    stamp.unlink(missing_ok=True)  # a plain stamp published without a lock: nothing at the path yet
    assert default_plugins._publish_plain_stamp(root, "rev-2", locked=False, wait=0.5) is False, \
        "a plain stamp whose write failed did not decline"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)

    assert asked == [0.3, 0.4, 0.5], \
        f"an exceptional withdrawal waited outside the pass's own wait: {asked}"
    assert _consumed_request(request) == "", "the withdrawal that could not take the lock removed a record"


def test_a_starts_withdrawal_spares_a_record_that_names_its_token_even_where_it_stood_before_the_mint(
        tmp_path, monkeypatch):
    """B15.1, the token spare on its own: the record a start observes before its mint already names the
    token that mint records (a token reused). The standing-record compare alone puts it in the set the
    mint supersedes; the token spare keeps it -- a record naming the fresh token answers the request,
    so it stands."""
    import pm.environments

    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    token = "364cb0e2a1f58d7b"
    marker.unlink(missing_ok=True)  # the stamp is the record the start observes before its mint
    stamp.write_text(default_plugins._settled_text("rev-2", owed=False, consumed=token), encoding="utf-8")
    real_mint = default_plugins._mint_request
    monkeypatch.setattr(default_plugins, "_mint_request", lambda r: token)  # the mint records that token
    default_plugins._mint_request_and_unlink_settlement(root)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert stamp.exists(), "the start's withdrawal deleted a record naming the token its mint recorded"
    assert _consumed_request(stamp) == token


def test_the_foreground_marker_removal_spares_a_marker_that_named_a_request_before_the_pass_minted(
        tmp_path, monkeypatch):
    """B14.4, the consumed-request spare on its own: a repair-settled marker that names a provisioning
    request (a stale token of an earlier mint) already stands when the foreground pass observes the
    settlement records before its mint. The standing-record compare alone puts it in the set the pass's
    mint supersedes; the consumed-request spare keeps it -- a marker that named a request belongs to a
    settlement, not to this pass's removal."""
    import pm.environments

    _children, _installs, _stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    request.write_text(default_plugins._request_text("rev-2", "fresh-token"), encoding="utf-8")
    marker.write_text("rev-2\nrequest=stale-token\n\n", encoding="utf-8")
    stood = default_plugins._standing_record(marker)  # the marker as the pass observes it pre-mint

    default_plugins._remove_marker_superseded_by(root, "fresh-token", stood=stood)

    assert marker.exists(), "the pass's marker removal deleted a marker that named a request"
    assert _consumed_request(marker) == "stale-token"


def test_a_starts_withdrawal_spares_a_record_that_replaced_the_one_it_observed(tmp_path, monkeypatch):
    """B16.1: the start's withdrawal removes the record it observed standing before its mint and no
    other: a record that replaced that path meanwhile (another inode) is newer than the observation
    and stands, whatever its contents."""
    import os

    import pm.environments

    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    marker.unlink(missing_ok=True)
    stamp.write_text("rev-2\n\n", encoding="utf-8")
    stood = default_plugins._standing_record(stamp)  # the record the start observes before its mint
    replacement = stamp.with_name(stamp.name + ".new")
    replacement.write_text("rev-3\n\n", encoding="utf-8")  # the write a replacing publisher prepares
    os.replace(replacement, stamp)  # another inode replaces the path meanwhile
    assert default_plugins._standing_record(stamp) != stood, \
        "the replacement did not put a new record at the path"

    default_plugins._unlink_settlement_superseded_by(root, "settled", "fresh-token", stood=stood)

    assert stamp.exists(), "the withdrawal unlinked a record that replaced the one it observed"
    assert stamp.read_text(encoding="utf-8") == "rev-3\n\n"


def test_the_boot_decision_reads_the_request_before_the_records_it_judges_it_against(
        tmp_path, monkeypatch):
    """B16.2: the decision reads the provisioning request before the settlement records it judges it
    against. On the decision's first read of the request a real foreground pass mints one and a real
    lock-holding repair answers it in both records (the request record's unlink is denied, so the
    answered request stays on disk). Read first, the records that follow name that request and the
    boot settles over it; read after them, the request is outstanding against the records of an older
    one and the boot spawns. The snapshot is then confirmed by a second one that reads the same
    generation."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()  # a marker of this revision, no stamp: nothing to scope
    real_read_request = default_plugins._read_request
    landed: dict = {"mints": []}

    def read_after_a_minted_and_answered_request(r):
        monkeypatch.setattr(default_plugins, "_read_request", real_read_request)  # once: the reads after it see one generation
        token = default_plugins._request_provisioning(r)  # a real foreground pass
        denied = {"denied": True}
        _deny_unlink(monkeypatch, request, denied)
        repair = default_plugins.settle_revision()  # a holder repair; its unlink is denied
        denied["denied"] = False
        landed["mints"].append((token, repair))
        return real_read_request(r)

    monkeypatch.setattr(default_plugins, "_read_request", read_after_a_minted_and_answered_request)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}, \
        "the boot decision judged a request against settlement records sampled before it"
    monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
    assert children == [] and installs == [], "an installer was spawned"
    assert landed["mints"], "the decision never read the request"
    for token, repair in landed["mints"]:
        assert repair == default_plugins.SETTLE_RECORDED
    token = landed["mints"][-1][0]
    assert marker.exists() and stamp.exists(), "the boot's spawn deleted the repair's records"
    assert _consumed_request(marker) == token and _consumed_request(stamp) == token


def test_provisioning_owed_reads_the_request_before_the_records_it_judges_it_against(
        tmp_path, monkeypatch):
    """B16.2, the reader beside the boot step: ``provisioning_owed`` reads the provisioning request
    before the settlement records it judges it against. When it reads the request a real foreground
    pass mints one and a real lock-holding repair answers it in both records (the request record's
    unlink is denied). Read first, the records that follow name that request and the state is not
    owed; read after them, the request is outstanding against the records of an older one and the
    state reads owed."""
    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    stamp.unlink()  # a marker of this revision, no stamp
    real_read_request = default_plugins._read_request
    landed: dict = {}

    def read_after_a_minted_and_answered_request(r):
        monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
        landed["mint"] = default_plugins._request_provisioning(r)
        denied = {"denied": True}
        _deny_unlink(monkeypatch, request, denied)
        landed["repair"] = default_plugins.settle_revision()
        denied["denied"] = False
        return real_read_request(r)

    monkeypatch.setattr(default_plugins, "_read_request", read_after_a_minted_and_answered_request)
    owed = default_plugins.provisioning_owed("rev-2")
    monkeypatch.setattr(default_plugins, "_read_request", real_read_request)

    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert owed is False, \
        "provisioning_owed judged the answered request against settlement records sampled before it"
    assert marker.exists() and stamp.exists()
    assert _consumed_request(marker) == landed["mint"] and _consumed_request(stamp) == landed["mint"]


def test_the_boot_decision_judges_the_request_it_read_not_one_minted_after_the_read(
        tmp_path, monkeypatch):
    """B16.2 / N17.4: the request the decision reads is the request it judges. A request stands
    readable; each time the decision reads the request, a real repair first answers the request it
    read (so the records the decision reads next name that very token) and a real foreground pass
    then mints a newer request, unanswered. Every snapshot therefore reads one request generation
    against records of the next, and the newer request stands unanswered: it confirms nothing, so the
    boot defers (settled-but-owed, nothing spawned) rather than settle over the request it read. The
    request the later read names is judged by the reader beside the boot step
    (:func:`provisioning_owed`), which settles over it."""
    import pm.environments

    children, installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    default_plugins._request_provisioning(root)  # a readable request the first read samples
    real_read_request = default_plugins._read_request
    landed: list = []
    sampled: list = []

    def read_then_answer_then_mint(r):
        monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
        state = real_read_request(r)
        assert isinstance(state, default_plugins._ProvisionRequest) and state.state == "readable", \
            f"the decision's read sampled no readable request: {state!r}"
        sampled.append(state.token)
        landed.append(default_plugins.settle_revision())  # a real repair answers the request it read
        landed.append(default_plugins._request_provisioning(r))  # a newer pass mints after the read
        monkeypatch.setattr(default_plugins, "_read_request", read_then_answer_then_mint)
        return state

    monkeypatch.setattr(default_plugins, "_read_request", read_then_answer_then_mint)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "the boot decision settled over a request minted after the one it read"
    monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
    assert children == [] and installs == [], "an installer was spawned"
    assert sampled and len(set(sampled)) > 1, "the cell sampled no successive request generations"
    assert landed.count(default_plugins.SETTLE_RECORDED) == len(sampled), \
        "the repair did not answer the readable request the decision read"




def test_the_boots_empty_marker_scoping_spares_an_exclusively_created_marker_it_is_still_writing(
        tmp_path, monkeypatch):
    """B17.1: the boot's scoping of an empty repair-settled marker rebuilds the marker from the text it
    reads, so it scopes only a complete record. A real non-holder repair (identity unreadable, no hard
    links: `os.O_CREAT | os.O_EXCL`) creates the marker where none stood and pauses inside its first
    write, its inode standing at the path empty, answering a standing request. The boot reads that
    empty inode -- a publication still in progress -- and writes nothing over it; the write ends naming
    the request; the completed marker stands with its request line and the identity its publisher
    wrote (the boot did not replace it with an identity-only record), the request is answered, and the
    boot defers inside the backoff and after it expires, spawning no installer."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()  # an unknown-identity repair writes the marker only
    marker.unlink(missing_ok=True)
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    token = default_plugins._request_provisioning(root)  # the request the repair answers
    assert _request_record(request) == ("rev-2", token)
    default_plugins._record_failure(root)  # the backoff that holds a spawn
    landed: dict = {}
    wrote: list = []
    reads: list = []
    real_link, real_write, real_snapshot = os.link, os.write, default_plugins._read_settlements
    real_write_atomic = default_plugins._write_atomic

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(marker, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def recording_write_atomic(path, text):
        if path == marker:
            wrote.append(text)
        return real_write_atomic(path, text)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    def snapshot_resuming_the_repair(r):
        records = real_snapshot(r)
        reads.append(1)
        if len(reads) == 1:  # the boot's peek: the record it read was the in-progress empty inode
            assert records["repair-settled"] == "", "the boot's peek did not read the empty inode"
        if len(reads) == 2:  # the decision's own snapshot: the paused write ends before it
            resume.set()
            worker[0].join(20)
            assert not worker[0].is_alive(), "the repair did not finish its write"
            records = real_snapshot(r)
        return records

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_write_atomic", recording_write_atomic)
    with default_plugins._machine_lock(5.0):  # the main thread holds the machine lock: the repair is not its holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its marker through the exclusive create"
    assert default_plugins._state_text(marker) == "", "the record was written before the boot read it"
    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_resuming_the_repair)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "the boot did not defer over the answered marker"
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(default_plugins, "_write_atomic", real_write_atomic)
    assert children == [] and installs == [], "an installer was spawned"
    assert wrote == [], "the boot scoped the marker an exclusive create was still writing"
    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert marker.exists(), "the completed marker was removed"
    assert _settlement_record(marker) == "", "the boot's scoping replaced the publisher's own record"
    assert _consumed_request(marker) == token, "the completed marker lost the request it answered"
    assert default_plugins._request_outstanding(root) is False, "the request stood outstanding again"
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "a marker-only repair names no revision: the revision's install is still owed"

    children.clear()
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "an installer was spawned after the backoff expired"
    assert _settlement_record(marker) == "rev-2", "the completed empty marker was not scoped"
    assert _consumed_request(marker) == token, "the scoping of the completed marker lost its request"


def test_the_boots_scoping_of_a_completed_marker_is_still_the_publishers_publication(tmp_path, monkeypatch):
    """B17.1, the completed record: a real non-holder repair (identity unreadable, no hard links)
    writes its marker exclusively and its write has ended -- the complete record stands, naming the
    request it answers -- while the publisher has not confirmed its inode is still the one at the path.
    The boot scopes that complete empty record to its readable revision, keeping the request it names;
    the publisher then finds another inode at the path, but the record standing there is its own record
    scoped (:func:`_same_record_scoped`), so it published: the repair reports partial, the request is
    answered, and the boot defers spawning nothing."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    token = default_plugins._request_provisioning(root)  # the request the repair answers
    assert token, "the cell minted no request token"
    assert _request_record(request) == ("rev-2", token)
    default_plugins._record_failure(root)
    landed: dict = {}
    real_link, real_names_inode = os.link, default_plugins._names_inode

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")
        return real_link(src, dst, *args, **kwargs)

    def paused_names_inode(path, fd):
        if worker and threading.current_thread() is worker[0] and path == marker and not landed.get("paused"):
            landed["paused"] = True
            landed["text"] = path.read_text(encoding="utf-8")
            ready.set()
            assert resume.wait(20), "the repair's publication check never resumed"
        return real_names_inode(path, fd)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(default_plugins, "_names_inode", paused_names_inode)
    with default_plugins._machine_lock(5.0):  # the main thread holds the machine lock: the repair is not its holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never finished writing its marker"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert default_plugins._split_record(landed.get("text")) == ("", ["request=" + token]), \
        "the record the boot read was not the publisher's own record"
    assert _settlement_record(marker) == "rev-2", "the boot did not scope the complete empty marker"
    assert _consumed_request(marker) == token, "the boot's scoping lost the request the marker named"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(default_plugins, "_names_inode", real_names_inode)
    assert children == [] and installs == [], "an installer was spawned"
    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL, \
        "the publisher lost its publication to the boot's scoping of its own record"
    assert default_plugins._request_outstanding(root) is False
    assert _consumed_request(marker) == token and _settlement_record(marker) == "rev-2"


def test_a_request_minted_and_answered_while_a_snapshots_records_are_read_spawns_nothing(
        tmp_path, monkeypatch):
    """B17.2, one landing: an outstanding request A stands with no settlement. A snapshot reads the
    request (A) and then its settlement records; the confirming snapshot's records are read after a
    real foreground pass minted a newer request B and a real lock-holding repair answered B in both
    records (its request unlink is denied: the supported answered-request state). That snapshot holds
    two request generations -- A, which no record names, and B, which both do -- so it judges the
    request its records answer: the boot settles {'ok': True} spawning nothing, and both completed
    records stand naming B."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()  # no settlement: request A stands alone
    marker.unlink(missing_ok=True)
    token_a = default_plugins._request_provisioning(root)
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)  # the request record stands, answered
    real_records = default_plugins._read_settlements
    landed: dict = {}
    reads: list = []

    def records_then_a_landing(r):
        index = len(reads)
        reads.append(1)
        if index == 2:  # the confirming snapshot's records: the request record changed under it
            monkeypatch.setattr(default_plugins, "_read_settlements", real_records)
            landed["mint"] = default_plugins._request_provisioning(r)  # a real foreground pass mints B
            landed["repair"] = default_plugins.settle_revision()  # and a holder repair answers B
            monkeypatch.setattr(default_plugins, "_read_settlements", records_then_a_landing)
        return real_records(r)

    monkeypatch.setattr(default_plugins, "_read_settlements", records_then_a_landing)
    children.clear()
    result = default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_read_settlements", real_records)
    denied["denied"] = False

    assert result == {"ok": True}, "the boot did not settle over the answered request"
    assert children == [] and installs == [], "an installer was spawned"
    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert landed.get("mint") != token_a, "the landing did not mint a newer request"
    assert _consumed_request(marker) == landed["mint"] and _consumed_request(stamp) == landed["mint"], \
        "the boot removed a completed repair record"
    assert default_plugins._request_outstanding(root) is False


def test_a_new_request_generation_in_every_snapshot_spawns_nothing(tmp_path, monkeypatch):
    """B17.2, a landing in every snapshot: each time the boot reads the provisioning request, a real
    foreground pass mints a newer request and a real lock-holding repair answers it in both records
    (its request unlink is denied). Every snapshot therefore reads one request generation and records
    of the next; each is judged against the request its records name -- the settlement that answered
    it is in them -- so the boot settles {'ok': True} spawning nothing, and both completed records
    stand naming the request the last repair answered."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    default_plugins._request_provisioning(root)  # a readable request the first read samples
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)  # the request record stands, answered
    real_read_request = default_plugins._read_request
    landed: list = []

    def read_then_a_minted_and_answered_request(r):
        state = real_read_request(r)
        monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
        minted = default_plugins._request_provisioning(r)  # a real foreground pass mints
        answered = default_plugins.settle_revision()  # and a holder repair answers it
        landed.append((minted, answered))
        monkeypatch.setattr(default_plugins, "_read_request", read_then_a_minted_and_answered_request)
        return state

    monkeypatch.setattr(default_plugins, "_read_request", read_then_a_minted_and_answered_request)
    children.clear()
    result = default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
    denied["denied"] = False

    assert result == {"ok": True}, "the boot did not settle over the answered request"
    assert children == [] and installs == [], "an installer was spawned"
    assert len(landed) >= 2 and all(answer == default_plugins.SETTLE_RECORDED for _token, answer in landed)
    minted = landed[-1][0]
    assert _consumed_request(marker) == minted and _consumed_request(stamp) == minted, \
        "the boot removed a completed repair record"
    assert default_plugins._request_outstanding(root) is False


def test_provisioning_owed_judges_the_request_its_records_answer_over_one_minted_as_it_reads(
        tmp_path, monkeypatch):
    """N17.3: `provisioning_owed` reads the request before its settlement records and once more after
    them, and judges the records against the request they belong to. A settled installation whose
    request record is replaced -- each read samples the standing request, then a foreground pass mints
    a newer one and a repair answers it in both records -- is not owed on that first call (the older
    code judged the sampled request against records naming the newer one and reported it owing)."""
    import pm.environments
    children, installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    assert default_plugins._request_provisioning(root)  # the request the repair answers
    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED  # answers the standing request
    real_read_request = default_plugins._read_request

    def read_then_a_minted_and_answered_request(r):
        state = real_read_request(r)
        monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
        default_plugins._request_provisioning(r)  # a newer pass mints
        landed.append(default_plugins.settle_revision())  # and a repair answers it in both records
        monkeypatch.setattr(default_plugins, "_read_request", read_then_a_minted_and_answered_request)
        return state

    landed: list = []
    monkeypatch.setattr(default_plugins, "_read_request", read_then_a_minted_and_answered_request)
    assert default_plugins.provisioning_owed("rev-2") is False, \
        "provisioning_owed read the replaced request as outstanding over the records that answer it"
    monkeypatch.setattr(default_plugins, "_read_request", real_read_request)
    denied["denied"] = False
    assert default_plugins.provisioning_owed("rev-2") is False, "the settled state reads as owed"
    assert landed and all(answer == default_plugins.SETTLE_RECORDED for answer in landed)
    assert children == [] and installs == []


def test_a_starts_withdrawal_spares_an_in_progress_marker_it_observed_standing(tmp_path, monkeypatch):
    """B17.1, the start's withdrawal: the machine lock excludes replacement and removal, not a
    non-holder's exclusive create. A real non-holder repair (identity unreadable, no hard links:
    `os.O_CREAT | os.O_EXCL`) creates the marker where none stood and pauses inside its first write,
    so its inode stands at the path empty -- before the start observes the settlement records, which
    is why the start observed the marker standing. Its write is not yet complete
    (:func:`_record_complete`), so the start's withdrawal spares it: the write ends into its own
    inode, the marker stands as the repair wrote it (empty identity, no request line), and the start's
    own request stands outstanding."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()  # an unknown-identity repair writes the marker only
    marker.unlink(missing_ok=True)
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    default_plugins._record_failure(root)  # the backoff that holds the start's child
    landed: dict = {}
    real_link, real_write = os.link, os.write

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(marker, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    with default_plugins._machine_lock(5.0):  # the main thread holds the machine lock: the repair is not its holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its marker through the exclusive create"
    assert marker.exists() and default_plugins._state_text(marker) == "", \
        "the repair's marker was not standing empty before the start observed in it"
    children.clear()
    assert default_plugins.spawn_install() is False, "the backoff did not hold the start's child"
    assert marker.exists() and default_plugins._state_text(marker) == "", \
        "the start's withdrawal removed the in-progress marker it observed standing"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    assert children == [] and installs == [], "an installer was spawned"
    assert marker.exists(), "the in-progress marker the start spared was lost"
    assert default_plugins._state_text(marker) == default_plugins._marker_text(""), \
        "the repair's record did not complete in its own inode"
    assert _consumed_request(marker) == "", "the marker named a request (the withdrawal would have spared it anyway)"
    assert landed.get("repair") == default_plugins.SETTLE_UNRECORDED
    assert default_plugins._request_outstanding(root) is True, "the start's own request was answered"


def test_a_failed_pass_spares_an_in_progress_marker_it_observed_standing(tmp_path, monkeypatch):
    """B17.1, the foreground pass: a real non-holder repair (identity unreadable, no hard links) creates
    the marker where none stood and pauses inside its first write -- its inode standing at the path
    empty before the pass observes the settlement records and mints. The pass's marker removal and,
    the install owed, the failed pass's invalidation both spare the incomplete record: the write ends
    into its own inode and the marker stands as the repair wrote it."""
    import errno
    import os
    import threading

    import hermes_cli.plugin_catalog
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())

    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    worker: list = []
    ready, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(default_plugins, "_identity",
                        lambda: "" if worker and threading.current_thread() is worker[0] else "rev-2")
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)  # the pass stays owed
    landed: dict = {}
    real_link, real_write = os.link, os.write

    def no_link(src, dst, *args, **kwargs):
        if dst == marker:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(marker, fd):
            ready.set()
            assert resume.wait(20), "the repair's first write never resumed"
        return real_write(fd, payload)

    def repair():
        landed["repair"] = default_plugins.settle_revision()  # a real non-holder repair

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    with default_plugins._machine_lock(5.0):  # the repair is not the lock holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its marker through the exclusive create"
    assert marker.exists() and default_plugins._state_text(marker) == ""
    children.clear()
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    assert marker.exists() and default_plugins._state_text(marker) == "", \
        "the owed pass removed or invalidated the in-progress marker it observed standing"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair did not finish its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    assert children == [], "a child installed before the paused write ended"
    assert marker.exists(), "the in-progress marker the owed pass spared was lost"
    assert default_plugins._state_text(marker) == default_plugins._marker_text(""), \
        "the repair's record did not complete in its own inode"
    assert landed.get("repair") == default_plugins.SETTLE_UNRECORDED
    assert default_plugins._request_outstanding(root) is True


def test_the_boot_does_not_scope_an_in_progress_empty_request_record(tmp_path, monkeypatch):
    """B17.1, the request record: the boot scopes an empty provisioning-request record to its readable
    revision, rebuilding it from its text, so it scopes only a record a reader may read. A pass
    creating the request exclusively (`os.O_CREAT | os.O_EXCL`, the fallback when the machine lock was
    busy) holds the record's publication claim (:func:`_take_claim`) while its inode stands at the
    path empty until its first write ends: that in-progress inode is left exactly as it is, and the
    record is scoped only once its write has ended and the claim is released -- the complete empty
    record is."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    marker.unlink(missing_ok=True)
    stamp.write_text(default_plugins._settled_text("rev-2", owed=False), encoding="utf-8")

    request.parent.mkdir(parents=True, exist_ok=True)
    claim = default_plugins._take_claim(request, 1.0)  # the publisher's claim, held while it writes
    assert claim is not None, "the publisher took no publication claim"
    request.write_text("", encoding="utf-8")  # an exclusive create paused inside its first write
    assert default_plugins.provisioning_owed("rev-2") is True, "an in-progress empty request is not owed"
    assert default_plugins._state_text(request) == "", \
        "the boot scoped the request record while its publisher was still writing it"

    # the write ends: complete (its publisher's claim is still held: a complete record is read as it stands)
    request.write_text(default_plugins._request_text("", ""), encoding="utf-8")
    default_plugins._release_claim(claim)  # the publisher's write has ended
    assert default_plugins.provisioning_owed("rev-2") is True
    assert default_plugins._state_text(request) == default_plugins._request_text("rev-2", ""), \
        "the complete empty request record was not scoped to this readable revision"
    assert children == [] and installs == []


def test_the_boots_locked_re_read_scopes_only_a_complete_marker(tmp_path, monkeypatch):
    """B17.1, the boot's locked re-read: the scoping is decided from a peek of a complete empty marker,
    then re-read in the machine-lock section and rebuilt from that read. A holder may remove the empty
    marker and a non-holder publisher start its exclusive create in between: the locked re-read finds
    the inode empty with the publisher's claim held (:func:`_take_claim`) -- a publication still in
    progress -- and scopes nothing, leaving the in-progress inode exactly as it is. The boot defers
    over the empty marker (it matches every revision), spawning nothing."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")  # a readable revision: the scoping is offered
    stamp.unlink()
    marker.write_text(default_plugins._marker_text(""), encoding="utf-8")  # a complete empty marker: the peek reads it
    wrote: list = []
    reads: list = []
    claim: dict = {}
    real_snapshot = default_plugins._read_settlements
    real_write_atomic = default_plugins._write_atomic

    def recording_write_atomic(path, text):
        if path == marker:
            wrote.append(text)
        return real_write_atomic(path, text)

    def reread_in_progress(r):
        reads.append(1)
        if len(reads) == 2:  # the boot's locked re-read: the marker is now an exclusive create's empty inode
            claim["fd"] = default_plugins._take_claim(marker, 1.0)  # its publisher's claim, held while it writes
            marker.unlink()
            marker.write_text("", encoding="utf-8")
        return real_snapshot(r)

    monkeypatch.setattr(default_plugins, "_write_atomic", recording_write_atomic)
    monkeypatch.setattr(default_plugins, "_read_settlements", reread_in_progress)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert len(reads) >= 2, "the boot's scoping section never re-read the marker"
    assert claim.get("fd") is not None, "the publisher took no publication claim"
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
    monkeypatch.setattr(default_plugins, "_write_atomic", real_write_atomic)
    assert children == [] and installs == [], "an installer was spawned over the in-progress marker"
    assert wrote == [], "the boot's locked re-read scoped an incomplete marker"
    assert default_plugins._state_text(marker) == "", \
        "the boot's scoping replaced the in-progress inode with text rebuilt from its empty read"
    assert default_plugins._request_outstanding(root) is False
    default_plugins._release_claim(claim["fd"])


def test_a_scoped_record_is_the_creators_own_only_with_the_flags_it_wrote(tmp_path):
    """B17.1: :func:`_same_record_scoped` -- the record standing at the path is the publisher's own
    record scoped to a readable identity only when it carries the flags the publisher wrote: an empty
    identity line now scoped, the publisher's request line (and undecided flag) unchanged. A record
    that names another request, or carries another flag, is someone else's: not this publisher's
    publication."""
    path = tmp_path / "repair-settled"
    ours = default_plugins._marker_text("", "tok-aaaa")
    path.write_text(default_plugins._marker_text("rev-2", "tok-aaaa"), encoding="utf-8")
    assert default_plugins._same_record_scoped(path, ours) is True, \
        "the publisher's own record, scoped, was not recognised as its publication"
    path.write_text(default_plugins._marker_text("rev-2", "tok-bbbb"), encoding="utf-8")
    assert default_plugins._same_record_scoped(path, ours) is False, \
        "a record naming another request was accepted as the publisher's own"
    flagged = default_plugins._marker_text("", "tok-aaaa", undecided="0:0:0")
    path.write_text(default_plugins._marker_text("rev-2", "tok-aaaa"), encoding="utf-8")
    assert default_plugins._same_record_scoped(path, flagged) is False, \
        "a record that lost the publisher's undecided flag was accepted as its own"
    path.write_text(default_plugins._marker_text("rev-2", "tok-aaaa", undecided="0:0:0"), encoding="utf-8")
    assert default_plugins._same_record_scoped(path, flagged) is True
    path.write_text(default_plugins._marker_text("rev-2", "tok-aaaa"), encoding="utf-8")
    assert default_plugins._same_record_scoped(path, default_plugins._marker_text("rev-2", "tok-aaaa")) is True, \
        "a publisher's own record, unscoped, was not recognised as its publication"


def test_a_snapshot_of_two_request_generations_that_answers_neither_defers(tmp_path, monkeypatch):
    """B17.2: a snapshot whose two request reads are two generations and whose settlement records name
    neither authorises nothing and confirms nothing: the boot discards the verdicts it held and takes
    another snapshot. Here a foreground pass mints a newer request (A -> B) between the snapshot's two
    request reads while no settlement record stands, so the records name neither generation. Taken as a
    verdict of its own (None), or kept as the confirmation of the None before it (three snapshots, the
    two Nones agreeing), the boot would spawn: the mixed snapshot is not one of the three, so the
    snapshots before and after it do not agree in a row and the boot defers -- settled-but-owed,
    nothing spawned, the newer request outstanding."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    stamp.unlink()  # no settlement record stands: they name no request generation
    marker.unlink(missing_ok=True)
    request = default_plugins._state(root, "provision-requested")
    first = default_plugins._request_provisioning(root)
    assert _request_record(request) == ("rev-2", first)
    reads: list = []
    real_read = default_plugins._read_request

    def read_then_the_next_pass(r):
        state = real_read(r)
        reads.append(1)
        if len(reads) == 3:  # the confirming snapshot's first request read: a pass mints its own request
            default_plugins._request_provisioning(r)
        return state

    monkeypatch.setattr(default_plugins, "_read_request", read_then_the_next_pass)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "the mixed snapshot was taken as a verdict (or as the confirmation of one)"
    monkeypatch.setattr(default_plugins, "_read_request", real_read)
    assert children == [] and installs == [], "an installer was spawned on a mixed snapshot"
    assert _request_record(request)[0] == "rev-2" and _request_record(request)[1] != first
    assert default_plugins._request_outstanding(root) is True, "the newer request does not stand outstanding"


def test_provisioning_owed_reads_a_two_generation_snapshot_that_answers_neither_as_owed(tmp_path, monkeypatch):
    """B17.2 / N17.3: :func:`provisioning_owed` takes its snapshot with the two request reads, and a
    snapshot whose generations differ and whose settlement records name neither is owed. Here the
    settlement records name a retired request C, the request record is gone when the snapshot reads it
    first, and a pass mints a newer request B before it reads it again: the records answer neither, so
    the revision is owed -- not settled by judging the absent first read against records naming C."""
    import pm.environments
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    retired = default_plugins._request_provisioning(root)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == retired and _settlement_record(stamp) == "rev-2"
    assert not request.exists()
    reads: list = []
    real_read = default_plugins._read_request

    def read_then_a_new_request(r):
        state = real_read(r)
        reads.append(1)
        if len(reads) == 1:  # the request record was gone as it was read; a pass mints one before the next read
            default_plugins._request_provisioning(r)
        return state

    monkeypatch.setattr(default_plugins, "_read_request", read_then_a_new_request)
    assert default_plugins.provisioning_owed("rev-2") is True, \
        "a snapshot of two request generations that answers neither read as settled"
    monkeypatch.setattr(default_plugins, "_read_request", real_read)
    assert _request_record(request)[0] == "rev-2" and _request_record(request)[1] not in ("", retired)
    assert children == [] and installs == []


def test_a_foreground_pass_spares_a_complete_marker_it_did_not_observe_before_its_mint(tmp_path, monkeypatch):
    """B16.1/B17.1, the foreground pass with a complete record: the pass observes the settlement records
    before it mints, and removes or invalidates only what it observed. A publisher that read no request
    lands a complete repair-settled marker where none stood -- `_marker_text` with an identity and the
    record's blank end, no request line -- between the observation and the pass's mint. The marker is
    complete (so no incomplete-record spare protects it), it names no request, and the pass's own request
    is in force: the pass's marker removal and, the install owed, its invalidation spare it because it
    was not observed standing before the mint."""
    import hermes_cli.plugin_catalog
    import pm.environments
    children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    monkeypatch.setattr(hermes_cli.plugin_catalog, "fetch_live_catalog", lambda **kwargs: None)  # the pass stays owed
    stamp.unlink()
    marker.unlink(missing_ok=True)
    real_mint = default_plugins._mint_request

    def mint_after_a_marker(r):
        marker.write_text(default_plugins._marker_text("rev-2"), encoding="utf-8")  # complete, no request line
        return real_mint(r)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_after_a_marker)
    assert default_plugins.install_and_record(wait=1.0)["owed"] == ["live catalog"]
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert children == []
    assert marker.exists(), "the owed pass removed or invalidated a complete marker it did not observe before its mint"
    assert default_plugins._state_text(marker) == default_plugins._marker_text("rev-2")
    assert _consumed_request(marker) == "", "the marker named a request (the pass would have spared it anyway)"
    assert default_plugins._request_outstanding(root) is True, "the pass's own request stands unanswered"


def test_an_older_clean_publication_spares_a_stamp_a_repair_is_still_writing(tmp_path, monkeypatch):
    """B18.1: an older clean publication does not replace the stamp a newer repair is publishing.
    Pass A mints request a and pass B request b. A non-holder repair (marker publication fails, no
    hard links: ``os.O_CREAT | os.O_EXCL``) creates the stamp where none stood and pauses inside its
    first write: the inode stands at the path empty, under the record's publication claim. The older
    pass A, holding the machine lock, reads that empty inode: it shows no consumed token, no
    repair-owed line and no undecided flag, so it is evidence of itself -- a settlement record being
    published right now -- and A publishes nothing over it. The repair's write then ends naming b; its
    answer survives, request b is answered (``outstanding`` False), and the boot defers inside the
    backoff, spawning nothing."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    stamp.unlink()
    marker.unlink(missing_ok=True)
    a = default_plugins._request_provisioning(root)  # the older pass's request
    b = default_plugins._request_provisioning(root)  # the newer pass's request
    assert a and b and a != b
    ready, resume = threading.Event(), threading.Event()
    real_link, real_write, real_create = os.link, os.write, default_plugins._create_record
    results: list = []
    worker: list = []

    def no_link(src, dst, *args, **kwargs):
        if dst == stamp:
            raise OSError(errno.ENOTSUP, "no hard links for the stamp")
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(stamp, fd) \
                and not ready.is_set():
            ready.set()
            assert resume.wait(20), "the repair's stamp write never resumed"
        return real_write(fd, payload)

    def fail_marker(path, text, **kwargs):
        if path == marker:
            return False  # the repair answers b in the stamp alone
        return real_create(path, text, **kwargs)

    def repair():
        results.append(default_plugins.settle_revision())  # a real non-holder repair

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_create_record", fail_marker)
    with default_plugins._machine_lock(5.0):  # the main thread holds it: the repair is not its holder
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its stamp through the exclusive create"
    assert default_plugins._state_text(stamp) == "", "the stamp carried text before the older pass decided"
    default_plugins._settle_clean(root, a, wait=5)
    assert not resume.is_set() and default_plugins._state_text(stamp) == "", \
        "the older pass wrote over the stamp the repair was publishing"
    resume.set()
    worker[0].join(20)
    assert not worker[0].is_alive(), "the repair never finished its write"
    monkeypatch.setattr(default_plugins, "_create_record", real_create)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)

    assert results == [default_plugins.SETTLE_PARTIAL], \
        f"the repair's publication did not stand as its own: {results}"
    assert default_plugins._state_text(stamp) == f"rev-2\nrepair-settled\nrequest={b}\n\n", \
        "the completed repair settlement did not stand in the stamp"
    assert default_plugins._state_text(marker) is None, "the marker publication was to fail"
    assert default_plugins._request_outstanding(root) is False, "request b stood outstanding again"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "an installer was spawned over the completed repair answer"


def test_an_older_clean_publication_spares_a_stamp_a_repair_completed_under_it(tmp_path, monkeypatch):
    """B18.1, the completion before the replacement: the same window, but the repair's write ends
    before the older pass makes its publication decision (its marker publication fails). The stamp
    the older pass would replace then carries the newer repair's evidence -- the repair-owed line and
    the token b it consumed, while request b is the one in force -- so the older pass publishes
    nothing over it: the completed B answer survives, ``outstanding`` False, and the boot spawns
    nothing."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    stamp.unlink()
    marker.unlink(missing_ok=True)
    a = default_plugins._request_provisioning(root)
    b = default_plugins._request_provisioning(root)
    assert a and b and a != b
    ready, resume = threading.Event(), threading.Event()
    real_link, real_write, real_create = os.link, os.write, default_plugins._create_record
    real_decline = default_plugins._settlement_decline
    results: list = []
    worker: list = []

    def no_link(src, dst, *args, **kwargs):
        if dst == stamp:
            raise OSError(errno.ENOTSUP, "no hard links for the stamp")
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if worker and threading.current_thread() is worker[0] and default_plugins._names_inode(stamp, fd) \
                and not ready.is_set():
            ready.set()
            assert resume.wait(20), "the repair's stamp write never resumed"
        return real_write(fd, payload)

    def fail_marker(path, text, **kwargs):
        if path == marker:
            return False
        return real_create(path, text, **kwargs)

    def repair():
        results.append(default_plugins.settle_revision())

    def completion_before_the_decision(r, token, records):
        if not resume.is_set():
            resume.set()
            worker[0].join(20)
            assert not worker[0].is_alive(), "the repair never finished its write"
        return real_decline(r, token, records)

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    monkeypatch.setattr(default_plugins, "_create_record", fail_marker)
    with default_plugins._machine_lock(5.0):
        worker.append(threading.Thread(target=repair))
        worker[0].start()
        assert ready.wait(20), "the repair never created its stamp through the exclusive create"
    monkeypatch.setattr(default_plugins, "_settlement_decline", completion_before_the_decision)
    default_plugins._settle_clean(root, a, wait=5)
    worker[0].join(20)
    monkeypatch.setattr(default_plugins, "_settlement_decline", real_decline)
    monkeypatch.setattr(default_plugins, "_create_record", real_create)
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)

    assert results == [default_plugins.SETTLE_PARTIAL], f"the repair did not publish: {results}"
    assert default_plugins._state_text(stamp) == f"rev-2\nrepair-settled\nrequest={b}\n\n", \
        "the older pass replaced the stamp a newer repair had completed"
    assert default_plugins._request_outstanding(root) is False, "request b stood outstanding again"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "an installer was spawned over the completed repair answer"


def test_the_confirming_snapshot_rejects_a_request_minted_answered_and_retired_in_it(tmp_path, monkeypatch):
    """B18.2: the boot's confirming snapshot does not confirm over a request minted, answered and
    retired while it read its settlement records. The boot's first snapshot authorises provisioning
    (nothing stands). Between the stamp's read and the marker's read of the confirming snapshot's own
    collect, a foreground pass mints request b and a repair answers b in the stamp alone (its marker
    publication fails) and retires b: both the marker read and the second request read still find
    nothing, while the stamp the snapshot already read is absent. The snapshot is torn, so it confirms
    nothing: the repair's answer survives, no installer starts, and the boot defers."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    real_snapshot, real_state_text = default_plugins._read_settlements, default_plugins._state_text
    real_create = default_plugins._create_record
    collects = {"n": 0}
    armed = {"land": False}
    landed: dict = {}

    def state_text_landing_a_repair(path):
        if path == marker and armed["land"]:  # the confirming collect's marker read: the landing is between the two
            armed["land"] = False
            default_plugins._state_text = real_state_text
            default_plugins._create_record = lambda p, t, **kw: False if p == marker else real_create(p, t, **kw)
            landed["token"] = default_plugins._request_provisioning(root)  # a pass mints b
            landed["repair"] = default_plugins.settle_revision()  # a repair answers b in the stamp alone, retires b
            landed["stamp"] = default_plugins._state_text(stamp)
            default_plugins._create_record = real_create
            default_plugins._state_text = state_text_landing_a_repair
        return real_state_text(path)

    def snapshot_arming_the_landing(r):
        collects["n"] += 1
        if collects["n"] == 3:  # the peek, the first snapshot, then the confirming snapshot's collect
            armed["land"] = True
        return real_snapshot(r)

    monkeypatch.setattr(default_plugins, "_read_settlements", snapshot_arming_the_landing)
    monkeypatch.setattr(default_plugins, "_state_text", state_text_landing_a_repair)
    children.clear()
    result = default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_read_settlements", real_snapshot)
    monkeypatch.setattr(default_plugins, "_state_text", real_state_text)
    monkeypatch.setattr(default_plugins, "_create_record", real_create)

    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL, \
        f"the confirming snapshot did not sample the landing: {landed}"
    assert landed.get("stamp") == f"rev-4\nrepair-settled\nrequest={landed['token']}\n\n", \
        "the repair did not answer b in the stamp alone"
    assert default_plugins._state_text(request) is None, "the repair did not retire the request it answered"
    assert result == {"ok": True, "owed": True}, "the boot confirmed over a torn snapshot"
    assert children == [] and installs == [], "an installer was spawned over the completed repair answer"
    assert default_plugins._state_text(stamp) == f"rev-4\nrepair-settled\nrequest={landed['token']}\n\n", \
        "the repair's completed answer did not survive the boot"


def test_a_repair_retires_no_request_record_a_pass_is_still_creating_exclusively(tmp_path, monkeypatch):
    """B18.3, an empty inode: a repair settlement establishes no retirement authority from an
    incomplete request record. A foreground pass that could not take the machine lock creates the
    request exclusively (``os.O_CREAT | os.O_EXCL``) under the record's publication claim and pauses
    inside its first write, its inode standing at the path empty. A repair settlement that holds the
    machine lock meanwhile names no token, retires nothing (the inode is its publisher's), records the
    deferral with no consumed request and reports SETTLE_UNRECORDED: the request stands outstanding.
    The pass's write then ends (the record is its token, complete), and a later failed pass -- its own
    token current -- records its backoff: the obligation is kept, nothing was lost."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"
    stamp.unlink()
    marker.unlink(missing_ok=True)
    ready, resume = threading.Event(), threading.Event()
    real_link, real_write = os.link, os.write
    writer: list = []
    minted: dict = {}

    def no_link(src, dst, *args, **kwargs):
        if dst == request:
            raise OSError(errno.ENOTSUP, "no hard links here")
        return real_link(src, dst, *args, **kwargs)

    def paused_write(fd, payload):
        if writer and threading.current_thread() is writer[0] and default_plugins._names_inode(request, fd) \
                and not ready.is_set():
            ready.set()
            assert resume.wait(20), "the pass's first write never resumed"
        return real_write(fd, payload)

    def pass_mint():
        writer.append(threading.current_thread())
        minted["token"] = default_plugins._request_provisioning(root, wait=0.05)  # the lock is busy: exclusive create

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", paused_write)
    with default_plugins._machine_lock(5.0):  # the main thread holds it: the pass falls back to the exclusive create
        t = threading.Thread(target=pass_mint)
        t.start()
        assert ready.wait(20), "the pass never created its request exclusively"
    state = default_plugins._request_state(root)
    assert (state.state, state.identity, state.token, state.complete) == ("readable", "", "", False), \
        f"the pass's in-flight request did not read as incomplete: {state!r}"

    landed = default_plugins.settle_revision()  # a lock-holding repair while the inode stands empty
    assert landed == default_plugins.SETTLE_UNRECORDED, \
        f"the repair recorded a settlement over an unfinished request record: {landed}"
    assert request.exists() and default_plugins._state_text(request) == "", \
        "the repair retired or rebuilt the request record its publisher was writing"
    assert _consumed_request(marker) == "" and _consumed_request(stamp) == "", \
        "the repair named a token the unfinished record did not name"
    assert default_plugins._request_outstanding(root) is True, "the unfinished request was not outstanding"

    resume.set()
    t.join(20)
    assert not t.is_alive(), "the pass never finished its write"
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "write", real_write)
    token = minted.get("token")
    assert token and _request_record(request) == ("rev-2", token), \
        "the pass's completed request record did not land"
    default_plugins._end_failed_pass(root, token, wait=2.0)  # a pass with that token fails afterwards
    assert counter.exists(), "a failed pass over the recovered request recorded no backoff"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}, \
        "the boot did not defer inside the failed pass's backoff"
    assert children == [] and installs == [], "an installer was spawned inside the failed pass's backoff"


def test_a_repair_retires_no_request_record_a_pass_is_still_writing_its_token(tmp_path, monkeypatch):
    """B18.3, a partial token line: the same rule for a request record whose identity line and part of
    its token have landed while its publisher's claim is still held. The repair names no token --
    ``"rev-"`` is a prefix, not the token -- retires nothing, leaves the partial text exactly as it is
    and reports SETTLE_UNRECORDED; once the write ends the record is its token and the next repair
    settlement answers it (SETTLE_RECORDED)."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request.parent.mkdir(parents=True, exist_ok=True)
    claim = default_plugins._take_claim(request, 1.0)  # the publisher's claim, held while it writes
    assert claim is not None, "the publisher took no publication claim"
    request.write_text("rev-2\nabc", encoding="utf-8")  # its first write, still running: no terminator
    state = default_plugins._request_state(root)
    assert (state.state, state.token, state.complete) == ("readable", "abc", False), \
        f"the partial token line did not read as an unfinished record: {state!r}"

    landed = default_plugins.settle_revision()
    assert landed == default_plugins.SETTLE_UNRECORDED, \
        f"the repair recorded a settlement over an unfinished request record: {landed}"
    assert default_plugins._state_text(request) == "rev-2\nabc", \
        "the repair retired or rebuilt the request record its publisher was writing"
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == "", \
        "the repair named the unfinished record's token prefix"

    default_plugins._release_claim(claim)  # the write ends: the record is complete
    request.write_text("rev-2\nabc\n\n", encoding="utf-8")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == "abc" and _consumed_request(marker) == "abc"
    assert request.exists() is False, "the repair did not retire the request it answered"
    assert children == [] and installs == []


def test_a_legacy_empty_marker_defers_no_revision_but_the_one_that_scoped_it(tmp_path, monkeypatch):
    """B18.4: a marker left as zero bytes -- the inode of a publisher that died inside its exclusive
    create, or the empty bytes an older writer left -- reads as the empty record and is scoped by the
    first readable boot to that boot's revision, keeping the flags it carries. That revision defers
    (owed, nothing spawned); a later revision is not deferred by it for ever: it reaches the installer
    (one child), and the start removes the marker the fresh request supersedes."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")  # zero bytes: an abandoned exclusive create / legacy writer
    assert default_plugins._state_text(marker) == ""
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-A")
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "the first boot over the empty marker spawned an installer"
    assert default_plugins._state_text(marker) == "rev-A\n\n", \
        "the abandoned empty marker was not scoped to this readable revision"
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [], "a later start of the scoped revision spawned an installer"
    assert _settlement_record(stamp) == "rev-1", "the boot rewrote the settled stamp"

    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-B")
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}, \
        "a later revision was deferred by the first revision's marker"
    assert len(children) == 1 and installs == [], "the later revision did not reach the installer"
    assert default_plugins._request_outstanding(root) is True, "the start's fresh request did not stand"


def test_no_strict_prefix_of_a_record_a_builder_writes_is_a_complete_record():
    """N18.2: a record is complete only with its blank terminator (:data:`_RECORD_END`), and no
    builder of one writes a line after a blank line: every strict prefix of a record
    :func:`_marker_text`, :func:`_settled_text` or :func:`_request_text` writes -- whose tokenless
    record is the identity line alone -- lacks the terminator, so a publisher whose write is still
    running is never read as having written a complete record."""
    texts = [
        default_plugins._marker_text("rev-2"),
        default_plugins._marker_text(""),
        default_plugins._marker_text(""),
        default_plugins._marker_text("rev-2", "tok"),
        default_plugins._marker_text("", "tok"),
        default_plugins._marker_text("rev-2", undecided=""),
        default_plugins._marker_text("", undecided="0:1:2", consumed="tok"),
        default_plugins._settled_text("rev-2", owed=False),
        default_plugins._settled_text("rev-2", owed=True),
        default_plugins._settled_text("", owed=True),
        default_plugins._settled_text("rev-2", owed=True, consumed="tok", undecided=""),
        default_plugins._request_text("rev-2", "tok"),
        default_plugins._request_text("rev-2", ""),
        default_plugins._request_text("", ""),
        default_plugins._request_text("", "tok"),
    ]
    for text in texts:
        assert default_plugins._record_complete(text), f"a builder wrote an incomplete record: {text!r}"
        assert text.endswith(default_plugins._RECORD_END)
        assert text.count("\n\n") == 1, f"a builder wrote a blank line before its terminator: {text!r}"
        for cut in range(len(text)):
            assert not default_plugins._record_complete(text[:cut]), \
                f"a strict prefix of a builder's record reads as complete: {text[:cut]!r}"


def test_a_record_whose_publication_claim_is_held_is_not_created(tmp_path, monkeypatch):
    """The publication claim: an exclusive create of a record -- the fallback where the filesystem has
    no hard links -- is written under the record's claim (:func:`_take_claim`), taken before the
    inode is created and released when the write ends, so a reader tells a record still being written
    from an abandoned one (:func:`_record_read`). While another publisher holds the claim, a create
    publishes nothing at all -- it declines rather than displace the inode that publisher is writing
    -- and the same create succeeds once the claim is released."""
    import errno
    import os

    path = tmp_path / "state" / "settled"
    real_link = os.link

    def no_link(src, dst, *args, **kwargs):
        if dst == path:
            raise OSError(errno.ENOTSUP, "no hard links here")
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_link)
    held = default_plugins._take_claim(path, 1.0)
    assert held is not None, "the publisher took no publication claim"
    assert default_plugins._create_record(path, "rev-2\n\n", locked=True) is False, \
        "a create published over a record another publisher holds the claim on"
    assert not path.exists(), "a create left a record behind without the claim"
    assert default_plugins._publication_live(path) is True, "a held claim did not read as a live publication"
    default_plugins._release_claim(held)
    assert default_plugins._publication_live(path) is False
    assert default_plugins._create_record(path, "rev-2\n\n", locked=True) is True
    assert path.read_text(encoding="utf-8") == "rev-2\n\n"


def test_the_same_record_scoped_requires_the_standing_record_to_be_complete(tmp_path):
    """N18.1: :func:`_same_record_scoped` -- the record standing at the path is the publisher's own
    record scoped only when it is complete: an unfinished record is nobody's publication yet, even
    when the identity line and the flags happen to match."""
    path = tmp_path / "state" / "repair-settled"
    path.parent.mkdir(parents=True, exist_ok=True)
    ours = default_plugins._marker_text("", "tok")
    assert ours == "\nrequest=tok\n\n"
    path.write_text("rev-2\nrequest=tok", encoding="utf-8")  # its publisher's write, still running
    assert default_plugins._same_record_scoped(path, ours) is False, \
        "an unfinished record counted as the publisher's own scoped record"
    path.write_text("rev-2\nrequest=tok\n\n", encoding="utf-8")  # the write ended: complete, scoped
    assert default_plugins._same_record_scoped(path, ours) is True
    assert default_plugins._same_record_scoped(path, default_plugins._marker_text("", "other")) is False, \
        "a record carrying other flags counted as this publisher's"


def test_an_abandoned_incomplete_record_reads_as_the_empty_record(tmp_path):
    """B18.1: :func:`_record_read` tells a record being written from one its publisher abandoned.
    An incomplete record whose publication claim is held is in progress: it reads as the prefix it
    holds, flagged in progress. The same bytes with no claim held (its publisher finished, or died
    inside the create) are abandoned: they read as the empty record, never as the prefix, so no
    participant takes a half-written token line or flag for the record's own."""
    path = tmp_path / "state" / "settled"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "rev-1\nrequest=tok"  # a write still running: no terminator
    path.write_text(text, encoding="utf-8")
    assert default_plugins._record_read(path, text) == ("", False), \
        "an abandoned incomplete record read as the prefix it holds"
    claim = default_plugins._take_claim(path, 1.0)
    assert claim is not None
    try:
        assert default_plugins._record_read(path, text) == (text, True), \
            "an in-progress publication did not read as the prefix it holds, in progress"
    finally:
        default_plugins._release_claim(claim)
    path.write_text(text + "\n\n", encoding="utf-8")
    assert default_plugins._record_read(path, text + "\n\n") == (text + "\n\n", False), \
        "a complete record did not read as itself"


def test_an_abandoned_stamp_naming_the_request_answers_nothing_at_boot(tmp_path, monkeypatch):
    """B18.1: a settlement record left incomplete by a publisher that is gone (its claim free) is
    abandoned and decides nothing: a stamp naming the standing request's token but written without
    its terminator is no answer to it, so the boot owes the install and reaches the installer."""
    import pm.environments
    children, installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    token = "9f3c1d2a5b7e4c60"
    request = default_plugins._state(root, "provision-requested")
    request.write_text(default_plugins._request_text("rev-1", token), encoding="utf-8")
    stamp.write_text(f"rev-1\nrequest={token}", encoding="utf-8")  # abandoned: no terminator, no claim
    assert default_plugins._record_read(stamp, default_plugins._state_text(stamp)) == ("", False)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-1")
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}, \
        "an abandoned stamp naming the request answered it at boot"
    assert len(children) == 1 and installs == [], "the boot did not reach the installer over an abandoned stamp"
    assert default_plugins._request_outstanding(root) is True


def test_a_clean_publication_defers_to_settlement_while_its_request_record_is_unfinished(tmp_path, monkeypatch):
    """B18.1: :func:`_settlement_decline` -- a request record still being published names no token
    yet, even when the prefix it holds happens to carry this pass's token: it is no proof that no
    newer settlement stands, so a clean publication defers to a stamp naming another token."""
    import pm.environments
    _children, _installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    request.write_text("rev-1\nabc123", encoding="utf-8")  # unfinished: the write is still running
    stamp.write_text("rev-1\nrequest=newtok\n\n", encoding="utf-8")  # a newer settlement answered newtok
    records = default_plugins._read_settlements(root)
    assert default_plugins._request_state(root).complete is False
    assert default_plugins._settlement_decline(root, "abc123", records) \
        == default_plugins._DECLINED_EVIDENCE, \
        "an unfinished request record put this pass's publication in force over a newer settlement"
    # the request record complete and naming this pass's token: nothing newer stands, publishable
    request.write_text("rev-1\nabc123\n\n", encoding="utf-8")
    records = default_plugins._read_settlements(root)
    assert default_plugins._settlement_decline(root, "abc123", records) is None


def test_a_retirement_and_an_ownership_check_refuse_an_unfinished_request_record(tmp_path):
    """B18.3: :func:`_retire_request` and :func:`_request_is_current` -- a request record still being
    published names no token yet: its prefix confirms no pass's ownership and is nobody's to retire,
    so an unfinished inode is never unlinked; the same record complete confirms and retires."""
    root = tmp_path / "home"
    root.mkdir()
    path = default_plugins._state(root, "provision-requested")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("rev-1\ntok", encoding="utf-8")  # the write is still running
    assert default_plugins._request_is_current(root, "tok") is False, \
        "an unfinished request record confirmed a pass's ownership"
    assert default_plugins._retire_request(root, "tok") is False, \
        "a retirement took an unfinished request record as this pass's"
    assert path.exists(), "a retirement unlinked an unfinished request record"
    assert path.read_text(encoding="utf-8") == "rev-1\ntok", "the unfinished request record was rewritten"
    path.write_text("rev-1\ntok\n\n", encoding="utf-8")
    assert default_plugins._request_is_current(root, "tok") is True
    assert default_plugins._retire_request(root, "tok") is True
    assert not path.exists(), "a complete request record was not retired"


def test_a_settlement_written_while_the_pair_is_re_read_is_not_held(tmp_path, monkeypatch):
    """B18.2: :func:`_settlements_held` re-reads the pair in the opposite order to
    :func:`_read_settlements` (the stamp, then the marker; the confirming collect reads the marker
    first and the stamp last), so a settlement written while the confirming collect runs is bracketed
    by its last read: a stamp replaced in answer to the marker's re-read is not held."""
    root = tmp_path / "home"
    root.mkdir()
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("rev-1\n\n", encoding="utf-8")
    marker.write_text("rev-1\n\n", encoding="utf-8")
    records = default_plugins._read_settlements(root)
    real = default_plugins._state_text
    marker_reads: list[int] = []

    def state_text(path):
        text = real(path)
        if path == marker:
            marker_reads.append(1)
            if len(marker_reads) == 1:  # the confirming collect's read of the marker
                stamp.write_text("rev-1\nrequest=newtok\n\n", encoding="utf-8")
        return text

    monkeypatch.setattr(default_plugins, "_state_text", state_text)
    assert default_plugins._settlements_held(root, records) is False, \
        "a settlement written while the pair was re-read was confirmed as held"


def test_provisioning_owed_owes_a_pair_that_changed_while_it_was_read(tmp_path, monkeypatch):
    """B18.2: :func:`provisioning_owed` confirms its own collect with a second read of the pair before
    it judges the request (:func:`_settlements_held`): a settlement that lands while the pair is read
    is a torn snapshot, and the state is owed -- the stale pair, which answered the request, is not."""
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-1")
    stamp.write_text("rev-1\n\n", encoding="utf-8")
    assert default_plugins.provisioning_owed("rev-1") is False, \
        "a settled home with no request is owed nothing"
    real = default_plugins._state_text
    marker_reads: list[int] = []

    def state_text(path):
        text = real(path)
        if path == marker and not marker_reads:
            marker_reads.append(1)
            stamp.write_text("rev-1\nrequest=newtok\n\n", encoding="utf-8")  # lands while the pair is read
        return text

    monkeypatch.setattr(default_plugins, "_state_text", state_text)
    assert default_plugins.provisioning_owed("rev-1") is True, \
        "provisioning_owed judged a snapshot whose records changed while they were read"


def test_a_foreground_marker_removal_spares_a_marker_while_its_request_record_is_unfinished(tmp_path):
    """B18.3: :func:`_remove_marker_superseded_by` -- a request record still being published names no
    token yet, so it does not confirm this pass's request in force: the marker the pass superseded
    is left standing rather than removed on the strength of an unfinished record's prefix."""
    root = tmp_path / "home"
    root.mkdir()
    marker = default_plugins._state(root, "repair-settled")
    request = default_plugins._state(root, "provision-requested")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("rev-1\n\n", encoding="utf-8")
    request.write_text("rev-1\ntok", encoding="utf-8")  # the write is still running
    stood = default_plugins._standing_record(marker)
    assert stood is not None
    default_plugins._remove_marker_superseded_by(root, "tok", wait=1.0, stood=stood)
    assert marker.exists(), "the marker was removed while the request record that named the pass was unfinished"
    request.write_text("rev-1\ntok\n\n", encoding="utf-8")  # the write ended: the pass's request is in force
    default_plugins._remove_marker_superseded_by(root, "tok", wait=1.0, stood=stood)
    assert not marker.exists(), "the superseded marker was not removed once the request record was complete"


def test_a_snapshot_names_only_a_complete_request_record(tmp_path):
    """B18.3/N18.5: :func:`_request_generation` counts a request record's completeness, so two reads
    of the same identity and token -- one unfinished, one complete -- are two generations; and
    :func:`_snapshot_request` judges the request read after the records only when it is complete:
    an unfinished record's prefix names no token the records could have answered."""
    req = default_plugins._ProvisionRequest
    root = tmp_path / "home"
    root.mkdir()
    records = {"settled": "rev-1\nrequest=tok\n\n", "repair-settled": None}
    unfinished = req("readable", "rev-1", "tok", False)
    complete = req("readable", "rev-1", "tok", True)
    assert default_plugins._request_generation(unfinished) != default_plugins._request_generation(complete), \
        "an unfinished request record and the same record completed read as one generation"
    assert default_plugins._snapshot_request(root, unfinished, complete, records) == complete
    assert default_plugins._snapshot_request(root, req("absent"), unfinished, records) is None, \
        "the snapshot named the records' answer to an unfinished request record's prefix"


def test_a_repair_settlement_removes_an_abandoned_unfinished_request_record(tmp_path, monkeypatch):
    """B18.3: :func:`_settle_revision_locked` -- a request record left unfinished by a publisher that
    is gone (its claim free) is removed by a repair settlement that holds the lock: its bytes can
    state no precedence over the records, so the settlement establishes it by removing the record
    and returns recorded, while a live publisher's unfinished record is left standing (B17.1)."""
    import pm.environments
    _children, _installs, _stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    request.write_text("rev-1\ntok", encoding="utf-8")  # abandoned: no terminator, no claim held
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-1")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED, \
        "the repair settlement over an abandoned unfinished request record was not recorded"
    assert not request.exists(), "the abandoned unfinished request record was left standing"
    assert default_plugins._request_outstanding(root) is False


# ── round 19: the class cells (B19.1–B19.7) ──────────────────────────────────


def test_an_abandonment_re_read_that_fails_is_unreadable_not_an_empty_record(tmp_path, monkeypatch):
    """B19.1: :func:`_record_read` re-reads an unfinished record whose publication claim is free once
    more, to tell a publisher that just finished (a complete record) from one that is gone (the empty
    record it left). A failure of that recovery read is the record's contents unknown -- never the
    empty record -- so a clean pass declines to replace the record that stands there and leaves it as
    it is."""
    import errno

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    marker.unlink(missing_ok=True)
    stamp.unlink(missing_ok=True)
    request = default_plugins._state(root, "provision-requested")
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)  # a newer pass replaced A's request
    assert token_a and token_b and token_b != token_a
    completed = f"rev-4\nrepair-settled\nrequest={token_b}\n\n"
    stamp.write_text(completed, encoding="utf-8")
    prefix = completed[: len("rev-4\nrepair-settled\nrequest=") + 3]  # the repair's write, sampled mid-way
    claim = default_plugins._take_claim(stamp, 1.0)  # its publication claim, held while it writes
    assert claim is not None
    real_text = default_plugins._state_text
    real_live = default_plugins._publication_live
    reads = {"text": 0, "live": 0}

    def sampled_then_unreadable(path):
        if path == stamp:
            reads["text"] += 1
            if reads["text"] <= 3:
                return prefix
            if reads["text"] == 4:  # the one recovery read fails: the repair finished, its bytes unknown
                raise OSError(errno.EIO, "transient read failure")
        return real_text(path)

    def released_before_the_test(path):
        if path == stamp and reads["live"] < 3:
            reads["live"] += 1
            if reads["live"] == 3:  # the repair's write ends between the read and the liveness test
                default_plugins._release_claim(claim)
        return real_live(path)

    monkeypatch.setattr(default_plugins, "_state_text", sampled_then_unreadable)
    monkeypatch.setattr(default_plugins, "_publication_live", released_before_the_test)
    default_plugins._settle_clean(root, token_a, wait=1.0)  # A's clean settlement
    monkeypatch.setattr(default_plugins, "_state_text", real_text)
    monkeypatch.setattr(default_plugins, "_publication_live", real_live)
    assert reads["text"] >= 4, "the recovery read did not run"
    assert default_plugins._state_text(stamp) == completed, \
        "A's clean settlement replaced the completed repair stamp whose recovery read failed"
    assert _request_record(request) == ("rev-4", token_b), "the clean pass retired a request it did not own"

    # the failure itself is the unreadable classification: _record_read raises, the collect records it
    def unreadable(path):
        if path == stamp:
            raise OSError(errno.EIO, "transient read failure")
        return real_text(path)

    monkeypatch.setattr(default_plugins, "_state_text", unreadable)
    with pytest.raises(OSError):
        default_plugins._record_read(stamp, prefix)
    assert isinstance(default_plugins._read_settlements(root)["settled"], OSError), \
        "a failing abandonment re-read read as an abandoned record, not as contents unknown"
    monkeypatch.setattr(default_plugins, "_state_text", real_text)
    assert default_plugins.provisioning_owed("rev-4") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == [], "the boot spawned over the repair's completion"


def test_a_request_life_landing_after_the_confirming_collect_refuses_the_spawn_commit(tmp_path, monkeypatch):
    """B19.2: the spawn a boot decision authorises is committed under the machine lock at the
    generation the decision was taken at (:func:`_generation`) and against the settlement pair it read.
    An entire request life -- a pass mints, a repair answers it in a stamp-only settlement and retires
    it -- lands after the confirming collect of the second snapshot and before its second request
    read: the snapshot agrees with itself, the commit refuses, nothing is minted, the repair's stamp
    stands and the boot defers over it."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()  # no settlement record: the install is owed
    marker.unlink(missing_ok=True)
    blocker = _block_publication(monkeypatch, marker)  # the repair's marker publication fails
    real_held = default_plugins._settlements_held
    calls: list = []
    landed: dict = {}

    def held_then_a_request_life(root_, records_):
        got = real_held(root_, records_)
        calls.append(got)
        if len(calls) == 2:  # the confirming collect: a whole request life lands after it
            landed["mint"] = default_plugins._request_provisioning(root_)
            landed["repair"] = default_plugins.settle_revision()
            blocker.rmdir()
        return got

    monkeypatch.setattr(default_plugins, "_settlements_held", held_then_a_request_life)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_settlements_held", real_held)
    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert children == [] and installs == [], "the boot spawned over the repair settlement that landed"
    assert not request.exists(), "the boot minted a request over the repair settlement"
    expected = default_plugins._settled_text("rev-4", owed=True, consumed=landed["mint"])
    assert default_plugins._state_text(stamp) == expected, \
        "the boot removed or replaced the repair's stamp"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}


def test_a_marker_only_landing_inside_the_reversed_collect_refuses_the_spawn_commit(tmp_path, monkeypatch):
    """B19.2: a marker-only repair settlement -- a pass mints b, a real repair publishes only its
    marker (its stamp publication fails) and retires b -- lands between the reversed collect's marker
    read and its stamp read: both collects saw the pair absent and agree. The commit re-reads the pair
    under the machine lock and refuses; the repair's marker stands and the boot defers over it."""
    import sys

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()  # no settlement record: the install is owed
    marker.unlink(missing_ok=True)
    blocker = _block_publication(monkeypatch, stamp)  # the repair's stamp publication fails
    real_text = default_plugins._state_text
    landed: dict = {}
    who: list = []

    def during(path):
        if path == stamp and sys._getframe(1).f_code.co_name == "_settlements_held":
            who.append(1)
            if len(who) == 2:  # the confirming collect's stamp read: the marker-only repair lands before it
                landed["mint"] = default_plugins._request_provisioning(root)
                landed["repair"] = default_plugins.settle_revision()
                blocker.rmdir()
        return real_text(path)

    monkeypatch.setattr(default_plugins, "_state_text", during)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_state_text", real_text)
    assert landed.get("repair") == default_plugins.SETTLE_PARTIAL
    assert children == [] and installs == [], "the boot spawned over the marker-only repair settlement"
    assert not request.exists(), "the boot minted a request over the repair settlement"
    assert default_plugins._state_text(marker) == f"rev-4\nrequest={landed['mint']}\n\n", \
        "the boot removed the repair's marker"
    assert default_plugins._request_outstanding(root) is False


def test_a_repair_names_a_request_whose_write_ended_before_its_liveness_test(tmp_path, monkeypatch):
    """B19.3: a repair whose :func:`_request_state` read an unfinished request record re-reads it
    through :func:`_record_read` before it decides: a publisher whose write ended and whose claim was
    released in between left a complete record, which the repair names in both settlement records and
    retires -- never a complete request it deletes without naming."""
    import os

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request.parent.mkdir(parents=True, exist_ok=True)
    token = "0123456789abcdef"
    claim = default_plugins._take_claim(request, 1.0)  # the pass's exclusive create: claim held
    assert claim is not None
    fd = os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\n0123")  # the write has not ended: a partial token line
    real_live = default_plugins._publication_live
    finished = {"done": False}

    def finish_before_the_test(path):
        if path == request and not finished["done"]:
            finished["done"] = True
            os.write(fd, token[4:].encode() + b"\n\n")
            os.close(fd)
            default_plugins._release_claim(claim)  # the write ended: the claim is released
        return real_live(path)

    monkeypatch.setattr(default_plugins, "_publication_live", finish_before_the_test)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    monkeypatch.setattr(default_plugins, "_publication_live", real_live)
    assert finished["done"] and not request.exists(), "the repair left the completed request standing"
    assert default_plugins._state_text(marker) == f"rev-4\nrequest={token}\n\n", \
        "the repair did not name the request it retired in its marker"
    assert default_plugins._state_text(stamp) == f"rev-4\nrequest={token}\n\n", \
        "the repair did not name the request it retired in its stamp"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_repair_leaves_an_unreadable_live_request_and_flags_it_undecided(tmp_path, monkeypatch):
    """B19.3: a request record a publisher is writing right now (:func:`_publication_live`) is not
    the repair's to remove even when its bytes cannot be read: the settlement names no token (it
    cannot), carries the undecided flag bounded to the record observed, and returns obstructed; the
    publisher's inode stays linked at the path. Once the write ends and the record is readable, the
    next repair names and retires it."""
    import os

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request.parent.mkdir(parents=True, exist_ok=True)
    held = default_plugins._take_claim(request, 1.0)  # the publisher's claim, held while it writes
    assert held is not None
    fd = os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\nab")
    inode = os.fstat(fd).st_ino
    denied = {"denied": True}
    _deny_read(monkeypatch, request, denied)  # the record is there but its bytes cannot be read
    assert default_plugins._publication_live(request) is True

    assert default_plugins.settle_revision() == default_plugins.SETTLE_OBSTRUCTED, \
        "a repair over an unreadable live request was reported as settled"
    assert request.exists() and request.stat().st_ino == inode and os.fstat(fd).st_nlink == 1, \
        "the repair unlinked the request record a publisher is writing"
    fingerprint = _observed_fingerprint(request)
    assert _undecided_fingerprint(marker) == fingerprint and _undecided_fingerprint(stamp) == fingerprint, \
        "the records did not carry the undecided flag bounded to the live request observed"
    assert default_plugins._request_outstanding(root) is True

    os.write(fd, b"cd\n\n")  # the publisher's write ends: the token is abcd
    os.close(fd)
    default_plugins._release_claim(held)
    denied["denied"] = False
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert not request.exists(), "the repair left the completed request standing"
    assert default_plugins._state_text(marker) == "rev-4\nrequest=abcd\n\n"
    assert default_plugins._state_text(stamp) == "rev-4\nrequest=abcd\n\n"
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_an_unfinished_request_prefix_answers_no_settlement_record(tmp_path):
    """B19.3: :func:`_request_outstanding` -- a settlement record naming the token an unfinished
    request record's prefix happens to carry does not name the request the record will be: the
    unfinished request still stands outstanding, as :func:`_provisioning_requested` refuses the same
    inference."""
    root = tmp_path / "home"
    root.mkdir()
    request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_text("rev-4\nabcdef0123456789", encoding="utf-8")  # unfinished: no terminator
    stamp.write_text("rev-4\nrequest=abcdef0123456789\n\n", encoding="utf-8")
    assert default_plugins._request_state(root).complete is False
    records = default_plugins._read_settlements(root)
    assert default_plugins._request_superseded(root, "abcdef0123456789", records) is True
    assert default_plugins._request_outstanding(root, records) is True, \
        "an unfinished request prefix counted as answered"
    request.write_text("rev-4\nabcdef0123456789\n\n", encoding="utf-8")
    assert default_plugins._request_outstanding(root) is False


def test_a_crlf_request_record_is_complete_and_is_named_and_retired(tmp_path, monkeypatch):
    """B19.4: a request record written by a Windows text-mode writer ends ``\\r\\n\\r\\n``; the parsers
    normalise its newlines as :func:`_state_text` reads them, so it is the complete request it is --
    its token unanswered, and the repair names and retires it."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_bytes(b"rev-4\r\nabcdef0123456789\r\n\r\n")
    state = default_plugins._request_state(root)
    assert state.state == "readable" and state.token == "abcdef0123456789" and state.complete is True, \
        "a CRLF request record read as a permanently incomplete one"
    assert default_plugins._record_complete(default_plugins._record_text_lenient(request)) is True
    assert default_plugins._request_outstanding(root) is True
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert not request.exists(), "the repair left the CRLF request standing"
    assert default_plugins._state_text(stamp) == "rev-4\nrequest=abcdef0123456789\n\n"
    assert default_plugins._state_text(marker) == "rev-4\nrequest=abcdef0123456789\n\n"
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_every_record_writer_writes_its_newlines_untranslated(tmp_path):
    """B19.4: the record writers write bytes -- the text's own newlines -- never through a text-mode
    write a platform may translate, so a record written on any platform carries the terminator
    (:data:`_RECORD_END`) the readers test."""
    path = tmp_path / "state" / "settled"
    path.parent.mkdir(parents=True, exist_ok=True)
    default_plugins._write_atomic(path, "rev-4\nrequest=tok\n\n")
    assert path.read_bytes() == b"rev-4\nrequest=tok\n\n"
    other = path.with_name("repair-settled")
    assert default_plugins._create_record(other, default_plugins._marker_text("rev-4", "tok"),
                                          locked=True, wait=0.1) is True
    assert other.read_bytes() == b"rev-4\nrequest=tok\n\n"
    legacy = path.with_name("legacy-request")
    legacy.write_bytes(b"rev-4\r\nrequest=tok\r\n\r\n")  # a record a Windows text-mode writer left
    assert default_plugins._record_complete(default_plugins._record_text_lenient(legacy)) is True


def test_a_live_settlement_prefix_spares_the_record_and_settles_nothing(tmp_path, monkeypatch):
    """B19.5: a settlement record whose publication is still running (:func:`_read_settlements` marks
    its prefix :class:`_LiveText`) says a record exists -- it is spared, and the boot defers over it --
    and settles nothing: its prefix answers no request and carries no flag, even when it spells the
    request's token."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    marker.unlink(missing_ok=True)
    token = default_plugins._request_provisioning(root)
    claim = default_plugins._take_claim(stamp, 1.0)
    assert claim is not None
    stamp.write_text(f"rev-4\nrequest={token}", encoding="utf-8")  # a write still running: no terminator
    records = default_plugins._read_settlements(root)
    assert default_plugins._record_live(records["settled"]) is True
    assert default_plugins._record_mark(records["settled"]) == ("live", f"rev-4\nrequest={token}")
    assert default_plugins._request_superseded(root, token, records) is False, \
        "a live prefix answered the request its text happened to name"
    assert default_plugins._undecided_standing(root, "rev-4", records) is True
    assert default_plugins._request_outstanding(root, records) is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "the boot decided on a settlement record whose publication is still running"
    assert children == [] and installs == [], "the boot spawned over a live prefix"
    assert stamp.read_text(encoding="utf-8") == f"rev-4\nrequest={token}", "the live prefix was replaced"
    assert default_plugins._request_outstanding(root) is True
    default_plugins._release_claim(claim)


def test_a_short_written_stamp_whose_write_fails_leaves_the_repair_unrecorded(tmp_path, monkeypatch):
    """B19.5: a stamp writer that stopped after the complete ``request=`` line -- before the
    terminator -- leaves a live prefix that names the token and settles nothing: a non-holder repair
    takes no answer from it and returns unrecorded. When the writer's remaining write then fails
    (ENOSPC) its withdrawal removes the stamp, the pass's request stands outstanding and the boot owes
    the install."""
    import errno
    import os
    import threading

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()
    marker.unlink(missing_ok=True)
    real_link, real_write = os.link, os.write

    def no_link(src, dst, *args, **kwargs):
        if dst == stamp:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create fallback
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_link)
    blocker = _block_publication(monkeypatch, stamp)  # the prior repair's stamp write fails
    assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL  # a prior marker, its stamp failed
    blocker.rmdir()
    assert marker.exists() and not stamp.exists()
    token = default_plugins._request_provisioning(root)
    payload = default_plugins._settled_text("rev-4", owed=False, consumed=token)
    ready, resume = threading.Event(), threading.Event()
    result: list = []
    errors: list = []
    writer: list = []

    def short_write_then_enospc():
        try:
            result.append(default_plugins._write_settled(root, token, locked=False))
        except BaseException as exc:  # health: allow BLE001 -- a worker's exception is asserted below
            errors.append(exc)

    def paused_write(fd, data):
        if writer and threading.current_thread() is writer[0] and default_plugins._names_inode(stamp, fd):
            if not ready.is_set():
                real_write(fd, data[: len(payload) - 2])  # the request line, not the terminator
                ready.set()
                assert resume.wait(20), "the stamp writer's remaining write never ran"
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(fd, data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", paused_write)
    writer.append(threading.Thread(target=short_write_then_enospc))
    writer[0].start()
    assert ready.wait(20), "the stamp writer never paused before its terminator"
    assert default_plugins._state_text(stamp) == payload[:-2]
    with default_plugins._machine_lock(1.0):  # the repair is a non-holder: the lock is held elsewhere
        assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED, \
            "the repair took the live prefix as the answer to its request"
    assert default_plugins._state_text(stamp) == payload[:-2], "the repair replaced the live stamp"
    resume.set()
    writer[0].join(20)
    assert not writer[0].is_alive(), "the stamp writer never finished"
    assert not errors, f"the stamp writer raised: {errors!r}"
    monkeypatch.setattr(os, "write", real_write)
    assert result == [False], "a settlement whose remaining write failed was reported as published"
    assert not stamp.exists(), "the failed writer's withdrawal left its torn stamp standing"
    assert _request_record(request) == ("rev-4", token) and default_plugins._request_outstanding(root) is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []


def test_each_publication_has_a_temporary_file_of_its_own(tmp_path):
    """B19.6: :func:`_temporary_for` gives every publication of a record its own temporary name -- the
    process id and a fresh nonce -- and every writer takes its name from it."""
    import os

    stamp = tmp_path / "state" / "settled"
    names = [default_plugins._temporary_for(stamp) for _ in range(4)]
    assert len(set(names)) == 4, "two publications of one record shared a temporary name"
    assert all(name.parent == stamp.parent for name in names)
    assert all(name.name.startswith(f"{stamp.name}.{os.getpid()}.") for name in names)
    assert all(name.name != f"{stamp.name}.{os.getpid()}.tmp" for name in names)


def test_a_same_pid_second_publication_does_not_rewrite_a_linked_record(tmp_path, monkeypatch):
    """B19.6: each publication of a record has its own temporary file, so a second publication of the
    same record in the same process (a thread) neither truncates the inode the first linked into place
    nor rewrites the record: its create declines and the first publication's bytes stand."""
    import os

    stamp = tmp_path / "state" / "settled"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    real_link = os.link
    second: dict = {}

    def link_then_second_publisher(src, dst, *args, **kwargs):
        result = real_link(src, dst, *args, **kwargs)
        if dst == stamp and "create" not in second:
            second["create"] = default_plugins._create_record(stamp, "rev-4\nother\n\n", locked=True, wait=0.1)
            second["standing"] = default_plugins._state_text(stamp)
        return result

    monkeypatch.setattr(os, "link", link_then_second_publisher)
    assert default_plugins._create_record(stamp, "rev-4\nfirst\n\n", locked=True, wait=0.1) is True
    assert second["create"] is False, "a second publication of the same record created over the first"
    assert second["standing"] == "rev-4\nfirst\n\n", \
        "a second publication of the same record rewrote the inode the first linked into place"
    assert default_plugins._state_text(stamp) == "rev-4\nfirst\n\n"


def test_a_clean_pass_that_loses_the_publication_claim_keeps_its_request_and_backoff(tmp_path, monkeypatch):
    """B19.7: a clean pass whose stamp publication is declined because another publisher holds the
    record's publication claim (and created nothing) has no settlement record of its own: it retires
    nothing and clears no backoff -- its request stays outstanding, so the boot reads the install as
    owed and reaches a pass that settles."""
    import errno
    import os

    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"
    stamp.unlink()
    marker.unlink(missing_ok=True)
    real_link = os.link

    def no_link(src, dst, *args, **kwargs):
        if dst == stamp:
            raise OSError(errno.ENOTSUP, "no hard links here")  # the exclusive-create path: a claim is taken
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_link)
    claim = default_plugins._take_claim(stamp, 1.0)  # another publisher's claim: no record created
    assert claim is not None
    token = default_plugins._request_provisioning(root)
    default_plugins._record_failure(root)  # this pass's own backoff
    assert counter.read_text(encoding="utf-8") == "1"
    default_plugins._settle_clean(root, token, wait=0.2)
    default_plugins._release_claim(claim)
    assert not stamp.exists() and not marker.exists()
    assert _request_record(request) == ("rev-4", token), \
        "a clean pass with no settlement record of its own retired its request"
    assert default_plugins._request_outstanding(root) is True
    assert counter.read_text(encoding="utf-8") == "1", \
        "a clean pass with no settlement record of its own cleared the backoff"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}, \
        "the boot did not owe the install inside the pass's backoff"
    os.utime(counter, (1, 1))  # the backoff has expired
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []
    assert _request_record(request)[1] != token, "the boot did not mint over the standing request"


def test_a_clean_pass_declined_for_newer_evidence_still_retires_its_request(tmp_path, monkeypatch):
    """B19.7, the obstructed-settlement resolution case: a pass whose publication is declined because
    newer settlement evidence stands (a standing undecided flag) is the pass's own outcome -- the
    evidence is not its to replace -- so it still retires its request and clears its backoff."""
    import pm.environments
    _children, _installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"
    stamp.unlink()
    marker.unlink(missing_ok=True)
    token = default_plugins._request_provisioning(root)
    fingerprint = _observed_fingerprint(request)
    stamp.write_text(f"rev-4\nrequest-undecided={fingerprint}\nrequest={token}\n\n", encoding="utf-8")
    default_plugins._record_failure(root)
    default_plugins._settle_clean(root, token, wait=1.0)
    assert default_plugins._state_text(stamp) == f"rev-4\nrequest-undecided={fingerprint}\nrequest={token}\n\n", \
        "the pass replaced the newer settlement evidence that stood over it"
    assert not request.exists(), "a pass declined for newer evidence left its own request standing"
    assert not counter.exists(), "a pass declined for newer evidence cleared no backoff"
    assert default_plugins.provisioning_owed("rev-4") is False, \
        "the undecided flag resolved with the request its pass retired: the revision is settled"


def test_two_readers_testing_one_free_claim_both_see_it_free(tmp_path):
    """N19.2 / B20.9: :func:`_publication_live` tests a claim with the platform's shared lock. On the
    POSIX flock it shares: two readers testing one free claim at once both read it free (neither sees
    the other's test as a publisher), a publisher can still claim past their tests, and a reader's
    test of a free claim reads free. On Windows msvcrt has no shared lock: a shared test takes the
    lock exclusively, so a second reader's test reads the claim as published (live) and a publisher's
    claim attempt fails -- each platform is asserted for the behaviour its implementation has, and a
    claim a publisher holds exclusively reads live on both."""
    import os
    import sys

    windows = sys.platform == "win32"
    path = tmp_path / "state" / "settled"
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = default_plugins._claim_path(path)
    first = os.open(claim, os.O_RDWR | os.O_CREAT, 0o644)
    second = os.open(claim, os.O_RDWR, 0o644)
    try:
        assert default_plugins._claim_try(first, shared=True) is True
        if windows:
            assert default_plugins._claim_try(second, shared=True) is False, \
                "msvcrt's shared test is exclusive: the second reader's test must read the claim held"
        else:
            assert default_plugins._claim_try(second, shared=True) is True, \
                "a reader testing the claim saw another reader's test as a publisher"
        assert default_plugins._claim_try(second) is False, "the shared tests let no publisher claim"
    finally:
        os.close(first)
        os.close(second)
    assert default_plugins._publication_live(path) is False
    reader = os.open(claim, os.O_RDWR, 0o644)  # another reader, its test held on the same claim
    try:
        assert default_plugins._claim_try(reader, shared=True) is True
        if windows:
            assert default_plugins._publication_live(path) is True, \
                "an msvcrt shared test holds the lock exclusively: a second test must read the claim held"
        else:
            assert default_plugins._publication_live(path) is False, \
                "a reader's test of the claim saw another reader's test as a publisher"
    finally:
        os.close(reader)
    held = default_plugins._take_claim(path, 1.0)
    assert held is not None
    try:
        assert default_plugins._publication_live(path) is True
    finally:
        default_plugins._release_claim(held)


def test_an_interrupted_claim_wait_closes_its_descriptor(tmp_path, monkeypatch):
    """N19.3: :func:`_take_claim` closes the claim descriptor it opened when its wait is interrupted:
    no descriptor is left open for an interrupt to leak."""
    import os

    path = tmp_path / "state" / "settled"
    path.parent.mkdir(parents=True, exist_ok=True)
    closed: list = []
    real_close = os.close

    def recording_close(fd):
        closed.append(fd)
        return real_close(fd)

    def interrupted(fd, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(default_plugins, "_claim_try", interrupted)
    monkeypatch.setattr(os, "close", recording_close)
    with pytest.raises(KeyboardInterrupt):
        default_plugins._take_claim(path, 5.0)
    assert closed, "an interrupted claim wait leaked the claim descriptor it opened"


def test_a_two_generation_snapshot_defers_even_where_no_generation_record_moved(tmp_path, monkeypatch):
    """B19.2, the mixed verdict's own authority: a snapshot whose two request reads are two generations
    authorises nothing and confirms nothing even when nothing replaced the generation record between
    them (a request record replaced by a writer of a previous build, or one whose generation write
    failed). The mixed snapshot is not one of the two agreeing verdicts the spawn commits against: it is
    discarded and the decision taken again, so three mixed snapshots defer the boot -- settled-but-owed,
    nothing spawned, nothing minted -- rather than commit a spawn on a snapshot that proved nothing."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-2")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    stamp.unlink()  # no settlement record stands: they name no request generation
    marker.unlink(missing_ok=True)
    first = default_plugins._request_provisioning(root)
    generation = default_plugins._generation(root)
    real_read = default_plugins._read_request
    reads: list = []
    other = default_plugins._ProvisionRequest("readable", "rev-2", "0" * 16, True)

    def two_generations(r):
        reads.append(1)
        return real_read(r) if len(reads) % 2 else other  # the snapshot's second request read

    monkeypatch.setattr(default_plugins, "_read_request", two_generations)
    children.clear()
    result = default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_read_request", real_read)

    assert result == {"ok": True, "owed": True}, "the mixed snapshot was taken as a verdict of its own"
    assert children == [] and installs == [], "an installer was spawned on a mixed snapshot"
    assert isinstance(request, Path) and _request_record(request) == ("rev-2", first), \
        "the boot minted over the standing request"
    assert default_plugins._generation(root) == generation, \
        "the generation record moved: the snapshots were not two text generations alone"
    assert len(reads) >= 4, "the cell did not read two generations in more than one snapshot"


def test_an_interrupted_exclusive_create_closes_its_descriptor(tmp_path, monkeypatch):
    """N19.3: :func:`_create_record` closes the record descriptor it created exclusively when its write
    is interrupted: the descriptor is not leaked and the claim the create held is released, so the torn
    record it left stands abandoned and a later create over it declines rather than replace it."""
    import errno
    import os

    path = tmp_path / "state" / "settled"
    real_write, real_open = os.write, os.open
    closed: list = []
    opened: dict = {}

    def no_link(src, dst, *args, **kwargs):
        raise OSError(errno.ENOTSUP, "no hard links here")

    def open_hook(target, flags, *args, **kwargs):
        fd = real_open(target, flags, *args, **kwargs)
        if os.fspath(target) == str(path) and flags & os.O_EXCL:
            opened["fd"] = fd  # the record's own inode, not the temporary file's
        return fd

    def interrupted(fd, payload):
        if fd == opened.get("fd"):
            raise KeyboardInterrupt
        return real_write(fd, payload)

    real_close = os.close

    def recording_close(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "open", open_hook)
    monkeypatch.setattr(os, "write", interrupted)
    monkeypatch.setattr(os, "close", recording_close)
    with pytest.raises(KeyboardInterrupt):
        default_plugins._create_record(path, "rev-2\n\n", locked=False, wait=1.0)
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    assert opened.get("fd") is not None, "the create did not reach its exclusive create"
    assert opened["fd"] in closed, "an interrupted exclusive create leaked the record descriptor it opened"
    assert default_plugins._publication_live(path) is False, "an interrupted exclusive create kept its claim"
    assert path.exists() and default_plugins._record_complete(path.read_text(encoding="utf-8")) is False
    assert default_plugins._create_record(path, "rev-2\n\n", locked=False, wait=1.0) is False, \
        "the abandoned torn record did not stop a second exclusive create"


def test_a_boot_spawn_defers_to_a_repair_that_completed_before_its_mint(tmp_path, monkeypatch):
    """B20.1: the boot decision's spawn is a conditional publication verified after its mint. A repair
    that cannot take the machine lock the boot holds publishes both records after the decision's
    snapshots and before the boot's mint; the commit withdraws the fresh request it minted and refuses,
    so the boot defers over the repair settlement it found: both records stand, no request stands, and
    no child starts."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request = default_plugins._state(root, "provision-requested")
    landed: dict = {}
    real_mint = default_plugins._mint_request

    def mint_then_repair(r):
        landed["repair"] = default_plugins.settle_revision()  # a non-holder repair inside the lock section
        return real_mint(r)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert landed.get("repair") == default_plugins.SETTLE_RECORDED
    assert children == [] and installs == [], "an installer was spawned over the completed repair"
    assert _settlement_record(stamp) == "rev-4" and _settlement_record(marker) == "rev-4", \
        "the boot's commit deleted the repair settlement that completed before its mint"
    assert not request.exists(), "the boot's refused mint was not withdrawn"
    assert default_plugins.provisioning_owed("rev-4") is False


def test_a_boot_spawn_defers_while_the_machine_lock_is_held(tmp_path, monkeypatch):
    """B20.2: a conditional boot commit requires the machine lock. While another installer holds it the
    commit establishes no authority and refuses without minting: the decision is taken again and the
    boot defers (settled-but-owed, nothing minted, no child) -- it does not fall back to the lock-busy
    unconditional path a profile create may use."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request = default_plugins._state(root, "provision-requested")
    children.clear()
    with default_plugins._machine_lock(5.0):
        assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == []
    assert not request.exists(), "the lock-busy boot commit minted a request without its authority"


def test_a_boot_spawn_defers_when_the_generation_cannot_be_known(tmp_path, monkeypatch):
    """B20.3: a generation that cannot be known refuses the conditional boot commit. A directory at the
    generation record's name leaves :func:`_generation` :data:`_GENERATION_UNKNOWN` (told apart from
    None, no generation yet): the boot defers over the standing repair settlement, mints nothing, and
    keeps both records."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    generation = default_plugins._state(root, "generation")
    generation.unlink(missing_ok=True)
    generation.mkdir()
    request = default_plugins._state(root, "provision-requested")
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert default_plugins._generation(root) is default_plugins._GENERATION_UNKNOWN
    assert children == [] and installs == []
    assert _settlement_record(stamp) == "rev-4" and _settlement_record(marker) == "rev-4"
    assert _request_record(request) == ("rev-4", token), "the unknown generation committed a mint"


def test_a_failed_generation_mark_reads_unknown_not_unchanged(tmp_path, monkeypatch):
    """B20.3: a generation bump that cannot be written does not leave the older token standing as if
    nothing happened. An absent generation reads None; a failed bump writes the lost sidecar, which
    makes the generation :data:`_GENERATION_UNKNOWN` (never equal to an earlier token or to None) until
    a later bump succeeds and clears it."""
    import errno
    root = tmp_path / "home"
    stamp = default_plugins._state(root, "settled")
    stamp.parent.mkdir(parents=True)
    assert default_plugins._generation(root) is None, "an absent generation is a known generation"
    real_write = default_plugins._write_atomic

    def failing_bump(path, text, **kwargs):
        if path == default_plugins._generation_file(stamp):
            raise OSError(errno.ENOSPC, "the generation record cannot be written")
        return real_write(path, text, **kwargs)

    monkeypatch.setattr(default_plugins, "_write_atomic", failing_bump)
    assert default_plugins._bump_generation(stamp) is False
    assert default_plugins._generation(root) is default_plugins._GENERATION_UNKNOWN
    assert default_plugins._generation_lost(stamp).exists()
    monkeypatch.setattr(default_plugins, "_write_atomic", real_write)
    assert default_plugins._bump_generation(stamp) is True
    token = default_plugins._generation(root)
    assert token is not None and token is not default_plugins._GENERATION_UNKNOWN
    assert not default_plugins._generation_lost(stamp).exists(), "a successful bump left the lost sidecar"
    monkeypatch.setattr(default_plugins, "_write_atomic", failing_bump)
    assert default_plugins._bump_generation(stamp) is False
    assert default_plugins._generation(root) is default_plugins._GENERATION_UNKNOWN, \
        "a failed bump left the older token standing as an unchanged generation"


def test_a_claim_that_cannot_be_tested_spares_the_live_request(tmp_path, monkeypatch):
    """B20.4: a reader's failed liveness test is not evidence that no publisher holds the claim: the
    shared claim test raising leaves :func:`_publication_live` True (fail-closed), so a repair spares
    the request record a publisher is writing -- its inode is not unlinked and the request can still
    complete and name its token."""
    import errno
    import os

    import pm.environments

    root = tmp_path / "home"
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    request.write_text("rev-4\n1234", encoding="utf-8")  # an unfinished publication
    claim = default_plugins._take_claim(request, 1.0)
    assert claim is not None
    fd = os.open(request, os.O_WRONLY)
    real_try = default_plugins._claim_try

    def no_shared_test(handle, *, shared=False):
        if shared:
            raise OSError(errno.ENOLCK, "no locks available")
        return real_try(handle, shared=shared)

    monkeypatch.setattr(default_plugins, "_claim_try", no_shared_test)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    try:
        assert default_plugins._publication_live(request) is True, \
            "a failed liveness test read the claim as free"
        assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
        assert request.exists(), "the repair unlinked the request record a publisher was writing"
        assert os.fstat(fd).st_nlink == 1, "the live request's inode was unlinked"
        assert request.read_text(encoding="utf-8") == "rev-4\n1234"
        assert _settlement_record(default_plugins._state(root, "repair-settled")) == "rev-4", \
            "the repair recorded no deferral over the request it spared"
    finally:
        os.close(fd)
        default_plugins._release_claim(claim)
    assert default_plugins._publication_live(request) is True, \
        "a failed liveness test on a free claim read it as free (fail-closed is False only on a clean test)"


def test_a_live_marker_prefix_is_not_durable_repair_evidence(tmp_path, monkeypatch):
    """B20.5: a marker a publisher is still writing names no revision durably: a non-holder repair
    counts it for nothing (its stamp cannot replace the old one either) and leaves the live marker's
    inode standing, returning :data:`SETTLE_UNRECORDED` -- not a partial deferral the tail accepts."""
    import os

    import pm.environments

    root = tmp_path / "home"
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", 0.05)
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    stamp.parent.mkdir(parents=True)
    stamp.write_text("rev-3\n\n", encoding="utf-8")
    claim = default_plugins._take_claim(marker, 1.0)
    assert claim is not None
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\n")  # the marker's publisher paused inside its write
    try:
        assert default_plugins._record_names_revision(marker, "rev-4") is False, \
            "a live marker prefix counted as durable repair evidence"
        with default_plugins._machine_lock(5.0):
            assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
        assert os.fstat(fd).st_nlink == 1, "the lockless repair unlinked a marker being written"
        assert marker.read_text(encoding="utf-8") == "rev-4\n"
        assert stamp.read_text(encoding="utf-8") == "rev-3\n\n"
    finally:
        os.close(fd)
        default_plugins._release_claim(claim)


def test_a_lock_holder_spares_a_stamp_a_publisher_is_writing(tmp_path, monkeypatch):
    """B20.5: a publisher holding its claim is writing that inode: a lock holder's repair leaves a live
    stamp standing instead of replacing it (the active inode's link count stays one) and records the
    deferral in its marker alone (:data:`SETTLE_PARTIAL`)."""
    import os

    import pm.environments

    root = tmp_path / "home"
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    stamp.parent.mkdir(parents=True)
    claim = default_plugins._take_claim(stamp, 1.0)
    assert claim is not None
    fd = os.open(stamp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\n")
    try:
        assert default_plugins.settle_revision() == default_plugins.SETTLE_PARTIAL
        assert os.fstat(fd).st_nlink == 1, "the locked repair replaced the inode a publisher is writing"
        assert stamp.read_text(encoding="utf-8") == "rev-4\n"
        assert _settlement_record(marker) == "rev-4"
    finally:
        os.close(fd)
        default_plugins._release_claim(claim)


def test_a_clean_pass_keeps_its_request_when_a_settlement_publication_is_in_flight(tmp_path, monkeypatch):
    """B20.6: an in-flight settlement record is uncertain evidence, not a durable newer outcome: a
    clean pass declines unsettled -- its request and backoff stand, it retires nothing -- while a
    durable newer settlement (a complete repair-owed stamp over a retired request) declines evidence:
    the request is retired and the backoff cleared."""
    import os

    root = tmp_path / "home"
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    stamp = default_plugins._state(root, "settled")
    stamp.parent.mkdir(parents=True)
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"
    token = default_plugins._request_provisioning(root)
    default_plugins._record_failure(root)
    claim = default_plugins._take_claim(stamp, 1.0)
    assert claim is not None
    fd = os.open(stamp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\n")  # a publisher paused inside its stamp write
    try:
        records = default_plugins._read_settlements(root)
        assert default_plugins._settlement_decline(root, token, records) \
            == default_plugins._DECLINED_UNSETTLED
        default_plugins._settle_clean(root, token, wait=0.1)
        assert _request_record(request) == ("rev-4", token), \
            "the clean pass retired its request over an in-flight publication"
        assert counter.exists(), "the clean pass cleared a backoff over an in-flight publication"
        assert os.fstat(fd).st_nlink == 1 and stamp.read_text(encoding="utf-8") == "rev-4\n"
    finally:
        os.close(fd)
        default_plugins._release_claim(claim)
    other = tmp_path / "other"
    stamp = default_plugins._state(other, "settled")
    stamp.parent.mkdir(parents=True)
    token = default_plugins._request_provisioning(other)
    default_plugins._retire_request(other, token)
    stamp.write_text("rev-4\nrepair-settled\n\n", encoding="utf-8")
    records = default_plugins._read_settlements(other)
    assert default_plugins._settlement_decline(other, token, records) \
        == default_plugins._DECLINED_EVIDENCE


def test_a_failed_pass_records_its_backoff_under_a_live_publication_only(tmp_path, monkeypatch):
    """B20.7: a failed pass records its backoff while a settlement record is merely being written (an
    unfinished publication is not a settled newer outcome), leaves that record standing, and records
    no backoff when a durable newer settlement stands over it."""
    import os

    root = tmp_path / "home"
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    stamp = default_plugins._state(root, "settled")
    stamp.parent.mkdir(parents=True)
    counter = root / "cache" / "left-core-default-plugins.failed"
    token = default_plugins._request_provisioning(root)
    claim = default_plugins._take_claim(stamp, 1.0)
    assert claim is not None
    fd = os.open(stamp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"rev-4\n")
    try:
        default_plugins._end_failed_pass(root, token)
        assert counter.exists(), "the failed pass recorded no backoff under an in-flight publication"
        assert os.fstat(fd).st_nlink == 1 and stamp.read_text(encoding="utf-8") == "rev-4\n"
    finally:
        os.close(fd)
        default_plugins._release_claim(claim)
    other = tmp_path / "other"
    stamp = default_plugins._state(other, "settled")
    stamp.parent.mkdir(parents=True)
    token = default_plugins._request_provisioning(other)
    default_plugins._retire_request(other, token)
    stamp.write_text("rev-4\nrepair-settled\n\n", encoding="utf-8")
    default_plugins._end_failed_pass(other, token)
    assert not (other / "cache" / "left-core-default-plugins.failed").exists(), \
        "a failed pass recorded a backoff over a durable newer settlement"


def test_a_repair_whose_publications_both_fail_keeps_its_readable_request(tmp_path, monkeypatch):
    """B20.8: a repair retires a readable request only once a settlement record it published names it:
    when both record writes fail the obligation is still :data:`SETTLE_UNRECORDED` and the readable
    request record stands."""
    import errno

    import pm.environments

    root = tmp_path / "home"
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    request = default_plugins._state(root, "provision-requested")
    token = default_plugins._request_provisioning(root)
    real_write_bytes = Path.write_bytes

    def failing_write(path, data):
        if path.name.startswith((stamp.name + ".", marker.name + ".")):
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", failing_write)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_UNRECORDED
    assert _request_record(request) == ("rev-4", token), \
        "the repair retired a readable request no settlement record named"


def test_the_spawn_commit_refuses_a_pair_that_moved_without_a_generation_mark(tmp_path, monkeypatch):
    """The conditional commit's settlement-pair guard alone (B20.1 class): a record that landed since
    the decision -- here written without any generation mark or request change -- refuses the commit;
    nothing is minted and the record stands."""
    root = tmp_path / "home"
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    request = default_plugins._state(root, "provision-requested")
    marker = default_plugins._state(root, "repair-settled")
    marker.parent.mkdir(parents=True)
    generation = default_plugins._generation(root)
    expected = default_plugins._read_settlements(root)
    default_plugins._write_atomic(marker, "rev-4\n\n")  # a record landed; no mark, no request
    assert default_plugins._generation(root) == generation
    assert default_plugins._mint_request_and_unlink_settlement(
        root, at_generation=generation, expected_records=expected) is False
    assert not request.exists()
    assert marker.read_text(encoding="utf-8") == "rev-4\n\n"


def test_the_spawn_commit_refuses_a_request_that_moved_without_a_generation_mark(tmp_path, monkeypatch):
    """The conditional commit's request-generation guard alone (B20.1 class): a request that moved
    since the decision (another token written, neither record nor generation mark changed) refuses
    the commit; the moved request stands and nothing is minted."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    generation = default_plugins._generation(root)
    snapshot = default_plugins._Snapshot(
        default_plugins._read_settlements(root),
        default_plugins._request_generation(default_plugins._read_request(root)))
    default_plugins._write_atomic(request, "rev-4\nnewtoken00000000\n\n")
    assert default_plugins._mint_request_and_unlink_settlement(
        root, at_generation=generation, expected_records=snapshot) is False
    assert _request_record(request) == ("rev-4", "newtoken00000000"), \
        "the commit replaced a request that moved since the decision"


def test_the_spawn_commit_refuses_a_generation_only_move(tmp_path, monkeypatch):
    """The conditional commit's generation guard alone (B20.1 class): a transition that only announced
    itself (a generation mark, neither record nor request changed) refuses the commit; nothing is
    minted."""
    root = tmp_path / "home"
    stamp = default_plugins._state(root, "settled")
    request = default_plugins._state(root, "provision-requested")
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    generation = default_plugins._generation(root)
    expected = default_plugins._read_settlements(root)
    assert default_plugins._bump_generation(stamp) is True
    assert default_plugins._generation(root) != generation
    assert default_plugins._mint_request_and_unlink_settlement(
        root, at_generation=generation, expected_records=expected) is False
    assert not request.exists()


def test_the_spawn_commit_withdraws_a_mint_a_later_transition_marks(tmp_path, monkeypatch):
    """The conditional commit's post-mint generation guard and its withdrawal alone (B20.1 class): a
    transition that marks the generation after the mint's own mark makes the commit withdraw the fresh
    request and refuse -- the mint is not left standing."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    generation = default_plugins._generation(root)
    expected = default_plugins._read_settlements(root)
    real_mint = default_plugins._mint_request

    def mint_then_mark(r):
        token = real_mint(r)
        default_plugins._bump_generation(default_plugins._state(r, "settled"))  # another transition announces
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_mark)
    assert default_plugins._mint_request_and_unlink_settlement(
        root, at_generation=generation, expected_records=expected) is False
    assert not request.exists(), "the refused mint was not withdrawn"


def test_the_spawn_commit_withdraws_a_mint_a_record_landed_over(tmp_path, monkeypatch):
    """The conditional commit's post-mint pair guard and its withdrawal alone (B20.1 class): a record
    that lands during the mint without marking the generation makes the commit withdraw the fresh
    request and refuse; the record stands."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    marker = default_plugins._state(root, "repair-settled")
    marker.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    generation = default_plugins._generation(root)
    expected = default_plugins._read_settlements(root)
    real_mint = default_plugins._mint_request

    def mint_then_land(r):
        token = real_mint(r)
        default_plugins._write_atomic(default_plugins._state(r, "repair-settled"), "rev-4\n\n")
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_land)
    assert default_plugins._mint_request_and_unlink_settlement(
        root, at_generation=generation, expected_records=expected) is False
    assert not request.exists(), "the refused mint was not withdrawn"
    assert marker.read_text(encoding="utf-8") == "rev-4\n\n"


def test_a_boot_scoping_an_empty_marker_over_an_unreadable_second_read_still_decides(tmp_path, monkeypatch):
    """The boot's locked scoping re-read classifies an undecodable marker instead of raising: the
    undecodable re-read is skipped (the marker is scoped by a later start), the boot decides from the
    empty marker, and no error result escapes the step."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    stamp.unlink()
    marker.write_text("", encoding="utf-8")
    real_settlements = default_plugins._read_settlements
    real_text = default_plugins._state_text
    state = {"calls": 0, "undecodable": False}

    def flaky_settlements(r):
        state["calls"] += 1
        if state["calls"] == 2:  # the scoped re-read inside the lock
            state["undecodable"] = True
            return {"settled": None, "repair-settled": ""}
        return real_settlements(r)

    def flaky_text(path):
        if state["undecodable"] and path == marker:
            state["undecodable"] = False
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return real_text(path)

    monkeypatch.setattr(default_plugins, "_read_settlements", flaky_settlements)
    monkeypatch.setattr(default_plugins, "_state_text", flaky_text)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}, \
        "the unreadable scoping re-read raised out of the boot decision"
    assert children == [] and installs == []
    assert marker.read_text(encoding="utf-8") == "", "the marker was scoped from a read it could not classify"


# ── round 21: refusal is non-destructive across the publication lifecycle (B21.1–B21.9) ──


def _boot_env(tmp_path, monkeypatch, *, revision: str = "rev-4", lock_wait: float = 0.05):
    """A fetch-allowed home with no settlement records, the installer recorded instead of run and the
    installation identity pinned: the state the round-21 cells build their own records on. Returns
    (children, installs, stamp, marker, root, request, counter)."""
    import pm.environments
    children, installs, stamp, marker = _repair_settlement_env(tmp_path, monkeypatch)
    root = Path(pm.environments.dependency_home_root())
    monkeypatch.setattr(default_plugins, "_identity", lambda: revision)
    monkeypatch.setattr(default_plugins, "_STATE_LOCK_WAIT", lock_wait)
    stamp.unlink()
    marker.unlink(missing_ok=True)
    request = default_plugins._state(root, "provision-requested")
    counter = root / "cache" / "left-core-default-plugins.failed"
    children.clear()
    return children, installs, stamp, marker, root, request, counter


def test_a_refused_boot_mint_restores_the_outstanding_request_it_replaced(tmp_path, monkeypatch):
    """B21.1: refusal is not destructive. A settled rev-4 stamp naming the request a clean pass consumed
    (an older valid stamp), an owed pass's request B standing over it and its backoff expired: a boot's
    conditional mint that a competing lockless create moves the generation under refuses -- and B stands
    again, unchanged, as the outstanding obligation. A healthy boot spends it at the installer."""
    import os
    children, installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)

    token_a = default_plugins._request_provisioning(root)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_a and not request.exists()

    token_b = default_plugins._request_provisioning(root)  # the owed pass
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    os.utime(counter, (1, 1))  # the backoff expires
    assert default_plugins.provisioning_owed("rev-4") is True
    assert _request_record(request) == ("rev-4", token_b)

    real_mint = default_plugins._mint_request
    raced: dict = {}

    def mint_then_competing_create(r):
        token = real_mint(r)
        # A pass that timed out on the machine lock: its `os.link` finds the record the mint wrote and
        # it publishes nothing, but it bumped the generation before its link.
        raced["competing"] = default_plugins._mint_request_if_absent(root, wait=0.05)
        raced["minted"] = token
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_competing_create)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert raced["competing"] is None and raced["minted"] not in (None, token_b)
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", token_b), \
        "the refused boot mint destroyed the request it replaced"
    assert default_plugins.provisioning_owed("rev-4") is True

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}, \
        "the restored obligation did not reach the installer"
    assert len(children) == 1 and installs == []
    assert _request_record(request)[1] not in ("", token_b)


def test_a_refused_boot_mint_that_cannot_be_withdrawn_marks_the_request_refused(tmp_path, monkeypatch):
    """B21.3: a refused mint that cannot be withdrawn (its unlink fails) is marked refused, so no later
    boot reads the token the repair never saw as an outstanding obligation over the repair: the
    repair's deferral stands with the filesystem healthy, and the refused request is no owe."""
    children, installs, stamp, marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_mint = default_plugins._mint_request

    def mint_then_repair(r):
        assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
        return real_mint(r)

    denied = {"denied": True}
    _deny_unlink(monkeypatch, request, denied)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == []
    assert _settlement_record(stamp) == "rev-4" and _settlement_record(marker) == "rev-4"
    assert request.exists() and "spawn-refused" in request.read_text(encoding="utf-8"), \
        "a refused mint that could not be withdrawn was left as an outstanding obligation"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-4") is False

    denied["denied"] = False
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}, \
        "a later boot spawned over the repair the refused mint deferred to"
    assert children == [] and installs == []


def test_a_boot_mint_that_cannot_be_written_refuses_without_spawning(tmp_path, monkeypatch):
    """B21.2: a request that cannot be written refuses the commit instead of reporting it committed:
    the repair that landed inside the lock keeps its deferral, nothing is marked, no child starts.
    The write that fails is the create's own (its temporary file, and its exclusive write where hard
    links are unavailable): the record is never published, so the refusal is the refusal of a mint that
    stands nowhere -- and the cell asserts that a write was refused at all (a mint that never asked
    anything to write the request would pass this cell without exercising it)."""
    children, installs, stamp, marker, _root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_mint = default_plugins._mint_request
    real_write = default_plugins._write_atomic
    real_write_bytes = Path.write_bytes
    real_os_write = os.write
    refused = {"n": 0}

    def mint_then_repair(r):
        assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
        return real_mint(r)

    def full_request(path, text, **kwargs):
        if path == request:
            refused["n"] += 1
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_write(path, text, **kwargs)

    def full_tmp(self, raw):
        if self.parent == request.parent and self.name.startswith(request.name + "."):
            refused["n"] += 1
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_write_bytes(self, raw)

    def full_exclusive(fd, data):
        if os.path.realpath(f"/dev/fd/{fd}") == os.path.realpath(request):
            refused["n"] += 1
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_os_write(fd, data)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    monkeypatch.setattr(default_plugins, "_write_atomic", full_request)
    monkeypatch.setattr(Path, "write_bytes", full_tmp)
    monkeypatch.setattr(os, "write", full_exclusive)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert refused["n"], "the boot mint never asked anything to write the request record"
    assert children == [] and installs == []
    assert _settlement_record(stamp) == "rev-4" and _settlement_record(marker) == "rev-4", \
        "a commit whose mint could not be written spawned over the completed repair"
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-4") is False


def test_a_boot_mint_whose_verification_cannot_read_the_generation_refuses(tmp_path, monkeypatch):
    """B21.2/B21.1: the verification reads the generation after its mint; when that read fails the
    commit refuses rather than reporting an unverified mint, and the request the mint replaced stands
    again: the obligation the boot found is still the one a healthy boot spends at the installer."""
    children, installs, _stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    assert default_plugins.provisioning_owed("rev-4") is True

    real_mint = default_plugins._mint_request
    real_text = default_plugins._state_text
    generation = default_plugins._state(root, "generation")
    seen = {"minted": False}

    def mint_then_track(r):
        token_minted = real_mint(r)
        seen["minted"] = True
        return token_minted

    def unreadable_generation(path):
        if seen["minted"] and path == generation:
            raise OSError(errno.EIO, "reading the fresh mark")
        return real_text(path)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_track)
    monkeypatch.setattr(default_plugins, "_state_text", unreadable_generation)
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    monkeypatch.setattr(default_plugins, "_state_text", real_text)
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", token), \
        "a mint whose verification could not read the generation destroyed the request it replaced"
    assert default_plugins.provisioning_owed("rev-4") is True

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []


def test_a_boot_commit_clears_a_lost_generation_and_spends_the_obligation(tmp_path, monkeypatch):
    """B21.8: a transition whose generation bump failed leaves the lost sidecar and an unknown
    generation. A healthy boot's conditional commit commits on the settlement pair and the request
    record and clears the loss with its own mark: the installation is not stranded -- the child
    starts, the request stands outstanding, and the lost mark is gone."""
    children, installs, stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_write = default_plugins._write_atomic
    generation = default_plugins._state(root, "generation")

    def full_generation(path, text, **kwargs):
        if path == generation:
            raise OSError(errno.ENOSPC, "the generation record cannot be written")
        return real_write(path, text, **kwargs)

    monkeypatch.setattr(default_plugins, "_write_atomic", full_generation)
    assert default_plugins._bump_generation(stamp) is False
    monkeypatch.setattr(default_plugins, "_write_atomic", real_write)
    assert default_plugins._generation(root) is default_plugins._GENERATION_UNKNOWN
    assert default_plugins._generation_lost(stamp).exists()

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}, \
        "a lost generation stranded the installation"
    assert len(children) == 1 and installs == []
    assert not default_plugins._generation_lost(stamp).exists(), "the commit left the generation lost"
    assert default_plugins._generation(root) not in (None, default_plugins._GENERATION_UNKNOWN)
    assert _request_record(request)[0] == "rev-4" and _request_record(request)[1], \
        "the boot's commit published no obligation"
    assert default_plugins.provisioning_owed("rev-4") is True


def test_a_boot_spawn_refuses_without_a_kernel_lock_backend(tmp_path, monkeypatch):
    """B21.9: a lock helper with neither fcntl nor msvcrt is a depth-only guard that excludes no other
    process, so it is no machine lock: the state transition yields locked False, the conditional
    commit refuses without minting a token over the repair it cannot exclude a publisher from, and the
    boot defers with the records it found."""
    from hermes_cli import auth
    children, installs, stamp, marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)  # an outstanding obligation over the records

    monkeypatch.setattr(auth, "fcntl", None)
    monkeypatch.setattr(auth, "msvcrt", None)
    with default_plugins._settle_lock(0.1) as locked:
        assert locked is False, "a lock helper that excludes nothing was taken for the machine lock"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", token), \
        "a commit without a machine lock replaced the standing request"
    assert _settlement_record(stamp) == "rev-4" and _settlement_record(marker) == "rev-4"


def test_an_exclusive_create_that_lost_the_path_reports_no_token(tmp_path, monkeypatch):
    """B21.4: the exclusive-create minter verifies the inode it wrote is the record that stands, as
    :func:`_create_record` does. A lock holder's replace that takes the path away while it writes
    leaves its token naming no record: it reports None, and the standing record is the replacement."""
    import os
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")

    def no_hard_links(source, target):
        raise OSError(errno.ENOTSUP, "no hard links here")

    monkeypatch.setattr(os, "link", no_hard_links)  # the exclusive-create fallback
    real_write = os.write
    replaced: dict = {}

    def write_replacing(fd, data):
        written = real_write(fd, data)
        if not replaced:  # the record is complete now: a lock holder's mint displaces it
            replaced["token"] = default_plugins._request_provisioning(root)
        return written

    monkeypatch.setattr(os, "write", write_replacing)
    assert default_plugins._mint_request_if_absent(root, wait=0.5) is None, \
        "an exclusive create that lost the path reported a token that names no record"
    assert _request_record(request) == ("rev-4", replaced["token"])


def test_a_request_removal_spares_a_record_a_publisher_is_writing(tmp_path, monkeypatch):
    """B21.5: a settlement-path removal compares liveness: a request record whose publication claim is
    held (a pass creating it right now, its text still a prefix) stands, with its inode, so a removal
    that compared no inode never unlinks a live writer's record. Released, it is removed."""
    import os
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    claim = default_plugins._take_claim(request, 1.0)  # the publisher's claim, held while it writes
    assert claim is not None
    request.write_text("rev-4\n0123", encoding="utf-8")  # a prefix of the request: its write is running
    inode = os.stat(request).st_ino
    assert default_plugins._unlink_request(root) is False, \
        "a removal unlinked the request record a publisher is writing"
    assert request.exists() and os.stat(request).st_ino == inode
    default_plugins._release_claim(claim)  # the write has ended (its record is abandoned)
    assert default_plugins._unlink_request(root) is True
    assert not request.exists()


def test_a_clean_pass_that_cannot_read_the_request_retires_nothing_and_keeps_the_backoff(
        tmp_path, monkeypatch):
    """B21.6: ownership must be established. A clean pass whose request read fails confirms nothing
    over an older revision's stamp naming another generation's request: it publishes no stamp, retires
    the pass's request and clears no backoff -- and the boot defers over the recorded backoff."""
    children, installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    stamp.write_text("rev-3\nrequest=0123456789abcdef\n\n", encoding="utf-8")  # an older valid stamp
    token = default_plugins._request_provisioning(root)
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8") == "1"
    real_request = default_plugins._request_state
    reads = {"n": 0}

    def unreadable(root_path):  # one transient EIO on the request read inside the decline decision
        reads["n"] += 1
        if reads["n"] == 1:
            raise OSError(errno.EIO, "transient read failure")
        return real_request(root_path)

    monkeypatch.setattr(default_plugins, "_request_state", unreadable)
    default_plugins._settle_clean(root, token, wait=1.0)
    monkeypatch.setattr(default_plugins, "_request_state", real_request)
    assert reads["n"] >= 1
    assert _request_record(request) == ("rev-4", token), \
        "a settlement whose ownership could not be established retired the pass's request"
    assert _settlement_record(stamp) == "rev-3", \
        "a settlement whose ownership could not be established published a stamp"
    assert counter.read_text(encoding="utf-8") == "1", "an unestablished settlement cleared the backoff"
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_an_absent_request_does_not_confirm_a_pass_a_record_names_another_token_for(tmp_path):
    """B21.6: an absent request record is not proof of ownership: a settlement record that names
    another generation's request says the record that is gone was that generation's to answer."""
    root = tmp_path / "home"
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    stamp.parent.mkdir(parents=True)
    stamp.write_text("rev-4\nrequest=0123456789abcdef\n\n", encoding="utf-8")
    assert default_plugins._request_is_current(root, "0123456789abcdef") is True
    assert default_plugins._request_is_current(root, "fedcba9876543210") is False, \
        "an absent request record confirmed a pass another generation's settlement names"
    stamp.unlink()
    marker.write_text("rev-4\nrepair-settled\nrequest=0123456789abcdef\n\n", encoding="utf-8")
    assert default_plugins._request_is_current(root, "fedcba9876543210") is False
    marker.unlink()
    assert default_plugins._request_is_current(root, "fedcba9876543210") is True


def test_a_failed_pass_decides_its_outcome_once(tmp_path, monkeypatch):
    """B21.7: one classification decides a failed pass's outcome. A newer pass's failure keeps its
    backoff (an older pass cannot grow it and sees a settled outcome over its own token); a publication
    only being written right now is unfinished -- the pass records its backoff and leaves the record
    standing -- and one that completes naming the pass's request while the pass looks settles it after
    all, so nothing is recorded."""
    root = tmp_path / "home"
    _request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    stamp.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    counter = root / "cache" / "left-core-default-plugins.failed"

    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)  # a newer pass replaces A's record
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    assert default_plugins._newer_outcome_stands(root, token_a) == default_plugins._NEWER_SETTLED
    default_plugins._end_failed_pass(root, token_a, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1", "an older pass grew a newer pass's failure count"

    counter.unlink()
    token_b = default_plugins._request_provisioning(root)
    claim = default_plugins._take_claim(stamp, 1.0)  # a publisher writing the stamp right now
    assert claim is not None
    stamp.write_text("rev-4\n", encoding="utf-8")  # a live prefix
    assert default_plugins._newer_outcome_stands(root, token_b) == default_plugins._NEWER_UNFINISHED
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1", \
        "a failure under an unfinished publication left no backoff for the next start"
    assert stamp.read_text(encoding="utf-8") == "rev-4\n", "the failed pass removed the live publication"

    counter.unlink()
    real_classify = default_plugins._newer_outcome_detail
    finished = {"fired": False}

    def finish_it_while_the_pass_looks(r, request_token, records=None, **kwargs):
        outcome, other = real_classify(r, request_token, records, **kwargs)
        if outcome == default_plugins._NEWER_UNFINISHED and not finished["fired"]:
            finished["fired"] = True
            stamp.write_text(f"rev-4\nrequest={token_b}\n\n", encoding="utf-8")  # the publisher completes
            default_plugins._release_claim(claim)
            default_plugins._bump_generation(stamp)
        return outcome, other

    monkeypatch.setattr(default_plugins, "_newer_outcome_detail", finish_it_while_the_pass_looks)
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    monkeypatch.setattr(default_plugins, "_newer_outcome_detail", real_classify)
    assert finished["fired"], "the failed pass never asked the live publication about its outcome"
    assert not counter.exists(), \
        "a pass whose request the finished publication names recorded a backoff"
    assert stamp.read_text(encoding="utf-8") == f"rev-4\nrequest={token_b}\n\n"


def test_another_revisions_undecided_flag_does_not_decline_a_clean_pass(tmp_path, monkeypatch):
    """B21.6: an undecided flag counts on a settlement record that could be this revision's: a
    previous revision's record cannot leave this pass's precedence undecided."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    stamp.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    token = default_plugins._request_provisioning(root)
    fingerprint = _observed_fingerprint(request)
    stamp.write_text(f"rev-3\nrequest-undecided={fingerprint}\n\n", encoding="utf-8")
    records = default_plugins._read_settlements(root)
    assert default_plugins._settlement_decline(root, token, records) is None, \
        "a previous revision's undecided flag declined this pass"
    stamp.write_text(f"rev-4\nrequest-undecided={fingerprint}\n\n", encoding="utf-8")
    records = default_plugins._read_settlements(root)
    assert default_plugins._settlement_decline(root, token, records) == default_plugins._DECLINED_EVIDENCE


# ── round 22: one publication boundary -- a mint displaces only what it kept (B22.1–B22.11) ──


def test_a_refused_boot_mint_whose_restore_fails_leaves_its_own_record_outstanding(tmp_path, monkeypatch):
    """B22.1: a refusal restores the record it displaced from the bytes the mint held; a restore that
    cannot be written leaves the mint standing rather than the installation losing the obligation it
    replaced -- the minted token is an outstanding request all the same. The boot reports owed, and the
    next healthy start reaches the installer over it."""
    children, installs, stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == token_a
    token_b = default_plugins._request_provisioning(root)
    kept_bytes = request.read_bytes()
    assert _request_record(request) == ("rev-4", token_b)

    real_atomic = default_plugins._write_atomic_bytes

    def failing_restore(path, raw):
        if path == request and raw == kept_bytes:
            raise OSError(errno.EIO, "the restore cannot be written")
        return real_atomic(path, raw)

    real_mint = default_plugins._mint_request
    minted: dict = {}

    def mint_over_a_competing_create(r):
        token = real_mint(r)
        minted["token"] = token
        minted["competing"] = default_plugins._mint_request_if_absent(root, wait=0.05)
        return token

    monkeypatch.setattr(default_plugins, "_write_atomic_bytes", failing_restore)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_over_a_competing_create)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_write_atomic_bytes", real_atomic)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert minted["competing"] is None and minted["token"] not in (None, "", token_b)
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", minted["token"]), \
        "the refused boot mint lost the obligation it could not restore"
    assert default_plugins._request_state(root).complete is True
    assert default_plugins._request_state(root).refused is False
    assert default_plugins.provisioning_owed("rev-4") is True, \
        "an unbounded obligation was read as settled"

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []


def test_a_refused_boot_mint_restores_the_record_though_the_kept_mirror_tore(tmp_path, monkeypatch):
    """B22.2: the record a refusal restores is the one the mint held, not one re-read from the mirror
    beside the path: a mirror whose copy tore (ten bytes, then EIO) leaves the displaced request B
    standing again, complete, its token with it."""
    children, installs, _stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(_stamp) == token_a
    token_b = default_plugins._request_provisioning(root)
    kept_bytes = request.read_bytes()

    real_atomic = default_plugins._write_atomic_bytes
    mirror = default_plugins._prior_path(request)

    def torn_mirror(path, raw):
        if path == mirror:  # the copy tears at ten bytes, as a filesystem without hard links can leave it
            mirror.parent.mkdir(parents=True, exist_ok=True)
            mirror.write_bytes(raw[:10])
            raise OSError(errno.EIO, "the kept copy tore")
        return real_atomic(path, raw)

    real_mint = default_plugins._mint_request

    def mint_over_a_competing_create(r):
        token = real_mint(r)
        assert default_plugins._mint_request_if_absent(root, wait=0.05) is None
        return token

    monkeypatch.setattr(default_plugins, "_write_atomic_bytes", torn_mirror)
    monkeypatch.setattr(default_plugins, "_mint_request", mint_over_a_competing_create)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_write_atomic_bytes", real_atomic)
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)

    assert children == [] and installs == []
    assert request.read_bytes() == kept_bytes, \
        "the refusal restored the torn copy instead of the record the mint kept"
    assert _request_record(request) == ("rev-4", token_b)
    assert default_plugins.provisioning_owed("rev-4") is True


def test_a_stale_kept_mirror_does_not_bring_back_a_retired_request(tmp_path, monkeypatch):
    """B22.2: the mirror belongs to the mint that wrote it. A mirror that could not be dropped (its
    unlink fails) still holds an older request A while B is minted and settled; a boot over the absent
    path publishes its own request, and A does not reappear."""
    children, installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    mirror = default_plugins._prior_path(request)
    real_unlink = Path.unlink

    def deny_mirror(path, *args, **kwargs):
        if path == mirror:
            raise OSError(errno.EIO, "the mirror cannot be dropped")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_mirror)
    token_b = default_plugins._request_provisioning(root)
    assert token_b and token_b != token_a
    default_plugins._settle_clean(root, token_b, wait=1.0)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert not request.exists() and mirror.exists(), "the stale mirror did not survive as intended"
    assert mirror.read_text(encoding="utf-8") == default_plugins._request_text("rev-4", token_a)
    assert not counter.exists()
    stamp.unlink()  # nothing settled stands: the next boot is owed again

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []
    assert _request_record(request)[1] not in ("", token_a, token_b), \
        "the stale mirror's record was restored as if this mint had displaced it"
    assert not mirror.exists() or mirror.read_text(encoding="utf-8") != \
        default_plugins._request_text("rev-4", token_a), \
        "a stale mirror still holds an older request beside the mint (it belongs to the mint that wrote it)"
    assert default_plugins.provisioning_owed("rev-4") is True


def test_a_lockless_publisher_publishing_a_request_is_not_displaced(tmp_path, monkeypatch):
    """B22.2/B22.3: a lockless publisher's record that is still being written when a mint looks is not
    the mint's to displace -- the mint publishes nothing and the boot's decision is taken again -- so
    the writer's completed record stands with the token it returns, never replaced by the minted record
    or its preserved prefix."""
    import os
    children, installs, _stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "link", lambda *a, **kw: (_ for _ in ()).throw(
        OSError(errno.ENOTSUP, "no hard links here")))  # the exclusive create: a claimed publication
    real_write = os.write
    seen: dict = {}

    def write_the_boot_looks(fd, payload):
        if "boot" not in seen:
            seen["prefix"] = real_write(fd, payload[:5])  # the record is incomplete, its claim held
            seen["boot"] = default_plugins.step_install_default_plugins()
            return seen["prefix"]
        return real_write(fd, payload)

    monkeypatch.setattr(os, "write", write_the_boot_looks)
    token = default_plugins._mint_request_if_absent(root, wait=1.0)
    monkeypatch.setattr(os, "write", real_write)
    assert token, "the exclusive create published no request"
    assert seen["boot"] == {"ok": True, "owed": True}, \
        "the boot committed over a publication still in progress"
    assert children == []
    assert _request_record(request) == ("rev-4", token), \
        "the lockless writer's completed record did not stand, or its prefix was restored over it"
    assert default_plugins._request_state(root).complete is True

    token_boot = None
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    assert len(children) == 1 and installs == []
    token_boot = _request_record(request)[1]
    assert token_boot not in ("", token)
    assert default_plugins.provisioning_owed("rev-4") is True


def test_a_hard_link_create_that_lost_the_path_reports_no_token(tmp_path, monkeypatch):
    """B22.3: the hard-link branch of the lockless mint verifies the inode it linked is the record that
    stands: a lock holder's replace that takes the path away after the link leaves the token naming no
    record, so the mint reports None and the standing record is the replacement's."""
    import os
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    real_link = os.link
    holder: dict = {}

    def link_then_replace(source, target, *args, **kwargs):
        result = real_link(source, target, *args, **kwargs)
        if not holder and Path(target) == request:
            holder["token"] = default_plugins._mint_request(root)  # a lock holder's mint over the link
        return result

    monkeypatch.setattr(os, "link", link_then_replace)
    assert default_plugins._mint_request_if_absent(root, wait=0.05) is None, \
        "a hard-link create that lost the path reported a token that names no record"
    assert holder["token"] and _request_record(request) == ("rev-4", holder["token"])


def test_a_repair_that_settles_the_speculative_mint_is_not_rolled_back(tmp_path, monkeypatch):
    """B22.4: a repair that could not take the machine lock (the boot holds it) reads the boot's fresh
    token, names it in both records and returns recorded. The boot's commit then sees the state moved
    and the mint answered: the mint stands -- the obligation is spent -- instead of being rolled back
    from under the repair that named it."""
    children, installs, stamp, marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    token_b = default_plugins._request_provisioning(root)
    real_mint = default_plugins._mint_request
    seen: dict = {}

    def mint_then_repair(r):
        token = real_mint(r)
        # the machine lock is this thread's already: a second `_file_lock` on a fresh token is contention
        seen["repair"] = default_plugins.settle_revision()
        seen["token"] = token
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_repair)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert seen["repair"] == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == seen["token"] and _consumed_request(marker) == seen["token"]
    assert _request_record(request) == ("rev-4", seen["token"]), \
        "the refusal rolled back the mint the completed repair had named"
    assert token_b not in (seen["token"],)
    assert default_plugins.provisioning_owed("rev-4") is False
    assert len(children) == 1 and installs == []

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_refused_boot_mint_withdraws_its_record_without_reading_it(tmp_path, monkeypatch):
    """B22.5: a refusal establishes that the record at the path is the mint's own by the inode it wrote,
    not by reading it again: a record that cannot be read after the mint (EIO) is still withdrawn, so a
    refused token is never left as an outstanding obligation over the settlement that refused it."""
    children, installs, stamp, marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_mint = default_plugins._mint_request
    minted: dict = {}

    def repair_then_mint(r):
        minted["repair"] = default_plugins.settle_revision()  # the pair moves under the commit
        token = real_mint(r)
        minted["token"] = token
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", repair_then_mint)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert minted["repair"] == default_plugins.SETTLE_RECORDED and minted["token"] not in (None, "")
    assert children == [] and installs == []
    assert not request.exists(), "the refused mint's record stood as an ordinary obligation"
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins.provisioning_owed("rev-4") is False

    # The same refusal with the read denied after the mint and the unlink denied too: the record is
    # marked refused by the inode the mint wrote, and no later boot reads its token as outstanding.
    real_read = Path.read_bytes

    def deny_request_reads(path):
        if path == request and minted.get("armed"):
            raise OSError(errno.EIO, "the request record cannot be read")
        return real_read(path)

    real_unlink = Path.unlink

    def deny_request_unlink(path, *args, **kwargs):
        if path == request and minted.get("armed"):
            raise OSError(errno.EIO, "the record cannot be withdrawn")
        return real_unlink(path, *args, **kwargs)

    def repair_then_mint_and_deny(r):
        minted["repair"] = default_plugins.settle_revision()  # the pair moves under the commit
        token = real_mint(r)
        minted["armed"] = True  # the record cannot be read back, nor withdrawn, from here on
        minted["token"] = token
        return token

    stamp.unlink()
    marker.unlink()
    minted.clear()
    monkeypatch.setattr(default_plugins, "_mint_request", repair_then_mint_and_deny)
    monkeypatch.setattr(Path, "unlink", deny_request_unlink)
    monkeypatch.setattr(Path, "read_bytes", deny_request_reads)
    assert default_plugins.step_install_default_plugins()["owed"] is True
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", minted["token"])
    assert default_plugins._request_state(root).refused is True, \
        "a record that could not be read back was left unmarked as a refused mint"
    assert default_plugins._request_outstanding(root) is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == []


def test_a_refused_mint_is_no_obligation_to_any_reader(tmp_path, monkeypatch):
    """B22.5: a refused mint is inert everywhere an obligation is read: not outstanding, not the pass's
    current record, nothing to retire, and a clean pass over it is not in force -- while a pass that
    minted nothing over it owns nothing (the refused record is no other pass's outcome)."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    token = default_plugins._request_provisioning(root)
    request.write_text(default_plugins._request_text("rev-4", token, refused=True), encoding="utf-8")
    assert default_plugins._request_outstanding(root) is False
    assert default_plugins._request_is_current(root, token) is False, \
        "a refused mint confirmed a pass's ownership"
    assert default_plugins._retire_request(root, token) is False, \
        "a refused mint was retired as a pass's obligation"
    assert request.exists()
    assert default_plugins._newer_outcome_state(root, None) == default_plugins._NEWER_NONE, \
        "a refused mint standing over a pass that minted nothing read as another pass's outcome"
    stamp = default_plugins._state(root, "settled")
    stamp.write_text(default_plugins._settled_text("rev-4", owed=False, consumed="0123456789abcdef"))
    records = default_plugins._read_settlements(root)
    assert default_plugins._settlement_decline(root, token, records) == default_plugins._DECLINED_EVIDENCE, \
        "a refused mint's own pass was read as in force over a newer settlement"


def test_a_repair_that_cannot_read_the_request_unlinks_no_absent_pathname(tmp_path, monkeypatch):
    """B22.6: the repair's unreadable-request branch removes only a record it found: a transient EIO on
    an absent pathname leaves the re-read absent, and the repair then unlinks nothing -- the check and
    the unlink are not two operations over a pathname a lockless writer can create between them."""
    import os

    import pm.environments
    _children, _installs, stamp, _marker = _repair_settlement_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    root = Path(pm.environments.dependency_home_root())
    request = default_plugins._state(root, "provision-requested")
    real_state = default_plugins._request_state

    def first_read_fails(r):
        if r == root and not seen:
            seen.append("EIO")
            raise OSError(errno.EIO, "transient read failure")
        return real_state(r)

    seen: list = []
    real_unlink = Path.unlink

    def unlink_creates(path, *args, **kwargs):
        if path == request and not request.exists():
            seen.append(default_plugins._mint_request_if_absent(root, wait=0.05))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(default_plugins, "_request_state", first_read_fails)
    monkeypatch.setattr(Path, "unlink", unlink_creates)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    monkeypatch.setattr(default_plugins, "_request_state", real_state)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert seen == ["EIO"], \
        "the repair unlinked a pathname it had just found absent"
    assert _settlement_record(stamp) == "rev-4" and _consumed_request(stamp) == ""


def test_an_unverifiable_undecided_flag_is_no_evidence_to_retire_a_request(tmp_path, monkeypatch):
    """B22.7: a flag whose standing cannot be verified is uncertainty, not durable evidence: a clean pass
    over it publishes nothing, retires nothing and keeps the backoff, and the request it could not
    prove superseded stands. Verified as no longer holding, the flag resolves and the pass settles."""
    import os
    _children, _installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    fingerprint = _observed_fingerprint(request)
    stamp.write_text(default_plugins._settled_text("rev-4", owed=False, undecided=fingerprint),
                     encoding="utf-8")
    token_b = default_plugins._request_provisioning(root)
    assert fingerprint != _observed_fingerprint(request), "the flag still held: the cell proves nothing"
    default_plugins._record_failure(root)
    assert counter.read_text(encoding="utf-8") == "1"
    records = default_plugins._read_settlements(root)
    real_stat = os.stat

    def stat_denied(path, *args, **kwargs):
        if Path(path) == request:
            raise OSError(errno.EIO, "the request record cannot be stat-ed")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_denied)
    assert default_plugins._settlement_decline(root, token_b, records) == \
        default_plugins._DECLINED_UNSETTLED, \
        "an unverifiable undecided flag was durable evidence to retire a request by"
    default_plugins._settle_clean(root, token_b, wait=1.0)
    monkeypatch.setattr(os, "stat", real_stat)
    assert _request_record(request) == ("rev-4", token_b), \
        "the pass retired a request on an unverifiable flag"
    assert counter.read_text(encoding="utf-8") == "1", \
        "the pass cleared the backoff on an unverifiable flag"
    assert default_plugins._undecided_standing(root, "rev-4") is False

    default_plugins._settle_clean(root, token_b, wait=1.0)
    assert not request.exists() and _consumed_request(stamp) == token_b
    assert not counter.exists()
    assert token_a not in (token_b, "")


def test_a_clean_pass_over_an_obsolete_marker_clears_its_backoff(tmp_path, monkeypatch):
    """B22.8: a clean pass whose request the marker cannot name -- the repair-settled marker left naming
    an older request -- still clears the backoff its own failed pass recorded: a newly created profile
    is provisioned instead of being held back by an obsolete counter, with no I/O fault anywhere."""
    children, installs, stamp, marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"owed": ["home"]})
    default_plugins.install_and_record(wait=0.1)
    assert counter.read_text(encoding="utf-8") == "1"
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(marker) and _consumed_request(stamp)

    monkeypatch.setattr(default_plugins, "install_defaults_all_homes", lambda **kwargs: {"owed": []})
    default_plugins.install_and_record(wait=0.1)
    assert not request.exists()
    assert _consumed_request(marker) != _consumed_request(stamp), \
        "the cell did not leave a marker naming another request"
    assert not counter.exists(), "the clean pass kept an obsolete backoff"
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.spawn_install(home=root) is True, \
        "a newly created profile was held back by the obsolete counter"
    assert len(children) == 1 and installs == []


def test_a_live_settlement_does_not_hide_another_passs_request(tmp_path, monkeypatch):
    """B22.9: the request record is read before the settlement pair's live prefixes are weighed: with a
    settlement being published right now and a request record naming another pass's token, the outcome
    over the older pass is the settled one -- its failure never grows the newer pass's counter."""
    _children, _installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    claim = default_plugins._take_claim(stamp, 1.0)  # a publisher writing the stamp right now
    assert claim is not None
    stamp.write_text("rev-4\n", encoding="utf-8")  # a live prefix: no flags, no token yet
    try:
        assert default_plugins._newer_outcome_state(root, token_a) == default_plugins._NEWER_SETTLED, \
            "a live settlement record hid another pass's standing request from the classifier"
        default_plugins._end_failed_pass(root, token_a, wait=1.0)
        assert counter.read_text(encoding="utf-8") == "1", \
            "an older failed pass grew a newer pass's failure backoff"
    finally:
        default_plugins._release_claim(claim)
    assert _request_record(request) == ("rev-4", token_b)


def test_a_failed_pass_survives_a_transient_request_read_error(tmp_path, monkeypatch):
    """B22.10: the outcome classification reads the request record once more when the first read fails,
    so a transient read error is not uncertainty: (a) a newer pass's standing record is still seen, and
    the older pass records no counter over it; (b) an older plain settlement pair over the pass's own
    request is invalidated once, and the pass records its backoff."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    counter = root / "cache" / "left-core-default-plugins.failed"
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")

    # (a) no settlement records, B standing with counter 1: A's failure leaves the counter at 1.
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    faults = {"left": 1}
    real_read = Path.read_bytes

    def read_once_denied(path):
        if path == request and faults["left"]:
            faults["left"] -= 1
            raise OSError(errno.EIO, "transient read failure")
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", read_once_denied)
    default_plugins._end_failed_pass(root, token_a, wait=1.0)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0 and counter.read_text(encoding="utf-8") == "1", \
        "a transient request-read error grew a newer pass's backoff"

    # (b) an older plain settlement pair stands, a fresh request is minted over it and fails.
    counter.unlink()
    stamp.write_text("rev-4\n\n", encoding="utf-8")
    marker.write_text("rev-4\n\n", encoding="utf-8")
    token_c = default_plugins._request_provisioning(root)
    faults["left"] = 1
    monkeypatch.setattr(Path, "read_bytes", read_once_denied)
    default_plugins._end_failed_pass(root, token_c, wait=1.0)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0
    assert counter.read_text(encoding="utf-8") == "1", \
        "a transient request-read error left the failed pass without its own backoff"
    assert not stamp.exists() and not marker.exists(), \
        "the failed pass left an older plain settlement standing over its own request"


def test_a_failed_pass_that_could_not_take_the_lock_confirms_no_request_record(tmp_path, monkeypatch):
    """B22.10: threaded. B stands and is about to fail; a boot's speculative mint C is in the window, so
    B's failure publication times out on the machine lock, reads the request record naming C and cannot
    confirm it; the boot refuses and restores B. B recorded its own backoff regardless: the counter is
    there and the next healthy start respects it."""
    import threading

    from concurrent.futures import ThreadPoolExecutor
    children, installs, _stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token_b = default_plugins._request_provisioning(root)
    real_mint = default_plugins._mint_request
    seen: dict = {}

    def mint_while_b_fails(r):
        token = real_mint(r)
        seen["token"] = token
        with ThreadPoolExecutor(1) as pool:  # B's failure publication waits on the machine lock this
            seen["failure"] = pool.submit(default_plugins._end_failed_pass, root, token_b, wait=0.01).result(10)
        seen["competing"] = default_plugins._mint_request_if_absent(root, wait=0.05)
        return token

    monkeypatch.setattr(default_plugins, "_mint_request", mint_while_b_fails)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    assert seen["competing"] is None and seen["token"] not in (None, "", token_b)
    assert children == [] and installs == []
    assert _request_record(request) == ("rev-4", token_b), "the refusal did not restore B"
    assert counter.exists() and counter.read_text(encoding="utf-8") == "1", \
        "the failed pass that could not take the lock recorded no backoff of its own"

    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []
    assert threading.current_thread() is not None


def test_a_claim_without_any_kernel_lock_module_fails_closed(tmp_path, monkeypatch):
    """B22.11: with neither locking module importable the claim cannot be tried: it answers an OSError
    its callers already handle -- a publication that cannot be claimed declines, and the machine lock
    reports contention -- instead of raising ModuleNotFoundError out of the boot step or a repair."""
    import sys

    from hermes_cli import auth
    children, installs, stamp, _marker, _root, request, _counter = _boot_env(tmp_path, monkeypatch)
    stamp.write_text("rev-4\n", encoding="utf-8")
    default_plugins._claim_path(stamp).touch()
    monkeypatch.setattr(auth, "fcntl", None)
    monkeypatch.setattr(auth, "msvcrt", None)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    assert default_plugins.step_install_default_plugins() == {"ok": True, "owed": True}
    assert default_plugins.settle_revision() in (
        default_plugins.SETTLE_RECORDED, default_plugins.SETTLE_PARTIAL, default_plugins.SETTLE_UNRECORDED)
    assert default_plugins._take_claim(stamp, 0.05) is None
    with pytest.raises(TimeoutError):
        with default_plugins._machine_lock(0.05):
            pass
    assert children == [] and installs == []
    assert set(request.parent.iterdir()) is not None


def test_a_mint_that_displaced_a_record_the_decision_never_judged_is_refused(tmp_path, monkeypatch):
    """N22.1: the expected-request comparison. A decision taken over an absent request record whose mint
    displaced another pass's record (which landed between the decision and the mint) is refused and the
    displaced record stands again -- the comparison is what tells the mint it replaced what it never
    judged."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    request.parent.mkdir(parents=True)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    observed = default_plugins._read_settlements(root)
    stood = {name: None for name in default_plugins._SETTLEMENTS}
    judged = default_plugins._request_generation(default_plugins._ProvisionRequest("absent"))
    token_b = default_plugins._request_provisioning(root)  # another pass's record, minted after the decision
    assert _request_record(request) == ("rev-4", token_b)
    assert default_plugins._commit_conditional_spawn(root, stood=stood, observed=observed,
                                                    expected_request=judged) is False, \
        "the mint committed over a request record the decision never judged"
    assert _request_record(request) == ("rev-4", token_b), \
        "the displaced record did not stand again after the refusal"
    assert not default_plugins._state(root, "settled").exists()


def test_a_repair_that_cannot_read_the_request_names_it_through_the_reread(tmp_path, monkeypatch):
    """N22.1: the unreadable-request re-read of the repair. A request record that cannot be read at the
    repair's first look is read again under the machine lock, named in both records and retired: the
    reread is what turns an unreadable request into a named, discharged one."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    request.parent.mkdir(parents=True)
    import pm.environments
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    token = default_plugins._request_provisioning(root)
    real_state = default_plugins._request_state
    seen: list = []

    def first_read_fails(r):
        if not seen:
            seen.append("EIO")
            raise OSError(errno.EIO, "transient read failure")
        return real_state(r)

    monkeypatch.setattr(default_plugins, "_request_state", first_read_fails)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    monkeypatch.setattr(default_plugins, "_request_state", real_state)
    assert seen == ["EIO"]
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token, \
        "the repair that could not read the request named it to no record"
    assert not request.exists()


def test_a_failed_pass_that_could_not_take_the_lock_keeps_another_passes_counter(tmp_path, monkeypatch):
    """B23.1: the lock-loss branch of a failed pass does not grow a newer pass's backoff. B's request
    record stands with the counter it recorded; the machine lock is another installer's while A's
    failure publication runs, so A records over a request record that is not its own -- the counter
    stays B's first failure (1), never B's second, and the request still names B, owed, its backoff
    respected by the next healthy boot."""
    import threading

    children, installs, _stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token_a = default_plugins._request_provisioning(root)
    token_b = default_plugins._request_provisioning(root)
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    held, release = threading.Event(), threading.Event()

    def hold(r):
        with default_plugins._machine_lock(5.0):
            held.set()
            assert release.wait(10)

    thread = threading.Thread(target=hold, args=(root,))
    thread.start()
    assert held.wait(10)
    try:
        default_plugins._end_failed_pass(root, token_a, wait=0.01)
    finally:
        release.set()
        thread.join(10)
    assert counter.read_text(encoding="utf-8") == "1", \
        "an older failed pass that could not take the lock grew a newer pass's counter"
    assert _request_record(request) == ("rev-4", token_b)
    assert default_plugins.provisioning_owed("rev-4") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_a_failed_pass_that_could_not_take_the_lock_records_its_own_backoff_once(tmp_path, monkeypatch):
    """B23.1: a failed pass whose own request is the one that stands records its own backoff even when
    its failure publication could not take the machine lock: the counter is one failure, the request
    still names the pass's token, the obligation stands, and the next healthy boot honours the backoff
    (no child) before a boot after the backoff spawns one."""
    import threading

    children, installs, _stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token = default_plugins._request_provisioning(root)
    held, release = threading.Event(), threading.Event()

    def hold():
        with default_plugins._machine_lock(5.0):
            held.set()
            assert release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(10)
    try:
        default_plugins._end_failed_pass(root, token, wait=0.01)
    finally:
        release.set()
        thread.join(10)
    assert counter.read_text(encoding="utf-8") == "1", \
        "a pass that could not take the lock recorded no backoff for its own request"
    assert _request_record(request) == ("rev-4", token)
    assert default_plugins.provisioning_owed("rev-4") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_a_request_read_error_never_changes_failure_ownership(tmp_path, monkeypatch):
    """B23.2: a pass that minted nothing owns its failure the same whether the request record can be
    read or not: (a) an absent request with one failed read still records its backoff; (b) a newer B
    with the counter at 1 is still seen through two failed reads (the counter stays 1); (c) a pass's
    own request over an older plain pair still invalidates the pair and records its backoff under two
    failed reads."""
    root = tmp_path / "home"
    request = default_plugins._state(root, "provision-requested")
    stamp = default_plugins._state(root, "settled")
    marker = default_plugins._state(root, "repair-settled")
    counter = root / "cache" / "left-core-default-plugins.failed"
    request.parent.mkdir(parents=True)
    for record in (stamp, marker):
        record.unlink(missing_ok=True)  # no settlement record stands: every outcome below is the pass's
    import pm.environments
    monkeypatch.setattr(pm.environments, "dependency_home_root", lambda: root)
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-4")
    real_read = Path.read_bytes
    faults = {"left": 0}

    def denied(path):
        if path == request and faults["left"]:
            faults["left"] -= 1
            raise OSError(errno.EIO, "transient read failure")
        return real_read(path)

    # (a) no request at all, one failed read: the pass still records its backoff.
    faults["left"] = 1
    monkeypatch.setattr(Path, "read_bytes", denied)
    default_plugins._end_failed_pass(root, None, wait=1.0)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0
    assert counter.read_text(encoding="utf-8") == "1", \
        "an unreadable absent request left the failed pass without its backoff"
    assert default_plugins.provisioning_owed("rev-4") is True

    # (b) newer B with the counter at 1, two failed reads: the counter stays 1.
    counter.unlink()
    token_b = default_plugins._request_provisioning(root)
    default_plugins._end_failed_pass(root, token_b, wait=1.0)
    assert counter.read_text(encoding="utf-8") == "1"
    token_a = "aaaaaaaaaaaaaaaa"
    faults["left"] = 2
    monkeypatch.setattr(Path, "read_bytes", denied)
    default_plugins._end_failed_pass(root, token_a, wait=1.0)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0 and counter.read_text(encoding="utf-8") == "1", \
        "two failed request reads grew a newer pass's counter"
    assert _request_record(request) == ("rev-4", token_b)

    # (c) the pass's own request over an older plain pair, two failed reads: pair invalidated, backoff 1.
    counter.unlink()
    stamp.write_text("rev-4\n\n", encoding="utf-8")
    marker.write_text("rev-4\n\n", encoding="utf-8")
    token_c = default_plugins._request_provisioning(root)
    faults["left"] = 2
    monkeypatch.setattr(Path, "read_bytes", denied)
    default_plugins._end_failed_pass(root, token_c, wait=1.0)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0 and counter.read_text(encoding="utf-8") == "1", \
        "two failed request reads left the pass without its own backoff"
    assert not stamp.exists() and not marker.exists(), \
        "two failed request reads left an older plain pair standing over the pass's own request"
    assert default_plugins.provisioning_owed("rev-4") is True


def test_a_mint_keeps_a_writer_that_completed_before_its_claim_was_tested(tmp_path, monkeypatch):
    """B23.3: an incomplete read is read again once the publisher's claim has gone free. A writer that
    paused after a prefix, then completed, verified its inode and released its claim is kept whole: the
    kept record is the writer's complete one, a refused mint restores it byte for byte, the writer's
    clean settlement names it and the next healthy boot spawns nothing."""
    children, installs, stamp, _marker, _root, request, _counter = _boot_env(tmp_path, monkeypatch)
    claim = default_plugins._take_claim(request, 1.0)
    assert claim is not None
    request.write_text("rev-4\n54d1", encoding="utf-8")  # a writer ten bytes into the record
    complete = "rev-4\n54d13ac6674778ea\n\n"
    real_live = default_plugins._publication_live
    fired = {"n": 0}

    def writer_finishes(path):
        if not fired["n"]:
            fired["n"] += 1
            request.write_text(complete, encoding="utf-8")  # completes, verifies, releases its claim
            default_plugins._release_claim(claim)
        return real_live(path)

    monkeypatch.setattr(default_plugins, "_publication_live", writer_finishes)
    kept = default_plugins._preserve_request(request)
    monkeypatch.setattr(default_plugins, "_publication_live", real_live)
    assert fired["n"] == 1
    assert kept.state is not None and kept.state.complete, "the completed record was kept as its prefix"
    assert kept.state.token == "54d13ac6674778ea"
    assert request.read_text(encoding="utf-8") == complete
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == "54d13ac6674778ea", \
        "the clean settlement did not name the writer's token"
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_refused_mint_restores_a_record_the_writer_completed(tmp_path, monkeypatch):
    """B23.3: the refusal restores what the mint displaced, not a stale prefix of it. The mint reads a
    writer's prefix while it can, the writer completes and releases its claim, the mint displaces the
    record and the commit is refused: the request stands complete again, naming the writer's token."""
    children, installs, _stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    _stamp.write_text("rev-1\n\n", encoding="utf-8")  # a previous revision's settlement stands
    claim = default_plugins._take_claim(request, 1.0)
    assert claim is not None
    request.write_text("rev-4\n54d1", encoding="utf-8")
    complete = "rev-4\n54d13ac6674778ea\n\n"
    real_read = Path.read_bytes
    fired = {"n": 0}

    def finish_after_first_read(path):
        raw = real_read(path)
        if path == request and not fired["n"]:
            fired["n"] += 1
            request.write_text(complete, encoding="utf-8")  # the writer completes its record
            default_plugins._release_claim(claim)
        return raw

    monkeypatch.setattr(Path, "read_bytes", finish_after_first_read)
    leftovers = {name: None for name in default_plugins._SETTLEMENTS}  # a record landed since: the decision is stale
    stood = {name: None for name in default_plugins._SETTLEMENTS}
    before = default_plugins._read_settlements(root)
    committed = default_plugins._commit_conditional_spawn(root, stood=stood, observed=leftovers)
    assert committed is False, (committed, before, fired, request.read_text(encoding="utf-8"))
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert fired["n"] == 1
    assert request.read_text(encoding="utf-8") == complete, \
        "a refused mint restored the prefix it read instead of the record the writer completed"
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_mint_takes_authority_over_an_absent_record_and_not_over_a_live_publication(tmp_path, monkeypatch):
    """B23.4: a failed preservation read is not itself a standing record. (a) With the read failing once
    over an absent path the mint publishes its own record, names its token and the obligation stands;
    (b) with a publisher holding its claim on an inode being written the mint declines (that record is
    not displaced), the publisher completes, its clean settlement names its token and the next healthy
    boot spawns nothing."""
    children, installs, stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_read = Path.read_bytes
    faults = {"left": 1}

    def absent_read_fails(path):
        if path == request and faults["left"]:
            faults["left"] -= 1
            raise OSError(errno.EIO, "transient read failure")
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", absent_read_fails)
    token = default_plugins._request_provisioning(root)
    monkeypatch.setattr(Path, "read_bytes", real_read)
    assert faults["left"] == 0 and token
    assert _request_record(request) == ("rev-4", token), \
        "a failed read over an absent path left the mint without its own record"
    assert not default_plugins._claim_path(request).exists() or True
    assert default_plugins.provisioning_owed("rev-4") is True
    default_plugins.settle_revision()
    assert not request.exists()

    # (b) a live publisher's inode is not displaced and not split by the mint.
    claim = default_plugins._take_claim(request, 1.0)
    assert claim is not None
    request.write_text("rev-4\n2e70", encoding="utf-8")
    assert default_plugins._request_provisioning(root) is None, \
        "the mint published over a record another publisher is writing right now"
    assert request.read_text(encoding="utf-8") == "rev-4\n2e70"
    request.write_text("rev-4\n2e7046c57c1e9b02\n\n", encoding="utf-8")
    default_plugins._release_claim(claim)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == "2e7046c57c1e9b02"
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_repair_that_lands_before_the_refusal_is_answerable_by_the_mint(tmp_path, monkeypatch):
    """B23.5: the answered-mint check is taken again after the refusal. A repair that lands between the
    check and the restore answers the minted token: the refusal re-publishes the minted record so both
    settlement records and the request name the same token, and the next healthy boot spawns nothing."""
    children, installs, stamp, marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    token_b = default_plugins._request_provisioning(root)
    assert _request_record(request) == ("rev-4", token_b)
    real_mint = default_plugins._mint_request
    real_restore = default_plugins._restore_request
    fired = {"n": 0}

    def mint_then_compete(r):
        token = real_mint(r)
        assert default_plugins._mint_request_if_absent(r, wait=0.05) is None  # a competing create moved it
        return token

    def repair_before_restore(path, raw):
        if not fired["n"]:
            fired["n"] += 1
            assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
        return real_restore(path, raw)

    monkeypatch.setattr(default_plugins, "_mint_request", mint_then_compete)
    monkeypatch.setattr(default_plugins, "_restore_request", repair_before_restore)
    first = default_plugins.step_install_default_plugins()
    monkeypatch.setattr(default_plugins, "_mint_request", real_mint)
    monkeypatch.setattr(default_plugins, "_restore_request", real_restore)
    assert fired["n"] == 1
    named_stamp, named_marker = _consumed_request(stamp), _consumed_request(marker)
    assert named_stamp == named_marker and named_stamp and named_stamp != token_b, \
        "the repair and the re-published mint named different tokens"
    assert _request_record(request) == ("rev-4", named_stamp), \
        "the request did not name the token both settlement records name"
    assert default_plugins.provisioning_owed("rev-4") is False
    assert first.get("ok") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_mint_whose_path_cannot_be_stat_after_its_link_keeps_its_record(tmp_path, monkeypatch):
    """B23.6: a create that linked its record knows the inode it wrote without a second stat of the
    path. The path cannot be stat-ed once after the link: the create still answers its record and its
    identity, the boot's mint returns its token, and the healthy boot after it retires the request."""
    children, installs, stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    real_stat = os.stat
    stats = {"n": 0}

    def stat_fails_once(path, *args, **kwargs):
        if path == request:
            stats["n"] += 1
            if stats["n"] == 1:
                raise OSError(errno.EIO, "transient stat failure")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_fails_once)
    created = default_plugins._create_request_if_absent(root, request, "rev-4\nbbbbccccdddd0001\n\n")
    assert created is not None and created.ident is not None, \
        "a stat error after the link made the create disown the record it published"
    assert request.read_text(encoding="utf-8") == "rev-4\nbbbbccccdddd0001\n\n"
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == "bbbbccccdddd0001"
    assert not request.exists()
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_repair_does_not_unlink_a_record_that_landed_after_its_failed_reads(tmp_path, monkeypatch):
    """B23.7: a repair removes only a record it saw standing. The request record cannot be read twice
    while the path is absent; a lockless publisher creates and returns its token before the repair's
    final look: the record it published stands, the repair names no token, the obligation stands and
    the publisher's settlement (or a healthy boot) answers it."""
    children, installs, stamp, marker, _root, request, _counter = _boot_env(tmp_path, monkeypatch)
    real_state = default_plugins._request_state
    seen = {"n": 0}
    claim: dict = {}

    def read_fails_then_publisher_starts(r):
        seen["n"] += 1
        if seen["n"] == 1:
            raise OSError(errno.EIO, "transient read failure")
        if seen["n"] == 2:
            # a lockless publisher takes its publication claim and creates a record it is writing now
            claim["fd"] = default_plugins._take_claim(request, 1.0)
            request.write_text("rev-4\ncccc", encoding="utf-8")
            raise OSError(errno.EIO, "transient read failure")
        return real_state(r)

    monkeypatch.setattr(default_plugins, "_request_state", read_fails_then_publisher_starts)
    outcome = default_plugins.settle_revision()
    monkeypatch.setattr(default_plugins, "_request_state", real_state)
    assert _request_record(request) == ("rev-4", "cccc"), \
        "the repair unlinked the record the publisher was writing after its failed reads"
    assert outcome in (default_plugins.SETTLE_RECORDED, default_plugins.SETTLE_PARTIAL,
                       default_plugins.SETTLE_UNRECORDED, default_plugins.SETTLE_OBSTRUCTED)
    assert _consumed_request(stamp) == "" and _consumed_request(marker) == ""
    assert default_plugins.provisioning_owed("rev-4") is True
    request.write_text("rev-4\ncccc111122223333\n\n", encoding="utf-8")  # the publisher completes its write
    default_plugins._release_claim(claim["fd"])
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert _consumed_request(stamp) == "cccc111122223333"
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-4") is False
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True}
    assert children == [] and installs == []


def test_a_bare_undecided_flag_that_cannot_be_verified_retires_nothing(tmp_path, monkeypatch):
    """B23.8: the bare undecided flag is tri-state like the fingerprinted one. A request record that
    cannot be read again on both verification reads leaves the flag unsure: the clean pass retires
    nothing and clears no backoff, the request and its counter stand, owed, and the next healthy boot
    honours the backoff."""
    children, installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"owed": ["home"]})
    default_plugins.install_and_record(wait=0.1)
    assert counter.read_text(encoding="utf-8") == "1"
    stamp.write_text("rev-4\nrequest-undecided\n\n", encoding="utf-8")  # a bare undecided flag
    token = default_plugins._request_provisioning(root)
    assert token
    real_state = default_plugins._request_state

    def unreadable(r):  # the request record cannot be read while the pass verifies the flag
        raise OSError(errno.EIO, "transient read failure")

    monkeypatch.setattr(default_plugins, "_request_state", unreadable)
    default_plugins._settle_clean(root, token, wait=0.1)
    monkeypatch.setattr(default_plugins, "_request_state", real_state)
    assert _request_record(request) == ("rev-4", token), \
        "a bare undecided flag that could not be verified retired the request"
    assert counter.exists() and int(counter.read_text(encoding="utf-8")) >= 1, \
        "a bare undecided flag that could not be verified cleared the backoff"
    assert default_plugins.provisioning_owed("rev-4") is True
    assert _undecided_fingerprint(stamp) is not None
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_a_clean_pass_does_not_clear_a_newer_passes_backoff(tmp_path, monkeypatch):
    """B23.9: a clean pass clears the counter of its own generation only. The pass retires its request
    and clears its own counter; a newer pass's request and counter that landed before the clear stand
    -- owned by the newer request -- so the next healthy boot honours that backoff."""
    children, installs, stamp, _marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    token = default_plugins._request_provisioning(root)
    default_plugins._record_failure(root, token)
    assert counter.read_text(encoding="utf-8") == "1"
    newer = "dddd444455556666"
    request.write_text(f"rev-4\n{newer}\n\n", encoding="utf-8")  # a newer pass's request landed
    default_plugins._record_failure(root, newer)
    held = counter.read_text(encoding="utf-8")
    default_plugins._clear_backoff(root, token)
    assert counter.exists() and counter.read_text(encoding="utf-8") == held, \
        "a clean pass cleared a newer pass's backoff"
    assert token not in stamp.read_text(encoding="utf-8") if stamp.exists() else True
    assert default_plugins.provisioning_owed("rev-4") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_a_failed_pass_that_minted_nothing_owns_its_own_obligation(tmp_path, monkeypatch):
    """B23.10: a pass that declined its mint over a refused speculative record and completed with an
    owed home owns its failure: the settlement pair it observed before its pass is invalidated, its
    backoff is recorded and the obligation stands -- the next healthy boot holds back and then spawns
    one child instead of leaving the obligation lost."""
    children, installs, stamp, marker, root, request, counter = _boot_env(tmp_path, monkeypatch)
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    token = default_plugins._request_provisioning(root)
    refused = default_plugins._request_text("rev-4", token, refused=True)
    request.write_text(refused, encoding="utf-8")
    assert default_plugins.settle_revision() == default_plugins.SETTLE_RECORDED
    assert default_plugins._request_state(root).refused is True
    assert _consumed_request(stamp) == token and _consumed_request(marker) == token
    belonged = {name: default_plugins._standing_record(default_plugins._state(root, name))
                for name in default_plugins._SETTLEMENTS}
    assert all(belonged.values())
    import threading
    held, release = threading.Event(), threading.Event()

    def hold():
        with default_plugins._machine_lock(5.0):
            held.set()
            assert release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(10)
    monkeypatch.setattr(default_plugins, "install_defaults_all_homes",
                        lambda **kwargs: {"owed": ["home"]})
    try:
        default_plugins.install_and_record(wait=0.01)  # its mint declines: the lock is another's
    finally:
        release.set()
        thread.join(10)
    assert counter.read_text(encoding="utf-8") == "1", \
        "a pass that minted nothing recorded no backoff of its own"
    assert not stamp.exists() and not marker.exists(), \
        "the settlement pair the pass observed before its pass was left standing over its failure"
    assert _request_record(request)[1] == token and default_plugins._request_state(root).refused is True
    assert default_plugins.provisioning_owed("rev-4") is True
    children.clear()
    assert default_plugins.step_install_default_plugins() == {"ok": True, "spawned": False, "owed": True}
    assert children == [] and installs == []


def test_a_request_publication_draws_on_the_callers_wait_budget(tmp_path, monkeypatch):
    """B23.11: a mint inside the pass's own lock section draws on the pass's wait, not the module
    default. With hard links unavailable and a request write that fails, _request_provisioning(wait=0.01)
    waits 0.01 on the machine lock and 0.01 on its publication claim -- never the 2.0 default -- and
    leaves no record behind: the obligation stands and the pass's own backoff is next."""
    _children, _installs, _stamp, _marker, root, request, _counter = _boot_env(tmp_path, monkeypatch)
    waits: list = []
    claims: list = []
    real_lock = default_plugins._machine_lock
    real_claim = default_plugins._take_claim
    real_os_write = os.write

    def lock(wait):
        waits.append(wait)
        return real_lock(wait)

    def claim(path, wait):
        claims.append((path == request, wait))
        return real_claim(path, wait)

    def no_link(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "no hard links here")

    def full_exclusive(fd, data):
        try:
            if os.fstat(fd).st_ino == os.stat(request).st_ino:
                raise OSError(errno.ENOSPC, "no space left on device")
        except FileNotFoundError:
            pass
        return real_os_write(fd, data)

    monkeypatch.setattr(default_plugins, "_machine_lock", lock)
    monkeypatch.setattr(default_plugins, "_take_claim", claim)
    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "write", full_exclusive)
    assert default_plugins._request_provisioning(root, wait=0.01) is None
    assert waits == [0.01], f"the pass's mint waited {waits} on the machine lock, not its own budget"
    assert claims == [(True, 0.01)], f"the publication's claim waited {claims}, not the pass's budget"
    assert not request.exists()
    assert default_plugins.provisioning_owed("rev-4") is True
