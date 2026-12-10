"""Shared test doubles for the API and adapter tests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from openedx_search.adapters import (
    Adapter,
    CredentialScope,
    DocumentBatch,
    FilterExpression,
    PrimaryKey,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteReceipt,
)
from openedx_search.config import BackendConfig
from openedx_search.registry import UseCaseRegistration
from openedx_search.schema import Field, FieldType, IndexSchema


class FakeAdapter(Adapter):
    """An adapter that records calls instead of talking to an engine."""

    def __init__(self, registration: UseCaseRegistration, backend: BackendConfig) -> None:
        """Store the registration, backend and an empty call log."""
        super().__init__(registration, backend)
        self.calls: list[tuple[Any, ...]] = []

    def validate_schema(self) -> None:
        """Accept every schema."""

    def reconcile(self) -> ReconcileResult:
        """Record the reconcile and report no change."""
        self.calls.append(("reconcile",))
        return ReconcileResult(index=self.index, version=self.schema.version)

    def begin_rebuild(self, target: RebuildTarget) -> None:
        """Record the target creation."""
        self.calls.append(("begin_rebuild", target))

    def commit_rebuild(self, target: RebuildTarget) -> None:
        """Record the swap."""
        self.calls.append(("commit_rebuild", target))

    def abort_rebuild(self, target: RebuildTarget) -> None:
        """Record the abort."""
        self.calls.append(("abort_rebuild", target))

    def upsert(self, documents: DocumentBatch, target: RebuildTarget | None = None) -> WriteReceipt:
        """Record the batch."""
        self.calls.append(("upsert", tuple(documents), target))
        return WriteReceipt(complete=True)

    def partial_update(
        self,
        documents: DocumentBatch,
        *,
        require_existing: bool = True,
    ) -> WriteReceipt:
        """Record the partial batch."""
        self.calls.append(("partial_update", tuple(documents), require_existing))
        return WriteReceipt(complete=True)

    def delete(
        self,
        primary_keys: PrimaryKey | Sequence[PrimaryKey] | None = None,
        *,
        filter: FilterExpression | None = None,  # pylint: disable=redefined-builtin
        target: RebuildTarget | None = None,
    ) -> WriteReceipt:
        """Record the delete."""
        self.calls.append(("delete", primary_keys, filter, target))
        return WriteReceipt(complete=True)

    def check_write(self, receipt: WriteReceipt) -> WriteReceipt:
        """Record the poll and report completion."""
        self.calls.append(("check_write", receipt))
        return WriteReceipt(complete=True)

    def search(self, query: SearchQuery) -> SearchResult:
        """Record the query and return no hits."""
        self.calls.append(("search", query))
        return SearchResult(documents=(), total=0)

    def mint_credential(self, scope: CredentialScope, expires_at: datetime) -> SearchCredential:
        """Record the request and return a fixed credential."""
        self.calls.append(("mint_credential", scope, expires_at))
        return SearchCredential(
            url="http://fake",
            index_name=self.index,
            api_key="key",
            engine=self.backend.engine,
            expires_at=expires_at,
        )


SIMPLE_SCHEMA = IndexSchema(
    name="simple",
    fields=(
        Field("id", FieldType.STRING, required=True),
        Field("title", FieldType.STRING, required=True),
    ),
)

SIMPLE_REGISTRATION = UseCaseRegistration(
    use_case="simple",
    index="simple_index",
    schema=SIMPLE_SCHEMA,
)
