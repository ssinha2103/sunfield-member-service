import json
import logging
import re
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import pytest
from conftest import service
from sqlalchemy import update

from sunfield.store import Store, golden

pytestmark = pytest.mark.asyncio
EXPORT = "/v1/exports/orchard-sms"
FIELDS = {"recipient_ref", "first_name", "phone", "language", "message_template"}


def write_batch(directory, rows):
    """Keep the v1 envelope and replace the cohort with synthetic test cases."""
    copyfile("data/metadata.json", directory / "metadata.json")
    page = json.loads(Path("data/members_page_1.json").read_text())
    base = page["data"][0] | {
        "outreach_consent": "granted",
        "preferred_language": "en",
        "last_contact_at": None,
        "last_contact_outcome": None,
        "open_gaps": ["EED"],
    }
    page.update(total_pages=1, next_page=None)
    page["data"] = [base | {"member_key": f"SYN-M-{i:06}"} | row for i, row in enumerate(rows, 1)]
    (directory / "members_page_1.json").write_text(json.dumps(page))
    (directory / "recent_claims.json").write_text('{"data":[]}')


def parse(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["content-disposition"].startswith("attachment")
    assert "no-store" in response.headers["cache-control"]
    return [json.loads(line) for line in response.content.decode("utf-8").splitlines()]


async def test_minimum_fields_fresh_references_and_redacted_logs(client, caplog):
    caplog.set_level(logging.INFO, logger="sunfield.api")
    first, second = parse(await client.get(EXPORT)), parse(await client.get(EXPORT))
    assert len(first) == len(second) == 31
    refs = set()
    for row in first + second:
        assert row.keys() == FIELDS
        assert row["message_template"] == "OUTREACH_01"
        assert row["language"] in {"en", "es"}
        assert re.fullmatch(r"\+1[0-9]{10}", row["phone"])
        assert re.fullmatch(r"[0-9a-f]{32}", row["recipient_ref"])
        refs.add(row["recipient_ref"])
    assert len(refs) == 2 * len(first)
    assert len({r["phone"] for r in first}) == len(first)

    def cohort(rows):
        return sorted((r["phone"], r["first_name"], r["language"]) for r in rows)

    assert cohort(first) == cohort(second)
    logs = [r.getMessage() for r in caplog.records if r.name == "sunfield.api"]
    assert any(json.loads(entry).get("route") == EXPORT for entry in logs)
    for row in first + second:
        for field in ("phone", "first_name", "recipient_ref"):
            assert all(row[field] not in entry for entry in logs)


async def test_sms_consent_normalization_and_identity_rules(url, tmp_path):
    def person(name, phone, **extra):
        return {"first_name": name, "phone": phone, **extra}

    write_batch(
        tmp_path,
        [
            person(
                "Inés",
                "(407) 555-0100",
                outreach_consent="unknown",
                preferred_language="es",
            ),
            person("Lina", "1-407-555-0101", preferred_language="ht"),
            person("Evan", "4075550102", outreach_consent="revoked"),
            person("Mary", "4075550103", deceased_date="2026-01-01"),
            person("Ray", "4075550104", open_gaps=[]),
            person("Jay", "12345"),
            # A second owner disqualifies this phone even if that owner is ineligible.
            person("Omar", "(407) 555-0105"),
            person("Rita", "+1 407 555 0105", outreach_consent="revoked"),
            person("Liz", "4075550106"),
            person("Elizabeth", "4075550106"),
            person("Pat", "4075550107", outreach_consent="unknown"),
            person("Patricia", "4075550107"),
            person("Paco", "4075550108", outreach_consent="revoked"),
            person("Francisco", "4075550108"),
            person(
                "Toni",
                "4075550109",
                last_contact_at="2026-12-09T00:00:00Z",
                last_contact_outcome="wrong_number",
            ),
        ],
    )
    async with service(url, data_dir=tmp_path) as session:
        rows = parse(await session.get(EXPORT))
    assert sorted((r["phone"], r["first_name"], r["language"]) for r in rows) == [
        ("+14075550100", "Inés", "es"),
        ("+14075550101", "Lina", "en"),
        ("+14075550106", "Elizabeth", "en"),
        ("+14075550107", "Patricia", "en"),
    ]


async def test_export_scope_and_readiness_are_tenant_specific(url, tmp_path):
    tokens = {"one": uuid4().hex, "two": uuid4().hex}
    a, b = [{"Authorization": f"Bearer {token}"} for token in tokens.values()]
    write_batch(tmp_path, [{"first_name": "First", "phone": "4075550108"}])
    async with service(url, tokens=tokens, data_dir=tmp_path) as session:
        assert (await session.get(EXPORT)).status_code == 401
        assert (await session.get(EXPORT, headers=b)).status_code == 503
        # The same source key and phone in a different tenant must not collide.
        write_batch(tmp_path, [{"first_name": "Second", "phone": "4075550108"}])
        assert (await session.post("/admin/ingest", headers=b)).status_code == 200
        for auth, expected in [(a, "First"), (b, "Second")]:
            rows = parse(await session.get(EXPORT, headers=auth))
            assert [row["first_name"] for row in rows] == [expected]
        (tmp_path / "recent_claims.json").write_text("{}")
        assert (await session.post("/admin/ingest", headers=b)).status_code == 422
        assert (await session.get(EXPORT, headers=b)).status_code == 503
        assert (await session.get(EXPORT, headers=a)).status_code == 200


@pytest.mark.parametrize("consent,expected", [("revoked", 0), ("unknown", 1)])
async def test_latest_per_key_survives_newer_alias_and_upgrade(url, tmp_path, consent, expected):
    # Friday's grant must not erase Thursday's still-current status on another key.
    write_batch(
        tmp_path,
        [
            {"first_name": "Pat", "phone": "4075550110", "outreach_consent": consent},
            {"first_name": "Patricia", "phone": "+14075550110"},
        ],
    )
    path = tmp_path / "members_page_1.json"
    page = json.loads(path.read_text())
    older, newer = page["data"]

    async with service(url, data_dir=tmp_path) as session:
        assert len(parse(await session.get(EXPORT))) == expected
        page.update(snapshot_date="2026-12-11", data=[newer])
        path.write_text(json.dumps(page))
        assert (await session.post("/admin/ingest")).status_code == 200
        assert len(parse(await session.get(EXPORT))) == expected
        before = (await session.get("/admin/status")).json()
        detail = (await session.get("/v1/members/" + older["member_key"])).json()
        assert len(detail["source_keys"]) == 2 and "_sms" not in detail
        assert detail["outreach_consent"] == "granted"  # Stage 2 contract
        for route in ("/v1/members", "/v1/worklist"):
            response = await session.get(route, params={"care_manager": newer["care_manager"]})
            assert response.json()["items"] == [detail]

    # Simulate the Stage 2 DB with no private SMS projection, then replay unchanged files.
    store = Store(url)
    try:
        snapshot = await store.sms_snapshot("sunfield")
        assert snapshot[0]["_sms"]["consent"] == consent
        async with store.engine.begin() as db:
            await db.execute(
                update(golden).where(golden.c.tenant == "sunfield").values(payload=detail)
            )
    finally:
        await store.close()

    async with service(url, data_dir=tmp_path) as session:
        assert len(parse(await session.get(EXPORT))) == expected
        assert (await session.get("/admin/status")).json() == before
        assert (await session.get("/v1/members/" + older["member_key"])).json() == detail

        # Only a newer event on the same key supersedes that key's previous status.
        page.update(snapshot_date="2026-12-12", data=[older | {"outreach_consent": "granted"}])
        path.write_text(json.dumps(page))
        assert (await session.post("/admin/ingest")).status_code == 200
        assert len(parse(await session.get(EXPORT))) == 1


async def test_recheck_on_rerun_and_tied_ambiguous_phone(url, tmp_path):
    write_batch(
        tmp_path,
        [
            {"first_name": "One", "phone": "4075550111"},
            {"first_name": "Two", "phone": "4075550112"},
            {"first_name": "Three", "phone": "4075550113"},
            {"first_name": "Four", "phone": "4075550114"},
            {"first_name": "Five", "phone": "4075550114"},
            {"first_name": "Six", "phone": "4075550115 ext. 20"},
        ],
    )
    path = tmp_path / "members_page_1.json"
    page = json.loads(path.read_text())
    page["data"].append(page["data"][1] | {"phone": "4075550111"})
    path.write_text(json.dumps(page))
    async with service(url, data_dir=tmp_path) as session:
        assert [r["first_name"] for r in parse(await session.get(EXPORT))] == ["Three"]
        page.update(
            snapshot_date="2026-12-11", data=[page["data"][2] | {"outreach_consent": "revoked"}]
        )
        path.write_text(json.dumps(page))
        assert (await session.post("/admin/ingest")).status_code == 200
        assert parse(await session.get(EXPORT)) == []
