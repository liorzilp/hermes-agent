"""``repo_root`` must not spawn ``git`` for cwds with no ``.git`` marker in their ancestry.

The gateway warms a probe for every distinct session cwd; thousands of non-repo cwds
(the ADP backfill leaves one outdir per row) re-spawned ``git rev-parse`` on every warm
pass and on every negative-cache expiry. A stat walk decides "not a repo" for free.
"""

from __future__ import annotations

import os

import pytest

from tui_gateway import git_probe


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    monkeypatch.delenv("GIT_DIR", raising=False)  # ambient overrides disable the marker shortcut
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    git_probe.invalidate()
    yield
    git_probe.invalidate()


def _counting_run_git(monkeypatch, result):
    calls = []

    def _fake(cwd, *args):
        calls.append((cwd, args))
        return result

    monkeypatch.setattr(git_probe, "run_git", _fake)
    return calls


def test_no_marker_anywhere_returns_empty_without_spawning_git(monkeypatch, tmp_path):
    cwd = tmp_path / "r001" / "deep" / "outdir"
    cwd.mkdir(parents=True)
    calls = _counting_run_git(monkeypatch, "should-not-be-used")

    assert git_probe.repo_root(str(cwd)) == ""
    assert calls == []


def test_missing_dir_no_marker_returns_empty_without_spawning_git(monkeypatch, tmp_path):
    calls = _counting_run_git(monkeypatch, "/somewhere")
    assert git_probe.repo_root(str(tmp_path / "gone")) == ""
    assert calls == []


def test_marker_directory_in_parent_spawns_git_once(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    cwd = repo / "sub" / "dir"
    cwd.mkdir(parents=True)
    calls = _counting_run_git(monkeypatch, str(repo).replace(os.sep, "/"))

    assert git_probe.repo_root(str(cwd)) == str(repo).replace(os.sep, "/")
    assert len(calls) == 1
    assert git_probe.repo_root(str(cwd)) == str(repo).replace(os.sep, "/")  # cached
    assert len(calls) == 1


def test_worktree_git_file_counts_as_marker(monkeypatch, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /some/main/.git/worktrees/wt\n", encoding="utf-8")
    cwd = wt / "src"
    cwd.mkdir()
    calls = _counting_run_git(monkeypatch, str(wt).replace(os.sep, "/"))

    assert git_probe.repo_root(str(cwd)) == str(wt).replace(os.sep, "/")
    assert len(calls) == 1


def test_branch_skips_git_when_no_marker(monkeypatch, tmp_path):
    cwd = tmp_path / "backfill" / "r42"
    cwd.mkdir(parents=True)
    calls = _counting_run_git(monkeypatch, "main")

    assert git_probe.branch(str(cwd)) == ""
    assert calls == []


def test_branch_probes_when_marker_present(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    calls = _counting_run_git(monkeypatch, "feature-x")

    assert git_probe.branch(str(repo)) == "feature-x"
    assert len(calls) == 1
    assert calls[0][1][0] == "branch"


def test_symlinked_cwd_into_a_repo_still_finds_the_marker(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    link = tmp_path / "link-to-sub"
    link.symlink_to(repo / "sub")
    calls = _counting_run_git(monkeypatch, str(repo).replace(os.sep, "/"))

    assert git_probe.repo_root(str(link)) == str(repo).replace(os.sep, "/")
    assert len(calls) == 1


def test_git_dir_env_override_falls_through_to_git(monkeypatch, tmp_path):
    cwd = tmp_path / "outside"
    cwd.mkdir()
    monkeypatch.setenv("GIT_DIR", "/some/other/.git")
    calls = _counting_run_git(monkeypatch, "/elsewhere")

    assert git_probe.repo_root(str(cwd)) == "/elsewhere"
    assert len(calls) == 1


def test_negative_ttl_still_reprobes_a_marker_git_rejects_at_first(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(git_probe, "_NEG_TTL", 0)
    state = {"root": ""}
    monkeypatch.setattr(git_probe, "run_git", lambda c, *a: state["root"] if c == str(repo) else "")

    assert git_probe.repo_root(str(repo)) == ""  # marker present, git says not a repo yet
    state["root"] = str(repo)
    assert git_probe.repo_root(str(repo)) == str(repo)  # TTL elapsed: re-probed
    assert git_probe.repo_root(str(repo)) == str(repo)  # now cached


def test_git_work_tree_env_alone_also_falls_through(monkeypatch, tmp_path):
    cwd = tmp_path / "outside"
    cwd.mkdir()
    monkeypatch.setenv("GIT_WORK_TREE", str(cwd))
    calls = _counting_run_git(monkeypatch, str(cwd))

    assert git_probe.repo_root(str(cwd)) == str(cwd)
    assert len(calls) == 1


def test_branch_falls_back_to_short_head_on_detached_checkout(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    answers = {"branch": "", "rev-parse": "abc1234"}
    calls = []

    def _fake(cwd, *args):
        calls.append(args)
        return answers.get(args[0], "")

    monkeypatch.setattr(git_probe, "run_git", _fake)

    assert git_probe.branch(str(repo)) == "abc1234"
    assert [c[0] for c in calls] == ["branch", "rev-parse"]


def _real_git(*args, cwd):
    import subprocess

    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=str(cwd), capture_output=True, text=True, check=False, env=env,
    )


def test_real_git_repository_and_linked_worktree(tmp_path):
    import shutil

    if not shutil.which("git"):
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _real_git("init", "-q", "-b", "main", cwd=repo).returncode == 0
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    _real_git("add", "a.txt", cwd=repo)
    _real_git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", cwd=repo)
    sub = repo / "pkg" / "deep"
    sub.mkdir(parents=True)
    wt = tmp_path / "wt"
    assert _real_git("worktree", "add", "-q", "-b", "side", str(wt), cwd=repo).returncode == 0

    expected = str(repo).replace(os.sep, "/")
    assert git_probe.repo_root(str(sub)) == expected
    assert git_probe.common_repo_root(str(sub)) == expected
    assert git_probe.repo_root(str(wt)) == str(wt).replace(os.sep, "/")
    assert git_probe.common_repo_root(str(wt)) == expected
    assert git_probe.branch(str(wt)) == "side"
