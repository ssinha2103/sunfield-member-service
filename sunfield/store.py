"""Append-only input events and atomic, tenant-scoped golden projections."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .exports import InvalidExport, load_exports, utc_stamp
from .merge import merge_members

schema = MetaData()


def scoped_table(name: str, key: str, *columns: Column) -> Table:
    return Table(
        name,
        schema,
        Column("tenant", String, primary_key=True),
        Column(key, String, primary_key=True),
        *columns,
    )


events = scoped_table(
    "source_events",
    "fingerprint",
    Column("kind", String, nullable=False),
    Column("payload", JSON, nullable=False),
)
outreach = scoped_table("outcomes", "event_id", Column("payload", JSON, nullable=False))
aliases = scoped_table("aliases", "identifier", Column("member_id", String, nullable=False))
runs = Table(
    "ingest_runs",
    schema,
    Column("id", Integer, primary_key=True),
    Column("tenant", String, nullable=False, index=True),
    Column("summary", JSON, nullable=False),
)
golden = scoped_table(
    "members",
    "member_id",
    Column("manager", String, nullable=False),
    Column("contactable", Boolean, nullable=False),
    Column("review_required", Boolean, nullable=False),
    Column("risk", Integer, nullable=False),
    Column("gaps", Integer, nullable=False),
    Column("closed", Integer, nullable=False),
    Column("last_contact", String, nullable=False),
    Column("payload", JSON, nullable=False),
)
g = golden.c
# Empty string sorts before all UTC timestamps on both engines.
priority = (g.risk.desc(), g.gaps.desc(), g.last_contact, g.member_id)
Index("ix_worklist", g.tenant, g.manager, g.contactable, *priority)


def fingerprint(kind: str, row: dict) -> str:
    # Pagination and row position describe provenance, not event identity.
    content = {k: v for k, v in row.items() if k not in ("source_page", "source_row")}
    canonical = json.dumps([kind, content], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def public_member(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "_sms"}


def run_summary(
    error: str | None = None, members: int = 0, claims: int = 0, added: int = 0
) -> dict:
    return {
        "time": utc_stamp(datetime.now(UTC)),
        "status": "failed" if error else "success",
        "error": error,
        "member_rows": members,
        "claim_rows": claims,
        "new_events": added,
    }


class Store:
    def __init__(self, database_url: str):
        url = make_url(database_url)
        dialect = url.get_backend_name()
        if dialect in ("postgres", "postgresql"):
            url = url.set(drivername="postgresql+psycopg")
        elif dialect == "sqlite":
            if url.database and url.database != ":memory:":
                Path(url.database).parent.mkdir(parents=True, exist_ok=True)
            url = url.set(drivername="sqlite+aiosqlite")
        else:
            raise ValueError("unsupported database")
        self.engine = create_async_engine(url, hide_parameters=True, pool_pre_ping=True)

    @asynccontextmanager
    async def _write(self, tenant: str) -> AsyncIterator[AsyncConnection]:
        # Serialize read-modify-write across workers, including cold starts.
        async with self.engine.begin() as db:
            if db.dialect.name == "postgresql":
                await db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:scope))"),
                    {"scope": "sunfield:" + tenant},
                )
            else:
                await db.exec_driver_sql("BEGIN IMMEDIATE")
            yield db

    async def initialize(self) -> None:
        async with self._write("__schema__") as db:
            await db.run_sync(schema.create_all)
            # Replays skip projection. Upgrade pre-SMS tenants even if the files are unchanged.
            legacy = list(
                await db.scalars(
                    select(g.tenant).where(g.payload["_sms"].as_string().is_(None)).distinct()
                )
            )
        for tenant in legacy:
            async with self._write(tenant) as db:
                await self._project(db, tenant)

    async def close(self) -> None:
        await self.engine.dispose()

    @staticmethod
    def _recent(tenant: str):
        return select(runs.c.summary).where(runs.c.tenant == tenant).order_by(runs.c.id.desc())

    async def ready(self, tenant: str) -> bool:
        async with self.engine.connect() as db:
            last = await db.scalar(self._recent(tenant).limit(1))
            return bool(last and last["status"] == "success")

    async def ingest(self, tenant: str, directory: Path) -> dict:
        try:
            members, claims = await asyncio.to_thread(load_exports, directory)
        except InvalidExport as exc:
            async with self._write(tenant) as db:
                await db.execute(insert(runs).values(tenant=tenant, summary=run_summary(str(exc))))
            raise

        incoming = {}
        for kind, rows in (("member", members), ("claim", claims)):
            for row in rows:
                identity = fingerprint(kind, row)
                incoming.setdefault(
                    identity,
                    {"tenant": tenant, "fingerprint": identity, "kind": kind, "payload": row},
                )

        async with self._write(tenant) as db:
            known = await db.scalars(select(events.c.fingerprint).where(events.c.tenant == tenant))
            new = [incoming[key] for key in incoming.keys() - set(known)]
            last = await db.scalar(self._recent(tenant).limit(1))
            if new:
                await db.execute(insert(events), new)
                await self._project(db, tenant)
            summary = run_summary(None, len(members), len(claims), len(new))
            # Identical deliveries change no rows. Record recovery after a failed load.
            if new or not last or last["status"] == "failed":
                await db.execute(insert(runs).values(tenant=tenant, summary=summary))
            return {**summary, "replayed": not new}

    @staticmethod
    async def _project(db: AsyncConnection, tenant: str) -> None:
        sources = await db.execute(
            select(events.c.kind, events.c.payload).where(events.c.tenant == tenant)
        )
        rows = {"member": [], "claim": []}
        for kind, payload in sources:
            rows[kind].append(payload)
        contacts = await db.scalars(select(outreach.c.payload).where(outreach.c.tenant == tenant))
        records = merge_members(tenant, rows["member"], rows["claim"], list(contacts))
        await db.execute(delete(aliases).where(aliases.c.tenant == tenant))
        await db.execute(delete(golden).where(g.tenant == tenant))
        if not records:
            return
        await db.execute(
            insert(golden),
            [
                {
                    "tenant": tenant,
                    "member_id": r["member_id"],
                    "manager": r["care_manager"].casefold(),
                    "contactable": r["contactable"],
                    "review_required": r["review_required"],
                    "risk": r["risk_tier"],
                    "gaps": len(r["open_gaps"]),
                    "closed": len(r["closed_gaps"]),
                    "last_contact": r["last_contact_at"] or "",
                    "payload": r,
                }
                for r in records
            ],
        )
        await db.execute(
            insert(aliases),
            [
                {"tenant": tenant, "identifier": key, "member_id": r["member_id"]}
                for r in records
                for key in [*r["source_keys"], r["member_id"]]
            ],
        )

    async def find(self, tenant: str, identifier: str) -> dict | None:
        lookup = (
            select(aliases.c.member_id)
            .where(aliases.c.tenant == tenant, aliases.c.identifier == identifier)
            .scalar_subquery()
        )
        async with self.engine.connect() as db:
            row = await db.scalar(
                select(g.payload).where(g.tenant == tenant, g.member_id == lookup)
            )
            return public_member(row) if row else None

    async def search(self, tenant: str, care_manager: str, worklist: bool) -> list[dict]:
        query = select(g.payload).where(
            g.tenant == tenant,
            g.manager == care_manager.strip().casefold(),
            g.contactable.is_(True),
        )
        if worklist:
            query = query.where(g.gaps > 0).order_by(*priority)
        else:
            query = query.order_by(g.member_id)
        async with self.engine.connect() as db:
            return [public_member(row) for row in await db.scalars(query)]

    async def sms_snapshot(self, tenant: str) -> list[dict] | None:
        # Hold the same tenant lock as ingest while reading readiness and all owners.
        async with self._write(tenant) as db:
            last = await db.scalar(self._recent(tenant).limit(1))
            if not last or last["status"] != "success":
                return None
            query = select(g.payload).where(g.tenant == tenant).order_by(g.member_id)
            rows = list(await db.scalars(query))
            return rows if all("_sms" in row for row in rows) else None

    async def record(
        self, tenant: str, member_id: str, contacted_at: str, outcome: str, event_id: str
    ) -> bool:
        async with self._write(tenant) as db:
            prior = await db.scalar(
                select(outreach.c.payload).where(
                    outreach.c.tenant == tenant, outreach.c.event_id == event_id
                )
            )
            if prior:
                if (prior["member_id"], prior["contacted_at"], prior["outcome"]) != (
                    member_id,
                    contacted_at,
                    outcome,
                ):
                    raise ValueError("event_conflict")
                return True
            member = await db.scalar(
                select(g.payload).where(g.tenant == tenant, g.member_id == member_id)
            )
            if not member:
                raise LookupError("not_found")
            if not member["contactable"]:
                raise ValueError("outreach_blocked")
            payload = {
                "event_id": event_id,
                "member_id": member_id,
                "member_key": member["member_key"],
                "contacted_at": contacted_at,
                "outcome": outcome,
            }
            await db.execute(
                insert(outreach).values(tenant=tenant, event_id=event_id, payload=payload)
            )
            await self._project(db, tenant)
            return False

    async def status(self, tenant: str) -> dict:
        def count(table: Table, *conditions):
            return (
                select(func.count())
                .select_from(table)
                .where(table.c.tenant == tenant, *conditions)
                .scalar_subquery()
            )

        totals = select(
            func.count().label("members"),
            (count(aliases) - func.count()).label("source_keys"),
            func.count().filter(g.contactable).label("contactable"),
            func.count().filter(g.contactable, g.gaps > 0).label("eligible"),
            func.count().filter(g.review_required).label("review_required"),
            func.coalesce(func.sum(g.gaps), 0).label("open_gaps"),
            func.coalesce(func.sum(g.closed), 0).label("closed_gaps"),
            count(events, events.c.kind == "claim").label("claims"),
            count(outreach).label("outcomes"),
        ).where(g.tenant == tenant)
        async with self.engine.connect() as db:
            counts = (await db.execute(totals)).mappings().one()
            recent = list(await db.scalars(self._recent(tenant).limit(20)))
            return {"tenant": tenant, "counts": dict(counts), "runs": recent}
