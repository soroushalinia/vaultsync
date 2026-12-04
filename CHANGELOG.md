# Changelog

All notable changes to VaultSync are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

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
