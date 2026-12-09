"""
Consumer-facing API for openedx-search.

ADR 0002, Decision 4: consumers use this module rather than talking to an
adapter. The functions resolve the registration, validate the input and delegate
to the adapter for the configured backend. The registry helpers in
``openedx_search.registry`` are not part of this surface.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .adapters import (
    AdapterError,
    CredentialScope,
    DocumentBatch,
    FilterExpression,
    PrimaryKey,
    RebuildTarget,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteReceipt,
    get_adapter,
    normalize_filter_expression,
)
from .documents import DocumentError, validate_documents
from .filters import validate_filter_fields
from .registry import get_registration
from .schema import document_id_from_key, validate_document_id

__all__ = [
    "DEFAULT_CREDENTIAL_LIFETIME",
    "CredentialScope",
    "DocumentError",
    "DocumentSource",
    "RebuildInProgress",
    "RebuildResult",
    "SearchCredential",
    "SearchQuery",
    "check_write",
    "delete",
    "document_id_from_key",
    "mint_credential",
    "rebuild",
    "search",
    "upsert",
]

type DocumentSource = Callable[[], Iterable[DocumentBatch]]

DEFAULT_CREDENTIAL_LIFETIME = timedelta(minutes=30)
"""The lifetime of a minted credential when the caller does not pass one."""


class RebuildInProgress(RuntimeError):
    """A rebuild is already running for the use case."""


@dataclass(frozen=True)
class RebuildResult:
    """Summary of a completed rebuild."""

    target: RebuildTarget
    documents: int


def upsert(use_case: str, documents: DocumentBatch) -> WriteReceipt:
    """
    Submit one bounded batch of documents for upsert.

    ``documents`` is a sequence, not a one-shot iterator. Every document is
    validated against the registration's schema before it reaches the adapter,
    so both engines accept and reject the same documents.

    The rebuild target dual-write lands with the rebuild lifecycle. Until then
    the batch is submitted to the live index only.
    """
    registration = get_registration(use_case)
    if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of mappings")
    if not documents:
        raise ValueError("documents must not be empty")
    validate_documents(registration.schema, documents)
    return get_adapter(registration).upsert(documents)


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
    allowed. The rebuild target dual-write lands with the rebuild lifecycle.
    """
    registration = get_registration(use_case)
    keys = _normalize_primary_keys(primary_keys)
    expression = None if filter is None else normalize_filter_expression(filter, raise_if_empty=True)
    if (keys is None) == (expression is None):
        raise ValueError("exactly one of primary_keys and filter is required")
    if expression is not None:
        validate_filter_fields(registration.schema, expression)
    return get_adapter(registration).delete(primary_keys=keys, filter=expression)


def check_write(use_case: str, receipt: WriteReceipt) -> WriteReceipt:
    """
    Perform one status check for a submitted write.

    This never sleeps or retries. Scheduling and backoff belong to the indexing
    worker, per ADR 0001 Decision 9. A synchronous engine returns an
    already-complete receipt without a request. The worker calls this until the
    receipt is complete and raises when the engine reports a failed write.
    """
    if not isinstance(receipt, WriteReceipt):
        raise TypeError("receipt must be a WriteReceipt")
    registration = get_registration(use_case)
    return get_adapter(registration).check_write(receipt)


def rebuild(use_case: str, document_source: DocumentSource) -> RebuildResult:
    """
    Rebuild a use case's index from a streamed document source.

    ``document_source`` is a zero-argument callable returning an iterator of
    document batches. It is invoked in the rebuild worker and consumed one
    batch at a time, so the consumer can page through its database without
    materializing the corpus. Paging, resumability and progress reporting
    belong to the source.

    There are two cases. A reindex keeps the schema version, so concurrent
    writes dual-write to the live index and the target and the swap is invisible
    to readers. A migration changes the version, so the caller must stop every
    writer first: the target cannot accept the old documents, and the live index
    cannot accept the new ones.

    The library mints a fresh target, acquires the rebuild lease with one atomic
    ``cache.add``, and only then calls ``begin_rebuild(target)``, so a second
    rebuild fails with ``RebuildInProgress`` before it can clean anything. It
    confirms each source batch, refreshes the lease between batches, and swaps
    the target in only after its writes are complete. The target name includes a
    generation unique to this rebuild. ``begin_rebuild`` removes leftovers with
    the same index and version prefix, except the new target and the live index;
    on Typesense the live index is the collection the alias points at and shares
    the prefix after a swap. A reused target would keep documents deleted after
    the crash, and the live index must never be removed. The worker checks its
    lease before committing; a missing or different lease aborts the target. The
    library releases the lease only when the key still holds its own target. A
    failure aborts the target.

    A reindex is not a consistent snapshot. If a write reaches the target
    before the source writes the same document from an older read, the
    source's older version wins in the target. A delete can be undone the same
    way if the source yields the deleted document afterwards. A migration has no
    such window because its writers are stopped.
    """
    raise NotImplementedError("rebuild is implemented with the engine adapters")  # pragma: no cover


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
        raise ValueError("query must be a SearchQuery")
    registration = get_registration(use_case)
    validate_filter_fields(registration.schema, query.filters)
    return get_adapter(registration).search(query)


def mint_credential(
    use_case: str,
    scope: CredentialScope,
    expires_in: timedelta = DEFAULT_CREDENTIAL_LIFETIME,
) -> SearchCredential:
    """
    Mint a credential for direct frontend queries.

    ``scope`` is a :class:`CredentialScope`: either the tenant filters or
    ``unrestricted=True`` for the whole index. Every filter field must be
    declared and filterable in the registration's schema; ``id`` is always
    allowed.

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
    validate_filter_fields(registration.schema, scope.filters)
    expires_at = (datetime.now(UTC) + expires_in).replace(microsecond=0)
    credential = get_adapter(registration).mint_credential(scope, expires_at)
    if credential.expires_at != expires_at:
        raise AdapterError("adapter returned a credential with a different expiry")
    return credential
