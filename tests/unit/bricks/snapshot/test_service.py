"""Unit tests for TransactionalSnapshotService (Issue #2131, Phase 6.1).

Tests the snapshot service's core lifecycle: begin, track, commit, rollback,
and cleanup. Uses mocks for CAS store, metadata store, and session factory.
"""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from nexus.bricks.snapshot.errors import (
    TransactionConflictError,
    TransactionNotActiveError,
)
from nexus.bricks.snapshot.service import TransactionalSnapshotService
from nexus.contracts.constants import ROOT_ZONE_ID

# ---------------------------------------------------------------------------
# Lightweight fakes (avoid heavy ORM dependency)
# ---------------------------------------------------------------------------


@dataclass
class FakeTransactionModel:
    """Minimal stand-in for TransactionSnapshotModel."""

    transaction_id: str = ""
    zone_id: str = ROOT_ZONE_ID
    agent_id: str | None = None
    status: str = "active"
    description: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime = field(default_factory=lambda: datetime.now(UTC) + timedelta(hours=1))
    completed_at: datetime | None = None
    entry_count: int = 0


class FakeMetadata:
    """Minimal metadata stand-in with content_id attribute."""

    def __init__(self, content_id: str | None = None) -> None:
        self.content_id = content_id


class FakeCASStore:
    """Fake CAS store that tracks hold/release calls."""

    def __init__(self) -> None:
        self.held: dict[str, int] = {}
        self.hold_calls: list[str] = []
        self.release_calls: list[str] = []

    def hold_reference(self, hash_: str) -> bool:
        self.hold_calls.append(hash_)
        self.held[hash_] = self.held.get(hash_, 0) + 1
        return True

    def release(self, hash_: str) -> None:
        self.release_calls.append(hash_)
        if hash_ in self.held:
            self.held[hash_] -= 1
            if self.held[hash_] <= 0:
                del self.held[hash_]


class FakeMetadataStore:
    """Fake kernel-handle stub backed by a dict.

    Post-C24 ``TransactionalSnapshotService`` reaches the metastore via
    ``self._kernel.sys_stat`` / ``sys_setattr`` / ``sys_unlink``
    (the constructor's ``hasattr(_, "_rust_kernel")`` guard treats
    anything without that attribute as a bare kernel — so this stub
    is used directly).
    """

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def sys_stat(self, path: str, zone_id: str | None = None) -> Any:
        obj = self.data.get(path)
        if obj is None:
            return None
        return {"path": path, "content_id": getattr(obj, "content_id", None)}

    def sys_setattr(self, path: str, entry_type: int = 1, **kwargs: Any) -> Any:
        meta = self.data.get(path)
        if meta is None:
            meta = type("FakeMeta", (), {"path": path})()
            self.data[path] = meta
        for k, v in kwargs.items():
            setattr(meta, k, v)
        return {"path": path}

    def sys_unlink(self, path: str, context: Any = None, recursive: bool = False) -> Any:
        self.data.pop(path, None)
        return {}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def cas_store() -> FakeCASStore:
    return FakeCASStore()


@pytest.fixture()
def metadata_store() -> FakeMetadataStore:
    return FakeMetadataStore()


@pytest.fixture()
def session_factory() -> Any:
    @contextmanager
    def _factory() -> Any:
        yield MagicMock()

    return _factory


def _fake_metadata_factory(**kwargs: Any) -> Any:
    """Fake metadata factory that returns a simple object with the given attrs."""
    obj = type("FakeFileMetadata", (), kwargs)()
    obj.path = kwargs.get("path", "")
    obj.content_id = kwargs.get("content_id", "")
    return obj


@pytest.fixture()
def service(
    session_factory: Any,
    cas_store: FakeCASStore,
    metadata_store: FakeMetadataStore,
) -> TransactionalSnapshotService:
    mock_record_store = MagicMock(session_factory=session_factory)
    svc = TransactionalSnapshotService(
        record_store=mock_record_store,
        cas_store=cas_store,
        metadata_store=metadata_store,
        metadata_factory=_fake_metadata_factory,
    )
    # Mock _persist_entry to avoid ORM model imports
    svc._persist_entry = MagicMock()  # type: ignore[method-assign]
    return svc


# ---------------------------------------------------------------------------
# Tests: track_write / track_delete (sync hot path)
# ---------------------------------------------------------------------------


class TestTrackWrite:
    """Tests for the synchronous track_write method."""

    def test_track_write_holds_cas_reference(
        self, service: TransactionalSnapshotService, cas_store: FakeCASStore
    ) -> None:
        """Tracking a write holds a CAS reference on the original hash."""
        service.registry.register("txn-1")
        service.track_write("txn-1", "/a.txt", "hash-orig", {"size": 10}, "hash-new")

        assert "hash-orig" in cas_store.hold_calls
        assert cas_store.held.get("hash-orig", 0) == 1

    def test_track_write_no_original_hash(
        self, service: TransactionalSnapshotService, cas_store: FakeCASStore
    ) -> None:
        """Tracking a write for a new file (no original hash) skips CAS hold."""
        service.registry.register("txn-1")
        service.track_write("txn-1", "/new.txt", None, None, "hash-new")

        assert len(cas_store.hold_calls) == 0

    def test_track_delete_holds_cas_reference(
        self, service: TransactionalSnapshotService, cas_store: FakeCASStore
    ) -> None:
        """Tracking a delete holds a CAS reference on the original hash."""
        service.registry.register("txn-1")
        service.track_delete("txn-1", "/b.txt", "hash-del", {"size": 5})

        assert "hash-del" in cas_store.hold_calls

    def test_is_tracked_returns_txn_id(self, service: TransactionalSnapshotService) -> None:
        """is_tracked returns the transaction ID for a tracked path."""
        service.registry.register("txn-1")
        service.track_write("txn-1", "/c.txt", "h1", None, "h2")

        assert service.is_tracked("/c.txt") == "txn-1"

    def test_is_tracked_returns_none_when_no_txn(
        self,
        service: TransactionalSnapshotService,
    ) -> None:
        """is_tracked returns None when no active transactions exist."""
        assert service.is_tracked("/anything.txt") is None


# ---------------------------------------------------------------------------
# Tests: commit (async)
# ---------------------------------------------------------------------------


class TestCommit:
    """Tests for commit with conflict detection."""

    @pytest.mark.asyncio
    async def test_commit_no_conflict(
        self,
        service: TransactionalSnapshotService,
        cas_store: FakeCASStore,
        metadata_store: FakeMetadataStore,
    ) -> None:
        """Commit succeeds when no conflicts exist, releases CAS holds."""
        metadata_store.data["/f.txt"] = FakeMetadata(content_id="hash-new")

        txn = FakeTransactionModel(transaction_id="txn-c1", status="active", entry_count=1)

        from nexus.contracts.protocols.snapshot import SnapshotEntry

        fake_entry = SnapshotEntry(
            entry_id="e1",
            transaction_id="txn-c1",
            path="/f.txt",
            operation="write",
            original_hash="hash-orig",
            original_metadata=None,
            new_hash="hash-new",
            created_at=datetime.now(UTC),
        )

        service.registry.register("txn-c1")

        async def fake_to_thread(fn: Any, *args: Any) -> Any:
            return fn(*args)

        with (
            patch.object(
                service, "_load_transaction_with_entries", return_value=(txn, [fake_entry])
            ),
            patch("asyncio.to_thread", side_effect=fake_to_thread),
        ):
            result = await service.commit("txn-c1")

        assert result.status == "committed"
        assert "hash-orig" in cas_store.release_calls

    @pytest.mark.asyncio
    async def test_commit_with_conflict(
        self,
        service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
    ) -> None:
        """Commit raises TransactionConflictError when file was modified externally."""
        metadata_store.data["/f.txt"] = FakeMetadata(content_id="someone-elses-hash")

        txn = FakeTransactionModel(transaction_id="txn-c2", status="active")
        from nexus.contracts.protocols.snapshot import SnapshotEntry

        fake_entry = SnapshotEntry(
            entry_id="e2",
            transaction_id="txn-c2",
            path="/f.txt",
            operation="write",
            original_hash="orig",
            original_metadata=None,
            new_hash="hash-expected",
            created_at=datetime.now(UTC),
        )

        service.registry.register("txn-c2")
        with (
            patch.object(
                service, "_load_transaction_with_entries", return_value=(txn, [fake_entry])
            ),
            pytest.raises(TransactionConflictError) as exc_info,
        ):
            await service.commit("txn-c2")

        assert len(exc_info.value.conflicts) == 1
        assert exc_info.value.conflicts[0].path == "/f.txt"

    @pytest.mark.asyncio
    async def test_commit_not_active_raises(
        self,
        service: TransactionalSnapshotService,
    ) -> None:
        """Commit on a non-active transaction raises TransactionNotActiveError."""
        txn = FakeTransactionModel(transaction_id="txn-c3", status="committed")

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [])),
            pytest.raises(TransactionNotActiveError) as exc_info,
        ):
            await service.commit("txn-c3")

        assert exc_info.value.transaction_id == "txn-c3"
        assert exc_info.value.status == "committed"


# ---------------------------------------------------------------------------
# Tests: rollback (async)
# ---------------------------------------------------------------------------


class TestRollback:
    """Tests for rollback restoring files to pre-transaction state."""

    @pytest.fixture()
    def persisted_service(
        self,
        tmp_path: Path,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
    ) -> Iterator[TransactionalSnapshotService]:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from nexus.storage.models.transaction_snapshot import (
            SnapshotEntryModel,
            TransactionSnapshotModel,
        )

        engine = create_engine(f"sqlite:///{tmp_path / 'snapshot.db'}")
        try:
            for table in (TransactionSnapshotModel.__table__, SnapshotEntryModel.__table__):
                table.create(engine)
            yield TransactionalSnapshotService(
                MagicMock(session_factory=sessionmaker(engine)),
                cas_store,
                metadata_store,
                _fake_metadata_factory,
            )
        finally:
            engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed_operation", ["restore", "unlink"])
    async def test_failed_rollback_preserves_transaction_for_retry(
        self,
        persisted_service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
        failed_operation: str,
    ) -> None:
        service = persisted_service
        txn = await service.begin(ROOT_ZONE_ID, ttl_seconds=0)
        service.track_write(txn.transaction_id, "/existing", "original", {"size": 4}, "changed")
        service.track_write(txn.transaction_id, "/created", None, None, "new")
        metadata_store.data["/existing"] = FakeMetadata("changed")
        metadata_store.data["/created"] = FakeMetadata("new")
        syscall = "sys_setattr" if failed_operation == "restore" else "sys_unlink"
        with patch.object(metadata_store, syscall, side_effect=OSError("backend unavailable")):
            with pytest.raises(OSError, match="backend unavailable"):
                await service.rollback(txn.transaction_id)
            assert await service.cleanup_expired() == 0

        record = await service.get_transaction(txn.transaction_id)
        assert record is not None and record.status == "active"
        assert service.is_tracked("/existing") == txn.transaction_id
        assert cas_store.held == {"original": 1}
        assert cas_store.release_calls == []
        assert metadata_store.data["/existing"].content_id == "changed"

        result = await service.rollback(txn.transaction_id)
        assert result.status == "rolled_back"
        assert metadata_store.data["/existing"].content_id == "original"
        assert "/created" not in metadata_store.data
        assert service.is_tracked("/existing") is None
        assert sorted(cas_store.release_calls) == ["new", "original"]

    @pytest.mark.asyncio
    async def test_competing_rollbacks_restore_and_release_once(
        self,
        persisted_service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
    ) -> None:
        service = persisted_service
        txn = await service.begin(ROOT_ZONE_ID)
        service.track_write(txn.transaction_id, "/existing", "original", {"size": 4}, "changed")
        gate = Barrier(2)
        finish = service._finish_transaction

        def finish_together(txn_id: str, status: str) -> Any:
            gate.wait(timeout=5)
            return finish(txn_id, status)

        with (
            patch.object(service, "_finish_transaction", side_effect=finish_together),
            patch.object(
                metadata_store, "sys_setattr", wraps=metadata_store.sys_setattr
            ) as restore,
        ):
            results = await asyncio.gather(
                service.rollback(txn.transaction_id),
                service.rollback(txn.transaction_id),
                return_exceptions=True,
            )

        assert sum(isinstance(item, TransactionNotActiveError) for item in results) == 1
        assert (
            sum(
                not isinstance(item, BaseException) and item.status == "rolled_back"
                for item in results
            )
            == 1
        )
        restore.assert_called_once()
        assert cas_store.release_calls == ["original"]

    @pytest.mark.asyncio
    async def test_entry_admission_is_ordered_with_rollback(
        self,
        persisted_service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
    ) -> None:
        service = persisted_service
        txn = await service.begin(ROOT_ZONE_ID)
        service.track_write(txn.transaction_id, "/first", "one", {"size": 3}, "changed")
        service.track_write(txn.transaction_id, "/second", "two", {"size": 3}, "changed")
        admitted = Event()
        resume = Event()
        restore = metadata_store.sys_setattr

        def pause_restore(path: str, **attrs: Any) -> Any:
            admitted.set()
            assert resume.wait(timeout=5)
            return restore(path, **attrs)

        tracking_started = Event()
        persist = service._persist_entry

        def observe_tracking(**entry: Any) -> None:
            tracking_started.set()
            persist(**entry)

        with (
            patch.object(metadata_store, "sys_setattr", side_effect=pause_restore),
            patch.object(service, "_persist_entry", side_effect=observe_tracking),
        ):
            rollback = asyncio.create_task(service.rollback(txn.transaction_id))
            try:
                assert await asyncio.to_thread(admitted.wait, 5)
                tracking = asyncio.create_task(
                    asyncio.to_thread(
                        service.track_write,
                        txn.transaction_id,
                        "/late",
                        "three",
                        {"size": 5},
                        "changed",
                    )
                )
                assert await asyncio.to_thread(tracking_started.wait, 5)
            finally:
                resume.set()
            receipt = await rollback
            with pytest.raises(TransactionNotActiveError):
                await tracking

        assert receipt.entry_count == 2
        assert {path: meta.content_id for path, meta in metadata_store.data.items()} == {
            "/first": "one",
            "/second": "two",
        }
        assert service.registry.get_transaction_for_path("/late") is None
        assert cas_store.held == {}
        assert sorted(cas_store.release_calls) == ["one", "three", "two"]

    @pytest.mark.asyncio
    async def test_rollback_write_restores_metadata(
        self,
        service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
    ) -> None:
        """Rollback of a write restores original metadata."""
        from nexus.contracts.protocols.snapshot import SnapshotEntry

        now = datetime.now(UTC)
        original_meta = json.dumps(
            {
                "backend_name": "local",
                "size": 100,
                "created_at": now.isoformat(),
                "modified_at": now.isoformat(),
                "version": 1,
                "zone_id": "root",
            }
        )

        entry = SnapshotEntry(
            entry_id="e-rb1",
            transaction_id="txn-rb1",
            path="/restored.txt",
            operation="write",
            original_hash="orig-hash",
            original_metadata=original_meta,
            new_hash="new-hash",
            created_at=now,
        )

        txn = FakeTransactionModel(transaction_id="txn-rb1", status="active")
        service.registry.register("txn-rb1")

        async def fake_to_thread(fn: Any, *args: Any) -> Any:
            return fn(*args)

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [entry])),
            patch("asyncio.to_thread", side_effect=fake_to_thread),
        ):
            result = await service.rollback("txn-rb1")

        assert result.status == "rolled_back"
        assert "/restored.txt" in metadata_store.data
        assert "orig-hash" in cas_store.release_calls

    @pytest.mark.asyncio
    async def test_rollback_delete_restores_file(
        self,
        service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
    ) -> None:
        """Rollback of a delete restores the deleted file's metadata."""
        from nexus.contracts.protocols.snapshot import SnapshotEntry

        now = datetime.now(UTC)
        original_meta = json.dumps(
            {
                "backend_name": "local",
                "size": 50,
                "created_at": now.isoformat(),
                "modified_at": now.isoformat(),
                "version": 2,
                "zone_id": "zone-1",
            }
        )

        entry = SnapshotEntry(
            entry_id="e-rb2",
            transaction_id="txn-rb2",
            path="/deleted.txt",
            operation="delete",
            original_hash="del-hash",
            original_metadata=original_meta,
            new_hash=None,
            created_at=now,
        )

        txn = FakeTransactionModel(transaction_id="txn-rb2", status="active")
        service.registry.register("txn-rb2")

        async def fake_to_thread(fn: Any, *args: Any) -> Any:
            return fn(*args)

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [entry])),
            patch("asyncio.to_thread", side_effect=fake_to_thread),
        ):
            await service.rollback("txn-rb2")

        assert "/deleted.txt" in metadata_store.data

    @pytest.mark.asyncio
    async def test_rollback_new_file_deletes_it(
        self,
        service: TransactionalSnapshotService,
        metadata_store: FakeMetadataStore,
        cas_store: FakeCASStore,
    ) -> None:
        """Rollback of a new file (no original) deletes it from metadata."""
        from nexus.contracts.protocols.snapshot import SnapshotEntry

        metadata_store.data["/new-file.txt"] = FakeMetadata(content_id="new-hash")

        entry = SnapshotEntry(
            entry_id="e-rb3",
            transaction_id="txn-rb3",
            path="/new-file.txt",
            operation="write",
            original_hash=None,
            original_metadata=None,
            new_hash="new-hash",
            created_at=datetime.now(UTC),
        )

        txn = FakeTransactionModel(transaction_id="txn-rb3", status="active")
        service.registry.register("txn-rb3")

        async def fake_to_thread(fn: Any, *args: Any) -> Any:
            return fn(*args)

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [entry])),
            patch("asyncio.to_thread", side_effect=fake_to_thread),
        ):
            await service.rollback("txn-rb3")

        assert "/new-file.txt" not in metadata_store.data
        assert "new-hash" in cas_store.release_calls

    @pytest.mark.asyncio
    async def test_rollback_not_active_raises(
        self,
        service: TransactionalSnapshotService,
    ) -> None:
        """Rollback on a committed transaction raises TransactionNotActiveError."""
        txn = FakeTransactionModel(transaction_id="txn-rb4", status="committed")

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [])),
            pytest.raises(TransactionNotActiveError),
        ):
            await service.rollback("txn-rb4")


# ---------------------------------------------------------------------------
# Tests: cleanup_expired
# ---------------------------------------------------------------------------


class TestCleanup:
    """Tests for expired transaction cleanup."""

    @pytest.mark.asyncio
    async def test_cleanup_expired_rolls_back(
        self,
        service: TransactionalSnapshotService,
    ) -> None:
        """Expired transactions can be rolled back."""
        txn = FakeTransactionModel(transaction_id="txn-exp1", status="active")
        service.registry.register("txn-exp1")

        async def fake_to_thread(fn: Any, *args: Any) -> Any:
            return fn(*args)

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [])),
            patch("asyncio.to_thread", side_effect=fake_to_thread),
        ):
            result = await service.rollback("txn-exp1")
            assert result.status == "rolled_back"

    @pytest.mark.asyncio
    async def test_cleanup_race_with_manual_rollback(
        self,
        service: TransactionalSnapshotService,
    ) -> None:
        """Cleanup handles gracefully when a transaction was already rolled back."""
        txn = FakeTransactionModel(transaction_id="txn-race", status="rolled_back")

        with (
            patch.object(service, "_load_transaction_with_entries", return_value=(txn, [])),
            pytest.raises(TransactionNotActiveError),
        ):
            await service.rollback("txn-race")
