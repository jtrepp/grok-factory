"""Locate the project root the factory operates on."""

from __future__ import annotations

import os
import subprocess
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
    if start is not None:
        return cur
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "holdouts").is_dir():
            return candidate
    return cur


def factory_main_root(start: Path | None = None) -> Path:
    """Root of the main factory checkout (for a single shared ledger path).

    In a linked git worktree, ``find_root`` follows the worktree checkout but
    the ledger lives on the main tree. ``git rev-parse --git-common-dir`` points
    at the shared ``.git`` directory; its parent is the main working tree.
    """
    root = find_root(start)
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except OSError:
        return root
    if proc.returncode != 0:
        return root
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = (root / common).resolve()
    if common.name in (".git", "git") and common.parent.is_dir():
        return common.parent.resolve()
    return root
