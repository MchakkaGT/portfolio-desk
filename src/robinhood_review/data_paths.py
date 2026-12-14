"""Locate the private directory and the shared SQLite records."""

import os
from pathlib import Path


PRIVATE_DIR = Path(__file__).resolve().parents[2] / "private"


def _sqlite_directory(private_dir: Path) -> Path:
    configured_directory = os.environ.get("PORTFOLIO_DESK_DATA_DIR")
    if configured_directory:
        return Path(configured_directory).expanduser().resolve()

    if (private_dir / "workflow-data.enabled").is_file():
        return private_dir / "workflow-data"
    return private_dir


DATA_DIR = _sqlite_directory(PRIVATE_DIR)
