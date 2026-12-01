"""Check evaluation. Each check returns a Result; no warehouse rows are retained, only aggregates."""
from __future__ import annotations

import math

import statistics
from dataclasses import dataclass, field
from typing import Any

from .connectors import Connector, ConnectorError

KINDS = ("freshness", "volume", "schema", "not_null", "unique", "assertion")


@dataclass
class Result:
    status: str  # pass | fail | error
    message: str
    value: float | None = None
    observed: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] | None = None  # replacement monitor state, if changed


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def human_minutes(minutes: float) -> str:
    if minutes < 90:
        return f"{minutes:.0f} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h"
    return f"{minutes / 1440:.1f} days"


def check_freshness(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    scan = params.get("scanHours")
    age, count = conn.row(conn.dialect.freshness_sql(dataset, params["column"], scan))
    limit = float(params["maxAgeMinutes"])
    if not count or age is None:
        if scan:
            return Result("fail", f"No rows in {dataset} in the last {scan} h; contract allows "
                          f"{human_minutes(limit)}", None, {"rows": 0, "scanHours": scan})
        return Result("fail", f"{dataset} has no rows with {params['column']} set", None, {"rows": count or 0})
    if not math.isfinite(_num(age)):
        # e.g. a row stamped 'infinity': no real age can be worked out, and it would hide a stopped load
        return Result("fail", f"Newest {params['column']} is not a real point in time (an 'infinity' value?); "
                      "a bad timestamp can hide a stopped load", None, {"rows": count})
    skew = float(params.get("maxFutureSkewMinutes", 5))
    if _num(age) < -skew * 60:
        ahead = -_num(age) / 60
        return Result("fail", f"Newest {params['column']} is {human_minutes(ahead)} in the future; a bad timestamp "
                      "can hide a stopped load", None, {"futureMinutes": round(ahead, 2), "rows": count})
    minutes = max(_num(age), 0.0) / 60
    observed = {"ageMinutes": round(minutes, 2), "maxAgeMinutes": limit}
    if minutes > limit:
        return Result("fail", f"Data is {human_minutes(minutes)} old; contract allows {human_minutes(limit)}",
                      round(minutes, 2), observed)
    return Result("pass", f"Last update {human_minutes(minutes)} ago (limit {human_minutes(limit)})",
                  round(minutes, 2), observed)


def volume_bounds(history: list[float], tolerance_pct: float) -> tuple[float, float, float]:
    median = statistics.median(history)
    mad = statistics.median([abs(x - median) for x in history])
    spread = max(3 * 1.4826 * mad, median * tolerance_pct / 100)
    return median, max(median - spread, 0.0), median + spread


# How the volume check picks the windows it compares against. Consecutive windows suit flat traffic; data with a
# daily or weekly rhythm (busy days, quiet nights) needs the same time on earlier days or weeks, or the expected
# range has to widen to cover the whole cycle and a real drop at a quiet hour goes unnoticed.
COMPARE_STEP_HOURS = {"previousWindows": None, "sameTimeOfDay": 24, "sameTimeOfWeek": 168}
COMPARE_LABEL = {"previousWindows": "", "sameTimeOfDay": ", same time on previous days",
                 "sameTimeOfWeek": ", same time in previous weeks"}


def check_volume(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    windows = int(params.get("lookbackWindows", 7))
    hours = int(params.get("windowHours", 24))
    compare = params.get("compareTo", "previousWindows")
    step = COMPARE_STEP_HOURS.get(compare)
    row = conn.row(conn.dialect.volume_sql(dataset, params["column"], hours, windows, step))
    counts = [int(v or 0) for v in row]
    current, history = counts[0], counts[1:]
    median, low, high = volume_bounds([float(h) for h in history], float(params.get("tolerancePct", 50)))
    observed = {"current": current, "history": history, "median": median, "low": round(low, 1),
                "high": round(high, 1), "windowHours": hours, "compareTo": compare}
    min_rows = int(params.get("minRows", 1))
    label = f"{current:,} rows in the last {hours}h"
    basis = COMPARE_LABEL.get(compare, "")
    if current < min_rows:
        return Result("fail", f"{label}; at least {min_rows:,} expected", current, observed)
    if sum(1 for h in history if h > 0) < 3:
        return Result("pass", f"{label}; not enough history yet for a baseline", current, observed)
    if current < low or current > high:
        direction = "below" if current < low else "above"
        return Result("fail", f"{label}, {direction} the expected {low:,.0f}–{high:,.0f} (median {median:,.0f}{basis})",
                      current, observed)
    return Result("pass", f"{label}, within {low:,.0f}–{high:,.0f}{basis}", current, observed)


def _diff(expected: list[dict], actual: list[dict], allow_extra: bool,
          compare_nullability: bool = False) -> tuple[list[str], list[str]]:
    """compare_nullability is for baselines (observed DDL). In a contract, nullable: false is enforced on the
    values by its own not_null check, since many tables (e.g. CREATE TABLE AS) declare every column nullable."""
    actual_by = {c["name"].lower(): c for c in actual}
    problems, notes = [], []
    for col in expected:
        got = actual_by.get(col["name"])
        if got is None:
            problems.append(f"missing column {col['name']}")
        else:
            if col.get("type") and got["type"] != col["type"]:
                problems.append(f"{col['name']} is {got['type']}, expected {col['type']}")
            if compare_nullability and col.get("nullable") is False and got.get("nullable"):
                problems.append(f"{col['name']} now allows NULLs, expected NOT NULL")
    extra = sorted(set(actual_by) - {c["name"] for c in expected})
    if extra:
        (notes if allow_extra else problems).append("new column(s): " + ", ".join(extra))
    return problems, notes


def check_schema(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    actual = [{"name": c.name.lower(), "type": c.type, "nullable": c.nullable} for c in conn.columns(dataset)]
    if not actual:
        return Result("error", f"{dataset} was not found or the connection role cannot see it", None, {})
    observed = {"columns": actual}
    expected = params.get("expected")
    if expected is not None:
        problems, notes = _diff(expected, actual, bool(params.get("allowAdditionalColumns", True)))
    else:
        baseline = state.get("baseline")
        if not baseline:
            return Result("pass", f"Baseline captured: {len(actual)} columns", len(actual), observed,
                          {**state, "baseline": actual})
        problems, notes = _diff(baseline, actual, allow_extra=False, compare_nullability=True)
    if problems:
        return Result("fail", "Schema drift: " + "; ".join(problems), len(actual), observed)
    suffix = f" ({'; '.join(notes)})" if notes else ""
    return Result("pass", f"Schema matches ({len(actual)} columns){suffix}", len(actual), observed)


def _scope(params: dict) -> str:
    return f" in the last {params['scanHours']} h" if params.get("scanHours") else ""


def check_not_null(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    total, nulls = conn.row(conn.dialect.null_sql(dataset, params["column"], params.get("scanColumn"),
                                                  params.get("scanHours")))
    total, nulls = int(total or 0), int(nulls or 0)
    pct = (nulls / total * 100) if total else 0.0
    observed = {"rows": total, "nulls": nulls, "nullPct": round(pct, 4)}
    if params.get("scanHours"):
        observed["scanHours"] = params["scanHours"]
    if pct > float(params.get("maxNullPct", 0)):
        return Result("fail", f"{nulls:,} of {total:,} rows{_scope(params)} have NULL {params['column']} "
                      f"({pct:.2f}%)", pct, observed)
    return Result("pass", f"No unexpected NULLs in {params['column']} ({total:,} rows{_scope(params)})", pct, observed)


def check_unique(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    (dupes,) = conn.row(conn.dialect.duplicate_sql(dataset, params["columns"], params.get("scanColumn"),
                                                   params.get("scanHours")))
    dupes = int(dupes or 0)
    key = ", ".join(params["columns"])
    observed = {"duplicates": dupes, **({"scanHours": params["scanHours"]} if params.get("scanHours") else {})}
    if dupes:
        return Result("fail", f"{dupes:,} duplicate row(s) on ({key}){_scope(params)}", dupes, observed)
    return Result("pass", f"({key}) is unique{_scope(params)}", 0, observed)


def check_assertion(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    row = conn.row(params["sql"])
    if len(row) != 1:
        raise ConnectorError("assertion SQL must return exactly one column")
    if row[0] is None:
        return Result("error", "Assertion returned NULL, so the rule could not be evaluated "
                      "(wrap aggregates in COALESCE if an empty input should count as 0)", None, {"value": None})
    try:
        value = float(row[0])
    except (TypeError, ValueError):
        raise ConnectorError("assertion SQL must return a number") from None
    if not math.isfinite(value):
        return Result("error", "Assertion returned a non-finite number", None, {"value": str(value)})
    limit = float(params.get("maxValue", 0))
    observed = {"value": value, "maxValue": limit}
    if value > limit:
        return Result("fail", f"Assertion returned {value:,.0f}; allowed ≤ {limit:,.0f}", value, observed)
    return Result("pass", f"Assertion returned {value:,.0f} (≤ {limit:,.0f})", value, observed)


CHECKS = {"freshness": check_freshness, "volume": check_volume, "schema": check_schema,
          "not_null": check_not_null, "unique": check_unique, "assertion": check_assertion}


def evaluate(conn: Connector, kind: str, dataset: str, params: dict, state: dict | None = None) -> Result:
    try:
        return CHECKS[kind](conn, dataset, params, dict(state or {}))
    except ConnectorError as exc:
        return Result("error", str(exc))
