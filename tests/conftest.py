import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

DATABASE = os.getenv("TEST_DATABASE_URL")


@pytest_asyncio.fixture(params=["sqlite", "postgres"] if DATABASE else ["sqlite"])
async def url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path}/local.db"
        return

    # Each test gets a new isolated schema, including after a simulated restart.
    pg = make_url(DATABASE).set(drivername="postgresql+psycopg")
    engine = create_async_engine(pg)
    name = "test_" + uuid4().hex
    async with engine.begin() as db:
        await db.execute(text(f"CREATE SCHEMA {name}"))
    try:
        test_url = pg.update_query_dict({"options": f"-csearch_path={name}"})
        yield test_url.render_as_string(hide_password=False)
    finally:
        async with engine.begin() as db:
            await db.execute(text(f"DROP SCHEMA {name} CASCADE"))
        await engine.dispose()


@asynccontextmanager
async def service(url, **options):
    from sunfield.api import create_app

    app = create_app(database_url=url, **options)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session,
    ):
        yield session


@pytest_asyncio.fixture
async def client(url):
    async with service(url) as session:
        yield session
