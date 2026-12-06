# Changelog

All notable changes to VaultSync are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.4] - 2026-12-06

### Added

- `vaultsync recover` restores files that are present in the local Git history
  but missing from the working tree. It picks the most complete recent commit,
  restores only the missing files, and records the result as a new commit on
  top of the current branch. It never rewrites history or touches the remote.
  `--dry-run` previews the files, `-y` skips the prompt, and `--sync` publishes
  the recovery commit immediately.

## [0.1.3] - 2026-12-06

### Changed

- When the mass-deletion guard blocks an incoming history, VaultSync now skips
  that merge, keeps the local files intact, and still publishes the safe local
  history so the affected device can recover from it. The run reports a warning
  instead of failing outright. A dirty working tree that mass-deletes files is
  still refused completely: nothing is committed or uploaded.

## [0.1.2] - 2026-12-06

### Fixed

- Added a mass-deletion safety guard. VaultSync now refuses to auto-commit a
  working tree that has lost a large fraction of its tracked files (for example
  when a phone's shared storage is unmounted or the vault path is wrong), and
  refuses to merge an incoming history that mass-deletes local files. Nothing is
  committed, merged, or uploaded when the guard triggers. The default limit is
  25% of tracked files with at least 3 files deleted; it is configurable under
  `safety` and can be overridden per run with `--allow-mass-deletion`.
- `vaultsync commit` uses the same mass-deletion guard.

## [0.1.1] - 2026-12-04

### Fixed

- Hardened Bale session files to owner-only permissions where supported.
- Clarified archive immutability and temporary plaintext handling in the
  documentation.

## [0.1.0] - 2026-12-04

### Added

- Real Git repository as the synchronization source of truth.
- AES-256 encrypted ZIP archives containing exactly `repository.bundle` and
  `manifest.json`, with opaque archive names and captions.
- Providers: Telegram (MTProto user accounts), GitHub, generic Git remotes
  (native and encrypted modes), S3/S3-compatible storage, and experimental
  Bale support.
- Automatic and manual synchronization, per-source reports, dry runs, and a
  cross-process lock.
- Safe merge handling: verified imports, unrelated-history adoption for
  fresh repositories, conflict stop, and interactive resolution.
- Native Git plaintext authorization gate.
- Rich interactive menu and non-interactive CLI commands.
- First-run wizard, single JSON config, environment overrides, restrictive
  permissions, multi-account support, proxy configuration, and separate Git
  metadata directories.
- Linux, Windows, and Termux support.
- Pytest suite using real temporary Git repositories and mocked providers.
- Ruff lint/format checks, Linux/Windows CI, simulated Termux checks,
  wheel/sdist builds, PyInstaller binaries, checksums, and tag releases.
