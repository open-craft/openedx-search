"""
Engine-neutral search schema model for openedx-search.

This module defines the declaration described in ADR 0002: one ``IndexSchema``
per use case. It is plain Python (no Django, no engine client), so it can be
imported from application code, management commands and tests.

Only the surface the current consumers use is modelled: document fields,
searchable order, filterable, facetable and sortable capabilities. Engine-specific
settings such as typo tolerance, synonyms, tokenization, vectors and replicas are
deliberately absent; add them when a consumer needs them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import blake2b, sha256

__all__ = [
    "DOCUMENT_ID_PATTERN",
    "FINGERPRINT_VERSION",
    "MAX_DOCUMENT_ID_BYTES",
    "Capabilities",
    "Field",
    "FieldType",
    "IndexSchema",
    "SchemaError",
    "Searchable",
    "declaration_changes",
    "document_id_from_key",
    "validate_document_id",
]

# Format version of the canonical declaration that fingerprints hash. Bump it
# when the canonical form changes, so rows written by an older format are
# treated as unknown and reseeded instead of as altered declarations.
FINGERPRINT_VERSION = 1

INDEX_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\Z")
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\Z")
USE_CASE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\Z")
DOCUMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\Z")

# Meilisearch limits primary key values to 511 bytes and filterable values to
# 468. ``id`` may be filterable, so 468 is the limit that matters.
MAX_DOCUMENT_ID_BYTES = 468
_DIGEST_HEX_LENGTH = 16
_MAX_SLUG_LENGTH = MAX_DOCUMENT_ID_BYTES - _DIGEST_HEX_LENGTH - 1


def document_id_from_key(key: str) -> str:
    """
    Return an engine-safe document id derived from a consumer key.

    The slug keeps the id readable up to the engine limit; the hash suffix keeps
    it unique when two keys slug to the same value or share a truncated slug.
    The result matches ``DOCUMENT_ID_PATTERN`` and fits
    ``MAX_DOCUMENT_ID_BYTES``.
    """
    if not isinstance(key, str):
        raise TypeError("key must be a string")
    if not key:
        raise ValueError("key must be a non-empty string")
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
    slug = slug[:_MAX_SLUG_LENGTH].rstrip("-")
    suffix = blake2b(key.encode(), digest_size=8, usedforsecurity=False).hexdigest()
    return f"{slug}-{suffix}" if slug else suffix


def validate_document_id(value: object) -> str:
    """Return ``value`` when it is an engine-safe id, or raise ``ValueError``."""
    if not isinstance(value, str):
        raise TypeError("document id must be a string")
    if not DOCUMENT_ID_PATTERN.match(value):
        raise ValueError(f"invalid document id {value!r}")
    if len(value) > MAX_DOCUMENT_ID_BYTES:
        raise ValueError(f"document id is {len(value)} bytes; maximum is {MAX_DOCUMENT_ID_BYTES}")
    return value


class SchemaError(ValueError):
    """A schema or one of its parts is invalid."""


class FieldType(StrEnum):
    """Document field types shared by the current consumers."""

    STRING = "string"
    INT32 = "int32"
    INT64 = "int64"
    FLOAT = "float"
    BOOL = "bool"
    DATETIME = "datetime"
    OBJECT = "object"


def _require(condition: bool, message: str) -> None:
    """Raise ``SchemaError`` when ``condition`` is false."""
    if not condition:
        raise SchemaError(message)


def _enum(enum_type, value, label: str):
    """Coerce ``value`` to ``enum_type``, raising ``SchemaError`` if invalid."""
    try:
        return enum_type(value)
    except ValueError as exc:
        raise SchemaError(f"invalid {label}: {value!r}") from exc


def _validate_field_name(name: str) -> None:
    """Reject field names that the engines cannot address safely."""
    _require(isinstance(name, str) and bool(name), "field name must be a non-empty string")
    _require(
        not name.startswith(".") and not name.endswith(".") and ".." not in name,
        f"invalid field path {name!r}",
    )
    _require(bool(FIELD_NAME_PATTERN.match(name)), f"invalid field name {name!r}")


@dataclass(frozen=True)
class Searchable:
    """
    Searchable configuration for a field.

    ``order`` is the field's position in the attribute ranking order: lower is
    more important. Meilisearch stores it as an index setting, and Typesense
    receives it per query through ``query_by`` and ``query_by_weights``.
    """

    order: int | None = None

    def __post_init__(self) -> None:
        """Validate the ranking position."""
        if self.order is not None:
            _require(self.order >= 1, "searchable order must be >= 1")


@dataclass(frozen=True)
class Capabilities:
    """
    Cross-engine capability flags for one field.

    ``facetable`` implies ``filterable`` in every supported engine, so setting
    it also sets ``filterable``.
    """

    searchable: bool | Searchable = False
    filterable: bool = False
    facetable: bool = False
    sortable: bool = False

    def __post_init__(self) -> None:
        """Validate the flag types and normalize facetability."""
        _require(
            isinstance(self.searchable, (bool, Searchable)),
            "searchable must be a bool or Searchable",
        )
        if self.facetable and not self.filterable:
            object.__setattr__(self, "filterable", True)


@dataclass(frozen=True)
class Field:
    """
    A document field.

    Nested fields use dot paths (``tags.level0``), which is how all supported
    engines address them. ``additional_properties`` marks a free-form object
    whose keys are not declared individually and whose values must be strings.
    ``required`` marks a field every
    document must provide; the Typesense renderer emits ``optional: false``.
    ``searchable`` is limited to string fields and objects; an array field
    cannot be sortable.
    """

    name: str
    type: FieldType | str = FieldType.STRING
    array: bool = False
    additional_properties: bool = False
    required: bool = False
    capabilities: Capabilities = field(default_factory=Capabilities)

    def __post_init__(self) -> None:
        """Validate and normalize the field."""
        field_type = _enum(FieldType, self.type, "field type")
        object.__setattr__(self, "type", field_type)

        _validate_field_name(self.name)
        _require(
            isinstance(self.capabilities, Capabilities),
            "capabilities must be a Capabilities instance",
        )
        if self.additional_properties:
            _require(field_type is FieldType.OBJECT, "additional_properties requires an object field")
        if self.capabilities.searchable:
            _require(
                field_type in (FieldType.STRING, FieldType.OBJECT),
                f"searchable field {self.name!r} must be a string or object",
            )
        if self.capabilities.sortable:
            _require(field_type is not FieldType.OBJECT, f"object field {self.name!r} cannot be sortable")
            _require(not self.array, f"array field {self.name!r} cannot be sortable")


def _validate_id(schema_fields_by_name: dict[str, Field]) -> None:
    """Require the fixed string id field."""
    id_field = schema_fields_by_name.get("id")
    _require(id_field is not None, "a schema must declare the required string field 'id'")
    _require(id_field.type is FieldType.STRING, "field 'id' must be a string")
    _require(id_field.required, "field 'id' must be required")
    _require(not id_field.array, "field 'id' cannot be an array")
    _require(not id_field.capabilities.searchable, "field 'id' cannot be searchable")
    _require(not id_field.capabilities.facetable, "field 'id' cannot be facetable")
    _require(not id_field.capabilities.sortable, "field 'id' cannot be sortable")


def _validate_parent_paths(schema_fields_by_name: dict[str, Field]) -> None:
    """Require a declared object parent for every nested field path."""
    for name in schema_fields_by_name:
        if "." not in name:
            continue
        parent_name = name.rsplit(".", 1)[0]
        parent = schema_fields_by_name.get(parent_name)
        _require(parent is not None, f"field {name!r} has no declared parent {parent_name!r}")
        _require(parent.type is FieldType.OBJECT, f"parent field {parent_name!r} must be an object")


def _validate_required_children(schema_fields_by_name: dict[str, Field]) -> None:
    """Require every ancestor of a required field to be required too."""
    for name, entry in schema_fields_by_name.items():
        if not entry.required:
            continue
        parent_name = name.rsplit(".", 1)[0] if "." in name else None
        while parent_name is not None:
            parent = schema_fields_by_name[parent_name]
            _require(
                parent.required,
                f"field {name!r} is required but parent {parent_name!r} is optional",
            )
            parent_name = parent_name.rsplit(".", 1)[0] if "." in parent_name else None


def _validate_array_object_children(schema_fields_by_name: dict[str, Field]) -> None:
    """Require a field inside an object array to be an array itself."""
    for name, entry in schema_fields_by_name.items():
        parent_name = name.rsplit(".", 1)[0] if "." in name else None
        while parent_name is not None:
            parent = schema_fields_by_name[parent_name]
            if parent.type is FieldType.OBJECT and parent.array:
                _require(
                    entry.array,
                    f"field {name!r} is inside object array {parent_name!r} and must be an array",
                )
                break
            parent_name = parent_name.rsplit(".", 1)[0] if "." in parent_name else None


def _validate_searchable_objects(schema_fields_by_name: dict[str, Field]) -> None:
    """Reject searchable objects whose declared leaves are not strings."""
    for entry in schema_fields_by_name.values():
        if entry.type is not FieldType.OBJECT or not entry.capabilities.searchable:
            continue
        prefix = entry.name + "."
        for child_name, child in schema_fields_by_name.items():
            if not child_name.startswith(prefix):
                continue
            if any(other_name.startswith(child_name + ".") for other_name in schema_fields_by_name):
                continue
            _require(
                child.type is FieldType.STRING,
                f"searchable object {entry.name!r} has non-string leaf {child_name!r}",
            )


@dataclass(frozen=True)
class IndexSchema:
    """
    A complete, engine-neutral index declaration.

    ``name`` identifies the schema, not necessarily the index it is mounted
    under: a use-case registration carries the logical index name, which lets
    two registrations share one schema. The primary key is the required string
    field ``id``.
    """

    name: str
    version: int = 1
    fields: tuple[Field, ...] = ()

    def __post_init__(self) -> None:
        """Validate cross-field invariants and freeze the field tuple."""
        _require(bool(INDEX_NAME_PATTERN.match(self.name)), f"invalid schema name {self.name!r}")
        _require(self.version >= 1, "schema version must be >= 1")
        _require(
            not isinstance(self.fields, (str, bytes)),
            "fields must be a sequence of Field, not a string",
        )

        fields = tuple(self.fields)
        _require(bool(fields), "a schema needs at least one field")
        for entry in fields:
            _require(isinstance(entry, Field), "fields must be Field instances")
        object.__setattr__(self, "fields", fields)

        schema_fields_by_name: dict[str, Field] = {}
        for entry in fields:
            _require(entry.name not in schema_fields_by_name, f"duplicate field name {entry.name!r}")
            schema_fields_by_name[entry.name] = entry

        _validate_id(schema_fields_by_name)
        _validate_parent_paths(schema_fields_by_name)
        _validate_required_children(schema_fields_by_name)
        _validate_array_object_children(schema_fields_by_name)
        _validate_searchable_objects(schema_fields_by_name)

    def field(self, name: str) -> Field:
        """
        Return the field with this exact name.

        Raises ``KeyError`` when the field is not declared.
        """
        for entry in self.fields:
            if entry.name == name:
                return entry
        raise KeyError(name)

    def canonical_declaration(self) -> str:
        """
        Return the canonical JSON of the declaration, excluding ``version``.

        The payload covers the schema name and every declared field, including
        its type, array, required and free-form object flags, and capabilities
        including the searchable order. Semantically equal capabilities encode
        the same way: ``searchable=True`` and ``Searchable(order=None)`` both
        mean searchable with no explicit order. ``version`` is excluded on
        purpose: bumping it with the same content is a deliberate migration,
        while a changed digest at the same version is an edit to classify.
        """
        fields = []
        for entry in self.fields:
            searchable = entry.capabilities.searchable
            if isinstance(searchable, Searchable):
                searchable_payload = {"enabled": True, "order": searchable.order}
            else:
                searchable_payload = {"enabled": bool(searchable), "order": None}
            fields.append({
                "name": entry.name,
                "type": entry.type.value,
                "array": entry.array,
                "additional_properties": entry.additional_properties,
                "required": entry.required,
                "capabilities": {
                    "searchable": searchable_payload,
                    "filterable": entry.capabilities.filterable,
                    "facetable": entry.capabilities.facetable,
                    "sortable": entry.capabilities.sortable,
                },
            })
        payload = {"name": self.name, "fields": fields}
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def fingerprint(self) -> str:
        """Return the SHA-256 digest of :meth:`canonical_declaration`."""
        return sha256(self.canonical_declaration().encode(), usedforsecurity=False).hexdigest()


def declaration_changes(previous: str, current: str) -> tuple[str, ...]:
    """
    Return the incompatible differences between two canonical declarations.

    An empty result means the current declaration stays document-compatible with
    the previous one: it may add optional fields or change capabilities, which
    affect only index settings. Removing a field, changing an existing field's
    type, array, required or free-form object flag, or adding a required field
    needs a schema version bump and a rebuild.

    Callers pass the canonical JSON produced by
    :meth:`IndexSchema.canonical_declaration`. Raises ``ValueError`` when a
    declaration is not readable.
    """
    old = json.loads(previous)
    new = json.loads(current)
    if not isinstance(old, dict) or not isinstance(new, dict):
        raise ValueError("a declaration must be a JSON object")
    old_fields = _declared_fields(old)
    new_fields = _declared_fields(new)
    changes = []
    for name in sorted(old_fields):
        before = old_fields[name]
        after = new_fields.get(name)
        if after is None:
            changes.append(f"field {name!r} was removed")
            continue
        for attribute in ("type", "array", "required", "additional_properties"):
            if before.get(attribute) != after.get(attribute):
                changes.append(
                    f"field {name!r} {attribute} changed from {before.get(attribute)!r} to {after.get(attribute)!r}"
                )
    for name in sorted(new_fields):
        if name not in old_fields and new_fields[name].get("required"):
            changes.append(f"field {name!r} is new and required")
    return tuple(changes)


def _declared_fields(declaration: dict) -> dict[str, dict]:
    """Index a canonical declaration's fields by name."""
    fields = declaration.get("fields")
    if not isinstance(fields, list):
        raise ValueError("a declaration must have a fields list")
    by_name = {}
    for entry in fields:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError("a declaration field must be an object with a name")
        by_name[entry["name"]] = entry
    return by_name
