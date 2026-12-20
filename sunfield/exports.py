"""Validate a complete Sunfield v1 export before starting a database write."""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class InvalidExport(ValueError):
    """Only fixed reason codes may escape the import boundary."""


def utc_stamp(value: datetime) -> str:
    """Use one fixed-width UTC representation so lexical order is event order."""
    if value.utcoffset() is None:
        raise ValueError("timezone_required")
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


class _Export(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        str_strip_whitespace=True,
        str_min_length=1,
        hide_input_in_errors=True,
    )


class _Pagination(_Export):
    style: Literal["page"]
    page_size: int = Field(gt=0)


class _Metadata(_Export):
    model_config = ConfigDict(extra="ignore")
    api_version: Literal["v1"]
    pagination: _Pagination
    fields: dict[str, str]


class _Member(_Export):
    member_key: str
    first_name: str
    last_name: str
    sex: str
    birth_year: int = Field(ge=1000, le=9999)
    preferred_language: str
    phone: str
    care_manager: str
    risk_tier: int = Field(ge=1, le=4)
    open_gaps: list[str]
    last_contact_at: str | None
    last_contact_outcome: str | None
    outreach_consent: Literal["granted", "unknown", "revoked"]
    deceased_date: date | None

    @field_validator("last_contact_at")
    @classmethod
    def normalize_contact(cls, value: str | None) -> str | None:
        return utc_stamp(datetime.fromisoformat(value)) if value is not None else None

    @model_validator(mode="after")
    def contact_pair(self) -> Self:
        if (self.last_contact_at is None) != (self.last_contact_outcome is None):
            raise ValueError("incomplete_contact")
        return self


class _Page(_Export):
    snapshot_date: date
    page: int
    page_size: int
    total_pages: int = Field(gt=0)
    next_page: str | None
    data: list[_Member]


class _Claim(_Export):
    member_key: str
    code: str
    service_date: date
    received_date: date
    note: Literal["closes_gap", "informational"]

    @model_validator(mode="after")
    def date_order(self) -> Self:
        if self.service_date > self.received_date:
            raise ValueError("invalid_date_order")
        return self


class _Claims(_Export):
    data: list[_Claim]


def _read[T: BaseModel](path: Path, schema: type[T], reason: str) -> T:
    try:
        return schema.model_validate_json(path.read_bytes())
    except (OSError, ValueError, OverflowError):
        # Pydantic errors can include the entire offending source record.
        raise InvalidExport(reason) from None


def load_exports(directory: Path) -> tuple[list[dict], list[dict]]:
    metadata = _read(directory / "metadata.json", _Metadata, "invalid_metadata")
    if (
        not {
            "member_key",
            "risk_tier",
            "open_gaps",
            "last_contact_at",
            "outreach_consent",
            "deceased_date",
        }
        <= metadata.fields.keys()
    ):
        raise InvalidExport("invalid_metadata")

    first = _read(directory / "members_page_1.json", _Page, "invalid_member_page")
    total = first.total_pages
    if len(list(directory.glob("members_page_*.json"))) != total:
        raise InvalidExport("inconsistent_pages")

    members = []
    for number in range(1, total + 1):
        page = (
            first
            if number == 1
            else _read(
                directory / f"members_page_{number}.json", _Page, "invalid_member_page"
            )
        )
        next_link = f"/v1/members?page={number + 1}" if number < total else None
        if (
            page.page != number
            or page.page_size != metadata.pagination.page_size
            or page.total_pages != total
            or page.next_page != next_link
            or page.snapshot_date != first.snapshot_date
            or any(member.birth_year > page.snapshot_date.year for member in page.data)
        ):
            raise InvalidExport("inconsistent_pages")
        for row, member in enumerate(page.data, 1):
            members.append(
                {
                    **member.model_dump(mode="json"),
                    "snapshot_date": page.snapshot_date.isoformat(),
                    "source_page": number,
                    "source_row": row,
                }
            )

    claims = _read(directory / "recent_claims.json", _Claims, "invalid_claims")
    return members, [claim.model_dump(mode="json") for claim in claims.data]
