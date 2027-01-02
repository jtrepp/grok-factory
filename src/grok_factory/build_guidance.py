"""Standard Grok 5 build guidance (poteto) for factory and external runs."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from grok_factory.paths import find_root

GUIDANCE_ARM_OFF = "off"
GUIDANCE_ARM_ON = "on"
VALID_GUIDANCE_ARMS = frozenset({GUIDANCE_ARM_OFF, GUIDANCE_ARM_ON})

SCOPE_SENTENCE = (
    "The following guidance applies only to the code you are building, not to grok-factory "
    "safety limits (usage pacer, the $25 third-party spend cap, merge gate)."
)

_TEMPLATE_NAME = ("templates", "grok-build-brief.md")


def resolve_guidance_arm(explicit: str = "", env: dict[str, str] | None = None) -> str | None:
    """Return off, on, or None when unset (normal factory builds apply standard guidance)."""
    import os

    raw = (explicit or (env or os.environ).get("GROK_FACTORY_GUIDANCE_ARM", "")).strip().lower()
    if not raw:
        return None
    if raw == GUIDANCE_ARM_OFF:
        return GUIDANCE_ARM_OFF
    if raw == GUIDANCE_ARM_ON:
        return GUIDANCE_ARM_ON
    raise ValueError("invalid guidance arm " + raw + "; use off or on")


def _read_template_bytes() -> bytes:
    try:
        ref = resources.files("grok_factory").joinpath(*_TEMPLATE_NAME)
        return ref.read_bytes()
    except (OSError, TypeError, ValueError, AttributeError):
        root = find_root()
        return (root / "src" / "grok_factory" / "templates" / "grok-build-brief.md").read_bytes()


def load_guidance_block() -> str:
    """Two paragraphs with the blank line between them (no scope sentence)."""
    raw = _read_template_bytes()
    return raw.decode("utf-8").strip("\n") + "\n"


def _guidance_block_bytes() -> bytes:
    return load_guidance_block().rstrip("\n").encode("utf-8")


def guidance_already_present(text: str) -> bool:
    block = load_guidance_block().rstrip("\n")
    head = text.lstrip("\ufeff").lstrip()
    if head.startswith(block):
        return True
    return SCOPE_SENTENCE in head and block in head


def prepend_benchmark_guidance(brief: str) -> str:
    """Harness on-arm: two paragraphs, blank line, task brief bytes, then scope sentence."""
    return prepend_benchmark_guidance_bytes(brief.encode("utf-8")).decode("utf-8")


def prepend_benchmark_guidance_bytes(brief_bytes: bytes) -> bytes:
    if guidance_already_present(brief_bytes.decode("utf-8")):
        return brief_bytes
    prefix = _guidance_block_bytes() + b"\n\n"
    scope = SCOPE_SENTENCE.encode("utf-8")
    if not brief_bytes:
        return prefix + scope + b"\n"
    out = prefix + brief_bytes
    if not out.endswith(b"\n"):
        out += b"\n"
    return out + scope + b"\n"


def apply_build_guidance(prompt: str, *, arm: str | None) -> str:
    """Final prompt for Grok: standard guidance, benchmark off (unchanged), or on (harness prepended)."""
    if arm in VALID_GUIDANCE_ARMS:
        return prompt
    body = prompt.strip()
    if guidance_already_present(body):
        return prompt if prompt.endswith("\n") or not prompt else prompt
    block = load_guidance_block().rstrip("\n")
    scope = SCOPE_SENTENCE
    if not body:
        return scope + "\n\n" + block + "\n"
    return scope + "\n\n" + block + "\n\n" + body + "\n"


def results_dir_for_guidance_arm(base: Path, arm: str) -> Path:
    if arm == GUIDANCE_ARM_ON:
        return base / "guidance-on"
    return base


def ledger_guidance_arm(arm: str | None) -> str:
    if arm == GUIDANCE_ARM_OFF:
        return GUIDANCE_ARM_OFF
    if arm == GUIDANCE_ARM_ON:
        return GUIDANCE_ARM_ON
    return "standard"


def expand_guidance_arms(flag: str) -> list[str]:
    raw = (flag or "off").strip().lower()
    if raw == "both":
        return [GUIDANCE_ARM_OFF, GUIDANCE_ARM_ON]
    if raw in VALID_GUIDANCE_ARMS:
        return [raw]
    raise ValueError("invalid --guidance-arm " + flag + "; use off, on, or both")