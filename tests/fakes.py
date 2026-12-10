"""Shared test doubles for the API and adapter tests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from openedx_search.adapters import (
    Adapter,
    CredentialScope,
    DocumentBatch,
    DriftStatus,
    IndexDrift,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteReceipt,
)
from openedx_search.registry import UseCaseRegistration
from openedx_search.schema import Field, FieldType, IndexSchema


class FakeAdapter(Adapter):
    """An adapter that records calls instead of talking to an engine."""

    def __init__(self, registration, backend):
        """Store the registration, backend and an empty call log."""
        super().__init__(registration, backend)
        self.calls: list[tuple[Any, ...]] = []
        self.drift_status = DriftStatus.IN_SYNC
        self.drift_live_version: int | None = None
        self.reconcile_created = False

    def validate_schema(self) -> None:
        """Accept every schema."""

    def drift(self) -> IndexDrift:
        """Record the comparison and report ``drift_status``."""
        self.calls.append(("drift",))
        return IndexDrift(
            index=self.index,
            version=self.schema.version,
            status=self.drift_status,
            live_version=self.drift_live_version,
        )

    def reconcile(self) -> ReconcileResult:
        """Record the reconcile and report whether it created the index."""
        self.calls.append(("reconcile",))
        return ReconcileResult(
            index=self.index,
            version=self.schema.version,
            changed=self.reconcile_created,
            created=self.reconcile_created,
        )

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

    def delete(
        self,
        primary_keys=None,
        *,
        filter=None,  # pylint: disable=redefined-builtin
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

    def mint_credential(self, scope: CredentialScope, expires_in: timedelta) -> SearchCredential:
        """Record the request and return a fixed credential."""
        self.calls.append(("mint_credential", scope, expires_in))
        return SearchCredential(url="http://fake", index_name=self.index, api_key="key")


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
