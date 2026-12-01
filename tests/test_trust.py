"""0.10.0: "is this data safe to use?" for dashboards (badge), programs (health API) and AI agents (MCP)."""
import io
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from nullwake import engine
from nullwake.app import create_app
from nullwake.config import get_settings
from nullwake.contracts import load_bundle
from nullwake.mcp import NullwakeClient, handle, serve
from nullwake.models import Monitor, utcnow
from nullwake.monitors import Result
from nullwake.security import create_api_token, upsert_user
from nullwake.trust import badge_signature

from .conftest import CONNECTION_YAML, contract_yaml
from .test_web import PASSWORD, login

KEY = "k" * 40
BODY = """freshness: {column: loaded_at, maxAgeMinutes: 30}
volume: {column: loaded_at, windowHours: 1}"""


def setup(db, tmp_path):
    path = tmp_path / "b.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(BODY))
    engine.apply_bundle(db, load_bundle([path]), "t")
    db.commit()
    mons = {m.kind: m for m in db.scalars(select(Monitor))}
    return mons["freshness"], mons["volume"]  # critical, warning


def run(db, mon, status, msg="m", ago=0):
    engine.record_result(db, mon, Result(status, msg), 1, utcnow() - timedelta(minutes=ago))
    if ago:
        db.execute(update(Monitor).where(Monitor.id == mon.id).values(last_run_at=utcnow() - timedelta(minutes=ago)))
    db.commit()


@pytest.fixture
def api(db):
    _, raw = create_api_token(db, "agent", "viewer", "t")
    db.commit()
    with TestClient(create_app(), headers={"Authorization": f"Bearer {raw}"}) as c:
        yield c


def verdict(api):
    return api.get("/api/v1/health/orders").json()


def test_verdicts_follow_the_checks(db, tmp_path, api):
    fresh, vol = setup(db, tmp_path)
    assert verdict(api)["verdict"] == "unknown"  # nothing has run yet: nobody can vouch for it
    run(db, fresh, "pass"), run(db, vol, "pass")
    ok = verdict(api)
    assert ok["verdict"] == "ok" and ok["safeToUse"] is True and ok["reasons"] == []
    assert ok["summary"] == "orders: all checks passing" and ok["url"].endswith("/contracts/orders")

    run(db, vol, "fail", "120 rows in the last 1h, below the expected 400–600")  # warning severity
    d = verdict(api)
    assert d["verdict"] == "degraded" and d["safeToUse"] is True
    assert d["summary"].startswith("orders: degraded, usable with care. orders.volume: 120 rows")

    run(db, fresh, "fail", "Data is 3.2 h old; contract allows 30 min")  # critical
    u = verdict(api)
    assert u["verdict"] == "unsafe" and u["safeToUse"] is False
    assert [r["check"] for r in u["reasons"]] == ["orders.freshness", "orders.volume"]  # worst first
    assert u["reasons"][0]["incidentId"] is not None and u["reasons"][0]["since"]
    assert "(+1 more)" in u["summary"]


def test_errors_and_stale_checks_are_unknown(db, tmp_path, api):
    fresh, vol = setup(db, tmp_path)
    run(db, fresh, "pass"), run(db, vol, "error", "warehouse unreachable")
    r = verdict(api)
    assert r["verdict"] == "unknown" and r["safeToUse"] is False and "cannot run" in r["reasons"][0]["message"]
    run(db, vol, "pass", ago=4 * 15 + 10)  # interval 15 min: 3 intervals + grace have passed
    r = verdict(api)
    assert r["verdict"] == "unknown" and "last checked" in r["reasons"][0]["message"]


def test_health_list_filters_by_table_and_needs_a_token(db, tmp_path, api):
    fresh, vol = setup(db, tmp_path)
    run(db, fresh, "pass"), run(db, vol, "pass")
    body = api.get("/api/v1/health", params={"dataset": "ORDERS"}).json()
    assert body["verdict"] == "ok" and [t["name"] for t in body["tables"]] == ["orders"]
    assert api.get("/api/v1/health", params={"dataset": "nwtest.orders"}).json()["tables"]
    none = api.get("/api/v1/health", params={"dataset": "nope"}).json()
    assert none["tables"] == [] and none["safeToUse"] is False and none["verdict"] == "unknown"
    assert api.get("/api/v1/health/nope").status_code == 404
    with TestClient(create_app()) as anon:
        assert anon.get("/api/v1/health").status_code == 401


@pytest.fixture
def badges(monkeypatch):
    monkeypatch.setenv("NULLWAKE_BADGE_KEY", KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_badge_shows_the_verdict_only_with_a_signed_link(db, tmp_path, badges):
    fresh, vol = setup(db, tmp_path)
    run(db, fresh, "fail", "Data is 3.2 h old"), run(db, vol, "pass")
    sig = badge_signature(KEY, "orders")
    with TestClient(create_app()) as anon:  # no sign-in: a BI tool loads it as an image
        r = anon.get(f"/badge/orders.svg?k={sig}")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        assert "data issue" in r.text and "3.2 h" not in r.text  # the verdict, never the details
        assert "no-cache" in r.headers["cache-control"] and "<script" not in r.text
        assert anon.get("/badge/orders.svg?k=" + "0" * 32).status_code == 404
        assert anon.get("/badge/orders.svg").status_code == 404
        assert anon.get(f"/badge/other.svg?k={badge_signature(KEY, 'other')}").status_code == 404
    run(db, fresh, "pass")
    with TestClient(create_app()) as anon:
        assert ">OK<" in anon.get(f"/badge/orders.svg?k={sig}").text


def test_badges_are_off_without_a_key(db, tmp_path, monkeypatch):
    monkeypatch.setenv("NULLWAKE_BADGE_KEY", "short")
    get_settings.cache_clear()
    setup(db, tmp_path)
    with TestClient(create_app()) as anon:
        assert anon.get(f"/badge/orders.svg?k={badge_signature('short', 'orders')}").status_code == 404
    get_settings.cache_clear()


def test_editors_get_the_badge_link_on_the_contract_page(db, tmp_path, badges):
    setup(db, tmp_path)
    upsert_user(db, "editor@x.io", "editor", PASSWORD)
    upsert_user(db, "viewer@x.io", "viewer", PASSWORD)
    db.commit()
    with TestClient(create_app()) as c:
        login(c, "editor@x.io")
        assert f"/badge/orders.svg?k={badge_signature(KEY, 'orders')}" in c.get("/contracts/orders").text
    with TestClient(create_app()) as c:
        login(c, "viewer@x.io")
        assert "Dashboard badge" not in c.get("/contracts/orders").text


# --- MCP ------------------------------------------------------------------------------------------------------------

def rpc(client, method, params=None, mid=1):
    return handle(client, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def test_mcp_handshake_and_tool_list():
    init = rpc(None, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}})["result"]
    assert init["protocolVersion"] == "2025-06-18" and init["capabilities"] == {"tools": {"listChanged": False}}
    assert "check_data_health" in init["instructions"]
    assert rpc(None, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-11-25"
    assert handle(None, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = rpc(None, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["check_data_health", "list_data_issues"]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    assert rpc(None, "nope")["error"]["code"] == -32601
    unconfigured = rpc(None, "tools/call", {"name": "check_data_health", "arguments": {"table": "x"}})["result"]
    assert unconfigured["isError"] is True and "NULLWAKE_URL" in unconfigured["content"][0]["text"]


def test_mcp_answers_from_a_real_nullwake_server(db, tmp_path, api):
    fresh, vol = setup(db, tmp_path)
    run(db, fresh, "fail", "Data is 3.2 h old; contract allows 30 min"), run(db, vol, "pass")
    client = NullwakeClient("http://testserver", "unused")
    client.http = api  # TestClient is an httpx.Client: the MCP server talks to the app in-process
    res = rpc(client, "tools/call", {"name": "check_data_health", "arguments": {"table": "fct_orders"}})["result"]
    assert res["isError"] is False and "no contract for 'fct_orders'" in res["content"][0]["text"]
    res = rpc(client, "tools/call", {"name": "check_data_health", "arguments": {"table": "nwtest.orders"}})["result"]
    text = res["content"][0]["text"]
    assert res["structuredContent"]["safeToUse"] is False and res["structuredContent"]["verdict"] == "unsafe"
    assert text.startswith("orders: data issue, do not rely on it.") and "Data is 3.2 h old" in text
    issues = rpc(client, "tools/call", {"name": "list_data_issues"})["result"]
    assert [t["name"] for t in issues["structuredContent"]["tables"]] == ["orders"]
    run(db, fresh, "pass")
    calm = rpc(client, "tools/call", {"name": "list_data_issues"})["result"]
    assert calm["content"][0]["text"] == "All 1 watched tables are passing their checks."


def test_mcp_reports_a_refused_token_as_unknown_not_healthy():
    def refuse(request):
        return httpx.Response(401, json={"detail": "invalid token"})

    client = NullwakeClient("http://nw.test", "nw_bad", transport=httpx.MockTransport(refuse))
    res = rpc(client, "tools/call", {"name": "check_data_health", "arguments": {"table": "orders"}})["result"]
    assert res["isError"] is True and res["structuredContent"]["safeToUse"] is False
    assert "refused the API token" in res["content"][0]["text"]


def test_mcp_stdio_loop():
    lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
             json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), "not json", "",
             json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]
    out = io.StringIO()

    def empty(request):
        return httpx.Response(200, json={"tables": []})

    serve(io.StringIO("\n".join(lines) + "\n"), out,
          client=NullwakeClient("http://nw.test", "t", transport=httpx.MockTransport(empty)))
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, None, 2] and replies[1]["error"]["code"] == -32700


def test_mcp_never_repeats_the_token_in_errors():
    secret = "nw_abcd1234_SECRETSECRETSECRET"

    def boom(request):
        raise httpx.ConnectError(f"failed sending header Authorization: Bearer {secret}")

    client = NullwakeClient("http://nw.test", secret + " \n", transport=httpx.MockTransport(boom))  # trailing space trimmed
    assert client.http.headers["authorization"] == f"Bearer {secret}"
    res = rpc(client, "tools/call", {"name": "list_data_issues"})["result"]
    assert res["isError"] is True and secret not in json.dumps(res) and "ConnectError" in res["content"][0]["text"]
    with pytest.raises(ValueError, match="spaces or control characters"):
        NullwakeClient("http://nw.test", "nw_a b")
