-- An invented online shop with real-looking problems, to try `nullwake scan` on (Postgres).
--   createdb shop && psql shop -f examples/scan-sample-data.sql
--   export SHOP_DSN="dbname=shop" && nullwake scan --dsn-env SHOP_DSN --schema analytics
SET TIME ZONE 'UTC';
SELECT setseed(0.42);
DROP SCHEMA IF EXISTS analytics CASCADE;
CREATE SCHEMA analytics;

-- Healthy: about 240 orders a day, fewer at weekends, every hour of the day.
CREATE TABLE analytics.fct_orders AS
SELECT row_number() OVER ()::bigint AS order_id, (random() * 5000)::int AS customer_id,
       round((random() * 4000)::numeric, 2) AS amount, ts AS loaded_at
FROM (SELECT now() - (n * interval '6 minutes') - random() * interval '4 minutes' AS ts FROM generate_series(1, 9600) n) s
WHERE extract(isodow FROM ts) < 6 OR random() < 0.6;

-- The load stopped three days ago.
CREATE TABLE analytics.fct_payments AS
SELECT row_number() OVER ()::bigint AS payment_id, (random() * 9000)::int AS order_id, 'captured'::text AS status,
       now() - interval '3 days' - (n * interval '7 minutes') AS loaded_at
FROM generate_series(1, 7000) n;

-- An upstream app renamed a field six days ago: utm_source has been NULL ever since. Rows keep arriving.
CREATE TABLE analytics.fct_sessions AS
SELECT row_number() OVER ()::bigint AS session_id,
       CASE WHEN ts < date_trunc('day', now()) - interval '6 days' AND random() < 0.97 THEN 'google' END AS utm_source,
       NULL::text AS legacy_campaign, ts AS loaded_at
FROM (SELECT now() - (n * interval '2 minutes') AS ts FROM generate_series(1, 24000) n) s;

-- One whole day never arrived, and one day loaded only a third of its rows. Later loads were fine.
CREATE TABLE analytics.fct_shipments AS
SELECT row_number() OVER ()::bigint AS shipment_id, 'BLR'::text AS hub, ts AS loaded_at
FROM (SELECT now() - (n * interval '5 minutes') AS ts FROM generate_series(1, 10000) n) s
WHERE date_trunc('day', ts) <> date_trunc('day', now()) - interval '9 days'
  AND (date_trunc('day', ts) <> date_trunc('day', now()) - interval '4 days' OR random() < 0.33);

-- A replayed batch: 180 refunds exist twice.
CREATE TABLE analytics.fct_refunds AS
SELECT n::bigint AS refund_id, round((random() * 900)::numeric, 2) AS amount, now() - (n * interval '9 minutes') AS loaded_at
FROM generate_series(1, 5000) n;
INSERT INTO analytics.fct_refunds SELECT * FROM analytics.fct_refunds WHERE refund_id BETWEEN 900 AND 1079;

-- Written by an app server on Indian time, without a time zone.
CREATE TABLE analytics.stg_support_tickets AS
SELECT row_number() OVER ()::bigint AS ticket_id, 'open'::text AS state,
       ((now() - (n * interval '10 minutes')) AT TIME ZONE 'Asia/Kolkata')::timestamp AS created_at
FROM generate_series(1, 4500) n;

-- Healthy: a nightly load, one batch a day.
CREATE TABLE analytics.dim_products AS
SELECT row_number() OVER ()::bigint AS product_id, 'item ' || n AS name,
       least(now(), date_trunc('day', now()) - (d * interval '1 day') + interval '10 minutes') AS loaded_at
FROM generate_series(0, 35) d, generate_series(1, 120) n;

-- Healthy: no timestamps at all.
CREATE TABLE analytics.dim_countries AS SELECT * FROM (VALUES ('IN', 'India'), ('US', 'United States'), ('GB', 'United Kingdom')) v(code, name);

-- Nobody has written to this since last summer.
CREATE TABLE analytics.tmp_campaign_backup AS
SELECT n AS id, now() - interval '170 days' - (n * interval '1 hour') AS created_at FROM generate_series(1, 900) n;
