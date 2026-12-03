"""Snapshot service failures retain their HTTP contract through the public router."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus.bricks.snapshot.errors import TransactionConflictError
from nexus.contracts.exceptions import NexusError, ServiceUnavailableError
from nexus.contracts.protocols.snapshot import ConflictInfo, TransactionInfo
from nexus.server.api.v2.routers import snapshots
from nexus.server.error_handlers import nexus_error_handler


@pytest.fixture
def snapshot_client():
    moment = datetime.now(UTC)
    txn = TransactionInfo("t1", "root", None, "active", None, moment, moment, 1)
    service = AsyncMock()
    service.get_transaction.return_value = txn
    app = FastAPI()
    app.include_router(snapshots.router)
    app.add_exception_handler(NexusError, nexus_error_handler)
    app.dependency_overrides[snapshots.get_snapshot_context] = lambda: (service, "root", None)
    with TestClient(app) as client:
        yield client, service


@pytest.mark.parametrize(
    ("method", "suffix", "service_call"),
    [
        ("POST", "", "begin"),
        ("GET", "", "list_transactions"),
        ("GET", "/t1", "get_transaction"),
        ("POST", "/t1/commit", "commit"),
        ("POST", "/t1/rollback", "rollback"),
        ("GET", "/t1/entries", "list_entries"),
    ],
)
def test_unavailable_service_preserves_typed_error(snapshot_client, method, suffix, service_call):
    client, service = snapshot_client
    getattr(service, service_call).side_effect = ServiceUnavailableError("history unavailable")
    response = client.request(
        method, f"/api/v2/snapshots{suffix}", json={} if method == "POST" else None
    )
    assert response.status_code == 503
    assert response.json() == {
        "error": "Service Unavailable",
        "detail": "history unavailable",
        "is_expected": False,
    }


@pytest.mark.parametrize("operation", ["commit", "rollback"])
def test_conflict_preserves_changed_paths(snapshot_client, operation):
    client, service = snapshot_client
    conflict = ConflictInfo("/file", "before", "after", "changed")
    getattr(service, operation).side_effect = TransactionConflictError([conflict])
    response = client.post(f"/api/v2/snapshots/t1/{operation}")
    assert response.status_code == 409
    assert response.json()["detail"]["conflicts"] == [
        {"path": "/file", "expected_hash": "before", "current_hash": "after", "reason": "changed"}
    ]


def test_unknown_failure_keeps_redacted_response(snapshot_client):
    client, service = snapshot_client
    service.list_entries.side_effect = RuntimeError("internal database message")
    response = client.get("/api/v2/snapshots/t1/entries")
    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to list entries"}


def test_invisible_transaction_skips_entry_lookup(snapshot_client):
    client, service = snapshot_client
    service.get_transaction.return_value = None
    response = client.get("/api/v2/snapshots/t1/entries")
    assert response.status_code == 404
    service.list_entries.assert_not_awaited()
