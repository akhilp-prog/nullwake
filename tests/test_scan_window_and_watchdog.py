"""0.8.7: scanWindow keeps not-null and unique checks to recent rows; a fixed webhook clears the watchdog."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from nullwake import engine
from nullwake.connectors import DIALECTS
from nullwake.contracts import ContractError, load_bundle
from nullwake.models import AlertDelivery, utcnow
from nullwake.monitors import Result, evaluate
from nullwake.watchdog import stalled_deliveries

from .conftest import CONNECTION_YAML, contract_yaml
from .test_engine import setup_monitor
from .test_monitors import make_orders

SCAN = {"scanColumn": "loaded_at", "scanHours": 2}


def test_scan_window_checks_only_recent_rows(wh, pg):
    make_orders(wh, [10, 10, 10, 10])  # 10 rows per hour for the last 4 hours, ids 1..40
    wh.execute("UPDATE nwtest.orders SET customer_id = NULL WHERE id > 30")  # old rows only
    wh.execute("INSERT INTO nwtest.orders SELECT * FROM nwtest.orders WHERE id = 35")  # an old duplicate

    recent = evaluate(pg, "not_null", "nwtest.orders", {"column": "customer_id", "maxNullPct": 0, **SCAN})
    assert recent.status == "pass" and recent.observed["rows"] == 20 and "last 2 h" in recent.message
    assert evaluate(pg, "not_null", "nwtest.orders", {"column": "customer_id", "maxNullPct": 0}).status == "fail"
    assert evaluate(pg, "unique", "nwtest.orders", {"columns": ["id"], **SCAN}).status == "pass"
    assert evaluate(pg, "unique", "nwtest.orders", {"columns": ["id"]}).status == "fail"

    wh.execute("INSERT INTO nwtest.orders SELECT * FROM nwtest.orders WHERE id = 3")  # a recent duplicate
    dup = evaluate(pg, "unique", "nwtest.orders", {"columns": ["id"], **SCAN})
    assert dup.status == "fail" and "in the last 2 h" in dup.message and dup.observed["duplicates"] == 1


@pytest.mark.parametrize("dialect", ["postgres", "snowflake", "bigquery"])
def test_scan_window_sql_filters_on_the_column(dialect):
    d = DIALECTS[dialect]
    assert d.ago(7200) in d.null_sql("s.t", "a", "loaded_at", 2)
    assert d.ago(7200) in d.duplicate_sql("s.t", ["a"], "loaded_at", 2)
    assert "WHERE" not in d.null_sql("s.t", "a")


def test_scan_window_applies_to_not_null_and_unique_checks_only(tmp_path):
    body = """scanWindow: {column: Loaded_At, hours: 72}
schema:
  columns:
    - {name: id, type: bigint, nullable: false, unique: true}
uniqueKey: [id]
freshness: {column: loaded_at, maxAgeMinutes: 30}"""
    path = tmp_path / "c.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(body))
    monitors = {m.name: m for m in load_bundle([path]).contracts[0].monitors}
    for name in ("orders.not_null.id", "orders.unique.id", "orders.unique_key"):
        assert monitors[name].params["scanColumn"] == "loaded_at" and monitors[name].params["scanHours"] == 72
    assert "scanHours" not in monitors["orders.freshness"].params
    assert "scanHours" not in monitors["orders.schema"].params


@pytest.mark.parametrize("window", ["{column: loaded_at}", "{column: 'a b', hours: 2}", "{column: x, hours: 0}", "72"])
def test_scan_window_is_validated(tmp_path, window):
    path = tmp_path / "c.yaml"
    path.write_text(CONNECTION_YAML + "---" + contract_yaml(f"scanWindow: {window}\nuniqueKey: [id]"))
    with pytest.raises(ContractError, match="scanWindow"):
        load_bundle([path])


def test_failed_alert_stops_holding_the_watchdog_once_the_channel_delivers_again(db, tmp_path):
    mon = setup_monitor(db, tmp_path)
    engine.record_result(db, mon, Result("fail", "stale"), 1, utcnow())
    db.commit()
    db.execute(update(AlertDelivery).values(status="failed", created_at=func.now() - timedelta(hours=2)))
    db.commit()
    assert stalled_deliveries(db) == 2  # both channels gave up: Nullwake cannot alert

    engine.record_result(db, mon, Result("pass", "fresh again"), 1, utcnow())  # resolution alerts
    db.commit()
    newest = db.scalars(select(AlertDelivery).where(AlertDelivery.status == "pending")).all()
    assert len(newest) == 2
    newest[0].status = "sent"  # one channel was fixed and delivered
    newest[1].status = "failed"  # the other is still broken
    db.commit()
    assert stalled_deliveries(db) == 2  # the still-broken channel's two failures still count
    newest[1].status = "sent"
    db.commit()
    assert stalled_deliveries(db) == 0
