import json
from pathlib import Path

from sunfield.merge import merge_members

DATA = Path(__file__).resolve().parents[1] / "data"
MEMBER = {
    "snapshot_date": "2026-12-10",
    "source_page": 1,
    "source_row": 1,
    "member_key": "SYN-M-111111",
    "first_name": "Patricia",
    "last_name": "Example",
    "birth_year": 1969,
    "sex": "F",
    "phone": "(407) 555-0101",
    "preferred_language": "en",
    "care_manager": "Example A.",
    "risk_tier": 3,
    "open_gaps": ["EED"],
    "last_contact_at": "2026-11-01T00:00:00.000000Z",
    "last_contact_outcome": "voicemail",
    "outreach_consent": "granted",
    "deceased_date": None,
}
ALIAS = {
    **MEMBER,
    "member_key": "SYN-M-222222",
    "source_row": 2,
    "first_name": "Pat",
    "last_name": "EXAMPLE",
    "phone": "+1 407-555-0101",
    "open_gaps": ["BCS-E"],
}


def test_supplied_exports_replay_and_order_independence():
    members = []
    for path in sorted(DATA.glob("members_page_*.json")):
        page = json.loads(path.read_text())
        for index, row in enumerate(page["data"], start=1):
            members.append(
                dict(
                    row,
                    snapshot_date=page["snapshot_date"],
                    source_page=page["page"],
                    source_row=index,
                )
            )
    claims = json.loads((DATA / "recent_claims.json").read_text())["data"]
    golden = merge_members("demo", members, claims, [])
    assert golden == merge_members("demo", members[::-1] * 2, claims[::-1] * 2, [])
    assert len(golden) == 112
    assert sum(len(r["closed_gaps"]) for r in golden) == 4
    assert sum(len(r["open_gaps"]) for r in golden) == 125
    eligible = [r for r in golden if r["contactable"] and r["open_gaps"]]
    assert len(eligible) == 66
    assert sum(r["care_manager"] == "Alvarez R." for r in eligible) == 19


def test_alias_consent_conflict_and_late_receipt():
    alias = dict(ALIAS, outreach_consent="unknown")
    claim = {
        "member_key": alias["member_key"],
        "code": "EED",
        "note": "closes_gap",
        "service_date": "2026-11-20",
        "received_date": "2026-12-11",
    }
    claims = [
        claim,
        dict(claim, code="BCS-E", note="informational"),
        dict(claim, code="BCS-E", received_date=MEMBER["snapshot_date"]),
    ]
    (row,) = merge_members("t", [alias, MEMBER], claims, [])
    assert row["source_keys"] == [MEMBER["member_key"], alias["member_key"]]
    assert row["outreach_consent"] == "unknown" and not row["contactable"]
    assert row["open_gaps"] == ["BCS-E"] and row["closed_gaps"] == ["EED"]
    assert len(row["provenance"]["members"]) == 2
    assert row["member_id"] != merge_members("other", [MEMBER], [], [])[0]["member_id"]


def test_event_time_is_independent_of_snapshot_order():
    older = dict(
        MEMBER,
        snapshot_date="2026-12-01",
        risk_tier=1,
        open_gaps=["X"],
        outreach_consent="revoked",
        last_contact_at="2026-11-29T00:00:00.000000Z",
    )
    event = {
        "member_key": ALIAS["member_key"],
        "outcome": "reached",
        "contacted_at": "2026-11-25T00:00:00.000000Z",
        "event_id": "1",
    }
    members = [MEMBER, ALIAS, older]
    (row,) = merge_members("t", members, [], [event])
    assert row["risk_tier"] == 3 and row["contactable"]
    assert row["open_gaps"] == ["BCS-E", "EED"]
    assert row["last_contact_at"] == older["last_contact_at"]
    newer = dict(event, event_id="2", contacted_at="2026-12-11T00:00:00.000000Z")
    (row,) = merge_members("t", members, [], [newer, event])
    assert row["last_contact_outcome"] == "reached"
    assert row["provenance"]["last_contact"] == {"event_id": "2"}


def test_same_phone_is_insufficient_and_ambiguous_groups_are_suppressed():
    stranger = dict(ALIAS, last_name="Another")
    assert len(merge_members("t", [MEMBER, stranger], [], [])) == 2
    third = dict(ALIAS, member_key="SYN-M-333333")
    for members in ([MEMBER, dict(ALIAS, phone="")], [MEMBER, ALIAS, third]):
        rows = merge_members("t", members, [], [])
        assert len(rows) == len(members)
        assert all(r["review_required"] and not r["contactable"] for r in rows)


def test_death_on_an_older_snapshot_survives_an_apparently_clear_update():
    older = dict(MEMBER, snapshot_date="2026-12-01", deceased_date="2026-11-30")
    (row,) = merge_members("t", [MEMBER, older], [], [])
    assert row["deceased_date"] == "2026-11-30" and not row["contactable"]
