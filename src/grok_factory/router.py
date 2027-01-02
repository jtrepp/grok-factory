"""Route a factory stage to a model by task type and stakes.

    python3 -m grok_factory.router --task build --size M --stakes normal
    python3 -m grok_factory.router --task review --stakes high --json

The default policy keeps routine spec and build work on included coding models
and reserves frontier models for new UI design and high-stakes review. The
policy lives in a JSON file (see config/models.example.json) so a team can swap
model names without touching code. Lookup order:

    --config PATH, GROK_FACTORY_MODELS, <project>/config/models.json,
    <project>/config/models.example.json, built-in defaults.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from grok_factory.paths import find_root

TASKS = ("spec", "build", "ui", "review")
SIZES = ("S", "M", "L")
STAKES = ("low", "normal", "high")

DEFAULT_CONFIG: dict[str, Any] = {
    "models": {
        "included_build": "grok-4.7",
        "included_spec": "grok-4.7",
        "frontier_ui": "gpt-6.3-astra",
        "frontier_review": "gpt-6.3-astra",
    },
    "effort": {"S": "medium", "M": "medium", "L": "high"},
    "policy": {
        "ui_uses_frontier": True,
        "high_stakes_review_uses_frontier": True,
        "frontier_needs_approval": True,
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def config_path(explicit: Path | None = None, root: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    env = os.environ.get("GROK_FACTORY_MODELS")
    if env:
        return Path(env).expanduser()
    root = root or find_root()
    for name in ("models.json", "models.example.json"):
        candidate = root / "config" / name
        if candidate.is_file():
            return candidate
    return None


def load_config(explicit: Path | None = None, root: Path | None = None) -> tuple[dict[str, Any], str]:
    path = config_path(explicit, root)
    if path is None:
        return json.loads(json.dumps(DEFAULT_CONFIG)), "built-in defaults"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("model config must be a JSON object: " + str(path))
    return _merge(DEFAULT_CONFIG, data), str(path)


def route(
    task: str = "build",
    size: str = "M",
    stakes: str = "normal",
    ui: bool = False,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pick a model for one stage.

    task    spec | build | ui | review
    size    S | M | L (sets reasoning effort)
    stakes  low | normal | high
    ui      True when the slice adds new UI a human will judge
    """
    task = task.lower()
    size = size.upper()
    stakes = stakes.lower()
    if task not in TASKS:
        raise ValueError("unknown task: " + task)
    if size not in SIZES:
        raise ValueError("unknown size: " + size)
    if stakes not in STAKES:
        raise ValueError("unknown stakes: " + stakes)
    cfg = config or DEFAULT_CONFIG
    models = cfg["models"]
    policy = cfg["policy"]

    if (ui or task == "ui") and policy.get("ui_uses_frontier", True):
        slot, tier = "frontier_ui", "frontier"
        reason = "new UI that a human judges goes to the frontier UI model"
    elif task == "review" and stakes == "high" and policy.get("high_stakes_review_uses_frontier", True):
        slot, tier = "frontier_review", "frontier"
        reason = "high-stakes review goes to the frontier review model"
    elif task == "spec":
        slot, tier = "included_spec", "included"
        reason = "spec drafting stays on an included model"
    elif task == "review":
        slot, tier = "included_build", "included"
        reason = "routine review stays on an included model"
    else:
        slot, tier = "included_build", "included"
        reason = "build work stays on an included coding model"

    effort = cfg.get("effort", {}).get(size, "medium")
    if stakes == "high" and effort != "high":
        effort = "high"
    return {
        "model": models[slot],
        "slot": slot,
        "tier": tier,
        "effort": effort,
        "task": task,
        "size": size,
        "stakes": stakes,
        "ui": bool(ui or task == "ui"),
        "needs_approval": tier == "frontier" and bool(policy.get("frontier_needs_approval", True)),
        "reason": reason,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task", choices=TASKS, default="build")
    parser.add_argument("--size", choices=SIZES, default="M")
    parser.add_argument("--stakes", choices=STAKES, default="normal")
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        cfg, source = load_config(args.config)
        result = route(args.task, args.size, args.stakes, args.ui, cfg)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    result["config"] = source
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result["model"] + "  tier=" + result["tier"] + "  effort=" + result["effort"]
              + "  approval=" + ("yes" if result["needs_approval"] else "no"))
        print("  " + result["reason"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
