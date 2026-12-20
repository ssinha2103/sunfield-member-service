from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio
ALVAREZ = {"care_manager": "Alvarez R."}


async def member(client: AsyncClient, identifier: str) -> dict:
    response = await client.get(f"/v1/members/{identifier}")
    assert response.status_code == 200
    return response.json()


def event(member_id: str) -> dict:
    return {
        "member_id": member_id,
        "event_id": str(uuid4()),
        "contacted_at": "2026-12-12T09:30:00+05:30",
        "outcome": "reached",
    }


async def test_service_and_replay(client: AsyncClient) -> None:
    for path in ("/health", "/ready", "/admin", "/docs"):
        assert (await client.get(path)).status_code == 200
    paths = (await client.get("/openapi.json")).json()["paths"]
    assert "get" in paths["/v1/worklist"] and "post" in paths["/v1/outcomes"]
    status = (await client.get("/admin/status")).json()
    assert status["tenant"] == "sunfield" and status["runs"]
    expected = {
        "source_keys": 115,
        "members": 112,
        "claims": 8,
        "outcomes": 0,
        "contactable": 67,
        "eligible": 66,
        "review_required": 0,
        "open_gaps": 125,
        "closed_gaps": 4,
    }
    assert expected.items() <= status["counts"].items()
    before = (await client.get("/v1/worklist", params=ALVAREZ)).json()
    replay = await client.post("/admin/ingest")
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert (await client.get("/admin/status")).json()["counts"] == status["counts"]
    assert (await client.get("/v1/worklist", params=ALVAREZ)).json() == before


async def test_manager_search_and_priority_after_claims(client: AsyncClient) -> None:
    search = (await client.get("/v1/members", params=ALVAREZ)).json()
    assert search["total"] == len(search["items"]) == 20
    assert all(
        m["care_manager"] == "Alvarez R."
        and m["contactable"]
        and m["outreach_consent"] == "granted"
        and not m["deceased_date"]
        for m in search["items"]
    )
    worklist = (await client.get("/v1/worklist", params=ALVAREZ)).json()
    assert worklist["total"] == len(worklist["items"]) == 19
    ranked = sorted(
        (m for m in search["items"] if m["open_gaps"]),
        key=lambda m: (
            -m["risk_tier"],
            -len(m["open_gaps"]),
            m["last_contact_at"] or "",
            m["member_id"],
        ),
    )
    assert [m["member_id"] for m in worklist["items"]] == [
        m["member_id"] for m in ranked
    ]
    assert (await member(client, "SYN-M-092653"))["open_gaps"] == []
    partial = await member(client, "SYN-M-962826")
    assert partial["open_gaps"] == ["EED"] and partial["closed_gaps"] == ["BCS-E"]
    empty = await client.get("/v1/worklist", params={"care_manager": "Unassigned"})
    assert empty.json()["total"] == 0


@pytest.mark.parametrize("key", ["SYN-M-158126", "SYN-M-753367", "SYN-M-520166"])
async def test_unknown_revoked_or_deceased_cannot_be_contacted(
    client: AsyncClient, key: str
) -> None:
    row = await member(client, key)
    assert row["contactable"] is False and row["phone"] is None
    response = await client.post("/v1/outcomes", json=event(row["member_id"]))
    assert response.status_code == 409
    assert (await client.get("/admin/status")).json()["counts"]["outcomes"] == 0


async def test_outcome_identity_retries_and_event_time(client: AsyncClient) -> None:
    original = await member(client, "SYN-M-110616")
    assert await member(client, "SYN-M-909696") == original
    payload = event(original["member_id"])
    assert (await client.post("/v1/outcomes", json=payload)).status_code == 201
    assert (await client.post("/v1/outcomes", json=payload)).status_code == 200
    conflict = payload | {"outcome": "no_answer"}
    assert (await client.post("/v1/outcomes", json=conflict)).status_code == 409
    older = conflict | {
        "event_id": str(uuid4()),
        "contacted_at": "2026-12-11T22:00:00Z",
    }
    assert (await client.post("/v1/outcomes", json=older)).status_code == 201
    updated = await member(client, original["member_id"])
    assert updated == await member(client, "SYN-M-909696")
    assert updated["last_contact_outcome"] == "reached"
    assert datetime.fromisoformat(updated["last_contact_at"]) == datetime(
        2026, 12, 12, 4, tzinfo=UTC
    )
    assert (await client.get("/admin/status")).json()["counts"]["outcomes"] == 2


async def test_missing_member_and_malformed_outcome(client: AsyncClient) -> None:
    missing = str(uuid4())
    assert (await client.get(f"/v1/members/{missing}")).status_code == 404
    assert (await client.post("/v1/outcomes", json=event(missing))).status_code == 404
    for bad in ({"outcome": "typo"}, {"contacted_at": "2026-12-12T04:00:00"}):
        assert (
            await client.post("/v1/outcomes", json=event(missing) | bad)
        ).status_code == 422
