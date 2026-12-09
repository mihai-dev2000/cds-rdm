# Full-text search for CDS-RDM — implementation walkthrough

A guided tour of what was built: the decision, the components, the four flows,
and the code that implements each one. Read top to bottom; each section builds on
the previous one and section 14 closes the loop in one slide.

*For a ten-minute talk: sections 1–4, then the demo, then section 14. Sections
5–13 are the answers to whatever the audience asks next.*

**The idea in one paragraph.** Every published record file that can carry text is
converted to plain text by a Docling Serve container. The text is written to a
`.txt` file next to nothing — a sidecar on a shared volume, `AI.in.Sport.pdf` →
`AI.in.Sport.pdf.txt` — and PostgreSQL stores only its path plus extraction
metadata. A separate OpenSearch index holds one document per file, indexed by the
record id and file key, and every search hit is re-authorized against the current
RDM record before it is returned. The record itself is never touched: no new field,
no extra media file, no text column.

---

## 1. The constraint that shaped everything

The original requirement:

> do not store extracted text in postgres db, store the extracted file to txt file
> as I said, `AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`, with best practice.

That single sentence rules out the obvious implementation (a `content` column on the
`rdm_fulltext_files` table) and forces three separate concerns to be named:

| Concern | Where it lives now | Why there |
| --- | --- | --- |
| The text itself | `.txt` sidecar on a shared volume | Can be megabytes per file; does not belong in a row, a backup, or a replica |
| Extraction provenance | `rdm_fulltext_files` (PostgreSQL) | Small, queryable, transactional; tells us what was extracted, when, with which engine |
| Findability | `fulltext-files` OpenSearch index | A rebuildable projection, never the source of truth |

The word "best practice" is doing real work here: a sidecar is only acceptable if
the path is reproducible, the write is atomic, and the database can disagree with
the disk without corrupting the record.

---

## 2. The map

Three stores, one worker, and one seam for the extraction engine.

```
publish / embargo lift
        │
        ▼
FullTextProcessor                     ← registered in RDM_RECORD_FILE_PROCESSORS
        │  uow.register(TaskOp(...))
        ▼
TaskOp.on_post_commit → Celery         ← nothing runs inside the request
        │
        ▼
FulltextService.index_record(record_id)
        │
        ├─ eligible files ──► Docling Serve ──► text
        ├─ text ────────────► fulltext/<rid[:2]>/<rid[2:4]>/<rid>/<key>.txt
        ├─ provenance ──────► rdm_fulltext_files  (text_path + metadata)
        └─ content ─────────► fulltext-files index  (one document per file)
                                     │
                                     ▼
                          /search/fulltext   (re-authorized per hit)

delete / restore
        │
        ▼
FulltextComponent ──TaskOp──► remove_record / index_record
```

The files that implement it, all in `invenio-rdm-records`:

```
invenio_rdm_records/
├── fulltext/
│   ├── extractors.py       # TextExtractor ABC, ExtractionError, Docling clients
│   ├── service.py          # FulltextService: policy, cache, indexing, search
│   ├── storage.py          # FulltextTextStore: the .txt sidecars
│   ├── models.py           # RDMFulltextFile: one row per record file
│   ├── repository.py       # row queries + OpenSearch document shape
│   ├── index.py            # index/alias management, per-file documents
│   └── tasks.py            # thin Celery wrappers around the service
├── records/processors/
│   └── fulltext.py         # FullTextProcessor (publish, embargo lift)
├── services/components/
│   └── fulltext.py         # FulltextComponent (delete, restore only)
└── alembic/
    └── 1796642553_store_fulltext_text_in_files.py   # +text_path, -content
```

The deployment side lives in `cds-rdm`: `invenio.cfg` (enable + configure the
extractor), `docker-services.yml` (the `docling` service), and
`docker-compose.full.yml` (the shared `fulltext_data` volume).

---

## 3. Flow A — from publish to a queued task

Extracted text is a *derived artefact of a record's files*, so it follows the
same lifecycle as every other file-derived artefact in InvenioRDM. That is not a
coincidence: it is the repository's existing extension point, and using it means
we add no new trigger machinery.

```python
# invenio_rdm_records/records/processors/fulltext.py
class FullTextProcessor(RecordFilesProcessor):
    """Schedule extraction and indexing whenever a record is published."""

    @property
    def service(self):
        """Return the full-text service, which owns the eligibility policy."""
        return current_rdm_records.fulltext_service

    def _can_process(self, draft, record) -> bool:
        if not self.service.enabled:
            return False
        return bool(self.service.eligible_files(record)) or bool(
            repository.list_for_record(record.id)
        )

    def _process(self, draft, record, uow=None):
        if uow is None:
            return
        uow.register(
            TaskOp(tasks.index_record, record_id=str(record.id), sync_parent=True)
        )
```

Registration is a one-line change to the service config:

```python
# invenio_rdm_records/services/config.py
record_file_processors = FromConfig(
    "RDM_RECORD_FILE_PROCESSORS",
    default=[TilesProcessor(), FullTextProcessor()],
)
```

Three things are worth pointing at when presenting this:

1. **`TaskOp` is Invenio's own operation.** It runs `on_post_commit` →
   `apply_async`, so the worker only ever sees a committed record and a final
   file set. There is no half-uploaded draft to race against.
2. **`_can_process` is the cheap gate.** A publish with no eligible file and no
   existing rows queues nothing at all. The second half of the condition matters:
   a record whose files all became ineligible still needs a run to drop its stale
   rows.
3. **The processor decides *whether*, the service decides *what*.** Eligibility,
   caching, truncation and index documents stay in one place, so the processor
   cannot drift from the worker.

Why not the simpler-looking "call it from `publish`" we had before? Because
that was a second, parallel mechanism doing what the file-processor hook already
does. One hook, one ordering, one place to look.

### The one deliberate exception

Publishing and embargo lifts go through the processor. **Delete and restore do
not**, because they are not part of the file-processor lifecycle — the processor
component only implements `publish` and `lift_embargo`. Our index is separate
from the record index, so a soft-deleted record would otherwise stay searchable
forever, and a restored one would keep `is_latest: false`. Hence a small
component that does nothing else:

```python
# invenio_rdm_records/services/components/fulltext.py
class FulltextComponent(ServiceComponent):
    """Schedule full-text index maintenance for deleted and restored records."""

    def _register(self, task, **kwargs):
        service = getattr(self.service, "fulltext_service", None)
        if service is not None and service.enabled:
            self.uow.register(TaskOp(task, **kwargs))

    def delete_record(self, identity, data=None, record=None, **kwargs):
        self._register(
            tasks.remove_record,
            record_id=str(record.id),
            parent_id=str(record.parent.id),
        )

    def restore_record(self, identity, record=None, **kwargs):
        self._register(tasks.index_record, record_id=str(record.id), sync_parent=True)
```

Both paths still go through `TaskOp`; neither does work inside the request.

---

## 4. Flow B — what the worker actually does

The Celery tasks are one line each, so the logic is testable without a broker:

```python
# invenio_rdm_records/fulltext/tasks.py
@shared_task(ignore_result=True)
def index_record(record_id, sync_parent=True):
    return _service().index_record(record_id, sync_parent=sync_parent)
```

`FulltextService.index_record` is the whole story of one record version:

```
index_record(record_id)
   │
   ├─ 0. feature disabled?               → return 0
   ├─ 1. load record (with deleted)       → deleted? remove_record, stop
   ├─ 2. eligible files = mimetype/extension allowlist + has_content
   ├─ 3. rows for files no longer present → delete row + document + sidecar
   ├─ 4. for every eligible file:
   │       ├─ cached?        checksum + extractor name + extractor version match
   │       │                  and the sidecar still exists  → re-project, next
   │       ├─ too large?     > RDM_FULLTEXT_MAX_FILE_SIZE  → drop row + doc + sidecar
   │       ├─ extract        → Docling Serve
   │       │                  ExtractionError → row(status="failed") + drop old doc/sidecar
   │       ├─ write sidecar  → atomic, UTF-8, 0640
   │       ├─ upsert row     → text_path + extraction metadata
   │       └─ index document → id = "<record_id>:<file_key>"
   └─ 5. sync_parent        → re-project every version of the parent
```

The two most interesting blocks, verbatim:

```python
# Cache: the file is unchanged and the engine is unchanged → no re-extraction.
if (
    row is not None
    and row.status == "success"
    and row.text_path
    and extraction.get("checksum") == checksum
    and extraction.get("extractor") == self.extractor.name
    and extraction.get("extractor_version") == self.extractor.version
):
    if self._project_row(record, row):   # reads the sidecar, reindexes
        indexed += 1
        continue
```

```python
# Failure: empty or broken extraction is a failed row, never a silent success.
except ExtractionError as exc:
    repository.mark_failed(record, file_record, exc, {"extractor": self.extractor.name})
    db.session.commit()
    index.delete_file(record.id, file_key)
    if row is not None:
        self._delete_text(row)
```

Three guarantees worth stating out loud:

- **Extraction result and row are consistent.** If the row write fails, the
  just-written sidecar is deleted; if the sidecar read fails later, the row is a
  cache miss and the file is extracted again.
- **Stale never survives.** A file that is removed, replaced by one that is no
  longer eligible (different type, or larger than `RDM_FULLTEXT_MAX_FILE_SIZE`),
  or whose extraction now fails loses its row, its document and its sidecar in
  the same operation. A replacement that is still eligible is re-extracted and
  overwrites all three instead.
- **`sync_parent` is inside the same task**, not a second one, so a worker cannot
  flip `is_latest` before the new rows exist.

---

## 5. The extracted txt file: `AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`

**Where this file lives is not decided yet.** What follows is what the code does
today — a `.txt` on a local volume (`RDM_FULLTEXT_TEXT_PATH`), one directory per
record version — not a final answer. The alternative still on the table is to
store the text as a media file on the record itself, which would give it the
bucket's backup, replication and retention story for free and make it reachable
through the record API. That is why this section is called "the extracted txt
file" and not "the sidecar": the name should not presuppose the answer. What
*is* settled is the contract any storage has to meet: one text per (version,
file), never in PostgreSQL, written atomically, deleted together with its row,
and readable by any worker so the index can be rebuilt without re-extraction.

```python
# invenio_rdm_records/fulltext/storage.py
def relative_path(self, record_id, file_key):
    record_id = str(record_id)
    key = _safe_key(file_key)          # sanitises each segment, appends ".txt"
    return PurePosixPath(record_id[:2]) / record_id[2:4] / record_id / key
```

```
/opt/invenio/var/instance/fulltext/
└── 1a/2b/1a2b3c4d-…-9f/
    ├── AI.in.Sport.pdf.txt
    └── dataset.csv.txt          ← flat inside the record, no nested dirs
```

Why this layout, if we keep it, in one line each:

- **Two-level sharding** keeps any one directory small on a busy instance.
- **The record UUID** means two versions of a record never share a path, so
  publishing a new version cannot overwrite the previous text.
- **The file key, flattened, with `.txt` appended** is the requirement, literally.
- **`_safe_segment`** replaces anything outside `[A-Za-z0-9._-]`, caps segments
  at 240 bytes with a hash suffix, and rejects `..`, absolute keys, and stored
  paths that resolve outside the root. A record file named `../../etc/passwd`
  cannot escape the volume.

Writes are atomic (`mkstemp` in the target directory, `fsync`, `os.replace`) and
mode `0640`. Deletion is idempotent and prunes empty directories, so an empty
`fulltext/` tree means an empty database table.

### If the text becomes a media file

The open questions, not the answers:

| Question | If the text is a media file | Today (sidecar on disk) |
| --- | --- | --- |
| Does it show up in the record? | Yes — media files are listed and downloadable, so every PDF gains a visible `.txt` sibling and the extracted text joins the public file list unless it is hidden. | No — invisible to the record API and the UI. |
| Which access rule applies? | Media files carry their own access and preview settings; the text must follow the PDF's access, not the record's, or a restricted PDF leaks through its text. | No separate ACL; the search document carries the access snapshot and is re-projected when it changes. |
| Who deletes it? | The media-file lifecycle: publish, delete a version, soft-delete and restore all have to handle the `.txt`, and a failed publish must not leave it behind. | `remove_record` / `delete_file` delete row, document and text in that order. |
| Does it count against quota? | Probably yes — it is a file in the record's storage, and a few MB of text per PDF is real space. | Not counted. |
| Can another worker read it? | Yes, if the bucket is shared object storage. | Only if the volume is shared (NFS / RWX PVC); a per-pod `emptyDir` breaks re-indexing. |
| Backup and restore | Comes with the record's bucket backup. | Needs its own volume backup, and a restore that keeps rows and text in sync. |
| Migration cost | Move existing sidecars into buckets and rewrite `text_path`. | None. |

The seam is deliberately narrow: `text_path` is a relative path and
`FulltextTextStore` (`storage.py`) is the only module that touches the
filesystem, so a bucket-backed store is a one-class change plus a data
migration — not a redesign of the flow.

### The lock, and Sebastian's proposal

The reason the media-file option is not a storage swap is the bucket lock: a
published record's bucket is locked, so writing a `.txt` into it means unlocking
it first. Sebastian's proposal is exactly that — the worker unlocks, writes the
text, and re-locks. Upstream makes the same three calls, but inside a publish
(`_publish_edit`, and `TilesProcessor.unlocked_bucket`), where the window is
bounded by the publish's own unit of work; a worker does it minutes later, on a
record users can still edit, and a crash between unlock and lock leaves the
bucket writable. The alternative that keeps the unlock out of our code is to
write the text through the media-files service, which costs one full publish per
file and must never publish a curator's draft.

**Open question: do we go Sebastian's path?** If the text has to live in the
record, the choice is between his direct unlock → write → lock in the worker
(simple, but a background mutation of a published bucket) and routing the write
through a media-files publish (no unlock of ours, but one publish per file and a
draft-collision problem). This is the one decision in this section that changes
the shape of the code rather than just the storage backend, and it is still open.

---

## 6. The row: provenance, not text

```python
# invenio_rdm_records/fulltext/models.py
class RDMFulltextFile(db.Model, db.Timestamp):
    __tablename__ = "rdm_fulltext_files"
    __table_args__ = (
        db.UniqueConstraint("record_id", "file_key", name="uq_rdm_fulltext_files_record_file"),
    )

    record_id = db.Column(UUIDType, nullable=False)
    parent_id = db.Column(UUIDType, nullable=False)
    record_pid = db.Column(db.String(255), nullable=False)
    version_index = db.Column(db.Integer, nullable=False, default=1)
    file_key = db.Column(db.String(255), nullable=False)
    file_id = db.Column(UUIDType, nullable=True)
    text_path = db.Column(db.String(1024), nullable=True)   # ← the only pointer
    status = db.Column(db.String(20), nullable=False, default="success")
    error = db.Column(db.Text, nullable=True)
    extraction = db.Column(db.JSON, nullable=False, default=dict)
```

The migration is the whole "no text in PostgreSQL" decision, in five lines:

```python
# invenio_rdm_records/alembic/1796642553_store_fulltext_text_in_files.py
def upgrade():
    op.add_column("rdm_fulltext_files", sa.Column("text_path", sa.String(length=1024), nullable=True))
    op.drop_column("rdm_fulltext_files", "content")
```

The `extraction` JSON is what makes the cache trustworthy:

```json
{
  "extractor": "docling-serve",
  "extractor_version": "docling-serve-1.41.0",
  "checksum": "md5:…",
  "text_checksum": "sha256:…",
  "mimetype": "application/pdf",
  "size": 812345,
  "char_count": 41822,
  "truncated": false,
  "extracted_at": "2026-12-08T…"
}
```

Swap the extractor, upgrade the container, or replace the file, and the cache
invalidates itself. `status="failed"` plus `error` is the operator's view of a
document Docling could not read — no silent gap in the index.

---

## 7. The index: one document per file

```python
# invenio_rdm_records/fulltext/index.py
def document_id(record_id, file_key):
    return f"{record_id}:{file_key}"
```

The document is the search projection, not the content store:

```python
# invenio_rdm_records/fulltext/repository.py
def to_search_document(record, row, content):
    return {
        "record_id": str(record.id),
        "parent_id": str(record.parent.id),
        "record_pid": record.pid.pid_value,
        "version": record.versions.index,
        "is_latest": bool(record.versions.is_latest),
        "file_key": row.file_key,
        "file_id": str(row.file_id) if row.file_id else None,
        "title": record.metadata.get("title", ""),
        "content": content,
        "access": record_access(record),   # snapshot, not a permission decision
        "extraction": row.extraction or {},
    }
```

`fulltext-files` is an alias, exactly like the record index, so a mapping change
is a new physical index (`-v1.0.0`) plus an alias swap. Everything in it can be
rebuilt from the sidecars without invoking Docling again.

---

## 8. Flow C — search, and the two layers of access control

```python
# invenio_rdm_records/fulltext/service.py
body = {
    "query": {"bool": {"must": [query], "filter": filters}},   # filters: is_latest
    "from": (page - 1) * size,
    "size": size,
    "highlight": {
        "pre_tags": [""], "post_tags": [""],                   # never inject HTML
        "fields": {"content": {"fragment_size": 220, "number_of_fragments": 3}},
    },
}
```

`q` is a `simple_query_string` over `content^2` and `title`, `and` operator,
`lenient`, so a user typing an unbalanced quote gets results, not a 500.

The `/search/fulltext` page in `invenio-app-rdm` is a thin caller of this method
— it renders results and decides nothing about access. Every hit is then checked
again, one by one:

```python
def _authorized_record(self, identity, source, all_versions):
    record = RDMRecord.get_record(source["record_id"])
    if record.deletion_status.is_deleted:
        return None
    if not all_versions and not record.versions.is_latest:
        return None
    self.records_service.require_permission(identity, "read", record=record)
    self.records_service.require_permission(identity, "read_files", record=record)
    return record
```

This is the part to emphasize, because it is where the design differs from the
usual "index access metadata and filter on it" approach:

- The `access` snapshot stored in OpenSearch is **not** the access decision. It
  exists for pre-filtering and cleanup, and it is data copied at extraction time,
  so it cannot be trusted a second later.
- Permission is decided **at query time, on the live record**, using RDM's own
  permission policy — the single source of truth. A record restricted after
  extraction, an embargo that expired, a deleted record: all handled by the same
  two `require_permission` calls.
- `total` is the number of **authorized hits on this page**, not the raw index
  count. Returning the latter would leak how often a term appears in records the
  caller cannot read.

---

## 9. Flow D — the awkward edges

Most of the complexity is not in the happy path; it is here. This table is the
part that answers "what happens if…".

| Event | Trigger | What happens |
| --- | --- | --- |
| File replaced in a draft, then published | `FullTextProcessor` | New checksum → cache miss → re-extract; old sidecar and document replaced |
| File deleted from a draft, then published | `FullTextProcessor` | Stale row dropped; document and sidecar deleted |
| File grows past `MAX_FILE_SIZE` | `FullTextProcessor` | Row, document and previous sidecar deleted — no stale text stays searchable |
| Extraction fails or returns empty | `FullTextProcessor` | `status="failed"` row with the error; document and old sidecar removed |
| Record soft-deleted | `FulltextComponent.delete_record` | `remove_record`: rows, documents, sidecars gone |
| Record restored | `FulltextComponent.restore_record` | `index_record` rebuilds rows, sidecars and documents (delete removed them, so this re-extracts) |
| New version published | `FullTextProcessor` + `sync_parent` | New text for the new version; `is_latest` flipped on every version |
| Embargo lifted | `FullTextProcessor` | Cache hit → the same sidecar is re-projected with the new access snapshot, no re-extraction |
| Sidecar missing (volume restored, disk lost) | `index_record` | Treated as a cache miss and re-extracted |

Two of these are easy to get wrong, and both are handled by the *same*
operation rather than by a cleanup job:

- **"Empty means failure"** is enforced by the extractor contract, not by the
  service. A truncated or scanned PDF that yields nothing becomes a visible
  failure, not a `success` row with `char_count: 0`.
- **`sync_parent` never re-extracts.** It calls `index_record(..., sync_parent=False)`
  for each version, which hits the checksum cache. Only the `is_latest` flag and
  the access snapshot change.

---

## 10. The extractor seam

One interface, one error type. Deployments choose the engine, not the code path.

```python
# invenio_rdm_records/fulltext/extractors.py
class ExtractionError(Exception):
    """Raised when a document cannot be converted to non-empty text."""


class TextExtractor(ABC):
    name = "abstract"
    version = "1"

    def extract(self, stream, *, filename=None, mimetype=None):
        if not hasattr(stream, "read"):
            raise ExtractionError("The extractor requires a readable file stream")
        try:
            text = self._extract(stream, filename=filename, mimetype=mimetype)
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError(
                f"{type(self).__name__} failed to extract {filename or 'document'}"
            ) from exc
        if text is None or not str(text).strip():
            raise ExtractionError(f"No text was extracted from {filename or 'the document'}")
        return str(text).strip()

    @abstractmethod
    def _extract(self, stream, *, filename=None, mimetype=None):
        ...
```

`extract()` is a template method: every engine gets the same normalisation, the
same failure wrapping, and the same empty-result rule for free. Three
implementations exist: `PlainTextExtractor` (decode directly), `DoclingExtractor`
(import Docling in-process, optional extra), and `HttpDoclingExtractor` (the one
CDS uses).

```python
# The deployment adds the container and points the config at the client.
# invenio.cfg
RDM_FULLTEXT_EXTRACTOR_CLASS = (
    "invenio_rdm_records.fulltext.extractors:HttpDoclingExtractor"
)
RDM_FULLTEXT_EXTRACTOR_OPTIONS = {
    "base_url": os.environ.get("DOCLING_SERVE_URL", "http://docling:5001"),
    "api_key": os.environ.get("DOCLING_SERVE_API_KEY"),
    "connect_timeout": 5,
    "read_timeout": 600,
    "max_file_size": 250 * 1024 * 1024,
    "ocr": True,
    "max_pages": 500,
    "table_structure": True,
}
```

```python
# The HTTP client maps every failure onto the one error type.
if status == 413:
    return ExtractionError("The document exceeds Docling Serve's limit")
if status in {408, 504}:
    return ExtractionError("Docling Serve timed out")
if status in {415, 422}:
    return ExtractionError("Docling Serve does not accept this document")
if status == 429:
    return ExtractionError("Docling Serve is busy")
```

And the service itself adds the engine identity to the cache key, so upgrading
Docling invalidates old text automatically:

```python
extraction = {
    "extractor": self.extractor.name,
    "extractor_version": self.extractor.version,   # e.g. "docling-serve-1.41.0"
    ...
}
```

The container is internal-only and unprivileged:

```yaml
# docker-services.yml
docling:
  image: quay.io/docling-project/docling-serve-cpu:v1.41.0
  expose:
    - "5001"                # internal only, never published to the host
  read_only: true
  tmpfs:
    - /tmp
  environment:
    - "UVICORN_WORKERS=1"
    - "DOCLING_SERVE_API_KEY=${DOCLING_SERVE_API_KEY:-local-docling-change-me}"
    - "DOCLING_SERVE_MAX_FILE_SIZE=262144000"
    - "DOCLING_SERVE_MAX_NUM_PAGES=500"
```

It receives document bytes and nothing else: no storage credentials, no URL from
the record. Celery remains the only scheduler — Docling Serve's own queue is not
enabled. Compose health-gates it on `/ready`, so the worker starts only once the
models are loaded (`depends_on: docling: condition: service_healthy`).

---

## 11. Wiring, configuration, operations

The service is created once by the extension and shared with the record service,
so components reach it without importing internals:

```python
# invenio_rdm_records/ext.py
self.fulltext_service = FulltextService(app.config, records_service=self.records_service)
self.records_service.fulltext_service = self.fulltext_service
```

Configuration surface:

| Setting | Default | Meaning |
| --- | --- | --- |
| `RDM_FULLTEXT_ENABLED` | `False` | Master switch; off means no task, no index, no search |
| `RDM_FULLTEXT_EXTRACTOR_CLASS` | `PlainTextExtractor` | Import path of a `TextExtractor` subclass |
| `RDM_FULLTEXT_EXTRACTOR_OPTIONS` | `{}` | Keyword arguments for that class |
| `RDM_FULLTEXT_TEXT_PATH` | `fulltext` | Sidecar root, relative to the instance path |
| `RDM_FULLTEXT_INDEX` | `fulltext-files` | Logical index name; search prefix applied |
| `RDM_FULLTEXT_INDEX_SUFFIX` | `-v1.0.0` | Physical index behind the alias |
| `RDM_FULLTEXT_MAX_CHARS` | `2_000_000` | Truncation limit per sidecar |
| `RDM_FULLTEXT_MAX_FILE_SIZE` | `250 MB` | Larger source files are skipped and cleaned |
| `RDM_FULLTEXT_MIMETYPES` | pdf/txt/md/csv/html/xml/json | Eligible types |
| `RDM_FULLTEXT_QUERY_SIZE` / `_MAX_SIZE` | `10` / `100` | Page size and cap |

The sidecar root must be a **shared, persistent** volume in every process:

```yaml
# docker-compose.full.yml
volumes:
  - fulltext_data:/opt/invenio/var/instance/fulltext   # web, web-api, worker
```

Operator commands:

```bash
invenio rdm-records fulltext init-index                  # create index + alias
invenio rdm-records fulltext backfill --pid abcde-12345   # extract existing records
invenio rdm-records fulltext backfill --limit 20 --all-versions
invenio rdm-records fulltext search "higgs boson"         # authorized query, JSON out
```

`backfill` reuses the checksum cache, so running it twice is cheap and running it
after an extractor upgrade is the intended re-extraction path.

---

## 12. The questions you will be asked

Short answers, in the order they usually come up.

**Why not store the text in PostgreSQL?** The original requirement, and the right
call independently: text blobs of a few hundred KB to a few MB per file dominate
table size, bloat WAL and backups, and get copied to every replica. Sidecars keep
the database small and let the text be served from a filesystem that is cheaper
per byte.

**Why a separate index instead of the record index?** The record index is rebuilt
from metadata by the record indexer; large text would be copied into every record
reindex and every mapping migration. A separate index gives per-file documents,
per-file deletion, and an alias that can be rebuilt independently.

**Why not media files, like the alternative approach?** Media files are part of
the record's file storage and therefore of every record payload and export. A
sidecar keeps the record API unchanged and makes the text disposable: losing it
costs a re-extraction, never data.

**Why one task per record rather than per file?** The cache, the stale-row
cleanup and the parent sync are record-level decisions. One task serialises them
for a version and avoids a worker flipping `is_latest` between two per-file
tasks. Extraction is still per file inside the task.

**Why extract files of restricted records at all?** Access is a query-time
property; extraction is not. Extracting everything means a permission change or
an embargo expiry needs no re-extraction, and every hit is authorized against the
live record anyway. The opposite rule — extract only public files — silently
serves nothing after a record is restricted and back again.

**Why keep a service component for delete and restore?** Because soft delete and
restore are not in the file-processor lifecycle, and our index is separate from
the record index. Without it, deleted text stays searchable and a restored
version keeps `is_latest: false`.

**What breaks if the volume is lost?** Nothing unrecoverable: rows whose sidecar
is missing are cache misses, and `backfill` re-extracts them. What breaks if the
index is lost? `init-index` recreates it and `backfill` refills it from the
sidecars without re-running Docling, as long as the checksum cache matches.

---

## 13. What was verified

`site/tests/test_fulltext.py` — 12 tests (13 collected items with the repository's
isort check), run against a throwaway database and a disposable OpenSearch node:

| Test | What it pins down |
| --- | --- |
| `test_docling_extractor_handles_text_attachments` | Text attachments bypass the parser and are decoded directly |
| `test_text_store_preserves_filename_and_rejects_traversal` | `AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`; `..` rejected |
| `test_http_docling_extractor_returns_text_and_authenticates` | Multipart call with `X-Api-Key` and `to_formats=text` |
| `test_publish_extracts_representative_files` | Born-digital PDF, scanned PDF and a `.txt` are all extracted and searchable |
| `test_extracted_text_is_stored_as_txt_sidecars` | One `.txt` per file, no text column |
| `test_missing_sidecar_is_re_extracted` | Volume loss → cache miss → re-extraction |
| `test_restricted_files_are_authorized_at_query_time` | Restricted record hidden from anonymous users |
| `test_cli_backfills_existing_records` | `fulltext backfill --pid` |
| `test_delete_and_restore_update_content_index` | Soft delete removes, restore re-adds |
| `test_update_replaces_extracted_content` | Replaced file → new text only |
| `test_embargo_lift_opens_content_to_anonymous_users` | Embargo lift re-projects access |
| `test_new_version_supersedes_previous_content` | `is_latest` moves, old version stays searchable with `--all-versions` |

Also checked: `black --check` clean on every touched file, `compileall` clean, and
the full suite re-run after the last edit (`13 passed` = 12 tests + isort).

Not yet exercised end to end: a real conversion through the Docling Serve
container. The Compose service is defined and health-gated, and the client is
tested against a mocked HTTP layer, but the first real PDF conversion on the
development stack is still the next manual step.

---

## 14. Recap

If the audience remembers five things:

1. **Text is a sidecar, not a column.** `AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`,
   under a sharded, per-record directory; PostgreSQL keeps `text_path` and
   provenance only.
2. **One lifecycle, no new hooks.** Publishing and embargo lifts run through
   `FullTextProcessor` in `RDM_RECORD_FILE_PROCESSORS`; every task is registered
   as a `TaskOp` and therefore runs after commit.
3. **The index is a projection.** One document per `record_id:file_key` in the
   `fulltext-files` alias, rebuildable from the sidecars without re-extraction.
4. **Access is decided at query time.** The snapshot in OpenSearch is never the
   decision; `read` and `read_files` are re-checked on the live record for every
   hit, and `total` counts authorized hits only.
5. **Failures are visible and stale text never survives.** One `ExtractionError`,
   empty output is a failure, and a replaced, removed, oversized or failed file
   always loses its row, document and sidecar.

The one-sentence version, for the slide after the demo:

> Extracted text lives in a `.txt` sidecar, the database keeps only where it is,
> OpenSearch keeps only how to find it, and RDM decides on every query who may
> read it.
