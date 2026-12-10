"""
Consumer-facing API for openedx-search.

ADR 0002, Decision 4: consumers use this module rather than talking to an
adapter. The functions resolve the registration, validate the input and delegate
to the adapter for the configured backend. The registry helpers in
``openedx_search.registry`` are not part of this surface.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from django.core.cache.backends.base import BaseCache
from django.core.exceptions import ImproperlyConfigured

from .adapters import (
    Adapter,
    AdapterError,
    CredentialScope,
    DocumentBatch,
    FilterExpression,
    PrimaryKey,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteFailed,
    WriteReceipt,
    _reraise_with_unit,
    get_adapter,
    normalize_filter_expression,
)
from .config import REBUILD_LEASE_SECONDS, get_backend_config, get_rebuild_cache, get_rebuild_window
from .documents import DocumentError, validate_documents, validate_partial_documents
from .filters import validate_filter_fields
from .registry import get_registration, iter_registrations
from .schema import document_id_from_key, validate_document_id

__all__ = [
    "DEFAULT_CREDENTIAL_LIFETIME",
    "CredentialScope",
    "DocumentError",
    "DocumentSource",
    "IndexStatus",
    "RebuildInProgress",
    "RebuildResult",
    "RebuildTimeout",
    "ReconcileResult",
    "SchemaVersionMismatch",
    "SearchCredential",
    "SearchQuery",
    "SourceBatch",
    "check_write",
    "delete",
    "document_id_from_key",
    "indexes",
    "mint_credential",
    "partial_update",
    "rebuild",
    "reconcile",
    "search",
    "upsert",
]


@dataclass(frozen=True)
class SourceBatch:
    """
    One batch from a rebuild source, tagged with its consumer unit.

    ``unit`` is the consumer's identifier for the batch, such as a course id.
    It is copied onto the write receipt and into a ``WriteFailed`` raised for
    the batch, so an error names the unit even when the window holds several.
    """

    unit: str
    documents: DocumentBatch

    def __post_init__(self) -> None:
        """Validate the unit and the batch shape."""
        if not isinstance(self.unit, str):
            raise TypeError("unit must be a string")
        if not self.unit:
            raise ValueError("unit must be a non-empty string")
        if isinstance(self.documents, (str, bytes)) or not isinstance(self.documents, Sequence):
            raise TypeError("documents must be a sequence of mappings")


type DocumentSource = Callable[[], Iterable[SourceBatch]]

DEFAULT_CREDENTIAL_LIFETIME = timedelta(minutes=30)
"""The lifetime of a minted credential when the caller does not pass one."""

_REBUILD_KEY_PREFIX = "openedx_search:rebuild:"
_REBUILD_POLL_INTERVAL = 0.1
_REBUILD_MAX_POLL_INTERVAL = 2.0
_REBUILD_WAIT_TIMEOUT = 5 * 60

log = logging.getLogger(__name__)


class RebuildInProgress(RuntimeError):
    """A rebuild is already running for the use case."""


class RebuildTimeout(RuntimeError):
    """A rebuild waited too long for pending writes."""


class SchemaVersionMismatch(RuntimeError):
    """A writer cannot write its documents to the recorded rebuild target."""


@dataclass(frozen=True)
class RebuildResult:
    """Summary of a completed rebuild."""

    target: RebuildTarget
    documents: int


@dataclass(frozen=True)
class IndexStatus:
    """
    One registered use case and its active rebuild, when one exists.

    ``error`` is set when the backend or the lease cannot be read for this
    entry; the other entries are still returned.
    """

    use_case: str
    index: str
    version: int
    engine: str
    backend: str
    target: RebuildTarget | None = None
    error: str | None = None


@dataclass(frozen=True)
class _PendingRebuild:
    """Lease marker held while ``begin_rebuild`` creates the target."""

    target: RebuildTarget


def _rebuild_key(use_case: str) -> str:
    """Return the cache key of the use case's rebuild lease."""
    return f"{_REBUILD_KEY_PREFIX}{use_case}"


def _cached_target(use_case: str) -> RebuildTarget | None:
    """Return the cached target, rejecting a corrupt cache value."""
    target = get_rebuild_cache().get(_rebuild_key(use_case))
    if target is None or isinstance(target, _PendingRebuild):
        return None
    if not isinstance(target, RebuildTarget):
        raise RuntimeError("the rebuild cache holds an invalid target")
    return target


def _current_target(use_case: str, version: int) -> RebuildTarget | None:
    """Return the active rebuild target, rejecting a version the writer cannot join."""
    target = _cached_target(use_case)
    if target is None:
        return None
    if target.version != version:
        raise SchemaVersionMismatch(f"rebuild target version {target.version} does not match schema version {version}")
    return target


def _refresh_lease(cache: BaseCache, key: str, target: RebuildTarget) -> None:
    """Refresh the lease, failing when another rebuild took it over."""
    if cache.get(key) != target:
        raise RebuildInProgress(f"the rebuild lease for {target.index!r} was lost")
    if not cache.touch(key, REBUILD_LEASE_SECONDS):
        raise RebuildInProgress(f"the rebuild lease for {target.index!r} was lost")


def _replace_pending(adapter: Adapter, pending: deque[WriteReceipt]) -> None:
    """Check the window once and keep the receipts that are still pending."""
    updated = adapter.check_writes(tuple(pending))
    pending.clear()
    pending.extend(receipt for receipt in updated if not receipt.complete)


def _wait_for_window(
    adapter: Adapter,
    pending: deque[WriteReceipt],
    *,
    cache: BaseCache,
    key: str,
    target: RebuildTarget,
    window: int,
) -> None:
    """Wait until the window has room for another unconfirmed batch."""
    interval = _REBUILD_POLL_INTERVAL
    deadline = time.monotonic() + _REBUILD_WAIT_TIMEOUT
    while len(pending) >= window:
        if time.monotonic() >= deadline:
            raise RebuildTimeout(f"the rebuild for {target.index!r} waited too long for pending writes")
        _refresh_lease(cache, key, target)
        _replace_pending(adapter, pending)
        if len(pending) >= window:
            time.sleep(interval)
            interval = min(interval * 2, _REBUILD_MAX_POLL_INTERVAL)


def _drain(
    adapter: Adapter,
    pending: deque[WriteReceipt],
    *,
    cache: BaseCache,
    key: str,
    target: RebuildTarget,
) -> None:
    """Wait for every pending receipt before the swap."""
    interval = _REBUILD_POLL_INTERVAL
    deadline = time.monotonic() + _REBUILD_WAIT_TIMEOUT
    while pending:
        if time.monotonic() >= deadline:
            raise RebuildTimeout(f"the rebuild for {target.index!r} waited too long for pending writes")
        _refresh_lease(cache, key, target)
        _replace_pending(adapter, pending)
        if pending:
            time.sleep(interval)
            interval = min(interval * 2, _REBUILD_MAX_POLL_INTERVAL)


def _finish_rebuild(
    adapter: Adapter,
    target: RebuildTarget,
    cache: BaseCache,
    key: str,
    *,
    committed: bool,
) -> None:
    """Abort an uncommitted target and release the lease."""
    try:
        if not committed:
            try:
                adapter.abort_rebuild(target)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("abort_rebuild failed for %s", target.name)
    finally:
        stored = cache.get(key)
        if stored == target or stored == _PendingRebuild(target):
            cache.delete(key)


def upsert(use_case: str, documents: DocumentBatch) -> WriteReceipt:
    """
    Submit one bounded batch of documents for upsert.

    ``documents`` is a sequence, not a one-shot iterator. Every document is
    validated against the registration's schema before it reaches the adapter,
    so both engines accept and reject the same documents.

    During a same-version reindex the batch is also submitted to the rebuild
    target. A target with a different schema version is a migration, whose
    writers are stopped; submitting to it raises ``SchemaVersionMismatch``.
    The returned receipt covers the live index; the rebuild confirms the
    target's copy before it swaps.
    """
    registration = get_registration(use_case)
    if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of mappings")
    if not documents:
        raise ValueError("documents must not be empty")
    validate_documents(registration.schema, documents)
    adapter = get_adapter(registration)
    target = _current_target(use_case, registration.schema.version)
    receipt = adapter.upsert(documents)
    if target is not None:
        adapter.upsert(documents, target=target)
    return receipt


def partial_update(
    use_case: str,
    documents: DocumentBatch,
    *,
    require_existing: bool = True,
) -> WriteReceipt:
    """
    Submit a partial update: ``id`` plus only the fields to replace.

    A top-level field present in the document replaces that field in the stored
    document. An object replaces the stored object rather than deep-merging, so
    its required children are still required. By default every document must
    already exist.

    ``require_existing=False`` lets an engine create a missing document from
    the partial fields, and skips the Meilisearch existence check. Only skip it
    when the caller knows every document exists, because a created document has
    only the fields in the partial payload.

    Partial updates are rejected while a rebuild is running: the rebuild target
    may not contain the document yet, so a partial write cannot be mirrored
    safely. Wait for the rebuild to finish or be abandoned.
    """
    registration = get_registration(use_case)
    if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of mappings")
    if not documents:
        raise ValueError("documents must not be empty")
    if not isinstance(require_existing, bool):
        raise TypeError("require_existing must be a bool")
    if _cached_target(use_case) is not None:
        raise RebuildInProgress(f"a rebuild is running for {use_case!r}; partial updates are not allowed")
    validate_partial_documents(registration.schema, documents)
    return get_adapter(registration).partial_update(documents, require_existing=require_existing)


def _normalize_primary_keys(
    primary_keys: PrimaryKey | Sequence[PrimaryKey] | None,
) -> tuple[PrimaryKey, ...] | None:
    """Normalize one primary key or a sequence into a non-empty tuple."""
    if primary_keys is None:
        return None
    if isinstance(primary_keys, str):
        return (validate_document_id(primary_keys),)
    if isinstance(primary_keys, (bytes, bytearray)) or not isinstance(primary_keys, Sequence):
        raise TypeError("primary_keys must be a string or a sequence of strings")
    keys = tuple(primary_keys)
    if not keys:
        raise ValueError("primary_keys must not be empty")
    return tuple(validate_document_id(key) for key in keys)


def delete(
    use_case: str,
    primary_keys: PrimaryKey | Sequence[PrimaryKey] | None = None,
    *,
    filter: FilterExpression | None = None,  # pylint: disable=redefined-builtin
) -> WriteReceipt:
    """
    Submit a delete by primary key or by an abstract filter expression.

    ``primary_keys`` are values of the required string ``id`` field: one value
    for a single document, a sequence for a batch. A string is treated as one
    key, not as a sequence of characters. ``filter`` is the same abstract
    filter expression used by search, never a raw engine string.

    Exactly one of ``primary_keys`` and ``filter`` is required, and neither may
    be empty, so a bare call cannot empty an index. Every filter field must be
    declared and filterable in the registration's schema; ``id`` is always
    allowed. During a same-version reindex the delete is also submitted to the
    target; a target with a different version raises ``SchemaVersionMismatch``.
    """
    registration = get_registration(use_case)
    keys = _normalize_primary_keys(primary_keys)
    expression = None if filter is None else normalize_filter_expression(filter, raise_if_empty=True)
    if (keys is None) == (expression is None):
        raise ValueError("exactly one of primary_keys and filter is required")
    if expression is not None:
        validate_filter_fields(registration.schema, expression)
    adapter = get_adapter(registration)
    target = _current_target(use_case, registration.schema.version)
    receipt = adapter.delete(primary_keys=keys, filter=expression)
    if target is not None:
        adapter.delete(primary_keys=keys, filter=expression, target=target)
    return receipt


def check_write(use_case: str, receipt: WriteReceipt) -> WriteReceipt:
    """
    Perform one status check for a submitted write.

    This never sleeps or retries. Scheduling and backoff belong to the indexing
    worker, per ADR 0001 Decision 9. A synchronous engine returns an
    already-complete receipt without a request. The worker calls this until the
    receipt is complete and raises when the engine reports a failed write.
    It preserves ``receipt.unit`` and includes it in a ``WriteFailed``.
    """
    if not isinstance(receipt, WriteReceipt):
        raise TypeError("receipt must be a WriteReceipt")
    registration = get_registration(use_case)
    try:
        updated = get_adapter(registration).check_write(receipt)
    except WriteFailed as exc:
        _reraise_with_unit(exc, receipt.unit)
    if updated.unit is None:
        updated = replace(updated, unit=receipt.unit)
    return updated


def rebuild(use_case: str, document_source: DocumentSource) -> RebuildResult:
    """
    Rebuild a use case's index from a streamed document source.

    ``document_source`` is a zero-argument callable returning an iterator of
    :class:`SourceBatch` values, consumed one batch at a time, so the consumer
    can page through its database without materializing the corpus. Paging
    belongs to the source; the rebuild does not resume after a crash.

    Each ``SourceBatch`` carries a ``unit`` naming the consumer's batch, such as
    a course. The unit is copied onto the queued receipt and into any
    ``WriteFailed``, so a failure names it even when the window holds several
    units. The unit is a label, not a checkpoint.

    There are two cases. A reindex keeps the schema version, so concurrent
    writes dual-write to the live index and the target and the swap is invisible
    to readers. A migration changes the version, so every writer must stop
    first: the target cannot accept the old documents, and the live index
    cannot accept the new ones.

    It mints a fresh target, acquires the rebuild lease with one atomic
    ``cache.add`` holding a pending marker, and only then calls
    ``begin_rebuild(target)``, so a second rebuild fails with
    ``RebuildInProgress`` before it can clean anything. Writers treat the
    pending marker as no active rebuild, so they write only to the live index
    while ``begin_rebuild`` creates the target; the source reads those writes.
    Once ``begin_rebuild`` returns, the lease holds the target and writers
    dual-write. It keeps a bounded window of unconfirmed batches, checks them
    with the adapter's ``check_writes`` when the window is full, waits until at
    least one finishes, refreshes the lease between batches, drains the window,
    and only then swaps the target in.
    ``OPENEDX_SEARCH_REBUILD_WINDOW`` sets the window and defaults to 20, the
    value measured for the Studio reindex in
    `issue #16 <https://github.com/openedx/openedx-search/issues/16>`_. The target name includes a
    generation unique to this rebuild. ``begin_rebuild`` removes leftovers with
    the same index and version prefix, except the new target and the live index;
    on Typesense the live index is the collection the alias points at and shares
    the prefix after a swap. A reused target would keep documents deleted after
    the crash, and the live index must never be removed. Before committing, it
    checks that the lease still holds its own target; a missing or different
    lease aborts the target. The lease is released only when the key still holds
    its own target. A failure aborts the target. A single wait for pending
    writes is bounded at five minutes; exceeding it aborts the target too.

    A reindex is not a consistent snapshot. If a write reaches the target
    before the source writes the same document from an older read, the
    source's older version wins in the target. A delete can be undone the same
    way if the source yields the deleted document afterwards. A migration has no
    such window because its writers are stopped.
    """
    if not callable(document_source):
        raise TypeError("document_source must be callable")
    registration = get_registration(use_case)
    schema = registration.schema
    adapter = get_adapter(registration)
    cache = get_rebuild_cache()
    key = _rebuild_key(use_case)
    target = RebuildTarget(
        index=registration.index,
        version=schema.version,
        generation=uuid4().hex,
    )
    window = get_rebuild_window()
    lease = _PendingRebuild(target)
    if not cache.add(key, lease, timeout=REBUILD_LEASE_SECONDS):
        raise RebuildInProgress(f"a rebuild is already running for {use_case!r}")

    pending: deque[WriteReceipt] = deque()
    documents = 0
    committed = False
    try:
        adapter.begin_rebuild(target)
        if cache.get(key) != lease:
            raise RebuildInProgress(f"the rebuild lease for {use_case!r} was taken over")
        cache.set(key, target, timeout=REBUILD_LEASE_SECONDS)
        for batch in document_source():
            _refresh_lease(cache, key, target)
            if not isinstance(batch, SourceBatch):
                raise TypeError("the document source must yield SourceBatch values")
            if not batch.documents:
                continue
            validate_documents(schema, batch.documents)
            try:
                receipt = adapter.upsert(batch.documents, target=target)
            except WriteFailed as exc:
                _reraise_with_unit(exc, batch.unit)
            receipt = replace(receipt, unit=batch.unit)
            if not receipt.complete:
                pending.append(receipt)
            documents += len(batch.documents)
            _wait_for_window(
                adapter,
                pending,
                cache=cache,
                key=key,
                target=target,
                window=window,
            )
        _drain(adapter, pending, cache=cache, key=key, target=target)
        if cache.get(key) != target:
            raise RebuildInProgress(f"the rebuild lease for {use_case!r} was taken over")
        adapter.commit_rebuild(target)
        committed = True
        return RebuildResult(target=target, documents=documents)
    finally:
        _finish_rebuild(adapter, target, cache, key, committed=committed)


def indexes() -> tuple[IndexStatus, ...]:
    """Return the registered use cases and their active rebuild targets."""
    statuses = []
    for registration in iter_registrations():
        try:
            backend = get_backend_config(registration.use_case)
            target = _cached_target(registration.use_case)
        except (ImproperlyConfigured, RuntimeError) as exc:
            statuses.append(
                IndexStatus(
                    use_case=registration.use_case,
                    index=registration.index,
                    version=registration.schema.version,
                    engine="",
                    backend="",
                    error=str(exc),
                )
            )
            continue
        statuses.append(
            IndexStatus(
                use_case=registration.use_case,
                index=registration.index,
                version=registration.schema.version,
                engine=backend.engine,
                backend=backend.name,
                target=target,
            )
        )
    return tuple(statuses)


def reconcile(use_case: str) -> ReconcileResult:
    """
    Create the index if needed and apply the differences it can change in place.

    It does not reindex documents; a schema version change needs ``rebuild``.
    """
    registration = get_registration(use_case)
    return get_adapter(registration).reconcile()


def search(use_case: str, query: SearchQuery) -> SearchResult:
    """
    Run one query through the adapter for the use case's backend.

    ``query`` is a :class:`SearchQuery`: the text, one page and the exact
    filters. Every filter field must be declared and filterable in the
    registration's schema; ``id`` is always allowed. This is for maintenance
    and conformance, not the frontend search path. The browser queries the
    engine directly with a scoped credential, so this does not proxy the
    frontend's searches. Whether ``total`` is exact is the engine's
    property, reported in ``SearchResult.total_is_exact``. An adapter may reject
    a page window beyond its engine's limit even when ``total`` reports more
    matches. The request uses the backend's ``api_key``: on Meilisearch
    that key needs the ``search`` action as well as the ``settings.get`` read
    the adapter already performs for reconcile.
    """
    if not isinstance(query, SearchQuery):
        raise TypeError("query must be a SearchQuery")
    registration = get_registration(use_case)
    validate_filter_fields(registration.schema, query.filters)
    return get_adapter(registration).search(query)


def mint_credential(
    use_case: str,
    scope: CredentialScope,
    expires_in: timedelta = DEFAULT_CREDENTIAL_LIFETIME,
) -> SearchCredential:
    """
    Mint a scoped, expiring credential for direct frontend queries.

    ``scope`` is a :class:`CredentialScope` carrying the tenant filters.
    ``expires_in`` is the positive lifetime of the credential; it defaults to
    ``DEFAULT_CREDENTIAL_LIFETIME``, a 30 minute window. The library computes
    the absolute expiry once, at whole-second precision, and passes it to the
    adapter, so the returned ``expires_at`` is the expiry embedded in the key.
    The API fails if the adapter returns a different expiry.
    The credential is derived locally; no request is proxied through Django.

    Returns a :class:`SearchCredential` with the engine, the public engine URL,
    the index name, the scoped key and its absolute expiry. The URL can
    differ from the backend's connection URL, the index name is not
    derivable, and the engine chooses the browser client, so the browser needs
    all of them rather than a bare key.
    """
    if not isinstance(scope, CredentialScope):
        raise TypeError("scope must be a CredentialScope")
    if not isinstance(expires_in, timedelta):
        raise TypeError("expires_in must be a timedelta")
    if expires_in <= timedelta(0):
        raise ValueError("expires_in must be positive")
    registration = get_registration(use_case)
    expires_at = (datetime.now(UTC) + expires_in).replace(microsecond=0)
    credential = get_adapter(registration).mint_credential(scope, expires_at)
    if credential.expires_at != expires_at:
        raise AdapterError("adapter returned a credential with a different expiry")
    return credential
