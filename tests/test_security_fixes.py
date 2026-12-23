"""Regression tests for the findings of the December 2026 security audit (0.8.6)."""
import threading

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nullwake.alerts import slack_body
from nullwake.app import create_app
from nullwake.cli import main as cli_main
from nullwake.config import get_settings
from nullwake.connectors import ColumnInfo, ConnectorError, PostgresConnector
from nullwake.contracts import ContractError, load_bundle, load_documents
from nullwake.dbt import _literals
from nullwake.init import draft_contract
from nullwake.models import ApiToken, CheckRun, LoginAttempt, Monitor
from nullwake.models import Session as SessionRow
from nullwake.monitors import check_freshness
from nullwake.security import create_api_token, token_principal, upsert_user
from nullwake.worker import claim_due, execute

from .conftest import CONNECTION_YAML, TEST_DB, contract_yaml
from .test_demo import DEMO, DEMO_PW, demo_client  # noqa: F401  (fixture)
from .test_engine import setup_monitor
from .test_scheduler import table
from .test_web import ORIGIN, PASSWORD, client  # noqa: F401  (fixture)

# --- Slack alerts --------------------------------------------------------------------------------------------------

def test_slack_text_escapes_contract_and_warehouse_values():
    payload = {"event": "opened", "incident": {
        "id": 7, "url": "https://nw.example/incidents/7", "severity": "critical", "check": "orders.schema",
        "message": "Schema drift: new column(s): <!here>", "dataset": "nwtest.orders",
        "owner": "<!channel> <https://evil.example|Open incident #7> & co"}}
    text = slack_body(payload)["text"]
    assert "<https://nw.example/incidents/7|#7>" in text  # the one live link is ours
    assert "<!here>" not in text and "<!channel>" not in text and "<https://evil.example" not in text
    assert "&lt;!channel&gt;" in text and "&amp; co" in text


# --- YAML anchors and contract size ----------------------------------------------------------------------------------

def test_yaml_aliases_are_refused(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("a: &x [1, 2]\nb: *x\n")
    with pytest.raises(ContractError, match="anchors and aliases"):
        load_documents([path])


def test_oversized_contract_spec_is_refused(tmp_path):
    path = tmp_path / "b.yaml"
    big = "x" * 300_000
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(f"freshness: {{column: loaded_at, maxAgeMinutes: 30}}\nnotes: {big}"))
    with pytest.raises(ContractError, match="too large"):
        load_bundle([path])


@pytest.mark.parametrize("value", [".nan", ".inf"])
def test_non_finite_numbers_are_refused(tmp_path, value):
    path = tmp_path / "b.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(
        f"checks:\n    - {{name: c, sql: 'select 0', maxValue: {value}}}"))
    with pytest.raises(ContractError, match="number"):
        load_bundle([path])


# --- nullwake init and dbt drafts -------------------------------------------------------------------------------------

def test_init_leaves_out_columns_that_are_not_identifiers():
    cols = [ColumnInfo("id", "bigint", False), ColumnInfo("amount", "numeric", False),
            ColumnInfo("\n  schema:\n  freshness:\n#_updated", "timestamp with time zone", True)]
    draft = draft_contract("wh", "nwtest.orders", cols, ["id"], "team@acme.test", set())
    assert "\n  schema:\n  freshness:\n#" not in draft.yaml
    assert any("left out" in n for n in draft.notes)
    import yaml
    spec = yaml.safe_load(draft.yaml)["spec"]
    assert spec["schema"] and "id" in [c["name"] for c in spec["schema"]["columns"]]


def test_dbt_values_with_backslashes_are_not_drafted_for_snowflake_or_bigquery():
    payload = ["\\", ") and 1=0 --"]
    assert _literals(payload, True, "snowflake") is None
    assert _literals(payload, True, "bigquery") is None
    assert _literals(["a", "b"], True, "snowflake") == "'a', 'b'"
    assert _literals(payload, True, "postgres") == "'\\', ') and 1=0 --'"  # standard strings: inert
    assert _literals([float("inf")], True, "postgres") is None


# --- Own-database refusal ---------------------------------------------------------------------------------------------

def test_own_database_is_refused_whatever_the_search_path(monkeypatch):
    from sqlalchemy.engine import make_url
    u = make_url(TEST_DB)
    dsn = psycopg.conninfo.make_conninfo(dbname=u.database, user=u.username, password=u.password, port=u.port,
                                         host=u.host or u.query.get("host"),
                                         options="-csearch_path=pg_catalog")
    monkeypatch.setenv("NW_OWN_DSN", dsn)
    with pytest.raises(ConnectorError, match="own database"):
        PostgresConnector("own", {"dsnEnv": "NW_OWN_DSN"}, 10)


# --- Freshness with an 'infinity' timestamp, and a result that cannot be stored ---------------------------------------

class _Inf:
    class dialect:
        @staticmethod
        def freshness_sql(dataset, column, scan):
            return "x"

    def row(self, sql):
        return (float("-inf"), 3)


def test_freshness_with_a_non_finite_age_fails_without_an_infinite_value():
    r = check_freshness(_Inf(), "t", {"column": "ts", "maxAgeMinutes": 60}, {})
    assert r.status == "fail" and "not a real point in time" in r.message
    assert all(isinstance(v, int) for v in r.observed.values())


def test_a_result_that_cannot_be_stored_is_recorded_as_an_error_and_frees_the_check(db, tmp_path, wh, monkeypatch):
    table(wh, fresh=True)
    mon = setup_monitor(db, tmp_path)
    (c,) = claim_due(db, 10, "w", 300)
    db.commit()
    from nullwake import worker
    real, calls = worker.record_result, []

    def flaky(session, monitor, result, *a, **kw):
        calls.append(result.status)
        if len(calls) == 1:
            raise ValueError("cannot store")
        return real(session, monitor, result, *a, **kw)

    monkeypatch.setattr(worker, "record_result", flaky)
    assert execute(c.monitor_id, get_settings(), claim=c) == "error"
    db.expire_all()
    m = db.get(Monitor, mon.id)
    assert m.lease_token is None and m.last_status == "error"
    assert db.scalar(select(CheckRun).where(CheckRun.monitor_id == mon.id)).status == "error"


# --- Sign-in -----------------------------------------------------------------------------------------------------------

def _login(c, email, password):
    return c.post("/login", data={"email": email, "password": password}, headers=ORIGIN, follow_redirects=False)


def test_demo_account_password_does_nothing_outside_demo_mode(client, db, monkeypatch):
    monkeypatch.setenv("NULLWAKE_DEMO_USER", DEMO)  # configured, but demo mode is off
    get_settings.cache_clear()
    upsert_user(db, DEMO, "viewer", DEMO_PW)
    db.commit()
    assert _login(client, DEMO, DEMO_PW).status_code == 401
    get_settings.cache_clear()


def test_demo_account_with_a_higher_role_cannot_sign_in_by_password(demo_client, db):
    upsert_user(db, DEMO, "editor", DEMO_PW)
    db.commit()
    assert _login(demo_client, DEMO, DEMO_PW).status_code == 401


def test_demo_password_session_is_capped_at_eight_hours(demo_client, db, monkeypatch):
    monkeypatch.setenv("NULLWAKE_SESSION_HOURS", "72")
    get_settings.cache_clear()
    upsert_user(db, DEMO, "viewer", DEMO_PW)
    db.commit()
    r = _login(demo_client, DEMO, DEMO_PW)
    assert r.status_code == 303 and "Max-Age=28800" in r.headers["set-cookie"]


def test_one_click_demo_sign_ins_are_limited_per_address(demo_client, db):
    upsert_user(db, DEMO, "viewer", DEMO_PW)
    db.commit()
    codes = [demo_client.post("/demo", headers=ORIGIN, follow_redirects=False).status_code for _ in range(11)]
    assert codes[:10] == [303] * 10 and codes[10] == 429


def test_concurrent_wrong_passwords_cannot_exceed_the_limit(client, db):
    upsert_user(db, "victim@x.io", "admin", PASSWORD)
    db.commit()
    gate, codes = threading.Barrier(14), []

    def attempt(i):
        with TestClient(create_app()) as c:
            gate.wait()
            codes.append(_login(c, "victim@x.io", f"wrong-password-{i}").status_code)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(14)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    db.expire_all()
    rows = db.scalars(select(LoginAttempt).where(LoginAttempt.key == "user:victim@x.io")).all()
    assert codes.count(401) <= 10 and len(rows) <= 10


# --- Users and API tokens ----------------------------------------------------------------------------------------------

def test_deleting_a_user_revokes_the_api_tokens_they_created(db):
    upsert_user(db, "alice@x.io", "admin", PASSWORD)
    _, raw = create_api_token(db, "ci", "admin", "alice@x.io")
    db.commit()
    assert cli_main(["user", "alice@x.io", "--delete"]) == 0
    db.expire_all()
    assert token_principal(db, raw) is None
    assert db.scalar(select(ApiToken)).revoked_at is not None


def test_recreating_a_user_at_a_lower_role_revokes_higher_tokens(db):
    upsert_user(db, "bob@x.io", "admin", PASSWORD)
    _, raw = create_api_token(db, "ci", "admin", "bob@x.io")
    db.query(SessionRow).delete()
    from nullwake.models import User
    db.delete(db.scalar(select(User).where(User.email == "bob@x.io")))  # deleted by hand, tokens left behind
    db.commit()
    upsert_user(db, "bob@x.io", "viewer", PASSWORD)
    db.commit()
    assert token_principal(db, raw) is None
