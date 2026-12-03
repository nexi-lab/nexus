"""Unit tests for CasGcService — reachability-based GC (Issue #1772).

Verifies that GC correctly:
- Deletes unreferenced blobs past grace period
- Keeps referenced blobs (content_id in metastore)
- Keeps unreferenced blobs within grace period
- Expands CDC manifests to keep chunk blobs
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import pytest

from nexus import CASLocalBackend
from nexus.backends.engines.cas_gc import CasGcService


class FakeNexusFs:
    """Tier 1 syscall stub for CAS GC tests.

    CasGcService walks the namespace via ``self._nexus_fs.sys_readdir(
    "/", recursive=True, details=True)`` — the detail-dict shape this
    fake returns matches what the real sys_readdir emits.
    """

    def __init__(self, entries: list[dict] | None = None):
        self._entries = entries or []

    def add(self, path: str, content_id: str) -> None:
        self._entries.append({"path": path, "content_id": content_id})

    def sys_readdir(
        self,
        path: str = "/",
        recursive: bool = True,
        details: bool = False,
        **_kwargs: object,
    ) -> list[dict]:
        assert path == "/"
        assert recursive is True
        assert details is True
        return list(self._entries)


@pytest.fixture
def temp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


@pytest.fixture
def engine(temp_dir: Path) -> CASLocalBackend:
    return CASLocalBackend(str(temp_dir / "data"))


class TestGCReachability:
    def test_gc_deletes_unreferenced_past_grace(self, engine: CASLocalBackend) -> None:
        """Unreferenced blob past grace period → deleted."""
        result = engine.write_content(b"orphan data")
        content_id = result.content_id
        assert engine.content_exists(content_id)

        # NexusFS has no reference to this blob
        nexus_fs = FakeNexusFs()

        # Backdate the blob's mtime to exceed grace period
        blob_key = engine._blob_key(content_id)
        blob_path = engine._transport._resolve(blob_key)
        old_time = time.time() - 600  # 10 min ago
        os.utime(str(blob_path), (old_time, old_time))

        gc = CasGcService(engine, nexus_fs, grace_period=300, scan_interval=1)
        gc._collect()

        assert not engine.content_exists(content_id)

    def test_gc_keeps_referenced_blob(self, engine: CASLocalBackend) -> None:
        """Referenced blob (content_id in metastore) → NOT deleted."""
        result = engine.write_content(b"still in use")
        content_id = result.content_id

        nexus_fs = FakeNexusFs()
        nexus_fs.add("/file.txt", content_id)

        gc = CasGcService(engine, nexus_fs, grace_period=0, scan_interval=1)
        gc._collect()

        assert engine.content_exists(content_id)

    def test_gc_keeps_unreferenced_within_grace(self, engine: CASLocalBackend) -> None:
        """Unreferenced but fresh blob (within grace period) → NOT deleted."""
        result = engine.write_content(b"recently written")
        content_id = result.content_id

        nexus_fs = FakeNexusFs()

        gc = CasGcService(engine, nexus_fs, grace_period=300, scan_interval=1)
        gc._collect()

        # Should still exist — within grace period (just written)
        assert engine.content_exists(content_id)

    @pytest.mark.parametrize(
        "failure", ["namespace", "metadata", "manifest", "incomplete_manifest"]
    )
    def test_incomplete_mark_preserves_chunks_until_a_complete_pass(
        self, engine: CASLocalBackend, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        engine._cdc.threshold = 1024
        content = b"live chunk data" * 200
        manifest = engine.write_content(content).content_id
        orphan = engine.write_content(b"older unreferenced file").content_id
        fs = FakeNexusFs()
        fs.add("/live", manifest)
        gc = CasGcService(engine, fs, grace_period=0)

        def unavailable(*args, **kwargs):
            raise OSError("temporarily unavailable")

        original_fetch = engine._transport.fetch

        def fetch(key, *args, **kwargs):
            if key == engine._blob_key(manifest):
                if failure == "manifest":
                    raise OSError("temporarily unavailable")
                return b'{"chunks":[]}', None
            return original_fetch(key, *args, **kwargs)

        with monkeypatch.context() as fault:
            if failure == "namespace":
                fault.setattr(fs, "sys_readdir", unavailable)
            elif failure == "metadata":
                fault.setattr(engine, "_read_meta", unavailable)
            else:
                fault.setattr(engine._transport, "fetch", fetch)
            gc._collect()

        assert engine.read_content(manifest) == content
        assert engine.content_exists(orphan)
        gc._collect()
        assert not engine.content_exists(orphan)
        assert engine.read_content(manifest) == content

    def test_chunk_reuse_preserves_live_manifest_after_reopen(
        self, engine: CASLocalBackend
    ) -> None:
        engine._cdc.threshold = 1
        content = b"contents of the first file" * 128
        first = engine.write_content(content).content_id
        manifest_bytes, _ = engine._transport.fetch(engine._blob_key(first))
        second = engine.write_content(manifest_bytes).content_id

        fs = FakeNexusFs()
        fs.add("/second", second)
        fs.add("/first", first)
        cold = CASLocalBackend(engine.root_path)
        assert cold.read_content(first) == content
        assert cold.read_content(second) == manifest_bytes
        CasGcService(cold, fs, grace_period=0)._collect()
        assert cold.read_content(first) == content
        assert cold.read_content(second) == manifest_bytes
        assert cold.get_content_size(first) == len(content)

    def test_gc_zero_grace_deletes_immediately(self, engine: CASLocalBackend) -> None:
        """grace_period=0 → delete unreferenced immediately."""
        result = engine.write_content(b"ephemeral")
        content_id = result.content_id

        nexus_fs = FakeNexusFs()

        gc = CasGcService(engine, nexus_fs, grace_period=0, scan_interval=1)
        gc._collect()

        assert not engine.content_exists(content_id)

    def test_gc_no_nexus_fs_skips(self, engine: CASLocalBackend) -> None:
        """No NexusFS injected → skip collection, don't delete anything."""
        result = engine.write_content(b"safe data")
        content_id = result.content_id

        gc = CasGcService(engine, nexus_fs=None, grace_period=0, scan_interval=1)
        gc._collect()

        assert engine.content_exists(content_id)


class _FallbackFakeTransport:
    """Transport without ``list_content_hashes`` → exercises ``_list_keys_fallback``.

    ``get_mtime`` may raise (transient backend error, e.g. an S3 HeadObject 5xx
    on an object that still exists) or report a non-positive sentinel.
    """

    def __init__(self, mtimes: dict[str, object]) -> None:
        self._mtimes = mtimes

    def list_keys(self, prefix: str = "", delimiter: str = "") -> tuple[list[str], list[str]]:
        return list(self._mtimes.keys()), []

    def get_mtime(self, key: str) -> float:
        value = self._mtimes[key]
        if isinstance(value, BaseException):
            raise value
        return float(value)


class TestGCFallbackUnknownMtime:
    """#4266: unknown mtime in the legacy fallback must mean *skip*, never *delete*."""

    def test_fallback_skips_blobs_with_unreadable_mtime(self, caplog) -> None:
        # A fresh, unreferenced blob whose mtime read fails transiently must NOT
        # become a deletion candidate (0.0 would fall outside any grace window).
        import logging

        transport = _FallbackFakeTransport(
            {
                "cas/aa/known": time.time(),
                "cas/bb/transient": RuntimeError("HeadObject 503 — object still exists"),
                "cas/cc/zero": 0.0,
            }
        )
        with caplog.at_level(logging.WARNING):
            entries = CasGcService._list_keys_fallback(transport)
        hashes = {content_hash for content_hash, _ in entries}

        assert "known" in hashes  # readable mtime → eligible for grace-period check
        assert "transient" not in hashes  # raised → skipped (preserve)
        assert "zero" not in hashes  # unknown sentinel → skipped (preserve)
        # Skips must be visible — not a silent retention leak.
        assert any("skipped 2" in rec.message for rec in caplog.records)

    def test_fallback_warns_when_transport_has_no_mtime_source(self, caplog) -> None:
        # A transport with list_keys but no get_mtime (e.g. GCSTransport) cannot
        # provide blob ages. GC must skip *visibly* — not silently disable itself.
        import logging

        class _NoMtimeTransport:
            def list_keys(
                self, prefix: str = "", delimiter: str = ""
            ) -> tuple[list[str], list[str]]:
                return ["cas/aa/blob1", "cas/bb/blob2"], []

        with caplog.at_level(logging.WARNING):
            entries = CasGcService._list_keys_fallback(_NoMtimeTransport())

        assert entries == []  # nothing deleted (safe)
        assert any(
            "get_mtime" in rec.message or "age" in rec.message.lower() for rec in caplog.records
        ), "expected a visible warning that age-based GC is unsupported for this transport"
