"""`nullwake scan`: what is already wrong in this warehouse, from one read-only pass.

No server, no contracts, no configuration. For each table the scan picks the column that shows when rows arrive, learns
the table's own rhythm from the last few weeks, and reports where it broke: loads that stopped, days that are missing or
half empty, columns that quietly filled with NULLs, duplicate keys and impossible timestamps. It reads counts and
aggregates only, never rows, and prints the SQL behind every finding so nobody has to take its word for it.
"""
from __future__ import annotations

import datetime as dt
import statistics
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from zoneinfo import ZoneInfo

from .connectors import IDENT, ColumnInfo, Connector, ConnectorError
from .init import ARRIVAL, UPDATED, pick_timestamp

DAY, HOUR = 86400, 3600
HOURS_BACK = 72
MAX_COLUMNS = 60                # nullable columns profiled per table
MIN_ROWS_PER_DAY = 50           # smaller days are too noisy to call half empty
SEVERITIES = ("high", "medium", "low")
NAIVE = {"timestamp without time zone", "timestamp_ntz"}
# Offsets ahead of UTC that whole countries store by accident. Only these are treated as "local time, not a bad row".
LOCAL_OFFSETS = {5.5: "Asia/Kolkata", 8: "Asia/Singapore", 9: "Asia/Tokyo", 7: "Asia/Jakarta", 4: "Asia/Dubai",
                 3: "Asia/Riyadh", 5: "Asia/Karachi", 5.75: "Asia/Kathmandu", 6: "Asia/Dhaka"}


@dataclass
class Finding:
    severity: str
    kind: str                   # stale | missing_day | low_day | spike | nulls | empty_columns | duplicates | future | timezone | quiet
    table: str
    title: str
    detail: str
    sql: str


@dataclass
class TableReport:
    dataset: str
    column: str | None = None           # the arrival column the scan used
    rows: int | None = None             # rows in the scanned days
    age_seconds: float | None = None    # since the newest row that is not in the future
    days: list[int] = field(default_factory=list)   # rows per complete day, oldest first
    first_day: str | None = None
    max_age_minutes: int | None = None  # freshness limit learned from the table's own gaps
    key: str | None = None              # column that identifies a row: unique in the scanned days, or meant to be
    error: str | None = None
    note: str | None = None
    timezone: str | None = None         # local time zone found in its plain timestamps
    findings: list[Finding] = field(default_factory=list)


@dataclass
class Report:
    warehouse: str
    started: str
    days: int
    tables: list[TableReport]
    skipped: int = 0
    queries: int = 0
    seconds: float = 0.0

    @property
    def findings(self) -> list[Finding]:
        found = [f for t in self.tables for f in t.findings]
        return sorted(found, key=lambda f: (SEVERITIES.index(f.severity), f.table))

    @property
    def affected(self) -> int:
        return sum(any(f.severity != "low" for f in t.findings) for t in self.tables)

    @property
    def scanned(self) -> int:
        return sum(t.error is None for t in self.tables)

    def as_dict(self) -> dict:
        return {"warehouse": self.warehouse, "started": self.started, "days": self.days, "queries": self.queries,
                "seconds": self.seconds, "tablesScanned": self.scanned, "tablesAffected": self.affected,
                "tablesSkipped": self.skipped, "tables": [asdict(t) for t in self.tables]}


def span(seconds: float) -> str:
    if seconds < 2 * HOUR:
        return f"{max(0, round(seconds / 60))} minutes"
    if seconds < 2 * DAY:
        return f"{seconds / HOUR:.0f} hours"
    return f"{seconds / DAY:.0f} days"


def _pct(part: float, whole: float) -> float:
    return 100.0 * part / whole if whole else 0.0


class Clock:
    """Day and hour boundaries as epoch seconds, in the time zone the warehouse stores plain timestamps in."""

    def __init__(self, now: float, zone: str, days: int):
        self.now = now
        tz = ZoneInfo(zone)
        self.today = dt.datetime.fromtimestamp(now, tz).date()
        self.dates = [self.today - dt.timedelta(days=d) for d in range(days + 1)]       # index 0 is today
        self.starts = [int(dt.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()) for d in self.dates]

    def label(self, d: int) -> str:
        return f"{self.dates[d]:%a} {self.dates[d].day} {self.dates[d]:%b}"


class TableScan:
    def __init__(self, conn: Connector, dataset: str, days: int, now: float, timezone: str):
        self.conn, self.dataset, self.days = conn, dataset, days
        self.d = conn.dialect
        self.clock = Clock(now, timezone, days)
        self.out = TableReport(dataset)
        self.queries = 0

    # SQL helpers ----------------------------------------------------------------------------------------------------
    def _row(self, sql: str) -> tuple:
        self.queries += 1
        return self.conn.row(sql)

    def _ts(self) -> str:
        """The arrival column as a timestamp expression (BigQuery does not compare DATE or DATETIME with TIMESTAMP)."""
        col = self.d.column(self.ts.name)
        return f"TIMESTAMP({col})" if self.d.name == "bigquery" and self.ts.type in ("date", "datetime") else col

    def _since(self, epoch: int) -> str:
        """Filter for rows from `epoch` on, written on the bare column so partitions can be skipped."""
        col, bound = self.d.column(self.ts.name), self.d.at(epoch)
        if self.d.name == "bigquery" and self.ts.type in ("date", "datetime"):
            bound = f"{self.ts.type.upper()}({bound})"
        return f"{col} >= {bound}"

    @staticmethod
    def _sum(cond: str) -> str:
        return f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END)"

    def _between(self, lo: int, hi: int) -> str:
        return f"{self._ts()} >= {self.d.at(lo)} AND {self._ts()} < {self.d.at(hi)}"

    def add(self, severity: str, kind: str, title: str, detail: str, sql: str) -> None:
        self.out.findings.append(Finding(severity, kind, self.dataset, title, detail, sql))

    # The scan -------------------------------------------------------------------------------------------------------
    def run(self) -> TableReport:
        columns = [c for c in self.conn.columns(self.dataset) if IDENT.fullmatch(c.name)]
        self.queries += 1
        if not columns:
            raise ConnectorError("no columns visible to this role")
        self.ts, why = pick_timestamp(columns)
        if self.ts is None:
            self.out.note = f"{why}, so only its row count was read"
            self.out.rows = int(self._row(f"SELECT COUNT(*) FROM {self.d.table(self.dataset)}")[0])
            return self.out
        self.out.column = self.ts.name
        self.table = self.d.table(self.dataset)
        self.by_update = bool(UPDATED.search(self.ts.name.lower()) and not ARRIVAL.search(self.ts.name.lower()))
        if not self._profile([c for c in columns if c.nullable and c.name != self.ts.name][:MAX_COLUMNS]):
            return self.out
        self._future()
        self._stale()
        if not self.by_update:      # update times move when old rows are edited, so rows per day mean nothing
            self._volume()
        self._nulls()
        self._duplicates(columns)
        return self.out

    def _profile(self, nullable: list[ColumnInfo]) -> bool:
        c, ts, now = self.clock, self._ts(), int(self.clock.now)
        self.recent_from = c.starts[1]          # yesterday and today against everything before
        hour0 = now // HOUR * HOUR
        self.has_hours = self.ts.type != "date"
        parts = ["COUNT(*)", self.d.age_seconds(f"MAX(CASE WHEN {ts} <= {self.d.at(now)} THEN {ts} END)"),
                 self.d.age_seconds(f"MAX({ts})"), self._sum(f"{ts} > {self.d.at(now + 600)}"),
                 self._sum(f"{ts} >= {self.d.at(c.starts[0])} AND {ts} <= {self.d.at(now)}")]
        head = len(parts)
        parts += [self._sum(self._between(c.starts[d], c.starts[d - 1])) for d in range(1, self.days + 1)]
        if self.has_hours:
            parts += [self._sum(self._between(hour0 - h * HOUR, hour0 - (h - 1) * HOUR)) for h in range(1, HOURS_BACK + 1)]
        cut = self.d.at(self.recent_from)
        for col in nullable:
            name = self.d.column(col.name)
            parts += [self._sum(f"{ts} >= {cut} AND {name} IS NULL"), self._sum(f"{ts} < {cut} AND {name} IS NULL")]
        row = self._row(f"SELECT {', '.join(parts)} FROM {self.table} WHERE {self._since(c.starts[self.days])}")
        num = [float(v) if v is not None else None for v in row]
        self.out.rows = int(num[0] or 0)
        self.age, self.raw_age, self.future = num[1], num[2], int(num[3] or 0)
        self.today = int(num[4] or 0)
        counts = [int(v or 0) for v in num[head:]]
        self.day = [self.today] + counts[:self.days]            # self.day[d] = rows d days ago
        rest = counts[self.days:]
        self.hour = rest[:HOURS_BACK] if self.has_hours else []
        rest = rest[HOURS_BACK:] if self.has_hours else rest
        self.nulls = {col.name: (rest[2 * i], rest[2 * i + 1]) for i, col in enumerate(nullable)}
        self.out.age_seconds = self.age
        if not self.out.rows:
            total, age = self._row(f"SELECT COUNT(*), {self.d.age_seconds(f'MAX({ts})')} FROM {self.table}")
            self.out.age_seconds = float(age) if age is not None else None
            if not total:
                self.add("low", "quiet", "The table is empty", "It exists, but holds no rows at all.",
                         f"SELECT COUNT(*) FROM {self.table}")
            elif age is not None:
                self.add("low", "quiet", f"No new rows for {span(float(age))}",
                         f"The newest {self.ts.name} is older than the {self.days} days scanned. Either this table is no "
                         "longer used and can go, or its load stopped long ago and nobody noticed.",
                         f"SELECT MAX({self.ts.name}) FROM {self.table}")
            return False
        self.out.days = list(reversed(self.day[1:]))
        self.out.first_day = c.dates[self.days].isoformat()
        return True

    def _future(self) -> None:
        if not self.future or self.raw_age is None:
            return
        ahead = -self.raw_age
        self.add("medium", "future", f"{self.future:,} row{'s' if self.future != 1 else ''} dated in the future",
                 f"The furthest {self.ts.name} is {span(ahead)} ahead of now. A check that only looks at the newest "
                 "timestamp will call this table fresh even after its load stops.",
                 f"SELECT COUNT(*), MAX({self.ts.name}) FROM {self.table} WHERE {self.ts.name} > CURRENT_TIMESTAMP")

    def _stale(self) -> None:
        """Late compared with the table's own longest normal gap, not with a limit somebody guessed."""
        age = self.age
        if age is None:
            return
        self.silent_days = next((d for d, n in enumerate(self.day) if n), self.days)
        # Hourly rhythm: enough busy hours to know what a normal quiet stretch is.
        busy = [h for h, n in enumerate(self.hour) if n]
        limit = None
        if len(busy) >= HOURS_BACK // 3:
            gaps = [b - a - 1 for a, b in zip(busy, busy[1:])]
            limit = max(2 * HOUR, int((max(gaps, default=0) + 1) * 1.5 * HOUR))
            normal = "every hour" if not max(gaps, default=0) else f"with gaps of at most {max(gaps) + 1} hours"
        active = [d for d in range(1, self.days + 1) if self.day[d]]
        if limit is None and len(active) >= 5:
            gaps = [b - a - 1 for a, b in zip(active, active[1:])]
            limit = int((max(gaps) + 1) * DAY * 1.5)
            normal = "every day" if not max(gaps) else f"with gaps of at most {max(gaps) + 1} days"
        if limit is None:
            return
        self.out.max_age_minutes = max(60, limit // 60)
        if age > limit:
            self.add("high", "stale", f"Stopped loading {span(age)} ago",
                     f"New rows normally arrive {normal}. The newest {self.ts.name} is {span(age)} old, so anything built "
                     "on this table is showing old numbers.",
                     f"SELECT MAX({self.ts.name}) FROM {self.table}")

    def _volume(self) -> None:
        active = [d for d in range(1, self.days + 1) if self.day[d]]
        if len(active) < 10:
            return
        oldest = active[-1]
        stale = any(f.kind == "stale" for f in self.out.findings)
        first = self.silent_days + 1 if stale else 1        # days since a stopped load are already reported
        missing, low, spikes = [], [], []
        for d in range(max(1, first), min(15, oldest)):
            week = [self.day[x] for x in (d + 7, d + 14, d + 21) if x <= oldest]
            if len(week) < 1 or statistics.median(week) < MIN_ROWS_PER_DAY:
                continue
            usual = int(statistics.median(week))
            others = [self.day[x] for x in range(1, oldest + 1) if x != d]
            n = self.day[d]
            if n == 0 and min(week) > 0:
                missing.append((d, n, usual))
            elif n < 0.5 * min(week):
                low.append((d, n, usual))
            elif n > 1.8 * max(others):
                spikes.append((d, n, usual))
        sql = (f"SELECT CAST({self.ts.name} AS DATE) AS day, COUNT(*) AS row_count FROM {self.table} "
               "GROUP BY 1 ORDER BY 1 DESC")
        lab = self.clock.label
        if missing:
            days = ", ".join(lab(d) for d, _, _ in missing)
            self.add("high", "missing_day", f"No rows at all for {days}",
                     f"The same weekday normally brings about {missing[0][2]:,}. Loads continued afterwards, so freshness "
                     "looks fine and the hole stays.", sql)
        if low:
            d, n, u = min(low, key=lambda x: x[1] / x[2])
            title = f"{lab(d)} loaded {n:,} rows, usually about {u:,}" + (f" (and {len(low) - 1} more short days)" if len(low) > 1 else "")
            rest = "".join(f" {lab(x)}: {m:,} of about {w:,}." for x, m, w in low if x != d)
            self.add("medium", "low_day", title,
                     f"{_pct(u - n, u):.0f}% short of the same weekday in earlier weeks.{rest} A load that stopped "
                     "halfway still counts as a success in most schedulers.", sql)
        if spikes:
            d, n, u = max(spikes, key=lambda x: x[1] / x[2])
            title = f"{lab(d)} loaded {n:,} rows, usually about {u:,}" + (f" (and {len(spikes) - 1} more such days)" if len(spikes) > 1 else "")
            self.add("medium", "spike", title, "More than any other day scanned. A load that ran twice looks exactly "
                     "like this.", sql)

    def _nulls(self) -> None:
        recent = self.today + self.day[1]
        base = sum(self.day[2:])
        if base < 200:
            return
        empty, jumped = [], []
        for col, (n_recent, n_base) in self.nulls.items():
            before = _pct(n_base, base)
            if n_base >= base and n_recent >= recent:
                empty.append(col)
            elif recent >= 50 and _pct(n_recent, recent) - before >= 20:
                jumped.append((col, before, _pct(n_recent, recent)))
        for col, before, after in sorted(jumped, key=lambda j: j[1] - j[2])[:5]:
            since, before = self._since_when(col, before, after)
            self.add("high" if after - before >= 50 else "medium", "nulls",
                     f"{col} went from {before:.0f}% to {after:.0f}% NULL" + (f" on {since}" if since else ""),
                     "Rows keep arriving, so nothing fails. This is what a renamed or dropped upstream field looks like "
                     "from the warehouse.",
                     f"SELECT CAST({self.ts.name} AS DATE) AS day, COUNT(*) AS row_count, COUNT({col}) AS filled "
                     f"FROM {self.table} GROUP BY 1 ORDER BY 1 DESC")
        if empty:
            names = ", ".join(empty[:6]) + (f" and {len(empty) - 6} more" if len(empty) > 6 else "")
            self.add("low", "empty_columns", f"{len(empty)} column{'s are' if len(empty) > 1 else ' is'} always NULL",
                     f"{names}. Never filled in the days scanned.",
                     "SELECT " + ", ".join(f"COUNT({c})" for c in empty[:6]) + f" FROM {self.table}")

    def _since_when(self, col: str, before: float, after: float) -> tuple[str | None, float]:
        """The first day of the unbroken run of days that look like now rather than like before, and the NULL share
        before that day (the broken days themselves would otherwise blur it)."""
        name, c = self.d.column(col), self.clock
        parts = [self._sum(f"{self._between(c.starts[d], c.starts[d - 1])} AND {name} IS NULL")
                 for d in range(1, self.days + 1)]
        try:
            row = self._row(f"SELECT {', '.join(parts)} FROM {self.table} WHERE {self._since(c.starts[self.days])}")
        except ConnectorError:
            return None, before
        line, since = (before + after) / 2, None
        for d in range(1, self.days + 1):
            if self.day[d] and _pct(int(row[d - 1] or 0), self.day[d]) < line:
                break
            if self.day[d]:
                since = d
        if not since:
            return None, before
        good = range(since + 1, self.days + 1)
        rows = sum(self.day[d] for d in good)
        return c.label(since), _pct(sum(int(row[d - 1] or 0) for d in good), rows) if rows else before

    def _duplicates(self, columns: list[ColumnInfo]) -> None:
        names = {c.name.lower(): c.name for c in columns}
        declared = self.conn.primary_key(self.dataset)
        if len(declared) == 1 and self.d.name == "postgres":
            self.out.key = declared[0]              # enforced by Postgres
            return
        base = self.dataset.split(".")[-1].lower()
        for prefix in ("fct_", "dim_", "stg_", "fact_", "raw_", "src_"):
            base = base.removeprefix(prefix)
        singular = base[:-3] + "y" if base.endswith("ies") else base.rstrip("s")
        guess = [declared[0].lower()] if len(declared) == 1 else []
        guess += [f"{singular}_id", f"{base}_id", "id", "uuid", f"{singular}_uuid", "event_id"]
        key = next((names[g] for g in guess if g in names), None)
        if key is None:
            return
        col = self.d.column(key)
        rows, distinct = self._row(f"SELECT COUNT({col}), COUNT(DISTINCT {col}) FROM {self.table} "
                                   f"WHERE {self._since(self.clock.starts[self.days])}")
        rows, extra = int(rows or 0), int(rows or 0) - int(distinct or 0)
        if not rows:
            return
        if not extra:
            self.out.key = key
        elif _pct(extra, rows) <= 20 or declared:    # more than that and the column simply is not a key
            self.out.key = key
            share = _pct(extra, rows)
            self.add("high", "duplicates", f"{extra:,} duplicate {key} values",
                     f"{'Under 0.1' if share < 0.1 else f'{share:.1f}'}% of rows in the last {self.days} days repeat a "
                     f"{key} that should be unique. Sums and joins on this table count them twice.",
                     f"SELECT {key}, COUNT(*) FROM {self.table} GROUP BY 1 HAVING COUNT(*) > 1 ORDER BY 2 DESC")


def _offset(zone: str, now: float) -> float | None:
    try:
        return dt.datetime.fromtimestamp(now, ZoneInfo(zone)).utcoffset().total_seconds() / HOUR
    except Exception:
        return None


def _local_zone(scan: TableScan) -> str | None:
    """Plain timestamps that sit a whole country's UTC offset ahead of now were written in local time.

    How far ahead the newest row is gives the offset minus the row's age, so with data half an hour old India looks like
    Pakistan. Neighbouring offsets are therefore settled by evidence: the database's own time zone, then this machine's,
    then the most common case (India), then the nearest offset."""
    if scan.ts is None or scan.ts.type not in NAIVE or scan.raw_age is None or scan.future < 5:
        return None
    ahead, now = -scan.raw_age / HOUR, scan.clock.now
    fits = [off for off in sorted(LOCAL_OFFSETS) if off - 1 <= ahead <= off + 0.05]
    if not fits:
        return None
    server = scan.conn.server_timezone()
    if server and _offset(server, now) in fits:
        return server
    here = dt.datetime.fromtimestamp(now).astimezone().utcoffset().total_seconds() / HOUR
    return LOCAL_OFFSETS[here if here in fits else 5.5 if 5.5 in fits else fits[0]]


def scan_table(conn: Connector, dataset: str, days: int, now: float) -> tuple[TableReport, int]:
    scan = TableScan(conn, dataset, days, now, conn.timezone)
    queries = 0
    try:
        out = scan.run()
        zone = _local_zone(scan) if out.column and out.rows else None
        if zone and conn.timezone == "UTC" and conn.dialect.name == "postgres":
            # Judge the table again as local time; otherwise its last hours look like the future and its days are shifted.
            queries, first = scan.queries, scan
            conn.timezone = zone
            try:
                scan = TableScan(conn, dataset, days, now, zone)
                out = scan.run()
            finally:
                conn.timezone = "UTC"
            out.timezone = zone
            out.findings.insert(0, Finding(
                "medium", "timezone", dataset, f"{first.ts.name} is stored in local time, without a time zone",
                f"Read as UTC, its newest row is {-first.raw_age / HOUR:.1f} hours in the future, so any tool that assumes "
                f"UTC will be wrong. It was read here as {zone}, which is inferred: if your servers use another zone, set "
                "that one as timezone: on the connection.",
                f"SELECT MAX({first.ts.name}), CURRENT_TIMESTAMP FROM {conn.dialect.table(dataset)}"))
    except ConnectorError as exc:
        out = scan.out
        out.error, out.findings = str(exc), []
    return out, queries + scan.queries


def run_scan(conn: Connector, datasets: list[str], days: int = 28, max_tables: int = 200, now: float | None = None,
             progress: Callable[[int, int, TableReport], None] | None = None) -> Report:
    began = time.monotonic()
    now = now or time.time()
    chosen = datasets[:max_tables]
    report = Report(conn.name, dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y-%m-%d %H:%M UTC"), days, [],
                    skipped=len(datasets) - len(chosen))
    for i, dataset in enumerate(chosen, 1):
        table, queries = scan_table(conn, dataset, days, now)
        report.tables.append(table)
        report.queries += queries
        if progress:
            progress(i, len(chosen), table)
    report.seconds = round(time.monotonic() - began, 1)
    return report
