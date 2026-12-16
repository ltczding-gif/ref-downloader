"""Allow invoking the CLI via ``python -m ref_downloader``."""

from __future__ import annotations

from ref_downloader.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
