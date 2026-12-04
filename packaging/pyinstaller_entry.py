"""Entry point used by the PyInstaller standalone builds."""

from vaultsync.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
