import json
from datetime import datetime
from pathlib import Path
from shutil import copytree

import pytest

from sunfield.exports import InvalidExport, load_exports, utc_stamp


@pytest.fixture
def batch(tmp_path: Path) -> Path:
    return copytree(Path(__file__).resolve().parents[1] / "data", tmp_path / "batch")


def test_complete_export_keeps_replays_and_provenance(batch: Path) -> None:
    path = batch / "members_page_3.json"
    page = json.loads(path.read_text())
    page["data"][0]["last_contact_at"] = "2026-10-09T03:43:00.123+05:30"
    page["data"].append(page["data"][0])
    path.write_text(json.dumps(page))

    members, claims = load_exports(batch)
    assert len(members) == 116
    assert members[-1]["last_contact_at"] == "2026-10-08T22:13:00.123000Z"
    assert members[-1]["member_key"] == members[100]["member_key"]
    assert (members[-1]["source_page"], members[-1]["source_row"]) == (3, 16)
    assert members[-1]["snapshot_date"] == "2026-12-10"
    assert claims == json.loads((batch / "recent_claims.json").read_text())["data"]
    json.dumps(members)  # Normalized rows must be safe to store in a JSON column.


@pytest.mark.parametrize(
    ("name", "changes", "reason"),
    [
        ("metadata", {"api_version": "v2"}, "invalid_metadata"),
        ("members_page_2", {"snapshot_date": "2026-12-11"}, "inconsistent_pages"),
        ("members_page_2", {"page": 1}, "inconsistent_pages"),
        ("members_page_2", {"next_page": None}, "inconsistent_pages"),
        ("members_page_2", {"page_size": 12}, "inconsistent_pages"),
        ("members_page_2", {"total_pages": 4}, "inconsistent_pages"),
        ("members_page_2", {"snapshot_date": "2026-02-29"}, "invalid_member_page"),
        ("members_page_3", None, "inconsistent_pages"),
        ("recent_claims", {"data": None}, "invalid_claims"),
    ],
)
def test_envelopes(batch: Path, name: str, changes: dict | None, reason: str) -> None:
    path = batch / f"{name}.json"
    if changes is None:
        path.unlink()
    else:
        path.write_text(json.dumps(json.loads(path.read_text()) | changes))
    with pytest.raises(InvalidExport, match=f"^{reason}$"):
        load_exports(batch)


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        ("members_page_1", {"risk_tier": True}),
        ("members_page_1", {"outreach_consent": "private-sentinel"}),
        ("members_page_1", {"last_contact_at": None}),
        ("members_page_1", {"last_contact_at": "2026-11-11T12:00:00"}),
        ("members_page_1", {"deceased_date": "not-a-date"}),
        ("recent_claims", {"note": "private-sentinel"}),
        ("recent_claims", {"received_date": "2000-01-01"}),
    ],
)
def test_invalid_row_rejects_batch_without_leaking_values(
    batch: Path, name: str, changes: dict
) -> None:
    path = batch / f"{name}.json"
    page = json.loads(path.read_text())
    page["data"][0].update(changes)
    path.write_text(json.dumps(page))
    with pytest.raises(InvalidExport) as exc:
        load_exports(batch)
    assert str(exc.value) in {"invalid_member_page", "invalid_claims"}
    assert exc.value.__suppress_context__


def test_naive_time_is_not_assumed_to_be_local() -> None:
    with pytest.raises(ValueError, match="timezone_required"):
        utc_stamp(datetime(2026, 11, 11))
