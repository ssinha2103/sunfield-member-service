# Sunfield member service

FastAPI turns the five bundled synthetic exports into a tenant-scoped member directory and outreach worklist. Only fictional data belongs here. On the supplied snapshot, 115 keys resolve to 112 people. Four claims close four gaps, leaving 125 open. Of 67 contactable people, 66 have open gaps. Alvarez R. has 20 contactable people and 19 worklist entries.

## Run with Docker

Use Docker Compose v2 or newer. The local database uses the official `postgres:16-alpine` image. Compose expects it to be cached, so on a fresh machine run `docker pull postgres:16-alpine` first. The service builds from `python:3.13-slim-bookworm` with pinned PyPI dependencies. Run in the project root.

```sh
# Create this file once. Keep the same password for the lifetime of the volume.
(umask 077; test -e .env || printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env)
docker compose up --build --wait -d api
docker compose --profile test run --build --rm tests
```

Open [ingest status](http://localhost:8000/admin) or [interactive API docs](http://localhost:8000/docs). The first startup validates and ingests all files. A restart replays them safely. Use `docker compose down` to stop while retaining the database volume. Removing the volume destroys local outcomes. Tests cover SQLite and PostgreSQL in disposable test schemas. Never point `TEST_DATABASE_URL` at a shared or deployed database.

## Try the API

```sh
BASE=http://localhost:8000
curl -fsS "$BASE/v1/worklist?care_manager=Alvarez%20R."
curl -fsS "$BASE/v1/members?care_manager=Alvarez%20R."
curl -fsS "$BASE/v1/members/SYN-M-110616"
curl -fsS "$BASE/health"
curl -fsS "$BASE/ready"
curl -fsS "$BASE/admin/status"
curl -fsS -X POST "$BASE/admin/ingest"
```

Lookup accepts the golden UUID or any source key. Search matches the trimmed, case-insensitive manager name. Both lists exclude deceased, ambiguous, revoked and unknown-consent members. Lookup marks them `contactable=false` and hides their phone. Recording an outcome for them returns 409.

For a local write and restart check, keep the same shell and use Python 3 to read the first eligible ID. This adds one synthetic outcome. No outbound contact occurs.

```sh
ID=$(curl -fsS "$BASE/v1/worklist?care_manager=Alvarez%20R." | python3 -c 'import sys,json; print(json.load(sys.stdin)["items"][0]["member_id"])')
EVENT=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -fsS "$BASE/v1/outcomes" -H 'Content-Type: application/json' \
  -d "{\"member_id\":\"$ID\",\"event_id\":\"$EVENT\",\"contacted_at\":\"2026-12-20T01:00:00Z\",\"outcome\":\"reached\"}"
docker compose up -d --wait --force-recreate db api
curl -fsS "$BASE/v1/members/$ID"
```

Check `provenance.last_contact.event_id` against `$EVENT` on a fresh dataset. Valid outcomes are `reached`, `voicemail`, `no_answer` and `wrong_number`. Send an ISO timestamp with timezone. The first write returns 201, an identical retry 200, and reuse of the event UUID for different content 409. Older events persist without replacing newer contacts.

## Assumptions and data issues

- **Ranking is provisional.** The brief refers to kickoff. The shared scenario names EED and BCS-E but gives no formula. No explicit ordering was available in the reviewed materials. Require contactability and at least one remaining gap. Sort by higher numeric risk tier, more open gaps, never contacted then oldest contact, and ascending golden UUID. This favors higher-risk members and longer waits. Confirm direction and tie-breaks with the owner. The API returns this assumption.
- Stage 1 proposed full DOB. The export supplies only `birth_year`. Link a unique pair only with matching normalized surname, birth year, sex, 10-digit phone and equivalent first name. The observed variants are Francisco/Paco, Elizabeth/Liz and Patricia/Pat. Phone numbers repeat. Ambiguous candidates remain separate and blocked for review. A changed linkage can change a UUID derived from the tenant and lowest key. Resolve again by source key. Local outcomes retain their source key.
- The snapshot is dated 2026-12-10. No row update time exists. The newest snapshot controls profile and gaps. On ties prefer a full first name, then lowest key and canonical content. Union tied gaps and use the strictest consent, revoked before unknown before granted. One pair disagrees on consent and another on manager. Any death report blocks outreach. The latest UTC contact wins across all sources, with local events then the greatest event ID winning exact ties.
- Claims have measure codes and no claim IDs. Only explicit `closes_gap` rows received after the winning snapshot close a matching gap across linked keys. Four informational claims predate the snapshot. No clinical code mapping is inferred.
- The importer reads local files, with no live vendor calls. A tenant-scoped content fingerprint ignores page position. Duplicate delivery leaves stored values, counts and run history unchanged. Failed validation records a sanitized failure and preserves the prior projection. A valid retry restores readiness. Runs show the latest 20 changes, failures and recoveries. Provenance uses one-based source positions.
- Logs contain route templates, status and duration. Uvicorn access logs are disabled. Keep raw URLs and bodies out of upstream proxy logs too.

## Orchard daily SMS export

`GET /v1/exports/orchard-sms` returns a UTF-8 JSON Lines attachment for one tenant. The local check below counts rows without printing or saving recipients.

```sh
curl -fsS "${BASE:-http://localhost:8000}/v1/exports/orchard-sms" | wc -l
```

The endpoint uses the existing tenant bearer policy. The public demo contains only synthetic data. Require restricted credentials and secure transport before any real pickup. An unseeded tenant or failed latest ingest returns 503. A successful empty selection returns an empty file. No scheduler, SMS sender or vendor transfer runs here.

**Selection.** Read the tenant's golden records after claim closures. Require a living member, an open gap, resolved identity and a valid number. At merge time take the latest snapshot **per source key**, including all same-date ties. Then apply revoked > unknown > granted. Any current revocation blocks the entire linked person, even when another key has a newer grant. Granted plus unknown remains eligible. A later decision on the same key supersedes its previous decision. This assumes a missing key retains its last known status while linked. Link changes can alter that protection. Existing list, worklist and outcome consent rules remain unchanged. Startup rebuilds older projections from saved events without adding an ingest run.

**Phone assumptions.** Normalize US numbers to E.164. Suppress a latest `wrong_number` outcome, malformed numbers and every number shared by distinct golden members in that tenant, including ineligible owners. Count each owner once across number formats. This sacrifices reach to avoid misdirected or duplicate messages. Format checks cannot establish current ownership or SMS capability. The bundled data yields 98 living, non-revoked members with open gaps, 35 with unshared numbers and 31 after excluding four wrong numbers.

**File contract.** Each line contains exactly `recipient_ref`, `phone`, `first_name`, `language` and `message_template`. Use `es` for Spanish, otherwise Orchard's default `en`. Every row uses `OUTREACH_01`. Fresh random 128-bit references avoid exposing internal keys or stable tokens. We retain no receipt map to minimize identifying data. This prevents automatic receipt reconciliation and carrier opt-out processing. Resolve those controls before live messaging. The phone and greeting still identify a recipient.

**Rerun and reissue.** Each download rechecks current eligibility and regenerates tokens under the same UTC-day filename. Replace the unsent draft and release at most one file per tenant per day. Enforcing delivery once is an operator responsibility. Orchard texts every row, so a second pickup can duplicate messages. Check for revocations immediately before release. Later revocations cannot recall a downloaded file. Stop pickup, request cancellation and deletion, confirm what was already sent and withhold reissue until reconciliation. Orchard retains copies for 30 days. Already sent texts cannot be recalled.

## Hosting and limits

Use the Dockerfile service target, set the **secret** `DATABASE_URL` to a persistent PostgreSQL connection string, and use `/ready` for the health check. The process listens on `0.0.0.0:$PORT` (default 8000). For the planned free Render service, use the provisioned database's internal connection URL in the same region. Never commit it. The database role must be allowed to create tables and indexes. The container requires PostgreSQL by default. Downtime, expiry or deletion of the database can interrupt service or lose data. There is no independent backup here. PostgreSQL 16 was tested locally. Hosted PostgreSQL 18 remains unverified.

For SQLite development only, run `docker run --rm -p 127.0.0.1:8001:8000 -e REQUIRE_POSTGRES=0 -v sunfield-local-state:/app/state sunfield-api` after the default Compose build. The file needs a persistent volume to survive container replacement.

With `TENANT_TOKENS` unset or empty, the synthetic demo permits public reads and writes for Sunfield only. Anyone with access can record synthetic outcomes. For restricted access, set this secret to a JSON map of tenant names to unique random bearer tokens. Use `Authorization: Bearer <token>`. The first tenant seeds automatically. Additional tenants start empty and may load the same synthetic data via their own authenticated ingest call. Health, primary readiness, the admin shell and docs remain public.

## Architecture note

The demo keeps immutable input events and contact outcomes in PostgreSQL. A tenant transaction lock serializes writes while readers see the previous committed projection. A composite index starts with tenant, manager and contactability, then follows the worklist sort columns. SQLite offers an easy local option with a single writer. Rebuilding a whole tenant on each new event suits this sample only.

At five million records per tenant, land checksummed files in object storage. Publish batch references to a durable queue partitioned by tenant and source key. Validate in bounded chunks, stage bulk inserts and acknowledge after commit. Reuse event fingerprints on retries. Route invalid rows to a restricted queue. Apply backpressure by capping in-flight chunks per tenant, pausing consumers when database latency rises and honoring upstream Retry-After. Monitor oldest message age and watermark lag.

Recompute only affected identity groups, retaining stable alias history and locking groups in consistent order. Partition large tables by tenant, use keyset pagination and isolate reporting reads. PostgreSQL gives transactional constraints and indexed joins at the cost of write amplification, index maintenance and eventual sharding for hot tenants. Replicas can lag, so serve consent-sensitive reads from the primary.

## Cut list

Deferred production identity review, complete clinical value sets, queue workers, schema migrations, rate limiting, dead-letter storage and Prometheus metrics. The admin view shows aggregate ingest results only.

## AI-use note

I used ChatGPT to discuss the ingestion, member matching and outreach flows, and Codex to develop and test the service. I specified Docker, free hosting and review before submission. The Stage 1 conversation and metadata left the ranking formula unclear. Codex checked the shared scenario and documented the ranking as an assumption. A review of the host’s ephemeral storage exposed a flaw in Codex’s initial SQLite-only design. Replacing the service container could erase saved outcomes. Codex added PostgreSQL and verified that an outcome survived replacement of both containers with the database volume retained.
