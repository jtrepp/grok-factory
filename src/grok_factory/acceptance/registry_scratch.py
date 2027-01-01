"""Scratch registries for acceptance arms (lane primary = candidate model)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from grok_factory import registry as model_registry

EXTRA_LANES: dict[str, dict[str, Any]] = {
    "build-infra": {
        "primary": "grok-4.7",
        "fallback": "composer-2.5",
        "capability": "build",
        "default_effort_by_size": {"S": "low", "M": "medium", "L": "high"},
        "requires_approval": False,
    },
    "docs": {
        "primary": "grok-4.7",
        "fallback": "composer-2.5",
        "capability": "spec",
        "default_effort_by_size": {"S": "low", "M": "medium", "L": "high"},
        "requires_approval": False,
    },
}


def build_scratch_registry(
    factory_root: Path,
    *,
    lane: str,
    model_id: str,
    dest: Path,
    allow_frontier: bool = False,
) -> Path:
    data, _ = model_registry.load_valid_registry(root=factory_root)
    scratch = copy.deepcopy(data)
    for name, cfg in EXTRA_LANES.items():
        if name not in scratch["lanes"]:
            scratch["lanes"][name] = copy.deepcopy(cfg)
    if lane not in scratch["lanes"]:
        raise ValueError("unknown acceptance lane: " + lane)
    if model_id not in scratch["models"]:
        raise ValueError("unknown model: " + model_id)
    scratch["lanes"][lane] = copy.deepcopy(scratch["lanes"][lane])
    scratch["lanes"][lane]["primary"] = model_id
    capability = scratch["lanes"][lane].get("capability") or "build"
    model_entry = scratch["models"][model_id]
    if model_entry.get("tier") == "frontier":
        if not allow_frontier:
            raise ValueError(
                "frontier model " + model_id + " requires allow_frontier when building scratch registry"
            )
        scratch["lanes"][lane]["requires_approval"] = True
    if capability not in model_entry.get("capabilities", []):
        scratch["models"][model_id] = copy.deepcopy(model_entry)
        scratch["models"][model_id]["capabilities"] = list(model_entry.get("capabilities") or []) + [capability]
    fb: str | None = None
    for candidate in ("grok-4.7", "grok-5-beta", "composer-2.5"):
        if candidate == model_id:
            continue
        other = scratch["models"].get(candidate)
        if other and capability in (other.get("capabilities") or []):
            fb = candidate
            break
    if not fb:
        raise ValueError("no scratch fallback for lane " + lane + " model " + model_id)
    scratch["lanes"][lane]["fallback"] = fb
    errors = model_registry.validate_registry(scratch)
    if errors:
        raise model_registry.RegistryError("scratch registry invalid:\n  " + "\n  ".join(errors))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(scratch, indent=2) + "\n", encoding="utf-8")
    return dest