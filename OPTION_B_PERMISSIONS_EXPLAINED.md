# Option B permissions explained — what they are, how they work, and why they matter

**Purpose:** explain the permission concern in [Option B — Separate full-text index](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md) in plain language, using the CDS-RDM repository as the source. This document describes the current RDM permission path and the proposed full-text design separately. Option B is a prototype proposal; the full-text index, query service, and authorization join described here are not implemented in the repository today.

## The short version

A permission answers a question such as: **“May this identity search for, read, or download this record/file right now?”** Invenio evaluates those questions through a permission policy. In normal record search, that policy is also translated into OpenSearch filters, so search results are restricted before they are returned.

Option B introduces a second, file-content index. A query sent directly to that index does **not** automatically pass through the normal RDM record search service or inherit its permission filter. That is the challenge. A matching phrase in a content document is not by itself permission to tell the caller that the document, its record, its file name, or its snippet exists.

The prototype plan therefore proposes two protections:

1. **Index only content that is public on both axes:** the record is publicly readable **and** that particular file is publicly downloadable. Do not store restricted text in this index.
2. **Reauthorize candidate record IDs on every search** through the regular RDM record service before returning records or fetching snippets. This covers current record visibility and catches, for example, a record that became restricted after its content document was indexed but before cleanup ran.

These checks solve different problems. A record may be readable while one of its files is restricted. Therefore, a record-level check alone is **not** a substitute for the file-level public-content gate. If a future design wants to search restricted-file text for authorized users, it needs a real per-file authorization check before returning any match details.

---

## 1. Permission in everyday terms

Imagine a repository has a report record and three files:

- the record metadata is public;
- `public-summary.pdf` is downloadable by anyone;
- `internal-annex.pdf` is restricted to a group;
- `embargoed-data.csv` becomes public on a future date.

The application must answer multiple, distinct questions:

| Question | Example operation |
|---|---|
| May I discover this record in search? | Search/list records |
| May I open this record's metadata page/API? | Read record |
| May I list or download its files? | Read/list files or get file content |
| May I download this particular file? | File-content operation, potentially affected by file access and embargo |
| May I see a full-text match from this file? | New operation Option B must define safely |

It is tempting to compress these into one “public/private” flag. That is unsafe: **record metadata visibility and individual file visibility can differ.** An indexed word from `internal-annex.pdf` is still disclosure even if the PDF itself cannot be downloaded.

A full-text hit can disclose more than the text snippet. Depending on the response, it can reveal:

- that a hidden record or file exists;
- a record identifier or title;
- a file name;
- that a particular phrase appears in the file;
- a snippet or highlighted passage;
- how many hidden documents matched, through totals, facets, or page counts.

That is why the security rule covers IDs, totals, snippets, and other response details—not only the eventual download button.

## 2. Who is the “identity” being checked?

Invenio request handling has an **identity** representing the caller. It may be anonymous or authenticated and can carry the caller's user, roles, group memberships, or other authorization needs. A permission policy evaluates the requested operation against that identity and the target record/context.

In plain terms:

```text
request + identity + operation + record/file context
                         │
                         ▼
                  permission policy
                         │
                  allow or deny
```

For anonymous users, the identity has public/anonymous needs. For a signed-in user, the identity can additionally carry user-specific or role/group needs. CDS has examples of roles and grants that can make access more specific than “everyone” versus “nobody”; see §5.

The search index is not the identity. It stores a projection of record information. The application is responsible for applying the current caller's access rules when using that projection to answer a request.

## 3. How normal RDM search permissions work today

### 3.1 Permission policy decides the allowed operations

CDS configures its record policy in `invenio.cfg`:

```python
RDM_PERMISSION_POLICY = CDSRDMRecordPermissionPolicy
```

The CDS policy extends Invenio's `RDMRecordPermissionPolicy`. The repository explicitly keeps different lists for record search, record read, and file operations (`site/cds_rdm/permissions.py`):

```python
can_read = RDMRecordPermissionPolicy.can_read + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
can_search = RDMRecordPermissionPolicy.can_search + [
    ArchiverRead(),
    InspireHarvester(),
]
can_read_files = RDMRecordPermissionPolicy.can_read_files + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
can_get_content_files = RDMRecordPermissionPolicy.can_get_content_files + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
```

The `RDMRecordPermissionPolicy.*` parts are inherited from the installed Invenio package. The lists shown are CDS's additions, not the complete upstream rules. The important design fact visible in this repository is that **search, metadata read, listing files, and getting file content are separate policy operations**. An implementation must not assume that passing one operation automatically grants all the others.

For example, the CDS additions include `CommitteeRefereeVersionGrant()` for reading records and files, but not in the additional `can_search` list above. That is an example of why it is important to use the actual operation needed rather than guessing that “has some access” means “all search and file operations are allowed.” The upstream inherited policy and runtime context determine the full effective result.

### 3.2 A policy can also become a search filter

For an individual record, Invenio can evaluate a permission and allow or deny the operation. For a search over many records, it cannot safely fetch every record and ask the policy one-by-one after returning the hits. Instead, the service turns the search permission into an OpenSearch query filter.

The repository's search analysis documents the normal path in `OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md` (based on the installed Invenio record service):

```python
default_filter = permission_filter(permission)
if extra_filter is not None:
    default_filter = default_filter & extra_filter

search = search_opts.search_cls(
    using=current_search_client,
    default_filter=default_filter,
    index=record_cls.index.search_alias,
)
```

Conceptually, the resulting OpenSearch request is:

```text
(user's text query)
AND (records allowed by this identity's search permission)
AND (published/latest/status filters)
```

The user's `q=` expression is the text-search part. It is not allowed to erase the separate permission filter. The filter also applies before OpenSearch calculates the visible result page and total for that normal search request.

The precise generated filter depends on the identity and the policy generators. The repository's runtime analysis records, for an anonymous search, a filter including public/restricted access logic, community scoping, latest-version, and published/deletion-state checks. Do not treat one captured DSL example as the complete rules for every user or every record.

### 3.3 Permission generators are reusable rule pieces

CDS's `site/cds_rdm/generators.py` defines generators used by those policies. A generator can describe needs for an individual permission check and, where supported, a query filter for search.

For example, the archiver role's search filter is broad only for identities that actually carry the matching role:

```python
class ArchiverRole(Generator):
    def needs(self, **kwargs):
        return [self.archiver_role]

    def query_filter(self, identity=None, **kwargs):
        for need in identity.provides:
            if need == self.archiver_role:
                return dsl.Q("match_all")
        else:
            return []
```

`ArchiverRead` supplies the `archiver-read-all` role. A CDS committee-referee grant has a different, version-scoped query filter. These examples show that permissions may depend on roles, record context, version, communities, or grants—not just a static `public` field.

### 3.4 Record search permissions do not automatically protect a second index

The normal filter is attached by the normal RDM record search service when it creates a search against the record index. If CDS code instead does this:

```python
# Conceptual only: direct query to a new content index
hits = current_search_client.search(
    index="cds-rdm-fulltext-files",
    body={"query": {"match": {"content": phrase}}},
)
```

that query is not magically wrapped in `permission_filter(permission)` for the RDM record service. The index can answer the query, but it does not know the caller's complete current RDM policy unless the application explicitly carries out the necessary authorization steps.

OpenSearch can have its own network and index-level security controls. Those are useful for ensuring that only the application/service can access the internal index. They do **not**, by themselves, implement CDS's per-identity record rules, file rules, community scopes, grants, or embargo behavior inside an application response. Keep end-user queries behind CDS's permission-aware service.

## 4. Record access versus file access

The distinction is central to full-text search:

```text
Can read record metadata?       ── not necessarily ──► Can download every file
Can download a file?             ── not necessarily ──► Can search its text via a new API
Can find a content match?        ── must not imply ──► Can read the file or record
```

The record index mapping analyzed in this repository has separate access-related fields, including:

- `access.record` — record-level visibility (`public` / `restricted`);
- `access.files` — file visibility, distinct from record visibility;
- `access.embargo.active`, `access.embargo.until`, and `access.embargo.reason` — embargo-related state;
- community identifiers used in access scoping.

These fields are useful for understanding indexed state, but an index field is not automatically the authoritative permission decision. The actual effective rules come from the installed Invenio version and service/policy behavior. Option B's plan explicitly says to verify the exact per-file access and embargo representation on the version targeted by the prototype.

### Why a public record can still have a private full-text file

Consider a public record with a restricted annex. If the annex is parsed and indexed, a query for a unique phrase in it can reveal that phrase, even when the download endpoint correctly denies the file. The record-level search filter may allow the public record; it cannot necessarily tell that a particular matching word came from a restricted file document.

Therefore, in the proposed v1, the content writer uses a stricter rule than the record search service alone:

> Store a file's extracted text only when both its record metadata and that specific file are currently public and not held behind an active embargo.

If effective file access cannot be determined confidently, fail closed: do not store/index the text. Do not “index everything and filter later” as a fallback.

## 5. CDS-specific rules that make this more than a public/private toggle

The custom policy adds several examples of nontrivial access:

- **Archiver access:** `ArchiverRead` is added to record read/search and file-read operations.
- **Committee referee access:** `CommitteeRefereeVersionGrant` is added to record and file-read operations, with a grant tied to a record version and eligible later versions. The generator's `needs(record=...)` checks grant origin/version context.
- **INSPIRE harvester access:** `InspireHarvester` is added to several record and file operations.
- **Community/curator behavior:** the upstream base policy and CDS's other generators use community roles and context-specific rules.

The relevant custom grant code in `site/cds_rdm/generators.py` checks a permission name and a version encoded in the grant origin. That is not equivalent to copying `access.record` into an OpenSearch document and filtering by it. A copied role/permission flag can become stale, and a generic content-index filter would have to correctly reproduce every relevant rule.

This is why the simplest v1 policy for Option B is deliberately **public content only**. It avoids trying to mirror every private role/grant policy in the new index. It does not replace query-time authorization: a public record can become restricted, be unpublished, or be deleted while a stale content document remains.

## 6. Option B's proposed authorization flow

The proposed content-search path in `FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md` has three phases. This is a design sketch, not existing executable code.

### Phase 1: ask the content index only for candidates

Search the content index for matching files, collapse multiple matching files to record candidates, and retain the matching `(record_id, file_key)` pair internally (for example, via the best matching file). Return only internal identifiers and scores to the next server-side phase. Do not return record/file identifiers, content, file names, highlights, or raw totals to the API/UI at this stage.

```text
phrase query → content index → candidate (record_id, score) list
```

The candidate list is not yet an authorized result list. It is just an internal list for the next step.

Why withhold details here? A candidate may have become restricted since the content document was last synchronized. If phase one immediately returned its title, ID, file name, snippet, or count, that response could leak information before the app checks the current permissions.

### Phase 2: ask the normal RDM record service which candidates this identity may read

The plan proposes resolving candidate IDs through the current record service. Conceptually:

```python
# Proposed flow from FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md; not implemented here.
candidates = content_search(phrase)  # ordered internal candidates; no text returned
candidate_ids = [candidate.record_id for candidate in candidates]

records = current_rdm_records_service.read_many(
    identity,
    candidate_ids,
    # exact arguments/result contract must be confirmed against the target version
)
```

Only IDs returned by the permission-aware record service are eligible to appear as record results. Preserve the content relevance ordering when combining the authorized records, because a bulk record read may not preserve the content index's ranking.

The exact `read_many` API shape and result ordering are version-sensitive and are marked for confirmation in the implementation plan. The important invariant is not a particular method signature; it is that each result is authorized for the **current request identity** through the regular record service.

### Phase 3: authorize the matched file, then fetch snippets

A record-level authorization result is not enough when the record has per-file access. Before returning any match-dependent details, establish that the **specific matched file** is still public/downloadable for this request (or otherwise authorized by a supported per-file policy check). Only then query for highlights and return a matched filename for that file.

```text
candidate record IDs
       │
       ├── current record-service authorization for this identity
       │
       └── current effective-access check for each matched file
                    │
                    └── only eligible (record_id, file_key) pairs
                                  │
                                  └── fetch + return escaped snippet
```

Do not fetch snippets first and discard unauthorized results afterwards. Filtering snippets after they have been serialized, logged, cached, counted, or included in an error/telemetry response is too late.

**Important gap to close in the prototype:** the existing Option B plan describes record-level `read_many` reauthorization and reconciliation, but record reauthorization alone cannot detect that one file on an otherwise-readable record became restricted. Eventual reconciliation is not a substitute for a check on the request path if it leaves a window in which the stale file hit can be observed. Confirm a supported current per-file authorization/effective-access helper, or design a synchronous invalidation barrier that removes/blocks the content document before a restriction takes effect. If neither is available, this is a security blocker for serving Option B matches from file-level documents; do not assume the record-only join is sufficient.

### The required safety invariant

> No content result, record identifier, file identifier, filename, snippet, count, facet, or other match-dependent detail is returned unless it is safe for the current identity to learn it.

For the proposed v1 this requires all of the following:

- public-only record **and file** indexing;
- current record-service authorization before returning a record;
- a current effective-access check for each matched file before disclosing a match, filename, count, or snippet (unless a verified synchronous invalidation mechanism guarantees restricted-file documents cannot be queried after the restriction takes effect);
- snippet lookup only for the authorized record/file pairs;
- no raw content-index counts or aggregates in the public response;
- prompt synchronization and reconciliation when visibility changes, as an additional repair layer.

If content from non-public files is ever indexed, per-file authorization remains mandatory before exposing any match detail. Do not assume record `read_many` authorizes every file attached to that record.

## 7. Why raw totals and snippets are sensitive

### Totals and facets

Suppose ten content documents match a phrase, but eight belong to records the caller cannot access. Returning `hits.total = 10` reveals that more matching material exists than the caller is entitled to see. The same problem applies to aggregations/facets, “more results” indicators, page counts, and some pagination behavior.

The Option B plan therefore says:

- never return the content index's raw `hits.total`;
- count only candidates whose record **and matched file** passed the current access checks;
- if a capped candidate window was used, label totals approximate or require the user to refine the query;
- do not expose content-index facets in v1.

A fixed candidate cap can make pages sparse after unauthorized IDs are dropped. That is a usability/performance compromise, not permission to leak the hidden candidates to fill the page. Measure authorization drop rate and sparse-page rate instead.

### Snippets and highlights

A snippet often contains the very information the access rule protects. It is not safe to query highlights for all matches and then filter the record list. First establish the authorized records; then fetch and return snippets only for that authorized page and only from files permitted by the indexing policy.

Render returned snippets as escaped text. OpenSearch highlight fragments are data, not trusted HTML; raw insertion can create a cross-site scripting vulnerability in addition to the authorization risk.

### IDs, filenames, and timing

Even without the matched words, a record ID, title, filename, total, or distinguishable error can disclose that private material exists. Keep the first-stage candidate response internal. Avoid endpoint responses, logs, caches, and metrics that include private candidate details or extracted text.

## 8. What happens when permissions change?

OpenSearch is an asynchronous projection. Its documents can temporarily disagree with the current database/policy state. In Option B, a content document might remain after a record becomes restricted, a file becomes restricted, a record is unpublished, or a record/file is deleted.

The proposed design uses defense in depth:

1. **Reauthorize on every search.** A stale document for a record that is now restricted is removed from that request's result by the current RDM service check. Do not wait for cleanup to make the query safe.
2. **Reconcile and delete stale documents.** A background reconciliation task compares current record/file state and index state, removes no-longer-eligible documents, and repairs missing ones.
3. **Gate writes.** The indexing task checks effective current access before storing or projecting text. If the check fails or is ambiguous, fail closed.
4. **Keep access-sensitive text out of logs.** Do not emit extracted text or snippets in task errors, diagnostics, or ordinary logs.

Reauthorization limits the danger of stale *record visibility*. It does not magically make a stale restricted-file document safe if the parent record is still readable. The index-time public-file gate prevents initially indexing restricted files, but it does not cover a file whose access changes later. A current per-file check (or verified synchronous invalidation) is required on the query path; reconciliation is additional cleanup, not a real-time authorization guarantee.

For embargoes, the worker/reconciliation process must use the **effective current embargo state**, not only the state copied at initial extraction. Exact field names, expiry behavior, and supported access helpers depend on the targeted `invenio-rdm-records` version; the implementation plan flags this for verification.

## 9. Why Option A has a different permission shape—and still needs a file rule

Option A stores extracted content in the existing record document. Normal RDM record search can then apply the record's existing search permission filter to that one document, so there is no separate content-index-to-record authorization join. That is the permission advantage over Option B.

However, putting content in the same record document does **not** make restricted-file text safe. If a public record contains a restricted file and the restricted file's text is included in the record's content field, the public record can match that private text. Option A also needs the “only index text from publicly downloadable files” rule unless it implements file-level authorization within search.

In short:

| Concern | Option A: text in record document | Option B: separate file/content document |
|---|---|---|
| Record-level search authorization | Existing record service/filter applies naturally | Must join candidate IDs back through permission-aware record service |
| File-level restricted text | Still unsafe if indexed into a public record | Still unsafe; file-level indexing gate is required |
| Stale record visibility | Existing record indexing/filter path helps, but lifecycle still matters | Reauthorize each candidate and reconcile stale content docs |
| File-level snippets | Attribution is harder in a flattened record document | Natural per-file attribution, but only after authorization |

## 10. Why these rules exist

Permissions protect confidentiality and the repository's access commitments, including embargoes and restricted files. Search is an alternate route to information: it can reveal a file's content without ever serving the file itself. Therefore, “the download endpoint denies access” is not a sufficient security argument for a text index.

The rules also preserve one authoritative source of access decisions. If each index stores its own copy of role, grant, and embargo logic, those copies can drift from the record service. A safe design asks the record service for current record authorization and keeps the content projection narrow. Index-side flags may help filter candidates, but they must not silently become a competing permission system.

The strict public-only Option B prototype is a scope choice, not a claim that all CDS files are public. It keeps the first experiment's security model understandable and testable. Supporting authorized searches over restricted material would be a separate, harder feature requiring identity-aware file authorization throughout candidate selection, counts, pagination, snippets, caches, and logs.

## 11. What is current in this repository versus proposed

### Exists in the repository

- CDS selects `CDSRDMRecordPermissionPolicy` in `invenio.cfg`.
- `site/cds_rdm/permissions.py` extends separate upstream policy operations for record search/read and file listing/content access.
- `site/cds_rdm/generators.py` defines role/grant generators, including archiver and committee-referee examples.
- Normal RDM search builds a permission filter through the record service; the repository's `OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md` documents the generated-filter behavior.
- The record index contains access-related fields, as described in the search-field analysis.

### Proposed in Option B; not currently implemented

- the `cds-rdm-fulltext-files` index and file-content documents;
- a content-search endpoint/service;
- a `read_many` authorization join for content candidates;
- a public-record-plus-public-file eligibility gate for extracted text;
- the three-phase candidate/authorize/snippet query;
- full-text lifecycle reconciliation and the Option B leak tests.

Treat pseudocode in `FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md` as a design sketch, not code that already runs.

## 12. Questions to verify during the prototype

The existing plan already marks several version-sensitive items *(verify)*. Before implementing permission logic, confirm:

1. Which exact `invenio-rdm-records` version is the target: the repository lock and installed environment have differed in prior inspection.
2. What supported service/helper answers whether a specific file is currently downloadable by an anonymous identity, including per-file overrides, record access, and embargo—and can be used on the Option B query path.
3. Whether the proposed record `read_many` API accepts the intended identity and IDs and applies current record search/read rules in the target version. This checks record access; separately establish how matched-file access is checked.
4. How per-file overrides, inherited `access.files`, and embargo expiry are represented in the actual record/file objects.
5. Which record lifecycle events can change effective file access without a normal publish event, and how reconciliation observes them.
6. Whether service-level read authorization alone matches the intended discoverability/search policy for this feature, or whether the normal record search permission is required as well.
7. That no API, error response, log, cache, metric label, highlight, total, facet, or pagination metadata leaks unauthorized candidate information.

Do not copy only `access.record` or `access.files` into the new index and call that authorization. First define the allowed v1 population (public records + public files), use supported effective-access checks to admit those files, and write tests for the negative cases.

## 13. A concrete example

Suppose an anonymous user searches the phrase “Project Nightingale”:

| Content document | Current state | First-stage match? | Should caller learn it matched? |
|---|---|---:|---:|
| Public record + public PDF | Public | Yes | Yes, after normal result assembly |
| Public record + restricted annex | Restricted file | Yes, if mistakenly indexed | **No.** The annex text must not have been indexed for v1 |
| Restricted record + public PDF | Restricted record | Yes, if stale/present | **No.** Current record-service authorization must drop it |
| Public record now under embargo | Access changed after indexing | Yes, if stale/present | **No** if the embargo makes the content non-public; gate/reconciliation and current access behavior must handle it |
| Committee-review record visible only via a referee grant | Identity-specific grant | Yes | Not through the public-only v1 content index; future support needs identity-aware handling |

The first-stage query can see internal candidate matches, but it must not yet tell the anonymous caller about the latter four rows. The output is constructed only from currently authorized records and files. In particular, the public-record/restricted-file row is not safe merely because the record itself passed phase two.

## 14. Glossary

- **Identity:** the caller context passed to Invenio authorization, including relevant user/role/group needs.
- **Permission policy:** rules defining allowed operations such as `can_search`, `can_read`, and `can_get_content_files`.
- **Generator:** a reusable rule component used by a permission policy; some generators can also produce search filters.
- **Permission filter:** an OpenSearch filter derived from the policy and attached by the normal RDM search service.
- **Projection:** a searchable copy of authoritative record/file data in OpenSearch; it can lag behind the database and service policy.
- **Candidate:** an internal content-index hit not yet approved for disclosure to the current user.
- **Reauthorization:** checking candidate record IDs again through the permission-aware RDM service for the current request identity.
- **Fail closed:** when access cannot be established, do not index or return the content.
- **Reconciliation:** background comparison/repair that removes stale content documents and indexes eligible missing/changed files.

## Repository references

- [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md) — proposed Option B architecture and query phases.
- [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md) — same-file-index alternative and its file-level access requirement.
- [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md) — Option A/Option B tradeoffs.
- [`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md) — current record search fields, permission filter, and query path.
- [`site/cds_rdm/permissions.py`](site/cds_rdm/permissions.py) — CDS permission policy extensions.
- [`site/cds_rdm/generators.py`](site/cds_rdm/generators.py) — CDS access generators and query-filter examples.
- [`invenio.cfg`](invenio.cfg) — policy selection, search configuration, and index prefix.
