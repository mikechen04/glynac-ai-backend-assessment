# Data Extraction Service (Django + DRF)

A Django REST backend that runs **asynchronous extraction jobs** against a third-party source API,
tracks their lifecycle, and serves the extracted contact records. It implements the endpoint
contract and edge-case behaviour from the team's
[API test guidelines](https://github.com/greentreegroup/policy/blob/main/TEST-GUIDELINES-V1.md).

- **Stack:** Django 5.2, Django REST Framework, drf-spectacular (OpenAPI/Swagger), django-environ
- **Job lifecycle:** `pending → in_progress → completed | cancelled | failed`
- **Sources:** `mock` (offline, deterministic – default) and `http` (any paginated JSON API)

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
python manage.py migrate
python manage.py seed_jobs         # optional: demo data (pending/completed/cancelled/failed)
python manage.py runserver
```

- Swagger UI: <http://127.0.0.1:8000/api/docs/>
- ReDoc: <http://127.0.0.1:8000/api/redoc/>
- OpenAPI schema: <http://127.0.0.1:8000/api/schema/>
- Admin (optional): `python manage.py createsuperuser`, then `/admin/`

## Configuration (`.env`)

See [`.env.example`](.env.example) – every variable is documented there. Key ones:

| Variable | Purpose |
|---|---|
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS` | Standard Django settings (secret key is **required** when `DEBUG=False`) |
| `DATABASE_URL` | SQLite by default; use `postgres://…` in production |
| `DEFAULT_SOURCE` | `mock` or `http` |
| `SOURCE_API_URL`, `SOURCE_PAGE_SIZE`, `SOURCE_RATE_LIMIT_RETRIES` | Used by the `http` source |
| `EXTRACTION_ASYNC` | `True` = background thread per job, `False` = run inline |
| `MOCK_SOURCE_DELAY` | Per-page delay for the mock source so you can watch polling/cancel |

## API (all under `/api/v1/`)

| Method & path | Description | Success | Errors |
|---|---|---|---|
| `POST /scan/start` | Start a job. Body `{"api_token": "...", "source": "mock"}` (token may instead be sent in the `X-Source-Token` header) | 202 `{job_id,status,message}` | 400 validation, 401 token rejected by source, 409 identical job already active (returns its `job_id`) |
| `GET /scan/status/<job_id>` | Status, `record_count`, `start_time`, `end_time`, `error_message` | 200 | 404 |
| `GET /scan/result/<job_id>?limit=&offset=` | Paginated records (`id_from_service`, `email`, `first_name`, `last_name`) | 200 `{count,next,previous,results}` | 404, 409 job not completed |
| `POST /scan/cancel/<job_id>` | Cancel a pending/in-progress job | 200 | 404, 409 already finished |
| `DELETE /scan/remove/<job_id>` | Delete a finished job and its records | 200 | 404, 409 still running |
| `GET /jobs/jobs?status=&source=&limit=&offset=` | List jobs, newest first | 200 paginated | 400 bad status |
| `GET /jobs/statistics` | Totals, per-status counts, total records, average extraction seconds | 200 | – |
| `GET /health` | `{"status":"ok","database":"ok"}` | 200 | 503 if DB down |

Errors are always JSON: `{"detail": "<actionable message>"}` (or a field→messages map for validation).
Pagination is `limit`/`offset` (default 50, max 1000).

### Try it with the mock source

```bash
curl -X POST localhost:8000/api/v1/scan/start -H "Content-Type: application/json" \
     -d '{"api_token": "test-demo-1"}'
curl localhost:8000/api/v1/scan/status/<job_id>
curl "localhost:8000/api/v1/scan/result/<job_id>?limit=10"
curl -X DELETE localhost:8000/api/v1/scan/remove/<job_id>
```

Mock tokens select behaviour: `test-*` → 25 records · `test-empty` → 0 · `test-large` → 2 500 ·
`test-fail` → job fails mid-way (source 503) · `test-ratelimit` → rate-limit failure ·
`test-invalid` or any non-`test-` token → 401.

## Design notes

- **No secrets at rest:** only a SHA-256 hash of the token is stored; the raw token lives in memory
  for the duration of the run.
- **Duplicate prevention** is enforced by a partial `UniqueConstraint` (one active job per
  token+source), so concurrent identical requests cannot both create jobs.
- **Race-free transitions:** start/cancel/complete/fail are conditional `UPDATE … WHERE status=…`
  statements, so a cancel can never be overwritten by a finishing job.
- **Source resilience:** the `http` source retries `429` (honouring `Retry-After`), maps `401/403`
  to a clear auth error, and any source failure moves the job to `failed` with `error_message`.
  Unexpected exceptions also fail the job, so none is ever stuck `in_progress`.
- **Input hardening:** job ids are UUID path converters (injection strings → 404); tokens are
  validated by regex/length; malformed JSON bodies → 400.
- Jobs run in a daemon thread to keep the project dependency-free. For production-scale workloads
  swap `scans/services/runner.launch` for a Celery/RQ task – nothing else changes. Jobs in flight
  when the process restarts are not resumed.

## Tests

```bash
python manage.py test
```

36 tests cover the guideline's three groups: **seeded-data** tests (status, results, pagination,
list/filter, statistics, health, cancel, remove), **end-to-end extraction** against the mock source
(large volumes, failure, rate-limit, duplicates) and **edge cases** (bad/missing token, unknown ids,
ID injection, incomplete-job results, invalid cancels, malformed JSON, HTTP-source retry logic,
schema/Swagger availability).

## Project layout

```
config/            settings, urls (Swagger at /api/docs/)
scans/models.py    ExtractionJob, ExtractedRecord
scans/views.py     the 8 endpoints (documented with drf-spectacular)
scans/services/    source.py (mock + http clients), runner.py (job execution)
scans/tests/       API test suite
scans/management/  seed_jobs command
```
