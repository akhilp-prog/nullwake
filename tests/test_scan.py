"""`nullwake scan`: finds planted faults, stays quiet on healthy tables."""
import json
import os
import random
import re
import time

import pytest

from nullwake.cli import main
from nullwake.connectors import DIALECTS, ColumnInfo, Connector, ConnectorError, PostgresConnector
from nullwake.contracts import ContractError, load_bundle, parse_connection
from nullwake.report import render
from nullwake.scan import run_scan, scan_table

NOW = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"


@pytest.fixture
def conn():
    with PostgresConnector("wh", {"dsnEnv": "TEST_WAREHOUSE_DSN"}, 30) as c:
        yield c


def scan(conn, table, days=28):
    return scan_table(conn, f"nwtest.{table}", days, time.time())[0]


def kinds(t):
    return [f.kind for f in t.findings]


def steady(wh, name, extra="", where="true", every="10 minutes", n=4300, start="0 days"):
    """Rows every `every`, going back from `start` ago."""
    wh.execute(f"CREATE TABLE nwtest.{name} AS SELECT row_number() OVER ()::bigint AS id, 'x'::text AS val{extra}, "
               f"ts AS loaded_at FROM (SELECT now() - interval '{start}' - n * interval '{every}' AS ts "
               f"FROM generate_series(1, {n}) n) s WHERE {where}")


def test_healthy_table_has_no_findings_and_learns_its_limits(wh, conn):
    steady(wh, "ok")
    t = scan(conn, "ok")
    assert t.findings == [] and t.error is None
    assert t.key == "id" and t.max_age_minutes == 120 and len(t.days) == 28


def test_stopped_load_is_judged_by_the_tables_own_rhythm(wh, conn):
    steady(wh, "stopped", start="3 days")
    t = scan(conn, "stopped")
    assert kinds(t) == ["stale"] and "3 days" in t.findings[0].title  # and the silent days are not reported twice
    # a weekly table is not late after three days
    wh.execute(f"CREATE TABLE nwtest.weekly AS SELECT n AS id, {NOW} - interval '3 days' - (n / 100) * interval '7 days' "
               "AS loaded_at FROM generate_series(0, 899) n")
    assert scan(conn, "weekly", 56).findings == []


def test_missing_and_partial_days_are_found_after_loads_resumed(wh, conn):
    steady(wh, "holes", where=f"date_trunc('day', ts) <> {NOW} - interval '9 days' AND "
           f"(date_trunc('day', ts) <> {NOW} - interval '4 days' OR n_even)".replace("n_even", "extract(hour FROM ts) < 7"))
    assert kinds(scan(conn, "holes")) == ["missing_day", "low_day"]


def test_double_load_is_a_spike_and_duplicates(wh, conn):
    steady(wh, "twice")
    wh.execute(f"INSERT INTO nwtest.twice SELECT * FROM nwtest.twice WHERE date_trunc('day', loaded_at) = {NOW} - interval '2 days'")
    t = scan(conn, "twice")
    assert sorted(kinds(t)) == ["duplicates", "spike"]
    assert t.findings[-1].title.startswith("144 duplicate id")


def test_null_creep_names_the_day_and_the_clean_baseline(wh, conn):
    steady(wh, "creep", extra=f", CASE WHEN ts < {NOW} - interval '5 days' THEN 1 END AS amount, NULL::int AS never")
    t = scan(conn, "creep")
    assert kinds(t) == ["nulls", "empty_columns"]
    day = wh.execute(f"SELECT trim(to_char({NOW} - interval '5 days', 'FMDD Mon'))").fetchone()[0]
    assert "amount went from 0% to 100% NULL" in t.findings[0].title and t.findings[0].title.endswith(day)


def test_one_future_row_does_not_hide_a_stopped_load(wh, conn):
    steady(wh, "fut", start="3 days")
    wh.execute("INSERT INTO nwtest.fut VALUES (999999, 'x', now() + interval '400 days')")
    assert kinds(scan(conn, "fut")) == ["future", "stale"]


def test_local_time_is_recognised_and_read_correctly(wh, conn):
    wh.execute("CREATE TABLE nwtest.ist AS SELECT n AS id, ((now() - n * interval '10 minutes') AT TIME ZONE "
               "'Asia/Kolkata')::timestamp AS created_at FROM generate_series(1, 4300) n")
    t = scan(conn, "ist")
    assert kinds(t) == ["timezone"] and t.timezone == "Asia/Kolkata" and t.age_seconds < 1200
    assert conn.timezone == "UTC"  # the next table starts clean
    with PostgresConnector("wh", {"dsnEnv": "TEST_WAREHOUSE_DSN", "timezone": "Asia/Kolkata"}, 30) as c:
        assert scan(c, "ist").findings == []


@pytest.mark.parametrize("age,server,expected", [
    ("1 minute", None, "Asia/Kolkata"), ("33 minutes", None, "Asia/Kolkata"), ("50 minutes", None, "Asia/Kolkata"),
    ("33 minutes", "Asia/Colombo", "Asia/Colombo"), ("1 minute", "America/New_York", "Asia/Kolkata")])
def test_local_time_is_named_from_evidence_when_the_data_is_not_fresh(wh, conn, monkeypatch, age, server, expected):
    """Half an hour of ordinary lag must not turn Indian time into Pakistan's."""
    wh.execute("CREATE TABLE nwtest.lag AS SELECT n AS id, ((now() - interval '" + age + "' - n * interval '10 minutes') "
               "AT TIME ZONE 'Asia/Kolkata')::timestamp AS created_at FROM generate_series(0, 4300) n")
    monkeypatch.setattr(conn, "server_timezone", lambda: server)
    t = scan(conn, "lag")
    assert t.timezone == expected and "inferred" in t.findings[0].detail and kinds(t) == ["timezone"]


def test_karachi_is_believed_when_the_database_says_so(wh, conn, monkeypatch):
    wh.execute("CREATE TABLE nwtest.pk AS SELECT n AS id, ((now() - n * interval '10 minutes') AT TIME ZONE "
               "'Asia/Karachi')::timestamp AS created_at FROM generate_series(1, 4300) n")
    monkeypatch.setattr(conn, "server_timezone", lambda: "Asia/Karachi")
    assert scan(conn, "pk").timezone == "Asia/Karachi"
    assert PostgresConnector("wh", {"dsnEnv": "TEST_WAREHOUSE_DSN"}, 30).server_timezone()


def test_connection_timezone_is_validated():
    doc = {"metadata": {"name": "w"}, "spec": {"type": "postgres", "dsnEnv": "X", "timezone": "Asia/Kolkata"}}
    assert parse_connection(doc, "f").spec["timezone"] == "Asia/Kolkata"
    for bad in ("IST'; DROP TABLE x; --", "Mars/Base", "../etc/passwd", 5):
        doc["spec"]["timezone"] = bad
        with pytest.raises(ContractError, match="time zone"):
            parse_connection(doc, "f")
        with pytest.raises(ConnectorError, match="time zone"):
            Connector("w", {"timezone": bad}, 1)


def test_empty_unreadable_and_untimed_tables(wh, conn):
    wh.execute("CREATE TABLE nwtest.empty (id int, loaded_at timestamptz); CREATE TABLE nwtest.codes AS SELECT 1 AS code")
    r = run_scan(conn, ["nwtest.empty", "nwtest.codes", "nwtest.nope"])
    assert [kinds(t) for t in r.tables] == [["quiet"], [], []]
    assert r.tables[1].rows == 1 and r.tables[2].error and r.scanned == 2 and r.affected == 0


def test_no_false_alarms_on_random_healthy_tables(wh, conn):
    """Weekend dips, growth, office hours, nightly and hourly batches, quiet tables, optional columns."""
    rng = random.Random(7)
    noisy = []
    for i in range(60):
        per_day, growth = rng.choice([6, 40, 150, 900]), rng.uniform(-0.01, 0.03)
        weekend, shape = rng.choice([1, 0.5, 0]), rng.choice(["flat", "office", "nightly", "hourly"])
        nulls, age = rng.random(), rng.choice([12, 40])
        rows, base = [], int(time.time() // 86400 * 86400)
        for d in range(age):
            day = base - d * 86400
            wd = (day // 86400 + 3) % 7
            n = int(per_day * (1 + growth) ** (-d) * (weekend if wd >= 5 else 1) * rng.uniform(0.8, 1.2))
            for _ in range(n):
                s = {"flat": rng.uniform(0, 86400), "office": rng.gauss(43200, 9000) % 86400, "nightly": 1800,
                     "hourly": rng.randrange(24) * 3600 + 60}[shape]
                if day + s <= time.time():
                    rows.append((day + s, None if rng.random() < nulls else 1))
        wh.execute(f"CREATE TABLE nwtest.h{i} (id serial, opt int, loaded_at timestamptz)")
        with wh.cursor() as cur, cur.copy(f"COPY nwtest.h{i} (loaded_at, opt) FROM STDIN") as copy:
            for ts, opt in rows:
                copy.write_row((time.strftime("%Y-%m-%d %H:%M:%S+00", time.gmtime(ts)), opt))
        t = scan(conn, f"h{i}")
        assert t.error is None, t.error
        noisy += [(i, shape, per_day, weekend, f.kind, f.title) for f in t.findings if f.severity != "low"]
    assert noisy == []


def test_cli_writes_a_report_and_contracts_that_load(wh, tmp_path, monkeypatch, capsys):
    steady(wh, "orders")
    steady(wh, "bad", start="3 days")
    monkeypatch.chdir(tmp_path)
    args = ["scan", "--dsn-env", "TEST_WAREHOUSE_DSN", "--schema", "nwtest", "--contracts", "contracts"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "1 of 2 tables has a problem" in out and "HIGH    nwtest.bad: Stopped loading" in out
    html = (tmp_path / "nullwake-report.html").read_text()
    assert "<script" not in html and "http" not in re.sub(r'https://nullwake\.si', "", html)
    assert "maxAgeMinutes: 120}  # learned" in (tmp_path / "contracts/orders.yaml").read_text()
    assert len(load_bundle(["nullwake-connection.yaml", "contracts"]).contracts) == 2
    assert main(["check", "nullwake-connection.yaml", "contracts", "--contract", "orders"]) == 0
    capsys.readouterr()
    assert main(args + ["--format", "json", "--fail-on-high"]) == 3
    assert json.loads(capsys.readouterr().out)["tablesAffected"] == 1


def test_cli_never_repeats_a_connection_string(capsys, monkeypatch):
    assert main(["scan", "--dsn-env", "postgresql://u:hunter2@h/db"]) == 2
    monkeypatch.setenv("BAD_DSN", "host=127.0.0.1 port=1 password=hunter2")
    assert main(["scan", "--dsn-env", "BAD_DSN"]) == 1
    said = capsys.readouterr()
    assert "hunter2" not in said.out + said.err


def test_report_escapes_names_from_the_warehouse(wh, conn):
    steady(wh, "ok")
    r = run_scan(conn, ["nwtest.ok"])
    r.warehouse, r.tables[0].dataset = "<script>alert(1)</script>", '"><img src=x>'
    html = render(r, "")
    assert "<script" not in html and "<img" not in html


class Recorder(Connector):
    """Answers like a warehouse holding nothing unusual, and keeps the SQL."""

    def __init__(self, dialect, type_):
        super().__init__("rec", {}, 1)
        self.dialect, self.type, self.sql = DIALECTS[dialect], type_, []

    def columns(self, dataset):
        return [ColumnInfo("order_id", "int64", True), ColumnInfo("loaded_at", self.type, True)]

    def row(self, sql):
        self.sql.append(sql)
        return (100,) * (sql.count("SUM(") + 4 + sql.count("DISTINCT")) if "SUM(" in sql else (100, 100)


@pytest.mark.parametrize("dialect,type_", [("bigquery", "timestamp"), ("bigquery", "date"), ("bigquery", "datetime"),
                                           ("snowflake", "timestamp_ntz"), ("postgres", "date")])
def test_generated_sql_parses_in_every_dialect(dialect, type_):
    sqlglot = pytest.importorskip("sqlglot")
    rec = Recorder(dialect, type_)
    out, _ = scan_table(rec, "analytics.orders", 28, time.time())
    assert out.error is None and len(rec.sql) >= 2
    for sql in rec.sql + [f.sql for f in out.findings]:
        sqlglot.parse_one(sql, read=dialect)
    if type_ in ("date", "datetime") and dialect == "bigquery":
        assert f"loaded_at >= {type_.upper()}(TIMESTAMP_SECONDS(" in rec.sql[0]  # bare column, so partitions are pruned


def test_snowflake_scan_runs(monkeypatch):
    fakesnow = pytest.importorskip("fakesnow")
    import snowflake.connector
    from nullwake.connectors import SnowflakeConnector
    monkeypatch.setenv("SF_PW", "x")
    with fakesnow.patch():
        cur = snowflake.connector.connect(user="u", password="x", account="a", database="DB", schema="S").cursor()
        cur.execute("CREATE TABLE ORDERS (ORDER_ID INT, LOADED_AT TIMESTAMP_TZ)")
        now = int(time.time())
        for start in range(0, 6000, 1000):
            cur.execute("INSERT INTO ORDERS SELECT column1, (column2 || '+00:00')::timestamp_tz FROM VALUES " + ", ".join(
                f"({i}, '{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 3 * 86400 - i * 420))}')"
                for i in range(start, start + 1000)))
        with SnowflakeConnector("sf", {"account": "a", "user": "u", "passwordEnv": "SF_PW", "database": "DB",
                                       "schema": "S"}, 30) as c:
            assert "S" in c.schemas()
            out, _ = scan_table(c, "S.ORDERS", 28, time.time())
    assert out.error is None, out.error
    assert kinds(out) == ["stale"]


assert os.environ["TEST_WAREHOUSE_DSN"]
