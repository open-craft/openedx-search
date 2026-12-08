0004 Studio Search Credentials and Access Filters
#################################################

Status
******

**Proposed** (draft; not final)

This draft comes from work in progress on issues `#11`_ and `#12`_.

1. The problem
**************

Studio issues Meilisearch tokens directly today. The goal is to have
``openedx-search`` issue scoped credentials for different search engines,
without changing who can see what.

An author who staffs one course opens Studio search. They should find content in
that course, and they should not be able to discover private content in courses
and content libraries they have no access to.

The browser queries the search engine directly, so the CMS session does not
limit what those requests return. Handing the browser a key that can write, or
that can search everything, gives it more authority than the author needs. The
engine has to know who may see what.

2. What the credential is
*************************

An access id
    A small integer that stands for one course or one content library in the
    search index. Documents carry the id of the context they belong to.

A scoped search credential
    What the browser receives: the public engine URL, the name of one index and
    a key that can only search that index and only returns documents matching
    the visibility filter carried in it. It expires.

The parent key
    The server-side key a credential is derived from. It stays on the server.

3. Why this comes up now
************************

Studio's content search issues Meilisearch tenant tokens itself. ADR 0002 moves
that to ``mint_credential(use_case, scope, expires_in)`` in ``openedx-search``, so any
engine adapter can serve it, and leaves the consumer to decide how many
credentials a response carries, what the scope holds and how long one lives.

Who may see what stays with Studio either way: those permissions belong to the
platform, not to ``openedx-search``.

4. Proposed fix
***************

Studio decides visibility and reuses the compact ``SearchAccess`` mapping it already
keeps. For each index it builds a scope, and ``openedx-search`` mints one
expiring, read-only credential per index. The engine applies that scope on every request.

::

    CMS            decides who may see what -> scope for the course index,
                                                scope for the library index
    openedx-search mints per index          -> {public URL, index, scoped key}
    browser        searches the engine with that key
    engine         returns only documents matching the scope

5. Specifications
*****************

5.1 Mapping and indexing
========================

The mapping from a context key to a small integer stays in ``edx-platform``
with ``content/search`` (``SearchAccess``), because it is a projection of
platform permissions and ``openedx-search`` knows nothing about users, orgs or
context keys. The table holds a numeric id and a context key, with no role or
ownership attached.

The index stores that id on each document next to the org short name, as
``access_id``. A document needs its row before it is indexed, so the write path
creates the row first, as it does today.

5.2 Scope per index
===================

::

    per index:
      ids   = SearchAccess ids for the user     (most recently assigned first, capped)
      orgs  = orgs covered by the user's roles  (capped)
      scope = org IN [orgs] OR access_id IN [ids]

The two terms are alternatives: an org-wide role needs the org term, and
per-course grants need the ids. The org names come from roles the platform
already computes, both legacy course and content library roles and authz grants.

Minting checks that every field the scope uses is filterable in the registered
schema.

5.3 All, some, or nothing
=========================

::

    per index:
      may search the whole index -> mint with an empty scope   (whole index)
      has grants                 -> mint with the scope above  (orgs OR ids)
      neither                    -> no credential; CMS omits it

A rule that names an index with no filter allows every document in it, so an
empty scope is reserved for global staff, a platform-wide ``course-v1:*`` grant or
an all-libraries ``lib:*`` grant. Studio makes that check; ``openedx-search``
cannot, and both cases look identical to it.

5.4 Request, response and key boundary
======================================

``mint_credential(use_case, scope, expires_in)`` returns a ``SearchCredential`` holding
the public engine URL, the physical index name and the scoped search key. The
key is derived from the backend's search-only parent key (``search_api_key``),
which is not part of the return value.

Studio asks for two credentials, one per index, and the CMS response carries
both, each with its own URL, index name and key. The browser can search the
index it was given, cannot write and cannot mint another credential, and queries
the engine directly rather than through the CMS, per ADR 0001 Decision 7.

Today ``content/search`` does this in one step: it builds a filter per index from
legacy roles and authz grants and derives a single Meilisearch tenant token
covering both indexes, with an expiry seven days ahead.

5.5 Lifetime and size
=====================

The frontend refreshes about hourly while the user is active, which makes expiry
failures in an open session less likely without removing them. A refresh does
not revoke the token it replaces: the old one keeps working until the engine
expires it, so with today's seven-day lifetime a user whose access is reduced
can keep searching the older scope for up to seven days.

The filter travels inside the token, so Studio includes up to 1000 org names and
up to 1000 access ids per index (``MAX_ORGS_IN_FILTER`` and
``MAX_ACCESS_IDS_IN_FILTER``). When a user has more access ids, it keeps the
most recently assigned ones. Descending id is only a proxy for recency: it does
not mean recently accessed courses or recently created content.

Consequences
************

* Permission logic stays in ``edx-platform``, and ``openedx-search`` keeps its
  small, engine-neutral surface.
* Two credentials are two local computations: Meilisearch derives a tenant token
  as an HMAC over the parent key, with no engine call.
* Studio's documents keep ``access_id`` and the filter shape, so the change is in
  minting rather than indexing.

Open Questions
**************

* **Exact lifetime.** Seven days ships today. The value has to balance the
  reduced-access window against refresh traffic.
* **Byte budget and overflow.** The budget, measured on both engines, and the
  behaviour when a user's grants exceed it are unsettled. Truncation must be
  explicit, deterministic and logged, and must never widen the filter to the
  whole index. Nothing has measured today's 1000 against that limit.
* **Frontend rollout.** How long the single-token response keeps working
  alongside the two-credential one, and which MFE release switches, are
  undecided.
* **Verification on a real engine.** Filter size, token size and expired-key
  behaviour need checking against Meilisearch and Typesense, not estimation
  (ADR 0001 Decision 10).

Alternatives Considered
***********************

.. list-table::
   :header-rows: 1
   :widths: 20 12 68

   * - Option
     - Filter bytes
     - Problem
   * - Full context keys as filter values
     - ~8.4KB
     - It is the least code and the largest filter, leaving little room under a token limit for a user with more grants.
   * - ``SearchAccess`` ids (proposed)
     - ~2KB
     - One more table to maintain, and the row has to exist before a document is indexed.
   * - Catalog ``CourseRun`` ids for courses
     - ~2KB
     - Content libraries still need ``SearchAccess``: the catalog has no library model and no permissions. A course with no catalog row disappears from search, and the prototype dropped one. The ids are a new namespace, so the index is reindexed and minting switched in the same migration, never mixed.

The filter bytes come from a synthetic run with 120 course grants and 120
library grants. They are not a real token or header limit and say nothing about
how either engine treats a large filter. They are enough to rule out full keys
for a user with many grants.

A document indexed before its ``SearchAccess`` row exists has no id to filter
on, so the write path creates the row first, as
``_meili_access_id_from_context_key`` does today.

References
**********

.. _#11: https://github.com/openedx/openedx-search/issues/11
.. _#12: https://github.com/openedx/openedx-search/issues/12

* Issue ``openedx/openedx-search#11``, ADR for access ids or another way to
  grant restricted tenant tokens to end users -
  https://github.com/openedx/openedx-search/issues/11
* Issue ``openedx/openedx-search#12``, Python API to get a restricted tenant
  token - https://github.com/openedx/openedx-search/issues/12
* ADR 0001, "Purpose of This Repo" -
  ``docs/decisions/0001-purpose-of-this-repo.rst``
* ADR 0002, "Use-Case Schema Declarations and Adapter Contract" -
  ``docs/decisions/0002-schema-declarations-and-adapter-contract.rst``
* ``content/search`` ADR 0001, "Studio Content Search Powered by Meilisearch" -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/docs/decisions/0001-meilisearch.rst
* ``content/search`` ADR 0002, "Separate Meilisearch Indexes for Course and
  Library Content" -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/docs/decisions/0002-separate-course-and-library-indexes.rst
* ``content/search`` models, API and documents -
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/models.py,
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/api.py,
  https://github.com/openedx/openedx-platform/blob/master/openedx/core/djangoapps/content/search/documents.py
* ``openedx_catalog.models.CourseRun`` (the alternative above) -
  https://github.com/openedx/openedx-core/blob/main/src/openedx_catalog/models/course_run.py
