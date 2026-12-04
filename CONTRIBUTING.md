# Contributing

Thanks for helping improve VaultSync.

## Development setup

```bash
git clone https://github.com/soroushalinia/vaultsync.git
cd vaultsync
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -e ".[dev]"
```

## Before opening a pull request

```bash
ruff check vaultsync tests packaging
ruff format --check vaultsync tests packaging
pytest
```

Keep the following invariants:

- Never implement a custom version-control system; use real Git.
- Never force-push, reset, or discard a divergent history.
- Never upload after an unresolved merge conflict.
- Never upload plaintext history without `allow_plaintext: true`.
- Never commit real configs, sessions, tokens, keys, archives, bundles, or
  vault contents.
- Keep archive entries limited to `repository.bundle` and `manifest.json`.
- Add tests for behavior changes. Tests must not require live credentials.
- Preserve Linux, Windows, and Termux compatibility. Do not add a daemon,
  database, GUI, or mandatory server.

## Provider tests

Provider tests use in-memory fakes or monkeypatched APIs. Do not add tests that
log in to a real account, upload to a real bucket, or read a personal vault.
Document any behavior that cannot be tested without live credentials.

## Commit style

Use clear, imperative commit subjects. Group unrelated changes into separate
pull requests.
