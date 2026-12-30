"""One-time, single-worker PostgreSQL transfer. No HTTP management endpoints."""
import asyncio
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager

from sqlalchemy import create_engine, String
from sqlalchemy.engine import make_url
from starlette.responses import JSONResponse

from . import db, main

app = main.app
source = db.engine
stage = "startup"
PHASE = "SELECT phase FROM flowly_transfer.receipt WHERE id=1"
QUERIES = {}
QUERIES["cols"] = """
SELECT c.relname AS tbl, a.attname AS col, format_type(a.atttypid, a.atttypmod) AS typ, a.attnotnull AS required,
 coalesce(pg_get_expr(d.adbin, d.adrelid),'') AS def, a.attidentity AS idtype, a.attgenerated AS gen
FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
LEFT JOIN pg_attrdef d ON a.attrelid=d.adrelid AND a.attnum=d.adnum
WHERE c.relnamespace='public'::regnamespace AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
ORDER BY c.relname, a.attnum
"""
QUERIES["keys"] = """
SELECT c.relname AS tbl, con.conname AS name, con.contype AS kind, pg_get_constraintdef(con.oid) AS def
FROM pg_class c JOIN pg_constraint con ON con.conrelid=c.oid
WHERE c.relnamespace='public'::regnamespace AND c.relkind='r' AND con.contype<>'n'
UNION ALL
SELECT tablename, indexname, 'i', indexdef FROM pg_indexes i WHERE schemaname='public' AND NOT EXISTS
(SELECT FROM pg_constraint k WHERE k.conindid=(quote_ident(schemaname)||'.'||quote_ident(indexname))::regclass AND k.contype IN ('p','u','x'))
ORDER BY 1,2
"""
QUERIES["seq"] = """
SELECT s.relname AS name, format_type(q.seqtypid,NULL) AS typ,q.seqstart,q.seqincrement,q.seqmin,q.seqmax,q.seqcache,q.seqcycle,
 c.relname AS tbl, a.attname AS col FROM pg_class s
 JOIN pg_sequence q ON s.oid=q.seqrelid
 LEFT JOIN pg_depend d ON s.oid=d.objid AND d.classid='pg_class'::regclass AND d.deptype='a'
 LEFT JOIN pg_class c ON d.refobjid=c.oid LEFT JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=d.refobjsubid
WHERE s.relnamespace='public'::regnamespace AND s.relkind='S' ORDER BY 1
"""


def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def read_phase():
    with target.connect() as con:
        return con.exec_driver_sql(PHASE).scalar_one()


def update(con, phase, info):
    con.exec_driver_sql(
        "UPDATE flowly_transfer.receipt SET phase=%s, details=%s::jsonb, "
        "changed_at=clock_timestamp() WHERE id=1", (phase, json.dumps(info))
    )


def copy_table(table, src, dst):
    global stage
    cols = ", ".join(f'"{c.name}"' for c in table.columns)
    order = ", ".join(f'"{c.name}"' + (' COLLATE "C"' if isinstance(c.type, String) else '')
                      for c in table.primary_key.columns)
    name = f'public."{table.name}"'
    export = f"COPY (SELECT {cols} FROM {name} ORDER BY {order}) TO STDOUT (FORMAT BINARY)"
    insert = f"COPY {name} ({cols}) FROM STDIN (FORMAT BINARY)"
    incoming, outgoing = hashlib.sha256(), hashlib.sha256()
    stage = "copy " + table.name
    with src.cursor() as reader, dst.cursor() as writer:
        with reader.copy(export) as stream, writer.copy(insert) as sink:
            for block in stream:
                incoming.update(block)
                sink.write(block)
        n = reader.rowcount
        check(n >= 0 and n == writer.rowcount, "copy count")
    stage = "verify " + table.name
    with dst.cursor() as reader:
        with reader.copy(export) as stream:
            for block in stream:
                outgoing.update(block)
        check(reader.rowcount == n and incoming.digest() == outgoing.digest(), "checksum")
    return {"rows": n, "sha256": incoming.hexdigest()}


def transfer(preview):
    global stage
    start = time.monotonic()
    tables = db.Base.metadata.sorted_tables
    stage = "check source"
    with source.begin() as old, target.connect() as new:
        tx = new.begin()
        try:
            expected = "inspect" if preview else "copy"
            check(new.exec_driver_sql(PHASE + " FOR UPDATE").scalar_one() == expected, "phase")
            for con in (old, new):
                con.exec_driver_sql("SET LOCAL lock_timeout='4s'")
                con.exec_driver_sql("SET LOCAL statement_timeout='90s'")
                con.exec_driver_sql("SET LOCAL timezone='UTC'")
            check(old.dialect.server_version_info[0] == new.dialect.server_version_info[0], "versions")
            check(old.exec_driver_sql("SELECT count(*) FROM pg_largeobject_metadata").scalar_one() == 0, "large objects")
            check(not old.exec_driver_sql("""
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('information_schema','pg_catalog','pg_toast')
                  AND n.nspname !~ '^pg_(toast_)?temp_'
                  AND (c.relkind IN ('r','p','m','v','f') OR c.relrowsecurity)
                  AND NOT (n.nspname='public' AND c.relkind='r' AND NOT c.relrowsecurity)
                  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid
                                  AND d.classid='pg_class'::regclass AND d.deptype='e')
                LIMIT 1
            """).first(), "extra relations")
            check(not old.exec_driver_sql("""
                SELECT 1 FROM pg_trigger g JOIN pg_class c ON c.oid=g.tgrelid
                WHERE c.relnamespace='public'::regnamespace AND NOT g.tgisinternal
            """).first(), "triggers")
            check(not new.exec_driver_sql("""
                SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace
                AND relkind IN ('r','p','S','v','m','f')
            """).first(), "target populated")
            stage = "schema"
            db.Base.metadata.create_all(new, checkfirst=False)
            names = ", ".join(f'public."{t.name}"' for t in tables)
            if not preview:
                stage = "lock writes"
                old.exec_driver_sql("LOCK TABLE " + names + " IN SHARE MODE")
            counts = {}
            for key, sql in QUERIES.items():
                stage = "compare " + key
                before, after = (set(map(tuple, c.exec_driver_sql(sql).all())) for c in (old, new))
                if before != after:
                    changed = {row[0] for row in before ^ after}
                    stage += " " + ",".join(sorted(changed & set(db.Base.metadata.tables)))[:150]
                    raise RuntimeError("schema differs")
                counts[key] = len(before)
            stage = "inventory"
            counts["tables"] = len(tables)
            counts["bytes"] = old.exec_driver_sql("""
                SELECT sum(pg_total_relation_size(oid)) FROM pg_class
                WHERE relnamespace='public'::regnamespace AND relkind='r'
            """).scalar_one()
            counts["bytes"] = int(counts["bytes"])
            if preview:
                tx.rollback()
                return counts
            counts["verified"] = {t.name: copy_table(t, old.connection.driver_connection,
                                                     new.connection.driver_connection) for t in tables}
            stage = "sequences"
            for seq, *_ in old.exec_driver_sql(QUERIES["seq"]):
                stmt = f'SELECT last_value,is_called FROM public."{seq}"'
                val, called = old.exec_driver_sql(stmt).one()
                new.exec_driver_sql("SELECT setval(%s::regclass,%s,%s)", ("public." + seq, val, called))
                check(tuple(new.exec_driver_sql(stmt).one()) == (val, called), "sequence mismatch")
            counts["duration_ms"] = int((time.monotonic() - start) * 1000)
            stage = "commit"
            update(new, "verified", counts)
            tx.commit()
            return counts
        finally:
            if tx.is_active:
                tx.rollback()


def run(preview):
    try:
        info = transfer(preview)
        if preview:
            with target.begin() as con:
                update(con, "ready", info)
    except Exception as exc:
        # Re-check the receipt under the same lock even if COMMIT acknowledgement was lost.
        with target.begin() as con:
            if con.exec_driver_sql(PHASE + " FOR UPDATE").scalar_one() in ("inspect", "copy"):
                update(con, "failed", {"stage": stage, "error": type(exc).__name__})
    return read_phase()


class Gate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global active
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        try:
            async with asyncio.timeout(25):
                while not open_gate.is_set():
                    await open_gate.wait()
        except TimeoutError:
            response = JSONResponse({"detail": "Database maintenance"}, status_code=503,
                                    headers={"Retry-After": "5"})
            return await response(scope, receive, send)
        active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            active -= 1


def activate():
    db.SessionLocal.configure(bind=target)
    main.engine = db.engine = target
    open_gate.set()
    print("FlowLy verified transfer active", flush=True)


async def watch():
    while True:
        try:
            phase = await asyncio.to_thread(read_phase)
            if phase == "inspect":
                phase = await asyncio.to_thread(run, True)
            if phase == "copy":
                open_gate.clear()
                while active:
                    await asyncio.sleep(0.05)
                phase = await asyncio.to_thread(run, False)
            if phase == "verified":
                activate()
                return
            if phase in ("ready", "failed"):
                open_gate.set()
        except Exception as exc:
            print("FlowLy transfer waiting", stage, type(exc).__name__, flush=True)
        await asyncio.sleep(4)


@asynccontextmanager
async def lifespan(_):
    phase = await asyncio.to_thread(read_phase)
    if phase == "verified":
        activate()
        yield
        return
    if phase != "copy":
        open_gate.set()
    task = asyncio.create_task(watch())
    try:
        yield
    finally:
        task.cancel()


if os.getenv("FLOWLY_COPY_TO"):
    url = make_url(os.environ["FLOWLY_COPY_TO"]).set(drivername="postgresql+psycopg")
    check(source.url.database == "flowly_api_db" and url.database == "flowly", "databases")
    check(url.host.endswith(".neon.tech") and url.query.get("sslmode") in ("require", "verify-full"), "TLS")
    target = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 12})
    active = 0
    open_gate = asyncio.Event()
    app.add_middleware(Gate)
    app.router.lifespan_context = lifespan
