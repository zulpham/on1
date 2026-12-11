#!/usr/bin/env python3
"""Compare PostgreSQL EXPLAIN (FORMAT JSON) plans against committed baselines.

Stdlib only. No network, no database connection, no credentials: this tool
reads two JSON files you captured yourself and decides whether the current
plans regressed against the baselines.

Input shapes accepted (per file):
  * the raw output of EXPLAIN (FORMAT JSON): [{"Plan": {...}, ...}]
  * a mapping of query name -> that raw output, for guarding many queries:
    {"orders_by_customer": [{"Plan": {...}}], "checkout": [...]}

Exit codes: 0 = no regression, 1 = regression found, 2 = input error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Fields that define what the planner decided to DO. Costs, row estimates and
# timings are deliberately excluded: they move with statistics and cache state
# even when the plan shape is identical, and gating on them cries wolf.
STRUCTURAL_FIELDS = (
    "Node Type",
    "Relation Name",
    "Index Name",
    "Join Type",
    "Strategy",
    "Parent Relationship",
    "Sort Key",
    "Group Key",
    "Hash Cond",
    "Merge Cond",
    "Index Cond",
    "Filter",
    "Join Filter",
    "Recheck Cond",
)


def load_plans(path: str) -> dict[str, dict]:
    """Return {query_name: top_plan_node} from a baseline/current file."""
    try:
        # parse_constant rejects NaN/Infinity, which json otherwise accepts
        # and which would silently disable every ratio check downstream.
        raw = json.loads(
            Path(path).read_text(encoding="utf-8"),
            parse_constant=lambda name: (_ for _ in ()).throw(ValueError(f"non-finite constant {name}")),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    # A mapping is {name: EXPLAIN output}; a single capture is a list, or a
    # dict whose "Plan" value is the plan node itself. A query literally
    # named "Plan" maps to a list, so the value type disambiguates.
    if isinstance(raw, dict) and not isinstance(raw.get("Plan"), dict):
        if not raw:
            raise ValueError(f"{path}: empty mapping; a baseline with no queries guards nothing")
        return {name: top_node(value, f"{path}:{name}") for name, value in raw.items()}
    return {"<single query>": top_node(raw, path)}


def top_node(value, where: str) -> dict:
    if isinstance(value, list):
        if not value or not isinstance(value[0], dict) or "Plan" not in value[0]:
            raise ValueError(f"{where}: expected EXPLAIN (FORMAT JSON) output, a list whose first item has a 'Plan' key")
        node = value[0]["Plan"]
    elif isinstance(value, dict) and "Plan" in value:
        node = value["Plan"]
    else:
        raise ValueError(f"{where}: expected EXPLAIN (FORMAT JSON) output with a 'Plan' key")
    validate_node(node, where)
    return node


def validate_node(node, where: str) -> None:
    """Fail as input error (exit 2), never crash or pass, on malformed plans."""
    stack = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > 200:
            raise ValueError(f"{where}: plan nested deeper than 200 levels")
        if not isinstance(current, dict) or not isinstance(current.get("Node Type"), str):
            raise ValueError(f"{where}: every plan node must be an object with a 'Node Type'")
        cost = current.get("Total Cost")
        if depth == 0 and (not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost < 0):
            raise ValueError(
                f"{where}: top plan node needs a numeric 'Total Cost' "
                "(capture without COSTS OFF); without it a shape regression cannot be judged"
            )
        for field in ("Actual Total Time", "Shared Hit Blocks", "Shared Read Blocks"):
            value = current.get(field)
            if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool)):
                raise ValueError(f"{where}: '{field}' must be numeric when present")
        plans = current.get("Plans", [])
        if not isinstance(plans, list):
            raise ValueError(f"{where}: 'Plans' must be a list of plan nodes")
        stack.extend((child, depth + 1) for child in plans)


def fingerprint(node: dict) -> tuple:
    """Semantic shape of a plan tree: structure only, no costs or timings."""
    own = tuple((field, _freeze(node.get(field))) for field in STRUCTURAL_FIELDS if node.get(field) is not None)
    children = tuple(fingerprint(child) for child in node.get("Plans", []) or [])
    return (own, children)


def _freeze(value):
    if isinstance(value, str):
        # Normalize literals: (customer_id = 42) and (customer_id = 43) are
        # the same plan decision with a different parameter, not a new shape.
        value = re.sub(r"'[^']*'", "'?'", value)
        return re.sub(r"\b\d+(\.\d+)?\b", "?", value)
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze(val)) for key, val in value.items()))
    return value


def node_types(node: dict) -> list[str]:
    types = [node.get("Node Type", "?")]
    for child in node.get("Plans", []) or []:
        types.extend(node_types(child))
    return types


def seq_scans(node: dict) -> set[str]:
    found = set()
    if node.get("Node Type") == "Seq Scan":
        found.add(node.get("Relation Name", "?"))
    for child in node.get("Plans", []) or []:
        found |= seq_scans(child)
    return found


def metric(node: dict, field: str):
    value = node.get(field)
    return float(value) if isinstance(value, (int, float)) else None


def ratio(current, baseline):
    if current is None or baseline is None:
        return None
    if baseline <= 0:
        return float("inf") if current > 0 else None
    return current / baseline


def compare(name: str, baseline: dict, current: dict, args) -> dict:
    reasons: list[str] = []
    warnings: list[str] = []
    same_shape = fingerprint(baseline) == fingerprint(current)

    cost_ratio = ratio(metric(current, "Total Cost"), metric(baseline, "Total Cost"))
    time_base = metric(baseline, "Actual Total Time")
    time_cur = metric(current, "Actual Total Time")
    time_ratio = ratio(time_cur, time_base)
    buffer_ratio = ratio(
        _buffers(current), _buffers(baseline)
    )

    new_seq = seq_scans(current) - seq_scans(baseline)
    if new_seq:
        warnings.append(f"new sequential scan on: {', '.join(sorted(new_seq))}")

    if not same_shape and cost_ratio is not None and cost_ratio >= args.cost_ratio:
        reasons.append(
            f"plan shape changed ({' -> '.join(node_types(baseline))} became "
            f"{' -> '.join(node_types(current))}) and estimated cost rose {cost_ratio:.2f}x"
        )
    elif not same_shape:
        warnings.append("plan shape changed but estimated cost did not rise past the threshold; review before refreshing the baseline")

    if same_shape and cost_ratio is not None and cost_ratio >= args.hard_cost_ratio:
        reasons.append(f"same plan shape but estimated cost rose {cost_ratio:.2f}x (statistics or data volume shift)")

    # Actual time is noisy on small queries; require both a ratio and an
    # absolute delta so a 0.05ms -> 0.2ms wobble never blocks a deploy.
    if time_ratio is not None and time_ratio >= args.time_ratio and (time_cur - time_base) >= args.min_time_delta_ms:
        reasons.append(f"actual time rose {time_ratio:.2f}x ({time_base:.2f}ms -> {time_cur:.2f}ms)")

    if buffer_ratio is not None and buffer_ratio >= args.buffer_ratio:
        reasons.append(f"shared buffers touched rose {buffer_ratio:.2f}x")

    return {
        "query": name,
        "status": "regression" if reasons else "ok",
        "same_shape": same_shape,
        "cost_ratio": _round(cost_ratio),
        "time_ratio": _round(time_ratio),
        "buffer_ratio": _round(buffer_ratio),
        "reasons": reasons,
        "warnings": warnings,
    }


def _buffers(node: dict):
    hit = metric(node, "Shared Hit Blocks")
    read = metric(node, "Shared Read Blocks")
    if hit is None and read is None:
        return None
    return (hit or 0) + (read or 0)


def _round(value):
    return round(value, 3) if value is not None else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("baseline", help="committed baseline EXPLAIN JSON")
    parser.add_argument("current", help="freshly captured EXPLAIN JSON")
    parser.add_argument("--cost-ratio", type=float, default=1.5,
                        help="fail when shape changed and cost rose at least this much (default 1.5)")
    parser.add_argument("--hard-cost-ratio", type=float, default=3.0,
                        help="fail on cost alone, same shape, at this ratio (default 3.0)")
    parser.add_argument("--time-ratio", type=float, default=2.0,
                        help="fail when actual time rose at least this much (default 2.0)")
    parser.add_argument("--min-time-delta-ms", type=float, default=10.0,
                        help="ignore actual-time ratios below this absolute delta (default 10ms)")
    parser.add_argument("--buffer-ratio", type=float, default=2.0,
                        help="fail when shared buffers rose at least this much (default 2.0)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    try:
        baselines = load_plans(args.baseline)
        currents = load_plans(args.current)
    except ValueError as exc:
        print(f"plan_guard: {exc}", file=sys.stderr)
        return 2

    results = []
    for name, baseline in baselines.items():
        if name not in currents:
            # Fail closed: a guarded query that vanished from the capture is
            # exactly how a regression hides.
            results.append({
                "query": name, "status": "regression", "same_shape": None,
                "cost_ratio": None, "time_ratio": None, "buffer_ratio": None,
                "reasons": ["guarded query missing from current capture"],
                "warnings": [],
            })
        else:
            results.append(compare(name, baseline, currents[name], args))
    for name in currents:
        if name not in baselines:
            results.append({
                "query": name, "status": "ok", "same_shape": None,
                "cost_ratio": None, "time_ratio": None, "buffer_ratio": None,
                "reasons": [],
                "warnings": ["no baseline yet; capture one and review it in the same pull request"],
            })

    failed = [r for r in results if r["status"] == "regression"]
    if args.json:
        print(json.dumps({"status": "regression" if failed else "ok", "results": results}, indent=2))
    else:
        for result in results:
            mark = "FAIL" if result["status"] == "regression" else "ok  "
            ratios = ", ".join(
                f"{label} {result[key]:.2f}x"
                for label, key in (("cost", "cost_ratio"), ("time", "time_ratio"), ("buffers", "buffer_ratio"))
                if result[key] is not None
            )
            print(f"[{mark}] {result['query']}" + (f" ({ratios})" if ratios else ""))
            for reason in result["reasons"]:
                print(f"       regression: {reason}")
            for warning in result["warnings"]:
                print(f"       warning: {warning}")
        print(f"\n{len(failed)} regression(s), {len(results) - len(failed)} ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
