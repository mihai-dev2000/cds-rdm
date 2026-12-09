# What a Tika worker is, and how it extracts text from files

**Status:** explanatory note for the full-text work in [issue #756](https://github.com/CERNDocumentServer/cds-rdm/issues/756). Companion to [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md), [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md) and [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md). It explains one component; it does not decide the search design.

**Scope:** what Tika is, what the phrase "Tika worker" should mean here, what it returns, where it would sit in this repository, and what it explicitly cannot do. Version-specific facts were checked against Tika's own docs and release notes in **November 2026**; anything that must be confirmed on a pinned image is marked *verify*.

---

## 1. Short answer

Apache Tika is a Java toolkit that turns a file into **(a)** its media type, **(b)** its metadata, and **(c)** its text content — behind a single interface, for a very large number of formats. It is not a search engine, not a queue, and not an OCR engine by default.

There is no such product as "the Tika worker". The phrase in our plans describes **two separate things working together**:

| Piece | What it is | Where it runs |
|---|---|---|
| **Tika Server** | A stock Apache container exposing Tika over HTTP on port 9998. Stateless, no database, no knowledge of records. | Its own container / pod, next to the app |
| **Our extraction worker** | A Celery task in this codebase that reads a file from storage, `PUT`s the bytes to Tika, normalizes the response, and persists it | The existing Celery worker |

So the value is not "Tika searches our files". The value is: **one HTTP call converts almost any uploaded file into UTF-8 text, so we do not write or maintain a parser per format** — and then *we* decide what to do with that text (store it, index it, show snippets).

```text
file in storage ──► our Celery task ──PUT bytes──► Tika Server (9998)
                        │                              │
                        │◄──────── text/plain ─────────┘
                        ▼
              normalize · cap · persist (Postgres row)
                        ▼
              project into OpenSearch (Option A: record doc, Option B: file doc)
```

Tika is the **left half** of full-text search. The right half — index placement, permissions, ranking, snippets — is the subject of the other two documents. Keeping those decisions separate is the point made in `FULLTEXT_SEARCH_EVALUATION.md`: "text extraction and search indexing are separate decisions".

---

## 2. What Tika actually is

Tika is an Apache project (Apache-2.0 licence) built around three ideas composed into one pipeline:

| Layer | Job | Example |
|---|---|---|
| **Detector** | Decide what the bytes *are*, from content and magic numbers, with filename only as a hint | A file named `paper.pdf` that is really a ZIP is detected as `application/zip` |
| **Parser** | Understand a specific format and emit events: text, structure, embedded documents | PDFBox for PDF, POI for DOCX/XLSX/PPTX, a CSV parser, an HTML parser |
| **Handler / emitter** | Decide the *shape* of the output | Plain text, HTML, XHTML, Markdown, JSON, or "metadata only" |

Because these are pluggable, Tika covers a wide surface without us owning the complexity: born-digital PDF, Office Open XML (`.docx`, `.xlsx`, `.pptx`), legacy Office (`.doc`, `.xls`), OpenDocument, RTF, EPUB, HTML, CSV/TSV, plain text, and nested containers (a `.docx` is a ZIP; a PDF can embed attachments; an email can carry them). Tika's own claim is support for "over a thousand different file types", which is a statement about detection breadth, not about equal extraction quality.

Two consequences worth internalizing:

- **Format knowledge lives in one place, not in CDS.** A new Office version or a PDF oddity is fixed by bumping a container image, not by changing our code.
- **Quality varies by format and by file.** A born-digital LaTeX-produced PDF extracts well; a two-column scanned PDF without OCR extracts as noise or nothing. Tika will not tell you it did a bad job — that judgment is ours (see §6).

---

## 3. Why a server and a worker, instead of a library

There are three ways to use Tika, and the plans deliberately pick the third:

| Approach | Why not |
|---|---|
| **Java library in-process** | Puts a JVM inside the Python app container: hundreds of MB of image, GC pauses in a web process, and a parser bug becomes a web-worker crash. |
| **`tika-python`** | A convenient client, but by default it downloads a Tika JAR at runtime. That is an unpinned binary appearing at deploy time — not acceptable for a service that must be reproducible and auditable. |
| **Tika Server over HTTP** (`requests`) | A separate, replaceable container. Crash isolation, independent scaling, independent upgrades, and a clean failure boundary. `requests` is already present in this environment (2.34.2, transitive), so no new HTTP client is needed. |

The cost is one network hop and a service to operate. In exchange:

- **Blast radius.** A malicious or broken file can exhaust the Tika container's memory without touching Postgres, Celery, or the web app.
- **Version pinning as an operational act.** The image tag *is* the extractor version, recorded per row, so a later re-extraction can be selective ("everything extracted with 3.x").
- **Replaceability.** GROBID for scholarly PDFs, an OCR stage, or a different parser can be added behind the same client interface without rewriting callers. This is what makes Option B's "shared extraction layer" claim meaningful.

---

## 4. What it returns for a typical CDS file

For a `paper.pdf`, `PUT /tika/text` returns something close to:

```text
Search for dark matter with the ATLAS detector
John Smith, Maria Rossi
Abstract
A search for dark matter produced in association with a Higgs boson...
1 Introduction
...
```

Roughly: reading order preserved as best the format allows, whitespace and line breaks as the parser emits them, no layout, no figures, no page numbers as structure. Table cells become text runs, equations become whatever glyphs the PDF contains (often mangled — see §6).

Alongside the text, `PUT /meta` (or `/rmeta`) returns document properties: `Content-Type`, title, author, page count, creation tool, and format-specific keys such as `pdf:encrypted` or `pdf:ocr-page-count`. These are useful for **triage** — "this PDF is encrypted", "this PDF looks like a scan" — not as catalogue metadata. CDS record metadata stays authoritative; Tika's metadata is a by-product of parsing and should not leak into the record.

After extraction, the text still needs our own normalization, because parsers are inconsistent: collapse runs of whitespace, drop NUL and control characters, normalize line endings, keep UTF-8. That step belongs in our client, not in Tika — it is where the per-file and per-record character caps are also applied.

---

## 5. The extraction call, concretely

### 5.1 Endpoints we would use

| Endpoint | Purpose | Used by us |
|---|---|---|
| `PUT /tika/text` | Body in, plain text out | **Yes — the main call** |
| `PUT /tika` | Body in, default representation out (Markdown on 4.x) | No — Markdown adds syntax we would have to strip |
| `PUT /meta` | Metadata only, no text | Optional, for triage |
| `PUT /rmeta` | Metadata for the container plus every embedded document | Only if we ever need embedded attachments |
| `PUT /detect` | Media type only (`/detect/stream` on 3.x) | Optional pre-check |
| `GET /version` | Returns e.g. `Apache Tika 4.1.0` | **Yes — readiness probe and `extractor_version`** |
| `GET /status` | Active tasks, files processed (opt-in on 4.x) | Optional, for operations |

One deliberate correction to the sketches in the Option A and B plans, which said `PUT /tika` with `Accept: text/plain`: that header works on 3.x, but the **path-based handler `/tika/text` exists on both 3.x and 4.x** and does not depend on content negotiation changes between majors. Use the path form.

### 5.2 What the worker does

```python
# site/cds_rdm/fulltext/extractor.py (sketch)
def extract(filestream, mimetype: str, filename: str) -> ExtractResult:
    response = requests.put(
        f"{current_app.config['CDS_FULLTEXT_TIKA_URL']}/tika/text",
        data=_bounded_iter(filestream, limit=max_bytes),   # never read the whole file into memory
        headers={
            "Content-Type": mimetype,
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
        timeout=current_app.config["CDS_FULLTEXT_TIKA_TIMEOUT"],
        stream=True,
    )
    if response.status_code != 200:
        raise ExtractionError(code=response.status_code)
    return normalize(response.text, max_chars=per_file_cap)
```

Rules that matter more than the code:

- **`Content-Type` is a hint, not a guarantee.** Tika detects from bytes; sending the recorded MIME type improves accuracy but never overrides detection. Our allowlist is still checked *before* the call, because we do not want to ship arbitrary binaries to a parser farm on the off chance.
- **Bound both directions.** A size gate before download, a hard read cap while streaming, and a response timeout. Defaults in the plans: 50 MB per file, 120 s, 200k characters per file, 1M per record.
- **One file per call.** No batching in v1. Per-file rows, per-file commits, per-file errors.
- **Record the version.** `GET /version` once at startup (or per call) → stored as `extractor_version`, so a future re-extraction is a query, not a guess.
- **Never let the user control the URL.** Tika fetches nothing on our behalf in these endpoints (we always stream the bytes ourselves), which avoids the whole class of server-side request forgery problems. Do not switch to a "fetch this URL" mode later without revisiting that.

### 5.3 Failure taxonomy — mapping Tika's codes to our state

Tika Server 4.x documents these responses; the mapping to our persisted `status` / `error_reason` is the useful part:

| Code | Meaning in Tika | Our handling |
|---|---|---|
| `200` | Parsed | Store text; `status = done` |
| `204` | Nothing to return (e.g. no attachments on unpack) | `status = empty`, not an error |
| `400` | Unknown handler / bad request | Bug in our client — alert, no retry |
| `413` | Request body over the server's size limit | `status = too_large`; our own size gate should have caught it first |
| `408` | Body stalled past the server read timeout | Retry once, then `status = timeout` |
| `422` | Known type, unparsable (password-protected, unsupported version) | `status = unparsable`; **no retry** — it will fail identically forever |
| `429` | All forked workers busy / in-flight bytes over budget | **Retry with backoff** — this is capacity, not a bad file |
| `500` | Parser internal error | Bounded retry, then `status = tika_error` |
| `503` | Forked worker timed out, OOM'd, or crashed | Bounded retry, then `status = tika_error`; this is the case crash isolation exists for |

Two notes. First, this table is **4.x** behaviour; 3.x differs in details (notably no forked-worker `429`, and different codes for some parse failures), so the client should map codes against the pinned major version rather than assume this table. Second, `422` versus `503` is the distinction that decides whether a retry loop is useful at all: an encrypted PDF retried a thousand times is still encrypted.

---

## 6. What Tika does not do

This section exists because the most expensive failure mode of a full-text feature is promising more than the extractor delivers.

| Not provided | Consequence for CDS |
|---|---|
| **OCR by default** | The standard image contains pure-Java parsers. A scanned PDF yields *little or no text, and no error*. The `-full` image adds Tesseract (plus GDAL, ImageMagick, fonts); even then, confirm OCR actually ran — on 4.x check `tk:parsed-by-full-set` for `TesseractOCRParser`, not `pdf:ocr-page-count`, which only counts pages that *looked* like they needed it. |
| **Handwriting, figures, photos** | Not text. A poster or a photo of a page contributes nothing. |
| **Reliable equations** | LaTeX-generated PDFs store glyphs, not formulas. Searching for `$m_h = 125$` will not work; searching "Higgs mass" in the prose will. For a CERN repository this is the single largest expectation gap and should be stated in any user-facing description of the feature. |
| **Layout fidelity** | Multi-column papers, tables, footnotes, and headers/footers come out in imperfect reading order. Repeated headers pollute every chunk; a table's cells lose their row/column relationship. |
| **Language handling** | No stemming, no translation, no language-specific analysis in our pipeline. Language detection exists as an endpoint, but the useful decision — which analyzer to index with — is made in OpenSearch, not here. |
| **Deduplication** | The same PDF uploaded twice is extracted twice. Deduplication, if wanted, is ours (checksum-keyed, which the plans already do per file). |
| **Persistence** | Tika Server is stateless. If we do not store the text, it exists only in the HTTP response. |
| **Job semantics** | No queue, no retries, no progress tracking for our jobs. That is Celery's job; Tika only answers one request. |
| **Any authorization** | Tika will parse a restricted file just as happily as a public one. Access decisions are entirely ours, and in Option B they are the whole design. |

The practical summary: **Tika gives us recall on born-digital text, not understanding.** For scholarly PDFs, that already covers titles, abstracts, author lists, captions and body prose — usually the majority of what users search for.

---

## 7. Where it plugs into this repository

The extraction layer is identical for Option A and Option B; only the projection target differs. Pieces, in dependency order:

| Piece | Location | Purpose |
|---|---|---|
| Extractor client | `site/cds_rdm/fulltext/extractor.py` | Allowlist, call Tika, normalize, cap, classify errors |
| Model + migration | `site/cds_rdm/fulltext/models.py`, Alembic revision | `rdm_fulltext_file` rows: record id, file key, checksum, text, status, `extractor_version` |
| Celery task | `site/cds_rdm/fulltext/tasks.py`, registered under `invenio_celery.tasks` | Idempotent per `(record_id, file_key, checksum)`; retries only where retrying helps |
| Publish hook | `site/cds_rdm/components.py` | `TaskOp` after commit — the worker sees committed records and files |
| Config | `invenio.cfg` | `CDS_FULLTEXT_*` settings, default off |
| CLI | `site/cds_rdm/cli.py` (`cds_admin` group) | `extract`, `index`, `status`, `reconcile`, `purge` |
| Dev service | `docker-services.yml` | The container below |

The dev container — **no published port**, internal network only:

```yaml
  tika:
    image: apache/tika:4.1.0-1        # immutable tag form; confirm the build number on Docker Hub — see §8
    restart: "unless-stopped"
    mem_limit: 2g
    # deliberately no ports: — the app reaches it at http://tika:9998
```

with the app environment gaining:

```yaml
      - "CDS_FULLTEXT_TIKA_URL=http://tika:9998"
```

and configuration alongside the existing `CDS_*` settings:

```python
CDS_FULLTEXT_ENABLED = False
CDS_FULLTEXT_TIKA_URL = "http://tika:9998"
CDS_FULLTEXT_TIKA_TIMEOUT = 120
CDS_FULLTEXT_MAX_FILE_BYTES = 50 * 10**6
CDS_FULLTEXT_MAX_CHARS_PER_FILE = 200_000
CDS_FULLTEXT_MAX_CHARS_PER_RECORD = 1_000_000
```

**Security note that is not optional:** Tika Server performs **no authentication** and parses untrusted input by design. Its own documentation warns to expose it only on a trusted, access-controlled network, and notes that the Docker images bind `0.0.0.0` (unlike the JAR, which binds localhost). Hence: no `ports:` mapping in Compose, no ingress route, and a network policy in any real deployment. The port-mapping footgun is real — `-p 9998:9998` publishes past host firewalls.

---

## 8. Version reality check (November 2026)

This is the part most likely to go stale, so it is stated with dates:

| Fact | Detail |
|---|---|
| 3.x line | 3.3.x is still supported and receives fixes. Both implementation plans currently pin `apache/tika:3.2.3.0-full` (a 2025 build), so staying on 3.x should mean bumping to the current 3.3.x patch rather than keeping 3.2.3.0. |
| 4.x line | 4.0.0 released **21 Aug 2026** (first stable 4.x); 4.1.0 released **29 Sep 2026**. Requires Java 17+. |
| Breaking changes in 4.x that touch this work | Default output of bare `/tika` is now **Markdown** (hence `/tika/text`); `/detect/stream` → `/detect`; parsing runs in **forked, crash-isolated workers** (which introduces `429`/`503` semantics); metadata keys renamed (opt-in compatibility filter restores 3.x names); configuration is JSON, not XML. |
| Docker tag forms | `<version>` rolls forward on rebuilds; `<version>-<N>` is immutable and is what to pin; `latest` tracks 4.x as of 4.0.0. |

**Recommendation:** decide the major version explicitly rather than inheriting it from a `latest` tag, pin an immutable tag, and keep the client on `/tika/text` so the choice is a config change rather than a code change. A pinned 2025 build also misses CVE fixes published since — Tika's security page lists parser-level issues (XXE in `PDFParser`, regex and memory DoS, compressor resource exhaustion) that argue for a current patch and for treating a Tika bump as routine maintenance, not a one-off.

- Staying on **3.3.x** is the lower-risk option for a prototype: the client code in both plans already targets 3.x behaviour, the line is still maintained, and there are no forked-worker capacity semantics to handle.
- Moving to **4.x** buys crash isolation per request (a parser OOM no longer takes the server down), at the cost of new `429`/`503` handling and the metadata-key migration.

Either way, `extractor_version` must be populated from `GET /version`, so that "which extractor produced this text" is answerable per row. Without it, a version upgrade silently mixes outputs with no way to re-extract selectively.

---

## 9. Operational shape

| Concern | Reality |
|---|---|
| **CPU** | Parsing is CPU-bound and single-file. A 50 MB PDF can occupy a core for tens of seconds. This is why extraction is a background task, never inline with publish. |
| **Memory** | The JVM heap plus per-parse buffers. Cap the container and cap file size; a container OOM should kill Tika, not the worker. |
| **Concurrency** | Two limits interact: Celery's worker concurrency and Tika's forked-worker pool. If Celery is more aggressive, we get `429`s, which are retryable but wasteful. Sizing is a measurement in the prototype, not a guess. |
| **Warm-up** | JVM start-up and parser class loading dominate the first requests. Health-check `/version` before sending work; do not treat "container up" as "ready". |
| **Retries** | Transient (`408`, `429`, `500`, `503`, network) — bounded retries with backoff. Permanent (`422`, unsupported MIME, too large) — record the reason, stop. |
| **Backfill load** | Re-extracting an existing collection is a bulk job competing with live publishes. The plans route it through the same queue with batching, and reconciliation must be able to tell "never extracted" from "extracted and failed". |
| **Untrusted input** | Zip bombs, deeply nested containers, enormous page counts. Tika 4.x has server-side request limits (`maxRequestSizeBytes`, `maxRequestReadMillis`, in-flight byte budgets) — *verify* their names and defaults on the pinned image — but our own allowlist, size gate and char caps are the guarantees we control. |
| **Observability** | Per-file duration, failure reason counters, rows stuck in `processing` (watchdog), queue depth, and `/status` from Tika where enabled. |

---

## 10. What the prototype should measure about extraction

Extraction is the cheapest part of the feature to get wrong quietly, so measure it directly on a representative CDS sample:

| Metric | Why it matters |
|---|---|
| Eligible-file coverage | Share of files whose MIME type we accept — sets the ceiling for the whole feature |
| Successful extraction rate, by MIME type | Where the long tail of failures actually is |
| Failure reasons | `unparsable` and `too_large` are expected; a spike in `503` is an operations problem |
| Characters per file (p50/p95) | Drives index size and truncation decisions |
| Extraction time per MB (p50/p95) | Sizing Tika, and deciding whether backfill is hours or weeks |
| Share needing OCR | How much of the collection is invisible without a second stage — a product decision, not a parser bug |
| Spot-check quality | A dozen known files: does a phrase from page 7 actually appear in the text? |

The last row is the one no dashboard can replace. Ten minutes of reading extracted text from real CDS papers tells you more than a coverage percentage.

---

## 11. Alternatives, briefly

| Option | When it is better than Tika |
|---|---|
| **In-process Python parsers** (`pypdf`, `python-docx`, `openpyxl`) | Only if the scope collapses to PDF + DOCX and you want zero new infrastructure. You then own per-format edge cases forever. |
| **`pdftotext` / Poppler** | Excellent, fast PDF text extraction if PDFs are the only concern; no Office, no HTML, no container formats — and still no OCR. |
| **OpenSearch `ingest-attachment`** (Option C in the evaluation) | Zero extra service, extraction next to the index. Ties extraction to the search cluster, bypasses our normalization and caps, and hides failures inside ingest pipelines. |
| **GROBID** | Purpose-built for scholarly PDFs: header/metadata, references, sections. Much better structure than Tika, much narrower scope, heavier to operate. A plausible *later* enrichment, not a v1 replacement. |
| **OCR pipeline** (`ocrmypdf` + Tesseract, or Tika `-full`) | The only way to make scans searchable. Adds minutes per file and a new failure surface; should be an explicit, measured second stage. |
| **Docling / Unstructured / VLM parsers** | Better layout and table understanding, at the cost of much heavier models and non-deterministic output. Tika 4.x can call vision-language models, which raises cost, privacy and reproducibility questions that a repository should answer deliberately. |

Tika's position is "broad, deterministic, cheap to operate, good enough for prose". That is the right default for a first full-text feature; the alternatives are upgrades to consider *after* measuring what Tika's output actually misses.

---

## 12. Bottom line

- **Tika** is a format-aware text extractor with a single HTTP interface; the **worker** that matters is our Celery task, which owns download, limits, normalization, retries and persistence.
- It converts the long tail of uploaded formats into text **without per-format code in CDS**, which is exactly the piece missing today: record metadata and file metadata are already indexed, but the documents' contents are not.
- It does **not** search, rank, authorize, persist or OCR by default — and it will silently return thin text for scans, equations and figures. Those gaps belong to the search design and to a possible OCR stage, not to Tika.
- Because extraction is shared by Option A and Option B, it can be built and measured **before** the index-placement decision is made. That ordering is the practical reason to start here.

## References

- Apache Tika — <https://tika.apache.org/>
- Tika Server endpoints, ports and return codes — <https://tika.apache.org/docs/4.2.x/using-tika/server/index.html>
- Running Tika in Docker (minimal vs `-full`, tag forms) — <https://tika.apache.org/docs/4.2.x/using-tika/docker.html>
- Migrating Tika Server to 4.x (endpoint renames, forked workers) — <https://tika.apache.org/docs/4.2.x/migration-to-4x/migrating-tika-server-4x.html>
- Apache Tika 4.0.0 release notes — <https://tika.apache.org/4.0.0>
- Tika Server README (no authentication, Docker binds `0.0.0.0`, return codes) — <https://github.com/apache/tika/blob/main/tika-server/README.md>
- Known CVEs and the security model — <https://tika.apache.org/security.html>
