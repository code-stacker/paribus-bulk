# Hospital Bulk Processing API

A standalone FastAPI service that accepts hospital CSV files and integrates with the deployed Hospital Directory API.

## Features

- `POST /hospitals/bulk` accepts a CSV upload and starts a batch.
- CSV validation requires `name,address`; `phone` is optional.
- Maximum of 20 hospital records and 1 MB per CSV.
- A UUID is generated per batch and sent as `creation_batch_id` to the directory API.
- Up to five individual hospital requests run concurrently by default.
- The batch activation endpoint is called only after every hospital has been created successfully.
- Progress and per-row outcomes are available by polling the batch endpoint.
- Failed rows can be retried without repeating successful creates. If only activation failed, resume retries activation without recreating hospitals.
- Short retries are applied to network errors, HTTP 429, and HTTP 5xx responses.

## Requirements

Python 3.8+

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\\activate
pip install -r requirements.txt
uvicorn app:app --reload
```

## Run with Docker Compose
Requirements: Docker Engine and the Docker Compose plugin.

Build the image and start the API:
```bash
docker compose up --build -d
```

The service listens on `http://127.0.0.1:8000`. Swagger UI is at `/docs`.

Set `HOSPITAL_DIRECTORY_API_URL` to override the upstream API root. The default is `https://hospital-directory.onrender.com`.

## API

### Validate a CSV before processing

```bash
curl -X POST http://127.0.0.1:8000/hospitals/bulk/validate \
  -F 'file=@hospitals.csv'
```

A valid file returns `200` with `valid: true`. Validation errors return `422` with row/field details.

### Start bulk creation

```bash
curl -X POST http://127.0.0.1:8000/hospitals/bulk \
  -F 'file=@hospitals.csv'
```

Returns `202 Accepted` with a `batch_id`. Processing may already have advanced by the time the response is received.

### Poll progress / retrieve results

```bash
curl http://127.0.0.1:8000/hospitals/bulk/{batch_id}
# Alias:
curl http://127.0.0.1:8000/hospitals/bulk/{batch_id}/progress
```

The response includes `status`, counts, `progress_percent`, elapsed processing time, activation state, and per-row results. `processed_hospitals` counts rows whose current create attempt has completed (successfully or unsuccessfully); `failed_hospitals` is a subset of this count.

### Resume a failed batch

```bash
curl -X POST http://127.0.0.1:8000/hospitals/bulk/{batch_id}/resume
```

Only rows marked failed are retried. Existing successful creates are retained. If all creates succeeded but activation failed, only the activation request is retried.

## CSV format

```csv
name,address,phone
General Hospital,123 Main Street,555-0100
City Clinic,45 Park Avenue,
```

`name` and `address` are required and cannot be blank. `phone` may be omitted as a column or left empty. Header names are case-insensitive; extra and duplicate columns are rejected. Fully blank lines are ignored.

## Upstream integration assumptions

The upstream documentation UI did not expose a machine-readable schema during implementation. The integration follows the supplied API contract and submits:

```json
{
  "name": "General Hospital",
  "address": "123 Main Street",
  "phone": "555-0100",
  "creation_batch_id": "<generated-uuid>"
}
```

The service calls `POST /hospitals/` for each row and then `PATCH /hospitals/batch/{batch_id}/activate` once all creates succeed. A successful create response is expected to contain `id` (or `hospital_id`); absence of an ID does not change the successful HTTP outcome.

## Testing

```bash
pytest -q
```


## Design notes and production hardening

- Batch records are stored in process memory. Restarting the service clears progress; use a database and durable queue for multi-worker or production deployment.
- This implementation uses polling, avoiding a separate WebSocket connection. Poll `GET /hospitals/bulk/{batch_id}` for live progress.
