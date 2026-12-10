"""Public version history stays recoverable across an unavailable SQL projection."""

import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest


@pytest.fixture(autouse=True)
def configure_projection_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    # The server inherits these before startup. Its test-owned SQLite database
    # lets us pause exactly one file's history while the ordinary mount serves I/O.
    monkeypatch.delenv("NEXUS_E2E_DATABASE_URL", raising=False)
    monkeypatch.setenv("NEXUS_AUDIT_STRICT_MODE", "false")


@contextmanager
def pause_version_projection(database: Path, path: str) -> Iterator[None]:
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
        (row_id,) = db.execute(
            "SELECT path_id FROM file_paths WHERE virtual_path = ?", (path,)
        ).fetchone()
        resource = uuid.UUID(row_id)
        db.execute(f"""
            CREATE TRIGGER pause_file_history BEFORE INSERT ON version_history
            WHEN NEW.resource_id = '{resource}'
            BEGIN SELECT RAISE(ABORT, 'test projection unavailable'); END
        """)
        db.commit()
        try:
            yield
        finally:
            db.execute("DROP TRIGGER pause_file_history")
            db.commit()


def test_reconcile_after_two_acknowledged_writes(
    test_app: httpx.Client, nexus_server: dict[str, Any], tmp_path: Path
) -> None:
    test_app.headers.update(
        {"Authorization": f"Bearer {nexus_server['api_key']}", "X-Nexus-Zone-Id": "root"}
    )
    directory = f"/zone/root/user/admin/workspace/history-gap-{uuid.uuid4().hex}"
    path = f"{directory}/file"

    def write_and_read(target: str, body: str) -> None:
        result = test_app.post("/api/v2/files/write", json={"path": target, "content": body})
        result.raise_for_status()
        live = test_app.get("/api/v2/files/read", params={"path": target})
        live.raise_for_status()
        assert live.json()["content"] == body

    def versions(target: str) -> list[tuple[int, int]]:
        response = test_app.post(
            "/api/nfs/list_versions",
            json={"jsonrpc": "2.0", "method": "list_versions", "params": {"path": target}, "id": 1},
        )
        response.raise_for_status()
        return sorted((v["version"], v["size"]) for v in response.json()["result"])

    write_and_read(path, "first")
    assert versions(path) == [(1, 5)]
    database = Path(nexus_server["db_path"])
    assert database.parent == tmp_path
    with pause_version_projection(database, path):
        write_and_read(path, "second")
        write_and_read(path, "third")
        # Observe a subsequent successful projection before releasing the fault.
        marker = f"/zone/root/user/admin/workspace/projection-marker-{uuid.uuid4().hex}"
        write_and_read(marker, "barrier")
        assert versions(marker) == [(1, 7)]

    # Give the repair worker every opportunity to catch up, including a retry
    # if another request briefly holds the fixture database.
    deadline = time.monotonic() + 20
    while True:
        recovery = test_app.post(
            "/api/v2/admin/reconcile-projections", json={"prefix": directory, "dry_run": False}
        )
        recovery.raise_for_status()
        report = recovery.json()
        if report["scanned"] == report["in_sync"] == 1 and report["errors"] == 0:
            break
        assert time.monotonic() < deadline, report
        time.sleep(0.1)

    assert versions(path) == [(1, 5), (2, 6), (3, 5)]
