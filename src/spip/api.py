"""HTTP API wrapping the analytics engine for the React dashboard.

Endpoints:
  GET  /health                                    (unprotected; ALB probe)
  GET  /analysis/{entity_id}?scope=&reporting_year=   (bearer token)
  POST /imports                                    (multipart CSV, SQS outbox, 202)
  GET  /imports[/{job_id}]                          (durable progress)
  GET  /analysis-jobs/{job_id}                      (legacy saved reports only)
  POST /analyze                                    (legacy file-only analysis)

Every read is scoped to the caller's verified tenant: the data source returns the
public baseline plus that tenant's own rows only. The separate SQS worker commits
observations and exact cohort statistics together. Local GETs read indexed SQL.

Run: uv run spip --reload
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import logging
import uuid
from contextlib import asynccontextmanager
from io import BytesIO
import threading
import time
from collections import OrderedDict

import pandas as pd

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from .auth import AuthError, Authenticator, InvalidToken, NoMembership, Principal, build_authenticator
from .contract import (
    ContractInputError,
    EntityNotFound,
    analyse_dataframe_to_contract,
)
from .datastore import DataSource, KeyedGates, build_data_source
from .boundaries import is_benchmarkable, quality_for
from .jobs import (
    IdempotencyConflict,
    JobError,
    build_pipeline,
    envelope_for,
    owns_upload_key,
    JobQueue,
)
from .schemas import ReportingScope
from .import_baseline import ImportError_
from .local_store import LocalStore
from .import_pipeline import UploadJobs

METRICS = os.environ.get("SPIP_METRICS", "config/metrics.yaml")
RULES = os.environ.get("SPIP_RULES", "config/peer_rules.yaml")
# Only the deployed dashboard origins may call the API from a browser.
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "SPIP_ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:4173"
    ).split(",")
    if origin.strip()
]

@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()
    async def dispatch_outbox():
        while not stop.is_set():
            interval = .5
            if isinstance(_datasource, LocalStore) and _import_queue is not None:
                try:
                    await asyncio.to_thread(UploadJobs(_datasource).dispatch, _import_queue)
                except Exception:
                    logging.getLogger(__name__).exception('SQS dispatch failed; durable uploads remain pending')
                    interval = 5
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass
    task = asyncio.create_task(dispatch_outbox())
    yield
    stop.set()
    await task


app = FastAPI(title="SPIP ESG Analytics Engine", version="0.3.0", lifespan=lifespan)

#: Optional prefix for deployments that keep the browser-facing `/api` segment at the
#: gateway instead of stripping it. Default "" matches the CDK route definitions
#: (`/uploads`, `/jobs`, ...). `/health` stays unprefixed for the ALB probe either way.
PREFIX = os.environ.get("SPIP_API_PREFIX", "").rstrip("/")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)

_authenticator: Authenticator = build_authenticator()
_datasource: DataSource = build_data_source()
# Upload presigning, job state and dispatch are absent locally; routes answer 503.
_job_store, _uploader, _job_queue = build_pipeline()
_import_queue = JobQueue(os.environ['SPIP_IMPORT_QUEUE_URL']) if os.environ.get('SPIP_IMPORT_QUEUE_URL') else None
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


class JobRequest(BaseModel):
    """Envelope for ``POST /jobs``; the upload key must be the caller's own."""

    upload_key: str
    entity_id: str
    reporting_year: int | None = None
    scope: str = "asset"


def _scope(value: str) -> ReportingScope:
    try:
        return ReportingScope(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"invalid scope {value!r}") from None


def get_principal(request: Request) -> Principal:
    """FastAPI dependency: verify the bearer token and resolve the tenant.

    Delegates to the module-level authenticator so a test or deployment can swap
    it without touching the route definitions.
    """
    try:
        return _authenticator.authenticate(request.headers.get("authorization"))
    except NoMembership as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except AuthError as exc:  # invalid/expired/missing token -> 401
        raise HTTPException(
            status_code=401,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from None


#: Repeat reads of one report are served from memory. ``0`` disables the cache.
ANALYSIS_TTL = float(os.environ.get("SPIP_ANALYSIS_CACHE_TTL_SECONDS", 60))
ANALYSIS_MAX = int(os.environ.get("SPIP_ANALYSIS_CACHE_MAX", 128))


def _analyse(df, entity_id: str, reporting_year: int | None, scope: str, tenant: str) -> dict:
    try:
        return analyse_dataframe_to_contract(
            df=df,
            entity_id=entity_id,
            metrics_path=METRICS,
            peer_rules_path=RULES,
            reporting_year=reporting_year,
            scope=scope,
            tenant_id=tenant,
        )
    except EntityNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ContractInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


_analysis_lock = threading.Lock()
_analysis_cache: OrderedDict[tuple, tuple[float, object, dict]] = OrderedDict()
_analysis_gates = KeyedGates()


def _cached_analysis(df, entity_id: str, reporting_year: int | None, scope: str, tenant: str) -> dict:
    """Serve a repeated report from memory; recompute on a fresh data frame.

    The key holds ``id(df)`` and the entry pins the frame, so its id cannot be
    reused while the entry lives; a datasource reload hands back a new object and
    therefore misses.
    """
    if ANALYSIS_TTL <= 0:
        return _analyse(df, entity_id, reporting_year, scope, tenant)

    key = (id(df), tenant, scope, entity_id, reporting_year)

    def cached():
        with _analysis_lock:
            hit = _analysis_cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
                _analysis_cache.move_to_end(key)
                return hit[2]
            _analysis_cache.pop(key, None)
            return None

    result = cached()
    if result is not None:
        return result
    with _analysis_gates.hold(key):
        result = cached()
        if result is not None:
            return result
        result = _analyse(df, entity_id, reporting_year, scope, tenant)
        with _analysis_lock:
            _analysis_cache[key] = (time.monotonic() + ANALYSIS_TTL, df, result)
            while len(_analysis_cache) > ANALYSIS_MAX:
                _analysis_cache.popitem(last=False)
    return result


@app.get("/health")
async def health() -> dict:
    """Liveness only; readiness is asserted by the deployment, not here.

    ``async`` on purpose: it answers on the event loop, so a saturated request
    thread pool cannot make the load balancer replace a busy but healthy task.
    """
    return {"status": "ok"}


try:
    from psycopg_pool import PoolTimeout
except ImportError:  # pragma: no cover - local SQLite installs without the pool
    PoolTimeout = None

if PoolTimeout is not None:
    @app.exception_handler(PoolTimeout)
    async def _database_busy(request: Request, exc: Exception) -> JSONResponse:
        """Shed load explicitly instead of a 500 when every pooled connection is busy."""
        return JSONResponse({'detail': 'The service is busy; please retry shortly.'},
                            status_code=503, headers={'Retry-After': '2'})


def _text(value) -> str:
    """NaN-safe string for optional columns."""
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value).strip()


class _VersionedCache:
    """Small per-process cache of encoded catalogue responses.

    Keys include the tenant's data version, so a completed upload or a public
    publication is visible on the next request; the TTL bounds any other drift.
    """

    def __init__(self, ttl=60.0, size=256):
        self.ttl, self.size, self.lock, self.entries = ttl, size, threading.Lock(), OrderedDict()
        self.gates = KeyedGates()

    def get_or_load(self, key, loader):
        hit = self.get(key)
        if hit is not None:
            return hit
        with self.gates.hold(key):
            hit = self.get(key)
            return hit if hit is not None else self.put(key, loader())

    def get(self, key):
        with self.lock:
            hit = self.entries.get(key)
            if hit and hit[0] > time.monotonic():
                self.entries.move_to_end(key)
                return hit[1]
            self.entries.pop(key, None)
            return None

    def put(self, key, value):
        with self.lock:
            self.entries[key] = (time.monotonic() + self.ttl, value)
            while len(self.entries) > self.size:
                self.entries.popitem(last=False)
        return value


_catalogue_cache = _VersionedCache(float(os.environ.get('SPIP_CATALOGUE_CACHE_SECONDS', '60')))


@app.get(f"{PREFIX}/entities")
def list_entities(
    request: Request,
    scope: str | None = None,
    principal: Principal = Depends(get_principal),
) -> JSONResponse:
    """Discovery endpoint: entities and reporting years the caller may analyse.

    Years come from the data, so absent years (e.g. 2021) are never offered.
    IDs are source-vintage specific; ``entity_name`` and ``postal_code`` are the
    stable cross-vintage keys.
    """
    if isinstance(_datasource, LocalStore):
        scope_value = _scope(scope).value if scope else None
        key = (_datasource, principal.tenant_id, scope_value, _datasource.catalogue_version(principal.tenant_id))
        def encode():
            entities = _datasource.catalogue(principal.tenant_id, scope_value)
            raw = json.dumps({'count': len(entities), 'tenant_id': principal.tenant_id, 'entities': entities}).encode()
            # Compressed once per data version. API Gateway caps a response at 10 MB,
            # which an uncompressed catalogue of ~30k properties already exceeds.
            return raw, gzip.compress(raw, compresslevel=6)
        bodies = _catalogue_cache.get_or_load(key, encode)
        headers = {'Vary': 'Accept-Encoding'}
        if 'gzip' in request.headers.get('accept-encoding', '').lower():
            return Response(content=bodies[1], media_type='application/json',
                            headers={**headers, 'Content-Encoding': 'gzip'})
        return Response(content=bodies[0], media_type='application/json', headers=headers)
    df = _datasource.load(principal.tenant_id)
    if scope is not None:
        df = df[df["reporting_scope"].astype(str).str.lower() == _scope(scope).value]

    frame = df[df["entity_id"].notna()]
    entities = []
    for (entity_id, entity_scope), group in frame.groupby([
        frame["entity_id"].astype(str), frame["reporting_scope"].astype(str).str.lower(),
    ]):
        years = sorted(
            {int(y) for y in group["reporting_year"].dropna().unique()}, reverse=True
        )
        if not years:
            continue  # no usable observation -> cannot be analysed
        usable = group[is_benchmarkable(group)]
        usable_years = sorted({int(y) for y in usable['reporting_year'].dropna()}, reverse=True)
        first = group[group['reporting_year'].astype(int) == years[0]].iloc[0]
        quality = quality_for(first)
        entities.append(
            {
                "entity_id": entity_id,
                "entity_name": _text(first.get("entity_name")) or entity_id,
                "postal_code": _text(first.get("postal_code")),
                "property_type": _text(first.get("property_type")),
                "region": _text(first.get("region")),
                "scope": entity_scope,
                "reporting_years": years,
                "latest_reporting_year": years[0],
                "usable_reporting_years": usable_years,
                "data_availability": "AVAILABLE" if usable_years else "NO_COMPARABLE_VALUES",
                "measurement_boundary": quality['measurement_boundary'],
                "parent_entity_id": quality['parent_entity_id'],
            }
        )

    entities.sort(key=lambda e: (e["scope"], e["property_type"], e["entity_id"]))
    return JSONResponse(
        {
            "count": len(entities),
            "tenant_id": principal.tenant_id,
            "entities": entities,
        }
    )


@app.get(f"{PREFIX}/analysis/{{entity_id}}")
def get_analysis(
    entity_id: str,
    scope: str = "asset",
    reporting_year: int | None = None,
    principal: Principal = Depends(get_principal),
) -> JSONResponse:
    _scope(scope)
    if isinstance(_datasource, LocalStore):
        try:
            result = _datasource.report(principal.tenant_id, entity_id, reporting_year, scope, METRICS, RULES)
        except EntityNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        if result is None:
            return JSONResponse({'status': 'UPDATING', 'message': 'Statistics are being prepared.'}, status_code=202)
        return JSONResponse(result)
    df = _datasource.load(principal.tenant_id)
    return JSONResponse(
        _cached_analysis(df, entity_id, reporting_year, scope, principal.tenant_id)
    )


@app.post(f"{PREFIX}/analyze")
def post_analyze(
    file: UploadFile = File(...),
    entity_id: str = "",
    reporting_year: int | None = None,
    scope: str = "asset",
    principal: Principal = Depends(get_principal),
) -> JSONResponse:
    """Local/synchronous upload path. Kept for compatibility, not a cloud flow."""
    _scope(scope)
    if not entity_id:
        raise HTTPException(status_code=422, detail="entity_id is required")
    # A plain def runs in the thread pool, so parsing and analysis do not block the event loop.
    frame = _read_csv(file.file.read(MAX_UPLOAD_BYTES + 1))
    try:
        return JSONResponse(_analyse(frame, entity_id, reporting_year, scope, principal.tenant_id))
    except (KeyError, ValueError, TypeError) as exc:  # missing columns or unparseable values
        raise HTTPException(status_code=422, detail=f'CSV does not match the expected columns or types: {exc}') from None


def _read_csv(body: bytes):
    if len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="CSV must be at most 100 MiB")
    try:
        # Preserve identifiers and postal codes, including leading zeroes.
        frame = pd.read_csv(BytesIO(body), dtype=str, keep_default_na=False).replace("", None)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"unreadable CSV: {exc}") from None
    return frame


def _local_store() -> LocalStore:
    if not isinstance(_datasource, LocalStore):
        raise HTTPException(status_code=503, detail="The import/analysis workflow currently requires local SQLite; AWS adaptation is pending.")
    return _datasource


@app.get(f'{PREFIX}/imports/config')
def import_configuration(principal: Principal = Depends(get_principal)):
    return {'mode': 's3' if getattr(_datasource, 'cloud_uploads', False) else 'multipart', 'max_bytes': MAX_UPLOAD_BYTES}


class S3ImportRequest(BaseModel):
    key: str
    version_id: str
    filename: str
    sha256: str
    size: int


@app.post(f'{PREFIX}/imports/s3', status_code=202)
def post_s3_import(payload: S3ImportRequest, principal: Principal = Depends(get_principal),
                   idempotency_key: str | None = Header(None, alias='Idempotency-Key', min_length=1)):
    store = _local_store()
    if not getattr(store, 'cloud_uploads', False) or _uploader is None or _import_queue is None:
        raise HTTPException(status_code=503, detail='S3 import service is not configured')
    if principal.tenant_id == 'PUBLIC':
        raise HTTPException(status_code=403, detail='The public baseline is read-only')
    import re
    if not owns_upload_key(principal.tenant_id, payload.key):
        raise HTTPException(status_code=403, detail='Upload is not owned by this tenant')
    if not re.fullmatch('[0-9a-f]{64}', payload.sha256) or not payload.version_id or not payload.filename.lower().endswith('.csv') or not 0 < payload.size <= MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=422, detail='Invalid CSV upload metadata')
    from botocore.exceptions import ClientError
    try:
        head = _uploader.client.head_object(Bucket=_uploader.bucket, Key=payload.key, VersionId=payload.version_id)
    except ClientError:
        raise HTTPException(status_code=422, detail='Uploaded object/version is unavailable') from None
    if head['ContentLength'] != payload.size:
        raise HTTPException(status_code=422, detail='Uploaded object length differs from confirmation')
    source = json.dumps(dict(key=payload.key, version_id=payload.version_id, sha256=payload.sha256, size=payload.size)).encode()
    try:
        return UploadJobs(store).submit(principal.tenant_id, source, payload.filename,
            idempotency_key or str(uuid.uuid4()), request_hash=payload.sha256)
    except IdempotencyConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@app.post(f"{PREFIX}/imports", status_code=202)
def post_import(
    file: UploadFile = File(...),
    principal: Principal = Depends(get_principal),
    idempotency_key: str | None = Header(None, alias='Idempotency-Key', min_length=1),
):
    """Local multipart acceptance; cloud clients use versioned S3 confirmation."""
    store = _local_store()
    if getattr(store, 'cloud_uploads', False):
        raise HTTPException(status_code=422, detail='Upload directly to S3, then confirm at /imports/s3')
    if _import_queue is None:
        raise HTTPException(status_code=503, detail='Configure SPIP_IMPORT_QUEUE_URL and start the SQS import worker.')
    body = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail='CSV must be at most 100 MiB')
    if not body or not (file.filename or '').lower().endswith('.csv'):
        raise HTTPException(status_code=422, detail='Choose a non-empty CSV file.')
    try:
        return UploadJobs(store).submit(principal.tenant_id, body, file.filename, idempotency_key or str(uuid.uuid4()))
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.get(f'{PREFIX}/imports')
def recent_imports(principal: Principal = Depends(get_principal)):
    return {'jobs': UploadJobs(_local_store()).recent(principal.tenant_id)}


@app.get(f'{PREFIX}/imports/{{job_id}}')
def get_import(job_id: str, principal: Principal = Depends(get_principal)):
    job = UploadJobs(_local_store()).get(principal.tenant_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail='Upload not found')
    return job


class AnalysisRequest(BaseModel):
    entity_id: str
    reporting_year: int
    scope: str = "asset"


@app.post(f"{PREFIX}/analysis-jobs", status_code=202)
def post_analysis_job(
    payload: AnalysisRequest,
    principal: Principal = Depends(get_principal),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1),
):
    raise HTTPException(status_code=410, detail='Uploads are processed automatically through SQS. Read /imports/{job_id} for progress.')


@app.get(f"{PREFIX}/analysis-jobs/{{job_id}}")
def get_analysis_job(job_id: str, principal: Principal = Depends(get_principal)):
    job = _local_store().get_analysis(principal.tenant_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


def _pipeline_ready() -> None:
    if _uploader is None or _job_queue is None:
        raise HTTPException(status_code=503, detail="upload pipeline is not configured")


class UploadReservation(BaseModel):
    size: int


@app.post(f"{PREFIX}/uploads", status_code=201)
def post_uploads(payload: UploadReservation,
                 principal: Principal = Depends(get_principal)) -> JSONResponse:
    """Presign a browser PUT into the caller's own tenant upload prefix.

    The client must state the file size: oversized files are refused before any
    bytes move, and the signed URL only accepts a body of exactly that length.
    """
    size = payload.size
    if not 0 < size <= MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail='CSV must be between 1 byte and 100 MiB')
    if getattr(_datasource, 'cloud_uploads', False):
        if _uploader is None or _import_queue is None:
            raise HTTPException(status_code=503, detail='S3 import service is not configured')
        if principal.tenant_id == 'PUBLIC':
            raise HTTPException(status_code=403, detail='The public baseline is read-only')
        return JSONResponse(_uploader.presign(principal.tenant_id, size), status_code=201)
    _pipeline_ready()
    return JSONResponse(_uploader.presign(principal.tenant_id, size), status_code=201)


@app.post(f"{PREFIX}/jobs", status_code=202)
def post_jobs(
    payload: JobRequest,
    principal: Principal = Depends(get_principal),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1),
) -> JSONResponse:
    """Accept an uploaded object for asynchronous analysis.

    Idempotent per tenant + endpoint + request hash: an identical retry returns
    the same job, a changed body under the same key is ``409``.
    """
    _pipeline_ready()
    _scope(payload.scope)
    if not payload.entity_id:
        raise HTTPException(status_code=422, detail="entity_id is required")
    # An inaccessible upload reference is a 404 so its existence is never revealed.
    if not owns_upload_key(principal.tenant_id, payload.upload_key):
        raise HTTPException(status_code=404, detail="upload_key not found")

    request_hash = hashlib.sha256(
        json.dumps(
            {
                "upload_key": payload.upload_key,
                "entity_id": payload.entity_id,
                "reporting_year": payload.reporting_year,
                "scope": payload.scope,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    try:
        job, replayed = _job_store.create_or_get(
            principal.tenant_id,
            idempotency_key,
            request_hash,
            entity_id=payload.entity_id,
            upload_key=payload.upload_key,
            scope=payload.scope,
            reporting_year=payload.reporting_year,
        )
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except JobError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None

    if not replayed or job.status == "QUEUED":
        try:
            _job_queue.send(envelope_for(job))
        except Exception as exc:  # dispatch failure: job stays QUEUED for a resend
            raise HTTPException(status_code=503, detail=f"could not queue job: {exc}") from None

    headers = {"Idempotent-Replay": "true"} if replayed else None
    return JSONResponse(job.public(), status_code=202, headers=headers)


@app.get(f"{PREFIX}/jobs/{{job_id}}")
def get_job(job_id: str, principal: Principal = Depends(get_principal)) -> JSONResponse:
    """Ownership-checked job state; other tenants see 404, never metadata."""
    job = _job_store.get(principal.tenant_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return JSONResponse(job.public())
