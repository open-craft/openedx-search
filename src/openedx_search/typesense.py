r"""
Typesense implementation of the adapter contract.

The logical index is a Typesense alias. Each physical collection is named like
a rebuild target, ``<index>_v<version>_<generation>``, so the first collection
``reconcile`` creates and every later rebuild share one naming scheme and one
leftover cleanup. A rebuild creates a new collection and repoints the alias;
collections cannot be renamed, which is why Typesense needs the alias at all.

Typesense writes are synchronous. The import endpoint answers only after every
document has been applied or rejected, so writes return a complete receipt and
``check_write`` makes no request. The import answers HTTP 200 even when it
rejects documents, so the adapter reads every result line.

Rendering rules that are not visible in the schema, each verified against
Typesense 30.2:

* String filters are not exact. ``:=`` compares tokenized values, so case,
  punctuation and accents are ignored (``org:=[`ab`]`` matches ``a-b``, ``AB``
  and ``a_b``). Every filterable string field therefore gets a hidden
  ``<name>__exact`` companion holding the SHA-256 of each value, and filters
  on that field are rendered against the digests. ``id`` is compared exactly
  and is filtered directly.
* Scoped search keys cannot name a collection, and one ``search_api_key``
  serves every use case on a backend. Every document carries a hidden
  ``__index`` digest of its logical index, and every minted key filters on it,
  so a key minted for one index finds nothing in another.
* ``store: false`` hides a top-level field from results but not a nested one,
  so minted keys also embed ``exclude_fields`` for the companions.
* An indexed child of an unindexed object is silently not indexed, so an
  object is indexed whenever any of its descendants is.
* ``query_by`` on an object fails when any declared child is unindexed, so
  every descendant of a searchable object is indexed. That also matches
  Meilisearch, where a searchable object searches all of its leaves.
* An indexed object indexes children the schema does not name. Typesense adds
  each one to the collection's fields as it first sees it. Only
  ``additional_properties`` objects can carry undeclared keys, so they get a
  ``<name>\..*`` string field after the declared fields (Typesense takes the
  first matching declaration), and ``reconcile`` ignores the fields it adds.
* ``query_by_weights`` are ranked into 16 levels, so a 17th searchable field
  would tie with another and lose its declared order.
* ``datetime`` is ``int64``. Typesense indexes ``float`` at single precision,
  where two timestamps a second apart compare equal, so float POSIX seconds
  are truncated to whole seconds, as ``int(datetime.timestamp())`` does.
* ``enable_nested_fields`` cannot be changed on an existing collection, and a
  ``PATCH`` that changes an object and its child together is rejected, so
  ``reconcile`` sends one change per request.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from .adapters import (
    Adapter,
    AdapterError,
    CredentialScope,
    DocumentBatch,
    DriftStatus,
    FilterExpression,
    FilterOperator,
    FilterTerm,
    FilterValue,
    IncompatibleChange,
    IndexDrift,
    PrimaryKey,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    UnsupportedSchema,
    WriteFailed,
    WriteReceipt,
    register_adapter,
)
from .config import BackendConfig
from .registry import UseCaseRegistration
from .schema import Field, FieldType, Searchable
from .transport import HTTPTransport, TransportError

__all__ = [
    "EXACT_SUFFIX",
    "INDEX_FIELD",
    "MAX_PAGE_SIZE",
    "MAX_SEARCHABLE_FIELDS",
    "TypesenseAdapter",
    "register",
]

log = logging.getLogger(__name__)

EXACT_SUFFIX = "__exact"
INDEX_FIELD = "__index"
MEMBERSHIP_OPERATORS = frozenset({FilterOperator.IN, FilterOperator.EQ})
ORDERED_FIELD_TYPES = frozenset({FieldType.INT32, FieldType.INT64, FieldType.FLOAT, FieldType.DATETIME})

# Typesense ranks query_by_weights into 16 levels; more fields would tie.
MAX_SEARCHABLE_FIELDS = 16
_TOP_WEIGHT = 127

# Primary keys go into the DELETE query string. 200 ids at the 468-byte limit
# stay near 100 KB; Typesense refused a 454 KB query.
DELETE_BATCH_SIZE = 200

# Typesense refuses a search page of more than 250 hits.
MAX_PAGE_SIZE = 250

_TYPES = {
    FieldType.STRING: "string",
    FieldType.INT32: "int32",
    FieldType.INT64: "int64",
    FieldType.FLOAT: "float",
    FieldType.BOOL: "bool",
    FieldType.DATETIME: "int64",
    FieldType.OBJECT: "object",
}

# The field attributes the adapter renders and compares during reconcile. The
# engine reports many more (locale, stem, infix, ...), all left at defaults.
_FIELD_ATTRIBUTES = ("type", "index", "optional", "facet", "sort", "store")


class TypesenseAdapter(Adapter):
    """The adapter for one Typesense deployment."""

    def __init__(
        self,
        registration: UseCaseRegistration,
        backend: BackendConfig,
        *,
        transport: HTTPTransport | None = None,
    ) -> None:
        """Build the transport unless the caller supplies one for testing."""
        super().__init__(registration, backend)
        self._transport = transport or HTTPTransport(
            backend.url,
            {"X-TYPESENSE-API-KEY": backend.api_key},
        )

    def validate_schema(self) -> None:
        """Reject what Typesense cannot rank or what collides with hidden fields."""
        problems = []
        searchable = len(self._searchable_fields())
        if searchable > MAX_SEARCHABLE_FIELDS:
            problems.append(f"{searchable} searchable fields (Typesense ranks at most {MAX_SEARCHABLE_FIELDS})")
        reserved = sorted(
            field.name for field in self.schema.fields if field.name == INDEX_FIELD or field.name.endswith(EXACT_SUFFIX)
        )
        if reserved:
            problems.append(f"reserved field names {', '.join(reserved)}")
        if problems:
            raise UnsupportedSchema(f"typesense cannot represent: {'; '.join(problems)}")

    def fields(self) -> list[dict[str, Any]]:
        """
        Render the declared schema as Typesense collection fields.

        ``id`` is omitted: Typesense reserves it as the implicit primary key.
        Each filterable string field is followed by its hidden digest
        companion. Free-form object keys follow every declared field, so a
        declared child of the same object takes precedence over the pattern.
        Hidden fields are optional so ``reconcile`` can add them to a
        collection that already holds documents.
        """
        indexed = self._indexed_fields()
        exact = self._exact_fields()
        rendered = []
        patterns = []
        for field in self.schema.fields:
            if field.name == "id":
                continue
            field_type = _TYPES[FieldType(field.type)] + ("[]" if field.array else "")
            rendered.append(
                _field(
                    field.name,
                    field_type,
                    index=field.name in indexed,
                    optional=not field.required,
                    facet=field.capabilities.facetable,
                    sort=field.capabilities.sortable,
                )
            )
            if field.name in exact:
                rendered.append(_field(field.name + EXACT_SUFFIX, field_type, store=False))
            if field.additional_properties:
                patterns.append(
                    _field(
                        re.escape(field.name) + r"\..*",
                        "string[]" if self._in_object_array(field) else "string",
                        index=field.name in indexed,
                    )
                )
        return rendered + [_field(INDEX_FIELD, "string", store=False)] + patterns

    def collection_schema(self, name: str) -> dict[str, Any]:
        """Render the full collection definition for a physical collection."""
        return {
            "name": name,
            "enable_nested_fields": self._nested,
            "fields": self.fields(),
        }

    def search_parameters(self) -> dict[str, str]:
        """
        Render the searchable fields as ``query_by`` and ``query_by_weights``.

        Fields sort by ``Searchable.order``, then declaration order, with
        unordered fields last, which is the order Meilisearch ranks its
        ``searchableAttributes`` in. Each later field weighs one less.
        """
        names = self._searchable_fields()
        if not names:
            return {}
        weights = range(_TOP_WEIGHT, _TOP_WEIGHT - len(names), -1)
        return {
            "query_by": ",".join(names),
            "query_by_weights": ",".join(str(weight) for weight in weights),
        }

    def render_filter(self, expression: FilterExpression) -> str:
        """
        Render the abstract filter expression in Typesense ``filter_by`` syntax.

        Terms are ORed inside a group and groups are ANDed. Only ``id`` and
        declared filterable fields can be filtered; string fields are matched
        on their digest companions.
        """
        groups = []
        for group in expression:
            terms = [self._render_term(term) for term in group.terms]
            groups.append("(" + " || ".join(terms) + ")")
        return " && ".join(groups)

    def drift(self) -> IndexDrift:
        """
        Compare the live collection with the schema without changing it.

        The live version comes from the name of the collection the alias points
        at, so a collection of another version needs a rebuild. A collection
        update accepts only ``fields``, ``metadata`` and ``synonym_sets``, so a
        different ``enable_nested_fields`` cannot change in place. A changed
        field is a drop and re-add that Typesense checks against the stored
        documents. ``SETTINGS`` lists what ``reconcile`` will request, and the
        engine can still refuse it.
        """
        live = self._live_collection()
        if live is None:
            return IndexDrift(self.index, self.schema.version, DriftStatus.MISSING)
        live_version = self._version_of(live)
        if live_version != self.schema.version:
            return IndexDrift(self.index, self.schema.version, DriftStatus.REBUILD_REQUIRED, live_version=live_version)
        collection = self._live_description(live)
        if not self._nested_matches(collection):
            return IndexDrift(
                self.index,
                self.schema.version,
                DriftStatus.INCOMPATIBLE,
                ("enable_nested_fields",),
                live_version,
            )
        changes = self._field_changes(collection.get("fields"))
        hidden = self._hidden_additions(collection, changes)
        if hidden:
            return IndexDrift(self.index, self.schema.version, DriftStatus.INCOMPATIBLE, hidden, live_version)
        names = tuple(sorted({field["name"] for change in changes for field in change}))
        status = DriftStatus.SETTINGS if names else DriftStatus.IN_SYNC
        return IndexDrift(self.index, self.schema.version, status, names, live_version)

    def reconcile(self) -> ReconcileResult:
        """
        Create the collection and alias when missing and apply drifted fields.

        A changed field is dropped and re-added, which Typesense applies
        synchronously by reindexing that field from the stored documents. A
        field the schema no longer declares is dropped. A live collection of
        another schema version is left alone: ADR 0002 keeps readers on the old
        index until the migration's rebuild commits.

        Typesense refuses a field change the stored documents do not fit, such
        as a required field some documents lack or a string field becoming
        numeric. That raises ``IncompatibleChange``; the changes sent before it
        stay applied, because each one is its own request.
        """
        live = self._live_collection()
        result = ReconcileResult(index=self.index, version=self.schema.version, changed=False)
        if live is None:
            name = RebuildTarget(self.index, self.schema.version, uuid.uuid4().hex).name
            self._create_collection(name)
            self._point_alias(name)
            return replace_changed(result, created=True)

        live_version = self._version_of(live)
        if live_version != self.schema.version:
            log.warning(
                "Index %s serves schema version %s from %s; version %s applies when its rebuild commits",
                self.index,
                live_version,
                live,
                self.schema.version,
            )
            return result

        collection = self._live_description(live)
        if not self._nested_matches(collection):
            raise IncompatibleChange(f"collection {live!r} cannot change enable_nested_fields; rebuild the index")
        changes = self._field_changes(collection.get("fields"))
        hidden = self._hidden_additions(collection, changes)
        if hidden:
            raise IncompatibleChange(
                f"collection {live!r} would gain {', '.join(hidden)}, which the documents it holds would "
                "lack; bump the schema version and rebuild the index"
            )
        for applied, change in enumerate(changes):
            try:
                self._transport.request("PATCH", f"/collections/{_quote(live)}", body={"fields": change})
            except TransportError as error:
                if error.status != 400:
                    raise
                names = ", ".join(sorted({field["name"] for field in change}))
                raise IncompatibleChange(
                    f"Typesense refused to change {names} on collection {live!r} after {applied} of "
                    f"{len(changes)} changes ({error.detail or error}); bump the schema version and "
                    "rebuild the index"
                ) from error
        return replace_changed(result) if changes else result

    def begin_rebuild(self, target: RebuildTarget) -> None:
        """
        Remove leftover targets and create an empty target collection.

        A collection any alias points at is never a leftover. Another index can
        share the prefix (``x`` and ``x_v1_y``), and its live collection must
        survive this index's cleanup.
        """
        protected = self._alias_targets()
        prefix = f"{target.index}_v{target.version}_"
        for name in self._collection_names():
            if name.startswith(prefix) and name != target.name and name not in protected:
                self._delete_collection(name, missing_ok=True)
        self._create_collection(target.name)

    def commit_rebuild(self, target: RebuildTarget) -> None:
        """
        Point the alias at the target and delete the collection it replaced.

        There are no writes to wait for: every write to the target completed
        before it returned. Typesense accepts an alias to a collection that does not exist, so the
        target is checked first: a stale rebuild whose target was cleaned up by
        a newer one must not repoint the alias and delete the live collection.
        """
        if self._collection(target.name) is None:
            raise AdapterError(f"rebuild target {target.name!r} does not exist")
        previous = self._live_collection()
        self._point_alias(target.name)
        if previous is not None and previous != target.name:
            self._delete_collection(previous, missing_ok=True)

    def abort_rebuild(self, target: RebuildTarget) -> None:
        """
        Delete the target unless the alias already points at it.

        A commit that repointed the alias and then failed to delete the old
        collection leaves the target live; deleting it would empty the index.
        """
        if self._live_collection() == target.name:
            return
        self._delete_collection(target.name, missing_ok=True)

    def upsert(self, documents: DocumentBatch, target: RebuildTarget | None = None) -> WriteReceipt:
        """Import the batch, replacing whole documents, and check every result."""
        results = self._transport.request_lines(
            "POST",
            f"/collections/{_quote(self._name(target))}/documents/import?action=upsert",
            [self._serialize(document) for document in documents],
        )
        _check_import(results, len(documents))
        return WriteReceipt(complete=True)

    def delete(
        self,
        primary_keys: Sequence[PrimaryKey] | None = None,
        *,
        filter: FilterExpression | None = None,  # pylint: disable=redefined-builtin
        target: RebuildTarget | None = None,
    ) -> WriteReceipt:
        """Delete by primary key, in bounded batches, or by the rendered filter expression."""
        if primary_keys is not None:
            keys = tuple(primary_keys)
            filters = [
                self._render_term(FilterTerm("id", keys[start : start + DELETE_BATCH_SIZE]))
                for start in range(0, len(keys), DELETE_BATCH_SIZE)
            ]
        elif filter is not None:
            filters = [self.render_filter(filter)]
        else:
            raise ValueError("delete requires primary_keys or filter")
        path = f"/collections/{_quote(self._name(target))}/documents?"
        for rendered in filters:
            response = self._transport.request("DELETE", path + urlencode({"filter_by": rendered}))
            deleted = response.get("num_deleted") if isinstance(response, Mapping) else None
            if isinstance(deleted, bool) or not isinstance(deleted, int):
                raise AdapterError("Typesense returned an invalid delete response")
        return WriteReceipt(complete=True)

    def check_write(self, receipt: WriteReceipt) -> WriteReceipt:
        """Return the receipt; Typesense writes are complete when they return."""
        if not receipt.complete:
            raise AdapterError("Typesense writes complete synchronously; this receipt is not from Typesense")
        return receipt

    def search(self, query: SearchQuery) -> SearchResult:
        """
        Run one query against the live alias.

        The search goes through ``/multi_search`` because a ``GET`` search
        refuses a query string over 4000 characters, which a filter on a few
        hundred ids exceeds. ``/multi_search`` reports a failed search inside an
        HTTP 200, so the result's ``code`` is checked. A page over Typesense's
        250-hit cap is rejected before the request. ``found`` counts every
        match, so the total is exact unless Typesense reports that the search
        was cut off.
        """
        if query.limit > MAX_PAGE_SIZE:
            raise AdapterError(
                f"Typesense returns at most {MAX_PAGE_SIZE} hits per page; limit {query.limit} exceeds it"
            )
        parameters: dict[str, Any] = {
            "collection": self.index,
            "q": query.text or "*",
            "offset": query.offset,
            "limit": query.limit,
        }
        if query.text:
            searchable = self.search_parameters()
            if not searchable:
                raise AdapterError(f"index {self.index!r} declares no searchable field to match text against")
            parameters.update(searchable)
        if query.filters:
            parameters["filter_by"] = self.render_filter(query.filters)
        exclude = self._exclude_fields()
        if exclude:
            parameters["exclude_fields"] = exclude
        response = self._transport.request("POST", "/multi_search", body={"searches": [parameters]})
        results = response.get("results") if isinstance(response, Mapping) else None
        if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], Mapping):
            raise AdapterError("Typesense returned an invalid search response")
        result = results[0]
        if "code" in result or "error" in result:
            # The error message only, never the request: it can echo filter values.
            raise AdapterError(f"Typesense search failed (HTTP {result.get('code')}): {result.get('error')}")
        found = result.get("found")
        if isinstance(found, bool) or not isinstance(found, int) or found < 0:
            raise AdapterError("Typesense returned no found count")
        hits = result.get("hits")
        if not isinstance(hits, list):
            raise AdapterError("Typesense returned invalid search hits")
        documents = []
        for hit in hits:
            document = hit.get("document") if isinstance(hit, Mapping) else None
            if not isinstance(document, Mapping):
                raise AdapterError("Typesense returned an invalid search hit")
            documents.append(dict(document))
        return SearchResult(
            documents=tuple(documents),
            total=found,
            total_is_exact=result.get("search_cutoff") is not True,
        )

    def mint_credential(
        self,
        scope: CredentialScope,
        expires_in: timedelta,
    ) -> SearchCredential:
        """
        Derive a scoped search key for the live alias.

        ADR 0002: the parent is ``search_api_key``, which must allow only
        ``documents:search``; Typesense refuses a scoped key derived from any
        other key. The embedded parameters cannot be overridden by the browser:
        the index tag and the scope's filters are ANDed with any filter it
        sends, ``query_by`` and its weights are fixed, and the digest
        companions stay excluded. ``sort_by`` stays a per-query choice and is
        not embedded.
        """
        parent_key = self.backend.search_api_key
        if parent_key is None:
            raise AdapterError("Typesense needs search_api_key to mint search credentials")
        filter_by = f"{INDEX_FIELD}:=[`{_digest(self.index)}`]"
        if scope.filters:
            filter_by = f"{filter_by} && {self.render_filter(scope.filters)}"
        parameters: dict[str, Any] = {
            "expires_at": int((_now() + expires_in).timestamp()),
            **self.search_parameters(),
            "filter_by": filter_by,
        }
        exclude = self._exclude_fields()
        if exclude:
            parameters["exclude_fields"] = exclude
        return SearchCredential(
            url=self.backend.public_url or self.backend.url,
            index_name=self.index,
            api_key=_scoped_key(parent_key, parameters),
        )

    @property
    def _nested(self) -> bool:
        """Whether the schema declares any object field."""
        return any(field.type is FieldType.OBJECT for field in self.schema.fields)

    def _exact_fields(self) -> frozenset[str]:
        """Return the filterable string fields that get digest companions."""
        return frozenset(
            field.name
            for field in self.schema.fields
            if field.type is FieldType.STRING and field.capabilities.filterable and field.name != "id"
        )

    def _exclude_fields(self) -> str:
        """Return the digest companions as ``exclude_fields``; ``store: false`` misses nested ones."""
        return ",".join(name + EXACT_SUFFIX for name in sorted(self._exact_fields()))

    def _render_term(self, term: FilterTerm) -> str:
        """
        Render one term on ``id``, a digest companion or a plain field.

        ``EQ`` is ``IN`` with one value. An ordered comparison only has a
        meaning on a numeric or datetime field, so on any other field it is
        refused here rather than left for the engine.
        """
        if term.field == "id":
            if term.operator not in MEMBERSHIP_OPERATORS:
                raise AdapterError(f"field 'id' cannot be compared with {term.operator.value}")
            return f"id:=[{','.join(_literal(value) for value in term.values)}]"
        try:
            field = self.schema.field(term.field)
        except KeyError:
            raise AdapterError(f"field {term.field!r} is not declared") from None
        if not field.capabilities.filterable:
            raise AdapterError(f"field {term.field!r} is not filterable")
        if term.operator not in MEMBERSHIP_OPERATORS:
            if field.type not in ORDERED_FIELD_TYPES:
                raise AdapterError(f"field {term.field!r} cannot be compared with {term.operator.value}")
            return f"{term.field}:{term.operator.value}{_literal(term.values[0])}"
        if term.field not in self._exact_fields():
            return f"{term.field}:=[{','.join(_literal(value) for value in term.values)}]"
        digests = []
        for value in term.values:
            if not isinstance(value, str):
                raise AdapterError(f"field {term.field!r} takes string filter values")
            digests.append(_literal(_digest(value)))
        return f"{term.field}{EXACT_SUFFIX}:=[{','.join(digests)}]"

    def _searchable_fields(self) -> list[str]:
        """Return the searchable field names in ranking order."""
        ranked = sorted(
            (
                (
                    field.capabilities.searchable.order
                    if isinstance(field.capabilities.searchable, Searchable)
                    else None,
                    position,
                    field.name,
                )
                for position, field in enumerate(self.schema.fields)
                if field.capabilities.searchable
            ),
            key=lambda entry: (entry[0] is None, entry[0] or 0, entry[1]),
        )
        return [entry[2] for entry in ranked]

    def _indexed_fields(self) -> set[str]:
        """
        Return the names of the fields Typesense must index.

        A field is indexed when it has a capability, when an ancestor is
        searchable, or when a descendant is indexed.
        """
        names = [field.name for field in self.schema.fields]
        indexed = {
            field.name
            for field in self.schema.fields
            if field.capabilities.searchable or field.capabilities.filterable or field.capabilities.sortable
        }
        searchable_objects = [
            field.name
            for field in self.schema.fields
            if field.type is FieldType.OBJECT and field.capabilities.searchable
        ]
        indexed.update(name for name in names if any(name.startswith(parent + ".") for parent in searchable_objects))
        for name in list(indexed):
            while "." in name:
                name = name.rsplit(".", 1)[0]
                indexed.add(name)
        return indexed

    def _in_object_array(self, field: Field) -> bool:
        """Whether the field or one of its ancestors is an object array."""
        name = field.name
        while True:
            if self.schema.field(name).array:
                return True
            if "." not in name:
                return False
            name = name.rsplit(".", 1)[0]

    def _field_changes(self, live_fields: object) -> list[list[dict[str, Any]]]:
        """
        Return the PATCH bodies that bring the live fields to the schema.

        Each dropped or changed field is its own request, parents before
        children, because Typesense rejects one request that changes an object
        and its child together. New fields are added in one request.
        """
        if not isinstance(live_fields, list):
            raise AdapterError("Typesense returned invalid collection fields")
        desired = {field["name"]: field for field in self.fields()}
        free_form = tuple(field.name + "." for field in self.schema.fields if field.additional_properties)
        replaced: list[tuple[str, list[dict[str, Any]]]] = []
        seen = set()
        for live in live_fields:
            name = live.get("name") if isinstance(live, Mapping) else None
            if not isinstance(name, str):
                raise AdapterError("Typesense returned an invalid collection field")
            seen.add(name)
            wanted = desired.get(name)
            if wanted is None:
                # Typesense adds a field for each free-form key it indexes.
                if not name.startswith(free_form):
                    replaced.append((name, [{"name": name, "drop": True}]))
            elif {key: live.get(key) for key in _FIELD_ATTRIBUTES} != {key: wanted[key] for key in _FIELD_ATTRIBUTES}:
                replaced.append((name, [{"name": name, "drop": True}, wanted]))
        changes = [change for _, change in sorted(replaced, key=lambda entry: entry[0].count("."))]
        added = [field for name, field in desired.items() if name not in seen]
        if added:
            changes.append(added)
        return changes

    @staticmethod
    def _hidden_additions(collection: Mapping[str, Any], changes: list[list[dict[str, Any]]]) -> tuple[str, ...]:
        """
        Return the hidden fields the changes add to a collection that holds documents.

        A top-level hidden field (``store: false``) is not kept in the stored
        document, and Typesense fills an added or re-added field only from stored
        values. The documents already in the collection would never get it, so a
        filter on an ``__exact`` companion or the ``__index`` tag would miss them.
        ``store: false`` does not hide a nested field, which stays in its stored
        parent object, so a nested companion fills in place like any other field.
        """
        hidden = tuple(
            sorted(
                field["name"]
                for change in changes
                for field in change
                if not field.get("drop") and field.get("store") is False and "." not in field["name"]
            )
        )
        return hidden if hidden and collection["num_documents"] else ()

    def _live_description(self, live: str) -> Mapping[str, Any]:
        """Return the description of the collection the alias points at."""
        collection = self._collection(live)
        if collection is None:
            raise AdapterError(f"alias {self.index!r} points at missing collection {live!r}")
        return collection

    def _nested_matches(self, collection: Mapping[str, Any]) -> bool:
        """Whether the collection's ``enable_nested_fields`` is what the schema needs."""
        return bool(collection.get("enable_nested_fields")) == self._nested

    def _version_of(self, collection: str) -> int:
        """Return the schema version in a collection name this adapter created."""
        match = re.match(rf"{re.escape(self.index)}_v(\d+)_[A-Za-z0-9_-]+\Z", collection)
        if match is None:
            raise AdapterError(f"alias {self.index!r} points at {collection!r}, which openedx-search did not create")
        return int(match.group(1))

    def _serialize(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """Add the hidden fields and render datetime fields as whole POSIX seconds."""
        datetimes = frozenset(field.name for field in self.schema.fields if field.type is FieldType.DATETIME)
        prepared = _prepare(document, "", datetimes, self._exact_fields())
        prepared[INDEX_FIELD] = _digest(self.index)
        return prepared

    def _name(self, target: RebuildTarget | None) -> str:
        """Return the collection or alias a write goes to."""
        return target.name if target is not None else self.index

    def _live_collection(self) -> str | None:
        """
        Return the collection the alias points at, or ``None`` without an alias.

        A collection named like the index blocks the alias: Typesense refuses
        an alias whose name an existing collection already uses.
        """
        try:
            alias = self._transport.request("GET", f"/aliases/{_quote(self.index)}")
        except TransportError as error:
            if not error.not_found:
                raise
            if self._collection(self.index) is not None:
                raise AdapterError(
                    f"collection {self.index!r} exists without an alias; it was not created by openedx-search"
                ) from None
            return None
        name = alias.get("collection_name") if isinstance(alias, Mapping) else None
        if not isinstance(name, str) or not name:
            raise AdapterError("Typesense returned an invalid alias")
        return name

    def _alias_targets(self) -> set[str]:
        """Return the collections every alias on the server points at."""
        response = self._transport.request("GET", "/aliases")
        aliases = response.get("aliases") if isinstance(response, Mapping) else None
        if not isinstance(aliases, list):
            raise AdapterError("Typesense returned an invalid alias list")
        return {
            entry["collection_name"]
            for entry in aliases
            if isinstance(entry, Mapping) and isinstance(entry.get("collection_name"), str)
        }

    def _collection(self, name: str) -> Mapping[str, Any] | None:
        """Return the collection description, or ``None`` when it does not exist."""
        try:
            collection = self._transport.request("GET", f"/collections/{_quote(name)}")
        except TransportError as error:
            if error.not_found:
                return None
            raise
        if not isinstance(collection, Mapping):
            raise AdapterError("Typesense returned an invalid collection description")
        return collection

    def _collection_names(self) -> list[str]:
        """List every collection name."""
        collections = self._transport.request("GET", "/collections?exclude_fields=fields")
        if not isinstance(collections, list):
            raise AdapterError("Typesense returned an invalid collection list")
        return [
            entry["name"] for entry in collections if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        ]

    def _create_collection(self, name: str) -> None:
        """Create a collection from the declared schema."""
        self._transport.request("POST", "/collections", body=self.collection_schema(name))

    def _point_alias(self, name: str) -> None:
        """Create or repoint the alias for the logical index."""
        self._transport.request(
            "PUT",
            f"/aliases/{_quote(self.index)}",
            body={"collection_name": name},
        )

    def _delete_collection(self, name: str, *, missing_ok: bool = False) -> None:
        """Delete a collection."""
        try:
            self._transport.request("DELETE", f"/collections/{_quote(name)}")
        except TransportError as error:
            if not (missing_ok and error.not_found):
                raise


def register() -> None:
    """Make the Typesense adapter the factory for its engine."""
    register_adapter("typesense", TypesenseAdapter, replace=True)


def replace_changed(result: ReconcileResult, *, created: bool = False) -> ReconcileResult:
    """Return ``result`` marked as changed."""
    return ReconcileResult(
        index=result.index,
        version=result.version,
        changed=True,
        created=created,
    )


def _field(
    name: str,
    field_type: str,
    *,
    index: bool = True,
    optional: bool = True,
    facet: bool = False,
    sort: bool = False,
    store: bool = True,
) -> dict[str, Any]:
    """Build one collection field with every attribute reconcile compares."""
    return {
        "name": name,
        "type": field_type,
        "index": index,
        "optional": optional,
        "facet": facet,
        "sort": sort,
        "store": store,
    }


def _quote(name: str) -> str:
    """Quote a collection or alias name for a URL path."""
    return quote(name, safe="")


def _digest(value: str) -> str:
    """Return the SHA-256 hex digest that stands in for a string in a filter."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _literal(value: FilterValue) -> str:
    """
    Render one filter value in Typesense syntax.

    Strings are backtick-quoted so commas, parentheses and operators inside a
    value stay literal. Typesense has no escape for a backtick itself, and one
    inside a value silently matches a different value, so it is refused.
    Numbers and booleans must not be quoted.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return str(int(value.timestamp()))
    if isinstance(value, (int, float)):
        return repr(value)
    if "`" in value:
        raise AdapterError("Typesense cannot filter on a value containing a backtick")
    return f"`{value}`"


def _check_import(results: list[object], expected: int) -> None:
    """Raise ``WriteFailed`` unless every document in the batch was imported."""
    if len(results) != expected:
        raise AdapterError(f"Typesense returned {len(results)} import results for {expected} documents")
    failed = [
        (position, result.get("code") if isinstance(result, Mapping) else None)
        for position, result in enumerate(results)
        if not (isinstance(result, Mapping) and result.get("success") is True)
    ]
    if failed:
        # Positions and status codes only: a failed result line can echo the
        # document, which must not reach a log.
        details = ", ".join(f"{position} (HTTP {code})" for position, code in failed)
        raise WriteFailed(f"Typesense rejected {len(failed)} of {expected} documents at positions {details}")


def _prepare(value: Any, path: str, datetimes: frozenset[str], exact: frozenset[str]) -> Any:
    """Copy ``value`` with whole-second datetimes and a digest beside each exact field."""
    if isinstance(value, Mapping):
        prepared = {}
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            prepared[key] = _prepare(item, child, datetimes, exact)
            if child in exact:
                prepared[key + EXACT_SUFFIX] = (
                    [_digest(entry) for entry in item] if isinstance(item, (list, tuple)) else _digest(item)
                )
        return prepared
    if isinstance(value, (list, tuple)):
        return [_prepare(item, path, datetimes, exact) for item in value]
    if path in datetimes:
        if isinstance(value, datetime):
            return int(value.timestamp())
        return int(value)
    return value


def _now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


def _scoped_key(parent_key: str, parameters: Mapping[str, Any]) -> str:
    """
    Derive a Typesense scoped search key.

    The key is ``base64(base64(HMAC-SHA256(parent, params)) + parent[:4] + params)``;
    Typesense finds the parent by its four-character prefix and recomputes the
    digest, so no request is needed. The parameters are serialized the way the
    official client does, so the key is byte-identical to its output.
    """
    embedded = json.dumps(parameters)
    digest = base64.b64encode(hmac.new(parent_key.encode(), embedded.encode(), hashlib.sha256).digest()).decode()
    return base64.b64encode(f"{digest}{parent_key[:4]}{embedded}".encode()).decode()
