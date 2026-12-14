"""`delete_attachment_blobs` — pure unit tests.

`delete_attachment_blobs(refs)` (`backend/services/_conversations_
persistence.py`) takes NO session and does no DB I/O — every
`(storage_backend, object_key)` ref it's handed was already collected by
`collect_attachment_blob_refs` before the row delete. That makes it a
plain function over a list, testable with no fixtures at all.

**Why this file exists.** The read path (`backend.services.conversations`'s
`get_conversation_detail`) already had a non-vacuous dual-read test —
`test_attachment_dual_read.py::test_dual_read_resolves_the_store_from_a_
genuinely_non_postgres_row` — that fails if the backend dispatch is
hardcoded. The delete path's twin dispatch
(`get_blob_store_for_backend(StorageBackend(storage_backend))` at
`_conversations_persistence.py`) had NO such test until this file: every
existing delete-wiring assertion (`test_attachment_blob_delete_wiring.py`)
only ever exercises `postgres` refs, so hardcoding
`StorageBackend.POSTGRES` at that dispatch left the whole suite green
(159 tests still passed with the mutation
applied).
"""

from __future__ import annotations

import logging

import backend.services._conversations_persistence as persistence_module
from backend.db.constants import StorageBackend
from backend.services._conversations_persistence import delete_attachment_blobs


class _SpyStore:
    def __init__(self, *, raise_on_delete: bool = False):
        self.deleted: list[str] = []
        self.raise_on_delete = raise_on_delete

    def delete(self, key, *, row=None):
        if self.raise_on_delete:
            raise RuntimeError("simulated backend failure")
        self.deleted.append(key)

    def put(self, key, data, *, row=None):
        raise AssertionError("put() should never be called from delete_attachment_blobs")

    def get(self, key, *, row=None):
        raise AssertionError("get() should never be called from delete_attachment_blobs")

    def exists(self, key, *, row=None):
        raise AssertionError("exists() should never be called from delete_attachment_blobs")


def test_dispatches_to_the_refs_own_backend_not_a_hardcoded_one(monkeypatch):
    """A ref whose backend is a FAKE non-postgres value ('s3') — proving
    the dispatch reads the ref's own backend rather than assuming
    `StorageBackend.POSTGRES`, which is all real traffic ever produces.
    """
    requested_backends: list[StorageBackend] = []
    spy = _SpyStore()

    def _fake_get_store(backend: StorageBackend):
        requested_backends.append(backend)
        return spy

    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", _fake_get_store)

    delete_attachment_blobs([("s3", "u/aa/attachment-key")])

    assert requested_backends == [StorageBackend.S3], (
        f"expected the dispatch to resolve StorageBackend.S3 (the REF's own value), got "
        f"{requested_backends} — a hardcoded POSTGRES dispatch cannot reach this ref at all"
    )
    assert spy.deleted == ["u/aa/attachment-key"]


def test_dispatches_each_ref_to_its_own_backend_independently(monkeypatch):
    """Two refs, two different (fake) backends — each must resolve its
    OWN value, not the first/last one seen."""
    requested_backends: list[StorageBackend] = []
    spy = _SpyStore()

    def _fake_get_store(backend: StorageBackend):
        requested_backends.append(backend)
        return spy

    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", _fake_get_store)

    delete_attachment_blobs([("s3", "u/aa/key-1"), ("filesystem", "u/bb/key-2")])

    assert requested_backends == [StorageBackend.S3, StorageBackend.FILESYSTEM]
    assert spy.deleted == ["u/aa/key-1", "u/bb/key-2"]


def test_empty_refs_is_a_noop(monkeypatch):
    def _fail(backend):
        raise AssertionError("get_blob_store_for_backend must not be called for an empty list")

    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", _fail)

    delete_attachment_blobs([])  # must not raise


def test_a_null_object_key_is_passed_through_as_empty_string(monkeypatch):
    spy = _SpyStore()
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    delete_attachment_blobs([("postgres", None)])

    assert spy.deleted == [""]


def test_never_raises_and_logs_one_summary_warning_on_failure(monkeypatch, caplog):
    spy = _SpyStore(raise_on_delete=True)
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    with caplog.at_level(logging.WARNING):
        delete_attachment_blobs([("postgres", "a"), ("postgres", "b")])  # must not raise

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, "one summary WARNING, not one per failed ref"
    assert "2" in warnings[0].getMessage()
