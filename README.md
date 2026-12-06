# VaultSync

**Git-powered, encrypted, multi-provider synchronization for Obsidian vaults and plain directories.**

VaultSync keeps a real Git repository as the source of truth, then moves
AES-256 encrypted Git bundles through providers you already have: Telegram,
GitHub, any Git remote, S3-compatible storage, or Bale (experimental). It runs
on Linux, Windows, and Termux, with no server, database, daemon, GUI, or
Obsidian plugin.

```text
        ┌──────────────┐    commit    ┌────────────────────┐
        │  Obsidian /  │ ───────────▶ │  Local Git repo    │
        │  any folder  │ ◀─────────── │  (real history)    │
        └──────────────┘   merge      └─────────┬──────────┘
                                                 │ bundle + manifest
                                                 ▼
                                       ┌───────────────────┐
                                       │ AES-256 ZIP       │
                                       │ repository.bundle │
                                       │ manifest.json     │
                                       └─────────┬─────────┘
                                                 │ upload / download
                    ┌────────────┬───────────────┼──────────────┬────────────┐
                    ▼            ▼               ▼              ▼            ▼
                Telegram      GitHub            Git             S3          Bale
```

## Why VaultSync

- **Real Git, not a custom sync protocol.** Every change is a commit. You keep
  full history, diffs, branches, and recovery tools.
- **Encrypted by default.** Notes leave the machine only inside a
  password-protected AES-256 ZIP containing exactly two files:
  `repository.bundle` and `manifest.json`.
- **No plaintext filenames.** Archive names use an opaque repository prefix,
  a device slug, a UTC timestamp, and a commit prefix. Note titles and folder
  names never appear in object names or captions.
- **Multi-provider.** Automatic sync uses every enabled source; manual sync
  uses only the sources you select. One provider failing does not stop the
  others from working.
- **Conflict-safe.** VaultSync never force-pushes, never silently resets, and
  never discards a divergent history. A real merge conflict stops publication
  until you resolve it.
- **Termux first-class.** Works in Termux without root, without an APK, and
  without keeping configuration or sessions on shared storage.

## Requirements

| Component | Requirement |
| --- | --- |
| Python | 3.11 or newer |
| Git | Native `git` on `PATH` |
| Telegram | [Telethon](https://github.com/LonamiWebs/Telethon), a user account, and your own API ID/hash |
| GitHub | [GitHub CLI](https://cli.github.com/) (`gh`) authenticated |
| S3 | Boto3 (installed automatically) and bucket credentials |
| Bale | Optional `balelink` extra (experimental) |

No SFTP, WebDAV, Docker, server process, or background service is used.

## Installation

### pipx (recommended for a CLI)

```bash
pipx install "git+https://github.com/soroushalinia/vaultsync.git"
```

### pip

```bash
python -m pip install --user "git+https://github.com/soroushalinia/vaultsync.git"
```

### From source

```bash
git clone https://github.com/soroushalinia/vaultsync.git
cd vaultsync
python -m pip install .
```

### Release wheel

Download the wheel and `SHA256SUMS.txt` from the
[latest release](https://github.com/soroushalinia/vaultsync/releases), verify
the checksum, then install:

```bash
python -m pip install vaultsync-0.1.4-py3-none-any.whl
```

### Termux

```bash
pkg update
pkg install python git
python -m pip install "git+https://github.com/soroushalinia/vaultsync.git"
```

If a dependency needs a native build, install the build tools first:

```bash
pkg install rust binutils libffi openssl
python -m pip install "git+https://github.com/soroushalinia/vaultsync.git"
```

For optional Bale support:

```bash
python -m pip install "vaultsync[bale] @ git+https://github.com/soroushalinia/vaultsync.git"
```

## Quick start

```bash
# 1. Create or adopt a Git repository and a private config file.
vaultsync init --vault ~/Documents/MyVault --device laptop

# 2. Authenticate a provider (Telegram, GitHub, or Bale).
vaultsync login telegram
# or: vaultsync login github

# 3. Open the interactive configuration menu and enable a source.
vaultsync configure

# 4. Check everything before touching the network.
vaultsync doctor
vaultsync sync --dry-run

# 5. Synchronize with all enabled sources.
vaultsync sync --all
```

Running `vaultsync` with no arguments opens the Rich interactive menu.

`init` creates a private config, initializes Git if needed, writes safe
excludes (`.obsidian/workspace.json`, `.trash/`, archive files, session files),
and generates a random repository ID. If the vault already has a Git
repository, its history is adopted rather than replaced.

## How synchronization works

1. **Commit.** With `auto_commit` enabled (the default), local changes are
   committed before any network operation. With it disabled, a dirty tree
   aborts the sync instead of being silently changed.
2. **Fetch.** Each enabled provider is queried for archives belonging to this
   repository. Only the newest archive per device is considered, so a device
   cannot accidentally merge its own stale history.
3. **Verify.** Downloads are checked for AES encryption, the exact two-entry
   archive layout, manifest schema, repository ID, branch, bundle SHA-256, and
   bundle integrity before anything is imported.
4. **Import and merge.** Verified histories are imported as temporary refs.
   An empty local repository adopts a verified remote history. Repositories
   with local commits are merged. A merge conflict stops the sync and leaves
   the merge in progress for `vaultsync conflicts`.
5. **Publish.** Only after a clean local state is reached does VaultSync create
   a new archive and upload it. Existing archives are never overwritten: S3
   adds a numeric suffix on a name collision, and Git storage rejects a
   duplicate name.
6. **Report.** Each provider is reported independently as fetched, merged,
   published, skipped, or failed.

### Native Git mode

A `git` or `github` source can run in `native` mode, which pushes the real
plaintext Git history. This is **not encrypted** and must be explicitly
authorized:

```json
{
  "name": "my-git",
  "type": "git",
  "enabled": true,
  "remote": "git@example.com:me/vault.git",
  "mode": "native",
  "allow_plaintext": true
}
```

Without `allow_plaintext: true`, VaultSync refuses to publish. Use encrypted
mode unless you control the remote and accept that note contents, filenames,
and history are visible to it.

## Provider setup

### Telegram (MTProto user account)

VaultSync uses a real Telegram user account through Telethon, not the Bot API.
Bots cannot read arbitrary channel history or act as a storage account.

1. Create your own API credentials at <https://my.telegram.org>.
2. Run `vaultsync login telegram`.
3. Choose or create an API profile, enter the API ID/hash, phone number, login
   code, and 2FA password if enabled.
4. Enable `telegram-saved` (Saved Messages) or set a destination:
   `@username`, a numeric chat ID, `https://t.me/...`, or an invite link.

Session files are stored under the private config directory with restrictive
permissions. Login codes and 2FA passwords are never written to disk. Use a
destination you control; a private channel is recommended over Saved Messages
for multi-device use.

### GitHub

```bash
gh auth login
vaultsync login github
```

VaultSync delegates transport to the GitHub CLI and native Git. In encrypted
mode (the default) the repository only stores encrypted archives. Create a
**private** repository for your vault, then configure:

```json
{
  "name": "github",
  "type": "github",
  "enabled": true,
  "account": "your-account",
  "repository": "your-account/my-vault",
  "mode": "encrypted",
  "protocol": "https"
}
```

`vaultsync login github` runs `gh auth setup-git` so HTTPS pushes use the CLI
credential helper. If a different GitHub account is active, VaultSync reports
the mismatch instead of silently switching accounts.

### Generic Git remote

```json
{
  "name": "git-ssh",
  "type": "git",
  "enabled": true,
  "remote": "git@example.com:me/vault.git",
  "ssh_key": "~/.ssh/id_ed25519",
  "mode": "encrypted",
  "storage_branch": "main",
  "storage_path": "archives"
}
```

Encrypted mode keeps a separate storage repository cache and commits only
archive files. Native mode uses the vault repository directly and requires
`allow_plaintext: true`. VaultSync rejects unsafe SSH options such as
`StrictHostKeyChecking=no`, `UserKnownHostsFile=/dev/null`, and
`ProxyCommand`.

### S3 and S3-compatible storage

Works with AWS S3, MinIO, Cloudflare R2, Backblaze B2 (S3 API), and similar
services.

```json
{
  "name": "s3",
  "type": "s3",
  "enabled": true,
  "endpoint_url": "https://s3.example.com",
  "bucket": "my-vault-backups",
  "region": "us-east-1",
  "prefix": "vaultsync/",
  "access_key_id": "ACCESS_KEY",
  "secret_access_key": "SECRET_KEY",
  "addressing_style": "path",
  "verify_ssl": true
}
```

Credentials can also come from a named Boto3 profile or the standard AWS
environment/instance role chain. Objects are written under
`<prefix><repository_id>/<device>/` with repository/device/commit metadata and
an immutable upload policy. Keep the bucket private.

### Bale (experimental)

Bale support is optional and uses the unofficial `balelink` protocol. Bale may
change or restrict it at any time. Treat it as experimental:

```bash
python -m pip install "vaultsync[bale]"
vaultsync login bale
```

Do not use a Bale account you cannot afford to lose.

## Security model

### What is protected

- Archive contents are encrypted with AES-256 (WinZip AES via `pyzipper`).
- Archive entries are exactly `repository.bundle` and `manifest.json`.
- Object names, captions, and manifests contain no note titles or paths.
- The shared archive password is prompted with `getpass` and is not logged.
- Config and session files are written with `0600` file / `0700` directory
  permissions where the platform supports it.
- Plaintext bundles are built in private temporary storage and removed after
  the encrypted archive is created.
- Diagnostics redact known secrets, tokens, and phone numbers.

### What is not protected

- **Metadata.** Providers can see archive size, upload time, device slug,
  commit prefix, repository prefix, and how often you sync.
- **Password compromise.** Anyone with the archive and password can read all
  history in that archive. There is no per-device key or forward secrecy.
- **Local machine compromise.** A local attacker with your account can read the
  config, Git repository, and saved sessions.
- **Plaintext native Git mode.** If you enable it, filenames and contents are
  visible to the remote.
- **Password loss.** There is no recovery mechanism. Losing the password means
  losing every archive encrypted with it.

Remembering the password writes it in plaintext to the private config file. It
is convenient, not equivalent to a keyring. Prefer `VAULTSYNC_PASSWORD` or the
interactive prompt on shared machines.

Never commit a real `config.json`, session file, token, key, S3 credential,
vault archive, or bundle. The provided `.gitignore` excludes them, but the
final responsibility is yours. See [`SECURITY.md`](SECURITY.md) for private
vulnerability reporting.

## Commands

```text
vaultsync [--config PATH] [--no-color] COMMAND

init        Initialize a vault and configuration
sync        Synchronize now (--source NAME, --all, --dry-run, --allow-mass-deletion)
status      Show repository and source status (--json)
log         Show Git history (-n N)
diff        Show a Git diff (--staged, REV)
restore     Restore a file from Git (--rev REV)
recover     Restore missing vault files from local history (--dry-run, -y, --sync)
commit      Commit local changes (-m MESSAGE, --allow-mass-deletion)
conflicts   Resolve or abort an in-progress merge (--abort)
login       Authenticate a provider (telegram|github|bale)
accounts    List configured accounts
sources     List configured sources
configure   Open the interactive configuration menu
settings    Edit settings
doctor      Run diagnostics (--network, --json)
```

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success, or a dry run with nothing to fix |
| `1` | Configuration, provider, Git, or archive failure |
| `2` | Invalid command-line usage |
| `3` | A merge conflict requires manual resolution |
| `130` | Cancelled with Ctrl+C |

### Dry run

`vaultsync sync --dry-run` performs no commits, no merges, no file changes,
and no uploads. It may still read provider listings and prompt for a password,
but it never persists a newly entered password.

## Configuration

Default paths:

| Platform | Path |
| --- | --- |
| Linux / Termux | `~/.config/vaultsync/config.json` |
| Windows | `%APPDATA%\VaultSync\config.json` |
| Custom | `VAULTSYNC_CONFIG` or `--config` |

See [`config.example.json`](config.example.json) for a complete annotated
example. Every source template starts disabled, so a fresh install cannot
upload anywhere by accident.

### Environment variables

| Variable | Effect |
| --- | --- |
| `VAULTSYNC_CONFIG` | Config file path |
| `VAULTSYNC_VAULT` | Override vault path |
| `VAULTSYNC_DEVICE_ID` | Override device identifier |
| `VAULTSYNC_BRANCH` | Override synchronization branch |
| `VAULTSYNC_REPOSITORY_ID` | Override repository ID |
| `VAULTSYNC_PASSWORD` | Archive password (recommended over storing it) |
| `VAULTSYNC_PROXY` | Proxy URL, e.g. `socks5://user:pass@host:1080` |
| `VAULTSYNC_TELEGRAM_API_ID` | Telegram API ID fallback |
| `VAULTSYNC_TELEGRAM_API_HASH` | Telegram API hash fallback |

Environment overrides are applied at runtime and are never written back.

### Multiple vaults and devices

Use one config file per vault/device pair:

```bash
vaultsync --config ~/.config/vaultsync/work.json status
vaultsync --config ~/.config/vaultsync/personal.json sync
```

Each config has its own repository ID, device ID, sessions, cache, and sources.
Never share one config between two devices: the device ID is part of archive
selection and would cause a device to merge its own stale history.

### Separate Git metadata

On Android shared storage, Git metadata inside the vault can be slow or
unreliable. Store it elsewhere:

```bash
vaultsync init --vault /storage/emulated/0/Documents/MyVault \
  --git-dir ~/.local/share/vaultsync/my-vault.git
```

## Termux notes

- Install `python` and `git` from Termux packages; do not use a system Python.
- Configuration, sessions, and caches stay in `$HOME`, not on shared storage.
- Android shared storage (`/storage/emulated/0/...`) works for the vault, but
  a separate Git metadata directory is recommended.
- Root and a custom APK are not required.
- Battery optimizations can kill long uploads. Run an initial sync while
  charging and on Wi-Fi. There is no background service by design.
- Termux has no desktop keyring integration. Use `VAULTSYNC_PASSWORD` or the
  prompt; avoid `remember_password` on a shared device.
- CI runs the test suite in a Linux environment that approximates Termux but
  does not replace testing on a real Android device. Provider network tests
  are intentionally mocked.

## Safety guarantees

VaultSync will not:

- force-push or rewrite remote history;
- reset or discard local commits automatically;
- overwrite a divergent history;
- publish after an unresolved merge conflict;
- auto-commit or merge a mass deletion (for example when a vault path is wrong or
  a phone's storage is unmounted);
- upload plaintext Git history without explicit authorization;
- store Telegram login codes or 2FA passwords;
- delete a remote archive.

The mass-deletion guard blocks a run when at least 3 tracked files and at least
25% of the tracked tree are missing (commit) or would be deleted by an incoming
history (merge). It is controlled by the `safety` block in the config:

```json
"safety": {
  "mass_deletion_guard": true,
  "max_deleted_percent": 25,
  "min_deleted_files": 3
}
```

When the guard triggers on a dirty working tree, nothing is committed or
uploaded. When an incoming history would mass-delete local files, that history
is not merged; VaultSync keeps the local files, still publishes the safe local
history, and reports a warning so the affected device can recover. Restore the
files or the correct vault path and synchronize again. If the deletion is
genuinely intentional, override it explicitly:

```bash
vaultsync sync --all --allow-mass-deletion
vaultsync commit -m "remove archived notes" --allow-mass-deletion
```

If a device already lost files (for example before upgrading, or after an
explicit override), the notes are usually still in its local Git history. Put
them back with one command:

```bash
vaultsync recover --dry-run   # show what is missing and where it comes from
vaultsync recover -y          # restore and commit
vaultsync recover -y --sync   # restore, commit, and publish immediately
```

`recover` never rewrites history and never deletes a file: it restores the
missing paths from the most complete recent commit and creates a normal commit
on top of the current branch.

If a merge conflicts, the sync stops, reports the affected paths, and leaves
the merge in progress:

```bash
vaultsync conflicts            # choose local, remote, or edit manually
vaultsync conflicts --abort    # abort and return to the previous commit
```

## Development

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -e ".[dev]"

ruff check vaultsync tests
ruff format --check vaultsync tests
pytest
```

The test suite uses real temporary Git repositories and in-memory provider
fakes. It covers the Git wrapper, archive encryption and tamper detection,
configuration and permissions, synchronization and conflicts, Unicode and
binary files, S3, GitHub CLI parsing, Telegram/Bale logic, and the CLI. No test
requires live provider credentials. See [`tests/`](tests).

Build distributions locally:

```bash
python -m build
```

## CI and releases

GitHub Actions runs Ruff and Pytest on Linux and Windows, checks Termux-relevant
code paths on Linux, builds wheel/sdist artifacts, and produces PyInstaller
binaries with SHA-256 checksums on version tags. Live provider tests are not
run in CI because they require personal accounts and secrets.

## Troubleshooting

**`Git is missing`** — install Git and ensure `git --version` works in the same
environment as Python.

**`Configuration file not found`** — run `vaultsync init`, pass `--config`, or
set `VAULTSYNC_CONFIG`.

**`archive password` errors** — all devices must use the same password. There
is no recovery. Check `VAULTSYNC_PASSWORD`, the config value, and the prompt.

**`Active GitHub account ... does not match`** — run `gh auth switch` or update
the source's `account` field. VaultSync will not silently switch identities.

**`allow_plaintext` error** — you selected native Git mode. Either set
`allow_plaintext: true` after reviewing the warning, or switch the source to
`mode: "encrypted"`.

**`already running`** — another VaultSync process holds the lock at
`<config dir>/sync.lock`. Wait for it to finish, or remove a stale lock only
after confirming no sync is running.

**Telegram `API ID` errors** — create your own credentials at
<https://my.telegram.org>. Do not reuse another application's credentials.

**Merge conflict** — resolve with `vaultsync conflicts`, commit, then run
`vaultsync sync` again. Nothing was uploaded while the conflict was open.

## Limitations

- Archive encryption hides contents, not the fact that synchronization happens.
- Telegram upload size limits depend on the account; large vaults may need S3,
  Git, or GitHub.
- Bale support is experimental and depends on an unofficial protocol.
- There is no background daemon, filesystem watcher, or mobile GUI.
- Password-based encryption has no key rotation or per-device keys yet.
- Native Git mode is plaintext by design.
- CI cannot prove behavior on every Android/Termux device or every
  S3-compatible service.

## License

MIT. See [`LICENSE`](LICENSE).
