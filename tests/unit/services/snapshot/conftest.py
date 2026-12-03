"""Shared fixtures for snapshot service tests (Issue #1752)."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from nexus.bricks.snapshot.registry import TransactionRegistry
from nexus.bricks.snapshot.service import TransactionalSnapshotService
from nexus.contracts.metadata import FileMetadata
from nexus.storage.models.transaction_snapshot import SnapshotEntryModel, TransactionSnapshotModel


@pytest.fixture
def mock_cas_store() -> MagicMock:
    """Mock CASBlobStore with hold_reference and release."""
    store = MagicMock()
    store.hold_reference.return_value = True
    store.release.return_value = False
    return store


@pytest.fixture
def mock_metadata_store() -> MagicMock:
    """Mock metadata store with get/put/delete."""
    store = MagicMock()
    store.get.return_value = None
    return store


@pytest.fixture
def mock_session_factory(tmp_path: Path) -> Iterator[MagicMock]:
    engine = create_engine(f"sqlite:///{tmp_path / 'snapshot.db'}")
    try:
        for table in (TransactionSnapshotModel.__table__, SnapshotEntryModel.__table__):
            table.create(engine)
        yield MagicMock(wraps=sessionmaker(engine))
    finally:
        engine.dispose()


@pytest.fixture
def mock_record_store(mock_session_factory: MagicMock) -> MagicMock:
    """Mock RecordStoreABC wrapping the session factory."""
    rs = MagicMock()
    rs.session_factory = mock_session_factory
    return rs


@pytest.fixture
def registry() -> TransactionRegistry:
    """Fresh TransactionRegistry instance."""
    return TransactionRegistry()


@pytest.fixture
def snapshot_service(
    mock_record_store: MagicMock,
    mock_cas_store: MagicMock,
    mock_metadata_store: MagicMock,
) -> TransactionalSnapshotService:
    """TransactionalSnapshotService with mocked dependencies."""
    return TransactionalSnapshotService(
        record_store=mock_record_store,
        cas_store=mock_cas_store,
        metadata_store=mock_metadata_store,
        metadata_factory=FileMetadata,
    )
