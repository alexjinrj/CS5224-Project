# SPIP: building ESG benchmarking as a multi-tenant SaaS

SPIP harmonises building energy and carbon data, picks a rule-based peer group for each property,
and flags performance and disclosure gaps. Each tenant uploads private data that is benchmarked
against a public baseline (12,769 public observations in the cloud, including retained historical demo rows) without ever being visible to other tenants.

> Forked from a 5-person course project (CS5224, NUS); everything after 2026-11-11 is my own work.
> See [Project history & my role](#project-history--my-role).

## Architecture

```text
Browser → CloudFront → S3 (frontend)
                    → API Gateway (JWT authoriser) → VPC Link → internal ALB → Fargate API
Browser → presigned PUT → S3 raw CSV (pinned VersionId)
        → POST /imports/s3 → SQL outbox → dedicated SQS queue → Fargate Worker
API / Worker → private RDS PostgreSQL: one database, baseline / tenant / runtime schemas
```

Upload once, then read the dashboard. The API never parses or computes; the Worker validates,
converts units, and commits observations, incremental peer statistics (count / sum / exact-median
cursor) and the job's completion in **one SQL transaction**. Reports read a consistent snapshot.
Code map and data flow: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · API: [docs/API.md](docs/API.md) ·
data rules: [docs/DATA.md](docs/DATA.md) · operations: [cloud/README.md](cloud/README.md).

## Security & isolation

- **Identity:** Cognito access tokens, verified at API Gateway and again in the API (JWKS, exact issuer).
- **Tenant from the database, not the token:** the tenant comes from a server-side `tenant_membership`
  lookup on the token's `sub`. Cognito groups and any `tenant_id` in a request or CSV are not trusted.
  Memberships are bound by an operator task.
- **Least privilege:** the API and Worker have separate IAM task roles and separate database roles
  (`spip_api`, `spip_worker`). Neither owns tables or has `BYPASSRLS`; the API cannot write observations.
  S3 access is limited to `Get`/`Put` on `tenants/*/uploads/*`, with no bucket listing.
- **Forced row-level security** on private observations, statistics and jobs (`FORCE ROW LEVEL SECURITY`
  in [migrations/006_runtime.sql](migrations/006_runtime.sql)). The Worker is a trusted back end that can
  set any tenant context, so RLS does not defend against a compromised Worker.
- **cdk-nag** (`AwsSolutionsChecks`) runs on every synth. All 27 suppressions carry a written reason.
- **Data lifecycle:** raw CSVs under `tenants/` expire after `upload_retention_days` (default 30, min 7).
  Non-current versions and incomplete multipart uploads are removed after 1 day. A `TenantErasure` task
  deletes one tenant's rows in a single transaction, then every S3 object version
  ([cloud/README.md](cloud/README.md#数据保留与租户删除)).
- **No account identifiers in Git:** the account ID, frontend origin and Cognito IDs are `${SPIP_...}`
  placeholders in tracked config, expanded from the environment at deploy time ([cloud/.env.example](cloud/.env.example)).

## Reliability

- **Per-tenant head-of-line dispatch:** only each tenant's oldest unfinished job is sent to SQS, so
  uploads apply in server-received order. Different tenants run in parallel.
- **Delivery generations:** each dispatch reserves a token with a 300 s deadline before sending.
  A late or duplicate message from an older generation cannot claim the job.
- **Database-clock leases with fencing tokens:** a 900 s lease, renewed every 30 s. An expired Worker
  cannot commit. Processing attempts are counted in SQL, not by SQS receive counts.
- **DLQ reconciliation:** SQL recovery is committed before a DLQ message is deleted. Live, unknown and
  malformed records are kept.
- **Crash-injection recovery** was verified in the cloud: see the table below.

## Verification

Cloud acceptance (2026-12-05), from [cloud/README.md](cloud/README.md#本轮验收):

| Check | Result |
|---|---|
| Edge and auth | CloudFront home / health 200; unauthenticated business requests 401; real Cognito token upload and report via CloudFront |
| Correctness and isolation | Two user samples processed automatically, 2025 EUI 145 / 260; idempotency, async errors and cross-tenant job / object / report isolation pass |
| Database roles | RLS, public read-only and "API cannot write observations" checked with the real API / Worker task roles and DB credentials |
| DLQ | A duplicate message for a completed job was reconciled by the Worker without re-running the job |
| Crash injection (exit code 17) | Same tenant's next job waits, other tenants continue; lease expiry recovers; after the S3 object is overwritten, the original VersionId is still processed |
| 5,000 observations / 979,084 bytes | Confirm 0.31 s; including direct upload about 1.00 s; end to end about 10.5 s |
| Reads | 36 report reads at concurrency 6, no errors, p95 about 3.0 s; two tenants × 5,000 rows in parallel with overlapping RUNNING |

Stress test and tuning (2026-12-06), full path CloudFront → API Gateway, 4 temporary tenants,
from [cloud/README.md](cloud/README.md#压力测试与调优2026-12-06):

| Scenario | Before (1 × 0.25 vCPU) | After |
|---|---|---|
| `/entities`, concurrency 20 | about 2.4 req/s, p95 10.7 s | 15.4 req/s, p95 2.0 s |
| `/entities`, concurrency 80 | 159/640 failed (pool exhaustion 500, task replacement 502, timeouts) | 0 failed, 14.9 req/s, p95 8.2 s |
| `/analysis`, concurrency 80 | 50/640 failed | 0 failed, 13.8 req/s, p95 12.4 s |
| Upload 1k / 10k / 33k rows (33k = 10 MiB) | 14 / 31 / 108 s | 6 / 15 / 52 s |
| 34k rows (over 10 MiB) | S3 accepted any size; rejected only at confirm | 413 at presign; presigned URL bound to Content-Length |

Fixes: a bounded per-process DB connection pool (503 on timeout), report caching keyed by data
revision with single-flight loading, a gzip catalogue, batched boundary queries, and resized API
(0.5 vCPU / 1 GB) and Worker (1 vCPU / 2 GB) tasks with retuned scaling and health checks.

**Limits.** These are small-scale measurements on the real deployment. They exclude interactive
browser-login acceptance and **do not represent maximum capacity**. Worker scale-out on queue backlog takes
about 90 s, so four tenants each uploading 10k rows were still processed serially by one Worker
(queued 1–54 s, last end-to-end 76 s). RDS `db.t4g.micro` CPU credits reached 0 during the test.
Connection budget: API 3 × 8 + Worker 4 × 4 = 40.

**Upload limit: 100 MiB** (10 MiB in the measurements above). Raising it exposed a slow path: under
RLS, PostgreSQL ignored the expression index used to find affected peer groups, so re-uploading the same
100 MiB file took about 55 min locally. Lookups now use plain-column indexes (migration 007): 217 s, and
93 s for a first upload (local Docker, not yet measured in the cloud). Streaming, chunked processing for
larger files is future work ([cloud/README.md](cloud/README.md#大文件上传100-mib)).

## Run locally

Requires uv, Node.js 22.12+, and, for uploads, a dedicated Standard SQS queue (local and cloud queues
must differ). Without a queue, reads work and uploads return 503 rather than running in-process.

```bash
uv sync --locked
uv run spip                 # API on http://localhost:8000 (docs at /docs)
export SPIP_IMPORT_QUEUE_URL=... SPIP_IMPORT_DLQ_URL=...   # in both API and Worker shells
uv run spip-worker          # separate process; polls SQS, writes data/local/spip.sqlite3
cd frontend && cp .env.example .env.local && npm ci && npm run dev   # http://localhost:5173, demo login
```

Then upload [`tower_a.csv`](tests/user/data/tower_a.csv) and [`tower_b.csv`](tests/user/data/tower_b.csv) on **Upload Data**;
in **Comparison**, 2025 EUI should be **145 / 260 kWh/m²/yr**. Trial and stress steps: [tests/README.md](tests/README.md).

## Checks

```bash
uv run pytest -q                                              # backend + cloud tooling: 216 passed
uv run python tests/functional/smoke.py
uv run --locked --project cloud/infra pytest -q cloud/infra/tests   # CDK: 42 passed
bash cloud/scripts/test_backend_postgres.sh                   # Docker PostgreSQL + TLS: 18 passed
cd frontend && npm ci && npm run lint && npm test && npm run build   # frontend: 37 passed
```

Counts are from a full run on 2026-12-06; CI (`.github/workflows/checks.yml`) runs all five on every push. None of these checks need AWS credentials. The PostgreSQL
script starts a throwaway container and never connects to RDS. Test roles and stress commands:
[tests/README.md](tests/README.md).

## Project history & my role

**Course project (team of 5, until 2026-11-11).** SPIP began as a CS5224 group project in
[sctham26/CS5224-Project](https://github.com/sctham26/CS5224-Project). My fork point is `07d9d3a`
(Merge pull request #5). I was responsible for designing and implementing the cloud architecture, with a focus on:

- **Load balancing and scaling:** the API Gateway → VPC Link → internal ALB entry path, and bounded,
  independent autoscaling of the ECS API and queue Worker services.
- **Authentication and authorisation:** the Cognito user pool and frontend login, JWT authorisers on the
  API Gateway routes, operator-provisioned tenant memberships (tenants come from the database, not from
  Cognito groups), and the application-role model.

The upstream README's ownership table lists me against `infra/`, `backend_cloud/`, `scripts/`, CI/CD
and frontend auth, shared with one teammate for the cloud directories. The design and hand-off notes from
this phase remain in the upstream repository at the fork point ([`07d9d3a`](https://github.com/sctham26/CS5224-Project/tree/07d9d3a/docs)).

**Independent continuation (since the fork).** Every commit in `git log 07d9d3a..HEAD` was made by me:

| Commit | Work |
|---|---|
| `d7419fd` | Restructured the repository (`src/spip` package with uv, `cloud/` for infra / runtime / scripts) and archived the course documents |
| `418912d` | New data pipeline with measurement-boundary checks; exact incremental peer statistics; standalone SQS Worker with head-of-line dispatch, delivery generations, leases and DLQ reconciliation; PostgreSQL single-database runtime with separate roles and forced RLS (migrations 005 / 006); S3 direct upload with pinned VersionId; tenant erasure and S3 lifecycle; cloud redeploy and acceptance |
| `2c5293e` | Cloud stress test and tuning: DB connection pool, revision-keyed report cache with single-flight, gzip catalogue, batched imports, size-bound presign, ECS sizing and scaling |
| `e726113` | Fixed a start-up race when several processes open the same local SQLite file |

**Use of an AI coding agent.** In the independent continuation I used an AI coding agent (Claude Code)
to help write code, tests and documentation. I directed the work and am responsible for the design
and for the cloud results reported here. Recent commits record the agent's part with a
`Co-Authored-By: Claude` trailer.
