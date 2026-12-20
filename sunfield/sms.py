"""Build a single tenant's Orchard JSON Lines attachment from its golden snapshot."""

import json
import re
import secrets
from collections import Counter


def normalize_phone(value: str | None) -> str | None:
    """Accept common US number formats, excluding extensions and malformed prefixes."""
    match = re.fullmatch(
        r"(?:\+?1[ .-]?)?(?:\(([2-9][0-9]{2})\)|([2-9][0-9]{2}))[ .-]?"
        r"([2-9][0-9]{2})[ .-]?([0-9]{4})",
        (value or "").strip(),
    )
    if not match:
        return None
    area, bare_area, exchange, line = match.groups()
    return "+1" + (area or bare_area) + exchange + line


def orchard_file(members: list[dict]) -> bytes:
    # Count distinct golden owners before filtering. A blocked owner can share a phone.
    owners: Counter[str] = Counter()
    for member in members:
        phones = {normalize_phone(raw) for raw in member["_sms"]["phones"]}
        owners.update(phone for phone in phones if phone)

    lines = []
    for member in members:
        phone = normalize_phone(member["phone"])
        if (
            not phone
            or owners[phone] != 1
            or member["review_required"]
            or member["deceased_date"] is not None
            or not member["open_gaps"]
            or member["_sms"]["consent"] not in {"granted", "unknown"}
            or member["last_contact_outcome"] == "wrong_number"
        ):
            continue

        # Construct a fresh allowlist. Never serialize the member or any provenance.
        row = {
            "recipient_ref": secrets.token_hex(16),
            "phone": phone,
            "first_name": member["first_name"],
            "language": "es" if member["preferred_language"] == "es" else "en",
            "message_template": "OUTREACH_01",
        }
        lines.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return "".join(lines).encode("utf-8")
