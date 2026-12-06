"""Thin, explicit wrapper around the native Git executable.

VaultSync never implements its own version control.  Every operation in this
module is an ordinary Git command that the user could run themselves.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import is_android, is_termux


class GitError(RuntimeError):
    """A Git command failed."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ):
        super().__init__(message)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class GitNotFound(GitError):
    """The Git executable is not installed."""


@dataclass
class Commit:
    sha: str
    short: str
    author: str
    date: str
    subject: str


@dataclass
class GitStatus:
    branch: str = ""
    head: str = ""
    short_head: str = ""
    changes: int = 0
    staged: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    merge_in_progress: bool = False
    operation: str = ""

    @property
    def clean(self) -> bool:
        return self.changes == 0 and not self.merge_in_progress

    @property
    def dirty(self) -> bool:
        return self.changes > 0


@dataclass
class MergeResult:
    ok: bool
    already_up_to_date: bool = False
    conflicts: list[str] = field(default_factory=list)
    message: str = ""
    commit: str = ""


def git_executable() -> str:
    executable = shutil.which("git")
    if not executable:
        raise GitNotFound("Git is not installed or not on PATH")
    return executable


def git_available() -> bool:
    return shutil.which("git") is not None


def git_version() -> str:
    try:
        result = subprocess.run(
            [git_executable(), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (result.stdout or result.stderr).strip()


def installation_instructions() -> str:
    """Platform-specific Git installation instructions."""
    if is_termux():
        return (
            "Git is missing. In Termux run:\n"
            "  pkg update\n"
            "  pkg install git openssh\n"
            "Then run 'vaultsync doctor' again."
        )
    if is_android():
        return (
            "Git is missing. Install Termux from F-Droid and run:\n"
            "  pkg install python git openssh\n"
            "Regular Android Python environments usually cannot run Git."
        )
    if sys.platform == "win32":
        return (
            "Git is missing. Install Git for Windows from https://git-scm.com/download/win\n"
            "During setup, enable 'Git from the command line and also from 3rd-party software',\n"
            "then reopen the terminal and run 'vaultsync doctor' again."
        )
    if sys.platform == "darwin":
        return (
            "Git is missing. Run 'xcode-select --install' or install Git with Homebrew:\n"
            "  brew install git"
        )
    return (
        "Git is missing. Install it with your package manager, for example:\n"
        "  Debian/Ubuntu: sudo apt install git openssh-client\n"
        "  Fedora:        sudo dnf install git openssh-clients\n"
        "  Arch:          sudo pacman -S git openssh\n"
        "Then run 'vaultsync doctor' again."
    )


_SAFE_SSH_OPTION = re.compile(r"^[A-Za-z0-9_./=:@+-]+$")


def _ssh_command(ssh_key: str | None, ssh_options: list[str] | None = None) -> str | None:
    """Build a GIT_SSH_COMMAND without weakening host key verification."""
    if not ssh_key and not ssh_options:
        return None
    parts = ["ssh"]
    if ssh_key:
        parts.extend(["-i", str(Path(ssh_key).expanduser())])
        parts.extend(["-o", "IdentitiesOnly=yes"])
    for option in ssh_options or []:
        lowered = option.lower().replace(" ", "")
        if "stricthostkeychecking=no" in lowered or "userknownhostsfile=/dev/null" in lowered:
            raise GitError(
                "Refusing to disable SSH host key verification. "
                "Remove StrictHostKeyChecking=no / UserKnownHostsFile=/dev/null."
            )
        if not _SAFE_SSH_OPTION.match(option):
            raise GitError(f"Unsafe SSH option: {option!r}")
        parts.extend(["-o", option])
    return " ".join(shlex.quote(part) for part in parts)


class Git:
    """A Git repository rooted at ``worktree``."""

    def __init__(
        self,
        worktree: str | Path,
        git_dir: str | Path | None = None,
        *,
        timeout: int = 120,
        ssh_key: str | None = None,
        ssh_options: list[str] | None = None,
    ):
        self.worktree = Path(worktree).expanduser()
        self.git_dir = Path(git_dir).expanduser() if git_dir else None
        self.timeout = timeout
        self.ssh_key = str(Path(ssh_key).expanduser()) if ssh_key else None
        self.ssh_options = list(ssh_options or [])
        self._ssh_command = _ssh_command(self.ssh_key, self.ssh_options)

    # ------------------------------------------------------------------ process

    def _base(self) -> list[str]:
        args = [git_executable()]
        if self.git_dir:
            args.extend(["--git-dir", str(self.git_dir), "--work-tree", str(self.worktree)])
        else:
            args.extend(["-C", str(self.worktree)])
        return args

    def _environment(
        self, *, interactive: bool = False, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault("LC_ALL", "C.UTF-8")
        env["GIT_TERMINAL_PROMPT"] = "1" if interactive else "0"
        if self._ssh_command:
            env["GIT_SSH_COMMAND"] = self._ssh_command
        if extra:
            env.update(extra)
        return env

    def run(
        self,
        *args: str,
        check: bool = False,
        timeout: int | None = None,
        interactive: bool = False,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = self._base() + [str(arg) for arg in args]
        try:
            result = subprocess.run(
                command,
                capture_output=not interactive,
                text=True,
                timeout=timeout or self.timeout,
                check=False,
                env=self._environment(interactive=interactive, extra=env),
                input=input_text,
            )
        except FileNotFoundError as exc:
            raise GitNotFound("Git is not installed or not on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(
                f"Git command timed out after {timeout or self.timeout}s: git {' '.join(args)}"
            ) from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise GitError(
                f"git {' '.join(str(a) for a in args)} failed: {detail}",
                returncode=result.returncode,
                stdout=result.stdout or "",
                stderr=result.stderr or "",
            )
        return result

    def out(self, *args: str, check: bool = True, timeout: int | None = None) -> str:
        result = self.run(*args, check=check, timeout=timeout)
        return (result.stdout or "").strip()

    def run_interactive(self, *args: str, timeout: int | None = None) -> int:
        result = self.run(*args, interactive=True, timeout=timeout)
        return result.returncode

    # ------------------------------------------------------------------ repository

    def is_repo(self) -> bool:
        if not self.worktree.exists():
            return False
        if self.git_dir and not self.git_dir.exists():
            return False
        result = self.run("rev-parse", "--git-dir")
        return result.returncode == 0

    def init(self, branch: str = "main", *, ensure_excludes: bool = True) -> None:
        self.worktree.mkdir(parents=True, exist_ok=True)
        if self.git_dir:
            self.git_dir.parent.mkdir(parents=True, exist_ok=True)
            if not self.git_dir.exists():
                subprocess.run(
                    [git_executable(), "init", "--bare", str(self.git_dir)],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=self._environment(),
                )
            self.run("config", "core.bare", "false", check=True)
            self.run("config", "core.worktree", str(self.worktree), check=True)
            self.run("symbolic-ref", "HEAD", f"refs/heads/{branch}", check=True)
        else:
            result = self.run("init", "-b", branch)
            if result.returncode != 0:
                # Older Git releases do not support -b.
                self.run("init", check=True)
                self.run("symbolic-ref", "HEAD", f"refs/heads/{branch}", check=True)
        self.ensure_local_identity()
        if ensure_excludes:
            self.ensure_excludes()

    def ensure_local_identity(self, name: str = "", email: str = "") -> None:
        """Set a local identity only when the user has not configured one."""
        current_name = self.run("config", "--local", "--get", "user.name")
        current_email = self.run("config", "--local", "--get", "user.email")
        if not (current_name.stdout or "").strip():
            self.run("config", "--local", "user.name", name or "VaultSync", check=True)
        if not (current_email.stdout or "").strip():
            self.run("config", "--local", "user.email", email or "vaultsync@localhost", check=True)

    def ensure_excludes(self) -> None:
        """Add local-only exclude rules for archives and credential files."""
        try:
            path = Path(self.out("rev-parse", "--git-path", "info/exclude"))
            if not path.is_absolute():
                path = (self.git_dir or self.worktree) / path
            path.parent.mkdir(parents=True, exist_ok=True)
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
            wanted = [
                "vaultsync-*.zip",
                "*.session",
                "*.session-journal",
                "*.bale",
                "*.bundle",
                ".vaultsync/",
            ]
            missing = [item for item in wanted if item not in existing.splitlines()]
            if missing:
                block = "\n# VaultSync local safety net\n" + "\n".join(missing) + "\n"
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(block)
        except (GitError, OSError):
            # Excludes are a safety net, not a reason to block the user.
            pass

    def repo_operation(self) -> str:
        """Return the name of an unfinished Git operation, if any."""
        checks = {
            "merge": "MERGE_HEAD",
            "cherry-pick": "CHERRY_PICK_HEAD",
            "revert": "REVERT_HEAD",
        }
        for name, marker in checks.items():
            result = self.run("rev-parse", "-q", "--verify", marker)
            if result.returncode == 0:
                return name
        for name in ("rebase-merge", "rebase-apply"):
            result = self.run("rev-parse", "--git-path", name)
            value = (result.stdout or "").strip()
            if not value or value == ".":
                continue
            path = Path(value)
            if not path.is_absolute():
                path = (self.git_dir or self.worktree) / path
            if path.exists():
                return "rebase"
        return ""

    def has_commits(self) -> bool:
        return self.run("rev-parse", "-q", "--verify", "HEAD").returncode == 0

    def head(self) -> str:
        result = self.run("rev-parse", "--verify", "HEAD")
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def short_head(self) -> str:
        result = self.run("rev-parse", "--short", "HEAD")
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def current_branch(self) -> str:
        result = self.run("symbolic-ref", "--quiet", "--short", "HEAD")
        if result.returncode == 0:
            return (result.stdout or "").strip()
        result = self.run("rev-parse", "--abbrev-ref", "HEAD")
        value = (result.stdout or "").strip()
        return "" if value == "HEAD" else value

    def branches(self) -> list[str]:
        output = self.out("for-each-ref", "--format=%(refname:short)", "refs/heads")
        return [line.strip() for line in output.splitlines() if line.strip()]

    def branch_exists(self, branch: str) -> bool:
        return self.run("show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0

    def ensure_branch(self, branch: str) -> None:
        current = self.current_branch()
        if not self.has_commits():
            self.run("symbolic-ref", "HEAD", f"refs/heads/{branch}", check=True)
            return
        if current == branch:
            return
        if self.branch_exists(branch):
            self.run("checkout", branch, check=True)
        else:
            self.run("checkout", "-b", branch, check=True)

    def adopt_ref(self, ref: str, branch: str) -> None:
        """Move an unborn repository onto an existing history.

        Only call this when the repository has no commits.  It is the initial
        pairing path for a fresh device and never discards local history.
        """
        if self.has_commits():
            raise GitError("Refusing to adopt remote history over existing local commits")
        self.run("checkout", "-B", branch, ref, check=True)

    # ------------------------------------------------------------------ status

    def status(self) -> GitStatus:
        status = GitStatus()
        status.branch = self.current_branch()
        status.head = self.head()
        status.short_head = self.short_head()
        status.operation = self.repo_operation()
        status.merge_in_progress = status.operation == "merge"
        result = self.run(
            "-c",
            "core.quotePath=false",
            "status",
            "--porcelain=v1",
            "--untracked-files=normal",
        )
        if result.returncode != 0:
            return status
        for raw_line in (result.stdout or "").splitlines():
            if not raw_line:
                continue
            code = raw_line[:2]
            path = raw_line[3:] if len(raw_line) > 3 else ""
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            status.changes += 1
            if code in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}:
                status.conflicts.append(path)
            elif code == "??":
                status.untracked.append(path)
            elif "D" in code:
                status.deleted.append(path)
            elif code.strip():
                status.staged.append(path)
                if code[1:] in {"M", "A", "R", "C"}:
                    status.modified.append(path)
        return status

    def tree_files(self, rev: str = "HEAD") -> list[str]:
        """Paths tracked in ``rev`` (empty when the revision does not exist)."""
        result = self.run("ls-tree", "-r", "--name-only", "-z", rev)
        if result.returncode != 0:
            return []
        return [item for item in (result.stdout or "").split("\0") if item]

    def tracked_in_head(self) -> int:
        return len(self.tree_files("HEAD")) if self.has_commits() else 0

    def deleted_between(self, old: str, new: str) -> list[str]:
        """Paths deleted by ``new`` relative to ``old`` (renames excluded)."""
        result = self.run("diff", "--name-only", "--diff-filter=D", "-z", old, new)
        if result.returncode != 0:
            return []
        return [item for item in (result.stdout or "").split("\0") if item]

    def candidate_commits(self, limit: int = 200) -> list[str]:
        """Recent commit ids from all refs and the reflog, newest first."""
        commits: list[str] = []
        seen: set[str] = set()
        commands = (
            ("rev-list", "--all", f"--max-count={int(limit)}", "--date-order"),
            ("reflog", "--all", f"--max-count={int(limit)}", "--format=%H"),
        )
        for command in commands:
            result = self.run(*command)
            if result.returncode != 0:
                continue
            for line in (result.stdout or "").splitlines():
                sha = line.strip()
                if sha and sha not in seen:
                    seen.add(sha)
                    commits.append(sha)
        return commits

    def checkout_files(self, rev: str, paths: list[str]) -> None:
        """Write paths from ``rev`` into the working tree and index.

        This never rewrites history and never removes a file that is not in
        ``rev``.  Paths are batched to stay under command-line limits.
        """
        for start in range(0, len(paths), 200):
            chunk = paths[start : start + 200]
            self.run("checkout", rev, "--", *chunk, check=True)

    def conflicts(self) -> list[str]:
        result = self.run("diff", "--name-only", "--diff-filter=U", "-z")
        if result.returncode != 0:
            return []
        return [item for item in (result.stdout or "").split("\0") if item]

    def merge_in_progress(self) -> bool:
        return self.run("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0

    # ------------------------------------------------------------------ commits

    def stage_all(self) -> None:
        self.run("add", "-A", check=True)

    def has_staged_changes(self) -> bool:
        return self.run("diff", "--cached", "--quiet").returncode != 0

    def commit(self, message: str, *, allow_empty: bool = False) -> str | None:
        self.stage_all()
        if not self.has_staged_changes() and not allow_empty:
            return None
        args = ["commit", "-m", message]
        if allow_empty:
            args.insert(1, "--allow-empty")
        self.run(*args, check=True)
        return self.head()

    def commit_all(self, message: str) -> str | None:
        return self.commit(message)

    def create_empty_commit(self, message: str) -> str:
        commit = self.commit(message, allow_empty=True)
        return commit or self.head()

    def log(self, limit: int = 20, rev: str = "HEAD") -> list[Commit]:
        if not self.has_commits():
            return []
        separator = "\x1f"
        record = "\x1e"
        output = self.out(
            "log",
            f"--max-count={int(limit)}",
            f"--pretty=format:%H{separator}%h{separator}%an{separator}%aI{separator}%s{record}",
            rev,
        )
        commits: list[Commit] = []
        for chunk in output.split(record):
            chunk = chunk.strip("\n\r ")
            if not chunk:
                continue
            parts = chunk.split(separator)
            if len(parts) < 5:
                continue
            commits.append(
                Commit(
                    sha=parts[0],
                    short=parts[1],
                    author=parts[2],
                    date=parts[3],
                    subject=separator.join(parts[4:]),
                )
            )
        return commits

    def diff(self, *, rev: str | None = None, staged: bool = False, stat: bool = False) -> str:
        args = ["diff"]
        if staged:
            args.append("--cached")
        if stat:
            args.append("--stat")
        if rev:
            args.append(rev)
        result = self.run(*args)
        return result.stdout or ""

    def show(self, rev: str = "HEAD", *, stat: bool = False) -> str:
        args = ["show", rev]
        if stat:
            args.append("--stat")
        result = self.run(*args)
        return result.stdout or result.stderr or ""

    def restore(self, path: str, rev: str = "HEAD") -> None:
        """Restore a path in both the index and the working tree."""
        result = self.run(
            "restore",
            f"--source={rev}",
            "--staged",
            "--worktree",
            "--",
            path,
        )
        if result.returncode != 0:
            self.run("checkout", rev, "--", path, check=True)

    # ------------------------------------------------------------------ bundles

    def create_bundle(self, path: str | Path, branch: str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not self.branch_exists(branch):
            raise GitError(f"Branch does not exist: {branch}")
        self.run("bundle", "create", str(target), f"refs/heads/{branch}", check=True, timeout=600)

    def bundle_heads(self, path: str | Path) -> dict[str, str]:
        result = self.run("bundle", "list-heads", str(path))
        if result.returncode != 0:
            raise GitError(
                f"Cannot read Git bundle: {(result.stderr or result.stdout or '').strip()}"
            )
        heads: dict[str, str] = {}
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                heads[parts[1]] = parts[0]
        return heads

    def verify_bundle(self, path: str | Path) -> None:
        result = self.run("bundle", "verify", str(path))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise GitError(f"Git bundle verification failed: {detail}")

    def import_bundle(self, path: str | Path, branch: str, ref: str) -> str:
        """Fetch a bundle into an isolated reference; never touches user refs."""
        refspec = f"+refs/heads/{branch}:{ref}"
        self.run("fetch", "--no-tags", "--no-write-fetch-head", str(path), refspec, check=True)
        sha = self.rev_parse(ref)
        if not sha:
            raise GitError(f"Bundle did not provide {branch}")
        return sha

    def rev_parse(self, rev: str) -> str:
        result = self.run("rev-parse", "--verify", rev)
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self.run("merge-base", "--is-ancestor", ancestor, descendant).returncode == 0

    def merge_base(self, left: str, right: str) -> str:
        result = self.run("merge-base", left, right)
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    # ------------------------------------------------------------------ merge

    def merge(
        self,
        ref: str,
        message: str,
        *,
        allow_unrelated: bool = False,
    ) -> MergeResult:
        args = ["merge", "--no-ff", "--no-edit", "-m", message, ref]
        result = self.run(*args)
        if result.returncode == 0:
            already = "Already up to date" in ((result.stdout or "") + (result.stderr or ""))
            return MergeResult(
                ok=True,
                already_up_to_date=already,
                message=(result.stdout or "").strip(),
                commit=self.head(),
            )

        conflicts = self.conflicts()
        if conflicts:
            return MergeResult(
                ok=False,
                conflicts=conflicts,
                message=(result.stderr or result.stdout or "").strip(),
            )

        combined = (result.stdout or "") + (result.stderr or "")
        if allow_unrelated and "unrelated histories" in combined.lower():
            retry_args = ["merge", "--no-ff", "--no-edit", "-m", message]
            retry_args.extend(["--allow-unrelated-histories", ref])
            retry = self.run(*retry_args)
            if retry.returncode == 0:
                return MergeResult(
                    ok=True,
                    message=(retry.stdout or "").strip(),
                    commit=self.head(),
                )
            conflicts = self.conflicts()
            if conflicts:
                return MergeResult(
                    ok=False,
                    conflicts=conflicts,
                    message=(retry.stderr or retry.stdout or "").strip(),
                )
            self.abort_merge()
            return MergeResult(
                ok=False,
                message=(retry.stderr or retry.stdout or "").strip(),
            )

        if self.merge_in_progress():
            self.abort_merge()
        return MergeResult(ok=False, message=combined.strip())

    def abort_merge(self) -> None:
        self.run("merge", "--abort")

    def resolve_conflict(self, path: str, side: str) -> None:
        """Resolve one conflict with the local or remote side."""
        if side not in {"local", "remote"}:
            raise ValueError("side must be 'local' or 'remote'")
        flag = "--ours" if side == "local" else "--theirs"
        result = self.run("checkout", flag, "--", path)
        if result.returncode != 0:
            # The chosen side deleted the file.
            self.run("rm", "-f", "--ignore-unmatch", "--", path)
        self.run("add", "-A", "--", path)

    def finish_merge(self) -> str:
        if not self.merge_in_progress():
            return self.head()
        if self.conflicts():
            raise GitError("Unresolved conflicts remain")
        self.run("commit", "--no-edit", check=True)
        return self.head()

    # ------------------------------------------------------------------ remotes

    def remotes(self) -> list[str]:
        output = self.out("remote")
        return [line.strip() for line in output.splitlines() if line.strip()]

    def remote_url(self, name: str) -> str:
        result = self.run("remote", "get-url", name)
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def ensure_remote(self, name: str, url: str) -> None:
        if name in self.remotes():
            current = self.remote_url(name)
            if current != url:
                self.run("remote", "set-url", name, url, check=True)
        else:
            self.run("remote", "add", name, url, check=True)

    def remove_remote(self, name: str) -> None:
        if name in self.remotes():
            self.run("remote", "remove", name)

    def remote_branch_sha(self, remote: str, branch: str) -> str:
        result = self.run(
            "ls-remote", "--heads", remote, f"refs/heads/{branch}", timeout=max(self.timeout, 60)
        )
        if result.returncode != 0:
            raise GitError(
                f"Cannot reach Git remote {remote}: {(result.stderr or result.stdout or '').strip()}"
            )
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
                return parts[0]
        return ""

    def fetch_remote(self, remote: str, branch: str) -> str:
        tracking = f"refs/remotes/{remote}/{branch}"
        result = self.run(
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            remote,
            f"+refs/heads/{branch}:{tracking}",
            timeout=max(self.timeout, 120),
        )
        if result.returncode != 0:
            raise GitError(
                f"Cannot fetch from Git remote {remote}: "
                f"{(result.stderr or result.stdout or '').strip()}"
            )
        return self.rev_parse(tracking)

    def push(self, remote: str, branch: str) -> tuple[bool, str]:
        result = self.run(
            "push",
            remote,
            f"refs/heads/{branch}:refs/heads/{branch}",
            timeout=max(self.timeout, 120),
        )
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if result.returncode != 0:
            return False, output
        return True, output

    def set_upstream(self, remote: str, branch: str) -> None:
        self.run("branch", f"--set-upstream-to={remote}/{branch}", branch)

    def clone(self, url: str, target: str | Path, *, branch: str = "", timeout: int = 300) -> None:
        target_path = Path(target)
        args = ["clone", "--no-tags"]
        if branch:
            args.extend(["--branch", branch])
        args.extend([url, str(target_path)])
        result = subprocess.run(
            [git_executable(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=self._environment(),
        )
        if result.returncode != 0:
            raise GitError(
                f"git clone failed: {(result.stderr or result.stdout or '').strip()}",
                returncode=result.returncode,
            )

    def init_storage_repo(self, branch: str = "main") -> None:
        # Storage repositories must be able to track vaultsync-*.zip files.
        self.init(branch, ensure_excludes=False)

    # ------------------------------------------------------------------ maintenance

    def gc(self) -> None:
        self.run("gc", "--auto")

    def count_objects(self) -> int:
        result = self.run("count-objects", "-v")
        if result.returncode != 0:
            return 0
        for line in (result.stdout or "").splitlines():
            if line.startswith("count:"):
                try:
                    return int(line.split(":", 1)[1].strip())
                except ValueError:
                    return 0
        return 0

    def config_get(self, key: str, *, local: bool = True) -> str:
        args = ["config"]
        if local:
            args.append("--local")
        args.extend(["--get", key])
        result = self.run(*args)
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def config_set(self, key: str, value: str, *, local: bool = True) -> None:
        args = ["config"]
        if local:
            args.append("--local")
        args.extend([key, value])
        self.run(*args, check=True)

    def is_shallow(self) -> bool:
        return (self.out("rev-parse", "--is-shallow-repository", check=False) or "") == "true"

    def summary(self) -> dict[str, Any]:
        status = self.status()
        return {
            "repo": str(self.worktree),
            "git_dir": str(self.git_dir) if self.git_dir else "",
            "branch": status.branch,
            "head": status.short_head,
            "changes": status.changes,
            "conflicts": status.conflicts,
            "operation": status.operation,
            "remotes": self.remotes(),
        }
