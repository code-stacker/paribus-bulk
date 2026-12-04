import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import create_app, parse_hospitals_csv
from exceptions.CsvValidationError import CsvValidationError


class UpstreamStub:
    def __init__(self):
        self.calls = []
        self.create_attempts = {}
        self.activation_calls = 0
        self.fail_create_names = set()
        self.fail_activation_times = 0

    async def handler(self, request):
        method = request.method
        path = request.url.path
        self.calls.append((method, path))

        if method == "POST":
            payload = request.content and json.loads(request.content)
            name = payload.get("name") if payload else None
            self.create_attempts[name] = self.create_attempts.get(name, 0) + 1
            if name in self.fail_create_names and self.create_attempts[name] == 1:
                return httpx.Response(500, json={"message": "create failed"})
            hospital_id = "hospital-" + str(self.create_attempts[name])
            return httpx.Response(201, json={"id": hospital_id, "hospital_id": hospital_id})

        if method == "PATCH":
            self.activation_calls += 1
            if self.activation_calls <= self.fail_activation_times:
                return httpx.Response(503, json={"message": "activation failed"})
            return httpx.Response(200, json={"activated": True})

        return httpx.Response(404, json={"message": "unexpected request"})


@pytest.fixture(autouse=True)
def mock_upstream(monkeypatch):
    stub = UpstreamStub()
    transport = httpx.MockTransport(stub.handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)
    return stub


def csv_bytes(text):
    return text.encode("utf-8")


def test_parse_valid_csv_with_optional_phone():
    rows = parse_hospitals_csv(csv_bytes(
        "name,address,phone\nGeneral Hospital,1 Main Street,555-0100\nCity Clinic,2 High Street,\n"
    ))
    assert len(rows) == 2
    assert rows[0].phone == "555-0100"
    assert rows[1].phone is None


def test_parse_csv_without_phone_column():
    rows = parse_hospitals_csv(csv_bytes("name,address\nGeneral Hospital,1 Main Street\n"))
    assert len(rows) == 1
    assert rows[0].phone is None


def test_rejects_missing_columns_and_blank_required_fields():
    with pytest.raises(CsvValidationError) as error:
        parse_hospitals_csv(csv_bytes("name,phone\n,555\n"))
    messages = " ".join(item["message"] for item in error.value.errors)
    assert "Missing required column" in messages

    with pytest.raises(CsvValidationError) as error:
        parse_hospitals_csv(csv_bytes("name,address\n,1 Main Street\n"))
    assert any(item["field"] == "name" for item in error.value.errors)


def test_rejects_more_than_twenty_hospitals():
    body = "name,address\n" + "".join("Hospital %d,%d Main Street\n" % (i, i) for i in range(21))
    with pytest.raises(CsvValidationError) as error:
        parse_hospitals_csv(csv_bytes(body))
    assert any("Maximum is 20" in item["message"] for item in error.value.errors)


def test_validation_endpoint_returns_errors():
    app = create_app()
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk/validate",
        files={"file": ("bad.csv", b"name,phone\nHospital,123\n", "text/csv")},
    )
    assert response.status_code == 422
    assert response.json()["valid"] is False


def test_happy_path_creates_each_hospital_then_activates_batch(mock_upstream):
    app = create_app(concurrency=2, retries=0)
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("hospitals.csv", b"name,address,phone\nGeneral Hospital,1 Main Street,555\nCity Clinic,2 High Street,\n", "text/csv")},
    )
    assert response.status_code == 202
    result = client.get("/hospitals/bulk/" + response.json()["batch_id"]).json()
    assert result["status"] == "completed"
    assert result["total_hospitals"] == 2
    assert result["processed_hospitals"] == 2
    assert result["failed_hospitals"] == 0
    assert result["batch_activated"] is True
    assert all(item["status"] == "created_and_activated" for item in result["hospitals"])
    assert sum(1 for method, _ in mock_upstream.calls if method == "POST") == 2
    assert mock_upstream.calls[-1][0] == "PATCH"


def test_create_failure_does_not_activate_and_resume_retries_only_failed_rows(mock_upstream):
    mock_upstream.fail_create_names.add("Bad Hospital")

    app = create_app(concurrency=1, retries=0)
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("hospitals.csv", b"name,address\nGood Hospital,1 Main Street\nBad Hospital,2 Main Street\n", "text/csv")},
    )
    batch_id = response.json()["batch_id"]
    first = client.get("/hospitals/bulk/" + batch_id).json()
    assert first["status"] == "failed"
    assert first["failed_hospitals"] == 1
    assert first["batch_activated"] is False
    assert mock_upstream.activation_calls == 0

    resumed = client.post("/hospitals/bulk/" + batch_id + "/resume")
    assert resumed.status_code == 202
    final = client.get("/hospitals/bulk/" + batch_id).json()
    assert final["status"] == "completed"
    assert final["batch_activated"] is True
    assert mock_upstream.create_attempts["Good Hospital"] == 1
    assert mock_upstream.create_attempts["Bad Hospital"] == 2
    assert mock_upstream.activation_calls == 1


def test_activation_failure_resume_does_not_duplicate_hospitals(mock_upstream):
    mock_upstream.fail_activation_times = 1

    app = create_app(retries=0)
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("hospitals.csv", b"name,address\nGeneral Hospital,1 Main Street\n", "text/csv")},
    )
    batch_id = response.json()["batch_id"]
    failed = client.get("/hospitals/bulk/" + batch_id).json()
    assert failed["status"] == "activation_failed"
    assert failed["successful_hospitals"] == 1
    client.post("/hospitals/bulk/" + batch_id + "/resume")
    final = client.get("/hospitals/bulk/" + batch_id).json()
    assert final["status"] == "completed"
    assert sum(1 for method, path in mock_upstream.calls if method == "POST") == 1
    assert mock_upstream.activation_calls == 2


def test_upload_rejects_non_csv_extension():
    app = create_app()
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("hospitals.txt", b"name,address\nHospital,Street\n", "text/plain")},
    )
    assert response.status_code == 415


def test_bulk_endpoint_rejects_twenty_one_records_without_calling_upstream(mock_upstream):
    app = create_app(retries=0)
    client = TestClient(app)
    body = "name,address\n" + "Hospital %d,%d Main Street\n" % (0, 0)
    body += "".join("Hospital %d,%d Main Street\n" % (i, i) for i in range(1, 21))
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("too-many.csv", body.encode(), "text/csv")},
    )
    assert response.status_code == 422
    assert "Maximum is 20" in str(response.json())
    called = [method for method, path in mock_upstream.calls]
    assert called == []


def test_malformed_csv_is_reported_by_validator():
    app = create_app()
    client = TestClient(app)
    response = client.post(
        "/hospitals/bulk/validate",
        files={"file": ("broken.csv", b'name,address\n"Hospital,Main Street\n', "text/csv")},
    )
    assert response.status_code == 422
    assert response.json()["valid"] is False
