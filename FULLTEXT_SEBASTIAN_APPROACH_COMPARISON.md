# Sebastian's full-text implementation vs. our POC

Source material: four screenshots in `~/projects/sebastian` (`1.jpg`–`4.jpg`) showing a
GitLab file tree and three files of a fork of `invenio-rdm-records`:
`records/processors/full_text/processor.py`, `.../extraction.py`, `.../schemas.py`.

**Nothing else was available** — there is no checkout of his repository, so this document is
based on the code visible in those screenshots. Files that exist in his tree but were not
shown (`tasks.py`, `search.py`, `config.py`, `custom_fields.py`, `cli.py`, `webpack.py`,
`assets/`) are marked *(inferred)* where I comment on them.

Cross-check: his processor is a near-verbatim adaptation of the upstream
`invenio_rdm_records/records/processors/tiles.py` (`TilesProcessor`), which is the established
InvenioRDM pattern for *derived artefacts built from record files*. That matters for question 2.

---

## What his pipeline does (as visible)

```text
record publish / files change
  -> RDM records service runs record_file_processors (RDM_RECORD_FILE_PROCESSORS)
  -> FullTextProcessor(RecordFilesProcessor)
       _can_process      : record has PDFs, or has text files to remove
       _process_file     : per PDF, inside db.session.begin_nested()
              request_extraction(record, file_record)
                - skip if needs_extraction() is False
                - create or reset the media file "<pdf-key>.txt"
                - text_file.processor = {type: "full-text", status: "init",
                                          extractor: ..., props: {}}
                - text_file.access.hidden = True
                - commit
              uow.register(TaskOp(extract_full_text, record_id, file_key=...))
       _cleanup          : for each "*.txt" media file, if the record's files are
                          restricted or the source PDF is gone -> remove_text_file(record, key, uow)
  -> Celery task extract_full_text (not shown, *inferred*)
       TextExtractor.extract(file_stream) -> str      # Tika: PUT /tika, Accept: text/plain
       text written to the media file, processor.status = "finished"
  -> record reindexed; extracted text searchable with highlight (*inferred* from schemas.py)
  -> search response gains "highlight" (FullTextRecordSchema adds fields.Method("get_highlight")
     reading hit.meta.highlight over "_files.content" / "custom_fields.full_text")
```

Key properties:

- **The extracted text is a hidden media file of the record**, not a row in a new table and not
  a file on a separate volume. Its address is `<pdf-key>.txt` inside `record.media_files`.
- **State and provenance live on the file object itself** in `FileRecord.processor`
  (`type`, `status: "init" | "finished"`, `extractor`, `props`). There is no ledger table.
- **Staleness is detected by `source_file_id`** — if the stored id differs from
  `file_record.file.id`, the text is re-extracted. Tiles does exactly the same.
- **Enqueueing is transactional**: `TaskOp` is registered on the service's own unit of work, so
  the task fires after the commit that published the record, with no bespoke post-commit hook.
- **Extraction backend is Tika**, behind a `TextExtractor` ABC with a single
  `TextExtractionError`. Empty text is an error, not a success with an empty file.
- **Search reuses the normal records search**: the schema adds a `highlight` field, so hits and
  snippets come back from the existing endpoint.

---

## 1. Difference between his approach and ours

| Aspect | Sebastian | Our POC |
|---|---|---|
| Where text lives | Hidden media file of the record, `<file-key>.txt` in `record.media_files` | Sidecar `<file-key>.txt` on a shared filesystem volume (`RDM_FULLTEXT_TEXT_PATH`), sharded `id[:2]/id[2:4]/id/` |
| Durability | Inherits the record's file store (S3/object storage in production), so backups, replication and retention come for free | A second store that has to be provisioned, mounted into web/worker and backed up separately |
| Deletion | Cascades with the record's bucket; `_cleanup` also removes text when files are restricted or removed | Explicit `delete` calls from the service, plus empty-directory pruning |
| Versioning | New version = new files bucket = new text automatically | Sharded by record-version UUID; old version directories persist until that version is removed |
| State / provenance | `FileRecord.processor` dict (`type`, `status`, `extractor`, `props`) on the text file | `rdm_fulltext_files` PostgreSQL table (`status`, `error`, `extraction.checksum`, `extractor_version`, `char_count`, `truncated`, `extracted_at`, …) |
| Addressing the text | By file key — no path stored anywhere | `text_path` column (+ our in-progress plan to drop it) |
| Staleness check | `processor.source_file_id != str(file_record.file.id)` | `extraction.checksum` vs the file checksum, plus extractor name and version |
| Trigger | `RecordFilesProcessor` registered in `RDM_RECORD_FILE_PROCESSORS`; async via `TaskOp` inside the service UoW | Same, since adopting 2.1: `FullTextProcessor` + `TaskOp`. A minimal `FulltextComponent` remains only for delete/restore |
| Cleanup on restricted files | `_cleanup` removes text files when `access.protection.files == "restricted"` | Access snapshot re-projected into the index; text kept, access filtered at query time |
| Extraction service | Tika (`PUT /tika`, `Accept: text/plain`), ~15 lines | Docling Serve container (`POST /v1/convert/file`), layout-aware markdown/JSON |
| Extractor abstraction | `TextExtractor` ABC, `extract(file_stream) -> str`, one `TextExtractionError` | Same, since adopting 2.5: `TextExtractor` ABC, `get_extractor(config)`, single `ExtractionError` (`HttpDoclingExtractor`) |
| File types | PDF only (`valid_extensions = ["pdf"]`) | mimetype/extractor eligibility (broader) |
| Search surface | The existing records search, extended with a `highlight` field (text indexed with the record under `custom_fields.full_text` / `_files.content` — *inferred*) | Separate `fulltext-files` OpenSearch index with its own service, endpoint and per-hit re-authorization |
| Query performance | Content lives in the same index/shard as metadata: larger documents, heavier metadata queries and full reindex | Metadata queries stay small; content index rebuilds independently |
| Failure reporting | `status` on the file object; no SQL query for failures (must iterate records) | `SELECT … WHERE status = 'failed'` works; `error` column for operators |
| UI | `assets/` + `webpack.py` in the module, plus highlight in the serializer | Not built yet |
| Code footprint | One processor, one extraction module, one schema leaf, tasks, CLI, assets | Service, repository, index, models, storage, tasks, operations, component, migration, CLI |

**In one sentence:** he treats extracted text as another *derived artefact of the record's files*
(the same model upstream already uses for IIIF tiles), so he gets storage, lifecycle, versioning
and access for free and writes only the extraction glue; we built a parallel subsystem — table,
volume, index, component — with more operational surface but a queryable ledger and a
rebuildable content index.

---

## 2. What I like and would apply to our POC

Ranked by value, with the concrete change each implies.

### 2.1 Processor + `TaskOp` instead of our own component/operation *(highest value)*

`FullTextProcessor(RecordFilesProcessor)` is registered in `RDM_RECORD_FILE_PROCESSORS` and
registers `TaskOp(extract_full_text, …)` on the unit of work the service already uses. It runs
for create, publish, file add/replace and cleanup alike, inside the same transaction, and gets
rollback semantics for free.

Our `FulltextComponent` + `FulltextOperation` re-implements exactly this, but only for the
lifecycle events we remembered to hook. Adopting the processor hook removes two files, makes
draft-vs-published and `files.import` paths work identically, and matches upstream's own
precedent (`TilesProcessor`) instead of inventing a competing extension point.

The service/index logic we wrote does not change — it moves behind `_process_file`.

**Applied.** `records/processors/fulltext.py:FullTextProcessor` is registered in
`RDM_RECORD_FILE_PROCESSORS` and registers `TaskOp(tasks.index_record, …)`. Delete and restore
are not part of the file-processor lifecycle, so those two stay in a trimmed `FulltextComponent`;
`FulltextOperation` and `FulltextService.dispatch` are gone.

### 2.2 Text as a hidden media file with `processor` metadata

```python
text_file = record.media_files.create({"key": text_key(pdf_key), "stream": io.BytesIO(b"")})
text_file.processor = {"type": "full-text", "status": "init",
                       "extractor": extractor_id(src=file_record.file.id), "props": {}}
text_file.access.hidden = True
```

Why this is better than a shared volume for us:

- No second persistent store to mount, size, back up or restore; text follows the record
  (delete, version, retention, storage class, replication).
- **It removes the path problem entirely** — including the `text_path` column we were about to
  drop: the text file is addressed by `<source-key>.txt`, so there is nothing to store.
- The derived artefact is visible to Invenio tooling (record files API, integrity checks,
  orphan detection) instead of being invisible to it.
- "Is it extracted, is it current, who produced it" is answered by three fields on an object
  that already exists, instead of an extra table with eight columns.

Costs and risks to check before committing: derived text counts against record/bucket size and
quotas; media files must be excluded from any "download all files" / archival flow; it requires
files to be enabled on the record; and per-file status is not SQL-queryable, so an operator
dashboard would need to iterate records (or a small read-model later).

### 2.3 `_cleanup` for restricted and removed files

His `_cleanup` deletes the text file when the record's files become **restricted** or the source
PDF disappears, mirroring `TilesProcessor._cleanup`. That is a stricter, simpler rule than ours:
we keep the text and re-project access into the index, which means restricted text still sits on
disk. His rule has a clear invariant — *text exists only while its source file is downloadable* —
and the delete path is one function.

If we keep the separate index, adopt the same invariant: drop the sidecar (or media file) on
restriction, and let the index document disappear with it. Fewer places to get authorization
wrong, at the cost of re-extracting if files are later unrestricted.

### 2.4 Pure key helpers and one staleness predicate

`text_key(key)`, `source_key(key)`, `TEXT_SUFFIX`, `text_files(record)`, and
`needs_extraction(record, source_file) -> bool` are small pure functions. Ours are spread across
`storage._safe_key`, `service.index_record`'s inline condition chain, and ad-hoc `str` building.
Extracting `needs_extraction(row, file_record, extractor)` and the two key helpers makes the
"do we need to extract?" rule testable on its own, and `source_key` gives us the inverse mapping
we currently lack for garbage collection.

### 2.5 `TextExtractor` ABC with a single error type, and "empty means failure"

His contract is one method (`extract(file_stream) -> str`) and one exception, and an empty
extraction raises rather than writing an empty file. Our `HttpDoclingExtractor` is close, but we
write a `"\n"`-only sidecar for empty text and record it as a success. Adopt: no text = no
artefact, `status = "failed"`, reason recorded.

### 2.6 A `highlight` field on the search response

`FullTextRecordSchema(RDMRecordSchema).highlight = fields.Method("get_highlight")` returns
snippets from `hit.meta.highlight`, so the UI consumes one stable field regardless of how
search is implemented. Keep our separate content index, but return the same shape from our
endpoint — the frontend then works with either backend, and a future upstream merge keeps the
client contract.

### 2.7 Small, worth copying

- `editable_media_files` / `unlock_media_files` context managers: enable + unlock the bucket for
  the block and restore the previous lock state, so nested blocks behave. Only relevant if we
  adopt media files — and Sebastian objects to needing them at all; see
  `FULLTEXT_BUCKET_LOCK_EXPLAINED.md` for what the bucket lock is and why it is a smell.
- Nested transaction per file (`db.session.begin_nested()`) so one failing file cannot roll back
  the state of the others — we do something similar but coarser.
- Logging with structured `extra={"record_id": …, "file_key": …}`, which makes worker logs
  searchable per record.

---

## 3. What I would not copy

| Choice | Why not for us |
|---|---|
| **Tika** as the extractor | Five lines and no model container, but plain text only — no layout, tables or reading order. For scientific PDFs Docling's markdown/JSON is worth the container. Keep Tika as the fallback for "cheap and instant" or unusual formats. |
| **PDF-only gating** | Our eligibility is mimetype/extractor based; documents, presentations and images matter here. |
| **Text in the main records index** | Content in the metadata index makes every metadata query heavier and each full reindex re-embed megabytes of text; it also couples access filtering for content to record-level filtering. Our separate `fulltext-files` index is the right call — we only borrow the response shape. |
| **Status only on the file object** | Loses `SELECT … WHERE status='failed'` and per-file extraction metrics. If we move to media files, keep a thin read-model or CLI report for operators. |

---

## 4. Concrete follow-ups

1. Replace `services/components/fulltext.py` with an `RDM_RECORD_FILE_PROCESSORS` entry and a
   `TaskOp` dispatch; verify publish, file replace, file delete and restricted-file flows.
2. Spike moving text from the volume to `record.media_files` (hidden, `processor` dict) and
   measure the effects on record size accounting, exports and cleanup. This also removes the
   `text_path` column question.
3. Extract `needs_extraction()`, `text_key()`, `source_key()`, `TEXT_SUFFIX`; make empty
   extraction a failure.
4. Add `highlight` to our search response.
