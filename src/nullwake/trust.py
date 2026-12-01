"""Is this data safe to use right now? One verdict per contract, for people (a dashboard badge) and for programs
(the health API and the MCP server that AI agents call before they answer from a table).

Verdicts, from best to worst:
  ok        every check passed on its last run, and ran recently
  degraded  a warning-severity check is failing: usable, with a caveat
  unknown   a check has not run yet, cannot run (execution error) or has not run for a while: nobody can vouch
  unsafe    a critical check is failing: do not use without reading the reasons
Nothing here reads the warehouse; it summarises the checks' latest results.
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta
from html import escape

from .models import Contract, Incident, Monitor, utcnow

ORDER = ("ok", "degraded", "unknown", "unsafe")
SAFE = {"ok", "degraded"}
LABEL = {"ok": "OK", "degraded": "degraded", "unknown": "unknown", "unsafe": "data issue"}
COLOR = {"ok": "#1a7f37", "degraded": "#9a6700", "unknown": "#57606a", "unsafe": "#cf222e"}
STALE_GRACE = timedelta(minutes=5)


def _stale(m: Monitor, now) -> bool:
    return m.last_run_at is not None and now - m.last_run_at > timedelta(seconds=3 * m.interval_seconds) + STALE_GRACE


def _level(m: Monitor, now) -> tuple[str, str]:
    """The verdict one check contributes, and why."""
    if m.last_status == "fail":
        return ("unsafe" if m.severity == "critical" else "degraded"), m.last_message or "failing"
    if m.last_status == "error":
        return "unknown", f"cannot run: {m.last_message or 'execution error'}"
    if m.last_status is None or m.last_run_at is None:
        return "unknown", "not checked yet"
    if _stale(m, now):
        minutes = int((now - m.last_run_at).total_seconds() // 60)
        return "unknown", f"last checked {minutes} min ago (expected every {m.interval_seconds // 60} min)"
    return "ok", m.last_message or "passed"


def contract_health(c: Contract, incidents: dict[int, Incident], public_url: str = "") -> dict:
    now = utcnow()
    monitors = [m for m in c.active_monitors if m.enabled]
    verdict, reasons, last = "ok", [], None
    for m in monitors:
        level, why = _level(m, now)
        if m.last_run_at and (last is None or m.last_run_at > last):
            last = m.last_run_at
        if level == "ok":
            continue
        verdict = max(verdict, level, key=ORDER.index)
        inc = incidents.get(m.id)
        reasons.append({"check": m.name, "kind": m.kind, "severity": m.severity, "verdict": level, "message": why,
                        "since": inc.opened_at if inc else None, "incidentId": inc.id if inc else None})
    if not monitors:
        verdict = "unknown"
        reasons.append({"check": None, "kind": None, "severity": None, "verdict": "unknown",
                        "message": "no enabled checks", "since": None, "incidentId": None})
    reasons.sort(key=lambda r: -ORDER.index(r["verdict"]))
    return {"name": c.name, "dataset": c.dataset, "owner": c.owner, "verdict": verdict, "safeToUse": verdict in SAFE,
            "summary": summary(c.name, verdict, reasons), "lastCheckedAt": last, "checks": len(monitors),
            "reasons": reasons, "url": f"{public_url.rstrip('/')}/contracts/{c.name}" if public_url else None}


def summary(name: str, verdict: str, reasons: list[dict]) -> str:
    if verdict == "ok":
        return f"{name}: all checks passing"
    top = reasons[0]
    more = f" (+{len(reasons) - 1} more)" if len(reasons) > 1 else ""
    what = {"unsafe": "do not rely on it", "degraded": "usable with care", "unknown": "cannot vouch for it"}[verdict]
    return f"{name}: {LABEL[verdict]}, {what}. {top['check'] or 'contract'}: {top['message']}{more}"


# --- Dashboard badge ----------------------------------------------------------------------------------------------
# A badge is an image a BI tool loads without signing in, so its URL carries a per-contract signature instead of a
# token: it can show one contract's verdict and nothing else, and cannot be turned into API access. Badges are off
# unless NULLWAKE_BADGE_KEY is set (32+ characters).

def badge_signature(key: str, name: str) -> str:
    return hmac.new(key.encode(), f"badge:v1:{name}".encode(), hashlib.sha256).hexdigest()[:32]


def badge_ok(key: str, name: str, signature: str) -> bool:
    return len(key) >= 32 and hmac.compare_digest(badge_signature(key, name), signature or "")


def _width(text: str) -> int:
    return 10 + int(len(text) * 6.6)


def badge_svg(name: str, verdict: str) -> str:
    left, right = f"data · {name}", LABEL[verdict]
    lw, rw = _width(left), _width(right)
    total = lw + rw
    left, right = escape(left), escape(right)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="20" role="img" '
            f'aria-label="{left}: {right}"><title>{left}: {right}</title>'
            f'<rect width="{lw}" height="20" rx="3" fill="#24292f"/>'
            f'<rect x="{lw}" width="{rw}" height="20" rx="3" fill="{COLOR[verdict]}"/>'
            f'<rect x="{lw}" width="4" height="20" fill="{COLOR[verdict]}"/>'
            f'<g fill="#fff" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11">'
            f'<text x="{lw / 2}" y="14" text-anchor="middle">{left}</text>'
            f'<text x="{lw + rw / 2}" y="14" text-anchor="middle">{right}</text></g></svg>')
