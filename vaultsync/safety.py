"""Safety checks that prevent accidental mass deletion.

A vault can appear empty for reasons that have nothing to do with the user
deleting notes: an unmounted phone, a wrong vault path, a broken storage
symlink, or a Git work tree that does not point at the real folder.  Without a
guard, the next synchronization would faithfully commit that empty folder,
publish it, and let every other device merge the deletion.

These helpers are deliberately conservative.  They only block when a large
fraction of the files tracked in Git are gone, and the caller can always
override them explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config

DEFAULT_MAX_DELETED_PERCENT = 25.0
DEFAULT_MIN_DELETED_FILES = 3


@dataclass(frozen=True)
class MassDeletion:
    """A measured deletion relative to a known-good tree."""

    tracked: int
    deleted: int
    percent: float
    max_percent: float
    min_files: int

    @property
    def triggered(self) -> bool:
        return (
            self.tracked > 0
            and self.deleted > 0
            and self.deleted >= self.min_files
            and self.percent >= self.max_percent
        )


def measure(config: Config, tracked: int, deleted: int) -> MassDeletion:
    """Measure whether ``deleted`` files out of ``tracked`` crosses the limit."""
    try:
        max_percent = float(config.get("safety.max_deleted_percent", DEFAULT_MAX_DELETED_PERCENT))
    except (TypeError, ValueError):
        max_percent = DEFAULT_MAX_DELETED_PERCENT
    try:
        min_files = int(config.get("safety.min_deleted_files", DEFAULT_MIN_DELETED_FILES))
    except (TypeError, ValueError):
        min_files = DEFAULT_MIN_DELETED_FILES
    max_percent = min(max(max_percent, 1.0), 100.0)
    min_files = max(min_files, 1)
    percent = (deleted * 100.0 / tracked) if tracked else 0.0
    return MassDeletion(
        tracked=max(tracked, 0),
        deleted=max(deleted, 0),
        percent=percent,
        max_percent=max_percent,
        min_files=min_files,
    )


def mass_deletion_message(
    config: Config,
    tracked: int,
    deleted: int,
    *,
    action: str = "commit",
    allow: bool = False,
) -> str:
    """Return a refusal message when a mass deletion must be blocked.

    ``action`` is ``"commit"`` for a dirty working tree or ``"merge"`` for an
    incoming branch.  An empty string means the operation may proceed.
    """
    if allow:
        return ""
    if not bool(config.get("safety.mass_deletion_guard", True)):
        return ""
    result = measure(config, tracked, deleted)
    if not result.triggered:
        return ""

    if action == "merge":
        return (
            f"Refusing to merge: the incoming history deletes {result.deleted} of "
            f"{result.tracked} files ({result.percent:.0f}%) that exist in this vault. "
            "This usually means the other device lost its vault, used the wrong folder, "
            "or had storage unmounted. Nothing was merged or uploaded. Restore the files "
            "on that device and synchronize again. If the deletion is intentional, rerun "
            "with '--allow-mass-deletion'."
        )
    return (
        f"Refusing to commit: {result.deleted} of {result.tracked} tracked files "
        f"({result.percent:.0f}%) are missing from the vault. This usually means the "
        "vault path or storage is unavailable. Nothing was committed or uploaded. "
        "Restore the folder and run synchronization again. If the deletion is "
        "intentional, rerun with '--allow-mass-deletion'."
    )
