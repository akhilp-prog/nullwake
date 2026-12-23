"""`nullwake` command-line interface."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path


def _alembic_config():
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    return cfg


def cmd_migrate(args) -> int:
    import os

    from alembic import command
    command.upgrade(_alembic_config(), "head")
    print("database is at the latest migration")
    password = os.environ.get("NULLWAKE_APP_DB_PASSWORD", "")
    if password:
        from sqlalchemy import create_engine

        from .config import get_settings
        from .dbroles import ensure_app_role
        role = os.environ.get("NULLWAKE_APP_DB_USER", "nullwake_app")
        engine = create_engine(get_settings().database_url)
        try:
            ensure_app_role(engine, role, password)
        finally:
            engine.dispose()
        print(f"runtime role {role} can read and write rows only (no schema changes, no superuser)")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    from .config import get_settings
    from .logging_setup import configure
    configure(get_settings().log_level)
    uvicorn.run("nullwake.app:create_app", factory=True, host=args.host, port=args.port, proxy_headers=False,
                log_config=None, workers=args.workers)
    return 0


def cmd_worker(args) -> int:
    from .config import get_settings
    from .logging_setup import configure
    from .worker import run_forever
    settings = get_settings()
    configure(settings.log_level)
    run_forever(settings, once=args.once)
    return 0


def cmd_worker_health(args) -> int:
    """Container health check: exit 0 only if a worker process on this host reported in recently."""
    import socket

    from sqlalchemy import func, select

    from .config import get_settings
    from .db import session_factory
    from .models import WorkerHeartbeat
    settings = get_settings()
    max_age = args.max_age or settings.stall_seconds + 60
    with session_factory()() as db:
        age = db.scalar(select(func.extract("epoch", func.now() - func.max(WorkerHeartbeat.heartbeat_at)))
                        .where(WorkerHeartbeat.worker_id.like(f"{socket.gethostname()}:%")))
    age = float(age) if age is not None else None
    if age is None or age > max_age:
        print(f"unhealthy: last heartbeat {'never' if age is None else f'{age:.0f}s ago'} (max {max_age}s)")
        return 1
    print(f"healthy: last heartbeat {age:.0f}s ago")
    return 0


def cmd_user(args) -> int:
    from .db import session_scope
    from .security import upsert_user
    if args.delete:
        return _delete_user(args.email)
    if not args.role:
        print("error: --role is required unless --delete is given", file=sys.stderr)
        return 2
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password (14+ characters): ")
        if password != getpass.getpass("Repeat password: "):
            print("passwords differ", file=sys.stderr)
            return 2
    try:
        with session_scope() as db:
            upsert_user(db, args.email, args.role, password, args.name or "")
            from .engine import audit
            audit(db, "cli", "user.upsert", f"user/{args.email.lower()}", role=args.role)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"saved {args.email.lower()} as {args.role}; existing sessions revoked")
    return 0


def _delete_user(email: str) -> int:
    """Erase an account (for example a GDPR or DPDP erasure request). Sessions go with it, API tokens it created are
    revoked, and the audit log keeps history."""
    from sqlalchemy import select, update

    from .db import session_scope
    from .engine import audit
    from .models import ApiToken, User, utcnow
    email = email.strip().lower()
    with session_scope() as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            print(f"error: no user {email}", file=sys.stderr)
            return 1
        revoked = db.execute(update(ApiToken).where(ApiToken.created_by == email, ApiToken.revoked_at.is_(None))
                             .values(revoked_at=utcnow())).rowcount
        db.delete(user)
        audit(db, "cli", "user.delete", f"user/{email}", tokens_revoked=revoked)
    print(f"deleted {email}, their sessions and {revoked} API token(s) they created")
    return 0


def cmd_apply(args) -> int:
    from sqlalchemy import select
    from .contracts import ContractError, load_bundle
    from .db import session_scope
    from .engine import apply_bundle
    from .models import Connection
    try:
        with session_scope() as db:
            known = dict(db.execute(select(Connection.name, Connection.type)).all())
            bundle = load_bundle(args.paths, known)
            if args.dry_run:
                print(f"valid: {len(bundle.contracts)} contract(s), "
                      f"{sum(len(c.monitors) for c in bundle.contracts)} check(s)")
                db.rollback()
                return 0
            summary = apply_bundle(db, bundle, args.actor, prune=args.prune)
    except (ContractError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for key, items in summary.as_dict().items():
        for item in items:
            print(f"{key:>9}  {item}")
    return 0


def cmd_check(args) -> int:
    """Run contracts directly against the warehouse (no Nullwake server needed). Exit 1 on any failure."""
    from .connectors import ConnectorError, open_connector
    from .contracts import ContractError, load_bundle
    from .monitors import Result, evaluate
    try:
        bundle = load_bundle(args.paths)
    except ContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    conns = {c.name: c for c in bundle.connections}
    contracts = [c for c in bundle.contracts if not args.contract or c.name in args.contract]
    results, failed = [], False
    for contract in contracts:
        conn_def = conns.get(contract.connection)
        if conn_def is None:
            print(f"error: contract {contract.name} uses connection '{contract.connection}' which is not in the given files",
                  file=sys.stderr)
            return 2
        try:
            conn = open_connector(conn_def.name, conn_def.type, conn_def.spec, args.timeout)
        except ConnectorError as exc:
            checks = [(m, Result("error", str(exc))) for m in contract.monitors]
        else:
            with conn:
                checks = [(m, evaluate(conn, m.kind, m.dataset, m.params)) for m in contract.monitors]
        for m, r in checks:
            failed |= r.status != "pass"
            results.append({"check": m.name, "kind": m.kind, "severity": m.severity, "status": r.status,
                            "message": r.message, "value": r.value})
    if args.format == "json":
        print(json.dumps({"passed": not failed, "results": results}, indent=2))
    else:
        width = max((len(r["check"]) for r in results), default=10)
        for r in results:
            mark = {"pass": "PASS", "fail": "FAIL", "error": "ERR "}[r["status"]]
            print(f"{mark}  {r['check']:<{width}}  {r['message']}")
        print(f"\n{sum(r['status'] == 'pass' for r in results)}/{len(results)} checks passed")
    return 1 if failed else 0


def cmd_init(args) -> int:
    """Draft starter contracts from the warehouse's own table definitions."""
    from .connectors import ConnectorError, open_connector
    from .contracts import ContractError, load_bundle
    from .dbt import ManifestError, load_manifest, select
    from .init import run_init
    if not args.schema and not args.table and not args.dbt:
        print("error: give --schema SCHEMA, --table SCHEMA.TABLE and/or --dbt target/manifest.json", file=sys.stderr)
        return 2
    if args.select and not args.dbt:
        print("error: --select only applies with --dbt", file=sys.stderr)
        return 2
    try:
        bundle = load_bundle([args.connection_file])
    except ContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    conns = [c for c in bundle.connections if not args.connection or c.name == args.connection]
    if len(conns) != 1:
        names = ", ".join(c.name for c in bundle.connections) or "none"
        print(f"error: expected exactly one Connection in {args.connection_file} (found: {names}); "
              "pick one with --connection NAME", file=sys.stderr)
        return 2
    conn_def = conns[0]
    out_dir = Path(args.out)
    dbt_tables = []
    if args.dbt:
        try:
            dbt_tables = select(load_manifest(Path(args.dbt), three_part=conn_def.type != "postgres", dialect=conn_def.type),
                                args.select or [])
        except ManifestError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not dbt_tables:
            print("error: no dbt models, snapshots, seeds or sources matched"
                  + (f" --select {' '.join(args.select)}" if args.select else ""), file=sys.stderr)
            return 2
    try:
        with open_connector(conn_def.name, conn_def.type, conn_def.spec, args.timeout) as conn:
            written, skipped = run_init(conn, conn_def.name, args.schema or [], args.table or [], out_dir,
                                        args.owner, args.force, args.interval, dbt_tables)
    except ConnectorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for path, draft in written:
        print(f"wrote {path}  ({draft.dataset})")
        for note in draft.notes:
            print(f"      note: {note}")
    for msg in skipped:
        print(f"skipped {msg}")
    if not written:
        return 1
    print(f"\n{len(written)} contract(s) drafted. Review the TODOs, then try them against the warehouse:\n"
          f"  nullwake check {args.connection_file} {out_dir}/")
    return 0


def cmd_scan(args) -> int:
    """One read-only look at a warehouse, compared with its own history. Needs no server and no contracts."""
    import yaml

    from .connectors import ConnectorError, open_connector
    from .contracts import ContractError, load_bundle, parse_connection
    from .init import Hints, draft_contract
    from .report import headline, render, steps
    from .scan import run_scan
    if bool(args.connection_file) == bool(args.dsn_env):
        print("error: give a connection file, or --dsn-env NAME for Postgres (the name of an environment variable "
              "that holds the connection string)", file=sys.stderr)
        return 2
    written_conn = None
    try:
        if args.dsn_env:
            if "=" in args.dsn_env or ":" in args.dsn_env:  # never echo it: it is probably a password
                print("error: --dsn-env takes the NAME of an environment variable, not the connection string itself",
                      file=sys.stderr)
                return 2
            spec = {"type": "postgres", "dsnEnv": args.dsn_env}
            if args.timezone:
                spec["timezone"] = args.timezone
            written_conn = {"apiVersion": "nullwake/v1", "kind": "Connection", "metadata": {"name": "warehouse"}, "spec": spec}
            conn_def = parse_connection(written_conn, "--dsn-env")
        else:
            conns = [c for c in load_bundle([args.connection_file]).connections
                     if not args.connection or c.name == args.connection]
            if len(conns) != 1:
                print(f"error: expected exactly one Connection in {args.connection_file}; pick one with --connection NAME",
                      file=sys.stderr)
                return 2
            conn_def = conns[0]
            if args.timezone:
                conn_def.spec["timezone"] = args.timezone
        with open_connector(conn_def.name, conn_def.type, conn_def.spec, args.timeout) as conn:
            datasets = list(args.table or [])
            for schema in args.schema or ([] if datasets else conn.schemas()):
                datasets += [f"{schema}.{t}" for t in conn.tables(schema)]
            if not datasets:
                print("error: no tables found that this role can read", file=sys.stderr)
                return 1

            def progress(i, total, t):
                if args.format == "text":
                    n = sum(f.severity != "low" for f in t.findings)
                    state = "could not read" if t.error else f"{n} problem{'s' if n != 1 else ''}" if n else "ok"
                    print(f"[{i}/{total}] {t.dataset}: {state}", file=sys.stderr)
            report = run_scan(conn, datasets, args.days, args.max_tables, progress=progress)
            conn_path = args.connection_file
            if args.contracts:
                out_dir = Path(args.contracts)
                out_dir.mkdir(parents=True, exist_ok=True)
                taken: set[str] = set()
                for t in report.tables:
                    if t.error or not t.days:  # unreadable, no arrival column, or not in use
                        continue
                    hints = Hints(source="nullwake scan", unique_key=[t.key] if t.key else [],
                                  max_age_minutes=t.max_age_minutes)
                    draft = draft_contract(conn_def.name, t.dataset, conn.columns(t.dataset),
                                           conn.primary_key(t.dataset), args.owner, taken, hints=hints)
                    path = out_dir / f"{draft.name}.yaml"
                    if not path.exists() or args.force:
                        path.write_text(draft.yaml)
                if written_conn:
                    local = next((t.timezone for t in report.tables if t.timezone), None)
                    if local:  # only affects timestamps stored without a zone
                        written_conn["spec"]["timezone"] = local
                    conn_path = str(out_dir.parent / "nullwake-connection.yaml")
                    if not Path(conn_path).exists() or args.force:
                        Path(conn_path).write_text(yaml.safe_dump(written_conn, sort_keys=False))
    except (ContractError, ConnectorError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(f"\n{headline(report)}\n")
        for f in report.findings:
            print(f"{f.severity.upper():<6}  {f.table}: {f.title}")
    if args.out:
        Path(args.out).write_text(render(report, steps(args.contracts, conn_path)), encoding="utf-8")
        if args.format == "text":
            print(f"\nReport: {args.out}")
    if args.contracts and args.format == "text":
        print(f"Drafted checks: {args.contracts}/  (try them: nullwake check {conn_path} {args.contracts}/)")
    if args.fail_on_high and any(f.severity == "high" for f in report.findings):
        return 3
    return 0 if report.scanned else 1


def cmd_mcp(args) -> int:
    from .mcp import serve
    return serve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nullwake", description="Data reliability that runs inside your network.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(fn=cmd_migrate)
    p = sub.add_parser("serve", help="run the web UI and API")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--workers", type=int, default=1)
    p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("worker", help="run the scheduler/worker loop")
    p.add_argument("--once", action="store_true", help="run one scheduling pass and exit")
    p.set_defaults(fn=cmd_worker)
    p = sub.add_parser("worker-health", help="exit 0 if this host's worker reported in recently (container health)")
    p.add_argument("--max-age", type=int, default=0, help="seconds; default: the stall limit + 60")
    p.set_defaults(fn=cmd_worker_health)
    p = sub.add_parser("user", help="create or update a user (resets password, revokes sessions), or --delete one")
    p.add_argument("email")
    p.add_argument("--role", choices=("viewer", "editor", "admin"))
    p.add_argument("--delete", action="store_true", help="delete the user and their sessions")
    p.add_argument("--name")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    p.set_defaults(fn=cmd_user)
    p = sub.add_parser("apply", help="apply Connection/DataContract/AlertChannel YAML to the server database")
    p.add_argument("paths", nargs="+")
    p.add_argument("--prune", action="store_true", help="delete contracts that are not in the given files")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--actor", default="cli")
    p.set_defaults(fn=cmd_apply)
    p = sub.add_parser("check", help="run contracts directly against the warehouse; exit 1 on failure (CI)")
    p.add_argument("paths", nargs="+")
    p.add_argument("--contract", action="append", help="only run this contract (repeatable)")
    p.add_argument("--format", choices=("text", "json"), default="text")
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("init", help="draft contracts from the warehouse's table definitions")
    p.add_argument("connection_file", help="YAML file with the Connection to read from")
    p.add_argument("--connection", help="connection name, if the file holds more than one")
    p.add_argument("--schema", action="append", help="draft a contract for every table in this schema (repeatable)")
    p.add_argument("--table", action="append", help="draft a contract for this table, e.g. analytics.orders (repeatable)")
    p.add_argument("--dbt", metavar="MANIFEST", help="draft from a dbt manifest (target/manifest.json): its tests, "
                   "source freshness and owners become checks")
    p.add_argument("--select", action="append", help="with --dbt: a model or source table name, tag:NAME or "
                   "source:NAME (repeatable)")
    p.add_argument("--out", default="contracts", help="directory to write contracts to (default: contracts)")
    p.add_argument("--owner", default="data-team@example.com", help="owner written into each contract")
    p.add_argument("--interval", type=int, default=60, help="check interval in minutes (default: 60)")
    p.add_argument("--force", action="store_true", help="overwrite existing contract files")
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("scan", help="find what is already wrong in a warehouse: one read-only pass, no server needed")
    p.add_argument("connection_file", nargs="?", help="YAML file with the Connection to scan")
    p.add_argument("--dsn-env", metavar="NAME", help="Postgres only: environment variable holding the connection string, "
                   "instead of a connection file")
    p.add_argument("--connection", help="connection name, if the file holds more than one")
    p.add_argument("--schema", action="append", help="schema to scan (repeatable; default: every schema this role can "
                   "read; required for BigQuery)")
    p.add_argument("--table", action="append", help="scan only this table, e.g. analytics.orders (repeatable)")
    p.add_argument("--days", type=int, default=28, choices=range(14, 61), metavar="14-60", help="history to compare with")
    p.add_argument("--max-tables", type=int, default=200)
    p.add_argument("--timezone", help="time zone of timestamps stored without one, e.g. Asia/Kolkata (default: UTC)")
    p.add_argument("--out", default="nullwake-report.html", help="HTML report to write ('' for none)")
    p.add_argument("--contracts", metavar="DIR", help="also draft a contract per table, with limits learned by the scan")
    p.add_argument("--owner", default="data-team@example.com", help="owner written into drafted contracts")
    p.add_argument("--force", action="store_true", help="overwrite existing contract files")
    p.add_argument("--format", choices=("text", "json"), default="text")
    p.add_argument("--fail-on-high", action="store_true", help="exit 3 if anything needs fixing first (for CI)")
    p.add_argument("--timeout", type=int, default=60, help="seconds allowed per query")
    p.set_defaults(fn=cmd_scan)
    p = sub.add_parser("mcp", help="MCP server (stdio) so AI agents can ask whether a table is safe to use; needs "
                       "NULLWAKE_URL and NULLWAKE_API_TOKEN (a viewer token)")
    p.set_defaults(fn=cmd_mcp)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
