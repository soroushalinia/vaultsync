"""Native Git wrapper tests (real repositories, no mocks)."""

from __future__ import annotations

from pathlib import Path

import pytest
from vaultsync.git import (
    Git,
    GitError,
    GitNotFound,
    git_available,
    git_version,
    installation_instructions,
)
from vaultsync.providers import ProviderError
from vaultsync.providers.git import validate_remote_url


def _repo(path: Path, branch: str = "main") -> Git:
    path.mkdir(parents=True, exist_ok=True)
    git = Git(path)
    git.init(branch)
    git.config_set("user.name", "Test User")
    git.config_set("user.email", "test@example.com")
    return git


def test_git_available_and_version() -> None:
    assert git_available() is True
    assert git_version().startswith("git version")
    assert "Git is missing" in installation_instructions()


def test_init_status_commit_log(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    assert git.is_repo()
    assert not git.has_commits()
    status = git.status()
    assert status.branch == "main"
    assert status.clean

    (git.worktree / "note.md").write_text("hello", encoding="utf-8")
    status = git.status()
    assert status.dirty
    assert "note.md" in status.untracked

    commit = git.commit_all("initial")
    assert commit and len(commit) == 40
    assert git.head() == commit
    assert git.short_head()
    assert git.has_commits()
    assert git.status().clean

    commits = git.log(5)
    assert commits[0].sha == commit
    assert commits[0].subject == "initial"
    assert commits[0].author == "Test User"

    assert git.commit_all("nothing") is None
    assert git.create_empty_commit("empty")
    assert git.log(1)[0].subject == "empty"


def test_branch_operations(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    (git.worktree / "a").write_text("a", encoding="utf-8")
    git.commit_all("a")
    assert git.current_branch() == "main"
    assert git.branch_exists("main")
    git.ensure_branch("main")
    git.ensure_branch("other")
    assert git.current_branch() == "other"
    assert "other" in git.branches()
    git.ensure_branch("main")
    assert git.current_branch() == "main"


def test_stage_diff_show_restore(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    path = git.worktree / "note.md"
    path.write_text("one", encoding="utf-8")
    git.commit_all("one")
    path.write_text("two", encoding="utf-8")
    assert "two" in git.diff()
    git.stage_all()
    assert git.has_staged_changes()
    assert "two" in git.diff(staged=True)
    assert "one" in git.show(stat=True)
    git.restore("note.md")
    assert path.read_text() == "one"
    assert not git.has_staged_changes()


def test_bundle_roundtrip(tmp_path: Path) -> None:
    source = _repo(tmp_path / "source")
    (source.worktree / "note.md").write_text("bundle", encoding="utf-8")
    source.commit_all("bundle")
    bundle = tmp_path / "repo.bundle"
    source.create_bundle(bundle, "main")
    assert bundle.exists()
    source.verify_bundle(bundle)
    heads = source.bundle_heads(bundle)
    assert heads["refs/heads/main"] == source.head()

    target = _repo(tmp_path / "target")
    sha = target.import_bundle(bundle, "main", "refs/vaultsync/incoming/source")
    assert sha == source.head()
    assert target.rev_parse("refs/vaultsync/incoming/source") == source.head()
    target.adopt_ref("refs/vaultsync/incoming/source", "main")
    assert (target.worktree / "note.md").read_text() == "bundle"
    with pytest.raises(GitError):
        target.adopt_ref("refs/vaultsync/incoming/source", "main")

    empty = _repo(tmp_path / "empty")
    with pytest.raises(GitError):
        empty.create_bundle(tmp_path / "empty.bundle", "main")


def test_merge_and_conflict_resolution(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    path = git.worktree / "note.md"
    path.write_text("base", encoding="utf-8")
    git.commit_all("base")
    git.run("checkout", "-b", "other", check=True)
    path.write_text("other", encoding="utf-8")
    git.commit_all("other")
    git.run("checkout", "main", check=True)
    path.write_text("main", encoding="utf-8")
    git.commit_all("main")

    result = git.merge("other", "merge other")
    assert not result.ok
    assert result.conflicts == ["note.md"]
    assert git.merge_in_progress()
    assert git.repo_operation() == "merge"
    assert git.conflicts() == ["note.md"]

    git.resolve_conflict("note.md", "local")
    assert git.conflicts() == []
    commit = git.finish_merge()
    assert commit
    assert path.read_text() == "main"
    assert not git.merge_in_progress()


def test_merge_remote_side(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    path = git.worktree / "note.md"
    path.write_text("base", encoding="utf-8")
    git.commit_all("base")
    git.run("checkout", "-b", "other", check=True)
    path.write_text("other", encoding="utf-8")
    git.commit_all("other")
    git.run("checkout", "main", check=True)
    path.write_text("main", encoding="utf-8")
    git.commit_all("main")
    assert not git.merge("other", "merge").ok
    git.resolve_conflict("note.md", "remote")
    git.finish_merge()
    assert path.read_text() == "other"


def test_abort_merge(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    path = git.worktree / "note.md"
    path.write_text("base", encoding="utf-8")
    git.commit_all("base")
    git.run("checkout", "-b", "other", check=True)
    path.write_text("other", encoding="utf-8")
    git.commit_all("other")
    git.run("checkout", "main", check=True)
    path.write_text("main", encoding="utf-8")
    git.commit_all("main")
    assert not git.merge("other", "merge").ok
    git.abort_merge()
    assert not git.merge_in_progress()
    assert path.read_text() == "main"


def test_unrelated_histories_require_explicit_allow(tmp_path: Path) -> None:
    left = _repo(tmp_path / "left")
    (left.worktree / "left.md").write_text("left", encoding="utf-8")
    left.commit_all("left")
    right = _repo(tmp_path / "right")
    (right.worktree / "right.md").write_text("right", encoding="utf-8")
    right.commit_all("right")

    bundle = tmp_path / "left.bundle"
    left.create_bundle(bundle, "main")
    right.import_bundle(bundle, "main", "refs/vaultsync/incoming/left")

    blocked = right.merge("refs/vaultsync/incoming/left", "merge left")
    assert not blocked.ok
    assert not right.merge_in_progress()

    allowed = right.merge("refs/vaultsync/incoming/left", "merge left", allow_unrelated=True)
    assert allowed.ok
    assert (right.worktree / "left.md").exists()
    assert (right.worktree / "right.md").exists()


def test_remote_fetch_and_push(tmp_path: Path, bare_remote: Path) -> None:
    first = _repo(tmp_path / "first")
    (first.worktree / "a.md").write_text("a", encoding="utf-8")
    first.commit_all("a")
    first.ensure_remote("origin", str(bare_remote))
    assert first.remote_branch_sha("origin", "main") == ""
    ok, output = first.push("origin", "main")
    assert ok, output
    assert first.remote_branch_sha("origin", "main") == first.head()

    second = _repo(tmp_path / "second")
    second.ensure_remote("origin", str(bare_remote))
    sha = second.fetch_remote("origin", "main")
    assert sha == first.head()
    second.adopt_ref("refs/remotes/origin/main", "main")
    assert (second.worktree / "a.md").exists()

    (second.worktree / "b.md").write_text("b", encoding="utf-8")
    second.commit_all("b")
    ok, output = second.push("origin", "main")
    assert ok, output
    first.fetch_remote("origin", "main")
    assert first.rev_parse("refs/remotes/origin/main") == second.head()


def test_remote_helpers(tmp_path: Path, bare_remote: Path) -> None:
    git = _repo(tmp_path / "vault")
    git.ensure_remote("origin", str(bare_remote))
    assert git.remotes() == ["origin"]
    assert git.remote_url("origin") == str(bare_remote)
    git.ensure_remote("origin", str(bare_remote))
    git.remove_remote("origin")
    assert git.remotes() == []
    git.remove_remote("origin")


def test_separate_git_dir(tmp_path: Path) -> None:
    worktree = tmp_path / "vault"
    git_dir = tmp_path / "metadata"
    worktree.mkdir()
    git = Git(worktree, git_dir)
    git.init("main")
    git.ensure_local_identity("Test", "test@example.com")
    (worktree / "note.md").write_text("separate", encoding="utf-8")
    git.commit_all("separate")
    assert git_dir.exists()
    assert git.is_repo()
    assert git.status().clean
    assert git.out("rev-parse", "--git-dir")


def test_excludes_and_identity(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    (git.worktree / "note.md").write_text("x", encoding="utf-8")
    git.commit_all("x")
    git.ensure_excludes()
    exclude = Path(git.out("rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = git.worktree / exclude
    text = exclude.read_text(encoding="utf-8")
    assert "vaultsync-*.zip" in text
    assert "*.session" in text
    assert git.config_get("user.name") == "Test User"
    git.config_set("user.name", "Other")
    assert git.config_get("user.name") == "Other"
    git.ensure_local_identity("Ignored", "ignored@example.com")
    assert git.config_get("user.name") == "Other"


def test_summary_and_maintenance(tmp_path: Path) -> None:
    git = _repo(tmp_path / "vault")
    (git.worktree / "note.md").write_text("x", encoding="utf-8")
    git.commit_all("x")
    summary = git.summary()
    assert summary["branch"] == "main"
    assert summary["changes"] == 0
    assert summary["repo"] == str(git.worktree)
    assert git.count_objects() >= 0
    assert git.is_shallow() is False
    git.gc()


def test_ssh_command_safety(tmp_path: Path) -> None:
    git = Git(tmp_path, ssh_key="~/.ssh/id_ed25519", ssh_options=["BatchMode=yes"])
    assert git._ssh_command is not None
    assert "BatchMode=yes" in git._ssh_command
    assert "IdentitiesOnly=yes" in git._ssh_command

    with pytest.raises(GitError):
        Git(tmp_path, ssh_options=["StrictHostKeyChecking=no"])
    with pytest.raises(GitError):
        Git(tmp_path, ssh_options=["UserKnownHostsFile=/dev/null"])
    with pytest.raises(GitError):
        Git(tmp_path, ssh_options=["ProxyCommand=evil; rm -rf /"])


def test_validate_remote_url() -> None:
    assert validate_remote_url("ssh://git@example.com/repo.git")
    assert validate_remote_url("git@github.com:owner/repo.git")
    assert validate_remote_url("https://example.com/repo.git")
    assert validate_remote_url("/tmp/repo.git")
    assert validate_remote_url("~/repo.git")
    with pytest.raises(ProviderError):
        validate_remote_url("")
    with pytest.raises(ProviderError):
        validate_remote_url("--upload-pack=evil")
    with pytest.raises(ProviderError):
        validate_remote_url("remote\nurl")


def test_git_not_found_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("vaultsync.git.shutil.which", lambda _name: None)
    from vaultsync import git as git_module

    with pytest.raises(GitNotFound):
        git_module.git_executable()
    assert git_module.git_available() is False


def test_clone(tmp_path: Path, bare_remote: Path) -> None:
    source = _repo(tmp_path / "source")
    (source.worktree / "a.md").write_text("a", encoding="utf-8")
    source.commit_all("a")
    source.ensure_remote("origin", str(bare_remote))
    ok, output = source.push("origin", "main")
    assert ok, output
    target = tmp_path / "clone"
    source.clone(str(bare_remote), target, branch="main")
    assert (target / "a.md").read_text() == "a"
