"""Check evaluation. Each check returns a Result; no warehouse rows are retained, only aggregates."""
from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .connectors import Connector, ConnectorError

KINDS = ("freshness", "volume", "schema", "not_null", "unique", "assertion", "history", "late_arrivals")
HOUR = 3600


def _clock() -> float:
    """Current time; tests replace it."""
    return time.time()


def _utc(epoch: float, fmt: str) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(fmt)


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
        where = _localize(conn, dataset, params, direction, observed)
        return Result("fail", f"{label}, {direction} the expected {low:,.0f}–{high:,.0f} (median {median:,.0f}{basis})"
                      f"{where}", current, observed)
    return Result("pass", f"{label}, within {low:,.0f}–{high:,.0f}{basis}", current, observed)


def _localize(conn: Connector, dataset: str, params: dict, direction: str, observed: dict) -> str:
    """Where in the window a volume gap sits. Splits the latest window and each earlier one into slices (hours, or
    10 minutes for a one-hour window), compares each slice with the median of the same slice in earlier windows, and
    names the shortest stretch that accounts for at least 75% of the gap. One extra aggregate query, run only when the
    check has already failed; if it cannot run, the failure is reported without it."""
    hours, windows = int(params.get("windowHours", 24)), int(params.get("lookbackWindows", 7))
    step = (COMPARE_STEP_HOURS.get(params.get("compareTo", "previousWindows")) or hours) * HOUR
    w = hours * HOUR
    n = min(hours, 24) if hours > 1 else 6
    size = w // n
    d = conn.dialect
    buckets = [(d.ago(step * i + w - j * size), d.ago(step * i + w - (j + 1) * size))
               for i in range(windows + 1) for j in range(n)]
    try:
        row = conn.row(d.bucket_sql(dataset, params["column"], buckets, (d.ago(step * windows + w), d.ago(0))))
    except ConnectorError:
        return ""
    vals = [int(v or 0) for v in row]
    cur = vals[:n]
    expected = [statistics.median(vals[i * n + j] for i in range(1, windows + 1)) for j in range(n)]
    sign = 1 if direction == "below" else -1
    gaps = [max(sign * (e - c), 0.0) for e, c in zip(expected, cur)]
    total = sum(gaps)
    if total <= 0:
        return ""
    best = None
    for a in range(n):
        acc = 0.0
        for b in range(a, n):
            acc += gaps[b]
            if acc >= 0.75 * total:
                if best is None or (b - a, -acc) < (best[1] - best[0], -best[2]):
                    best = (a, b, acc)
                break
    a, b, acc = best
    if (b - a + 1) * 2 > n:  # more than half the window: nothing to point at
        return "; the gap is spread across the whole window"
    end = _clock()
    start, stop = end - w + a * size, end - w + (b + 1) * size
    fmt = "%H:%M" if hours <= 24 else "%d %b %H:%M"
    rows, usual = sum(cur[a:b + 1]), sum(expected[a:b + 1])
    observed["localized"] = {"from": _utc(start, "%Y-%m-%dT%H:%M:%SZ"), "to": _utc(stop, "%Y-%m-%dT%H:%M:%SZ"),
                             "share": round(acc / total, 3), "rows": rows, "usual": usual}
    what = "shortfall" if direction == "below" else "excess"
    return (f". {acc / total:.0%} of the {what} is between {_utc(start, fmt)} and {_utc(stop, fmt)} UTC "
            f"({rows:,} rows; usually about {usual:,.0f})")


def check_history(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    """Remembers each settled clock hour's row count and fails when one changes later: a backfill that rewrote a past
    day, a delete, a replay that duplicated an hour. Hours younger than settleHours are still loading and only
    recorded once they settle. The remembered counts live in the check's state; data restored to what was first
    seen, or "Accept current counts", ends the failure."""
    hours, settle = int(params.get("hours", 48)), int(params.get("settleHours", 2))
    tolerance = float(params.get("tolerancePct", 0))
    d = conn.dialect
    now = _clock()
    anchor = int(now // HOUR * HOUR)  # start of the current, incomplete hour
    starts = [anchor - k * HOUR for k in range(hours, 0, -1)]
    row = conn.row(d.bucket_sql(dataset, params["column"], [(d.at(t), d.at(t + HOUR)) for t in starts],
                                (d.at(starts[0]), d.at(anchor))))
    counts = {str(t): int(v or 0) for t, v in zip(starts, row)}
    settled = [t for t in starts if t + HOUR + settle * HOUR <= now]  # ended at least settleHours ago
    known = state.get("hours") or {}
    remembered, changes = {}, []
    for t in settled:
        key, now_n = str(t), counts[str(t)]
        if key in known:
            before = int(known[key])
            remembered[key] = before
            if now_n != before and abs(now_n - before) > before * tolerance / 100:
                changes.append((t, before, now_n))
        else:
            remembered[key] = now_n
    observed = {"settledHours": len(settled), "changedHours": len(changes),
                "counts": {str(t): counts[str(t)] for t in settled}}
    new_state = {**state, "hours": remembered}
    if not changes:
        new = len(settled) - sum(1 for t in settled if str(t) in known)
        note = f"; {new} newly settled hour(s) recorded" if new and len(known) else ""
        if not known:
            return Result("pass", f"Recorded row counts for {len(settled)} settled hours; watching them for changes",
                          0, observed, new_state)
        return Result("pass", f"No change in {len(settled)} settled hours (last {hours} h){note}", 0, observed, new_state)
    changes.sort(key=lambda c: -abs(c[2] - c[1]))
    parts = []
    for t, before, now_n in changes[:3]:
        pct = f" ({(now_n - before) / before:+.1%})" if before else ""
        parts.append(f"{_utc(t, '%d %b %H:00')} UTC had {before:,} rows when it settled, now {now_n:,}{pct}")
    more = f"; and {len(changes) - 3} more hour(s)" if len(changes) > 3 else ""
    observed["changes"] = [{"hour": _utc(t, "%Y-%m-%dT%H:00:00Z"), "before": b, "now": a} for t, b, a in changes]
    moved = sum(abs(a - b) for _, b, a in changes)
    return Result("fail", f"Past data changed in {len(changes)} settled hour(s): {'; '.join(parts)}{more}",
                  moved, observed, new_state)


def check_late_arrivals(conn: Connector, dataset: str, params: dict, state: dict) -> Result:
    """Rows that arrive long after the moment they describe. A freshness check sees the newest load and is happy;
    meanwhile records for earlier hours keep trickling in, so reports read before they arrived were incomplete."""
    hours, max_lag = int(params.get("hours", 24)), int(params["maxLagMinutes"])
    rows, late, worst = conn.row(conn.dialect.lateness_sql(dataset, params["eventColumn"], params["loadedColumn"],
                                                           max_lag * 60, hours))
    rows, late = int(rows or 0), int(late or 0)
    worst_min = _num(worst) / 60 if worst is not None and math.isfinite(_num(worst)) else None
    pct = late / rows * 100 if rows else 0.0
    limit = float(params.get("maxLatePct", 1.0))
    observed = {"rows": rows, "late": late, "latePct": round(pct, 3), "maxLagMinutes": max_lag, "hours": hours,
                **({"worstLagMinutes": round(worst_min, 1)} if worst_min is not None else {})}
    if not rows:
        return Result("pass", f"No rows loaded in the last {hours} h", 0.0, observed)
    worst_txt = f"; the latest was {human_minutes(worst_min)} behind" if worst_min and worst_min > max_lag else ""
    summary = (f"{late:,} of {rows:,} rows loaded in the last {hours} h arrived more than "
               f"{human_minutes(max_lag)} after their {params['eventColumn']} ({pct:.2f}%)")
    if pct > limit:
        return Result("fail", f"{summary}{worst_txt}; allowed {limit:g}%", pct, observed)
    return Result("pass", f"{summary}, within {limit:g}%", pct, observed)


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
          "not_null": check_not_null, "unique": check_unique, "assertion": check_assertion,
          "history": check_history,
          "late_arrivals": check_late_arrivals}


def evaluate(conn: Connector, kind: str, dataset: str, params: dict, state: dict | None = None) -> Result:
    try:
        return CHECKS[kind](conn, dataset, params, dict(state or {}))
    except ConnectorError as exc:
        return Result("error", str(exc))
