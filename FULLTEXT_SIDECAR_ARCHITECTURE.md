# Full-text architecture: sidecar text files and Docling Serve

This is the canonical description of the current full-text implementation. It
replaces the storage details in the earlier POC notes:

- extracted text is **not** stored in PostgreSQL;
- it is stored as a UTF-8 `.txt` sidecar file, for example
  `AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`;
- Docling runs as the internal `docling` Compose service, not inside the
  application image;
- OpenSearch is a disposable search projection, not the authoritative copy.

The earlier `FULLTEXT_MANUAL_TEST_FAQ.md` and
`FULLTEXT_CONTAINER_DEV_INSTALL.md` documents still describe the earlier
in-process/Postgres POC. Use this document for the current implementation.

## 1. What changed

| Area | Before | Now |
|---|---|---|
| Extracted text | `rdm_fulltext_files.content` (`Text`) | `.txt` sidecar on a shared filesystem |
| Database row | Full extracted text plus metadata | `text_path` plus extraction metadata |
| Docling | Imported into the app/worker image | HTTP call to `docling:5001` |
| App image | Built with `--extra fulltext` | No Docling/Torch extra in the image |
| Extraction scheduling | Celery post-commit operation | Unchanged: Celery remains the scheduler |
| Search | OpenSearch projection over `content` | Unchanged: OpenSearch remains the projection |
| Text lifecycle | Database row lifecycle | Database row plus sidecar file lifecycle |

The important boundary is:

```text
PostgreSQL       metadata, paths, status, provenance
Filesystem       the extracted text itself
OpenSearch       searchable text and access snapshot (rebuildable)
```

PostgreSQL remains the source of truth for *which files were extracted* and
*where their text lives*. The sidecar is the source of truth for the text.
OpenSearch can be deleted and rebuilt from the sidecars without invoking
Docling again.

## 2. Components

```text
┌─────────────────────────────────────────────────────────────────────┐
│ RDM record / draft file storage                                     │
│  original uploads: PDF, TXT, MD, CSV, HTML, XML, JSON               │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ publish / delete / restore / embargo
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ FullTextProcessor (publish) + FulltextComponent (delete/restore)     │
│  register a TaskOp in the record's unit of work                      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ after the RDM transaction commits
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ TaskOp → Celery task (apply_async, always asynchronous)              │
└──────────────────────────────┬──────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ FulltextService.index_record                                         │
│  load exact record version, choose eligible files, check cache       │
└───────────────┬──────────────────────────────────┬──────────────────┘
                │                                  │
                ▼                                  ▼
┌──────────────────────────────┐    ┌─────────────────────────────────┐
│ HttpDoclingExtractor          │    │ FulltextTextStore                │
│  POST /v1/convert/file        │    │  atomic .txt sidecar write       │
│  to docling:5001              │    │  shared fulltext_data volume     │
└───────────────┬──────────────┘    └────────────────┬────────────────┘
                │ text_content                        │ relative path
                └──────────────────┬──────────────────┘
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ repository.upsert                                                    │
│  rdm_fulltext_files: text_path + checksum + extractor + status       │
└──────────────────────────────┬──────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│ index.index_row                                                     │
│  separate OpenSearch alias: content, title, access, file identity   │
└─────────────────────────────────────────────────────────────────────┘
```

### 2.1 `FullTextProcessor` and `FulltextComponent`

Extracted text is a derived artefact of a record's files, so the publish path
reuses InvenioRDM's own mechanism for derived artefacts:
`invenio_rdm_records/records/processors/fulltext.py` defines
`FullTextProcessor(RecordFilesProcessor)`, registered in
`RDM_RECORD_FILE_PROCESSORS` next to `TilesProcessor`. The existing
`RecordFilesProcessorComponent` runs it on publish and on embargo lift.

The processor decides only whether there is work — the feature is enabled and
the record has eligible files or existing rows — and registers
`TaskOp(tasks.index_record, record_id=..., sync_parent=True)`. `TaskOp` is
Invenio's own post-commit operation, so it runs only after the RDM transaction
commits: an extraction never indexes a draft that was rolled back. The request
returns as soon as the task is queued; there is no synchronous path.

Soft deletion and restore are not part of the file-processor lifecycle, so
`invenio_rdm_records/services/components/fulltext.py` keeps a minimal
`FulltextComponent` for them: `delete_record` registers
`TaskOp(tasks.remove_record, ...)` and `restore_record` registers
`TaskOp(tasks.index_record, ...)`.

### 2.2 `FulltextService`

`invenio_rdm_records/fulltext/service.py` owns the policy and lifecycle:

- `index_record(record_id)` extracts the eligible files of one record version;
- `remove_record(record_id)` removes rows, index documents and sidecars;
- `sync_parent(parent_id)` re-projects every version so `is_latest` is correct;
- `refresh_record(record_id)` re-projects current access without re-extraction;
- `delete_file(record_id, file_key)` removes one file's artifacts;
- `search(identity, q, ...)` queries OpenSearch and re-authorizes every hit.

It also owns the cache decision. A previous extraction is reused only when all
of these are true:

- the row has `status == "success"`;
- the row has a non-empty `text_path`;
- the sidecar file still exists;
- the source file checksum stored in `extraction.checksum` still matches;
- `extraction.extractor` matches the configured extractor name;
- `extraction.extractor_version` matches the configured version.

If the sidecar is missing, the row is treated as a cache miss and the file is
extracted again. This is why the sidecar is not merely an optional copy: it is
the durable text cache.

### 2.3 `FulltextTextStore`

`invenio_rdm_records/fulltext/storage.py` is a small storage abstraction with a
single responsibility. It validates record/file identifiers, resolves paths,
writes and reads sidecars, and prunes empty directories.

The layout is:

```text
<RDM_FULLTEXT_TEXT_PATH>/
  <record_id[0:2]>/
    <record_id[2:4]>/
      <record_id>/
        <sanitized-file-key>.txt
```

For a record UUID `abcd1234-...` and file key `AI.in.Sport.pdf`:

```text
/opt/invenio/var/instance/fulltext/ab/cd/abcd1234-.../AI.in.Sport.pdf.txt
```

The filename is preserved and `.txt` is appended. Nested file keys keep their
relative path; every segment is sanitized. Absolute paths, `.`, `..`, empty
segments and paths that resolve outside the configured root are rejected.

Writes follow this sequence:

1. create the target directory with mode `0750`;
2. create a temporary file in the same directory (same filesystem);
3. write UTF-8, append a final newline if missing, flush and `fsync`;
4. set mode `0640`;
5. `os.replace` the temporary file onto the final name.

`os.replace` is atomic on the same filesystem, so a reader sees either the old
complete file or the new complete file, never a partial write. The database
stores only the relative path. Deletion is idempotent and removes empty record
directories after the last sidecar is gone.

The text root is resolved against the Flask instance path when configured as a
relative path. In Compose it is the absolute path
`/opt/invenio/var/instance/fulltext`, backed by the shared `fulltext_data`
volume.

### 2.4 `HttpDoclingExtractor`

`invenio_rdm_records/fulltext/extractors.py` implements the `TextExtractor`
contract — `extract()` normalises the result, wraps engine errors and treats
empty text as a failure — and adds an HTTP implementation:

```text
POST http://docling:5001/v1/convert/file
X-Api-Key: <DOCLING_SERVE_API_KEY>
multipart field: files
form options: to_formats=text, do_ocr=true, table_mode=accurate,
              max_num_pages=500
```

The adapter reads `document.text_content` from the synchronous response. Every
failure is a single `ExtractionError`; the cause is carried in the message:

| Failure | Message |
|---|---|
| Timeout | `Docling Serve timed out while extracting <file>` |
| File too large | `<file> is larger than the extraction limit` |
| Unsupported format | `Docling Serve does not accept this document` |
| Service unavailable / 5xx / 429 | `Could not reach Docling Serve for <file>` |
| Empty result | `No text was extracted from <file>` |
| Other rejection | `Docling Serve rejected the request with HTTP <status>` |

Plain-text attachments are still decoded locally; they are never sent to
Docling. The existing `DoclingExtractor` remains available as an optional local
fallback, but it is not the application default and its dependency extra is not
installed in the app image.

The adapter reads the remote `/version` endpoint once and includes the result in
the extraction cache key. If the version cannot be read, it uses `unset`; a
later process restart can refresh it.

### 2.5 Database row

The `rdm_fulltext_files` table keeps one row per `(record_id, file_key)`:

| Column | Meaning |
|---|---|
| `record_id` | UUID of the exact record version |
| `parent_id` | UUID shared by all versions |
| `record_pid` | Human-readable PID for operators |
| `version_index` | Version number |
| `file_key` | File key in the record |
| `file_id` | File instance UUID |
| `text_path` | Relative sidecar path, or `NULL` for a failed extraction |
| `status` | `success` or `failed` |
| `error` | Last extraction error |
| `extraction` | JSON provenance: source checksum, text checksum, extractor, extractor version, mimetype, size, character count, truncation flag, extraction time |

There is no text column. The migration
`1796642553_store_fulltext_text_in_files.py` adds `text_path` and drops
`content`; the earlier initial migration is left untouched so existing
environments can upgrade in order.

`extraction.text_checksum` is the SHA-256 of the stored text. It makes sidecar
integrity checks and future deduplication possible without reading the original
file.

### 2.6 OpenSearch projection

The separate index still contains the text because it must be searchable:

```text
alias:    <SEARCH_INDEX_PREFIX>fulltext-files
physical: <SEARCH_INDEX_PREFIX>fulltext-files-v1.0.0
```

Each document contains `record_id`, `parent_id`, `record_pid`, `version`,
`is_latest`, `file_key`, `file_id`, `title`, `content`, the current access
snapshot and extraction provenance.

The access snapshot is only a pre-filter and cleanup aid. Every returned hit is
loaded from PostgreSQL and checked again with the RDM service for `read` and
`read_files` permission. Deleted records and non-latest versions are rejected
unless the caller explicitly asks for all versions. `total` is the number of
authorized hits on the page, not the raw index count, so restricted content does
not leak through hit counts.

Highlighting uses empty pre/post tags. The UI escapes the snippet, so indexed
document text cannot inject HTML.

## 3. Upload to index, step by step

### 3.1 Upload and publish

1. A depositor uploads one or more files to a draft. The bytes stay in the
   normal RDM file storage; full text never changes the original file.
2. The depositor publishes. The RDM record service commits the new record
   version, its files and its access policy.
3. `RecordFilesProcessorComponent` runs `FullTextProcessor`, which registers
   `TaskOp(tasks.index_record, record_id=..., sync_parent=True)` in the same
   unit of work.
4. After the commit, `TaskOp.on_post_commit` calls `apply_async` and the
   request returns. A worker consuming the `fulltext` queue then runs
   `index_record`. Tests make Celery eager (`CELERY_TASK_ALWAYS_EAGER=True`) so
   the same task runs inline.

### 3.2 Eligibility and cache

`index_record` loads the exact record version from PostgreSQL and enumerates its
files. A file is eligible when it has content and its mimetype or extension is
configured. Current eligible types include PDF, TXT, Markdown, CSV, HTML, XML and
JSON.

Files larger than `RDM_FULLTEXT_MAX_FILE_SIZE` are skipped. If a previous
extraction exists for that file, it is removed, so a replaced oversized file
cannot leave stale searchable text.

If a successful row exists and its source checksum, extractor name, extractor
version and sidecar all still match, the service reads the sidecar and projects
it into OpenSearch. No extraction is performed. This is the normal path for an
index rebuild and for access-only changes.

### 3.3 Extraction

For a PDF or other binary document:

1. the service opens the file stream;
2. `HttpDoclingExtractor` reads the bytes and checks the client-side size limit;
3. it posts the multipart request to `http://docling:5001/v1/convert/file`
   with `X-Api-Key`;
4. Docling Serve parses the document and returns `document.text_content`;
5. typed errors are raised on timeout, size, format, authentication or service
   failure.

For a plain-text file the adapter decodes UTF-8 locally and skips the HTTP call.

The service trims the result to `RDM_FULLTEXT_MAX_CHARS`, records whether it was
truncated, and computes `extraction.text_checksum`.

### 3.4 Sidecar write

`FulltextTextStore.write(record_id, file_key, text)`:

1. resolves the safe relative path;
2. creates the sharded record directory;
3. writes a temporary file, `fsync`s it and atomically replaces the final
   `AI.in.Sport.pdf.txt`;
4. returns the relative path.

The original filename remains visible, which makes operator inspection
straightforward:

```bash
find /opt/invenio/var/instance/fulltext -name 'AI.in.Sport.pdf.txt'
```

### 3.5 Database row and projection

After the sidecar exists, `repository.upsert` writes the row:

```text
text_path      = ab/cd/abcd.../AI.in.Sport.pdf.txt
status         = success
extraction     = {checksum, text_checksum, extractor, extractor_version,
                  mimetype, size, char_count, truncated, extracted_at}
```

Then `index.index_row` writes the search document to the alias. Access is
snapshotted from the current record, and `is_latest` is computed from the
version state.

Finally, `sync_parent` re-projects every persisted version of the parent so the
new version becomes the only `is_latest=True` projection. This is part of the
same operation, not a separate race-prone task.

### 3.6 Search

```text
GET /search/fulltext?q=...
  -> view checks RDM_FULLTEXT_ENABLED
  -> FulltextService.search(identity, q, page, size)
  -> OpenSearch simple_query_string over content^2 and title
  -> filter is_latest unless all_versions is requested
  -> load each candidate record from PostgreSQL
  -> require "read" and "read_files"
  -> return only authorized hits, snippets and links
```

The response total is deliberately page-local after authorization. It does not
expose the raw number of matches in content the caller cannot read.

## 4. Lifecycle and failure behavior

### File removed or replaced

On the next `index_record`, rows whose `file_key` is no longer present are
deleted, their index documents are deleted, and their sidecars are removed. A
replaced file either reuses the same path (the atomic replace overwrites it) or
is treated as a cache miss when its checksum changed.

### Record deleted

`remove_record` deletes all rows for the version, removes all index documents
and deletes the sidecars. The parent is then re-projected so its latest-version
flags are correct.

### Record restored

`index_record` runs again. Rows and sidecars were removed on deletion, so the
files are extracted again and the projection is rebuilt.

### Embargo lifted or access changed

`refresh_record` reads the existing sidecars and re-indexes the documents with
the current access snapshot. It does not call Docling again, and it does not
need the original file.

### Extraction failed

`repository.mark_failed` stores `status="failed"`, the error and `text_path=NULL`.
The old index document and sidecar are removed. The failure is visible to
operators in the table; a later backfill can retry it.

### Sidecar missing

The cache check fails, the service re-extracts the file and writes the sidecar
again. This is covered by an integration test that deletes the `.txt` file and
verifies the search result is restored.

### Index lost

Run the existing CLI backfill. Rows and sidecars still exist, so the service
re-projects the text without re-running Docling:

```bash
invenio rdm-records fulltext backfill --pid <record-pid>
invenio rdm-records fulltext backfill --limit 1000 --all-versions
```

`invenio rdm-records fulltext init-index` creates the alias if the whole search
cluster is new. A full reindex after a mapping change can also be done from the
sidecars; only the index is disposable.

## 5. Compose topology

`docker-services.yml` defines the internal converter:

```yaml
docling:
  image: quay.io/docling-project/docling-serve-cpu:v1.41.0
  expose:
    - "5001"
  read_only: true
  tmpfs:
    - /tmp
  environment:
    UVICORN_WORKERS: "1"
    PYTHONDONTWRITEBYTECODE: "1"
    DOCLING_SERVE_API_KEY: ${DOCLING_SERVE_API_KEY:-local-docling-change-me}
    DOCLING_SERVE_MAX_FILE_SIZE: "262144000"
    DOCLING_SERVE_MAX_NUM_PAGES: "500"
    DOCLING_SERVE_MAX_DOCUMENT_TIMEOUT: "600"
    DOCLING_SERVE_MAX_SYNC_WAIT: "600"
    DOCLING_SERVE_ENG_KIND: local
    DOCLING_SERVE_ENG_LOC_NUM_WORKERS: "1"
    DOCLING_SERVE_LOAD_MODELS_AT_BOOT: "1"
    DOCLING_SERVE_ENABLE_UI: "0"
    DOCLING_SERVE_ENABLE_CALLBACKS: "false"
    DOCLING_SERVE_ENABLE_REMOTE_SERVICES: "0"
    DOCLING_SERVE_ALLOW_EXTERNAL_PLUGINS: "0"
    DOCLING_SERVE_LOG_FORMAT: json
    DOCLING_NUM_THREADS: "2"
    DOCLING_DEVICE: cpu
  healthcheck:
    test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5001/ready', timeout=5).read()"]
    interval: 30s
    timeout: 5s
    retries: 5
    start_period: 300s
```

Key properties:

- the port is `expose`d only; it is not published to the host;
- the container has no database, search or file-storage credentials;
- callbacks, remote services, external plugins and the UI are disabled;
- one Uvicorn worker and one local engine worker avoid competing model copies;
- the CPU image is pinned to `v1.41.0`;
- model weights are baked into the image, so no empty model-cache volume is
  mounted over them;
- the healthcheck uses `/ready`, not `/`, because `/` can answer while models
  are still loading;
- `start_period: 300s` allows the first model load on a fresh container;
- `mem_limit: 4g` and `cpus: 2` are deliberate defaults for a CPU converter.

The app service points at the service with:

```text
DOCLING_SERVE_URL=http://docling:5001
DOCLING_SERVE_API_KEY=<same secret>
RDM_FULLTEXT_TEXT_PATH=/opt/invenio/var/instance/fulltext
```

`docker-compose.full.yml` declares the `docling` service, the `fulltext_data`
volume, and mounts the same volume into `web-ui`, `web-api` and `worker`.
The app service depends on Docling being healthy; the worker explicitly does as
well. No application image contains Docling or Torch.

The app image no longer builds with `--extra fulltext`. The optional extra
remains in `pyproject.toml` for local experiments with `DoclingExtractor`, but
the Compose deployment uses the HTTP adapter.

## 6. Configuration

| Setting | Default | Purpose |
|---|---|---|
| `RDM_FULLTEXT_ENABLED` | `False` in the package; `True` in `invenio.cfg` | Feature switch |
| `RDM_FULLTEXT_EXTRACTOR_CLASS` | `PlainTextExtractor` in the package; `HttpDoclingExtractor` in `invenio.cfg` | Extractor implementation |
| `RDM_FULLTEXT_EXTRACTOR_OPTIONS` | `{}` in the package | Passed to the extractor |
| `RDM_FULLTEXT_TEXT_PATH` | `fulltext` relative to instance, or `/opt/invenio/var/instance/fulltext` in Compose | Sidecar root |
| `RDM_FULLTEXT_MAX_CHARS` | `2_000_000` | Per-sidecar truncation limit |
| `RDM_FULLTEXT_MAX_FILE_SIZE` | `250 * 1024 * 1024` | Source files larger than this are not extracted |
| `RDM_FULLTEXT_INDEX` | `fulltext-files` | Logical index name |
| `RDM_FULLTEXT_INDEX_SUFFIX` | `-v1.0.0` | Physical index suffix |
| `RDM_FULLTEXT_QUERY_SIZE` | `10` | Default page size |
| `RDM_FULLTEXT_QUERY_MAX_SIZE` | `100` | Page size cap |

The application-side Docling options are:

```python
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

The API key has a development default in Compose. Set a real secret in every
non-local environment and keep the app and Docling values identical.

## 7. Security and operations

### Treat the sidecar as sensitive as the original file

The sidecars are plain UTF-8 files with mode `0640`, in directories with mode
`0750`. They are not part of the record's public file list and are not served by
the record file API. They still contain the full text of restricted files.

Authorized access is enforced at query time by re-checking the RDM record and
file permissions. That protects search results, but it does not encrypt text at
rest: filesystem operators, volume snapshots and backup operators can read the
sidecars. If CERN policy requires restricted text never to leave the file
store, gate restricted files in `_is_eligible()` or store the sidecars in an
access-controlled encrypted store. That is a product/security decision, not a
property the current code provides.

### Backup and rebuild

Back up the `fulltext_data` volume together with PostgreSQL. The sidecars and
the `text_path` rows must be restored together. If only OpenSearch is lost, no
backup is needed: backfill reads the sidecars. If a sidecar is lost but the
original file remains, the next indexing run extracts it again.

### Health and logs

```bash
docker compose -f docker-compose.full.yml ps
docker compose -f docker-compose.full.yml logs -f docling
docker compose -f docker-compose.full.yml exec docling \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5001/ready').status)"
```

The converter is intentionally not reachable from the host. Use the internal
service name from the app network. Use `invenio rdm-records fulltext search` for
a CLI diagnostic, but remember that command uses the system identity and is not
an access-control test.

### Migration

```bash
docker compose -f docker-compose.full.yml exec -T web-ui invenio alembic upgrade
```

The migration adds `text_path` and drops `content`. Existing successful rows
have no sidecar, so the first indexing/backfill after the upgrade re-extracts
them. The initial migration is unchanged, which keeps sequential upgrades safe.

## 8. Verification performed for this change

- Python compilation of the full-text package, migration, tests and
  `invenio.cfg` passed.
- `docker compose config` passed for `docker-services.yml` and
  `docker-compose.full.yml`, including the `docling` service, healthcheck,
  shared volume and app dependency.
- The focused integration suite passed in a disposable Docker test environment
  with a temporary PostgreSQL database and a temporary OpenSearch cluster:
  **13 passed, 43 warnings**.
- The suite verifies `.txt` sidecar names, no `content` column, sidecar
  re-extraction when the file is missing, deletion cleanup, file replacement,
  versioning, embargo lift, restricted-file authorization and the HTTP adapter
  request shape.
- The in-process `DoclingExtractor` test remains skipped in that image because
  the application image deliberately does not install Docling. Actual Docling
  Serve conversion quality was not re-run as part of this change; the Compose
  service and adapter were validated structurally and with a mocked HTTP
  response.

## 9. Deliberate limits and next steps

- The HTTP call is synchronous inside the Celery task. Docling Serve's own RQ
  engine is intentionally disabled so Celery remains the only scheduler.
- One sidecar is written per record/file; a parser replacement overwrites it.
  A future content-addressed path could avoid replacing the previous text until
  the database commit succeeds.
- Text is truncated at `RDM_FULLTEXT_MAX_CHARS`; the sidecar contains the
  truncated text, not the full extraction.
- OCR is enabled for the service, but language selection and per-collection
  extraction policy are not configured.
- DOCX, PPTX and other office formats are not in the default eligible list yet.
- The Docling Serve image is about 4.4 GB; it is pulled once per host and not
  shipped in the app image.
- Production must set a real `DOCLING_SERVE_API_KEY`, restrict network access to
  the app network, and decide whether restricted-file text may leave the
  encrypted file store.
