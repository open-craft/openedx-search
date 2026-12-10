"""Database models for openedx_search."""

from django.db import models


class SearchIndexState(models.Model):
    """
    The schema version and fingerprint last applied to an index.

    One row per use case and backend. The authored ``IndexSchema`` stays in
    code; this row only records what the library applied to the engine, so a
    deploy can tell whether the live index serves the version its registration
    declares and whether a declaration was edited without a version bump.

    The row is written when an index is created, when a rebuild commits and
    when a compatible declaration change is applied in place. A settings-only
    reconcile refreshes ``reconciled_at`` alone. ``declaration`` holds the
    canonical JSON that ``fingerprint`` hashes, which lets a deploy tell an
    in-place-compatible edit from one that needs a version bump and rebuild.
    """

    use_case = models.CharField(max_length=255)
    backend = models.CharField(max_length=120)
    index = models.CharField(max_length=255)
    version = models.PositiveIntegerField()
    fingerprint_version = models.PositiveSmallIntegerField(default=1)
    fingerprint = models.CharField(max_length=64)
    declaration = models.TextField()
    reconciled_at = models.DateTimeField()

    class Meta:
        """Keep one row per use case and backend."""

        constraints = [
            models.UniqueConstraint(
                fields=("use_case", "backend"),
                name="openedx_search_unique_index_state",
            ),
        ]

    def __str__(self) -> str:
        """Return the use case, backend and applied version."""
        return f"{self.use_case} on {self.backend}: version {self.version}"
