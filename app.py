"""Hospital bulk processing API.

The service stores batch state in memory. Run with:
    uvicorn app:app --reload
"""

import csv
import io
from typing import Any, Dict, List

from config.app import  UPSTREAM_BASE_URL
from config.constants import DEFAULT_CONCURRENCY, DEFAULT_RETRIES, MAX_CSV_BYTES, MAX_HOSPITALS
from exceptions.CsvValidationError import CsvValidationError
from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from models.models import CsvHospital
from processor.BulkProcessor import BulkProcessor

def parse_hospitals_csv(data: bytes) -> List[CsvHospital]:
    """Validate and parse a UTF-8 CSV with name,address and optional phone."""
    errors: List[Dict[str, Any]] = []
    if not data:
        raise CsvValidationError([{"row": 1, "field": "file", "message": "CSV file is empty"}])
    if len(data) > MAX_CSV_BYTES:
        raise CsvValidationError(
            [{"row": 1, "field": "file", "message": "CSV file exceeds the 1 MB limit"}]
        )

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvValidationError(
            [{"row": 1, "field": "file", "message": "CSV must use UTF-8 encoding"}]
        )

    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        try:
            header = next(reader)
        except StopIteration:
            raise CsvValidationError(
                [{"row": 1, "field": "header", "message": "CSV must include a header row"}]
            )

        normalized_header = [value.strip().lower() for value in header]
        if any(not value for value in normalized_header):
            errors.append({"row": 1, "field": "header", "message": "Header names cannot be blank"})
        if len(set(normalized_header)) != len(normalized_header):
            errors.append({"row": 1, "field": "header", "message": "Duplicate header names are not allowed"})

        required = {"name", "address"}
        allowed = {"name", "address", "phone"}
        missing = sorted(required.difference(normalized_header))
        unknown = sorted(set(normalized_header).difference(allowed))
        if missing:
            errors.append({"row": 1, "field": "header", "message": "Missing required column(s): " + ", ".join(missing)})
        if unknown:
            errors.append({"row": 1, "field": "header", "message": "Unsupported column(s): " + ", ".join(unknown)})
        if errors:
            raise CsvValidationError(errors)

        parsed: List[CsvHospital] = []
        nonblank_count = 0
        for line_number, values in enumerate(reader, start=2):
            # Skip blank rows (all values are empty or whitespace)
            if not values or all(not value.strip() for value in values):
                continue
            nonblank_count += 1
            if len(values) != len(normalized_header):
                errors.append({
                    "row": line_number,
                    "field": "row",
                    "message": "Expected %d column(s), received %d" % (len(normalized_header), len(values)),
                })
                continue
            record = dict(zip(normalized_header, [value.strip() for value in values]))
            row_has_error = False
            for field_name in ("name", "address"):
                if not record.get(field_name):
                    errors.append({
                        "row": line_number,
                        "field": field_name,
                        "message": "%s is required" % field_name.capitalize(),
                    })
                    row_has_error = True
            if not row_has_error:
                phone = record.get("phone") or None
                parsed.append(CsvHospital(
                    row=line_number,
                    name=record["name"],
                    address=record["address"],
                    phone=phone,
                ))

        if nonblank_count == 0:
            errors.append({"row": 2, "field": "file", "message": "CSV contains no hospital records"})
        if nonblank_count > MAX_HOSPITALS:
            errors.append({
                "row": None,
                "field": "file",
                "message": "Maximum is %d hospitals per CSV; received %d" % (MAX_HOSPITALS, nonblank_count),
            })
        if errors:
            raise CsvValidationError(errors, total_rows=nonblank_count)
        return parsed
    except csv.Error as exc:
        raise CsvValidationError([
            {"row": None, "field": "csv", "message": "Malformed CSV: %s" % str(exc)}
        ])



def create_app(
    upstream_base_url: str = UPSTREAM_BASE_URL,
    concurrency: int = DEFAULT_CONCURRENCY,
    retries: int = DEFAULT_RETRIES,
) -> FastAPI:
    app = FastAPI(
        title="Hospital Bulk Processing API",
        version="1.0.0",
        description=(
            "CSV-based bulk hospital creation integrated with the Hospital Directory API. "
            "Batch state is held in memory and can be polled by batch ID."
        ),
    )
    processor = BulkProcessor(
        base_url=upstream_base_url,
        concurrency=concurrency,
        retries=retries,
    )
    # Store the processor in the app state so it can be accessed in route handlers
    # Can be replaced with a more persistent storage solution for production use.
    app.state.processor = processor

    async def read_csv_upload(file: UploadFile) -> bytes:
        if file.filename and not file.filename.lower().endswith(".csv"):
            raise HTTPException(status_code=415, detail="Upload a .csv file")
        data = await file.read(MAX_CSV_BYTES + 1)
        if len(data) > MAX_CSV_BYTES:
            raise HTTPException(status_code=413, detail="CSV file exceeds the 1 MB limit")
        return data

    @app.get("/health")
    async def health() -> Dict[str, str]:
        return {"status": "ok"}

    @app.post("/hospitals/bulk/validate")
    async def validate_csv(file: UploadFile = File(...)) -> JSONResponse:
        data = await read_csv_upload(file)
        try:
            hospitals = parse_hospitals_csv(data)
        except CsvValidationError as exc:
            return JSONResponse(status_code=422, content={
                "valid": False,
                "total_hospitals": exc.total_rows,
                "errors": exc.errors,
            })
        return JSONResponse(status_code=200, content={
            "valid": True,
            "total_hospitals": len(hospitals),
            "errors": [],
        })

    @app.post("/hospitals/bulk", status_code=202)
    async def bulk_create(
        background_tasks: BackgroundTasks,
        file: UploadFile = File(...),
    ) -> Dict[str, Any]:
        data = await read_csv_upload(file)
        try:
            hospitals = parse_hospitals_csv(data)
        except CsvValidationError as exc:
            raise HTTPException(status_code=422, detail={
                "message": "CSV validation failed",
                "total_hospitals": exc.total_rows,
                "errors": exc.errors,
            })
        batch = processor.create_batch(hospitals)
        background_tasks.add_task(processor.process_batch, batch.batch_id)
        response = processor.snapshot(batch)
        response["message"] = "Batch accepted for processing"
        return response

    @app.get("/hospitals/bulk/{batch_id}")
    async def get_batch(batch_id: str) -> Dict[str, Any]:
        batch = processor.batches.get(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Batch not found")
        return processor.snapshot(batch)

    @app.get("/hospitals/bulk/{batch_id}/progress")
    async def get_batch_progress(batch_id: str) -> Dict[str, Any]:
        batch = processor.batches.get(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Batch not found")
        return processor.snapshot(batch)

    @app.post("/hospitals/bulk/{batch_id}/resume", status_code=202)
    async def resume_batch(batch_id: str, background_tasks: BackgroundTasks) -> Dict[str, Any]:
        batch = processor.batches.get(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Batch not found")
        if batch.status in ("queued", "processing", "activating"):
            raise HTTPException(status_code=409, detail="Batch is already being processed")
        if batch.status == "completed":
            response = processor.snapshot(batch)
            response["message"] = "Batch is already completed"
            return response
        batch.status = "queued"
        batch.error = None
        background_tasks.add_task(processor.process_batch, batch.batch_id)
        response = processor.snapshot(batch)
        response["message"] = "Batch resume accepted"
        return response

    return app


app = create_app()
