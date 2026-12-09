# Celery + Docling for file text extraction — evaluation and async pipeline plan

**Status:** evaluation plus a phased architecture proposal, 20 Nov 2026. Not approved architecture, no application code changed. Companion to [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md), [`TIKA_WORKER_EXPLAINED.md`](TIKA_WORKER_EXPLAINED.md), and the two option plans ([A](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md), [B](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md)).

**Question answered:** is *Celery + Docling* a good way to extract text from (a) files already in CDS and (b) newly uploaded files? What are the pros and cons, and if it is viable, what is the async pipeline?

**Two things are being judged separately, and they have different answers:**

| Piece | Verdict | Why |
|---|---|---|
| **Celery** as the orchestration layer | **Good fit, already here.** | RabbitMQ broker, Redis result backend, a `worker` service, an `invenio_celery.tasks` entry point, and an established `TaskOp` post-commit pattern in this repo. |
| **Docling** as the parser | **Viable, with real costs** — better than a plain text extractor for scans, tables and layout; heavier and slower than Tika. | PyTorch plus ~0.5 GB of weights in whichever image runs it (or the 4.4 GB packaged one), seconds per page, a 2026 CVE history that mandates sandboxing. |

**Framing correction first:** Docling is a **Python library** — `from docling.document_converter import DocumentConverter` — and that is the primary way to use it. `docling-serve` is a FastAPI wrapper around the same library, optionally shipped as a container. Nothing about Docling requires a service, an HTTP hop or a second deployment unit; in-process is the natural integration.

**Recommended shape:** Celery remains the only job queue, and Docling runs **in-process inside a dedicated Celery worker** that consumes nothing but the `fulltext` queue. Direct access to the structured `DoclingDocument` is a benefit, not an afterthought: page counts, conversion status and per-page provenance come from the in-memory result instead of being inferred from a text blob. Two conditions make it safe: a **separate worker image** (so the torch runtime never guards the web app or the default worker), and **low prefork concurrency** (so the models are not loaded once per child).

The `docling-serve` container is then the **scale-out variant**, chosen when several extraction workers must share one model copy, or when the platform team will not accept a heavier image. §4.2 compares every placement on its merits.

---

## 1. What Docling is, precisely

Verified from Docling's own docs, PyPI metadata and the technical report in November 2026; anything version-sensitive is marked *(verify)*.

| Property | Value | Source |
|---|---|---|
| What it is | Python library + CLI + optional HTTP service that parses documents into a unified `DoclingDocument` | Docling docs |
| Licence | **MIT** (code); individual models carry their own licences | `LICENSE`, PyPI |
| Latest version seen | **2.151.1** (19 Nov 2026); 2.150.x line released 10–14 Nov 2026 | PyPI |
| Python support | `>=3.10,<4.0`, classifiers include **3.14** | PyPI |
| Governance | LF AI & Data project, started at IBM Research | README |
| Input formats | PDF; DOCX/XLSX/PPTX; DOC/XLS/PPT and RTF (via LibreOffice); ODT/ODS/ODP; EPUB; Markdown; AsciiDoc; LaTeX; HTML/XHTML; MHTML; CSV; PNG/JPEG/TIFF/BMP/WEBP; audio and video (via `asr` extra + ffmpeg); WebVTT; email; plus XML schemas (JATS, USPTO, XBRL, DocLang) | `usage/supported_formats` |
| Output formats | Markdown, JSON (lossless), HTML, plain text, DocTags, DocLang, WebVTT, chunks (JSONL), LaTeX | same |
| OCR engines | RapidOCR, Tesseract (CLI or tesserocr), EasyOCR, Nemotron-OCR, ocrmac, or a remote KServe endpoint — installed as extras | `concepts/OCR` |
| Dependency footprint | `docling` is a shim for `docling-slim[standard]`: torch, torchvision, docling-ibm-models, plus RapidOCR (ONNX). Only the PDF/image pipelines need any of it — see §1.2 | PyPI metadata, `getting_started/installation` |
| Per-request guards | `convert(source, max_num_pages=..., max_file_size=...)` | `usage/advanced_options` |
| Server | `docling-serve` (MIT), stable `/v1` API, async task submission, poll/WebSocket, API key | docs + repo |

### 1.1 Three ways to call the same library

They differ only in transport and process ownership; the models, options and output are identical.

| Entry point | What it is | Good for |
|---|---|---|
| **Library API** — `DocumentConverter().convert(source)` | The real thing. Returns `ConversionResult` with `.document` (a `DoclingDocument`), `.status`, `.pages` | Inside a Celery worker: one converter per process, reused across tasks |
| **CLI** — `docling convert <source> --to text` | Thin wrapper over the same library | Ad-hoc checks, backfill scripts outside Celery, or per-file subprocess isolation |
| **`docling-serve`** — `POST /v1/convert/file` | FastAPI service over the same library (its `local` engine runs Docling in-process inside the API server) | Multiple consumers sharing one model copy; keeping torch out of your images |

That third row is worth reading twice: even the container is "Docling in-process", just in someone else's process. Choosing the service is choosing *who owns the process lifetime*, not choosing a different capability.

**Two parsing routes inside Docling, and the difference matters for cost:**

- **PDF, images, scanned archives** go through the AI pipeline: layout model (RT-DETR based), TableFormer for tables, OCR where there is no text layer. This is the expensive path.
- **Everything structured** (Office, HTML, Markdown, LaTeX, XML, email) is parsed directly and exactly, typically in well under a second.

So "Docling is slow" is only true for the PDF/image path. A `.docx` or `.csv` costs almost nothing.

### 1.2 Why PyTorch is in the tree — and why OCR is not the reason

`docling-tools models download` names the model set: `layout`, `tableformer`, `picture_classifier`, `code_formula`, `rapidocr`. The first four are neural networks, and they are what pulls the dependency in:

```text
docling 2.151.1 ──requires──► docling-slim[standard]
                                ├── torch >=2.2.2,<3        ← inference runtime
                                ├── torchvision >=0,<1
                                ├── docling-ibm-models      ← layout + TableFormer architectures
                                │     └── transformers, accelerate, huggingface-hub
                                ├── rapidocr                ← OCR, ONNX Runtime, NOT torch
                                └── docling-parse, pypdfium2 ← PDF text layer, no ML at all
```

Verified from PyPI metadata for `docling` 2.151.1, `docling-slim` 2.151.1 and `docling-ibm-models` 4.0.4. Three consequences follow, and the first one is the correction:

1. **OCR is not why torch is there.** The default OCR engine, RapidOCR, runs on ONNX Runtime — the docs' own install row is `rapidocr` + `onnxruntime` (`docling-slim[feat-ocr-rapidocr-onnx]`). Turning OCR off is a CPU and accuracy decision, not a footprint decision.
2. **Layout and tables are why torch is there.** Even a born-digital PDF with a perfect text layer goes through the layout model to establish reading order and region types, and through TableFormer (`--tables`, default **on**) to rebuild table cells. `--no-tables` removes TableFormer; the layout model still runs.
3. **A torch-free path exists, but it is a different product.** `--pipeline native` runs the docling-parse backend (text cells with coordinates, `--parser-threads`) with no model inference at all. That is the "just give me the text layer" mode.

So the real menu is three tiers, not two:

| Tier | What runs | Torch | OCR | Gets you |
|---|---|---|---|---|
| **0. Text layer only** | `--pipeline native` (docling-parse), or pypdf/Tika | **No** | No | Words and coordinates from born-digital PDFs. No reading order, no table cells, nothing from scans |
| **1. Layout + tables** | standard pipeline, `--no-ocr` | **Yes** | No | Correct reading order on two-column papers, table cells, page map. Still nothing from scans |
| **2. Layout + tables + OCR** | standard pipeline, `--ocr` (the default) | Yes (models) + ONNX (OCR) | Yes | Tier 1 plus scans |

For a born-digital-first CDS corpus, **Tier 1 is the sensible default** — which is what §7.1 configures with `CDS_FULLTEXT_OCR = False`. Tier 2 becomes a deliberate later decision priced per page (§10). And if the answer to "why Docling at all" is "we only need words", that is Tier 0, where Tika is the simpler tool — exactly the comparison in §3.

Dropping only the OCR *package* while keeping tables is a supported install, with one manual dependency, because TableFormer needs OpenCV and the RapidOCR extra otherwise supplies it:

```console
pip install "docling-slim[format-pdf,models-local,format-office,format-web,format-latex,format-email,format-iwork,feat-chunking,extract-core,service-client,cli]" opencv-python-headless
```

On this repository that is worth doing: the app's runtime image installs no OCR tooling today, and skipping RapidOCR/onnxruntime removes a whole inference stack from the worker image while keeping the layout and table models that justify choosing Docling.

### 1.3 The number that decides your sizing

From Docling's own technical report (225-page benchmark, x86 CPU, default settings): **median 0.79 s/page, 95th percentile 16.3 s/page**; on an NVIDIA L4 GPU, 114 ms median. The report notes that disabling OCR saves roughly 60% of CPU runtime, and that page cost tracks *structural density* (tables, figures) more than document length.

Two consequences:

1. A 200-page proceedings volume is **not** "a second" — budget minutes on CPU, and expect a long tail.
2. Any plan that extracts on the interactive path (during upload HTTP request, or synchronously after publish) is wrong. Async is not a refinement; it is a requirement.

---

## 2. What already exists in this repository

This is why Celery is the cheap half of the decision. All of the following is verified in the checkout.

| Thing | Where | Detail |
|---|---|---|
| Broker + result backend | `docker-services.yml:12-16` | `INVENIO_BROKER_URL` / `INVENIO_CELERY_BROKER_URL` = RabbitMQ; `INVENIO_CELERY_RESULT_BACKEND` = `redis://cache:6379/2` |
| Worker process | `docker-compose.full.yml:92` | `celery -A invenio_app.celery worker --loglevel=INFO`, same image as the app, `uploaded_data` volume mounted |
| Task registration | `site/pyproject.toml:24` | `[project.entry-points."invenio_celery.tasks"] cds_rdm_tasks = "cds_rdm.tasks"` |
| Existing tasks | `site/cds_rdm/tasks.py` | `sync_users`, `sync_groups`, `sync_local_accounts_to_names`, `merge_duplicate_names_vocabulary`, `sync_alternate_identifiers`, `submit_community_inclusion_request` — all `@shared_task` |
| Post-commit publish hook | `site/cds_rdm/components.py:360`, `site/cds_rdm/clc_sync/services/components.py:35` | `self.uow.register(TaskOp(task, ...))` from a `ServiceComponent.publish` |
| File-service hook for uploads | `invenio_records_resources.services.files.components` | `FileServiceComponent` exposes a `commit_file` hook; the RDM file services are configured with components (`FileMetadataComponent`, `FileContentComponent`, …) |
| Reading bytes safely | `svc.files.get_file_content(identity, id_, file_key)` | Verified signature. There is also `svc.files.list_files(...)`, `read_file_metadata(...)`, `open_container_item(...)` |
| Storage is *not* a local directory | `site/cds_rdm/files.py:32` | `OffloadFileStorage` over `EOSFileStorage`/`PyFSFileStorage` — **a worker must read through the file service, never `open()` a path** |
| File bookkeeping | `RDMFileRecordMetadata` | Columns: `id, json, version_id, created, updated, key, record_id, object_version_id`. Size and checksum live on `FileInstance` (`size` BigInteger, `checksum` String), reached via `ObjectVersion` |
| Upload size reality | `invenio.cfg` | `FILES_REST_DEFAULT_MAX_FILE_SIZE = 1 TB`; `RDM_FILES_DEFAULT_MAX_FILE_SIZE` and quota = 50 GB; nginx allows 50 GB for `/draft/files/*/content` |
| Job administration | `invenio.cfg` | `JOBS_ADMINISTRATION_ENABLED = True`, and `site/pyproject.toml` registers `invenio_jobs.jobs` entries — a backfill can become an admin-visible job, not just a CLI command |
| Search side | OpenSearch 3.2.0, 1 GiB heap, **no** `ingest-attachment` | See [`OPENSEARCH_INGEST_ATTACHMENT_OPTION.md`](OPENSEARCH_INGEST_ATTACHMENT_OPTION.md) |

**The important gap to state plainly:** there is no extraction pipeline at all today. Files are stored, previewed and downloaded; their text is never read. Both workflows below (existing files, new uploads) are new code — Celery only supplies the transport.

---

## 3. Fit: Docling vs. the Tika plan already written

The earlier documents assume Apache Tika Server as the extractor. Docling is not a drop-in replacement; it is a different trade.

| Dimension | Apache Tika Server | Docling (`docling-serve`) | Winner for CDS |
|---|---|---|---|
| Job | Format-aware text dump | Structured document model (reading order, sections, tables, page provenance) | **Docling** |
| Scanned PDFs | No OCR by itself | OCR is a first-class stage, several engines | **Docling** |
| Tables | Text runs, structure lost | TableFormer rebuilds cells; exportable to Markdown/dataframe | **Docling** |
| Two-column academic PDFs | Reading order often interleaved | Layout model is the point of the project | **Docling** |
| Born-digital `.docx`/`.csv`/`.txt` | Fast, adequate | Fast direct parse, exact structure | Tie |
| Footprint | Small (hundreds of MB), JRE only | **4.4 GB** packaged CPU image; in-process instead adds torch (~0.5–1 GB CPU wheel) plus ~0.5 GB of weights | **Tika** |
| Dependencies | JVM | PyTorch + models; ~0.5 GB of weights on first run unless pre-baked | **Tika** |
| Latency | Typically < 1 s for a paper | ~0.8 s/page median on CPU, long tail | **Tika** |
| Output for search | Plain text, immediately indexable | Markdown/text too, but the useful framing needs a decision (see §7.3) | Tie |
| Licence | Apache-2.0 | MIT (models vary) | Tie |
| Security posture | Java parser, sandboxable | Python + ML runtime with a **2026 advisory batch** (file-read, span-based DoS, plugin-import classes). A third-party summary reports 2.132.0 as fixing all nine — *verify against GitHub advisories* → pin recent, sandbox hard | **Tika** |
| Ops burden | One small stateless container | Bigger image, model cache volume, thread tuning, memory pressure | **Tika** |

### 3.1 When Docling is clearly the right call

- The corpus is **PDF-heavy and academic** — CERN theses, conference proceedings, technical reports. That is exactly Docling's design target, and where Tika's plain text loses section structure and table cells.
- **Scanned documents matter.** A large share of legacy CDS material is scanned; Tika without OCR returns nothing usable, so a Tika-only pipeline would silently make those records "unsearchable" while claiming full-text search exists.
- You want **page numbers in snippets** ("matched on p. 12"). Docling's document model carries per-item provenance; a flat text dump does not.

### 3.2 When Docling is the wrong call

- **Throughput-bound, text-only** goals: "make PDFs greppable cheaply". Tika wins on cost per page by a wide margin.
- **Small footprint** is a requirement (the dev stack already caps OpenSearch at 1 GiB — a Docling container wants more than that on its own).
- **No appetite for ML supply-chain work**: pinned model artefacts, offline model cache, per-version re-extraction. Tika has one image tag to pin.

### 3.3 The pragmatic read for CDS

Docling's advantages are precisely the ones that make full-text search *feel* like it works on CERN content, and its costs are paid once (image, models) plus per page (CPU). But the cost is not small: a naive "extract everything in CDS" backfill of a large PDF corpus at ~1 s/page on CPU is a multi-week compute exercise, not an afternoon job.

**Therefore:** treat Docling as a *quality* upgrade over Tika, not as a prerequisite. The pipeline below is deliberately extractor-agnostic — one `EXTRACTOR` setting — so the Docling-vs-Tika decision can be measured on the same corpus with the same plumbing, exactly as Options A and B share a layer.

---

## 4. Architecture

### 4.1 The one-page picture

```text
publish ──► ServiceComponent.publish ──► uow.register(TaskOp(...)) ──┐
          FileServiceComponent.commit_file (drafts, optional)         │ after COMMIT
                                                                      ▼
                                             RabbitMQ ── queue: fulltext.extract
                                                                      │
                                                                      ▼
  ┌─ Celery worker (image = app + `docling` extra, -Q fulltext, --concurrency=1) ─
  │ 1. read record + file metadata through svc.files / FilesField
  │ 2. stream bytes from storage (PyFS / EOS / S3 — never a local path)
  │ 3. DocumentConverter.convert(DocumentStream(name, stream))
  │    converter built once per process, models loaded once
  │ 4. persist one rdm_fulltext_file row per file, own commit
  │ 5. project text into the search index (Option A dumper or Option B indexer)
  └──────────────────────────────────────────────────────────────────────────────
```

**Scale-out variant:** step 3 becomes `POST /v1/convert/file` to `docling-serve`, and the worker image carries no torch. Same task, same rows, same projection — only the client inside `extractors.py` changes.

### 4.2 Where the Docling process lives

The library always runs in *some* process. The only real question is which one, and whether you own it. Four placements, and they are not equivalent:

| Placement | Pros | Cons | Verdict |
|---|---|---|---|
| **A. Library in-process, dedicated `fulltext` worker** | No HTTP hop; the full `ConversionResult` in hand (`status`, `pages`, provenance); one deployment unit; no extra service to health-check; converter built once per process and reused | Torch + models (~0.5 GB of weights plus the torch runtime) in the worker image; **prefork multiplies memory** — the compose worker passes no `--concurrency`, so Celery defaults to one child per CPU, each with its own converter; a parser crash kills that child (recoverable, since `acks_late` redelivers, but the task restarts) | **Default** |
| **A2. Library via subprocess** (`docling convert …` per file) | Crash isolation without a service; memory returned to the OS when the process exits | Model load per invocation (seconds) unless a long-lived process is kept; text passes through a temp file or stdout; the structured result is lost unless `--to json` is also written | Fallback if per-file OOM becomes routine |
| **B. `docling-serve` container, HTTP client** | App/worker image stays lean; **one model copy serves N Celery workers**; server-side request limits for free; a crash is a 5xx | Extra service in compose and in the deploy; bytes uploaded per request; the option surface drifts between versions | **Scale-out variant** |
| **C. `docling-serve` with its own RQ engine** | Purpose-built distributed conversion | **A second scheduler beside Celery**: two retry models, two monitoring stories, no shared unit of work, and Celery would sit polling it | Rejected |

A and B execute *the same library code with the same models*; the difference is process ownership. That is why §7.1 has two settings — `CDS_FULLTEXT_EXTRACTOR` (which parser) and `CDS_FULLTEXT_TRANSPORT` (in-process or HTTP) — instead of the architecture having a fork.

Placement C is the trap worth naming: Docling Serve can queue jobs itself, so it is tempting to let it. Don't. Celery already owns retries, results and the post-commit lifecycle; if the service is used at all, it should be as a **stateless converter** (`/v1/convert/file`, one request per file, with a timeout), never as a second scheduler.

The one rule that holds in every placement: **do not run Docling in the default worker.** A 200-page OCR job sharing the queue with record indexing, CLC sync and notifications is a head-of-line block and several GB of resident memory in the process that must stay responsive.

### 4.3 Queue topology

Celery routing is what keeps a 200-page OCR job from delaying record indexing.

```python
# invenio.cfg (sketch)
CELERY_TASK_ROUTES = {
    "cds_rdm.fulltext.tasks.extract_record_fulltext": {"queue": "fulltext"},
    "cds_rdm.fulltext.tasks.extract_file_fulltext":   {"queue": "fulltext"},
}
CELERY_TASK_ANNOTATIONS = {
    "cds_rdm.fulltext.tasks.*": {
        "acks_late": True,
        "prefetch_multiplier": 1,
        "soft_time_limit": 900,
        "time_limit": 960,
    },
}
```

- **Separate queue, separate worker deployment.** Run `celery -A invenio_app.celery worker -Q fulltext --concurrency=2` as its own container so the default queue keeps serving indexing/CLC/notifications.
- `prefetch_multiplier=1` + `acks_late=True` prevents one worker from hoarding long jobs; make the task idempotent so a redelivery after a worker restart is harmless (it is, by design — see §5).
- Sizing rule: `concurrency × peak RSS per page batch ≤ container memory`, and `concurrency × DOCLING_NUM_THREADS ≈ CPU cores`. Do not oversubscribe threads; Docling's own guidance is to match cores, and CPU oversubscription is a known way to turn a 4-page PDF into minutes.

---

## 5. Data model

One row per `(record_id, file_key)` — the same table the A/B plans describe, extended for a structured extractor.

| Column | Type | Purpose |
|---|---|---|
| `id` | UUID PK | |
| `record_id` | UUID, indexed | RDM **record version** UUID (a new version is a new id) |
| `file_key` | String(255) | bucket key |
| `checksum` | String(255) | from `FileInstance.checksum`; detects replacement |
| `status` | Enum | `pending`, `processing`, `indexed`, `skipped_restricted`, `skipped_unsupported`, `skipped_too_large`, `failed` |
| `content` | Text | normalized text (Markdown-to-text or `export_to_text`), capped |
| `char_count`, `page_count` | Integer | measurement + snippet page mapping |
| `truncated` | Boolean | cap hit |
| `ocr_used` | Boolean | was OCR engaged (via the extractor's reported provenance) |
| `extractor` | String(64) | `docling` / `tika` — makes the A/B extractor comparison possible |
| `extractor_version` | String(64) | e.g. `docling 2.151.1`; enables selective re-extraction |
| `error`, `attempts` | Text / Integer | last failure, retry accounting |
| `extracted_at`, `indexed_at` | DateTime | `indexed_at` is the projection commit marker |
| `created`, `updated` | DateTime | mixin |

**Do not store the full `DoclingDocument` JSON per file** in v1. It is lossless and would enable chunk-level or page-level retrieval later, but it is several times the size of the text and would dominate the table. If page-anchored snippets become a requirement, add a `pages` JSONB column of `{page_no, char_start, char_end}` offsets — far smaller than the document model and enough to answer "which page".

---

## 6. The two workflows

### 6.1 Existing files (backfill)

Goal: make the current corpus searchable without touching the upload path.

1. **Enumerate, don't guess.** Page through published records: `RDMRecordMetadata` joined to `RDMFileRecordMetadata` → `ObjectVersion` → `FileInstance` for `key`, `size`, `checksum`, `mimetype`. `site/cds_rdm/cli.py:_delete_files()` already shows the `RDMFileRecordMetadata.query.filter(record_id=...)` pattern; the backfill is the read-only version of it.
2. **One Celery task per record, not per file**, dispatched in bounded batches (a few hundred ids per batch, then wait/poll). A per-file task multiplies broker traffic for a record with 40 files.
3. **Skip what cannot be indexed**, at enumeration time: restricted/embargoed files, unsupported mimetypes, files above `CDS_FULLTEXT_MAX_FILE_BYTES`.
4. **Rate-limit deliberately.** Backfill is a background tenant competing with user uploads for the same Docling container. Give backfill its own queue (`fulltext.backfill`) with low concurrency so a corpus run cannot starve post-publish extraction.
5. **Resumable by construction.** Since rows are keyed by `(record_id, file_key, checksum)`, re-running the backfill after an interruption skips completed work. The CLI must report counts (`queued`, `already indexed`, `skipped`, `failed`) and be safe to run twice.

Expose it as an `invenio_jobs` job (`JOBS_ADMINISTRATION_ENABLED = True` is already set) so an operator can start/stop a backfill in the admin UI and see progress, rather than SSHing to run a CLI command against production.

### 6.2 New uploads

Two hook points exist, and they answer different product questions.

**Option 1 — extract on publish (recommended baseline).**

```python
# site/cds_rdm/fulltext/components.py (sketch)
class FulltextExtractionComponent(ServiceComponent):
    def publish(self, identity, draft=None, record=None, **kwargs):
        if not current_app.config["CDS_FULLTEXT_ENABLED"]:
            return
        self.uow.register(TaskOp(extract_record_fulltext, str(record.id)))
```

- Mirrors the pattern already used at `site/cds_rdm/components.py:360` and `clc_sync/services/components.py:35`.
- `TaskOp` runs after commit, so the worker sees the final file set. No half-uploaded files, no draft garbage.
- Matches the upstream scoping: published files first.
- Cost: a freshly published paper is not content-searchable for a few seconds to a few minutes (a long PDF, longer). That must be stated in the UI, not hidden.

**Option 2 — extract on draft file commit (optional second phase).**

```python
# FileServiceComponent exposes commit_file(); the RDM draft file service is
# configured with a component list, so a CDS component can be appended.
class DraftFulltextComponent(FileServiceComponent):
    def commit_file(self, identity, id_, file_key, record, **kwargs):
        self.uow.register(TaskOp(extract_file_fulltext, str(record.id), file_key, draft=True))
```

- Lets the depositor **see** that their PDF is machine-readable before publishing, and lets the UI warn "this scan has no text layer, add OCR or a text version".
- Lets CERN curators spot "published but unsearchable" records before they go live.
- Costs, all real:
  - **Privacy:** draft file text is not public. It must live in a separate, clearly-marked store (`draft=true`), never in a public search index. If the draft is deleted, the text must be deleted — drafts are ephemeral, and orphan text is a leak.
  - **Waste:** drafts get replaced, re-uploaded and abandoned. Expect a high supersede rate; the checksum idempotency handles it, but the compute is spent.
  - **Double work:** publish must reuse the draft extraction if the checksum matches, otherwise the same PDF is parsed twice.

**Recommended sequencing:** publish-time extraction only in v1; draft-time extraction as an explicitly opted-in "check my file" action later, not automatic. Automatic draft extraction burns the most expensive resource in the system on documents that may never be published.

### 6.3 Lifecycle table (both workflows)

| Event | Behaviour | Mechanism |
|---|---|---|
| Draft file uploaded | Nothing (v1); optional check-only extraction later | `commit_file` component, `draft=true` |
| Record published | Extract all eligible files for the new version | `TaskOp` from `publish` |
| New version published | New `record_id` → new rows; previous version untouched | same hook |
| Files imported from previous version | Reuse row if `checksum` matches **and** `extractor_version` unchanged, else re-extract | checksum compare |
| File replaced in place (admin unlock, harvester) | Stale row detected and re-extracted | reconciliation compares `FileInstance.checksum` |
| File becomes public after embargo | Extract now | reconciliation compares effective access |
| File becomes restricted | Delete text + remove from index | reconciliation |
| Record restricted / unpublished / deleted | Purge rows + index documents | reconciliation + orphan sweep |
| Extractor upgraded (Tika→Docling, or Docling 2.15x→2.16x) | Selective re-extraction by `extractor_version` | CLI, opt-in |
| Docling container down | Rows stay `pending`/`failed`, retried with backoff; no data loss | Celery retry |

---

## 7. Implementation sketches

### 7.1 Settings

```python
# invenio.cfg
CDS_FULLTEXT_ENABLED = False
CDS_FULLTEXT_EXTRACTOR = "docling"            # "docling" | "tika" — the A/B switch
CDS_FULLTEXT_TRANSPORT = "inprocess"          # "inprocess" (default) | "http" (sidecar)
CDS_FULLTEXT_EXTRACTOR_URL = "http://docling:5001"   # only used by "http"
CDS_FULLTEXT_EXTRACTOR_API_KEY = "CHANGE_ME"  # DOCLING_SERVE_API_KEY, only used by "http"
CDS_FULLTEXT_EXTRACTOR_TIMEOUT = 300          # per file, generous but bounded
CDS_FULLTEXT_THREADS = 4                      # Docling inference threads; ≤ physical cores
CDS_FULLTEXT_MAX_FILE_BYTES = 50 * 10**6
CDS_FULLTEXT_MAX_PAGES = 300
CDS_FULLTEXT_MAX_CHARS_PER_FILE = 200_000
CDS_FULLTEXT_MAX_CHARS_PER_RECORD = 1_000_000
CDS_FULLTEXT_OCR = False                      # Docling's default is ON; state it explicitly
CDS_FULLTEXT_TABLES = True                    # TableFormer; torch is needed either way
CDS_FULLTEXT_PIPELINE = "standard"            # "standard" (models) | "native" (text layer, no torch)
CDS_FULLTEXT_MIMETYPES = {...}                # allow-list, not deny-list
```

Note the deliberate mismatch with the repository's own limits: `RDM_FILES_DEFAULT_MAX_FILE_SIZE` is **50 GB** and the global cap is 1 TB, while extraction is capped at 50 MB / 300 pages. That is correct — **storage policy and extraction policy are different policies**, and the skip must be recorded as `skipped_too_large` with a visible reason, not silently ignored.

### 7.2 Extractor client

One interface, two backends, so the extractor decision stays a measurement.

```python
# site/cds_rdm/fulltext/extractors.py (sketch)
class ExtractResult(NamedTuple):
    text: str
    truncated: bool
    page_count: int | None
    ocr_used: bool
    extractor: str
    extractor_version: str


def extract(stream, *, filename, mimetype) -> ExtractResult:
    """Dispatch to the configured extractor. Bounded read; no local temp path assumptions."""
```

**In-process backend** (default) — one converter per worker process, models loaded once:

```python
# site/cds_rdm/fulltext/extractors.py (sketch)
from docling.datamodel.base_models import ConversionStatus, DocumentStream
from docling.datamodel.pipeline_options import (
    AcceleratorDevice,
    AcceleratorOptions,
    PdfPipelineOptions,
)
from docling.document_converter import DocumentConverter, PdfFormatOption

_converter = None


def _get_converter() -> DocumentConverter:
    """Init is seconds and ~0.5 GB of weights: build once per process, never per file."""
    global _converter
    if _converter is None:
        opts = PdfPipelineOptions(
            do_ocr=current_app.config["CDS_FULLTEXT_OCR"],
            do_table_structure=current_app.config["CDS_FULLTEXT_TABLES"],
            generate_page_images=False,   # never needed to extract text
        )
        opts.accelerator_options = AcceleratorOptions(
            num_threads=current_app.config["CDS_FULLTEXT_THREADS"],
            device=AcceleratorDevice.CPU,
        )
        _converter = DocumentConverter(
            format_options={"pdf": PdfFormatOption(pipeline_options=opts)},
            allow_external_plugins=False,
        )
    return _converter


def extract(stream, *, filename, mimetype) -> ExtractResult:
    source = DocumentStream(name=filename, stream=stream)   # no temp file
    result = _get_converter().convert(
        source,
        max_num_pages=current_app.config["CDS_FULLTEXT_MAX_PAGES"],
        max_file_size=current_app.config["CDS_FULLTEXT_MAX_FILE_BYTES"],
    )
    doc = result.document
    return ExtractResult(
        text=doc.export_to_text(),
        truncated=result.status == ConversionStatus.PARTIAL_SUCCESS,
        page_count=len(doc.pages),
        ocr_used=current_app.config["CDS_FULLTEXT_OCR"],
        extractor="docling",
        extractor_version=version("docling"),   # importlib.metadata
    )
```

Notes on that sketch, each grounded in a real failure mode:

- OCR is **on by default** with `OcrAutoOptions`; `do_ocr=False` must be set explicitly. It is the biggest single CPU saver (~60% in the technical report) and it does not remove torch — see §1.2.
- `result.status` is the authoritative outcome (`SUCCESS`, `PARTIAL_SUCCESS`, `SKIPPED`, `FAILURE`) — map it to `indexed` / `truncated` / `skipped_*` / `failed` rather than inferring from empty text.
- `len(doc.pages)` gives the page count for free; that is the provenance Option B wants for "matched on p. 12".
- `DocumentStream` takes a binary file-like. If `get_file_content` hands back a non-seekable iterator, spool it to a tmpfs file instead of `.read()`-ing 50 MB into RAM.
- Thread safety of a shared `DocumentConverter` is not documented as guaranteed *(verify)*; with `--concurrency=1` and one task at a time this does not arise, and it is the reason not to reach for `--pool=threads` casually.

**HTTP backend** (scale-out variant), using the documented synchronous multipart endpoint:

```python
files = {"files": (filename, stream, mimetype or "application/octet-stream")}
data = {
    "to_formats": "text",          # plain text for indexing; "md" if we keep Markdown
    "do_ocr": "true" if ocr else "false",
    "max_num_pages": str(max_pages),
    "max_file_size": str(max_bytes),
}
resp = requests.post(
    f"{url}/v1/convert/file",
    headers={"X-Api-Key": api_key},
    files=files, data=data, timeout=timeout,
)
```

Response handling, per the documented shape: `{"document": {"text_content": ...}, "status": "success|partial_success|skipped|failure", "processing_time": ..., "errors": [...]}`. Rules:

- `status != success` → persist the error, **do not** retry blindly; `failure` with a parse error is permanent for that file.
- Treat `partial_success` as usable text with `truncated=True`-like semantics and record it.
- Never log extracted text; log lengths, page counts, durations, statuses.
- Verify the exact multipart field names and option names against `/docs` on the pinned image — Docling Serve's option surface has changed across versions (`ocr_engine` → `ocr_preset`, v1 API migration). **This is the single most likely source of a broken first integration.**

### 7.3 Where the extracted text goes

Docling can emit Markdown or plain text. Decide once, because it affects the index:

| Choice | Use when | Consequence |
|---|---|---|
| **Plain text** (`to_formats=text`) | Default | Smallest index, no markup noise in snippets, no heading structure |
| **Markdown** | You want section headings and table rows as structure | Markers (`#`, `|`) leak into `<em>` snippets and into term frequencies unless stripped |

For search, plain text is the safer default; keep the Markdown only if a later feature (chunked retrieval, structured snippets) needs it. Do not index both in v1.

Then projection is exactly the A/B decision already documented — this pipeline does not change it:

- **Option A:** `SearchDumperExt` adds `fulltext.content` to the record document; permissions inherited from the record.
- **Option B (recommended in the evaluation):** bulk-index one document per file into `cds-rdm-fulltext-files`, reauthorize with `read_many` before showing snippets.

Docling adds one capability Option A cannot express: `page_count` and (if offsets are stored) "matched on p. 12". That strengthens Option B slightly, because file-level documents already carry `file_key` and can carry page anchors.

### 7.4 Task

```python
# site/cds_rdm/fulltext/tasks.py (sketch)
@shared_task(bind=True, max_retries=3, acks_late=True)
def extract_record_fulltext(self, record_id):
    record = RDMRecord.get_record(record_id)          # system context, inside the worker
    for entry in eligible_files(record):              # key, size, checksum, mimetype
        row = get_or_create_row(record_id, entry.key)
        if row.checksum == entry.checksum and row.extractor_version == current_version():
            continue                                  # idempotent
        mark_processing(row); db.session.commit()
        try:
            stream = current_rdm_records_service.files.get_file_content(
                system_identity, record_id, entry.key
            )
            result = extract(stream, filename=entry.key, mimetype=entry.mimetype)
            persist(row, result); db.session.commit()  # per file, not per record
        except TransientExtractorError as exc:
            db.session.rollback()
            raise self.retry(exc=exc, countdown=60 * (2 ** self.request.retries))
```

Non-negotiables in that sketch:

- **Reads go through `files.get_file_content`**, so EOS/PyFS/S3 all work and the offload storage class in `site/cds_rdm/files.py` is respected.
- **Per-file commit.** One encrypted PDF must not roll back 40 successful extractions.
- **Retry only transient failures** (timeout, connection reset, 429/503 from the converter). A corrupt or unsupported file is permanent: store the reason, don't burn retries.
- **Idempotent on `(checksum, extractor_version)`**, which makes `acks_late` redelivery safe.
- **Never hold the DB session open across the conversion.** Extraction can take minutes; a transaction held that long will surface as lock contention on a busy repository. Commit `processing` first, convert, then commit the result.

### 7.5 Two deployment recipes

**Recipe A — in-process (default).** The repository already parameterises image extras: `Dockerfile:62` declares `ARG BUILD_EXTRAS="--extra sentry --extra xrootd"` and both `uv sync` calls pass `$BUILD_EXTRAS`. Docling therefore becomes an extra, not a dependency of the web app:

```toml
# pyproject.toml (root, next to the existing sentry/xrootd extras)
[project.optional-dependencies]
docling = [
  # layout + TableFormer only: no RapidOCR, no onnxruntime (OCR is off in §7.1)
  "docling-slim[format-pdf,models-local,format-office,format-web,format-latex,format-email,format-iwork,feat-chunking,extract-core,service-client,cli]>=2.151,<3",
  "opencv-python-headless",   # TableFormer needs cv2; the RapidOCR extra would have brought it
]
```

Installing `docling` instead would drag in `docling-slim[standard]`, which always includes RapidOCR and onnxruntime — a whole inference stack you would never call with `do_ocr=False`. Note the distribution rename for diagnostics: `importlib.metadata.version("docling-slim")`, or `docling.__version__` *(confirm which exists on the pinned version)*.

The fulltext worker is then the same image built with the extra, started on its own queue:

```yaml
  fulltext-worker:
    build:
      context: ./
      args:
        BUILD_EXTRAS: "--extra sentry --extra xrootd --extra docling"
    command: ["celery", "-A", "invenio_app.celery", "worker",
              "-Q", "fulltext", "--concurrency=1", "--loglevel=INFO"]
    mem_limit: 4g
    volumes:
      - docling_models:/opt/invenio/.cache/docling   # pre-baked weights; verify the real path
```

Four details decide whether that actually builds and runs:

- **CPU-only torch.** A plain resolve pulls the CUDA wheels and the NVIDIA libraries (multi-GB) into a CPU-only image. Pin the CPU index:
  ```toml
  [[tool.uv.index]]
  name = "pytorch-cpu"
  url = "https://download.pytorch.org/whl/cpu"
  explicit = true

  [tool.uv.sources]
  torch = { index = "pytorch-cpu" }
  ```
- **Run `uv lock` after adding the extra.** The builder finishes with `uv sync --frozen --no-dev $BUILD_EXTRAS` (`Dockerfile:79`), so a lock file unaware of `docling` fails the build rather than quietly installing it.
- **`--concurrency=1`.** Prefork is Celery's default pool and the compose worker sets no concurrency, so a many-core node would load one copy of torch and the models per child. One child, one converter, one copy. If throughput matters more than memory, raise it deliberately and budget the per-child RSS *(measure in Phase 0)*, or use Recipe B where copies are shared.
- **Model weights at build time.** `docling-tools models download` during the image build (or a mounted cache) avoids a silent ~0.5 GB download on the first conversion — which fails outright behind an egress-blocked network.

**Recipe B — `docling-serve` sidecar (scale-out).** Declared next to `search` and `mq` in `docker-services.yml`:

```yaml
  docling:
    image: quay.io/docling-project/docling-serve-cpu:vX.Y.Z   # pin an explicit version
    restart: "unless-stopped"
    environment:
      - "DOCLING_SERVE_API_KEY=CHANGE_ME"
      - "DOCLING_SERVE_MAX_FILE_SIZE=52428800"
      - "DOCLING_SERVE_MAX_NUM_PAGES=300"
      - "DOCLING_SERVE_MAX_DOCUMENT_TIMEOUT=600"
      - "DOCLING_NUM_THREADS=4"
      - "DOCLING_DEVICE=cpu"
    volumes:
      - docling_models:/opt/app-root/src/.cache   # pre-baked weights; verify the real path
    mem_limit: 4g
```

Server-side limits are **unbounded by default** (`MAX_FILE_SIZE`, `MAX_NUM_PAGES`) and the document timeout defaults to days, so set all three or one 900-page scan occupies the converter for hours.

**Hardening that applies to both recipes** (this is the part prototypes skip):

- **Untrusted input stays untrusted.** In Recipe B the converter needs no network at all: `internal: true`, or a policy allowing only app→docling. In Recipe A the worker needs SQL/RabbitMQ/OpenSearch, so instead keep Docling's own remote paths off — `allow_external_plugins=False`, remote-services off, no remote OCR endpoint — and restrict the worker's egress to the known internal hosts.
- **Non-root, read-only root filesystem, tmpfs scratch**, a `mem_limit` and a pids limit.
- **Pin a recent version** (≥ 2.132.0 per the third-party advisory summary in §3 — confirm against GitHub's advisory list) and treat an upgrade as a deliberate re-extraction event.
- **Never log extracted text**; log lengths, statuses, page counts and durations.

## 8. Pros and cons, summarised

### Pros of Celery + Docling here

1. **No new orchestration to invent or operate.** Broker, backend, worker process and post-commit task pattern already exist and are used in production code in this repo.
2. **The heavy work is off the request path** and survives restarts, with retries and result visibility.
3. **Docling genuinely improves recall on CERN-like corpora**: scans become searchable via OCR; two-column papers get correct reading order; table content survives as cells rather than word soup.
4. **Page/file provenance** enables honest snippets ("`paper.pdf`, p. 12"), which is a real product difference over flattened text.
5. **The parser is off the request path**: a hostile or broken file cannot touch a web worker or an open database transaction. In-process it can still crash a worker child — which `acks_late` redelivery absorbs, at the cost of restarting that task.
6. **Extractor stays swappable**: the same pipeline can run Tika today and Docling tomorrow, which is exactly the comparison issue #756 needs.

### Cons and honest costs

1. **Weight.** Either the 4.4 GB packaged image (sidecar) or torch plus the model weights in the worker image (in-process) — with a memory limit well above the rest of the dev stack. This is the single biggest argument against Docling at CDS, and neither placement makes it disappear. Note what it is *not*: turning OCR off does not buy it back, because torch pays for the layout and table models (§1.2). Only dropping to Tier 0 removes it, and that removes the reason to use Docling.
2. **Throughput.** ~0.8 s/page median on CPU with a long tail; a corpus backfill is a compute project with a real bill, and OCR roughly doubles-to-triples it.
3. **Python-side supply chain risk.** A 2026 advisory batch (file read, span-based DoS, plugin import) means pinning, sandboxing and a re-extraction plan are mandatory, not optional.
4. **A new operational surface either way**: in-process means a second image variant to build, scan and keep in lockstep with the app; sidecar means health checks, a model cache, limits and one more URL to keep alive at 3 a.m.
5. **Latency to searchable**: publish → extractable → indexed is now seconds-to-minutes and must be communicated.
6. **The pipeline is the easy half.** Permissions, index placement, snippets, lifecycle and stale-text handling remain the hard parts — and they are unchanged by choosing Docling.
7. **Text volume is bigger than Tika's** for structured documents (Markdown/table structure), which pushes against the index-growth concerns already documented for Option A.

### 8.1 Decision rule

Adopt Docling if, on a representative CDS sample, it delivers **materially more usable text** (measured as: fraction of files yielding ≥ N readable characters, and correct retrieval of known phrases) than Tika on **scanned and two-column PDFs**, at a per-file CPU cost the backfill can absorb. If the gain is small, the 4.4 GB and the extra ops are not justified, and Tika plus a later OCR stage is the better trade. That is a measurement, not an opinion — §10 lists the numbers.

---

## 9. Phased plan

Effort is sequencing, not commitment; one developer familiar with the codebase.

### Phase 0 — ground truth (0.5–1 day, no feature code)

- Install the slim extra set in a throwaway venv on this repo's Python. Both blockers are already cleared on paper: torch 2.9.1 publishes `cp314` manylinux wheels (verified), and Docling's pin is `torch<3.0.0,>=2.2.2`, so 2.9.1 satisfies it. Then convert, from the library, a born-digital PDF, a scanned PDF, a two-column paper with tables, a `.docx`, a `.csv` and a `.txt`; record `result.status`, `len(doc.pages)`, wall time, peak RSS and installed size per file — with OCR off and `--no-tables` as the two control runs.
- Only if Recipe B is being considered: run the pinned `docling-serve-cpu` image and confirm `/docs`, the multipart field names, `to_formats=text`, and whether `max_num_pages`/`max_file_size` are per-request fields or env-only.
- Confirm the effective file-access/embargo fields on the targeted `invenio-rdm-records` version (`uv.lock` pins 36.0.0; the local venv has 37.0.0 — settle which one the prototype targets).
- Confirm `files.get_file_content` returns something `DocumentStream` (or `requests`) can consume without buffering a 50 GB file into memory, and decide the spool-to-tmpfs fallback.
- Confirm the Celery queue routing config works for a non-default queue in this app.

**Exit:** a one-page note with those answers, plus the corpus chosen for §10.

### Phase 1 — extraction only (2–3 days)

`rdm_fulltext_file` model + Alembic migration; `docling` optional extra + `uv lock` + worker image variant; `extractors.py` with the in-process backend (and the HTTP one behind `CDS_FULLTEXT_TRANSPORT`); `extract_record_fulltext` task; publish component + `TaskOp`; `fulltext` queue + worker command; CLI `extract --recid`.

**Exit:** publishing a record with a `.txt` and a `.pdf` produces two `indexed` rows; a restricted file produces `skipped_restricted` and stores **no text**; killing the converter mid-run leaves rows retryable and no partial text.

### Phase 2 — searchable (2 days)

Projection per the chosen option (A dumper or B indexer), then `q=content:` (A) or the content-mode query (B).

**Exit:** a phrase that exists only in a PDF body is found; a plain `q=` is unchanged; a restricted file's text is absent from matches, counts and snippets.

### Phase 3 — backfill (1–2 days)

Batched enumeration, `fulltext.backfill` queue with low concurrency, `invenio_jobs` job wrapper, resumability, progress reporting.

**Exit:** a 500-record sample completes unattended, reports counts, and re-running it queues nothing new.

### Phase 4 — drafts (optional, 1–2 days)

`commit_file` component with `draft=true`, separate retention, publish-time reuse by checksum, draft-deletion purge.

**Exit:** deleting a draft removes its extracted text; publishing a draft reuses the extraction rather than re-parsing.

### Phase 5 — measurement memo (1 day)

The numbers in §10, appended to `FULLTEXT_SEARCH_EVALUATION.md`, with an explicit keep/reject recommendation.

Rough total: **6–10 working days** for publish-time extraction plus backfill, excluding corpus preparation and review.

---

## 10. What must be measured

| Metric | How | Why it decides something |
|---|---|---|
| Text yield per format | Files producing ≥ 200 readable chars, by mimetype | The core "is Docling worth it" number |
| Scanned-PDF recovery | Scanned sample: Tika vs Docling(no OCR) vs Docling(OCR) | Justifies or kills the 4.4 GB and the OCR cost |
| Known-phrase retrieval | 30–50 hand-picked phrases from real bodies | Recall, not vibes |
| Seconds/page and p95 | `processing_time` from the response, per format | Backfill feasibility |
| Peak RSS per worker and per container | Container metrics during a batch | Sizing and concurrency |
| Failure rate by reason | `unsupported`, `timeout`, `too_large`, `encrypted`, `parse_error` | Ops load and UX messaging |
| Truncation rate | Rows with `truncated=true` | Whether caps are set wrong |
| Index growth | `_cat/indices` before/after per 1,000 records | Feeds the A/B decision |
| Publish→searchable lag | `extracted_at`/`indexed_at` minus publish time, p50/p95 | What the UI must say |
| Backfill throughput | Records/hour at chosen concurrency | Whether a full corpus run is viable |
| Permission correctness | Restricted/unpublished never searchable, including stale-document cases | Non-negotiable gate |

Decision rule: keep Docling if it materially beats Tika on scanned/two-column recovery **and** backfill throughput clears the corpus within an acceptable window; otherwise keep the pipeline and switch `CDS_FULLTEXT_EXTRACTOR` to Tika. That is why the extractor is a setting.

---

## 11. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Restricted-file text indexed or leaked via snippets | **Severe** | Index-time gate on effective access; never store restricted text; reauthorize before snippets (Option B) |
| Parser CVE / hostile document | **High** | Non-root, RO rootfs, tmpfs scratch, mem/pids limits, Docling's remote paths and external plugins disabled, a pinned recent version checked against the advisory list, explicit re-extraction on upgrade. Sidecar additionally gets no egress at all |
| Prefork loads one model copy per child | High (in-process) | `--concurrency=1` on the `fulltext` worker; measure per-child RSS before raising it |
| CUDA/nvidia wheels land in a CPU image | Medium (in-process) | Pin the PyTorch CPU index in `[tool.uv.sources]`; check `uv pip list` in the built image |
| Heavy image slows every deploy | Medium (in-process) | Build it only for the `fulltext` worker target; the web image keeps its current extras |
| Long jobs blocking indexing | High | Dedicated `fulltext` queue, `prefetch_multiplier=1`, low concurrency |
| Backfill starves interactive publishes | Medium | Separate `fulltext.backfill` queue at lower concurrency |
| Memory pressure / OOM kills | Medium | `mem_limit`, one file at a time per worker, no page images generated (`generate_page_images=False`) |
| Model download at first request | Medium | Pre-baked weights at build time (`docling-tools models download`) or a mounted cache |
| 50 GB upload meets 50 MB extraction cap → confusing "not searchable" | Medium | `skipped_too_large` surfaced in admin/record view with the reason |
| Text volume inflates the record index (Option A) | Medium | Prefer Option B; caps per file/record; measure |
| Duplicate/second queue (RQ) creeping in | Medium | Rule: Docling Serve is a stateless converter; Celery owns scheduling |
| Extracted text in logs | Medium | Log lengths/status only; review logging in the client |
| Draft text orphans and privacy | Medium | Draft-time extraction opt-in only; purge on draft delete |

---

## 12. Open questions to settle before Phase 1

- If Recipe B: does the pinned Docling Serve version accept `max_num_pages`/`max_file_size` as **per-request form fields**, or only as server-wide env vars? (Both exist in the docs; confirm on the image.) In-process this is moot: they are `convert()` arguments.
- In-process memory: what is the real RSS of one worker child with models loaded, per file type, and what does it peak at on the largest PDF in scope? That number sets `--concurrency` and `mem_limit`.
- Is a shared `DocumentConverter` safe to call from Celery's thread pool, or must concurrency stay at one process? (Undocumented; only matters if you want `--pool=threads` to share one model copy.)
- Does `--pipeline native` really run with only `docling-slim[format-pdf]` installed — no `models-local`, no torch? If yes, Tier 0 (§1.2) becomes a genuine low-cost fallback for born-digital files, and the tier can be chosen per mimetype.
- How much does Tier 1 versus Tier 0 actually differ on *this* corpus? That is the measurement that decides whether the layout model earns its torch dependency, and it belongs in the same 200-file sample as Docling-vs-Tika.
- Which extractor does the prototype standardise on for the A/B comparison: one, or both on the same sample? (Recommend both on a 200-file sample, Docling for the full backfill.)
- Does the record view need a "searchable / not searchable" indicator for depositors? If yes, it belongs in the same component that records `skipped_*` reasons.
- Does the deployment target accept either a heavier image (in-process) or an extra service plus a multi-GB memory reservation (sidecar)? If neither, Tika is the only realistic option and Docling becomes an offline curation tool.
- Retention rule for extracted text: purge on restriction, deletion, and on request? The table must have an owner and a documented lifespan.

---

## 13. Bottom line

**Celery: yes.** It is already the right tool here and needs configuration, not invention — a dedicated queue, a dedicated worker, and the same `TaskOp`-after-commit pattern the repository uses for alternate identifiers and CLC sync.

**Docling: yes, conditionally — as a library, in-process, at Tier 1.** It is the better parser for the content CDS actually holds (two-column PDFs, tables, and scans if Tier 2 is ever enabled), and the only one of the two that can honestly claim to make a scanned report searchable. It costs torch and the layout/TableFormer weights in a dedicated worker image — a cost that turning OCR off does **not** avoid — plus ~0.8 s/page on CPU, a hardening pass, and a version-pinning discipline: all payable once, plus a compute bill for the backfill.

**The architecture that follows from both:** Celery orchestrates; Docling runs in-process inside a dedicated `fulltext` worker at low concurrency, with `docling-serve` kept as the scale-out variant behind the same `extractors.py` interface; our task persists per-file rows through the file service abstraction; and the projection into OpenSearch stays the A/B decision that was already made. Extraction is therefore independent of where the text ends up — and both the extractor and its transport are settings, so Docling-vs-Tika and in-process-vs-sidecar get settled by measurement rather than by preference.

---

## References

- Docling docs — supported formats: <https://docling-project.github.io/docling/usage/supported_formats/>
- Docling docs — OCR engines and languages: <https://docling-project.github.io/docling/concepts/OCR/>
- Docling docs — advanced options (size/page limits): <https://github.com/docling-project/docling/blob/main/docs/usage/advanced_options.md>
- Docling technical report (runtime benchmarks): <https://arxiv.org/abs/2408.09869>
- Docling Serve — REST API, async tasks, response shape: <https://docling-project.github.io/docling/usage/api_server/rest_api/>
- Docling Serve — deployment, engines, limits: <https://docling-project.github.io/docling/usage/api_server/deployment/>
- Docling Serve — configuration reference: <https://github.com/docling-project/docling-serve/blob/main/docs/configuration.md>
- Docling Serve — container images and sizes: <https://github.com/docling-project/docling-serve>
- Docling on PyPI (version, Python range, MIT): <https://pypi.org/project/docling/>
- Docling Python API (`DocumentConverter`, `DocumentStream`, `ConversionResult`): <https://docling-project.github.io/docling/reference/document_converter/>
- Docling CLI reference (`docling convert`, `docling-tools models download`): <https://docling-project.github.io/docling/reference/cli/>
- PyTorch CPU wheel index: <https://download.pytorch.org/whl/cpu>
- PyTorch 2.9.1 `cp314` wheels verified present on PyPI (manylinux_2_28_x86_64, aarch64)
- Repository evidence: `docker-services.yml`, `docker-compose.full.yml:92`, `site/pyproject.toml:24`, `site/cds_rdm/tasks.py`, `site/cds_rdm/components.py:360`, `site/cds_rdm/clc_sync/services/components.py:35`, `site/cds_rdm/files.py:32`, `invenio.cfg` (file size limits, `JOBS_ADMINISTRATION_ENABLED`)
- Companion documents: [`TIKA_WORKER_EXPLAINED.md`](TIKA_WORKER_EXPLAINED.md), [`OPENSEARCH_INGEST_ATTACHMENT_OPTION.md`](OPENSEARCH_INGEST_ATTACHMENT_OPTION.md), [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md), [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md)
