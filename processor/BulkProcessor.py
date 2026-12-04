import asyncio
import time
from typing import Any, Dict, List, Optional
import uuid

import httpx

from app import DEFAULT_RETRIES
from config.app import UPSTREAM_BASE_URL
from config.constants import ACTIVATE_BATCH_ENDPOINT, CREATE_HOSPITAL_ENDPOINT, DEFAULT_CONCURRENCY, REQUEST_TIMEOUT_SECONDS
from models.models import Batch, CsvHospital, HospitalResult

class BulkProcessor:
    def __init__(
        self,
        base_url: str = UPSTREAM_BASE_URL,
        concurrency: int = DEFAULT_CONCURRENCY,
        retries: int = DEFAULT_RETRIES,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ):
        self.base_url = base_url.rstrip("/")
        self.concurrency = max(1, concurrency)
        self.retries = max(0, retries)
        self.timeout = timeout
        self.batches: Dict[str, Batch] = {}

    def create_batch(self, hospitals: List[CsvHospital]) -> Batch:
        batch_id = str(uuid.uuid4())
        batch = Batch(
            batch_id=batch_id,
            items=[HospitalResult(
                row=item.row,
                name=item.name,
                address=item.address,
                phone=item.phone,
            ) for item in hospitals],
        )
        self.batches[batch_id] = batch
        return batch

    async def _request_with_retry(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        **kwargs: Any
    ) -> httpx.Response:
        last_error: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            try:
                response = await client.request(method, path, **kwargs)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < self.retries:
                        await asyncio.sleep(0.2 * (2 ** attempt))
                        continue
                response.raise_for_status()
                return response
            except (httpx.TimeoutException, httpx.HTTPStatusError) as exc:
                last_error = exc
                retryable = not isinstance(exc, httpx.HTTPStatusError)
                if isinstance(exc, httpx.HTTPStatusError):
                    retryable = exc.response.status_code == 429 or exc.response.status_code >= 500
                if not retryable or attempt >= self.retries:
                    raise
                await asyncio.sleep(0.2 * (2 ** attempt))
        if last_error:
            raise last_error
        raise RuntimeError("Upstream request failed without an exception")

    @staticmethod
    def _response_hospital_id(response: httpx.Response) -> Optional[Any]:
        try:
            payload = response.json()
        except ValueError:
            return None
        if isinstance(payload, dict):
            return payload.get("id", payload.get("hospital_id"))
        return None

    @staticmethod
    def _error_message(exc: Exception) -> str:
        if isinstance(exc, httpx.HTTPStatusError):
            response = exc.response
            detail = response.text.strip().replace("\n", " ")[:300]
            return "Upstream returned HTTP %d%s" % (
                response.status_code,
                (": " + detail) if detail else "",
            )
        message = str(exc).strip()
        return message[:300] if message else exc.__class__.__name__

    async def process_batch(self, batch_id: str) -> None:
        batch = self.batches.get(batch_id)
        if batch is None:
            return
        batch.status = "processing"
        batch.error = None
        batch.finished_monotonic = None
        if batch.started_monotonic is None:
            batch.started_monotonic = time.monotonic()

        pending = [item for item in batch.items if item.status in ("queued", "failed")]
        if pending:
            semaphore = asyncio.Semaphore(self.concurrency)
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
            ) as client:
                async def create_one(item: HospitalResult) -> None:
                    async with semaphore:
                        item.status = "processing"
                        item.error = None
                        item.attempts += 1
                        payload: Dict[str, Any] = {
                            "name": item.name,
                            "address": item.address,
                            "creation_batch_id": batch.batch_id,
                        }
                        if item.phone:
                            payload["phone"] = item.phone
                        try:
                            response = await self._request_with_retry(
                                client, "POST", CREATE_HOSPITAL_ENDPOINT, json=payload
                            )
                            item.hospital_id = self._response_hospital_id(response)
                            item.status = "created"
                        except Exception as exc:  # a row failure must not cancel sibling requests
                            item.status = "failed"
                            item.error = self._error_message(exc)

                await asyncio.gather(*(create_one(item) for item in pending))

        failed = [item for item in batch.items if item.status == "failed"]
        if failed:
            batch.status = "failed"
            batch.error = "%d hospital record(s) failed to create; resume to retry them" % len(failed)
            batch.finished_monotonic = time.monotonic()
            return

        # The activation call is a separate phase and is never made after a create failure.
        batch.status = "activating"
        batch.activation_attempts += 1
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
            ) as client:
                await self._request_with_retry(
                    client,
                    "PATCH",
                    ACTIVATE_BATCH_ENDPOINT.format(batch_id=batch.batch_id),
                )
            batch.batch_activated = True
            batch.status = "completed"
            batch.error = None
            batch.finished_monotonic = time.monotonic()
        except Exception as exc:
            batch.status = "activation_failed"
            batch.error = "All hospitals were created, but batch activation failed: %s" % self._error_message(exc)
            batch.finished_monotonic = time.monotonic()

    def snapshot(self, batch: Batch) -> Dict[str, Any]:
        total = len(batch.items)
        processed = sum(1 for item in batch.items if item.status in ("created", "failed"))
        failed = sum(1 for item in batch.items if item.status == "failed")
        successful = sum(1 for item in batch.items if item.status == "created")
        pending = sum(1 for item in batch.items if item.status == "queued")
        in_progress = sum(1 for item in batch.items if item.status == "processing")
        elapsed_end = batch.finished_monotonic or time.monotonic()
        elapsed_start = batch.started_monotonic or batch.created_monotonic
        hospitals = []
        for item in batch.items:
            if item.status == "created":
                display_status = "created_and_activated" if batch.batch_activated else "created_pending_activation"
            elif item.status == "failed":
                display_status = "failed"
            elif item.status == "processing":
                display_status = "processing"
            else:
                display_status = "pending"
            result: Dict[str, Any] = {
                "row": item.row,
                "hospital_id": item.hospital_id,
                "name": item.name,
                "status": display_status,
                "attempts": item.attempts,
            }
            if item.error:
                result["error"] = item.error
            hospitals.append(result)

        return {
            "batch_id": batch.batch_id,
            "status": batch.status,
            "total_hospitals": total,
            "processed_hospitals": processed,
            "successful_hospitals": successful,
            "failed_hospitals": failed,
            "pending_hospitals": pending,
            "processing_hospitals": in_progress,
            "progress_percent": int((processed / total) * 100) if total else 100,
            "processing_time_seconds": round(max(0.0, elapsed_end - elapsed_start), 3),
            "batch_activated": batch.batch_activated,
            "activation_attempts": batch.activation_attempts,
            "error": batch.error,
            "hospitals": hospitals,
        }

