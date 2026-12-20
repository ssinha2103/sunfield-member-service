"""Deterministic projections of a single tenant's validated event history."""

import json
import uuid
from collections import defaultdict
from collections.abc import Iterator

NICKNAMES = {"paco": "francisco", "liz": "elizabeth", "pat": "patricia"}
CONSENT_ORDER = {"granted": 0, "unknown": 1, "revoked": 2}


def _latest(rows: list[dict]) -> list[dict]:
    newest = max(row["snapshot_date"] for row in rows)
    return [row for row in rows if row["snapshot_date"] == newest]


def _phone(row: dict) -> str:
    digits = "".join(c for c in (row["phone"] or "") if c.isdigit())
    return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits


def _identity(row: dict) -> tuple:
    first = row["first_name"].strip().casefold()
    return (
        NICKNAMES.get(first, first),
        row["last_name"].strip().casefold(),
        row["birth_year"],
        row["sex"].strip().casefold(),
    )


def _groups(latest: dict[str, list[dict]]) -> Iterator[tuple[list[str], bool]]:
    """Match only unambiguous pairs. Birth year alone is weak evidence."""
    candidates = defaultdict(set)
    phones = {}
    review = set()
    for key, current in latest.items():
        identities = {_identity(row) for row in current}
        numbers = {_phone(row) for row in current}
        for identity in identities:
            candidates[identity].add(key)
        if len(identities) != 1 or len(numbers) != 1:
            review.add(key)
        phones[key] = min(numbers)

    pairs = {}
    for keys in candidates.values():
        if len(keys) == 1:
            continue
        numbers = {phones[key] for key in keys}
        if (
            len(keys) != 2
            or keys & review
            or len(numbers) != 1
            or len(min(numbers)) != 10
        ):
            review.update(keys)
        else:
            left, right = sorted(keys)
            pairs[left] = right

    aliases = set(pairs.values())
    for key in sorted(latest.keys() - aliases):
        yield ([key, pairs[key]] if key in pairs else [key]), key in review


def _profile_order(row: dict) -> tuple:
    # Prefer the full given name. Use content, never arrival order, to break ties.
    nickname = row["first_name"].strip().casefold() in NICKNAMES
    return nickname, row["member_key"], json.dumps(row, sort_keys=True)


def _contact(rows: list[dict], outcomes: list[dict]) -> tuple:
    # All timestamps are canonical UTC. Local events win simultaneous ties.
    events = [
        (
            r["last_contact_at"],
            0,
            r["snapshot_date"],
            r["member_key"],
            r["last_contact_outcome"],
        )
        for r in rows
        if r["last_contact_at"]
    ]
    events.extend(
        (e["contacted_at"], 1, "", e["event_id"], e["outcome"]) for e in outcomes
    )
    if not events:
        return None, None, None
    at, local, snapshot, key, outcome = max(events)
    ref = {"event_id": key} if local else {"member_key": key, "snapshot_date": snapshot}
    return at, outcome, ref


def _project(
    tenant: str,
    keys: list[str],
    review: bool,
    rows: list[dict],
    current_by_key: list[dict],
    claims: list[dict],
    outcomes: list[dict],
) -> dict:
    current = _latest(rows)
    profile = min(current, key=_profile_order).copy()
    del profile["source_page"], profile["source_row"]
    consent = max((r["outreach_consent"] for r in current), key=CONSENT_ORDER.get)
    # A newer snapshot on one key cannot override another key's current opt-out.
    sms_consent = max(
        (r["outreach_consent"] for r in current_by_key), key=CONSENT_ORDER.get
    )
    death = min((r["deceased_date"] for r in rows if r["deceased_date"]), default=None)
    contacted_at, outcome, contact_ref = _contact(rows, outcomes)

    gaps = {code for r in current for code in r["open_gaps"]}
    closures = sorted(
        {
            (c["member_key"], c["code"], c["service_date"], c["received_date"])
            for c in claims
            if c["note"] == "closes_gap"
            and c["code"] in gaps
            and c["received_date"] > profile["snapshot_date"]
        }
    )
    closed = {code for _, code, _, _ in closures}
    sources = sorted(
        {
            (r["member_key"], r["snapshot_date"], r["source_page"], r["source_row"])
            for r in rows
        }
    )
    return {
        **profile,
        "_sms": {
            "consent": sms_consent,
            # Include tied alternatives in the shared-number check, even for blocked owners.
            "phones": sorted({r["phone"] for r in current_by_key if r["phone"]}),
        },
        "member_key": keys[0],
        "member_id": str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([tenant, keys[0]]))),
        "source_keys": keys,
        "outreach_consent": consent,
        "deceased_date": death,
        "review_required": review,
        "contactable": consent == "granted" and death is None and not review,
        "last_contact_at": contacted_at,
        "last_contact_outcome": outcome,
        "open_gaps": sorted(gaps - closed),
        "closed_gaps": sorted(closed),
        "provenance": {
            "members": [
                {"member_key": key, "snapshot_date": day, "page": page, "row": row}
                for key, day, page, row in sources
            ],
            "closures": [
                {
                    "member_key": key,
                    "code": code,
                    "service_date": service,
                    "received_date": received,
                }
                for key, code, service, received in closures
            ],
            "last_contact": contact_ref,
        },
    }


def merge_members(
    tenant: str,
    members: list[dict],
    claims: list[dict],
    outcomes: list[dict],
) -> list[dict]:
    """Build one golden row per resolved identity without mutating source events."""
    history, claims_by_key, outcomes_by_key = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    for row in members:
        history[row["member_key"]].append(row)
    for claim in claims:
        claims_by_key[claim["member_key"]].append(claim)
    for event in outcomes:
        outcomes_by_key[event["member_key"]].append(event)
    latest = {key: _latest(rows) for key, rows in history.items()}
    return [
        _project(
            tenant,
            keys,
            review,
            [row for key in keys for row in history[key]],
            [row for key in keys for row in latest[key]],
            [claim for key in keys for claim in claims_by_key[key]],
            [event for key in keys for event in outcomes_by_key[key]],
        )
        for keys, review in _groups(latest)
    ]
