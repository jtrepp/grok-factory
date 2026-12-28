"""Locate the project root the factory operates on."""

from __future__ import annotations

import os
from pathlib import Path


def find_root(start: Path | None = None) -> Path:
    """Return the project root.

    GROK_FACTORY_ROOT wins. Otherwise walk up from the current directory (or
    start) looking for a folder with holdouts/ or pyproject.toml. Fall back to
    the checkout that contains this package (src layout), then the cwd.
    """
    env = os.environ.get("GROK_FACTORY_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "holdouts").is_dir() or (candidate / "pyproject.toml").is_file():
            return candidate
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "holdouts").is_dir():
            return candidate
    return cur
