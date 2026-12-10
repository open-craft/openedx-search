"""Read and write the applied state of each search index."""

from __future__ import annotations

from django.utils import timezone

from .config import BackendConfig
from .models import SearchIndexState
from .registry import UseCaseRegistration
from .schema import FINGERPRINT_VERSION

__all__ = ["applied_state", "record_applied", "touch_applied"]


def applied_state(
    registration: UseCaseRegistration,
    backend: BackendConfig,
) -> SearchIndexState | None:
    """Return the applied state for this use case, backend and logical index."""
    return SearchIndexState.objects.filter(
        use_case=registration.use_case,
        backend=backend.name,
        index=registration.index,
    ).first()


def record_applied(
    registration: UseCaseRegistration,
    backend: BackendConfig,
) -> None:
    """Record the registration's version and declaration as applied."""
    SearchIndexState.objects.update_or_create(
        use_case=registration.use_case,
        backend=backend.name,
        defaults={
            "index": registration.index,
            "version": registration.schema.version,
            "fingerprint_version": FINGERPRINT_VERSION,
            "fingerprint": registration.schema.fingerprint(),
            "declaration": registration.schema.canonical_declaration(),
            "reconciled_at": timezone.now(),
        },
    )


def touch_applied(
    registration: UseCaseRegistration,
    backend: BackendConfig,
) -> None:
    """
    Refresh the reconciliation time without changing version or fingerprint.

    A missing row stays missing: only a create, a rebuild commit or an explicit
    adoption records an applied version.
    """
    SearchIndexState.objects.filter(
        use_case=registration.use_case,
        backend=backend.name,
        index=registration.index,
    ).update(reconciled_at=timezone.now())
