# Full-text POC: extraction, access, performance, ports, parent records, text storage, and a Docling service

> **Implementation note:** the final implementation stores extracted text as
> UTF-8 `<file-key>.txt` sidecars and runs Docling Serve as the Compose
> `docling` service. PostgreSQL no longer stores the text. See
> [`FULLTEXT_SIDECAR_ARCHITECTURE.md`](FULLTEXT_SIDECAR_ARCHITECTURE.md) for the
> implemented architecture; this design record is kept for the decision history.

**Scope.** This document answers seven questions about the current full-text POC in
this checkout. It separates:

- what the code does **today**;
- what the current behaviour **means**;
- what I would change for a production design.

The POC source lives in the sibling checkouts:

- `../invenio-rdm-records/invenio_rdm_records/fulltext/`
- `../invenio-app-rdm/invenio_app_rdm/records_ui/views/fulltext.py`

The main configuration is in `invenio.cfg`.

---

## Short answers

| # | Question | Short answer |
|---|---|---|
| 1 | Is there a PDF extraction timeout? Can broken extraction be distinguished? | **No application-level extraction timeout exists today.** There are page, file-size and character caps, but no wall-clock limit. Failures are only `success` or `failed`; empty, encrypted, corrupt, timed-out, oversized and partial extractions are not distinguished. Yes, we can and should add a real failure taxonomy and a timeout. |
| 2 | How is file access managed? Is a file either public or restricted to all people, and not user-specific? | **Partly true, mostly misleading.** A record version has one `access.files` mode for all of its files, so there is no per-file public/private mix. But “restricted” does **not** mean “nobody”: owners, curators, community roles, access grants, secret links, administrators and CDS-specific roles can read it. Effective access is identity-specific and can be version-specific. There is no per-user ACL column, but there is a user-aware permission policy. |
| 3 | Does searching two indexes and combining them reduce performance exponentially? | **No, not in general.** A normal two-index search is linear or log-linear in the number of candidates, plus network and authorization overhead. Exponential behaviour only appears with combinatorial cross-products, recursive query expansion, or unbounded fan-out. “Two indexes” alone does not cause it. |
| 4 | Why was the UI port moved from 5000 to 5001? | **The UI was not moved.** `web-ui` stayed on host port `5000`; `web-api` moved to host port `5001`. Both originally published host `5000`, which Docker cannot bind twice. Internally both still listen on `5000`; nginx still reaches `web-ui:5000` and `web-api:5000`. |
| 5 | Why does the new table have `parent_id`? | InvenioRDM has a **parent record** (the record family) and **record versions**. `record_id` identifies one version; `parent_id` identifies the family. The table stores one row per version and file, and `parent_id` makes it cheap to update `is_latest`, synchronize access changes, and delete all versions together. It is a grouping key, not an authorization key. |
| 6 | Can extracted text be stored as `AI.in.Sport.pdf.txt` beside the PDF? | Yes, but not as a casual file next to the original. Uploaded bytes live in UUID-based storage, not under the original filename. The current POC stores text in Postgres and a search index. For a `.txt` artifact, use a separate derived-text store keyed by file UUID/checksum, with the same access controls and lifecycle. Do not add it to the record’s file list unless users are meant to see and download it. |
| 7 | What is the plan for a separate Docling HTTP service? | Run the official `docling-serve-cpu` image as an internal Compose service (`docling:5001`), pinned to an explicit version, instead of building a custom parser service. Keep Celery as the only scheduler and call `/v1/convert/file` through an `HttpDoclingExtractor`; enforce client timeouts, server size/page limits, typed error mapping and retries; do not publish the port; keep the local extractor as fallback. |

---

## 1. Extraction timeouts and “broken” extraction

### 1.1 What exists today

The current POC has **no explicit wall-clock timeout** around PDF extraction.

The relevant path is:

```text
record publish
  → fulltext service
  → DoclingExtractor.extract()
  → Docling converter.convert(...)
  → export_to_markdown()
```

`DoclingExtractor` passes these options:

```python
RDM_FULLTEXT_EXTRACTOR_OPTIONS = {
    "ocr": True,
    "max_pages": 500,
    "table_structure": True,
}
```

Those are **limits**, not timeouts:

| Control | Where | What it does |
|---|---|---|
| `max_pages = 500` | `invenio.cfg` → Docling option | Stops Docling after at most 500 pages. It is a page cap, not a time limit. |
| `RDM_FULLTEXT_MAX_FILE_SIZE = 250 MB` | `invenio_rdm_records/config.py` | The service skips a file larger than this before calling Docling. |
| `RDM_FULLTEXT_MAX_CHARS = 2,000,000` | `invenio_rdm_records/config.py` | The repository stores `content[:max_chars]`; longer text is truncated silently. |
| Celery task | `fulltext/tasks.py` | No `soft_time_limit` or `time_limit` is configured for these tasks. |

There is no `timeout=` in `DoclingExtractor._extract()`, no per-file deadline in
`FulltextService.index_record()`, and no Celery time limit in the repository
configuration. A Docling call that hangs can therefore occupy a worker for an
unbounded time.

This matters even though extraction is asynchronous. Async prevents the publish
request from blocking; it does **not** prevent a worker from being stuck, a queue
from backing up, or a record from never reaching a searchable state.

### 1.2 What the POC records today

The database row has:

```text
status = "success" | "failed"
error  = last error string
extraction = {
  "extractor": "...",
  "extractor_version": "...",
  "checksum": "...",
  "mimetype": "...",
  "size": ...,
  "extracted_at": "..."
}
```

`Extractor.extract()` does have two exception classes:

- `ExtractionError` — the base class;
- `EmptyExtractionError` — raised when the extractor returns no usable text.

But `FulltextService.index_record()` catches `ExtractionError` and calls
`repository.mark_failed()`. That collapses every failure into `status="failed"`,
with only the exception’s string in `error`. The distinction between “empty”,
“encrypted”, “corrupt”, “timeout” and “service error” is lost at the database
boundary.

There are also silent skips:

| Situation | Current behaviour | Visibility |
|---|---|---|
| File MIME/extension is not eligible | `_is_eligible()` returns `False`; no row is written | Invisible |
| File is larger than `RDM_FULLTEXT_MAX_FILE_SIZE` | The service logs a warning, deletes any previous row/index document, and continues | Invisible in the table |
| Docling returns `PARTIAL_SUCCESS` | The code checks `if "success" not in status`; because `"success"` is a substring of `"partial_success"`, it is accepted as success | Recorded as `success`, with no partial flag |
| Text exceeds `RDM_FULLTEXT_MAX_CHARS` | `content[:max_chars]` truncates it | Recorded as `success`, with no truncation flag |
| Docling returns `FAILURE` | Generic `ExtractionError("Docling conversion failed with status ...")` | `failed`, with a string |
| Docling raises an exception | `Extractor.extract()` wraps it as a generic `ExtractionError` | `failed`, with a string |
| Worker is killed or hangs | No row may be written, or an old row remains | No watchdog in the POC |

So the current answer is: **we can see that something failed, but we cannot
reliably tell what kind of failure it was, and some failures are not recorded at
all.**

### 1.3 What “broken extraction” should mean

“Broken” is not one condition. A useful taxonomy is:

| Outcome | Meaning | Searchable? | Retry? |
|---|---|---|---|
| `success` | Text extracted, within caps | Yes | No |
| `partial` | Some text, but pages/chars were truncated, or Docling reported partial success | Yes, with a warning | Maybe, with a higher cap |
| `empty` | No usable text; often a scan without OCR, or an image-only document | No | Only if OCR policy changes |
| `unsupported` | MIME/extension is not eligible | No | No |
| `too_large` | File or page count exceeds policy | No, unless policy changes | No |
| `timeout` | Extraction exceeded its deadline | No | Yes, bounded |
| `encrypted` | Password-protected or unreadable document | No | No |
| `corrupt` | Malformed/truncated document | No | No |
| `extractor_error` | Docling or the HTTP service failed internally | No | Yes, bounded |
| `failed` | Unknown/uncategorised failure | No | Depends |

This separates **not attempted** (`unsupported`, `too_large`) from **attempted but
failed** (`timeout`, `corrupt`) from **attempted and empty** (`empty`). Those are
different operational problems and should not share one status.

### 1.4 How to add a timeout

There are three layers, and they are not substitutes for each other.

#### Layer 1: per-file deadline at the extraction boundary

The reliable way to stop a native parser is to run it in a separate process or
service and enforce a deadline from outside.

- **Separate HTTP service (recommended):** the client sets a read timeout, and
  the service enforces its own request deadline. If the service exceeds it, the
  request returns `408`/`504` and the worker can record `timeout`.
- **Local process pool:** run Docling in a child process, `join(timeout)`, then
  terminate the child if it is still alive. A process pool is cheaper than
  starting a new process for every file, but a killed process loses its warm
  model state.
- **Celery soft/hard limits as a backstop:** `soft_time_limit` raises
  `SoftTimeLimitExceeded` inside the task; `time_limit` kills the worker. These
  protect the worker, but they are **task-level**, not file-level. A task that
  processes ten files can consume ten times the per-file budget.

Do not rely on a Python `signal.alarm()` alone in a Celery prefork worker as the
primary mechanism. It can interrupt Python code, but not reliably interrupt a
native library that is blocked inside a C call, and it interacts poorly with
worker lifecycle.

#### Layer 2: task-level budget

Set a Celery soft/hard limit that is larger than the expected per-record work:

```python
# Illustrative; not currently set in the POC.
RDM_FULLTEXT_TASK_SOFT_TIME_LIMIT = 900
RDM_FULLTEXT_TASK_TIME_LIMIT = 960
```

If a record can contain many files, either:

- split extraction into one task per file, so the task limit is a real per-file
  limit; or
- keep one task per record, set the limit from the number and size of files, and
  still enforce a per-file HTTP timeout.

The current `index_record()` loops over all eligible files in one task. That is
simple, but one slow file delays every later file in the record.

#### Layer 3: request timeouts and retry policy

For an HTTP extractor, use separate connect and read timeouts:

```python
timeout=(5, 120)   # connect 5 s, read 120 s
```

Then map the outcome:

| Condition | Status | Retry |
|---|---|---|
| Client read timeout | `timeout` | Yes, once with backoff |
| HTTP `408` | `timeout` | Yes |
| HTTP `429` | `extractor_busy` | Yes, with backoff |
| HTTP `500`, `502`, `503`, `504` | `extractor_error` | Yes, bounded |
| HTTP `413` | `too_large` | No |
| HTTP `415` | `unsupported` | No |
| HTTP `422` | `corrupt` or `encrypted` | No |
| Docling reports no text | `empty` | Only if OCR policy changes |

### 1.5 What to add to the schema

The current columns are a good start. Add explicit outcome data rather than
putting everything in `error`:

```text
status          -- enum from the table above
error_code      -- stable machine-readable code, e.g. "docling_timeout"
error           -- short human-readable message
retryable       -- boolean
attempts        -- integer
duration_ms     -- integer
pages_processed -- integer, if available
page_count      -- integer, if available
char_count      -- integer
truncated       -- boolean
```

The existing `extraction` JSON can hold provenance:

```json
{
  "extractor": "docling-http",
  "extractor_version": "docling-slim-2.x",
  "checksum": "...",
  "mimetype": "application/pdf",
  "size": 2013863,
  "pages_processed": 4,
  "char_count": 41234,
  "truncated": false,
  "duration_ms": 8421
}
```

The important part is not the exact column list. It is that **the database must
answer “why is this paper not searchable?” without reading worker logs.**

### 1.6 Can we detect “broken” output, not just broken parsing?

Partially.

- A parser exception, timeout, encryption error or HTTP failure is structural and
  can be classified reliably.
- An empty result is detectable, but may be legitimate: a scanned PDF without
  OCR produces no text and no exception.
- Poor-quality output (wrong reading order, missing equations, garbled columns) is
  not reliably detectable without quality checks or human sampling.

Useful quality signals:

- characters per processed page;
- printable-character ratio;
- fraction of empty pages;
- number of pages processed versus the PDF’s page count;
- whether OCR ran, if the extractor reports it;
- whether the configured page/character cap was reached.

Do not call a document “broken” solely because it produced little text. Mark it
`empty` or `partial`, and keep the distinction visible.

### 1.7 Minimum acceptance tests for this area

1. A normal 4-page PDF produces `success`, non-empty text, and a duration.
2. A password-protected PDF produces `encrypted`, not a generic `failed`.
3. A corrupt PDF produces `corrupt`.
4. A 0-byte or image-only PDF produces `empty` (or `success` with OCR text if OCR
   actually ran), not a timeout.
5. A file above the size limit produces `too_large` and a row, not silence.
6. A document above the page cap produces `partial`/`truncated`.
7. Text above the character cap produces `partial`/`truncated`.
8. A deliberately slow extractor is terminated at the per-file deadline and
   recorded as `timeout`.
9. Retryable failures retry at most the configured number of times.
10. Non-retryable failures do not retry.

---

## 2. File access rights

### 2.1 The stored model: one file mode per record version

In stock InvenioRDM, access has two separate axes on a record version:

```text
access.record  = "public" | "restricted"   # metadata visibility
access.files   = "public" | "restricted"   # file visibility
```

`access.files` applies to **all files of that record version**. There is no
per-file `public`/`restricted` flag in the normal RDM file model, and there is no
per-user ACL column on a file.

So this part of the claim is approximately right:

> A file is either public or restricted, as a single setting for the record’s
> files.

But it is right only at the **storage/configuration** level. It does not mean the
file is either readable by everyone or readable by nobody.

### 2.2 Effective access is identity-aware

The permission policy evaluates the request identity and the record context. The
relevant inherited rules are:

```python
can_read_files = [
    IfRestricted("files", then_=SameAs("can_view"), else_=SameAs("can_all")),
    ResourceAccessToken("read"),
]
```

In plain language:

```text
if access.files == public:
    anyone allowed by can_all may read the files
else:
    only identities allowed by can_view may read the files
```

`can_view` is not “nobody”. It includes record owners, community curators,
access grants, secret links, reviewers, user managers, and system processes,
depending on the exact policy composition. CDS adds more:

```python
can_read_files = RDMRecordPermissionPolicy.can_read_files + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
```

`CommitteeRefereeVersionGrant` is explicitly **version-scoped and identity-scoped**:
a referee can read the version they reviewed, and later versions created after
approval, through a grant on the parent record. That is a user-specific access
rule.

There are also:

- **access requests and grants** — a user can request access to restricted files;
  a grant gives that user or group access;
- **secret links** — a link can grant a specific access mode;
- **embargoes** — file access can change automatically at a date;
- **community roles** — curators/managers can have access through their role;
- **administrators and system processes** — always have access by policy.

### 2.3 Does “restricted to all people” mean anything?

It depends on the intended sentence:

| Reading | Valid? | Why |
|---|---|---|
| “The record has one file-access mode for all its files.” | **Yes** | `access.files` is per record version, not per file. |
| “A restricted file is inaccessible to everyone.” | **No** | Owners, curators, grantees, secret-link holders, admins and system processes can read it. |
| “Access is not user-specific.” | **No, not in effect.** | The stored setting is not per-user, but the policy evaluates the caller’s identity, roles and grants. CDS has version-specific referee grants. |
| “There is no per-user ACL stored on the file row.” | **Yes** | Access is policy-driven, not a column of user IDs on the file. |

A precise statement is:

> File visibility is a record-level mode (`public` or `restricted`) shared by all
> files in that record version. “Restricted” means “not public”; it does not mean
> “no one”. The effective permission is evaluated per request for the current
> identity, and may depend on ownership, community roles, grants, secret links,
> embargo state, and CDS-specific roles.

### 2.4 What the POC does on search

`FulltextService.search()` queries the content index, then for each hit calls
`_authorized_record()`. That method:

1. loads the exact record version by `record_id`;
2. rejects deleted records;
3. rejects non-latest versions unless `all_versions` is set;
4. calls:

```python
self.records_service.require_permission(identity, "read", record=record)
self.records_service.require_permission(identity, "read_files", record=record)
```

So it checks metadata read and file read before returning a hit.

There are two nuances:

- **`read_files` versus `get_content_files`.** In this checkout, the installed
  policy defines `can_get_content_files` for local transfers as
  `SameAs("can_read_files")`. So for the current local storage setup, checking
  `read_files` is effectively equivalent to checking content access. It is still
  the wrong operation to name: returning a snippet is a content disclosure, and
  the code should explicitly check `get_content_files`. If the transfer type or
  policy changes, `read_files` alone may be too weak.
- **No per-file check.** The POC checks record-level file permission. That is
  sufficient only because stock RDM has one file-access mode for all files. If a
  future model adds per-file ACLs, the query path must check the specific
  `file_key`, not just the record.

### 2.5 The larger security issue: restricted text at rest

The POC extracts text from **all eligible files**, including restricted ones. It
stores that text in:

- Postgres: `rdm_fulltext_files.content`;
- OpenSearch: the content index.

The search path re-authorizes hits, so an anonymous user should not receive a
restricted hit through `/search/fulltext`. But re-authorization does not protect
the text at rest. A database operator, a backup, an index operator, or anyone with
access to the index can read it.

If the policy is “restricted file text must never leave the file store”, the POC
is not compliant. Add a policy gate before extraction:

```python
def _eligible_for_extraction(record, file_record):
    # Illustrative. Exact effective-access helper must be confirmed.
    return (
        record.access.protection.record == "public"
        and record.access.protection.files == "public"
        and not active_embargo(record)
    )
```

Or store the text in an access-controlled store with encryption and retention
rules equivalent to the files.

This is a product/security decision, not a code detail. The current POC made the
choice to extract everything and re-authorize at query time; that protects the
search response but not the extracted copy.

### 2.6 The index access snapshot is not authoritative

The POC writes an `access` snapshot into each content document:

```json
{
  "record": "public",
  "files": "restricted",
  "embargo": {"active": false},
  "owners": ["..."]
}
```

It is useful for diagnostics and possible pre-filtering, but it is a snapshot, not
the current policy. The code correctly re-authorizes against RDM state before
returning a hit. Do not turn the snapshot into the authorization decision: it can
be stale the moment access, ownership, community membership or embargo state
changes.

Also note that `owners` is identity data. If the index is broadly readable by
operators, consider whether it belongs there at all.

---

## 3. “Two indexes will reduce performance exponentially”

### 3.1 The short verdict

**The claim is not generally valid.**

Searching two indexes and combining results can be slower than searching one. It
is not exponential in the normal case. A normal implementation costs roughly:

```text
query index A
+ query index B
+ merge top candidates
+ authorize candidates
+ fetch the visible page
```

Each of those is linear or log-linear in the number of candidates, plus fixed
network and serialization overhead.

### 3.2 Complexity, more precisely

Let:

- `C1`, `C2` = candidate hits fetched from each index;
- `P` = page size;
- `A` = authorization cost per candidate;
- `B` = batch size for record reads.

| Operation | Typical cost |
|---|---|
| Query one index | `O(matching documents)` internally; returned candidates bounded by `C` |
| Query two indexes independently | `O(C1 + C2)` candidates; latency can be `max(t1, t2)` if parallel, or `t1 + t2` if sequential |
| Merge two ranked lists | `O((C1 + C2) log(C1 + C2))`, or `O(C1 + C2)` with a heap |
| Re-authorize each candidate one by one | `O(C × A)` |
| Batch-load records | `O(ceil(C/B) × batch_cost + C log C)` |
| Merge with a cross-product | `O(C1 × C2)` — quadratic, not exponential |
| Recursive query expansion / combinatorial join | Potentially exponential, but that is a different algorithm |

Two-index search is usually **linear or log-linear**, not exponential. A
cross-product join is **quadratic**. Exponential growth requires a combinatorial
process, such as repeatedly expanding every match into more queries.

### 3.3 Where the real slowdowns come from

The claim may be a loose way of describing one of these real problems:

1. **N+1 record loads.** For every content hit, load the record and check
   permissions separately. With 100 hits, that is 100 record loads and 200
   permission checks. It is linear in page size, but the constant is large.
2. **Sparse pages after authorization.** If many content hits are not authorized,
   the service may fetch more candidates to fill a page. Cost grows with the
   authorization drop rate, but remains proportional to the number of candidates
   examined.
3. **Pagination over a joined result.** Deep pages can require scanning many
   candidates. This is still polynomial; it can look bad because the work grows
   with page depth.
4. **Network fan-out and tail latency.** Two services mean two chances for a slow
   response. If both are queried sequentially, latencies add. If one is queried
   with retries, a slow tail can dominate.
5. **Ranking fusion.** Combining two independently scored lists needs a defined
   merge. A naive implementation may fetch too many candidates or re-score
   everything.
6. **Re-querying for counts/facets.** Asking both indexes for totals, facets or
   highlights can multiply work. The POC avoids raw content-index totals, which
   is correct for permissions.

### 3.4 What the current POC actually does

The current POC does **not** query two search indexes and join them.

It:

1. queries one content index (`cds-rdm-fulltext-files`);
2. gets one page of hits (default 10, maximum 100);
3. for each hit, loads the record version and checks `read` + `read_files`.

That is approximately `O(page_size)` record loads, not a cross-index join. Its
main performance weaknesses are:

- per-hit record loads instead of a batched read;
- `total` is `len(results)` for the current page, not a true total;
- `has_more` is `len(results) == size`, which is a rough heuristic;
- sparse pages after authorization drops;
- no candidate-window or over-fetch policy.

These are fixable without changing the architecture:

- fetch candidate IDs and scores only;
- authorize in batches with the record service’s `read_many` (or an equivalent
  batch API);
- fetch full records only for the authorized page;
- keep the content-index response free of snippets until authorization;
- cap candidates and document the pagination semantics;
- measure p50/p95 latency and authorization drop rate.

### 3.5 When “exponential” would actually be true

It would be fair to say “this design can blow up” if someone implemented:

- a nested loop over every content hit and every metadata hit;
- recursive query expansion where each hit generates more queries;
- per-candidate calls to an external service with no bound;
- repeated full re-scans for each page;
- unbounded candidate windows with no cap.

Those are algorithmic choices. They are not caused by the mere existence of a
second index.

### 3.6 How to settle the claim with evidence

Ask for the workload and measure:

- one-index metadata search versus content-only search versus combined search;
- p50, p95 and p99 latency;
- queries per second and CPU per service;
- candidate count and authorization drop rate;
- database queries per result page;
- index size, refresh interval and segment count;
- behaviour at 1×, 10× and 100× the expected corpus.

If the measured cost grows roughly linearly with corpus/candidate size, the claim
is false. If it grows combinatorially, find the nested loop or unbounded fan-out
that causes it.

A useful one-sentence response to the colleague:

> Two-index search is normally linear or log-linear in the candidate count, plus
> network and authorization overhead. It becomes quadratic only if you join every
> hit against every hit, and exponential only with recursive/combinatorial
> expansion. We should benchmark the actual merge and authorization path rather
> than assume exponential cost.

---

## 4. Why the port changed from 5000 to 5001

### 4.1 The correction

The UI was not moved. The API was moved.

Before:

```text
web-ui   127.0.0.1:5000 -> container 5000
web-api  127.0.0.1:5000 -> container 5000
```

Those two host bindings cannot coexist. Docker will fail to start the second
container because host port `5000` is already allocated.

After:

```text
web-ui   127.0.0.1:5000 -> container 5000
web-api  127.0.0.1:5001 -> container 5000
```

Only the **host publication** of `web-api` changed. Its internal port remains
`5000`.

### 4.2 Why internal 5000 must stay

The nginx configuration has two upstreams:

```nginx
upstream ui_server {
  server web-ui:5000;
}

upstream api_server {
  server web-api:5000;
}
```

`web-ui` and `web-api` both run uWSGI and both listen on `5000` inside their own
containers. Container-to-container networking uses the service name and the
internal port, so changing the host mapping does not affect nginx.

The public entry points are still:

```text
https://127.0.0.1/        -> frontend -> web-ui:5000
https://127.0.0.1/api/... -> frontend -> web-api:5000
```

Host port `5001` is only for direct API debugging from the host, for example:

```bash
curl http://127.0.0.1:5001/api/records
```

It is not the URL users should use, and it is not needed for nginx.

### 4.3 Why this was needed in this stack

`frontend` depends on both `web-ui` and `web-api`, and its nginx config names
both upstreams. Starting the full stack with both services publishing host `5000`
fails on the second bind. Moving the API’s host mapping to `5001` lets both start
while preserving the internal contract.

If you do not need direct host access to the API, you can remove the `web-api`
`ports:` mapping entirely. nginx does not need it. That is the cleaner production
shape: publish only the frontend.

### 4.4 What is not true

- The UI did not move to `5001`.
- The API did not change its internal port.
- nginx was not reconfigured to use `5001`.
- The public API did not move; it is still behind `/api` on the frontend.

---

## 5. Why `parent_id` is in the new table

### 5.1 The concept: parent record versus record version

InvenioRDM separates the **concept** of a record from its **versions**:

```text
parent record  (the record family; shared identity)
├── version 1: record_id = A, version_index = 1, is_latest = false
├── version 2: record_id = B, version_index = 2, is_latest = true
└── version 3: record_id = C, version_index = 3, is_latest = false
```

- `parent_id` identifies the family.
- `record_id` identifies one version.
- `record_pid` is the human-readable PID of that version.
- `version_index` is the version number.
- `file_key` is the filename/key inside that version.

The full-text table stores one row per **record version + file**:

```text
record_id, parent_id, record_pid, version_index, file_key, file_id, content, ...
```

The same file key in version 1 and version 2 produces two rows because the
`record_id` differs. Both rows share the same `parent_id`.

### 5.2 What `parent_id` is used for

The POC uses `parent_id` for operations that are naturally family-wide:

1. **Updating `is_latest`.**
   When a new version is published, the previous version’s content documents must
   change `is_latest` from `true` to `false`. `sync_parent(parent_id)` finds every
   stored version of that parent and re-projects it.

2. **Synchronizing access changes.**
   If parent-level access or community state changes, all versions may need their
   search documents refreshed. `parent_id` makes that a single indexed lookup.

3. **Deleting the whole record family.**
   `delete_for_parent(parent_id)` removes every version’s extracted text without
   loading each version separately.

4. **Grouping and deduplication.**
   Search results can be grouped by conceptual record, and duplicate versions can
   be collapsed, using the parent identifier.

5. **Index projection.**
   The content document includes `parent_id`, so the search layer can filter or
   aggregate by record family.

6. **Bulk operations.**
   `parent_id` is indexed (`ix_rdm_fulltext_files_parent_id`), so “all versions of
   this record” is cheap.

### 5.3 Why not derive it every time?

You could load each record and read `record.parent.id`, but that is more
expensive and fragile for bulk work. Storing `parent_id` is a deliberate
denormalization:

- it makes family-wide queries cheap;
- it preserves the relationship even if the search index is rebuilt;
- it lets cleanup work from the table alone;
- it avoids loading every version just to discover the parent.

The trade-off is that it must stay in sync with the record. The repository writes
it on every upsert and failure row. If the parent relationship could change (it
normally does not), a migration/reconciliation would be needed.

### 5.4 What `parent_id` is not

- It is not a permission boundary. Authorization is evaluated on the record and
  its access policy, not by trusting `parent_id`.
- It is not the record PID. It is an internal UUID.
- It is not the OpenSearch document ID. The document ID is derived from
  `record_id` + `file_key`.
- It does not mean “one row per record family”; there is one row per version and
  file.

---

## 6. Where PDFs are stored and whether to write a `.txt` sidecar

### 6.1 Where the uploaded bytes are

In this Compose stack, the app services mount a named volume:

```yaml
volumes:
  - uploaded_data:/opt/invenio/var/instance/data
```

Inside the container, the file store is at:

```text
/opt/invenio/var/instance/data
```

The path is **not** the original filename. Invenio stores objects under
UUID-derived directories, for example:

```text
/opt/invenio/var/instance/data/54/cf/19a5-e2e9-462d-8a40-7abe896d1d8e/data
```

The original name (`AI.in.Sport.pdf`) is metadata (`file_key` / file record), not
the storage path. In a production deployment the bytes may be in S3 or another
object store; there may be no directory to put a file “beside” at all.

The current POC’s extracted text is not written next to the PDF. It is stored in:

- Postgres: `rdm_fulltext_files.content`;
- OpenSearch: the `cds-rdm-fulltext-files` content index.

The database row is the durable source; the index is a projection.

### 6.2 Can we write `AI.in.Sport.pdf.txt`?

Yes, technically. The real question is **where** and **under what lifecycle and
access rules**.

| Option | What it means | Assessment |
|---|---|---|
| **A. Database column (current)** | Text in `rdm_fulltext_files.content` | Best for search and reindexing. Not a file users or external AI tools can browse. Already implemented. |
| **B. Derived object in the same storage backend** | Write `derived/fulltext/<file_uuid>/<extractor_version>.txt` (or a checksum-keyed path) | Best if you need a text artifact. Keeps it out of the record’s visible file list; requires ACL, encryption, lifecycle and a DB pointer. |
| **C. Add a `.txt` as a record file** | The file appears in the record’s file list as `AI.in.Sport.pdf.txt` | Simple for users to download, and RDM file permissions apply. But it changes the record contents, may be indexed recursively, and can confuse provenance/versioning. Use only if the product explicitly wants a downloadable sidecar. |
| **D. Write next to the original UUID path** | A sibling file in the same storage directory | **Avoid.** It bypasses RDM file metadata, access checks, retention and cleanup. The path is not human-friendly, and direct storage operators can read it. |

### 6.3 If you choose a derived `.txt`, design it as an artifact

Recommended shape:

```text
storage bucket / prefix:
  derived/fulltext/<file_uuid>/<checksum>/<extractor_version>.txt
```

or, if you want a human-readable export name:

```text
derived/fulltext/<file_uuid>/AI.in.Sport.pdf.txt
```

Why include the UUID and checksum:

- two records can have a file named `AI.in.Sport.pdf`;
- the same record can replace the file with a new checksum;
- extractor upgrades can produce different text;
- a plain name is not a stable identity.

Store in the database:

```text
text_uri
text_checksum
extractor
extractor_version
source_file_checksum
```

Then:

- delete/rewrite the sidecar when the source file is replaced or deleted;
- keep the same access policy as the source file;
- encrypt the derived store;
- exclude text from logs;
- never serve the object with a direct public URL;
- route downloads through an authorization check;
- include it in backup/retention policy.

### 6.4 The recursive-file trap

If you add the `.txt` to the record’s file list, the current `_is_eligible()` will
consider `.txt` eligible and extract it again. That creates duplicate text and,
if you generate sidecars for text files too, a potential loop.

If you use Option C, explicitly exclude derived artifacts from extraction, for
example by a metadata flag or a reserved key prefix, and decide whether the
sidecar should be visible/downloadable at all.

### 6.5 What I would recommend

- Keep Postgres as the source of truth for search.
- If an external AI pipeline needs text files, add a **derived text store**
  (Option B), not a file next to the original.
- Give the derived object the same access rules as the source, and serve it only
  through the application.
- Add a `text_uri` and lifecycle metadata rather than relying on a naming
  convention.
- Do not add `.txt` files to the record’s visible file list unless users are
  explicitly meant to see them.

---

## 7. Plan for a separate Docling HTTP service

### 7.1 Goal and deployment choice

Move Docling out of the web/worker image and put it behind an internal HTTP
service. The application keeps the orchestration, database rows and OpenSearch
projection. The service only converts bytes to text.

**Preferred Compose implementation: the official `docling-serve-cpu` image.**
Do not begin by writing and maintaining `./docker/docling`. Docling Serve is the
maintained FastAPI wrapper around the same Docling library and models, and its
CPU image is already the right building block for a sidecar. Use a custom image
only if CDS needs a contract or a patch that the upstream image cannot provide.

```text
record publish
    │
    ▼
FulltextService (app/worker)
    │  reads file stream
    ▼
HttpDoclingExtractor (client)
    │  POST /v1/convert/file  (multipart bytes + options)
    ▼
docling (official docling-serve-cpu container)
    │  Docling / OCR / table structure
    ▼
JSON: document.text_content + status + errors
    │
    ▼
rdm_fulltext_files (Postgres)
    │
    ▼
cds-rdm-fulltext-files (OpenSearch)
```

The service is **stateless** with respect to records and files. It does not read
the database, does not fetch from storage, and does not know about permissions.
The app streams the bytes it is already authorized to read. This avoids giving the
service storage credentials and avoids server-side request forgery.

| Decision | Recommendation for Compose | Reason |
|---|---|---|
| Service | `quay.io/docling-project/docling-serve-cpu:<pinned-version>` | Same parser and models as the library, without owning the HTTP server code; the published CPU image is about 4.4 GB. |
| API | `POST /v1/convert/file` | Synchronous multipart conversion is enough while Celery owns retries and lifecycle. |
| Authentication | `DOCLING_SERVE_API_KEY`, sent as `X-Api-Key` | Built into Docling Serve; no custom auth layer required. |
| Exposure | `expose: 5001` only, never `ports:` | The service parses untrusted documents and must stay on the internal network. |
| Scheduling | Keep the default `local` engine; do **not** enable the RQ engine | Celery is the only scheduler. A second queue would duplicate retries and monitoring. |
| Limits | Set file-size, page and timeout limits explicitly | Docling Serve's page and file limits are unset by default, and its document timeout defaults to seven days. |
| Version | Pin the image tag and record `/version` | An upgrade changes extraction output and must invalidate cached text deliberately. |

The trade-off is contract ownership. A custom `/v1/extract` service gives CDS a
small, stable response shape, but it also adds a second codebase to build, patch
and keep in lockstep with Docling. Docling Serve's `/v1` API is already versioned
and documented at `/docs`; for the POC, use it directly and keep the mapping in
one client class. Add a thin adapter only if several internal consumers need the
same normalized response, not just to rename an endpoint.

### 7.2 Service API

Use Docling Serve's stable `/v1` API directly. The synchronous upload endpoint
accepts one multipart file and conversion options as form fields:

```http
POST /v1/convert/file
X-Api-Key: <DOCLING_SERVE_API_KEY>
Content-Type: multipart/form-data

files: <bytes>; filename=AI.in.Sport.pdf; type=application/pdf
from_formats: pdf
to_formats: text
do_ocr: false
max_num_pages: 500
table_mode: accurate
```

The multipart field is **`files`** (plural), and the API key header is
**`X-Api-Key`**, not a bearer token. Docling Serve also accepts `max_file_size`
as a form option in some versions; enforce the limit in the client regardless and
confirm the exact field against `/docs` on the pinned image. The option surface
has changed across releases (`ocr_engine` to `ocr_preset`, for example), so this
is the first thing to verify after pinning a tag.

A successful conversion returns:

```json
{
  "document": {
    "text_content": "..."
  },
  "status": "success",
  "processing_time": 8.421,
  "errors": []
}
```

The status values are `success`, `partial_success`, `skipped` and `failure`.
Treat `partial_success` as usable text with `truncated: true`, not as a clean
success. `skipped` means Docling declined the format or configuration; `failure`
means no usable text.

HTTP mapping in the client:

| HTTP | Client outcome | Retryable | Meaning |
|---:|---|---|---|
| 200 | `success` / `partial_success` | — | Parsed; `partial_success` sets the truncated flag |
| 400 | `bad_request` | No | Client bug or unsupported option |
| 408 / 504 | `timeout` | Yes | Server-side deadline or gateway timeout |
| 413 | `too_large` | No | Request/file limit |
| 415 | `unsupported` | No | MIME/format not accepted |
| 422 | `unsupported` / `corrupt` | No | Validation or known document problem; inspect the error body |
| 429 | `busy` | Yes | Capacity |
| 500 | `extractor_error` | Yes | Parser/internal error |
| 503 | `unavailable` | Yes | Models not ready or service overloaded |

Do not treat HTTP 200 as automatically successful: check the JSON `status`.
Conversely, do not retry a `failure` with a parse error indefinitely; it is
permanent for that file and checksum. The service's `errors` array is useful for
diagnostics, but it must be sanitized before it reaches a user-visible field.

If a normalized internal contract is needed later, place a thin adapter in front
of Docling Serve. It should only rename fields and add CDS metadata; it should
not re-implement parsing, model loading or a second job queue.

### 7.3 Client implementation

Add a new class beside `DoclingExtractor`:

```python
class HttpDoclingExtractor(Extractor):
    """Call docling-serve; do not import Docling in the app."""

    name = "docling-http"
    version = os.environ.get("DOCLING_SERVE_VERSION", "unset")

    def __init__(
        self,
        base_url,
        api_key=None,
        connect_timeout=5,
        read_timeout=600,
        max_file_size=None,
        ocr=False,
        max_pages=None,
        table_structure=True,
        **options,
    ):
        super().__init__(**options)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.max_file_size = max_file_size
        self.ocr = ocr
        self.max_pages = max_pages
        self.table_structure = table_structure

    def _extract(self, stream, *, filename=None, mimetype=None):
        data = stream.read()
        if self.max_file_size and len(data) > self.max_file_size:
            raise ExtractionTooLarge(...)

        headers = {}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key

        options = {
            "to_formats": "text",
            "do_ocr": str(self.ocr).lower(),
            "table_mode": "accurate" if self.table_structure else "fast",
        }
        if self.max_pages:
            options["max_num_pages"] = str(self.max_pages)

        try:
            response = requests.post(
                f"{self.base_url}/v1/convert/file",
                files={
                    "files": (
                        filename or "document",
                        data,
                        mimetype or "application/octet-stream",
                    )
                },
                data=options,
                headers=headers,
                timeout=(self.connect_timeout, self.read_timeout),
            )
        except requests.Timeout as exc:
            raise ExtractionTimeout(...) from exc
        except requests.RequestException as exc:
            raise ExtractionServiceError(...) from exc

        if response.status_code != 200:
            raise map_extraction_http_error(response)

        payload = response.json()
        status = payload.get("status")
        text = (payload.get("document") or {}).get("text_content") or ""

        if status == "failure":
            raise ExtractionError(payload.get("errors") or "Docling failed")
        if status == "skipped":
            raise UnsupportedDocumentError(...)
        if not text.strip():
            raise EmptyExtractionError(...)
        # partial_success must still reach the caller as truncated=True.
        return text
```

`extract()` currently returns only a string, so the status and page count are
lost at this boundary. The implementation should return a small
`ExtractionResult(text, status, page_count, truncated)` instead; otherwise the
service cannot persist `partial_success` honestly. That is a better change than
encoding the status into the text.

The actual implementation should:

- stream the upload rather than loading the whole file twice, if size permits;
- enforce a client-side maximum before sending;
- never accept a URL from the request or from record metadata;
- never log the file bytes or extracted text;
- translate all transport failures into `ExtractionError` subclasses so the
  existing service can persist them;
- keep `DoclingExtractor` for local fallback.

The `version` above is only a sketch. It must identify the remote extractor
build, either by reading `/version` at startup or by deriving it from the pinned
image tag. Otherwise upgrading the Docling service will not invalidate the
extraction cache.

Configuration:

```python
RDM_FULLTEXT_EXTRACTOR_CLASS = (
    "invenio_rdm_records.fulltext.extractors:HttpDoclingExtractor"
)
RDM_FULLTEXT_EXTRACTOR_OPTIONS = {
    "base_url": "http://docling:5001",
    "api_key": os.environ["DOCLING_SERVE_API_KEY"],
    "connect_timeout": 5,
    "read_timeout": 600,
    "max_file_size": 250 * 1024 * 1024,
    "ocr": True,
    "max_pages": 500,
    "table_structure": True,
}
```

The API key should come from the environment or a secret store, not from a
literal in `invenio.cfg`.

### 7.4 Error classes

The current `Extractor` contract only has `ExtractionError` and
`EmptyExtractionError`. Add specific subclasses:

```text
ExtractionError
├── EmptyExtractionError
├── ExtractionTimeout
├── ExtractionTooLarge
├── UnsupportedDocumentError
├── EncryptedDocumentError
├── CorruptDocumentError
└── ExtractionServiceError
```

Then extend `FulltextService.index_record()` to map them to statuses instead of
collapsing everything into `failed`. The rest of the lifecycle stays the same.

### 7.5 Timeouts and retries

Use three deadlines, and keep them consistent with Docling Serve's own limits:

1. **Client deadline:** connect timeout 5 s; read timeout 600 s.
2. **Service deadline:** `DOCLING_SERVE_MAX_DOCUMENT_TIMEOUT=600` and
   `DOCLING_SERVE_MAX_SYNC_WAIT=600` so the synchronous call cannot outlive the
   client.
3. **Worker backstop:** Celery soft/hard limits above the client deadline, or a
   per-file process kill if the call is local.

Docling Serve's default synchronous wait is 120 s and its document timeout
defaults to seven days. Leaving those defaults while the client waits 120 s is a
recipe for a gateway timeout on exactly the large scans the service is meant to
handle. Either raise all three values together, or switch long backfill jobs to
the `/async` endpoint and poll from Celery. Do not mix a short client timeout with
an unbounded server job.

Retry rules:

- retry `408`, `429`, `500`, `502`, `503`, `504`;
- do not retry `400`, `413`, `415`, `422` unless the error body identifies a
transient condition;
- cap attempts at 2–3 with exponential backoff and jitter;
- make retries idempotent by `(record_id, file_key, checksum, extractor_version)`;
- do not retry an encrypted or corrupt file forever.

If a record has many files, prefer one task per file, or at least a per-file
deadline inside the record task. The current per-record loop makes one slow file
delay all later files.

### 7.6 Service deployment

Add an internal Compose service:

```yaml
  docling:
    image: quay.io/docling-project/docling-serve-cpu:vX.Y.Z  # exact tag validated in Phase 1
    restart: unless-stopped
    expose:
      - "5001"
    # No ports: mapping. The app reaches it at http://docling:5001.
    read_only: true
    tmpfs:
      - /tmp
    environment:
      - "UVICORN_WORKERS=1"
      - "DOCLING_SERVE_API_KEY=${DOCLING_SERVE_API_KEY}"
      - "DOCLING_SERVE_MAX_FILE_SIZE=262144000"
      - "DOCLING_SERVE_MAX_NUM_PAGES=500"
      - "DOCLING_SERVE_MAX_DOCUMENT_TIMEOUT=600"
      - "DOCLING_SERVE_MAX_SYNC_WAIT=600"
      - "DOCLING_SERVE_ENG_LOC_NUM_WORKERS=1"
      - "DOCLING_SERVE_LOAD_MODELS_AT_BOOT=1"
      - "DOCLING_SERVE_ENABLE_UI=0"
      - "DOCLING_SERVE_ENABLE_CALLBACKS=false"
      - "DOCLING_SERVE_ENABLE_REMOTE_SERVICES=0"
      - "DOCLING_SERVE_ALLOW_EXTERNAL_PLUGINS=0"
      - "DOCLING_SERVE_LOG_FORMAT=json"
      - "DOCLING_NUM_THREADS=2"
      - "DOCLING_DEVICE=cpu"
    mem_limit: 4g
    cpus: 2
    healthcheck:
      test:
        - "CMD"
        - "python"
        - "-c"
        - "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5001/ready', timeout=5).read()"
      interval: 30s
      timeout: 5s
      retries: 5
      start_period: 180s
```

Do not publish port `5001` to the host. The service parses untrusted documents;
it should be reachable only on the internal network. On the same network, add a
rule that allows only the application and worker to reach `docling:5001`.

The published image already **bakes the model weights** under
`/opt/app-root/src/.cache/docling/models` (the `DOCLING_SERVE_ARTIFACTS_PATH`),
so do not mount an empty named volume over that directory: it would hide the
baked models and trigger a large download. Add a pre-populated volume only if
the deployment must override the baked model set, and point
`DOCLING_SERVE_ARTIFACTS_PATH` at it explicitly.

The image runs as user `1001`; keep that user. `read_only: true` plus a tmpfs at
`/tmp` is viable because the models and code are read-only, but verify startup on
the pinned tag: if the image writes elsewhere, set `DOCLING_SERVE_SCRATCH_PATH`
to a writable tmpfs path rather than removing the read-only protection.

Production hardening:

- keep the image's non-root user;
- read-only root filesystem with a writable scratch tmpfs;
- no network egress: callbacks, remote services and external plugins disabled;
- request body and file-size limits (`DOCLING_SERVE_MAX_FILE_SIZE`);
- page and document-time limits;
- MIME allowlist before parsing, enforced by the client;
- CPU/memory limits and a measured memory reservation;
- seccomp/AppArmor where available;
- `DOCLING_SERVE_API_KEY` shared only with the application;
- no file-store credentials in the service;
- no document text in logs;
- request ID propagation with `X-Docling-Log-RequestID`;
- pinned image tag and recorded extractor version;
- horizontal scaling of stateless synchronous replicas behind the Compose
  service name or a real load balancer, not Docling Serve's RQ engine.

### 7.7 Health and observability

Docling Serve exposes its own probes; use them instead of inventing aliases:

```text
GET /health          -> process alive
GET /ready           -> models loaded and ready for requests (503 until then)
GET /version         -> service and Docling versions
GET /v1/capabilities -> accepted presets, formats and limits
GET /docs            -> OpenAPI schema; keep for bring-up, restrict in production
```

Metrics:

- client-side requests by status/code;
- extraction duration histogram;
- pages/characters per request;
- timeout and retry counts;
- in-flight requests and local-engine saturation;
- container memory and CPU;
- service version.

Docling Serve's own telemetry is optional; the minimum viable view is the
application's client metrics plus container CPU, memory and readiness. Do not add
a Prometheus sidecar just for this POC.

Logs:

- request ID, file size, MIME, duration, outcome;
- **not** filenames if they are sensitive, and **never** extracted text;
- no stack traces containing document content.

### 7.8 Rollout plan

**Phase 0 — decide policy**

- Decide whether restricted-file text may leave the file store at all.
- If not, gate extraction before sending bytes to the service.
- Decide retention for extracted text and derived artifacts.

**Phase 1 — pin the contract and build a fake**

- Choose and pin an exact `docling-serve-cpu` tag; capture `/openapi.json` and
  `/version` from that image.
- Build a fake server that implements `/v1/convert/file` and returns success,
  partial, skipped, timeout, corrupt and 503 responses.
- Add contract tests for the client and the error mapping.

**Phase 2 — service bring-up**

- Add the pinned image to `docker-services.yml`; do **not** write a custom parser
  image.
- Verify `/docs`, the multipart field names, `to_formats=text`, and the page and
  size option names against the pinned tag.
- Set file-size, page, document-time and sync-wait limits.
- Confirm the baked models are used and no empty volume hides them.
- Enable JSON logs and request-ID propagation.

**Phase 3 — client integration**

- Add `HttpDoclingExtractor`.
- Add configuration and secret handling.
- Keep `DoclingExtractor` as the default/fallback.
- Add Compose service and internal DNS.

**Phase 4 — failure and load testing**

- Test encrypted, corrupt, empty, oversized, scanned and 500-page PDFs.
- Test service down, slow response, and restart.
- Test concurrent extractions against memory/CPU limits.
- Verify no text appears in logs.
- Verify timeout rows are written, retried and eventually marked `failed`.

**Phase 5 — canary and rollback**

- Enable the HTTP extractor for a small record set.
- Compare text output and search results against the local extractor.
- Monitor p95 duration, failure rate, queue depth and memory.
- Keep a config switch to revert to `DoclingExtractor`.
- Only then enable for all new records and run a controlled backfill.

### 7.9 Acceptance criteria

The design is ready when all of these are true:

1. A normal PDF returns text and provenance.
2. A password-protected PDF returns `encrypted`, not a generic failure.
3. A corrupt PDF returns `corrupt`.
4. A timeout returns `timeout` and does not hang the worker.
5. A file over the size limit returns `too_large` before parsing.
6. A document over the page limit returns usable text with `partial_success`
   and `truncated: true`.
7. A service outage produces a retryable failure and a visible DB row.
8. Retries are bounded and idempotent.
9. No extracted text appears in logs, metrics or error messages.
10. The service is unreachable from the host and has no file-store credentials.
11. A restricted file is not sent to the service unless policy explicitly allows
    it.
12. The app can switch back to the local extractor without a code change.
13. Compose uses a pinned `docling-serve-cpu` tag, not `latest`, and the exact
    `/version` output is recorded with the extracted rows.
14. Model weights come from the image or a pre-populated path, not an empty
    volume that would force a runtime download.

### 7.10 What I would not do

- Do not run Docling inside the web request or the uWSGI process.
- Do not write and maintain a custom Docling HTTP service unless the upstream
  image cannot meet a real requirement.
- Do not use the `latest` tag. Pin a version and treat its upgrade as a
  re-extraction event.
- Do not enable Docling Serve's RQ engine as a second scheduler beside Celery.
- Do not enable the Docling Serve UI in a shared environment.
- Do not mount an empty volume over the baked model cache.
- Do not let the service fetch a URL or a storage path from the request.
- Do not base64-encode the PDF if you can stream bytes; base64 adds overhead and
  hides size limits.
- Do not use Celery’s task time limit as the only per-file timeout.
- Do not publish the extractor port.
- Do not store text only in the service’s memory or logs.
- Do not return snippets from restricted files before checking content access.
- Do not call an extraction “successful” when it is partial or truncated.

---

## 8. Summary of concrete changes I would make

| Area | Current POC | Recommended next step |
|---|---|---|
| Extraction timeout | None | Per-file deadline at a process/HTTP boundary; Celery limit as backstop |
| Failure status | `success` / `failed` | Add `partial`, `empty`, `timeout`, `too_large`, `unsupported`, `encrypted`, `corrupt`, `extractor_error` |
| Failure metadata | Error string | Add `error_code`, `retryable`, `attempts`, `duration_ms`, `pages_processed`, `char_count`, `truncated` |
| Oversized/unsupported | Silent skip | Persist a visible skipped row |
| Partial/truncated output | Recorded as success | Mark `partial` and `truncated` |
| File access on search | `read` + `read_files` | Explicitly check `get_content_files`; keep record reauthorization |
| Restricted text at rest | Stored in DB/index | Policy gate or access-controlled encrypted store |
| Two-index performance | Per-hit loads | Batch authorization and candidate windows; benchmark p95 |
| Host ports | UI 5000, API 5001 | Keep API internal; publish only the frontend in production |
| Parent grouping | `parent_id` in table | Keep; use for family-wide sync/cleanup |
| Text artifact | DB + index only | Optional derived `.txt` store with ACL and lifecycle |
| Docling | In-process import | Pinned official `docling-serve-cpu` Compose service + `HttpDoclingExtractor`; local extractor fallback |

No code changes were made for these recommendations. This document describes the
current behaviour and the design I would implement next.
