"""Item-8 profile overlay: loader drill matrix (design §1.4 / §1.7).

Proves, on a synthetic installation root, that the overlay loader:
- changes NOTHING when the profile's ``skills.overlay`` flag is off,
- joins the main tree as a TIER_OVERLAY root only for a named profile
  with ``skills.overlay: true``,
- lets a profile delta shadow its main copy (exact-name, first hit),
- falls through to main for skills the profile lacks,
- does NOT expose main ``.archive`` skills,
- leaves the default profile unaffected,
- resolves byte-identical main/profile copies without ambiguity.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import agent.skill_utils as su
import hermes_constants

SKILL_TMPL = """---
name: {name}
description: {desc}
---

Body of {name}.
"""


def _write_skill(root: Path, rel: str, name: str, desc: str) -> Path:
    d = root / rel
    d.mkdir(parents=True)
    p = d / "SKILL.md"
    p.write_text(SKILL_TMPL.format(name=name, desc=desc), encoding="utf-8")
    return p


@pytest.fixture()
def install(tmp_path, monkeypatch):
    """Synthetic installation: main tree + a named profile with a config.

    Scoped purely through the HERMES_HOME env (root/profiles layout) — the module
    attributes stay REAL. Swapping hermes_constants.get_hermes_home as an attribute
    leaks: a late ``from hermes_constants import get_hermes_home`` (e.g. tools.skill_usage
    imported first inside a drill) binds the swapped lambda for the whole pytest process
    and every later profile-scoped read hits this fixture's path."""
    root = tmp_path / "hermes-root"
    root.mkdir()
    main = root / "skills"
    main.mkdir()
    prof = root / "profiles" / "testprof"
    (prof / "skills").mkdir(parents=True)
    (prof / "config.yaml").write_text(
        "model: test\nskills:\n  overlay: true\n", encoding="utf-8")

    # main tree: one archived skill, three active
    _write_skill(main, "main-only", "main-only", "main tree only")
    _write_skill(main, "delta", "delta", "MAIN delta")
    _write_skill(main, "shared", "shared", "shared identical")
    _write_skill(main, ".archive/arc", "arc", "archived main skill")
    # profile tree: one delta (differs), one profile-only
    _write_skill(prof / "skills", "delta", "delta", "PROFILE delta")
    _write_skill(prof / "skills", "prof-only", "prof-only", "profile only")

    monkeypatch.setenv("HERMES_HOME", str(prof))
    hermes_constants.reset_hermes_home_key_cache()
    hermes_constants._default_hermes_root_memo = None
    su._raw_config_cache_clear()
    yield root, main, prof


def _scan_roots():
    """Mirror skills_tool's scan over the resolved roots, resolved by tier."""
    entries = []
    for tier, d in su.get_skill_search_roots(include_project=False):
        for smd in sorted(d.rglob("SKILL.md")):
            if su.is_excluded_skill_path(smd, root=d):
                continue
            fm, _body = su.parse_frontmatter(smd.read_text(encoding="utf-8"))
            entries.append({"name": fm.get("name", smd.parent.name),
                            "tier": tier, "root": d, "path": smd})
    resolved = {}
    for s in su.resolve_skill_catalog(entries):
        if s.get("status") == "unique":
            resolved.setdefault(s["name"], s)
    return resolved


def test_flag_off_roots_unchanged(install, monkeypatch):
    _root, _main, prof = install
    (prof / "config.yaml").write_text("model: test\nskills:\n  other: 1\n", encoding="utf-8")
    su._raw_config_cache_clear()
    assert su.get_overlay_skills_dir() is None
    roots = su.get_skill_search_roots(include_project=False)
    assert all(t != su.TIER_OVERLAY for t, _ in roots)


def test_flag_on_appends_overlay_root(install):
    _root, main, _prof = install
    assert su.get_overlay_skills_dir() == main
    roots = su.get_skill_search_roots(include_project=False)
    tiers = [t for t, _ in roots]
    assert tiers.index(su.TIER_LOCAL) < tiers.index(su.TIER_OVERLAY)
    assert su.TIER_OVERLAY < su.TIER_CREATE_DIR < su.TIER_EXTERNAL  # mid-tree position by tier value
    assert (su.TIER_OVERLAY, main) in roots


def test_delta_shadows_main(install):
    _root, _main, prof = install
    resolved = _scan_roots()
    delta = resolved["delta"]
    assert prof / "skills" / "delta" in delta["path"].parents
    assert delta["tier"] == su.TIER_LOCAL
    assert "PROFILE delta" in delta["path"].read_text(encoding="utf-8")


def test_fallthrough_resolves_main_only(install):
    _root, main, _prof = install
    resolved = _scan_roots()
    assert resolved["main-only"]["root"] == main
    assert resolved["main-only"]["tier"] == su.TIER_OVERLAY


def test_profile_only_resolves(install):
    _root, _main, prof = install
    resolved = _scan_roots()
    assert resolved["prof-only"]["root"] == prof / "skills"


def test_archive_not_exposed(install):
    _root, _main, _prof = install
    assert "arc" not in _scan_roots()


def test_default_profile_ignores_overlay(install, monkeypatch):
    root, _main, _prof = install
    monkeypatch.setenv("HERMES_HOME", str(root))
    hermes_constants._default_hermes_root_memo = None
    su._raw_config_cache_clear()
    assert su.get_overlay_skills_dir() is None


def test_identical_copy_resolves_without_ambiguity(install):
    _root, main, prof = install
    src = main / "shared" / "SKILL.md"
    dst = prof / "skills" / "shared"
    dst.mkdir()
    (dst / "SKILL.md").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    resolved = _scan_roots()
    shared = resolved["shared"]
    assert shared["tier"] == su.TIER_LOCAL
    assert dst in shared["path"].parents


# ── Overlay write-path law (Claude REVISE folds): main is externally owned ──

def test_overlay_root_is_external_skill_path(install, monkeypatch):
    """Overlay-on: main-tree skills are externally owned (autonomous curation
    read-only); with overlay OFF the same path is NOT external (pre-change
    behavior for a profile-local tree must not regress)."""
    _root, main, prof = install
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    target = main / "main-only" / "SKILL.md"
    assert su.is_external_skill_path(target) is True
    (prof / "config.yaml").write_text("model: t\n", encoding="utf-8")
    su._raw_config_cache_clear()
    assert su.is_external_skill_path(target) is False


def test_background_curator_delete_refuses_main_tree_skill(install, monkeypatch):
    """The autonomous-curation guard treats an overlay main-tree skill as
    externally owned: refusal, not a delete in the shared tree."""
    _root, main, prof = install
    import tools.skill_manager_guards as guards
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr(guards, "_is_background_review", lambda: True)
    monkeypatch.setattr(guards, "_is_pinned", lambda name, label: False)
    ref = guards._background_review_delete_guard("main-only", main / "main-only")
    assert ref is not None and "externally owned" in (ref.get("error") or "")


def test_locate_for_write_refuses_overlay_target(install, monkeypatch):
    """Explicit-delta law: user-directed mutations of an overlay-resolved main
    skill refuse with copy-into-profile guidance; profile-owned skills mutate."""
    import tools.skill_manager_tool as smt
    _root, _main, prof = install
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: prof / "skills")
    skill_dir, err = smt._locate_for_write("main-only", "patch")
    assert skill_dir is None and err is not None
    msg = err.get("error") or ""
    assert "MAIN skills tree" in msg and "explicit delta" in msg
    # profile-owned copy still writable
    skill_dir, err = smt._locate_for_write("prof-only", "patch")
    assert err is None and skill_dir == prof / "skills" / "prof-only"


def test_symlinked_profile_dir_counts_as_overlay(install, monkeypatch):
    """A profile skills dir symlinked into the main tree (the pre-overlay
    sharing workaround) resolves UNDER the overlay: writes through it refuse —
    the overlay's whole job is to stop silent main-tree edits (Claude b2).
    Discriminates the resolved-path check from a lexical one: the LOOKUP hits
    the lexically-local symlink, but the write target resolves into main."""
    import shutil
    import tools.skill_manager_tool as smt
    _root, main, prof = install
    _write_skill(main, "linked-skill", "linked-skill", "linked into a profile")
    target = prof / "skills" / "linked-skill"
    target.symlink_to(main / "linked-skill", target_is_directory=True)
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: prof / "skills")
    md_before = (main / "linked-skill" / "SKILL.md").read_bytes()
    skill_dir, err = smt._locate_for_write("linked-skill", "patch")
    assert skill_dir is None and err is not None          # resolved: under overlay
    assert "explicit delta" in (err.get("error") or "")
    assert (main / "linked-skill" / "SKILL.md").read_bytes() == md_before
    # contrast: a REAL profile-local copy of the same name is writable
    real = prof / "skills" / "real-skill"
    real.mkdir()
    (real / "SKILL.md").write_text(
        "---\nname: real-skill\ndescription: real local copy\n---\n\nBody.\n",
        encoding="utf-8")
    skill_dir, err = smt._locate_for_write("real-skill", "patch")
    assert err is None and skill_dir == real


def test_delta_roundtrip_refuse_create_patch(install, monkeypatch):
    """The refusal's advice must WORK end-to-end (Claude REVISE-2 fold):
    refuse patch on main-only -> create succeeds as a profile delta (written to
    the LOCAL skills dir even with skills.create_dir configured, because
    TIER_CREATE_DIR > TIER_OVERLAY would shadow it) -> patch the delta ->
    catalog resolves the profile copy at TIER_LOCAL -> main bytes unchanged."""
    import tools.skill_manager_tool as smt
    _root, main, prof = install
    (prof / "config.yaml").write_text(
        "model: test\nskills:\n  overlay: true\n  create_dir: " + str(main / "fleet-dir") + "\n",
        encoding="utf-8")
    su._raw_config_cache_clear()
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: prof / "skills")

    # 1. patch on the overlay-resolved main copy refuses
    skill_dir, err = smt._locate_for_write("main-only", "patch")
    assert skill_dir is None and err is not None

    # 2. create succeeds as an overlay DELTA (name collision exempt)
    main_before = (main / "main-only" / "SKILL.md").read_text(encoding="utf-8")
    res = smt._create_skill("main-only", main_before.replace(
        "Body of main-only.", "Body of main-only.\n\nProfile delta."))
    assert res.get("success") is True, res
    delta_md = prof / "skills" / "main-only" / "SKILL.md"
    assert delta_md.exists()                       # LOCAL dir, not create_dir/fleet
    assert not (main / "fleet-dir").exists()

    # 3. patch now targets the profile delta
    skill_dir, err = smt._locate_for_write("main-only", "patch")
    assert err is None and skill_dir == prof / "skills" / "main-only"

    # 4. catalog resolves the delta at TIER_LOCAL; main bytes unchanged
    resolved = _scan_roots()
    assert resolved["main-only"]["tier"] == su.TIER_LOCAL
    assert "Profile delta" in resolved["main-only"]["path"].read_text(encoding="utf-8")
    assert (main / "main-only" / "SKILL.md").read_text(encoding="utf-8") == main_before

    # 5. creating again collides normally (the delta itself is local)
    res2 = smt._create_skill("main-only", main_before)
    assert res2.get("success") is not True and "already exists" in (res2.get("error") or "")


# ── Cycle-3 advisory folds (free ladder run 19) ──────────────────────────────

def test_overlay_opt_in_accepts_string_true(install, monkeypatch):
    """A config-write that lands the string "true" must still enable the overlay
    (truthy-coerced, not strict-identity); a falsy string stays off."""
    _root, main, prof = install
    (prof / "config.yaml").write_text('model: test\nskills:\n  overlay: "true"\n', encoding="utf-8")
    su._raw_config_cache_clear()
    assert su.get_overlay_skills_dir() == main
    (prof / "config.yaml").write_text('model: test\nskills:\n  overlay: "false"\n', encoding="utf-8")
    su._raw_config_cache_clear()
    assert su.get_overlay_skills_dir() is None


def test_search_roots_dedupe_resolved_duplicates(install, monkeypatch):
    """Resolved-path dedup in get_skill_search_roots: when the caller's live root
    IS the main tree under a different spelling (symlinked skills dir pointed at
    the main tree), the overlay twin collapses into the TIER_LOCAL entry — no
    double scan, no manufactured same-name collision."""
    _root, main, prof = install
    link = prof / "main-link"
    link.symlink_to(main, target_is_directory=True)   # live root = main, re-spelled
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: link)
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: link)
    roots = su.get_skill_search_roots(local=link, include_project=False)
    by_tier = {}
    for t, d in roots:
        by_tier.setdefault(t, []).append(d)
    assert su.TIER_OVERLAY not in by_tier          # duplicate tree collapsed
    assert su.TIER_LOCAL in by_tier
    # and get_overlay_skills_dir(local=...) itself refuses the duplicate
    assert su.get_overlay_skills_dir(local=link) is None


def test_dedup_is_flag_independent(install, monkeypatch):
    """The dedup is a FLAG-INDEPENDENT improvement (documented in the overlay
    docstring): with skills.overlay OFF, a create_dir spelled differently but
    resolving onto the local tree yields ONE entry, not two phantom tiers."""
    _root, _main, prof = install
    (prof / "config.yaml").write_text("model: test\nskills:\n  other: 1\n", encoding="utf-8")
    su._raw_config_cache_clear()
    link = prof / "self-link"
    link.symlink_to(prof, target_is_directory=True)
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: prof / "skills")
    roots = su.get_skill_search_roots(local=link / "skills", include_project=False)
    local_entries = [d for t, d in roots if t == su.TIER_LOCAL]
    assert len(local_entries) == 1 and local_entries[0] == link / "skills"
    assert all(d != prof / "skills" or t != su.TIER_CREATE_DIR for t, d in roots)


# ── Batch rollback overlay law (Claude v3 folds): shared tree never mutated ──

def _batch_env(install, monkeypatch):
    import tools.skill_manager_batch as smb
    _root, _main, prof = install
    monkeypatch.setattr("tools.skills_tool._skills_dir", lambda: prof / "skills")
    monkeypatch.setattr("tools.skill_manager_tool._skills_dir", lambda: prof / "skills")
    return smb


def test_batch_rollback_destroyed_main_repro(install, monkeypatch):
    """THE Claude v3 case-1 regression: batch [create delta, failed patch] must
    roll back to NO local delta and leave the main tree byte- and inode-stable.
    (Pre-fix this renamed the main dir, deleted it, and moved the delta in.)"""
    smb = _batch_env(install, monkeypatch)
    _root, main, prof = install
    main_md = main / "main-only" / "SKILL.md"
    main_bytes = main_md.read_bytes()
    main_inode = (main / "main-only").stat().st_ino
    ops = [
        {"action": "create", "name": "main-only",
         "content": "---\nname: main-only\ndescription: main tree only\n---\n\n"
                    "Body of main-only.\n\nPROFILE DELTA.\n"},
        {"action": "patch", "name": "main-only",
         "old_string": "NO SUCH TEXT", "new_string": "x"},
    ]
    res = smb._skill_manage_batch(ops)
    assert '"success": false' in res or '"success":false' in res   # batch fails...
    assert main_md.read_bytes() == main_bytes                      # main bytes INTACT
    assert (main / "main-only").stat().st_ino == main_inode        # ...inode INTACT
    assert b"PROFILE DELTA" not in main_md.read_bytes()
    assert not (prof / "skills" / "main-only").exists()            # delta cleaned
    assert not (main / "main-only.rollback-broken").exists()       # no aside debris


def test_batch_refused_op_leaves_main_untouched(install, monkeypatch):
    """Claude v3 case-2: a batch whose single overlay op is REFUSED must not
    rewrite the main directory at all (rename-aside mutated the inode pre-fix)."""
    smb = _batch_env(install, monkeypatch)
    _root, main, _prof = install
    main / "main-only" / "SKILL.md"
    main_inode = (main / "main-only").stat().st_ino
    res = smb._skill_manage_batch([
        {"action": "patch", "name": "main-only",
         "old_string": "NO SUCH TEXT", "new_string": "x"}])
    assert '"success": false' in res or '"success":false' in res
    assert (main / "main-only").stat().st_ino == main_inode
    assert "explicit delta" in res


def test_background_fork_delta_create_refused(install, monkeypatch):
    """Fork-origin delta create would shadow the main skill without a deliberate
    read: refused (Claude v3 medium fix); user-directed create still works."""
    import tools.skill_manager_guards as guards
    import tools.skill_manager_tool as smt
    _batch_env(install, monkeypatch)
    _root, main, prof = install
    main_md = main / "main-only" / "SKILL.md"
    # smt binds _is_background_review at import — patch the smt-side name too
    monkeypatch.setattr(guards, "_is_background_review", lambda: True)
    monkeypatch.setattr("tools.skill_manager_tool._is_background_review", lambda: True)
    res = smt._create_skill("main-only", main_md.read_text(encoding="utf-8"))
    assert res.get("success") is not True
    assert "autonomous review fork" in (res.get("error") or "")
    assert not (prof / "skills" / "main-only").exists()


def test_overlay_missing_main_tree_logs_and_stays_off(install, monkeypatch, caplog):
    """Missing-main no-op is no longer silent (run-25 cycle-3 finding 2):
    a profile opting in with an absent main tree logs one warning and the
    overlay stays disabled."""
    import logging
    _root, main, _prof = install
    import shutil
    shutil.rmtree(main)
    su._raw_config_cache_clear()
    with caplog.at_level(logging.WARNING, logger="agent.skill_utils"):
        assert su.get_overlay_skills_dir() is None
    assert any("main skills tree is missing" in r.message for r in caplog.records)


def test_dedup_survives_symlink_loop(install, monkeypatch):
    """A symlink LOOP must not raise into get_skill_search_roots callers
    (run-25 cycle-3 finding 1): the dedup falls back to the unresolved
    spelling; the looped dir is not a usable root anyway."""
    _root, _main, prof = install
    loop = prof / "loop-link"
    loop.symlink_to(prof, target_is_directory=True)
    # make a genuine self-loop: dir containing a symlink back to itself
    loopy = prof / "loopy"
    loopy.mkdir(exist_ok=True)
    inner = loopy / "inner"
    inner.symlink_to(loopy, target_is_directory=True)
    try:
        roots = su.get_skill_search_roots(local=None, include_project=False)  # must not raise
        assert roots, "search roots must never be empty"
        # a looped dir must not appear as (or inside) any returned root's spelling
        for t, d in roots:
            assert loop not in d.parents and loopy not in d.parents
    finally:
        inner.unlink()
        loopy.rmdir()

# ── Claude v4 nits (all non-gating; 1 & 2 folded with drills) ────────────────

def test_fork_alias_create_with_shadowing_frontmatter_refused(install, monkeypatch):
    """v4 nit 1: a fork create under a DIFFERENT directory name whose frontmatter
    name resolves onto an overlay main skill is refused — display names resolve,
    lowest tier wins, so the copy would silently shadow the main skill."""
    import tools.skill_manager_guards as guards
    import tools.skill_manager_tool as smt
    _batch_env(install, monkeypatch)
    _root, _main, prof = install
    monkeypatch.setattr("tools.skill_manager_tool._is_background_review", lambda: True)
    content = "---\nname: main-only\ndescription: fork alias copy\n---\n\nInferred body.\n"
    res = smt._create_skill("main-only-notes", content)
    assert res.get("success") is not True
    assert "frontmatter name 'main-only'" in (res.get("error") or "")
    assert not (prof / "skills" / "main-only-notes").exists()
    # foreground (user-directed) alias create still allowed
    monkeypatch.setattr("tools.skill_manager_tool._is_background_review", lambda: False)
    res2 = smt._create_skill("main-only-notes", content)
    assert res2.get("success") is True, res2


def test_fork_alias_yaml_spellings_all_refused(install, monkeypatch):
    """GPT-final finding 1: quoted names, spacing before the colon, AND a
    description containing '---' all parse to the REAL declared name — the
    fork shield uses the project frontmatter parser, not ad-hoc splitting,
    so every spelling refuses."""
    import tools.skill_manager_tool as smt
    _batch_env(install, monkeypatch)
    _root, _main, prof = install
    monkeypatch.setattr("tools.skill_manager_tool._is_background_review", lambda: True)
    for content in (
            "---\nname: \"main-only\"\ndescription: q\n---\n\nBody.\n",          # quoted
            "---\nname : main-only\ndescription: s\n---\n\nBody.\n",             # space before colon
            "---\ndescription: \"---\"\nname: main-only\n---\n\nBody.\n"):        # '---' inside YAML
        res = smt._create_skill("alias-variant", content)
        assert res.get("success") is not True, (content, res)
        assert "frontmatter name 'main-only'" in (res.get("error") or "")
        assert not (prof / "skills" / "alias-variant").exists()


def test_rollback_keeps_non_local_target_and_reports(install, monkeypatch):
    """v4 nit 2+4 / GPT-final finding 2: the marker-branch rmtree is gated
    POSITIVELY (resolves inside the profile skills dir, not a symlink);
    anything else is KEPT and REPORTED in the rollback note, never silently
    'rolled back' — and a SUCCESSFUL delta removal is NOT reported as kept."""
    import tools.skill_manager_batch as smb
    _batch_env(install, monkeypatch)
    _root, main, prof = install
    # post resolves OUTSIDE local (simulated mid-batch overlay flip): keep + report
    marker = smb.OVERLAY_SHADOWED
    smb._restore_snapshot(marker, None, main / "main-only")
    assert (main / "main-only" / "SKILL.md").exists()   # untouched
    # symlink target: kept
    link = prof / "skills" / "linked-delta"
    link.symlink_to(main / "main-only", target_is_directory=True)
    smb._restore_snapshot(marker, None, link)
    assert link.is_symlink()
    # normal local delta: removed (positive-gate happy path)
    delta = prof / "skills" / "plain-delta"
    delta.mkdir(); (delta / "SKILL.md").write_text("x", encoding="utf-8")
    smb._restore_snapshot(marker, None, delta)
    assert not delta.exists()
    # _rollback: a delta that WAS removed must NOT be reported kept; a
    # surviving local delta IS reported (surviving, not just overlay-hit).
    note, failed = smb._rollback(
        {"removed-name": (smb.OVERLAY_SHADOWED, None, False, None)},
        [{"name": "removed-name", "action": "create", "file_path": None}],
        [main / "main-only"],
        {"removed-name": (main / "main-only", (None, None), (main / "main-only").resolve())},
        lambda nm: {"path": main / "main-only"} if nm == "removed-name" else None)
    assert "removed-name" not in note          # no false kept-note
    assert failed is False
    # survivor: a local delta that survives because its dir does not exist YET
    # at restore time (post=None) — restore no-ops, then find_skill reports it:
    # reported as kept, rollback still successful.
    survivor = prof / "skills" / "survivor"
    survivor.mkdir(); (survivor / "SKILL.md").write_text("s", encoding="utf-8")
    calls = {"n": 0}
    def finder(nm):
        calls["n"] += 1
        return {"path": survivor} if calls["n"] >= 2 else None  # pre=None, post=None initially
    note2, failed2 = smb._rollback(
        {"survivor-name": (smb.OVERLAY_SHADOWED, None, False, None)},
        [{"name": "survivor-name", "action": "create", "file_path": None}],
        [survivor],
        {"survivor-name": (survivor, (None, None), survivor.resolve())},
        finder)
    assert "kept at" in note2 and failed2 is False
