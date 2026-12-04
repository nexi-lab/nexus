"""An overwritten file must never supply replacement bytes as a historical version."""

import uuid

import httpx


def test_historical_read_after_overwrite(test_app: httpx.Client, nexus_server: dict) -> None:
    path = f"/ledger-{uuid.uuid4().hex}"
    headers = {"Authorization": f"Bearer {nexus_server['api_key']}", "X-Nexus-Zone-Id": "root"}
    files = "/api/v2/files"
    snapshots = "/api/v2/snapshots"
    first = test_app.post(
        f"{files}/write", headers=headers, json={"path": path, "content": "first!"}
    )
    first.raise_for_status()
    transaction = test_app.post(snapshots, headers=headers, json={})
    transaction.raise_for_status()
    txn = transaction.json()["transaction_id"]
    second = test_app.post(
        f"{files}/write",
        headers=headers,
        params={"transaction_id": txn},
        json={"path": path, "content": "second"},
    )
    second.raise_for_status()
    entries = test_app.get(f"{snapshots}/{txn}/entries", headers=headers)
    entries.raise_for_status()
    (entry,) = entries.json()
    assert entry["path"] == path
    assert entry["original_hash"] == first.json()["content_id"]
    assert entry["new_hash"] == second.json()["content_id"]
    live = test_app.get(f"{files}/read", headers=headers, params={"path": path})
    live.raise_for_status()
    assert live.json()["content"] == "second"

    historical = test_app.get(
        f"{files}/read",
        headers=headers,
        params={"path": path, "transaction_id": txn, "version": entry["original_hash"]},
    )
    assert historical.status_code in {200, 410}, historical.text
    if historical.status_code == 200:
        assert historical.json()["content"] == "first!"
        assert historical.headers["etag"] == f'"{entry["original_hash"]}"'
