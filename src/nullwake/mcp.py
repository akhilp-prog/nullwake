"""`nullwake mcp`: a Model Context Protocol server (stdio) so AI agents can ask whether a table is safe to use before
they answer from it.

It runs next to the agent (Claude Desktop, Claude Code, Cursor, an internal agent) and calls a Nullwake server's
health API with a read-only API token:

    NULLWAKE_URL=https://nullwake.example.com NULLWAKE_API_TOKEN=nw_... nullwake mcp

It holds no warehouse credentials, reads no rows and can change nothing: it only relays verdicts and the reasons
behind them. Use a viewer-role token.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

import httpx

from . import __version__

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "Before you answer a question from a data warehouse table, call check_data_health with the table's name. "
    "If safeToUse is false, say that the data may be wrong and why, quoting the reason, before giving any number. "
    "If the verdict is degraded, give the answer with the caveat. Call list_data_issues when asked what data "
    "problems exist right now.")

TOOLS = [
    {"name": "check_data_health",
     "title": "Is this table safe to use?",
     "description": "Whether a data warehouse table can be trusted right now, according to Nullwake's checks "
                    "(freshness, volume, schema, nulls, duplicates, history, late data, business rules). Returns a "
                    "verdict (ok, degraded, unknown, unsafe), safeToUse, and the failing checks with their messages. "
                    "Accepts a contract name, a schema.table name or a bare table name.",
     "inputSchema": {"type": "object", "properties": {"table": {"type": "string",
                     "description": "e.g. fct_orders, analytics.fct_orders or the contract name orders"}},
                     "required": ["table"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    {"name": "list_data_issues",
     "title": "Current data problems",
     "description": "Every table Nullwake watches that is not fully healthy right now, worst first, with reasons.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "openWorldHint": False}},
]


class NullwakeClient:
    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        url, token = (url or "").strip(), (token or "").strip()  # a pasted token often carries a newline or space
        if not url or not token:
            raise ValueError("set NULLWAKE_URL and NULLWAKE_API_TOKEN")
        if any(ch.isspace() or not ch.isprintable() for ch in token):
            raise ValueError("NULLWAKE_API_TOKEN contains spaces or control characters; copy it again")
        self.http = httpx.Client(base_url=url.rstrip("/"), timeout=15.0, transport=transport,
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": f"nullwake-mcp/{__version__}"})

    def health(self) -> dict:
        """The health API's answer. Errors are reported by kind only: an httpx error message can quote request
        headers, and the token must never end up in what the agent sees or logs."""
        try:
            r = self.http.get("/api/v1/health")
        except httpx.TimeoutException:
            raise RuntimeError("Nullwake did not answer in time") from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"could not connect to Nullwake ({exc.__class__.__name__})") from None
        if r.status_code in (401, 403):
            raise RuntimeError("Nullwake refused the API token (expired, revoked or wrong server?)")
        if r.status_code >= 400:
            raise RuntimeError(f"Nullwake answered HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise RuntimeError("Nullwake's answer was not JSON (is NULLWAKE_URL the Nullwake server?)") from None


def _match(tables: list[dict], want: str) -> list[dict]:
    w = want.strip().lower().strip("`\"")
    exact = [t for t in tables if w in (t["name"].lower(), t["dataset"].lower())]
    return exact or [t for t in tables if t["dataset"].lower().split(".")[-1] == w.split(".")[-1]]


def _text(t: dict) -> str:
    lines = [t["summary"], f"verdict: {t['verdict']}; safeToUse: {str(t['safeToUse']).lower()}; table: {t['dataset']}"
             f"; owner: {t['owner'] or 'unknown'}; last checked: {t['lastCheckedAt'] or 'never'}"]
    for r in t["reasons"][:8]:
        since = f" (since {r['since']})" if r.get("since") else ""
        lines.append(f"- {r['check']}: {r['verdict']}{since}: {r['message']}")
    if t.get("url"):
        lines.append(f"details: {t['url']}")
    return "\n".join(lines)


def call_tool(client: NullwakeClient, name: str, args: dict) -> tuple[str, Any, bool]:
    """(text, structured result, is_error)."""
    try:
        data = client.health()
    except RuntimeError as exc:
        why = str(exc)
    except Exception as exc:  # noqa: BLE001 - name the kind only; the text could quote request headers
        why = f"unexpected {exc.__class__.__name__}"
    else:
        why = None
    if why is not None:
        msg = f"Could not reach Nullwake: {why}. Treat the data's health as unknown."
        return msg, {"verdict": "unknown", "safeToUse": False, "error": why}, True
    tables = data.get("tables", [])
    if name == "check_data_health":
        want = str(args.get("table", "")).strip()
        if not want:
            return "Give a table name.", None, True
        found = _match(tables, want)
        if not found:
            return (f"Nullwake has no contract for '{want}', so nothing is known about its health. Treat it as "
                    "unchecked.", {"verdict": "unknown", "safeToUse": False, "tables": []}, False)
        worst = max(found, key=lambda t: ("ok", "degraded", "unknown", "unsafe").index(t["verdict"]))
        result = {"verdict": worst["verdict"], "safeToUse": all(t["safeToUse"] for t in found), "tables": found}
        return "\n\n".join(_text(t) for t in found), result, False
    if name == "list_data_issues":
        bad = sorted((t for t in tables if t["verdict"] != "ok"),
                     key=lambda t: -("ok", "degraded", "unknown", "unsafe").index(t["verdict"]))
        if not bad:
            return f"All {len(tables)} watched tables are passing their checks.", {"tables": []}, False
        return "\n\n".join(_text(t) for t in bad), {"tables": bad}, False
    return f"Unknown tool {name}", None, True


def handle(client: NullwakeClient | None, msg: dict) -> dict | None:
    """One JSON-RPC message in, at most one response out (notifications get none)."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None  # notification (notifications/initialized, cancelled, ...)

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "nullwake", "title": "Nullwake data health", "version": __version__},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        if client is None:
            text, structured, err = "Nullwake is not configured: set NULLWAKE_URL and NULLWAKE_API_TOKEN.", None, True
        else:
            text, structured, err = call_tool(client, params.get("name", ""), params.get("arguments") or {})
        result: dict = {"content": [{"type": "text", "text": text}], "isError": err}
        if structured is not None:
            result["structuredContent"] = structured
        return ok(result)
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, client: NullwakeClient | None = None) -> int:
    if client is None:
        try:
            client = NullwakeClient(os.environ.get("NULLWAKE_URL", ""), os.environ.get("NULLWAKE_API_TOKEN", ""))
        except ValueError as exc:
            print(f"nullwake mcp: {exc}", file=sys.stderr)
            client = None  # still answer initialize/tools/list, so the agent can show what is missing
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(client, msg) if isinstance(msg, dict) else \
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        if reply is not None:
            stdout.write(json.dumps(reply, default=str) + "\n")
            stdout.flush()
    return 0
