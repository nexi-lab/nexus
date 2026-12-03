"""Track ordinary file changes through the snapshot and file HTTP interfaces."""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus.contracts.exceptions import NexusError, ServiceUnavailableError
from nexus.server.api.v2.routers.async_files import create_async_files_router
from nexus.server.api.v2.routers.snapshots import router as snapshots_router
from nexus.server.dependencies import get_auth_result
from nexus.server.error_handlers import nexus_error_handler


@pytest.fixture
def http(snapshot_service):
    fs = MagicMock(spec=["service", "sys_stat", "read", "write", "sys_unlink"])
    fs.service.return_value = snapshot_service
    fs.sys_stat.return_value = None
    fs.write.return_value = {
        "content_id": "written",
        "size": 3,
        "version": 1,
        "modified_at": "2026-01-01T00:00:00Z",
    }
    fs.sys_unlink.return_value = {"hit": True}
    app = FastAPI()
    app.add_exception_handler(NexusError, nexus_error_handler)
    app.state.nexus_fs = fs
    app.include_router(snapshots_router)
    app.include_router(create_async_files_router(nexus_fs=fs), prefix="/files")
    auth = {
        "authenticated": True,
        "subject_type": "agent",
        "subject_id": "writer",
        "zone_id": "root",
    }
    app.dependency_overrides[get_auth_result] = lambda: auth
    with TestClient(app) as client:
        yield client, fs, auth


def mutate(client, operation, transaction_id):
    params = {"transaction_id": transaction_id}
    if operation == "write":
        return client.post("/files/write", params=params, json={"path": "/a", "content": "new"})
    return client.delete("/files/delete", params={**params, "path": "/a"})


@pytest.mark.parametrize("operation", ["write", "delete"])
def test_snapshot_admission_precedes_file_mutation(http, operation):
    client, fs, _ = http
    base = "/api/v2/snapshots"
    created = client.post(base, json={})
    assert created.status_code == 201
    txn = created.json()["transaction_id"]
    assert created.json()["agent_id"] == "writer"
    assert mutate(client, operation, "unknown").status_code == 404

    service = fs.service.return_value
    fs.service.return_value = None
    assert mutate(client, operation, txn).status_code == 503
    fs.service.return_value = service

    fs.sys_stat.side_effect = PermissionError("stat was refused")
    assert mutate(client, operation, txn).status_code == 403
    fs.sys_stat.side_effect = None

    assert client.post(f"{base}/{txn}/commit").status_code == 200
    assert mutate(client, operation, txn).status_code == 409
    assert client.get(f"{base}/{txn}/entries").json() == []
    fs.write.assert_not_called()
    fs.sys_unlink.assert_not_called()


@pytest.mark.parametrize("operation", ["write", "delete"])
def test_active_transaction_records_file_operation(http, operation):
    client, fs, _ = http
    base = "/api/v2/snapshots"
    txn = client.post(base, json={}).json()["transaction_id"]
    if operation == "delete":
        fs.sys_stat.return_value = {"content_id": "prior", "size": 3, "version": 1}
    assert mutate(client, operation, txn).status_code == 200
    (entry,) = client.get(f"{base}/{txn}/entries").json()
    assert (entry["operation"], entry["path"], entry["original_hash"]) == (
        operation,
        "/a",
        None if operation == "write" else "prior",
    )


def test_snapshot_context_uses_authenticated_zone(http):
    client, fs, auth = http
    auth["authenticated"] = False
    assert client.get("/api/v2/snapshots").status_code == 401
    auth["authenticated"] = True
    auth.pop("zone_id")
    assert client.post("/api/v2/snapshots", json={}).status_code == 403
    fs.service.assert_not_called()


@pytest.mark.parametrize("action", ["commit", "rollback"])
def test_finalization_conflict_and_unavailable_remain_distinct(http, monkeypatch, action):
    from unittest.mock import AsyncMock

    from nexus.bricks.snapshot.errors import TransactionConflictError
    from nexus.contracts.protocols.snapshot import ConflictInfo

    client, fs, _ = http
    url = "/api/v2/snapshots"
    txn = client.post(url, json={}).json()["transaction_id"]
    conflict = ConflictInfo("/a", "snapshot", "replacement", "File changed")
    finish = AsyncMock(side_effect=TransactionConflictError([conflict]))
    service = fs.service.return_value
    monkeypatch.setattr(service, action, finish)
    response = client.post(f"{url}/{txn}/{action}")
    assert response.status_code == 409
    assert response.json()["detail"]["conflicts"] == [
        {
            "path": "/a",
            "expected_hash": "snapshot",
            "current_hash": "replacement",
            "reason": "File changed",
        }
    ]
    finish.side_effect = ServiceUnavailableError("Participant unavailable")
    assert client.post(f"{url}/{txn}/{action}").status_code == 503
    assert client.get(f"{url}/{txn}").json()["status"] == "active"


@pytest.mark.parametrize("operation", ["read", "write", "delete"])
def test_file_service_unavailable_keeps_canonical_http_response(http, operation):
    client, fs, _ = http
    failure = ServiceUnavailableError("Participant unavailable")
    if operation == "read":
        fs.read.side_effect = failure
        response = client.get("/files/read", params={"path": "/a"})
    else:
        txn = client.post("/api/v2/snapshots", json={}).json()["transaction_id"]
        fs.sys_stat.side_effect = failure
        response = mutate(client, operation, txn)
    assert response.status_code == 503
    assert response.json()["error"] == failure.error_type
