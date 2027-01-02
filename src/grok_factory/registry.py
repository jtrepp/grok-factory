"""Declarative, schema-validated model registry and run-ledger CLI.

    python3 -m grok_factory registry validate
    python3 -m grok_factory registry list
    python3 -m grok_factory registry resolve --lane ui --size M [--allow-frontier] [--prefer-local] [--json]
    python3 -m grok_factory registry stats [--db PATH] [--json]
    python3 -m grok_factory registry record --model grok-4.7 --lane build --passed ...

The registry lives in config/model_registry.json (override with --registry or
GROK_FACTORY_REGISTRY). It supersedes the older slot file
config/models.example.json, which the router still reads for backward
compatibility. validate_registry() checks every invariant and reports each
problem with a fix hint. resolve_route() picks a model for a lane and slice
size, applies the frontier approval policy, and returns the guardrails to
inject into that model's prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from grok_factory import ledger
from grok_factory.paths import find_root

TIERS = ("included", "frontier", "local")
SIZES = ("S", "M", "L")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_STATUSES = ("active", "pending-acceptance")
DEFAULT_MODEL_STATUS = "active"
LANE_CAPABILITY = {
    "spec": "spec",
    "build": "build",
    "ui": "ui",
    "high_stakes_review": "review",
    "triage": "triage",
    "local_background": "build",
}
REGISTRY_NAME = "model_registry.json"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


class RegistryError(ValueError):
    """The registry file is missing, unreadable, or fails validation."""


def registry_path(explicit: Path | None = None, root: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    env = os.environ.get("GROK_FACTORY_REGISTRY")
    if env:
        return Path(env).expanduser()
    return (root or find_root()) / "config" / REGISTRY_NAME


def load_registry(explicit: Path | None = None, root: Path | None = None) -> tuple[dict[str, Any], Path]:
    path = registry_path(explicit, root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RegistryError("registry not found: " + str(path)) from None
    except (OSError, ValueError) as exc:
        raise RegistryError("cannot read registry " + str(path) + ": " + str(exc)) from None
    if not isinstance(data, dict):
        raise RegistryError("registry must be a JSON object: " + str(path))
    return data, path


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def validate_registry(data: Any) -> list[str]:
    """Return every schema problem found. An empty list means the registry is valid."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["registry must be a JSON object"]

    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        errors.append("version must be a positive integer, got " + repr(version))

    models = data.get("models")
    if not isinstance(models, dict) or not models:
        errors.append("models must be a non-empty object mapping model id to its definition")
        models = {}
    for mid, m in models.items():
        where = "models." + str(mid)
        if not isinstance(m, dict):
            errors.append(where + " must be an object")
            continue
        tier = m.get("tier")
        if tier not in TIERS:
            errors.append(where + ".tier is " + repr(tier) + "; use one of " + ", ".join(TIERS))
        caps = m.get("capabilities")
        if not _string_list(caps) or not caps:
            errors.append(where + ".capabilities must be a non-empty list of strings, e.g. [\"build\", \"review\"]")
        supports_effort = m.get("supports_effort", True)
        if supports_effort is not False and supports_effort is not True:
            errors.append(where + ".supports_effort must be true or false when set")
        efforts = m.get("effort_levels")
        if not isinstance(efforts, list) or not all(isinstance(v, str) for v in efforts):
            errors.append(where + ".effort_levels must be a list of strings")
        elif supports_effort is False:
            if efforts:
                errors.append(where + ".effort_levels must be empty when supports_effort is false")
        elif not efforts:
            errors.append(where + ".effort_levels must be non-empty when supports_effort is true")
        else:
            for e in efforts:
                if e not in EFFORTS:
                    errors.append(where + ".effort_levels has unknown effort " + repr(e)
                                  + "; use one of " + ", ".join(EFFORTS))
        approval = m.get("requires_approval")
        if not isinstance(approval, bool):
            errors.append(where + ".requires_approval must be true or false")
        elif tier == "frontier" and not approval:
            errors.append(where + " is frontier but requires_approval is false; frontier models must require approval")
        guards = m.get("guardrails", [])
        if not _string_list(guards) and guards != []:
            errors.append(where + ".guardrails must be a list of short strings")
        cost = m.get("cost_per_slice_usd_est", 0.0)
        if not _is_number(cost) or cost < 0:
            errors.append(where + ".cost_per_slice_usd_est must be a number >= 0")
        status = m.get("status", DEFAULT_MODEL_STATUS)
        if status not in MODEL_STATUSES:
            errors.append(where + ".status is " + repr(status) + "; use one of " + ", ".join(MODEL_STATUSES))
        effort_acc = m.get("effort_acceptance")
        if effort_acc is not None:
            if not isinstance(effort_acc, dict) or not effort_acc:
                errors.append(where + ".effort_acceptance must be a non-empty object when set")
            elif isinstance(efforts, list):
                for ek, ev in effort_acc.items():
                    if ek not in efforts:
                        errors.append(where + ".effort_acceptance key " + repr(ek) + " is not in effort_levels")
                    if ev not in MODEL_STATUSES:
                        errors.append(where + ".effort_acceptance." + str(ek) + " is " + repr(ev)
                                      + "; use one of " + ", ".join(MODEL_STATUSES))

    def model_ok(mid: Any) -> bool:
        return isinstance(mid, str) and isinstance(models.get(mid), dict)

    lanes = data.get("lanes")
    if not isinstance(lanes, dict) or not lanes:
        errors.append("lanes must be a non-empty object mapping lane name to its route")
        lanes = {}
    for lane, cfg in lanes.items():
        where = "lanes." + str(lane)
        if not isinstance(cfg, dict):
            errors.append(where + " must be an object")
            continue
        capability = cfg.get("capability") or LANE_CAPABILITY.get(lane, lane)
        if not isinstance(cfg.get("requires_approval"), bool):
            errors.append(where + ".requires_approval must be true or false")
        efforts = cfg.get("default_effort_by_size")
        if not isinstance(efforts, dict) or set(efforts) != set(SIZES):
            errors.append(where + ".default_effort_by_size must set exactly S, M and L")
            efforts = efforts if isinstance(efforts, dict) else {}
        for role in ("primary", "fallback"):
            mid = cfg.get(role)
            if not model_ok(mid):
                errors.append(where + "." + role + " is " + repr(mid) + ", which is not defined in models")
                continue
            m = models[mid]
            caps = m.get("capabilities") if _string_list(m.get("capabilities")) else []
            if capability not in caps:
                errors.append(where + "." + role + " (" + mid + ") lacks capability " + repr(capability)
                              + "; add it to models." + mid + ".capabilities or pick another model")
            supported = m.get("effort_levels") if isinstance(m.get("effort_levels"), list) else []
            if m.get("supports_effort", True) is not False:
                for size, effort in efforts.items():
                    if effort not in supported:
                        errors.append(where + ".default_effort_by_size." + str(size) + " is " + repr(effort)
                                      + ", which " + mid + " (" + role + ") does not support; supported: "
                                      + ", ".join(supported))
        if cfg.get("primary") == cfg.get("fallback") and cfg.get("primary") is not None:
            errors.append(where + ".fallback must differ from primary so a failed route has somewhere to go")
        primary = cfg.get("primary")
        if model_ok(primary) and models[primary].get("tier") == "frontier" and cfg.get("requires_approval") is False:
            errors.append(where + " routes to frontier model " + primary + " but requires_approval is false")

    policy = data.get("promotion_policy")
    if not isinstance(policy, dict):
        errors.append("promotion_policy must be an object with min_runs, min_holdout_pass_rate and max_avg_retries")
    else:
        runs = policy.get("min_runs")
        if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
            errors.append("promotion_policy.min_runs must be an integer >= 1")
        rate = policy.get("min_holdout_pass_rate")
        if not _is_number(rate) or not 0 <= rate <= 1:
            errors.append("promotion_policy.min_holdout_pass_rate must be a fraction between 0 and 1, e.g. 0.9")
        retries = policy.get("max_avg_retries")
        if not _is_number(retries) or retries < 0:
            errors.append("promotion_policy.max_avg_retries must be a number >= 0")
    return errors


def load_valid_registry(explicit: Path | None = None, root: Path | None = None) -> tuple[dict[str, Any], Path]:
    data, path = load_registry(explicit, root)
    errors = validate_registry(data)
    if errors:
        raise RegistryError("invalid registry " + str(path) + ":\n  " + "\n  ".join(errors))
    return data, path


def model_supports_effort(model: dict[str, Any]) -> bool:
    if model.get("supports_effort") is False:
        return False
    return model.get("supports_effort", True) is not False


def grok_effort_for_model(
    model_id: str,
    lane: str,
    size: str,
    *,
    root: Path | None = None,
    fallback_effort: str = "medium",
) -> tuple[str, bool]:
    """Return (effort flag value, supports_effort) for a concrete model id and lane."""
    try:
        data, _ = load_valid_registry(root=root)
    except RegistryError:
        return fallback_effort, True
    model = data["models"].get(model_id)
    if not model:
        return fallback_effort, True
    if not model_supports_effort(model):
        return "", False
    lane_cfg = data["lanes"].get(lane, {})
    efforts = lane_cfg.get("default_effort_by_size") or {}
    raw = efforts.get(size.upper(), fallback_effort)
    effort = _fit_effort(raw, list(model.get("effort_levels") or []), True)
    return effort, True


def model_routable(model: dict[str, Any] | None, *, allow_pending: bool = False) -> bool:
    """False when a model must not be picked by routing or included-tier fallback."""
    if not model or not isinstance(model, dict):
        return False
    status = model.get("status", DEFAULT_MODEL_STATUS)
    if status == "pending-acceptance" and not allow_pending:
        return False
    return True


def _fit_effort(effort: str, supported: list[str], supports: bool = True) -> str:
    """Lower the effort to the highest level the model supports, if needed."""
    if not supports:
        return ""
    if effort in supported or not supported:
        return effort
    order = [e for e in EFFORTS if e in supported]
    want = EFFORTS.index(effort) if effort in EFFORTS else len(EFFORTS)
    lower = [e for e in order if EFFORTS.index(e) <= want]
    return lower[-1] if lower else order[0]


def _included_alternative(
    data: dict[str, Any],
    lane_cfg: dict[str, Any],
    capability: str,
    exclude: str,
    *,
    allow_pending: bool = False,
) -> str | None:
    models = data["models"]
    candidates = [lane_cfg["fallback"], lane_cfg["primary"], *sorted(models)]
    seen: set[str] = set()
    for mid in candidates:
        if mid in seen:
            continue
        seen.add(mid)
        m = models.get(mid)
        if (
            mid != exclude
            and m
            and m["tier"] == "included"
            and capability in m["capabilities"]
            and model_routable(m, allow_pending=allow_pending)
        ):
            return mid
    return None


def resolve_route(
    lane: str,
    size: str = "M",
    allow_frontier: bool = False,
    prefer_local: bool = False,
    registry: dict[str, Any] | None = None,
    allow_pending_models: bool = False,
) -> dict[str, Any]:
    """Pick the model for one lane and slice size.

    Frontier policy: a frontier choice is used only when allow_frontier is
    true. Otherwise the route falls back to an included model and records the
    frontier model it skipped. If no included model can serve the lane, the
    frontier model is kept and needs_approval is true.
    prefer_local picks a local-tier model with the lane's capability when one
    exists (the lane primary or fallback first, then any local model).
    """
    data = registry if registry is not None else load_valid_registry()[0]
    errors = validate_registry(data)
    if errors:
        raise RegistryError("invalid registry:\n  " + "\n  ".join(errors))
    lane = lane.lower()
    size = size.upper()
    if lane not in data["lanes"]:
        raise ValueError("unknown lane: " + lane + " (known: " + ", ".join(sorted(data["lanes"])) + ")")
    if size not in SIZES:
        raise ValueError("unknown size: " + size + " (use S, M or L)")

    models = data["models"]
    cfg = data["lanes"][lane]
    capability = cfg.get("capability") or LANE_CAPABILITY.get(lane, lane)
    chosen = cfg["primary"]
    fallback = cfg["fallback"]
    reasons = ["lane " + lane + " primary is " + chosen]

    if prefer_local:
        local = None
        for mid in [cfg["primary"], cfg["fallback"], *sorted(models)]:
            m = models[mid]
            if (
                m["tier"] == "local"
                and capability in m["capabilities"]
                and model_routable(m, allow_pending=allow_pending_models)
            ):
                local = mid
                break
        if local:
            if local != chosen:
                fallback = chosen if models[chosen]["tier"] != "frontier" or allow_frontier else fallback
            chosen = local
            reasons.append("prefer_local selected local model " + local)
        else:
            reasons.append("prefer_local: no local model has capability " + capability + "; kept " + chosen)

    requested = chosen
    downgraded_from = None
    needs_approval = False
    model = models[chosen]
    if not model_routable(model, allow_pending=allow_pending_models):
        alt = _included_alternative(
            data, cfg, capability, exclude=chosen, allow_pending=allow_pending_models,
        )
        if alt:
            downgraded_from = chosen
            chosen = alt
            fallback = cfg["fallback"] if cfg["fallback"] != alt else cfg["primary"]
            reasons.append(
                chosen + " replaces " + downgraded_from + " because that model is pending acceptance"
            )
            model = models[chosen]
    if model["tier"] == "frontier" and not allow_frontier:
        alt = _included_alternative(
            data, cfg, capability, exclude=chosen, allow_pending=allow_pending_models,
        )
        if alt:
            downgraded_from = chosen
            chosen = alt
            fallback = cfg["fallback"] if cfg["fallback"] != alt else cfg["primary"]
            reasons.append(chosen + " replaces frontier model " + downgraded_from
                           + " because frontier use was not approved (pass --allow-frontier to use it)")
        else:
            needs_approval = True
            reasons.append("frontier model " + chosen + " needs approval and no included model serves this lane")
    elif model["tier"] == "frontier":
        reasons.append("frontier model approved by caller")

    model = models[chosen]
    if fallback == chosen:
        fallback = cfg["primary"] if cfg["primary"] != chosen else cfg["fallback"]
    supports = model_supports_effort(model)
    effort = _fit_effort(
        cfg["default_effort_by_size"][size],
        list(model.get("effort_levels") or []),
        supports,
    )
    return {
        "lane": lane,
        "size": size,
        "capability": capability,
        "model": chosen,
        "tier": model["tier"],
        "fallback": fallback,
        "effort": effort,
        "needs_approval": needs_approval,
        "requested_model": requested,
        "downgraded_from": downgraded_from,
        "guardrails": list(model.get("guardrails") or []),
        "cost_per_slice_usd_est": float(model.get("cost_per_slice_usd_est", 0.0)),
        "allow_frontier": bool(allow_frontier),
        "prefer_local": bool(prefer_local),
        "reason": "; ".join(reasons),
        "supports_effort": supports,
    }


# --- CLI ----------------------------------------------------------------------

def _table(rows: list[list[str]], header: list[str]) -> str:
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    def fmt(r: list[str]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)).rstrip()
    return "\n".join([fmt(header), fmt(["-" * w for w in widths]), *[fmt(r) for r in rows]])


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _cmd_validate(args: argparse.Namespace, root: Path) -> int:
    try:
        data, path = load_registry(args.registry, root)
    except RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAILED
    errors = validate_registry(data)
    if args.json:
        print(json.dumps({"registry": str(path), "ok": not errors, "errors": errors}, indent=2))
    elif errors:
        print("registry: INVALID (" + _display(path, root) + ")")
        for e in errors:
            print("  - " + e)
    else:
        print("registry: OK (" + _display(path, root) + ")  " + str(len(data["models"])) + " models, "
              + str(len(data["lanes"])) + " lanes")
    return EXIT_FAILED if errors else EXIT_OK


def _cmd_list(args: argparse.Namespace, root: Path) -> int:
    data, path = load_valid_registry(args.registry, root)
    if args.json:
        print(json.dumps({"registry": str(path), "models": data["models"], "lanes": data["lanes"]}, indent=2))
        return EXIT_OK
    rows = []
    for mid, m in data["models"].items():
        cost = m.get("cost_per_slice_usd_est", 0.0)
        if m.get("supports_effort") is False:
            effort_display = "(none)"
        else:
            effort_display = "/".join(m.get("effort_levels") or [])
        rows.append([mid, m["tier"], ", ".join(m["capabilities"]), effort_display,
                     "yes" if m["requires_approval"] else "no", "$" + format(float(cost), ".2f"),
                     str(len(m.get("guardrails") or []))])
    print(_table(rows, ["model", "tier", "capabilities", "effort", "approval", "est/slice", "guardrails"]))
    print("")
    lane_rows = []
    for lane, cfg in data["lanes"].items():
        e = cfg["default_effort_by_size"]
        lane_rows.append([lane, cfg["primary"], cfg["fallback"], e["S"] + "/" + e["M"] + "/" + e["L"],
                          "yes" if cfg["requires_approval"] else "no"])
    print(_table(lane_rows, ["lane", "primary", "fallback", "effort S/M/L", "approval"]))
    return EXIT_OK


def _cmd_resolve(args: argparse.Namespace, root: Path) -> int:
    data, _path = load_valid_registry(args.registry, root)
    result = resolve_route(args.lane, args.size, args.allow_frontier, args.prefer_local, data)
    if args.json:
        print(json.dumps(result, indent=2))
        return EXIT_OK
    effort_disp = result["effort"] if result["effort"] else "(none)"
    print("model: " + result["model"] + "  tier=" + result["tier"] + "  effort=" + effort_disp
          + "  approval=" + ("required" if result["needs_approval"] else "no"))
    print("fallback: " + result["fallback"])
    if result["downgraded_from"]:
        print("downgraded from: " + result["downgraded_from"] + " (frontier, not approved)")
    print("reason: " + result["reason"])
    if result["guardrails"]:
        print("guardrails:")
        for g in result["guardrails"]:
            print("  - " + g)
    else:
        print("guardrails: none")
    return EXIT_OK


def _pct(value: float | None) -> str:
    return "-" if value is None else format(value * 100, ".1f") + "%"


def _num(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else format(value, "." + str(digits) + "f")


def real_run_policy_slices(registry_data: dict[str, Any]) -> tuple[dict[str, str], tuple[str, ...]]:
    wf = registry_data.get("workflow_benchmark")
    lane_map: dict[str, str] = {}
    prefixes: tuple[str, ...] = tuple(ledger.BENCHMARK_SLICE_PREFIXES_DEFAULT)
    if isinstance(wf, dict):
        if isinstance(wf.get("holdout_lane_for_task_type"), dict):
            lane_map = {str(k): str(v) for k, v in wf["holdout_lane_for_task_type"].items()}
        raw = wf.get("real_run_slice_exclude_prefixes")
        if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
            prefixes = tuple(raw)
    return lane_map, prefixes


def real_factory_runs_by_task_type(registry_data: dict[str, Any], db_path: Path) -> dict[str, int]:
    """Real factory holdout runs in runs.db, grouped by benchmark task_type (see workflow_benchmark note)."""
    lane_map, prefixes = real_run_policy_slices(registry_data)
    if not lane_map:
        return {}
    return ledger.real_factory_runs_by_task_type(
        db_path,
        lane_for_task_type=lane_map,
        exclude_slice_prefixes=prefixes,
    )


def benchmark_override_status(
    registry_data: dict[str, Any],
    samples_by_task_type: dict[str, int],
) -> dict[str, Any]:
    """Whether real factory holdout runs override benchmark_results per task_type."""
    wf = registry_data.get("workflow_benchmark")
    if not isinstance(wf, dict):
        return {"threshold": 10, "overrides": {}, "active": False}
    thresh = wf.get("real_run_override_min_samples_per_task_type", 10)
    if not isinstance(thresh, int) or thresh < 1:
        thresh = 10
    lane_map, _ = real_run_policy_slices(registry_data)
    task_types = sorted(set(lane_map) | set(samples_by_task_type))
    overrides = {tt: int(samples_by_task_type.get(tt, 0)) >= thresh for tt in task_types}
    return {
        "threshold": thresh,
        "samples_by_task_type": dict(samples_by_task_type),
        "overrides": overrides,
        "active": any(overrides.values()),
    }


def _cmd_benchmark_summary(args: argparse.Namespace, root: Path) -> int:
    db = ledger.db_path(args.db, root)
    try:
        data, _ = load_valid_registry(args.registry, root)
    except RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAILED
    bench_samples = ledger.benchmark_samples_by_task_type(db)
    real_by_type = real_factory_runs_by_task_type(data, db)
    status = benchmark_override_status(data, real_by_type)
    bench_rows = ledger.benchmark_summary_by_model(db)
    payload = {
        "db": str(db),
        "benchmark_summaries": bench_rows,
        "benchmark_passing_samples_by_task_type": bench_samples,
        "real_factory_runs_by_task_type": real_by_type,
        "real_run_override": status,
        "workflow_benchmark": data.get("workflow_benchmark"),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    from grok_factory.acceptance.benchmark import format_results_table

    if bench_rows:
        print(format_results_table(bench_rows))
    else:
        print("no workflow benchmark rows in " + str(db))
    print("")
    print(
        "real-run override threshold: "
        + str(status["threshold"])
        + " factory holdout rows in runs.db per task_type (excludes grok5-accept / workflow-benchmark slices)"
    )
    for tt in sorted(set(status.get("samples_by_task_type", {})) | set(bench_samples)):
        real_n = status["samples_by_task_type"].get(tt, 0)
        bench_n = bench_samples.get(tt, 0)
        on = status.get("overrides", {}).get(tt, False)
        mark = "use real-run stats" if on else "use benchmark_results"
        print(f"  {tt or '(empty)'}: {mark} (real factory n={real_n}, benchmark pass n={bench_n})")
    return EXIT_OK


def _cmd_stats(args: argparse.Namespace, root: Path) -> int:
    policy = None
    registry_data: dict[str, Any] = {}
    try:
        registry_data, _ = load_valid_registry(args.registry, root)
        policy = registry_data["promotion_policy"]
    except RegistryError as exc:
        print("warning: " + str(exc).splitlines()[0] + "; promotion gate not evaluated", file=sys.stderr)
    db = ledger.db_path(args.db, root)
    _, exclude_prefixes = real_run_policy_slices(registry_data)
    stats = ledger.model_stats(db, policy, exclude_slice_prefixes=exclude_prefixes)
    if args.json:
        print(json.dumps({"db": str(db), "promotion_policy": policy, "stats": stats}, indent=2))
        return EXIT_OK
    if not stats:
        print("no runs recorded yet in " + _display(db, root))
        print("record one with: python3 -m grok_factory registry record --model <id> --lane <lane> --passed")
        return EXIT_OK
    rows = []
    for s in stats:
        gate = "-" if s["promotion_eligible"] is None else ("eligible" if s["promotion_eligible"] else "not yet")
        rows.append([s["model_id"], s["lane"], str(s["runs"]), _pct(s["holdout_pass_rate"]),
                     _num(s["avg_retries"]), _num(s["avg_duration_sec"], 1),
                     "-" if s["cost_per_passing_slice_usd"] is None else "$" + _num(s["cost_per_passing_slice_usd"], 3),
                     gate])
    print(_table(rows, ["model", "lane", "runs", "holdout pass", "avg retries", "avg sec", "cost/pass", "promotion"]))
    if policy:
        print("")
        print("promotion gate: runs >= " + str(policy["min_runs"]) + ", holdout pass >= "
              + _pct(policy["min_holdout_pass_rate"]) + ", avg retries <= " + _num(policy["max_avg_retries"]))
        for s in stats:
            if s["promotion_eligible"] is False and s["promotion_blockers"]:
                print("  " + s["model_id"] + " / " + s["lane"] + ": " + "; ".join(s["promotion_blockers"]))
    return EXIT_OK


def _cmd_record(args: argparse.Namespace, root: Path) -> int:
    cost = args.cost
    if cost is None:
        try:
            data, _ = load_valid_registry(args.registry, root)
            cost = float(data["models"].get(args.model, {}).get("cost_per_slice_usd_est", 0.0))
        except RegistryError:
            cost = 0.0
    db = ledger.db_path(args.db, root)
    run_id = ledger.record_run(
        db,
        spec_name=args.spec or "",
        slice_id=args.slice or "",
        repo=args.repo or "",
        lane=args.lane,
        size=args.size,
        model_id=args.model,
        effort=args.effort or "",
        holdout_passed=args.passed,
        scenarios_passed=args.scenarios_passed,
        scenarios_total=args.scenarios_total,
        retries=args.retries,
        duration_sec=args.duration,
        builder_sec=args.builder_sec,
        started_at_utc=args.started or None,
        ended_at_utc=args.ended or None,
        usage_before_pct=args.usage_before,
        usage_after_pct=args.usage_after,
        tests_before=args.tests_before or "",
        tests_after=args.tests_after or "",
        pr_url=args.pr_url or "",
        merge_sha=args.merge_sha or "",
        retro_path=args.retro_path or "",
        estimated_cost_usd=cost,
        notes=args.notes or "",
    )
    if args.json:
        print(json.dumps({"db": str(db), "id": run_id}))
    else:
        print("recorded run " + str(run_id) + " in " + str(db))
    return EXIT_OK


def _cmd_update(args: argparse.Namespace, root: Path) -> int:
    db = ledger.db_path(args.db, root)
    fields: dict[str, Any] = {}
    if args.pr_url is not None:
        fields["pr_url"] = args.pr_url
    if args.merge_sha is not None:
        fields["merge_sha"] = args.merge_sha
    if args.retries is not None:
        fields["retries"] = args.retries
    if args.retro_path is not None:
        fields["retro_path"] = args.retro_path
    if args.tests_after is not None:
        fields["tests_after"] = args.tests_after
    ledger.update_run(db, args.id, **fields)
    if args.json:
        print(json.dumps({"db": str(db), "id": args.id, "updated": sorted(fields)}))
    else:
        print("updated run " + str(args.id) + " in " + str(db))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grok-factory registry", description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=None, help="project root (default: auto-detected)")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--registry", type=Path, default=None, help="registry file (default: config/model_registry.json)")
        p.add_argument("--json", action="store_true")

    common(sub.add_parser("validate", help="validate the registry; exit 1 on schema errors"))
    common(sub.add_parser("list", help="list models, tiers, capabilities and lanes"))
    p_res = sub.add_parser("resolve", help="resolve the model for a lane and slice size")
    common(p_res)
    p_res.add_argument("--lane", required=True)
    p_res.add_argument("--size", choices=SIZES, default="M")
    p_res.add_argument("--allow-frontier", action="store_true", help="approve frontier models for this route")
    p_res.add_argument("--prefer-local", action="store_true", help="prefer a local model when one fits the lane")
    p_stats = sub.add_parser("stats", help="leaderboard from the SQLite run ledger")
    common(p_stats)
    p_stats.add_argument("--db", type=Path, default=None, help="ledger path (default: .grok-factory/runs.db)")
    p_rec = sub.add_parser("record", help="record one run in the SQLite ledger")
    common(p_rec)
    p_rec.add_argument("--db", type=Path, default=None)
    p_rec.add_argument("--model", required=True)
    p_rec.add_argument("--lane", required=True)
    p_rec.add_argument("--size", choices=SIZES, default="M")
    p_rec.add_argument("--effort", default="")
    p_rec.add_argument("--spec", default="")
    p_rec.add_argument("--slice", default="")
    outcome = p_rec.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--passed", dest="passed", action="store_true")
    outcome.add_argument("--failed", dest="passed", action="store_false")
    p_rec.add_argument("--scenarios-passed", type=int, default=0)
    p_rec.add_argument("--scenarios-total", type=int, default=0)
    p_rec.add_argument("--retries", type=int, default=0)
    p_rec.add_argument("--duration", type=float, default=None, help="duration in seconds")
    p_rec.add_argument("--cost", type=float, default=None, help="estimated cost in USD (default: registry estimate)")
    p_rec.add_argument("--notes", default="")
    p_rec.add_argument("--repo", default="")
    p_rec.add_argument("--started", default="", help="ISO start time (UTC)")
    p_rec.add_argument("--ended", default="", help="ISO end time (UTC)")
    p_rec.add_argument("--builder-sec", type=float, default=None, dest="builder_sec")
    p_rec.add_argument("--usage-before", type=float, default=None, dest="usage_before")
    p_rec.add_argument("--usage-after", type=float, default=None, dest="usage_after")
    p_rec.add_argument("--tests-before", default="")
    p_rec.add_argument("--tests-after", default="")
    p_rec.add_argument("--pr-url", default="")
    p_rec.add_argument("--merge-sha", default="")
    p_rec.add_argument("--retro-path", default="")

    p_up = sub.add_parser("update", help="fill in post-merge fields on an existing ledger row")
    common(p_up)
    p_up.add_argument("--db", type=Path, default=None)
    p_up.add_argument("--id", type=int, required=True, help="ledger row id")
    p_up.add_argument("--pr-url", default=None)
    p_up.add_argument("--merge-sha", default=None)
    p_up.add_argument("--retries", type=int, default=None)
    p_up.add_argument("--retro-path", default=None)
    p_up.add_argument("--tests-after", default=None)

    p_bench = sub.add_parser(
        "benchmark-summary",
        help="workflow benchmark table and real-run override gate",
    )
    common(p_bench)
    p_bench.add_argument("--db", type=Path, default=None, help="ledger path (default: .grok-factory/runs.db)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = (args.root or find_root()).resolve()
    handlers = {
        "validate": _cmd_validate,
        "list": _cmd_list,
        "resolve": _cmd_resolve,
        "stats": _cmd_stats,
        "record": _cmd_record,
        "update": _cmd_update,
        "benchmark-summary": _cmd_benchmark_summary,
    }
    try:
        return handlers[args.command](args, root)
    except RegistryError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAILED
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
