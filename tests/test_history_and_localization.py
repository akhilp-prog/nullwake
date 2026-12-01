"""0.9.0: history checks notice when already-checked hours change; failed volume checks say where the gap is."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import nullwake.monitors as monitors
from nullwake import engine
from nullwake.contracts import ContractError, load_bundle
from nullwake.config import get_settings
from nullwake.models import CheckRun, Monitor
from nullwake.monitors import evaluate
from nullwake.worker import execute

from .conftest import CONNECTION_YAML, contract_yaml
from .test_monitors import VOL, make_orders

T0 = 1_796_000_000 // 3600 * 3600 + 25 * 60  # a fixed "now": 25 minutes past an hour
H = {"column": "created_at", "hours": 12, "settleHours": 2, "tolerancePct": 0}


def at(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, timezone.utc)


def load_hours(wh, per_hour: dict[int, int]):
    """per_hour[k] = rows created k hours before the current (incomplete) hour started."""
    wh.execute("CREATE TABLE IF NOT EXISTS nwtest.events (id bigserial, created_at timestamptz)")
    anchor = T0 // 3600 * 3600
    rows = [(at(anchor - k * 3600 + (j + 1) * 3600 / (n + 1)),) for k, n in per_hour.items() for j in range(n)]
    with wh.cursor() as cur:
        cur.executemany("INSERT INTO nwtest.events (created_at) VALUES (%s)", rows)


@pytest.fixture
def frozen(monkeypatch):
    clock = {"now": float(T0)}
    monkeypatch.setattr(monitors, "_clock", lambda: clock["now"])
    return clock


def test_history_records_then_catches_a_changed_past_hour(wh, pg, frozen):
    load_hours(wh, {k: 10 for k in range(1, 13)})
    first = evaluate(pg, "history", "nwtest.events", H)
    # complete hours 1..12 ago; an hour is settled once it ended 2 h ago -> hours 2..12 ago
    assert first.status == "pass" and "Recorded row counts for 10 settled hours" in first.message
    assert len(first.state["hours"]) == 10

    same = evaluate(pg, "history", "nwtest.events", H, first.state)
    assert same.status == "pass" and "No change in 10 settled hours" in same.message

    # a "backfill" deletes 4 rows from the hour that started 5 h before the current hour
    anchor = T0 // 3600 * 3600
    wh.execute("DELETE FROM nwtest.events WHERE id IN (SELECT id FROM nwtest.events WHERE created_at >= %s "
               "AND created_at < %s LIMIT 4)", (at(anchor - 5 * 3600), at(anchor - 4 * 3600)))
    changed = evaluate(pg, "history", "nwtest.events", H, same.state)
    label = at(anchor - 5 * 3600).strftime("%d %b %H:00")
    assert changed.status == "fail", changed.message
    assert f"{label} UTC had 10 rows when it settled, now 6 (-40.0%)" in changed.message
    assert changed.value == 4 and changed.observed["changedHours"] == 1

    still = evaluate(pg, "history", "nwtest.events", H, changed.state)  # keeps failing while the data differs
    assert still.status == "fail"

    load_hours(wh, {5: 4})  # restored: back to what was first seen
    assert evaluate(pg, "history", "nwtest.events", H, still.state).status == "pass"


def test_history_ignores_hours_still_loading_and_respects_tolerance(wh, pg, frozen):
    load_hours(wh, {k: 100 for k in range(1, 13)})
    base = evaluate(pg, "history", "nwtest.events", H)
    load_hours(wh, {1: 50})  # the last complete hour is still loading: not settled, not a change
    assert evaluate(pg, "history", "nwtest.events", H, base.state).status == "pass"
    load_hours(wh, {6: 1})  # +1% on a settled hour
    assert evaluate(pg, "history", "nwtest.events", H, base.state).status == "fail"
    assert evaluate(pg, "history", "nwtest.events", {**H, "tolerancePct": 2}, base.state).status == "pass"


def test_history_forgets_hours_that_leave_the_window(wh, pg, frozen):
    load_hours(wh, {k: 10 for k in range(1, 13)})
    base = evaluate(pg, "history", "nwtest.events", H)
    frozen["now"] += 3 * 3600
    later = evaluate(pg, "history", "nwtest.events", H, base.state)
    assert later.status == "pass"
    oldest = min(int(k) for k in later.state["hours"])
    assert oldest >= T0 // 3600 * 3600 + 3 * 3600 - 12 * 3600


def test_accepting_current_counts_ends_the_failure(db, tmp_path, wh, frozen):
    load_hours(wh, {k: 10 for k in range(1, 13)})
    path = tmp_path / "events.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml("history: {column: created_at, hours: 12}",
                                                            name="events", dataset="nwtest.events"))
    engine.apply_bundle(db, load_bundle([path]), "t")
    db.commit()
    mon_id = db.scalar(select(Monitor.id).where(Monitor.kind == "history"))
    assert execute(mon_id, get_settings(), trigger="manual") == "pass"
    wh.execute("DELETE FROM nwtest.events WHERE created_at < %s", (at(T0 // 3600 * 3600 - 8 * 3600),))
    assert execute(mon_id, get_settings(), trigger="manual") == "fail"
    db.expire_all()
    assert engine.accept_counts(db, db.get(Monitor, mon_id), "editor@x.io") is True
    db.commit()
    assert execute(mon_id, get_settings(), trigger="manual") == "pass"
    db.expire_all()
    runs = db.scalars(select(CheckRun.status).where(CheckRun.monitor_id == mon_id).order_by(CheckRun.id)).all()
    assert runs == ["pass", "fail", "pass"]


@pytest.mark.parametrize("body,match", [
    ("history: {hours: 12}", "column"),
    ("history: {column: created_at, hours: 3}", "hours"),
    ("history: {column: created_at, hours: 12, settleHours: 11}", "settleHours"),
    ("history: {column: created_at, tolerancePct: 150}", "tolerancePct"),
    ("history: 12", "history"),
])
def test_history_contract_is_validated(tmp_path, body, match):
    path = tmp_path / "c.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(body))
    with pytest.raises(ContractError, match=match):
        load_bundle([path])


def test_history_contract_defaults(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml("history: {column: Created_At}"))
    (m,) = load_bundle([path]).contracts[0].monitors
    assert (m.name, m.kind, m.severity) == ("orders.history", "history", "warning")
    assert m.params == {"column": "created_at", "hours": 48, "settleHours": 2, "tolerancePct": 0}


def test_failed_volume_check_says_where_the_gap_is(wh, pg):
    make_orders(wh, [50, 50, 50, 50, 50, 50, 50])
    wh.execute("DELETE FROM nwtest.orders WHERE loaded_at > now() - interval '30 minutes'")
    r = evaluate(pg, "volume", "nwtest.orders", VOL)
    assert r.status == "fail" and "of the shortfall is between" in r.message, r.message
    loc = r.observed["localized"]
    assert loc["share"] >= 0.75 and loc["rows"] == 0
    start = datetime.strptime(loc["from"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert timedelta(minutes=20) <= datetime.now(timezone.utc) - start <= timedelta(minutes=41)


def test_an_even_drop_is_reported_as_spread_out(wh, pg):
    make_orders(wh, [48, 48, 48, 48, 48, 48, 48])
    wh.execute("DELETE FROM nwtest.orders WHERE id % 2 = 0 AND loaded_at > now() - interval '1 hour'")
    r = evaluate(pg, "volume", "nwtest.orders", VOL)
    assert r.status == "fail" and "spread across the whole window" in r.message, r.message


def test_volume_still_fails_cleanly_if_localization_cannot_run(wh, pg, monkeypatch):
    make_orders(wh, [10, 50, 50, 50, 50, 50, 50])
    real = pg.row
    calls = []

    def second_query_fails(sql):
        calls.append(sql)
        if len(calls) > 1:
            raise monitors.ConnectorError("timeout")
        return real(sql)

    monkeypatch.setattr(pg, "row", second_query_fails)
    r = evaluate(pg, "volume", "nwtest.orders", VOL)
    assert r.status == "fail" and "localized" not in r.observed and len(calls) == 2


def test_history_sql_runs_on_snowflake(monkeypatch):
    fakesnow = pytest.importorskip("fakesnow")
    from nullwake.connectors import open_connector
    from .test_snowflake import SPEC
    monkeypatch.setenv("SF_PASSWORD", "x")
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(monitors, "_clock", lambda: now.timestamp())
    with fakesnow.patch(create_database_on_connect=True, create_schema_on_connect=True):
        sf = open_connector("snowflake-test", "snowflake", SPEC, 30)
        cur = sf.conn.cursor()
        cur.execute("CREATE OR REPLACE TABLE ANALYTICS.SALES.EV (ID NUMBER, CREATED_AT TIMESTAMP_NTZ)")
        anchor = int(now.timestamp()) // 3600 * 3600
        rows = [(i, at(anchor - k * 3600 + 600 + i).strftime("%Y-%m-%d %H:%M:%S"))
                for k in range(1, 13) for i in range(3)]
        cur.executemany("INSERT INTO ANALYTICS.SALES.EV VALUES (%s, %s)", rows)
        r = evaluate(sf, "history", "SALES.EV", H)
        sf.close()
    assert r.status == "pass", r.message
    assert set(r.observed["counts"].values()) == {3}


def test_demo_silent_backfill_is_caught_and_cleared_by_the_history_check(wh, pg, monkeypatch):
    import importlib.util
    from pathlib import Path

    from .conftest import WAREHOUSE_ADMIN
    spec = importlib.util.spec_from_file_location("simulator", Path(__file__).resolve().parents[1] / "demo/simulator.py")
    sim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sim)
    monkeypatch.setenv("DEMO_WAREHOUSE_ADMIN_DSN", WAREHOUSE_ADMIN)
    monkeypatch.delenv("DEMO_READER_PASSWORD", raising=False)
    params = {"column": "created_at", "hours": 48, "settleHours": 2, "tolerancePct": 0}
    try:
        with sim.connect() as conn:
            sim.init(conn)
        first = evaluate(pg, "history", "analytics.fct_orders", params)
        assert first.status == "pass" and first.observed["settledHours"] >= 45
        with sim.connect() as conn:
            sim.set_scenario(conn, "silent_backfill")
        broken = evaluate(pg, "history", "analytics.fct_orders", params, first.state)
        assert broken.status == "fail" and broken.observed["changedHours"] == 1, broken.message
        assert "Past data changed in 1 settled hour(s)" in broken.message
        with sim.connect() as conn:
            sim.set_scenario(conn, "healthy")
        assert evaluate(pg, "history", "analytics.fct_orders", params, broken.state).status == "pass"
    finally:
        wh.execute("DROP SCHEMA IF EXISTS analytics CASCADE; DROP SCHEMA IF EXISTS sim_internal CASCADE")


# --- 0.9.1: late arrivals -------------------------------------------------------------------------------------------

LATE = {"eventColumn": "created_at", "loadedColumn": "loaded_at", "maxLagMinutes": 30, "maxLatePct": 1.0, "hours": 6}


def make_events(wh, on_time: int, late_minutes: list[int]):
    wh.execute("CREATE TABLE nwtest.ev (id serial, created_at timestamptz, loaded_at timestamptz)")
    wh.execute(f"INSERT INTO nwtest.ev (created_at, loaded_at) SELECT now() - g * interval '1 minute' - interval '2 minutes', "
               f"now() - g * interval '1 minute' FROM generate_series(1, {on_time}) g")
    for m in late_minutes:
        wh.execute("INSERT INTO nwtest.ev (created_at, loaded_at) VALUES (now() - %s * interval '1 minute', now())", (m,))


def test_late_arrivals_pass_when_data_lands_on_time(wh, pg):
    make_events(wh, 200, [45])  # one late row out of 201: 0.5%
    r = evaluate(pg, "late_arrivals", "nwtest.ev", LATE)
    assert r.status == "pass" and r.observed["late"] == 1 and r.observed["rows"] == 201, r.message


def test_late_arrivals_fail_on_a_late_batch_and_report_the_worst_delay(wh, pg):
    make_events(wh, 100, [200] * 9 + [570])
    r = evaluate(pg, "late_arrivals", "nwtest.ev", LATE)
    assert r.status == "fail", r.message
    assert "10 of 110 rows loaded in the last 6 h arrived more than 30 min after their created_at" in r.message
    assert "the latest was 9.5 h behind" in r.message and r.observed["worstLagMinutes"] == pytest.approx(570, abs=1)


def test_late_arrivals_only_look_at_recent_loads(wh, pg):
    make_events(wh, 50, [])
    wh.execute("INSERT INTO nwtest.ev (created_at, loaded_at) SELECT now() - interval '3 days', now() - interval '2 days' "
               "FROM generate_series(1, 30)")  # old, long-settled lateness is not today's problem
    assert evaluate(pg, "late_arrivals", "nwtest.ev", LATE).status == "pass"
    wh.execute("TRUNCATE nwtest.ev")
    assert "No rows loaded" in evaluate(pg, "late_arrivals", "nwtest.ev", LATE).message


@pytest.mark.parametrize("dialect", ["postgres", "snowflake", "bigquery"])
def test_lateness_sql_compares_the_two_columns(dialect):
    from nullwake.connectors import DIALECTS
    d = DIALECTS[dialect]
    sql = d.lateness_sql("s.t", "created_at", "loaded_at", 1800, 6)
    assert d.seconds_between(d.column("created_at"), d.column("loaded_at")) in sql and "> 1800" in sql


@pytest.mark.parametrize("body,match", [
    ("lateArrivals: {eventColumn: a, loadedColumn: b}", "maxLagMinutes"),
    ("lateArrivals: {eventColumn: a, loadedColumn: a, maxLagMinutes: 5}", "different"),
    ("lateArrivals: {loadedColumn: b, maxLagMinutes: 5}", "eventColumn"),
    ("lateArrivals: {eventColumn: a, loadedColumn: b, maxLagMinutes: 5, maxLatePct: 101}", "maxLatePct"),
])
def test_late_arrivals_contract_is_validated(tmp_path, body, match):
    path = tmp_path / "c.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(body))
    with pytest.raises(ContractError, match=match):
        load_bundle([path])


def test_late_arrivals_on_snowflake(monkeypatch):
    fakesnow = pytest.importorskip("fakesnow")
    from nullwake.connectors import open_connector

    from .test_snowflake import SPEC
    monkeypatch.setenv("SF_PASSWORD", "x")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with fakesnow.patch(create_database_on_connect=True, create_schema_on_connect=True):
        sf = open_connector("snowflake-test", "snowflake", SPEC, 30)
        cur = sf.conn.cursor()
        cur.execute("CREATE OR REPLACE TABLE ANALYTICS.SALES.EV (CREATED_AT TIMESTAMP_NTZ, LOADED_AT TIMESTAMP_NTZ)")
        fmt = "%Y-%m-%d %H:%M:%S"
        rows = [((now - timedelta(minutes=m + 2)).strftime(fmt), (now - timedelta(minutes=m)).strftime(fmt))
                for m in range(1, 41)]
        rows += [((now - timedelta(hours=4)).strftime(fmt), now.strftime(fmt))] * 4
        cur.executemany("INSERT INTO ANALYTICS.SALES.EV VALUES (%s, %s)", rows)
        r = evaluate(sf, "late_arrivals", "SALES.EV", LATE)
        sf.close()
    assert r.status == "fail" and r.observed["late"] == 4 and r.observed["rows"] == 44, r.message


def test_demo_late_batch_is_caught_and_cleared(wh, pg, monkeypatch):
    import importlib.util
    from pathlib import Path

    from .conftest import WAREHOUSE_ADMIN
    spec = importlib.util.spec_from_file_location("simulator", Path(__file__).resolve().parents[1] / "demo/simulator.py")
    sim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sim)
    monkeypatch.setenv("DEMO_WAREHOUSE_ADMIN_DSN", WAREHOUSE_ADMIN)
    monkeypatch.delenv("DEMO_READER_PASSWORD", raising=False)
    late = {**LATE, "eventColumn": "created_at", "loadedColumn": "loaded_at"}
    hist = {"column": "created_at", "hours": 48, "settleHours": 2, "tolerancePct": 0}
    try:
        with sim.connect() as conn:
            sim.init(conn)
        assert evaluate(pg, "late_arrivals", "analytics.fct_orders", late).status == "pass"
        base = evaluate(pg, "history", "analytics.fct_orders", hist)
        with sim.connect() as conn:
            sim.set_scenario(conn, "late_batch")
        r = evaluate(pg, "late_arrivals", "analytics.fct_orders", late)
        assert r.status == "fail" and r.observed["late"] == 40, r.message
        assert evaluate(pg, "history", "analytics.fct_orders", hist, base.state).status == "fail"  # past hours grew
        with sim.connect() as conn:
            sim.set_scenario(conn, "healthy")
        assert evaluate(pg, "late_arrivals", "analytics.fct_orders", late).status == "pass"
        assert evaluate(pg, "history", "analytics.fct_orders", hist, base.state).status == "pass"
    finally:
        wh.execute("DROP SCHEMA IF EXISTS analytics CASCADE; DROP SCHEMA IF EXISTS sim_internal CASCADE")
