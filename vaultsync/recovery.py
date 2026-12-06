"""Recover files that disappeared from a vault.

When a vault loses most of its files, the notes are usually still present in
the local Git history.  This module looks for the commit with the largest
tree, reports the files that are missing from the working tree, and restores
them as a new commit.  It never rewrites or discards history, and it never
touches the remote.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .git import Git, GitError


@dataclass(frozen=True)
class RecoveryPlan:
    """A recoverable commit and the files that are absent locally."""

    source: str
    short: str
    subject: str
    date: str
    files: tuple[str, ...]
    head_files: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def needed(self) -> bool:
        return bool(self.missing)


def plan_recovery(git: Git, *, rev: str = "", limit: int = 200) -> RecoveryPlan:
    """Find the most complete commit and the files missing from the vault."""
    if not git.has_commits():
        raise GitError("This repository has no commits to recover from.")

    head_files = tuple(git.tree_files("HEAD"))
    candidates = [git.rev_parse(rev) or rev] if rev else git.candidate_commits(limit)

    best_sha = ""
    best_files: tuple[str, ...] = ()
    for sha in candidates:
        files = tuple(git.tree_files(sha))
        if len(files) > len(best_files):
            best_sha = sha
            best_files = files
    if not best_sha:
        raise GitError("No Git history is available to recover from.")

    commits = git.log(1, best_sha)
    commit = commits[0] if commits else None
    worktree = Path(git.worktree)
    missing = tuple(path for path in best_files if not os.path.lexists(worktree / path))

    return RecoveryPlan(
        source=best_sha,
        short=commit.short if commit else best_sha[:7],
        subject=commit.subject if commit else "",
        date=commit.date if commit else "",
        files=best_files,
        head_files=head_files,
        missing=missing,
    )


def apply_recovery(git: Git, plan: RecoveryPlan, *, message: str = "") -> str | None:
    """Restore the missing files and commit them on top of the current HEAD."""
    if not plan.missing:
        return None
    git.checkout_files(plan.source, list(plan.missing))
    git.stage_all()
    if not git.has_staged_changes():
        return None
    text = message or (f"vaultsync: recover {len(plan.missing)} file(s) from {plan.short}")
    return git.commit_all(text)
