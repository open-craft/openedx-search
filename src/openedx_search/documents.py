"""
Document validation against an ``IndexSchema``.

ADR 0002: the library validates every document before it reaches an adapter, so
both engines accept and reject the same documents. A violation raises
``DocumentError`` naming the document id, the field and the reason.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .schema import Field, FieldType, IndexSchema, validate_document_id

__all__ = [
    "DocumentError",
    "validate_document",
    "validate_documents",
    "validate_partial_document",
    "validate_partial_documents",
]

# Signed ranges of the declared integer types. A Python int is unbounded, but
# the engines narrow or reject out-of-range values differently, so the library
# rejects them before either engine sees them.
_INTEGER_RANGES: dict[FieldType, tuple[int, int]] = {
    FieldType.INT32: (-(2**31), 2**31 - 1),
    FieldType.INT64: (-(2**63), 2**63 - 1),
}


class DocumentError(ValueError):
    """A document does not match its schema."""


def validate_documents(schema: IndexSchema, documents: Sequence[Mapping[str, Any]]) -> None:
    """Validate every document in one bounded batch."""
    for document in documents:
        validate_document(schema, document)


def validate_document(schema: IndexSchema, document: Mapping[str, Any]) -> None:
    """Validate one document against ``schema``."""
    if not isinstance(document, Mapping):
        raise DocumentError("a document must be a mapping")
    schema_fields_by_name = {field.name: field for field in schema.fields}
    try:
        _validate_object(schema_fields_by_name, document, prefix="")
    except DocumentError as exc:
        raise DocumentError(f"{_label(document)}: {exc}") from exc


def validate_partial_documents(schema: IndexSchema, documents: Sequence[Mapping[str, Any]]) -> None:
    """Validate every partial document in one bounded batch."""
    for document in documents:
        validate_partial_document(schema, document)


def validate_partial_document(schema: IndexSchema, document: Mapping[str, Any]) -> None:
    """
    Validate one partial document: ``id`` plus only the changed fields.

    A top-level required field may be omitted because the stored document
    already has it. A field that is present is validated in full; an object
    replaces the stored object rather than deep-merging, so its required
    children are still required.
    """
    if not isinstance(document, Mapping):
        raise DocumentError("a document must be a mapping")
    schema_fields_by_name = {field.name: field for field in schema.fields}
    try:
        if "id" not in document:
            raise DocumentError("required field 'id' is missing")
        _validate_object(schema_fields_by_name, document, prefix="", require_required=False)
    except DocumentError as exc:
        raise DocumentError(f"{_label(document)}: {exc}") from exc


def _label(document: Mapping[str, Any]) -> str:
    """
    Get a human readable label for a document, including its ID string if available.

    e.g. ``document 'doc-1'`` or ``document`` (if no ID available)
    """
    doc_id = document.get("id")
    if isinstance(doc_id, str) and doc_id:
        return f"document {doc_id!r}"
    return "document"


def _validate_object(
    schema_fields_by_name: dict[str, Field],
    obj: Mapping[str, Any],
    *,
    prefix: str,
    require_required: bool = True,
) -> None:
    """Validate one object level, including required children and free-form keys."""
    parent_name = prefix[:-1] if prefix else None
    parent = schema_fields_by_name.get(parent_name) if parent_name else None
    free_form = bool(parent and parent.additional_properties)
    # The schema forces every child of an object array to declare ``array=True``
    # because Typesense needs an array type there. A document still holds one
    # value per parent element, so such a child is validated as a single value.
    parent_is_object_array = bool(parent and parent.type is FieldType.OBJECT and parent.array)

    for key, value in obj.items():
        if not isinstance(key, str):
            raise DocumentError("field names must be strings")
        full_name = f"{prefix}{key}"
        if "." in key and not free_form:
            raise DocumentError(f"unknown field {full_name!r}")
        field = schema_fields_by_name.get(full_name)
        if field is None:
            if free_form:
                if not isinstance(value, str):
                    raise DocumentError(f"free-form field {full_name!r} must be a string")
                continue
            raise DocumentError(f"unknown field {full_name!r}")
        _validate_field(
            schema_fields_by_name,
            field,
            value,
            inside_object_array=parent_is_object_array,
        )

    if require_required:
        _validate_required(schema_fields_by_name, obj, prefix=prefix)
    if prefix == "":
        try:
            validate_document_id(obj.get("id"))
        except ValueError as exc:
            raise DocumentError(str(exc)) from exc


def _validate_required(
    schema_fields_by_name: dict[str, Field],
    obj: Mapping[str, Any],
    *,
    prefix: str,
) -> None:
    """Require the fields declared required at this object level."""
    parent_name = prefix[:-1] if prefix else None
    for name, field in schema_fields_by_name.items():
        if not field.required:
            continue
        field_parent = name.rsplit(".", 1)[0] if "." in name else None
        if field_parent != parent_name:
            continue
        if name[len(prefix) :] not in obj:
            raise DocumentError(f"required field {name!r} is missing")


def _validate_field(
    schema_fields_by_name: dict[str, Field],
    field: Field,
    value: Any,
    *,
    inside_object_array: bool,
) -> None:
    """
    Validate one field value.

    ``inside_object_array`` is true when the field's parent is an object array.
    The schema forces every child of an object array to declare ``array=True``
    because Typesense needs an array type there, but the document stores one
    value per parent element. Such a child is validated as a single value, not
    as a list.
    """
    if value is None:
        raise DocumentError(f"field {field.name!r} cannot be null")
    if field.type is FieldType.OBJECT:
        _validate_object_value(
            schema_fields_by_name,
            field,
            value,
            inside_object_array=inside_object_array,
        )
        return
    if field.array and not inside_object_array:
        for element in _as_array(field, value):
            _validate_scalar(field, element)
        return
    _validate_scalar(field, value)


def _validate_object_value(
    schema_fields_by_name: dict[str, Field],
    field: Field,
    value: Any,
    *,
    inside_object_array: bool,
) -> None:
    """Validate an object, an object array, or one object per parent element."""
    # A child of an object array declares ``array=True`` for Typesense, but the
    # document can hold one object per parent element. Accept that shape as well
    # as the explicit list.
    if inside_object_array and isinstance(value, Mapping):
        _validate_object(schema_fields_by_name, value, prefix=f"{field.name}.")
        return
    if field.array:
        for element in _as_array(field, value):
            if not isinstance(element, Mapping):
                raise DocumentError(f"field {field.name!r} must contain objects")
            _validate_object(schema_fields_by_name, element, prefix=f"{field.name}.")
        return
    if not isinstance(value, Mapping):
        raise DocumentError(f"field {field.name!r} must be an object")
    _validate_object(schema_fields_by_name, value, prefix=f"{field.name}.")


def _as_array(field: Field, value: Any) -> Sequence[Any]:
    """Require a list or tuple, not a string or bytes."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise DocumentError(f"field {field.name!r} must be an array")
    return value


def _validate_scalar(field: Field, value: Any) -> None:
    """Validate one value against the field's base type and integer range."""
    if value is None:
        raise DocumentError(f"field {field.name!r} cannot be null")
    if not _matches_type(field.type, value):
        raise DocumentError(f"field {field.name!r} must be {_type_name(field.type)}")
    integer_range = _INTEGER_RANGES.get(field.type)
    if integer_range is not None and not integer_range[0] <= value <= integer_range[1]:
        raise DocumentError(f"field {field.name!r} must be between {integer_range[0]} and {integer_range[1]}")


def _matches_type(field_type: FieldType, value: Any) -> bool:
    """Return whether a scalar value matches a field type."""
    if field_type is FieldType.STRING:
        return isinstance(value, str)
    if field_type in (FieldType.INT32, FieldType.INT64):
        return isinstance(value, int) and not isinstance(value, bool)
    if field_type is FieldType.FLOAT:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field_type is FieldType.BOOL:
        return isinstance(value, bool)
    if field_type is FieldType.DATETIME:
        if isinstance(value, datetime):
            return value.tzinfo is not None and value.utcoffset() is not None
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False  # pragma: no cover - objects are handled before the scalar check


def _type_name(field_type: FieldType) -> str:
    """Describe a field type in an error message."""
    if field_type is FieldType.DATETIME:
        return "a timezone-aware datetime or POSIX seconds"
    if field_type is FieldType.FLOAT:
        return "a number"
    if field_type in (FieldType.INT32, FieldType.INT64):
        return "an integer"
    if field_type is FieldType.BOOL:
        return "a boolean"
    return f"a {field_type.value}"
