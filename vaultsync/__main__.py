"""Allow ``python -m vaultsync``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
