"""HTTP boundary for the synthetic Sunfield service."""

import json
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.middleware.base import RequestResponseEndpoint

from .exports import InvalidExport, utc_stamp
from .sms import orchard_file
from .store import Store

log = logging.getLogger("sunfield.api")
Manager = Annotated[str, Query(max_length=120, pattern=r"\S")]
RANKING = (
    "Assumed order: higher risk tier, more open gaps, never contacted then "
    "oldest last contact, ascending member ID."
)


class ContactOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    member_id: UUID
    contacted_at: str = Field(json_schema_extra={"format": "date-time"})
    outcome: Literal["voicemail", "wrong_number", "reached", "no_answer"]
    event_id: UUID

    @field_validator("contacted_at")
    @classmethod
    def normalize(cls, value: str) -> str:
        try:
            return utc_stamp(datetime.fromisoformat(value))
        except (ValueError, OverflowError):
            raise ValueError("Expected an ISO timestamp with timezone") from None


def _unique_tenants(pairs: list[tuple[str, str]]) -> dict[str, str]:
    if len(pairs) != len(dict(pairs)):
        raise ValueError("Duplicate tenant")
    return dict(pairs)


def _configuration(tokens: dict[str, str] | None) -> dict[str, str]:
    # Compose passes an empty string when tokens are unset.
    if tokens is None:
        raw = os.getenv("TENANT_TOKENS")
        if not raw:
            return {}
        try:
            tokens = json.loads(raw, object_pairs_hook=_unique_tenants)
        except ValueError:
            raise ValueError("Invalid TENANT_TOKENS") from None
    if (
        not isinstance(tokens, dict)
        or not tokens
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name)
            or not isinstance(token, str)
            or not re.fullmatch(r"[!-~]+", token)
            for name, token in tokens.items()
        )
        or len(set(tokens.values())) != len(tokens)
    ):
        raise ValueError("Invalid TENANT_TOKENS")
    return dict(tokens)


async def _request_log(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    started = perf_counter()
    try:
        response = await call_next(request)
    except Exception:  # noqa: BLE001 - sanitize all errors at the HTTP boundary
        # An exception can contain bound SQL values, request bodies or credentials.
        response = JSONResponse({"detail": "Internal service error"}, status_code=500)
    response.headers["Cache-Control"] = "no-store"
    log.log(
        logging.ERROR if response.status_code >= 500 else logging.INFO,
        json.dumps(
            {
                "event": "request",
                "route": getattr(request.scope.get("route"), "path", "unmatched"),
                "status": response.status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
            }
        ),
    )
    return response


def create_app(
    database_url: str | None = None,
    data_dir: Path = Path("data"),
    tokens: dict[str, str] | None = None,
) -> FastAPI:
    credentials = _configuration(tokens)
    primary = next(iter(credentials), "sunfield")
    if database_url is None:
        database_url = os.getenv("DATABASE_URL")
    if os.getenv("REQUIRE_POSTGRES", "0") != "0" and not (
        database_url
        and database_url.startswith(
            ("postgres://", "postgresql://", "postgresql+psycopg://")
        )
    ):
        raise ValueError("PostgreSQL DATABASE_URL required")
    if database_url is None:
        database_url = "sqlite:///state/sunfield.db"
    store = Store(database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await store.initialize()
            try:
                result = await store.ingest(primary, data_dir)
                log.info(
                    json.dumps(
                        {"event": "startup_ingest", "replayed": result["replayed"]}
                    )
                )
            except InvalidExport:
                log.error(json.dumps({"event": "invalid_startup_export"}))
            yield
        finally:
            await store.close()

    app = FastAPI(title="Sunfield member service", lifespan=lifespan)
    app.state.store = store
    app.middleware("http")(_request_log)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default validation response echoes the rejected input.
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    async def tenant(
        request: Request,
        auth: Annotated[
            HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
        ],
    ) -> str:
        if not credentials:
            return primary
        if (
            auth
            and auth.credentials.isascii()
            and len(request.headers.getlist("authorization")) == 1
        ):
            for name, token in credentials.items():
                if secrets.compare_digest(token, auth.credentials):
                    return name
        raise HTTPException(
            401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"}
        )

    Tenant = Annotated[str, Depends(tenant)]

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get(
        "/ready", responses={503: {"description": "Ingest or storage unavailable"}}
    )
    async def ready(response: Response) -> dict:
        try:
            if await store.ready(primary):
                return {"status": "ready"}
        except Exception:  # noqa: BLE001 - fail closed on any storage error
            log.error(json.dumps({"event": "readiness_check_failed"}))
        response.status_code = 503
        return {"status": "not_ready"}

    @app.get("/", include_in_schema=False)
    @app.get("/admin", response_class=FileResponse)
    async def admin() -> FileResponse:
        return FileResponse(Path(__file__).with_name("admin.html"))

    @app.get("/admin/status")
    async def status(scope: Tenant) -> dict:
        return await store.status(scope)

    @app.post("/admin/ingest")
    async def ingest(scope: Tenant) -> dict:
        """Load the server-side synthetic fixture for this tenant."""
        try:
            return await store.ingest(scope, data_dir)
        except InvalidExport:
            raise HTTPException(422, "Invalid export") from None

    @app.get("/v1/members")
    async def members(scope: Tenant, care_manager: Manager) -> dict:
        """Search contactable members, including those with no remaining gaps."""
        items = await store.search(scope, care_manager.strip(), worklist=False)
        return {"total": len(items), "items": items}

    @app.get("/v1/members/{identifier}")
    async def member(scope: Tenant, identifier: str) -> dict:
        """Find a golden record using its ID or any linked source key."""
        row = await store.find(scope, identifier)
        if row is None:
            raise HTTPException(404, "Member not found")
        return row if row["contactable"] else {**row, "phone": None}

    @app.get("/v1/worklist")
    async def worklist(scope: Tenant, care_manager: Manager) -> dict:
        """Prioritize contactable members with open gaps using the documented assumption."""
        items = await store.search(scope, care_manager.strip(), worklist=True)
        return {"total": len(items), "items": items, "ranking_assumption": RANKING}

    @app.get(
        "/v1/exports/orchard-sms",
        response_class=Response,
        responses={
            200: {"content": {"application/x-ndjson": {"schema": {"type": "string"}}}},
            503: {"description": "No current successful ingest for this tenant"},
        },
    )
    async def export_sms(scope: Tenant) -> Response:
        """Download a fresh Orchard JSON Lines file. Each run replaces any unsent draft."""
        members = await store.sms_snapshot(scope)
        if members is None:
            raise HTTPException(503, "Export unavailable")
        day = datetime.now(UTC).date()
        return Response(
            content=orchard_file(members),
            media_type="application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="orchard-sms-{day}.jsonl"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post(
        "/v1/outcomes",
        status_code=201,
        responses={200: {"description": "Exact replay"}},
    )
    async def record(scope: Tenant, event: ContactOutcome, response: Response) -> dict:
        """Record an outcome exactly once per tenant and event ID."""
        try:
            replayed = await store.record(
                scope,
                str(event.member_id),
                event.contacted_at,
                event.outcome,
                str(event.event_id),
            )
        except LookupError:
            raise HTTPException(404, "Member not found") from None
        except ValueError:
            raise HTTPException(409, "Conflicting event or ineligible member") from None
        if replayed:
            response.status_code = 200
        return {"event_id": str(event.event_id), "replayed": replayed}

    return app
