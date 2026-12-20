import asyncio
import json
import logging
from pathlib import Path
from shutil import copytree
from uuid import uuid4

import pytest
from conftest import service

from sunfield.store import Store

pytestmark = pytest.mark.asyncio
MANAGER = {"care_manager": "Alvarez R."}


async def test_new_app_same_database_and_reimport(url):
    async with service(url) as client:
        item = (await client.get("/v1/worklist", params=MANAGER)).json()["items"][0]
        body = {
            "member_id": item["member_id"],
            "event_id": str(uuid4()),
            "contacted_at": "2026-12-19T12:34:56Z",
            "outcome": "voicemail",
        }
        assert (await client.post("/v1/outcomes", json=body)).status_code == 201
        before = (await client.get("/admin/status")).json()

    # Fresh engine, new application lifespan and an automatic startup replay.
    async with service(url) as restarted:
        assert (await restarted.get("/admin/status")).json() == before
        result = (await restarted.get("/v1/members/" + item["member_id"])).json()
        assert result["last_contact_at"] == "2026-12-19T12:34:56.000000Z"
        assert result["provenance"]["last_contact"] == {"event_id": body["event_id"]}
        assert (await restarted.post("/v1/outcomes", json=body)).status_code == 200


async def test_parallel_delivery_one_effect_per_tenant(url):
    stores = [Store(url) for _ in range(3)]
    try:
        await asyncio.gather(*(s.initialize() for s in stores))
        results = await asyncio.gather(*(s.ingest("a", Path("data")) for s in stores))
        assert sorted(r["new_events"] for r in results) == [0, 0, 123]
        member = (await stores[0].search("a", "Alvarez R.", True))[0]
        event_id = str(uuid4())
        retries = await asyncio.gather(
            *(
                s.record(
                    "a",
                    member["member_id"],
                    "2026-12-20T00:00:00.000000Z",
                    "reached",
                    event_id,
                )
                for s in stores
            )
        )
        assert sorted(retries) == [False, True, True]
        assert (await stores[1].status("a"))["counts"]["outcomes"] == 1
    finally:
        await asyncio.gather(*(s.close() for s in stores))


async def test_auth_scope_and_identical_source_keys(url):
    tokens = {"one": uuid4().hex, "two": uuid4().hex}
    a, b = [{"Authorization": "Bearer " + t} for t in tokens.values()]
    async with service(url, tokens=tokens) as client:
        for path in ("/admin/status", "/v1/members/SYN-M-110616", "/v1/worklist"):
            assert (await client.get(path, params=MANAGER)).status_code == 401
        assert (
            await client.post("/admin/ingest", headers={"Authorization": "Bearer bad"})
        ).status_code == 401
        assert (await client.get("/admin/status", headers=b)).json()["counts"][
            "members"
        ] == 0
        assert (await client.post("/admin/ingest", headers=b)).status_code == 200
        path = "/v1/members/SYN-M-110616"
        one = (await client.get(path, headers=a)).json()
        two = (await client.get(path, headers=b)).json()
        assert one["member_id"] != two["member_id"]
        assert (
            await client.get("/v1/members/" + one["member_id"], headers=b)
        ).status_code == 404
        event = {
            "event_id": str(uuid4()),
            "member_id": one["member_id"],
            "contacted_at": "2026-12-18T00:00:00Z",
            "outcome": "reached",
        }
        assert (
            await client.post("/v1/outcomes", json=event, headers=b)
        ).status_code == 404
        assert (
            await client.post("/v1/outcomes", json=event, headers=a)
        ).status_code == 201
        assert (await client.get(path, headers=b)).json() == two
        event["member_id"] = two["member_id"]
        assert (
            await client.post("/v1/outcomes", json=event, headers=b)
        ).status_code == 201


async def test_failed_batch_retains_prior_projection_and_recovers(url, tmp_path):
    directory = copytree("data", tmp_path / "input")
    async with service(url, data_dir=directory) as client:
        old = (await client.get("/admin/status")).json()
        file = directory / "recent_claims.json"
        original = file.read_bytes()
        file.write_text('{"data":[{"sensitive":"not-for-logs"}]}')
        assert (await client.post("/admin/ingest")).status_code == 422
        assert (await client.get("/ready")).status_code == 503
        assert (await client.get("/health")).status_code == 200
        after = (await client.get("/admin/status")).json()
        assert after["runs"][0]["error"] == "invalid_claims"
        assert after["counts"] == old["counts"]
        file.write_bytes(original)
        assert (await client.post("/admin/ingest")).status_code == 200
        assert (await client.get("/ready")).status_code == 200


async def test_member_values_absent_from_logs(client, caplog):
    caplog.set_level(logging.INFO, logger="sunfield.api")
    secret = "SYN-M-110616"
    await client.get(f"/v1/members/{secret}")
    await client.get(f"/v1/worklist?care_manager={secret}")
    await client.get(f"/unmatched/{secret}")
    bad = await client.post("/v1/outcomes", json={"member_id": secret})
    assert secret not in bad.text
    records = [r.getMessage() for r in caplog.records if r.name == "sunfield.api"]
    assert len(records) >= 4
    for entry in records:
        assert secret not in entry
        assert set(json.loads(entry)) == {"event", "route", "status", "duration_ms"}
