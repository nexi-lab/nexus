"""Issue #4137 real E2E coverage for agent/snapshot/version APIs."""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

E2E_TIMEOUT_SECONDS = 30.0


def _b64(text: str) -> dict[str, str]:
    return {"__type__": "bytes", "data": base64.b64encode(text.encode()).decode()}


def _time_ms(perf: dict[str, float], name: str, fn: Callable[[], Any]) -> Any:
    start = time.perf_counter()
    try:
        return fn()
    finally:
        perf[name] = round((time.perf_counter() - start) * 1000, 2)


def _rpc(
    client: httpx.Client,
    method: str,
    params: dict[str, Any] | None,
    perf: dict[str, float],
) -> tuple[int, dict[str, Any]]:
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}

    def _call() -> httpx.Response:
        return client.post(
            f"/api/nfs/{method}",
            json=body,
            timeout=E2E_TIMEOUT_SECONDS,
        )

    resp = _time_ms(perf, f"rpc:{method}", _call)
    return resp.status_code, resp.json()


def _rpc_result(
    client: httpx.Client,
    method: str,
    params: dict[str, Any] | None,
    perf: dict[str, float],
) -> Any:
    status, payload = _rpc(client, method, params, perf)
    assert status == 200, f"{method} returned HTTP {status}: {payload}"
    assert payload.get("error") in (None, {}), f"{method} returned RPC error: {payload}"
    return payload.get("result")


def _rpc_error(
    client: httpx.Client,
    method: str,
    params: dict[str, Any] | None,
    perf: dict[str, float],
) -> dict[str, Any]:
    status, payload = _rpc(client, method, params, perf)
    assert status == 200, f"{method} returned HTTP {status}: {payload}"
    assert payload.get("error"), f"{method} unexpectedly succeeded: {payload}"
    return payload["error"]


def _http(
    client: httpx.Client,
    perf: dict[str, float],
    method: str,
    path: str,
    **kwargs: Any,
) -> httpx.Response:
    kwargs.setdefault("timeout", E2E_TIMEOUT_SECONDS)
    return _time_ms(
        perf,
        f"http:{method.upper()} {path}",
        lambda: client.request(method, path, **kwargs),
    )


def _write_file(client: httpx.Client, path: str, text: str, perf: dict[str, float]) -> Any:
    return _rpc_result(client, "write", {"path": path, "content": _b64(text)}, perf)


@pytest.fixture
def admin_client(test_app: httpx.Client, nexus_server: dict[str, Any]) -> httpx.Client:
    test_app.headers.update(
        {
            "Authorization": f"Bearer {nexus_server['api_key']}",
            "X-Nexus-Subject": "user:admin",
            "X-Nexus-Zone-Id": "root",
        }
    )
    return test_app


def test_version_rollback_restores_selected_bytes(admin_client: httpx.Client) -> None:
    perf: dict[str, float] = {}
    path = f"/zone/root/user/admin/workspace/rollback-{uuid.uuid4().hex}.txt"
    first = "before"
    second = "replacement bytes"
    _write_file(admin_client, path, first, perf)
    _write_file(admin_client, path, second, perf)
    files = "/api/v2/files/read"
    live = admin_client.get(files, params={"path": path})
    live.raise_for_status()
    assert live.json()["content"] == second
    _rpc_result(admin_client, "rollback", {"path": path, "version": 1}, perf)
    restored = admin_client.get(files, params={"path": path})
    restored.raise_for_status()
    assert restored.json()["content"] == first


@pytest.mark.parametrize("mode", ["metadata", "content"])
def test_version_diff_after_same_size_overwrite(admin_client: httpx.Client, mode: str) -> None:
    path = f"/zone/root/user/admin/workspace/diff-{uuid.uuid4().hex}.txt"
    perf: dict[str, float] = {}
    _write_file(admin_client, path, "first\n", perf)
    _write_file(admin_client, path, "other\n", perf)

    diff = _rpc_result(
        admin_client, "diff_versions", {"path": path, "v1": 1, "v2": 2, "mode": mode}, perf
    )
    if mode == "metadata":
        assert diff["size_delta"] == 0
        assert diff["content_changed"] is True
    else:
        assert "-first" in diff.splitlines()
        assert "+other" in diff.splitlines()


def test_issue_4137_lifecycle_surface_real_e2e(admin_client: httpx.Client) -> None:
    """Drive #4137 runtime APIs through the live daemon HTTP surface."""
    client = admin_client
    perf: dict[str, float] = {}
    suffix = uuid.uuid4().hex[:8]

    # Version APIs.
    version_path = f"/zone/root/user/admin/workspace/issue-4137-{suffix}/versions.txt"
    _write_file(client, version_path, "line one\n", perf)
    _write_file(client, version_path, "line two\n", perf)
    versions = _rpc_result(client, "list_versions", {"path": version_path}, perf)
    assert isinstance(versions, list)
    assert len(versions) >= 2
    assert _rpc_result(client, "get_version", {"path": version_path, "version": 1}, perf) == _b64(
        "line one\n"
    )
    diff = _rpc_result(
        client,
        "diff_versions",
        {"path": version_path, "v1": 1, "v2": 2, "mode": "metadata"},
        perf,
    )
    assert isinstance(diff, dict)
    _rpc_result(client, "rollback", {"path": version_path, "version": 1}, perf)

    # Agent lifecycle APIs, including stale-generation failure.
    agent_id = f"admin,issue-4137-{suffix}"
    agent = _rpc_result(
        client,
        "register_agent",
        {
            "agent_id": agent_id,
            "name": "Issue 4137 Agent",
            "description": "Live E2E agent",
            "metadata": {"issue": "4137"},
        },
        perf,
    )
    assert agent["agent_id"] == agent_id
    updated_agent = _rpc_result(
        client,
        "update_agent",
        {
            "agent_id": agent_id,
            "name": "Issue 4137 Agent Updated",
            "metadata": {"updated": True},
        },
        perf,
    )
    assert updated_agent["name"] == "Issue 4137 Agent Updated"
    assert any(a["agent_id"] == agent_id for a in _rpc_result(client, "list_agents", {}, perf))
    assert _rpc_result(client, "get_agent", {"agent_id": agent_id}, perf)["agent_id"] == agent_id
    assert _rpc_result(client, "agent_heartbeat", {"agent_id": agent_id}, perf) == {"ok": True}
    by_zone = _rpc_result(client, "agent_list_by_zone", {"zone_id": "root"}, perf)
    assert any(a["agent_id"] == agent_id for a in by_zone)
    transitioned = _rpc_result(
        client,
        "agent_transition",
        {
            "agent_id": agent_id,
            "target_state": "CONNECTED",
            "expected_generation": agent["generation"],
        },
        perf,
    )
    assert transitioned["agent_id"] == agent_id
    assert transitioned["state"] == "ready"
    stale_error = _rpc_error(
        client,
        "agent_transition",
        {
            "agent_id": agent_id,
            "target_state": "CONNECTED",
            "expected_generation": agent["generation"],
        },
        perf,
    )
    assert "stale generation" in stale_error["message"].lower()

    # Transactional snapshot RPC APIs.
    txn = _rpc_result(
        client,
        "snapshot_create",
        {"description": "issue 4137 rpc txn", "ttl_seconds": 60},
        perf,
    )
    txn_id = txn["transaction_id"]
    assert txn_id
    assert (
        _rpc_result(client, "snapshot_get", {"transaction_id": txn_id}, perf)["transaction_id"]
        == txn_id
    )
    assert (
        _rpc_result(client, "snapshot_list_entries", {"transaction_id": txn_id}, perf)["count"] == 0
    )
    assert _rpc_result(client, "snapshot_list", {}, perf)["count"] >= 1
    assert _rpc_result(client, "snapshot_commit", {"transaction_id": txn_id}, perf)["status"] in {
        "committed",
        "COMMITTED",
    }
    rollback_txn = _rpc_result(
        client,
        "snapshot_create",
        {"description": "issue 4137 rpc rollback txn", "ttl_seconds": 60},
        perf,
    )
    assert _rpc_result(
        client, "snapshot_restore", {"txn_id": rollback_txn["transaction_id"]}, perf
    )["status"] in {"rolled_back", "ROLLED_BACK"}

    # Transactional snapshot REST APIs.
    rest_txn_resp = _http(
        client,
        perf,
        "POST",
        "/api/v2/snapshots",
        json={"description": "issue 4137 rest txn", "ttl_seconds": 60},
    )
    assert rest_txn_resp.status_code == 201, rest_txn_resp.text
    rest_txn_id = rest_txn_resp.json()["transaction_id"]
    list_resp = _http(client, perf, "GET", "/api/v2/snapshots")
    assert list_resp.status_code == 200, list_resp.text
    get_resp = _http(client, perf, "GET", f"/api/v2/snapshots/{rest_txn_id}")
    assert get_resp.status_code == 200, get_resp.text
    entries_resp = _http(client, perf, "GET", f"/api/v2/snapshots/{rest_txn_id}/entries")
    assert entries_resp.status_code == 200, entries_resp.text
    commit_resp = _http(client, perf, "POST", f"/api/v2/snapshots/{rest_txn_id}/commit")
    assert commit_resp.status_code == 200, commit_resp.text
    rest_rollback_resp = _http(
        client,
        perf,
        "POST",
        "/api/v2/snapshots",
        json={"description": "issue 4137 rest rollback txn", "ttl_seconds": 60},
    )
    rest_rollback_id = rest_rollback_resp.json()["transaction_id"]
    rollback_resp = _http(client, perf, "POST", f"/api/v2/snapshots/{rest_rollback_id}/rollback")
    assert rollback_resp.status_code == 200, rollback_resp.text

    assert _rpc_result(client, "delete_agent", {"agent_id": agent_id}, perf) is True

    print("ISSUE_4137_E2E_PERF " + json.dumps(perf, sort_keys=True))
