# `index_record`: what "the row" is, and what "re-project" means

Two questions about the flow:

```
index_record(record_id)
   ├─ 0. feature disabled?               → return 0
   ├─ 1. load record (with deleted)       → deleted? remove_record, stop
   ├─ 2. eligible files = mimetype/extension allowlist + has_content
   ├─ 3. rows for files no longer present → delete row + document + extracted txt
   ├─ 4. for every eligible file:
   │       ├─ cached?        checksum + extractor name + extractor version match
   │       │                  and the sidecar still exists  → re-project, next
   │       ├─ too large?     > RDM_FULLTEXT_MAX_FILE_SIZE  → drop row + doc + extracted txt
   │       ├─ extract        → Docling Serve
   │       │                  ExtractionError → row(status="failed") + drop old doc/sidecar
   │       ├─ write sidecar  → atomic, UTF-8, 0640
   │       ├─ upsert row     → text_path + extraction metadata
   │       └─ index document → id = "<record_id>:<file_key>"
   └─ 5. sync_parent        → re-project every version of the parent
```

1. **What is "the row"?** — a PostgreSQL row in `rdm_fulltext_files`, one per
   *(record version, file key)*, holding extraction metadata and the path of the
   sidecar. Not the file, not the text, not the search document.
2. **What does `sync_parent` re-project, and why every version?** — it rebuilds
   the OpenSearch documents from the persisted rows and sidecars (no extraction),
   because a document embeds record-level state (`is_latest`, `version`, `title`,
   `access`) that changes when *another* version is published.

---

## 0. The three layers, so the words stop colliding

One extracted file produces three different things, in three different places:

| Layer | Lives in | Identified by | Holds |
| --- | --- | --- | --- |
| **row** | PostgreSQL table `rdm_fulltext_files` | `(record_id, file_key)` | provenance + `text_path` |
| **sidecar** | filesystem, `<root>/<id[:2]>/<id[2:4]>/<id>/<key>.txt` | `text_path` (relative) | the extracted text itself |
| **document** | OpenSearch index behind `RDM_FULLTEXT_INDEX` | `"<record_id>:<file_key>"` | text + title + access snapshot + `is_latest` |

The row is the **source of truth for "we have extracted this file"**. The sidecar
is the **payload**. The document is a **projection** — a denormalised copy built
from the other two plus the record's current state, made because OpenSearch is
what answers queries.

That is why every step in the flow touches a different subset of the three, and
why "delete the row" is never the same operation as "delete the document".

---

## 1. The row: `RDMFulltextFile` → `rdm_fulltext_files`

`invenio_rdm_records/fulltext/models.py:17`

| Column | Meaning |
| --- | --- |
| `id` | surrogate primary key |
| `record_id` | UUID of **one record version** (not the parent, not the PID) |
| `parent_id` | UUID of the parent record — denormalised so `sync_parent` can find sibling versions with one indexed query |
| `record_pid` | human-readable PID, for operators and the CLI |
| `version_index` | `record.versions.index` at extraction time (1, 2, 3 …) |
| `file_key` | the file's key inside the record bucket, e.g. `AI.in.Sport.pdf` |
| `file_id` | UUID of the `FileInstance` (the bytes object), nullable |
| `text_path` | relative path of the sidecar, e.g. `ab/cd/<uuid>/AI.in.Sport.pdf.txt`; `NULL` for a failed extraction |
| `status` | `"success"` or `"failed"` |
| `error` | failure message, truncated to 4000 chars |
| `extraction` | JSON: `checksum`, `extractor`, `extractor_version`, `text_checksum`, `mimetype`, `size`, `char_count`, `truncated`, `extracted_at` |

Constraints (`models.py:22`): `UNIQUE (record_id, file_key)`, plus indexes on
`record_id` and `parent_id`.

**One row per record version, not per record.** "Two PDFs each" means two *per
version*, not two in total: every version carries its own copy of `a.pdf` and
`b.pdf`, so three versions give six distinct file objects, and therefore six
rows, six sidecars and six documents.

| version | `record_id` | `file_key` | checksum |
| --- | --- | --- | --- |
| v1 | `…v1` | `a.pdf` | `sha1:111…` |
| v1 | `…v1` | `b.pdf` | `sha1:222…` |
| v2 | `…v2` | `a.pdf` | `sha1:333…` |
| v2 | `…v2` | `b.pdf` | `sha1:444…` |
| v3 | `…v3` | `a.pdf` | `sha1:555…` |
| v3 | `…v3` | `b.pdf` | `sha1:666…` |

Six rows, not three: the same key in two versions is two different objects. The
count is per *(version, file)* pair, so a version that dropped `b.pdf` simply
contributes one row instead of two. `record_id` is the version's UUID because
that is what owns the file bucket — v2's `a.pdf` is a different object with a
different checksum from v1's `a.pdf`, and both must stay searchable (or not)
independently.

### What the row is *not*

- **Not the record's file entry.** `record.files.entries[key]` is the RDM file
  record (bucket object version, size, checksum, mimetype). The row *references*
  it by `file_id` and copies its checksum; it does not replace it.
- **Not the text.** The text is in the sidecar. The row only stores where it is
  (`text_path`) and how it was produced (`extraction`). This is the whole point of
  the design: PostgreSQL never holds document text.
- **Not the search document.** The document is rebuilt from the row + sidecar +
  record; the row survives a full index rebuild, the document does not.

### The four places the flow says "row"

#### Step 3 — "rows for files no longer present"

```python
stale_rows = [
    row for row in repository.list_for_record(record.id)
    if row.file_key not in current_keys
]
```

`repository.list_for_record(record.id)` (`repository.py:66`) is
`SELECT * FROM rdm_fulltext_files WHERE record_id = :record_id`. `current_keys`
is the set of keys that are eligible **now**. Any row whose `file_key` is not in
that set is stale: the file was removed, replaced, or stopped being eligible
(mimetype changed, `has_content` false).

For each stale row the service does three things, in this order:

1. `db.session.delete(row)` + one `db.session.commit()` — the row goes first, so a
   crash later cannot leave a row pointing at a sidecar that no longer exists.
2. `index.delete_file(record_id, file_key)` — delete the document by its stable id.
3. `self._delete_text_path(text_path, record_id, file_key)` — unlink the sidecar
   (idempotent: `FulltextTextStore.delete` returns `False` if the file is gone,
   and recomputes the path from `record_id`/`file_key` when `text_path` is `NULL`).

Note the row is deleted even if the file still exists but is no longer eligible —
eligibility is part of the cache key, not just a filter.

#### Step 4 — "too large"

```python
if file_record.file.size > self.config["RDM_FULLTEXT_MAX_FILE_SIZE"]:
    old_text_path = row.text_path if row is not None else None
    repository.delete_for_file(record.id, file_key)
    db.session.commit()
    index.delete_file(record.id, file_key)
    self._delete_text_path(old_text_path, record.id, file_key)
```

Same row, different reason. The comment in the code explains why it is a
*deletion* and not just a `continue`: a file can be **replaced** by a larger one
in a new version, and then the previous extraction would stay searchable with
stale text. So the row, the document and the sidecar are removed, and the file
simply has no full-text entry until it is small enough.

`repository.delete_for_file` (`repository.py:130`) is a bulk
`DELETE … WHERE record_id = … AND file_key = …`; it is a no-op if no row exists
(first time a large file is seen).

#### Step 4 — `ExtractionError` → `row(status="failed")`

```python
repository.mark_failed(record, file_record, exc, {"extractor": self.extractor.name})
db.session.commit()
index.delete_file(record.id, file_key)
if row is not None:
    self._delete_text(row)
```

`mark_failed` (`repository.py:95`) creates the row if it does not exist, or
updates it, and sets:

- `status = "failed"`
- `error = str(exc)[:4000]`
- `text_path = NULL`
- `extraction = {"extractor": name}` — deliberately *not* a full provenance
  record, because there is no text to describe

This row is **not a cache entry**. The cache check requires
`row.status == "success"`, so the next `index_record` run will try the extraction
again. The failed row exists so that:

- an operator can see *which* files failed and why (`SELECT … WHERE status =
  'failed'`), instead of the failure existing only in worker logs;
- a failed file has no document (the old one is deleted) — a record whose PDF
  failed to extract must not keep serving the text of the PDF it replaced.

#### Step 4 — "upsert row"

```python
row = repository.upsert(record, file_record, text_path, extraction)
db.session.commit()
```

`upsert` (`repository.py:76`) is `get()` then create-or-update, keyed by
`(record_id, file_key)`. It writes `parent_id`, `record_pid`, `version_index`,
`file_id`, `text_path`, `status = "success"`, `error = None`, and the full
`extraction` dict.

The ordering matters and is deliberate:

1. sidecar written first (`text_store.write`, atomic `mkstemp` → `fsync` →
   `os.replace`),
2. then the row committed,
3. then `index.index_row(record, row, text)`.

If the row commit fails, the sidecar is deleted in the `except` and the exception
re-raised — no orphan text, no row without text. If the *index* call fails, the
row and sidecar stay: the next run hits the cache and re-projects, which is
cheaper than re-extracting.

#### Why `upsert` and not `insert`

1. **The failure path already created a row.** `mark_failed` inserts a row with
   `status="failed"` and `text_path=NULL`. The next run must turn that row into a
   success row. With insert-only, the unique constraint would reject it and one
   transient Docling error would leave the file unsearchable forever.
2. **`index_record` is idempotent by design.** It runs on every publish, edit,
   restore, backfill and retry, always for the same `(record_id, file_key)`. A
   plain insert raises `IntegrityError` on the second run, so every re-index
   would fail — and `TaskOp` runs after commit, where that failure is visible to
   the user as a failed publish.
3. **The row is mutable state, not an event.** `file_id`, `text_path`, `status`,
   `error`, `extraction`, and the denormalised `parent_id` / `record_pid` /
   `version_index` all change while the identity stays the same. Insert-only
   would force delete+insert, which loses the primary key and opens a window in
   which the row — and the document built from it — does not exist.
4. **It is the cache.** A cache entry is overwritten when its value changes. A
   replaced file must update `extraction.checksum`, otherwise the cache check
   never matches, the file is re-extracted on every run, and the result is never
   stored.

Caveat: this is `get()` then create-or-update, not `INSERT … ON CONFLICT DO
UPDATE`. It is not atomic. Two workers indexing the same version concurrently can
both see no row, and one loses at flush with an `IntegrityError` — the unique
constraint prevents duplicate rows, not the error. In practice one version is
indexed by one task at a time; if that stops being true, the fix is
`postgresql.insert(...).on_conflict_do_update(index_elements=["record_id",
"file_key"])`, which also returns the row.

### Transaction boundaries: why `db.session.commit()` sits where it does

`index_record` runs from `TaskOp` — after the request's unit of work has already
committed — or from the CLI. There is no ambient transaction to join, so the task
owns its transaction and must commit explicitly. Direct `db.session.commit()` in
task code is the project's convention (`services/iiif/tasks.py:21,30`,
`collections/tasks.py:25`, `requests/access/tasks.py:21`); `@unit_of_work()` is
for request-scoped services, not for a task that makes HTTP calls to Docling and
writes to OpenSearch.

Wrapping the whole loop in one transaction would be worse, not better:

- the transaction would stay open for the duration of every Docling call
  (seconds to minutes), holding a connection and a snapshot;
- the sidecar write and the OpenSearch write cannot be rolled back, so a late
  failure would roll back rows whose documents already exist;
- `sync_parent` discovers versions *through* `rdm_fulltext_files` (`DISTINCT
  record_id WHERE parent_id`), so a rollback that removes every row of the
  version makes the version invisible to `sync_parent` even though its documents
  are in the index.

Hence one commit per file, always **before** the index call. The database is the
source of truth; the index is derived. If the index call fails, the row survives
and the next run re-projects from the sidecar (cache hit). The reverse order
would leave documents with no row, which only `delete_by_record` /
`delete_by_parent` would ever clean up.

The failure path commits too, on purpose: `mark_failed` must survive the failed
operation, otherwise the failure is invisible and the row (with `text_path =
NULL`) never exists.

### Why the row exists at all

Three jobs, none of which the index can do:

1. **Cache key.** The expensive step is Docling. The row records the inputs that
   determine the output — `extraction.checksum` (the file's checksum),
   `extraction.extractor`, `extraction.extractor_version`. A hit requires all
   three to match *and* `status == "success"` *and* `text_path` set *and* the
   sidecar to be readable (`_project_row` returns `False` on `FileNotFoundError`,
   which falls through to re-extraction). Change the extractor version and every
   file is re-extracted on the next pass — that is the intended upgrade path.
2. **Pointer to the payload.** `text_path` is what lets the index be rebuilt, or
   access metadata be refreshed, without touching the extractor.
3. **The set of versions that have text.** `sync_parent` needs exactly this:
   `SELECT DISTINCT record_id FROM rdm_fulltext_files WHERE parent_id = …`.

### Lifecycle in one table

| Event | Row | Sidecar | Document |
| --- | --- | --- | --- |
| extraction succeeds | upsert, `status="success"` | written | indexed |
| extraction fails | upsert, `status="failed"`, `text_path=NULL` | old one deleted | deleted |
| file removed / no longer eligible | deleted | deleted | deleted |
| file replaced, same key, new checksum | updated by `upsert` after re-extraction | overwritten at the same path | overwritten at the same id |
| file exceeds size limit | deleted | deleted | deleted |
| record version deleted | `delete_for_record` | deleted | `delete_by_record` |
| record version restored | recreated by `index_record` | re-extracted (the old one was deleted) | re-indexed |

---

## 2. `sync_parent`: what "re-project" means

### Projection

A document is built by `repository.to_search_document(record, row, content)`
(`repository.py:39`) from three inputs:

| Input | Fields it contributes |
| --- | --- |
| **the record version, live** | `record_id`, `parent_id`, `record_pid`, `version`, `is_latest`, `title`, `access` (protection, embargo, owners) |
| **the row** | `file_key`, `file_id`, `extraction` |
| **the sidecar** | `content` |

Two of those inputs are *live record state*, not stored extraction output:
`is_latest` and `access`. They can change while the text does not.

**Re-projecting** = rebuilding the document from the row and the sidecar with the
record's *current* state, and writing it to the same document id
(`"<record_id>:<file_key>"`, `index.py:26`). It is an idempotent upsert of the
same document: no duplicate, no new id, no extractor call.

The code path is `_project_row` (`service.py:414`):

```python
content = self.text_store.read(row.text_path)   # FileNotFoundError → return False
index.index_row(record, row, content)           # rebuild + overwrite the doc
return True
```

That is the "cached? → re-project" branch in step 4, and it is also what
`sync_parent` ends up doing for every version.

### Why it is needed at all

Because `is_latest` is embedded in every document, and it is a property of the
**version set**, not of the version being indexed.

Concretely, with the default search filter
(`service.py:291`: `{"term": {"is_latest": True}}` unless `all_versions=True`):

- v1 is published → its documents say `is_latest: true`.
- v2 is published → `index_record(v2)` writes v2's documents with
  `is_latest: true`. Nothing in that call touches v1's documents, which still say
  `is_latest: true`.
- Without `sync_parent`, a search now returns **both** v1's and v2's text as
  current. The user sees the old version's PDF text ranked next to the new one,
  and the "latest" filter is a lie.

`sync_parent` fixes exactly that: after the new version's rows and documents
exist, it walks the sibling versions and rewrites their documents with
`is_latest: false`.

### Why *every* version of the parent

Because the flag that changed belongs to all of them. Publishing v3 makes v2
non-latest; v1 was already non-latest but its documents are rebuilt anyway,
because the service does not know which documents are stale without reading them.

The set is not "all versions in the system" and not "all versions of the record"
either — it is **the versions that have at least one row**:

```python
record_ids = [
    row.record_id
    for row in db.session.query(RDMFulltextFile.record_id)
    .filter_by(parent_id=parent_id).distinct().all()
]
for record_id in record_ids:
    self.index_record(str(record_id), sync_parent=False)
```

A version with no extracted text has no documents, so there is nothing to
re-project. A version whose rows were deleted (deleted record) is not in the set
either — its documents were removed by `delete_by_record`.

### Why it lives inside `index_record` and not in its own task

Ordering. The docstring says it directly:

> Parent synchronization is part of the same operation so an asynchronous worker
> cannot update version flags before the new rows exist.

If `sync_parent` ran as a separate task, there would be a window in either order:

- **sync first** → v2's documents are marked `is_latest: false` (or v1's are
  flipped) before v2's documents exist → the record disappears from default
  search for the duration;
- **sync later** → a window where two versions are both `is_latest: true`.

Running it at the end of the same task means: v2's rows and documents exist
before any version's flag flips. The projection is never observably inconsistent,
only eventually consistent with the publish.

The recursion guard is the `sync_parent=False` argument: without it, each
`index_record` inside the loop would call `sync_parent` again, which would call
`index_record` again, forever.

### What `sync_parent` is *not*

- **Not re-extraction.** Every version goes through the cache branch: checksum,
  extractor name and version match, so `_project_row` reads the sidecar and
  rewrites the document. The extractor is not called.
- **Not a full reindex.** It only visits versions that have rows for this parent.
- **Not free.** Each visited version runs the whole `index_record` body: it
  re-lists the record's files, reconciles stale rows, re-reads every sidecar and
  rewrites every document. For a record with 20 versions × 5 files, one publish
  causes ~100 document writes and ~100 sidecar reads, of which only the handful
  whose `is_latest` actually changed needed writing.

That last point is the known cost of the design. The cheaper alternatives, not
implemented:

- compare the stored document's `is_latest` with the record's before writing, and
  skip the write when equal;
- one `update_by_query` on `parent_id` setting `is_latest` (the index module
  already has `update_by_record` for the access-refresh case, `index.py:133`,
  currently unused).

### Worked example

Record `abc` with three versions, publishing v3 which contains only `a.pdf`:

| Step | Rows | Documents |
| --- | --- | --- |
| v1 published (`a.pdf`, `b.pdf`) | 2 rows for v1 | 2 docs, `is_latest: true` |
| v2 published (`a.pdf`, `b.pdf`) | +2 rows for v2 | +2 docs `true`; `sync_parent` rewrites v1's 2 docs → `false` |
| v3 published (`a.pdf`) | +1 row for v3 | +1 doc `true`; `sync_parent` rewrites v1 (2) + v2 (2) + v3 (1) = 5 docs |

After v3: 5 rows, 5 sidecars, 5 documents, exactly one of which has
`is_latest: true`. The v2 `b.pdf` row still exists — v2 is still a valid version
and its text is still searchable with `all_versions=True`.

### When `sync_parent` is skipped

- **CLI backfill** (`cli.py:515`) calls `index_record(record_id,
  sync_parent=False)` per record. That is correct: each version is projected with
  its own live `is_latest` value, so no sibling needs rewriting. `sync_parent` is
  only needed when *one* version is re-projected and *another* version's flag has
  changed since.
- **`remove_record`** passes `parent_id` and calls `sync_parent` itself, because
  deleting the latest version makes the previous one latest again.
- **`refresh_record`** (access changes) re-projects one version only; access is
  per version, so no sibling is affected.

---

## 3. One-line answers

- **The row** is `rdm_fulltext_files`: one PostgreSQL row per *(record version,
  file key)* holding the extraction provenance and the sidecar's relative path.
  It is the cache key, the pointer to the text, and the list of versions that have
  text. The text is not in it.
- **Re-project** means rebuild the OpenSearch document from that row and its
  sidecar plus the record's current state — no extraction — because the document
  embeds `is_latest`, `version`, `title` and `access`, which change when another
  version is published.
- **Every version of the parent** because `is_latest` is a property of the version
  set: publishing v3 invalidates v2's flag, and the service discovers the affected
  versions from the rows (`DISTINCT record_id WHERE parent_id = …`) rather than
  guessing.
