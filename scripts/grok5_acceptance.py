#!/usr/bin/env python3
"""Run Grok 5 beta acceptance (replay + staged effort sweep)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from grok_factory.acceptance.harness import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())