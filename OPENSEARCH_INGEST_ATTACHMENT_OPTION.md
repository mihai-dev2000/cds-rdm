# OpenSearch `ingest-attachment`: what it is, and whether it fits CDS-RDM

**Status:** option assessment for the full-text work in [issue #756](https://github.com/CERNDocumentServer/cds-rdm/issues/756). This is the "Option C" sketched in [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md) — Tika running *inside* the OpenSearch cluster instead of beside it. Companion to [`TIKA_WORKER_EXPLAINED.md`](TIKA_WORKER_EXPLAINED.md) and the two option plans.

**Verdict up front:** it is a real option, it is the cheapest thing to *try*, and it is a poor fit for CDS-RDM as a production path. The blocking problems are not extraction quality — the Tika underneath is the same Tika — but **where extraction happens relative to our write path and our access rules**. Details in §5, with the empirical state of this cluster in §4.

**Verified here (20 Nov 2026):** this repo's OpenSearch (`opensearchproject/opensearch:3.2.0`, container `cds-rdm-search-1`) does **not** have the plugin installed, and an attachment pipeline cannot even be simulated on it. See §4 for the exact evidence.

---

## 1. What the plugin actually is

`ingest-attachment` is an **ingest processor**, not a search feature. It adds a processor named `attachment` that can be used inside an ingest pipeline; the pipeline runs server-side, inside the OpenSearch cluster, on the node handling the write.

The processor does four things per document:

1. Reads one field containing **Base64-encoded file bytes**.
2. Detects the media type and parses the file with a **Tika library bundled into the plugin**.
3. Writes an object (default field name `attachment`) containing some or all of: `content`, `title`, `author`, `date`, `keywords`, `content_type`, `content_length`, `language`.
4. Lets the rest of the pipeline — or the index mapping — decide what happens to those fields.

```text
client ──PUT doc {data: "<base64 of the PDF>"}──► coordinating/ingest node
                                                     │ attachment processor
                                                     │   base64 decode
                                                     │   detect type
                                                     │   Tika parse  ← CPU + heap here
                                                     ▼
                                                   doc + attachment.content
                                                     ▼
                                                  index / shards
```

The important consequence: **the file's bytes must travel to the cluster.** There is no "point this field at a URL" mode. Whoever writes the document must already hold the bytes, encode them, and ship them.

The plugin is not part of the base install in this image; enabling it is `./bin/opensearch-plugin install ingest-attachment` followed by a node restart — on **every** node, and again on every upgrade (§4, §6).

---

## 2. How it is used, mechanically

### 2.1 A pipeline

```json
PUT _ingest/pipeline/attachment
{
  "description": "Extract text from uploaded files",
  "processors": [
    { "attachment": { "field": "data", "properties": ["content", "content_type"] } },
    { "remove":   { "field": "data" } }
  ]
}
```

Then either index with `?pipeline=attachment` per request, or set `index.default_pipeline: attachment` in the index settings so every write goes through it.

### 2.2 Processor options that matter to us

| Option | Default | Why it matters |
|---|---|---|
| `field` | — (required) | Must contain Base64. Not a path, not a URL, not a filename. |
| `target_field` | `Attachment` | Where the extracted object lands. |
| `properties` | all | Narrow this; `content` is the only one we would index, but `content_type`/`content_length` are useful for diagnostics. |
| `indexed_chars` | `100_000` | **Hard truncation**, silently. That is *half* the 200k-per-file cap the A/B plans assume, and it is applied per document. |
| `indexed_chars_field` | `null` | Per-document override of the above — requires the writer to send an extra field. |
| `ignore_missing` | `false` | With `true`, a missing `data` field silently yields no extraction — a silent partial index. |

### 2.3 What it does *not* do

- **No OCR.** The bundled Tika has no Tesseract inside the cluster, and no image tooling. Scanned PDFs produce little or no text, with no error.
- **No persistence.** The extracted text exists only in the document. There is no side table to re-project from, no "which files failed" ledger, no checksum cache.
- **No retries, no queue, no per-file status.** It is a synchronous step in the write. A failure fails that document's write (or, with `ignore_failure`, disappears).
- **No access awareness.** The processor does not know whether a file is public, restricted, or still a draft.

---

## 3. What adopting it would change in *this* repository

Invenio RDM's record index is **metadata-driven**: `RecordIndexer.index(record)` dumps the record model and sends that document. Files are not part of it — they live in the file storage backend and are addressed by key. Nothing in the current pipeline has ever put a file's bytes into a search document.

So Option C requires deciding *who encodes the bytes*, and every answer is awkward:

| Approach | What it means | Consequence |
|---|---|---|
| **A. Put Base64 files into the record document** (new dumper/component) | The record's indexing payload grows by 4/3 of every attached file | Every metadata edit re-downloads and re-extracts *all* files; the record document becomes tens of MB; `dynamic: strict` mappings need new fields; drafts would need explicit exclusion |
| **B. Write a shadow document directly to OpenSearch** with the pipeline | A new writer, new index, new mapping, new lifecycle — bypassing `RecordIndexer` | You have rebuilt most of Option B's machinery *plus* Base64 transport, and lost the record service's write path |
| **C. Pipeline as `default_pipeline` on the record index only** | Every write, including Invenio's, must already carry the bytes | Does not solve the "where do bytes come from" problem; only changes *when* they are parsed |

Approach A is the only one that keeps record-level access filtering for free, because the text would live inside the record document that `read_many` already filters. It is also the one that makes reindexing pathological: a `cds-admin` full reindex of a large collection would re-extract every PDF in the repository, synchronously, with no cache to skip unchanged checksums.

Additional changes, whichever approach: an index-template/mapping change (`attachment.content` as `text`), a reindex to apply it, and a `remove` processor so the Base64 never lands in `_source` — otherwise every search hit returns the encoded file.

---

## 4. The empirical state of this cluster

Measured on the running dev service, not assumed:

| Check | Result |
|---|---|
| Cluster | `opensearch` **3.2.0**, single node, Lucene 10.2.2 |
| Installed plugins | 26 components (`alerting`, `security`, `knn`, `sql`, `ml`, …) — **no `ingest-attachment`** |
| Simulating an attachment pipeline | `400 parse_exception: No processor type exists with name [attachment]` |
| JVM heap | max **1 GiB**, ~**698 MB** already used by existing indices and query load |
| `http.max_content_length` | **100 MB** (default, not overridden) |
| Indexable today | 9 published records, 113 drafts in the RDM indices |

Three things follow directly:

1. **There is no "it is already there" shortcut.** Enabling it is a container-level install plus a restart, and `docker-services.yml` would need a custom image or an entrypoint step — which means the dev environment diverges from the stock image the project currently pins.
2. **The heap is not sized for this.** Extraction happens *inside* the node's 1 GiB heap, which is already two-thirds consumed. A handful of large PDFs parsed concurrently is a circuit-breaker and OOM risk on the same process that serves search. The A/B plans' separate Tika container exists precisely to keep that risk out of the cluster.
3. **Large files cannot even be sent.** A 50 MB PDF (the cap the A/B plans assume) becomes ~67 MB of Base64 plus JSON overhead — under the 100 MB ceiling, but with almost no margin, and every byte traverses the app's HTTP client into the cluster.

---

## 5. Why it fits CDS-RDM poorly

Ordered by how hard each is to work around, not by how often it is mentioned.

### 5.1 The write path has no files in it (architectural)

Invenio's indexing is triggered by record state, not by file content. Making the bytes available at index time means changing the dumper or writing a parallel index — either a large change to a core path or a re-implementation of Option B. This is the decisive problem: the plugin assumes a "document with an attachment field" model that our record model does not have.

### 5.2 Re-extraction on every write (cost)

There is no checksum cache and no extracted-text store. In approach A, editing a title re-parses every attached PDF; a full reindex re-parses the repository. The A/B design extracts **once per `(file, checksum)`** and reuses the text for both index layouts. On a repository with multi-MB PDFs, this is the difference between a background job that finishes and one that never catches up.

### 5.3 Access rules are applied after the fact, if at all (correctness)

The processor will happily extract a restricted file on a public record, or a file in a draft. In approach A the text lands in the record document, so *record*-level filtering still applies — but **file-level** restrictions are lost, because the record document is public while one of its files is not. The A/B plans gate extraction on `record public AND file public`; Option C has no place to express that condition unless the application decides before encoding the bytes.

### 5.4 No operational surface (supportability)

There is no per-file status, no failure reason, no retry, no way to answer "why is this paper not findable?". Bulk items fail individually and the failure is visible only as an ingest error on that document. In the A/B design the same question is one row in `rdm_fulltext_file`. For a repository that will get "search doesn't find my paper" tickets, this is not a detail.

### 5.5 Cluster coupling (upgrades)

Extraction behaviour becomes a property of the search cluster. Upgrading OpenSearch changes Tika; changing Tika means upgrading or rebuilding a plugin; a parser crash is a node problem. The separate-container design makes `extractor_version` a value we control and record — which is what makes selective re-extraction possible.

### 5.6 Truncation and limits we do not choose

`indexed_chars` defaults to 100,000 — half our per-file target, applied silently, per document. Raising it raises heap pressure on the node. Per-document overrides require the writer to send extra fields. These are knobs, but they are the *cluster's* knobs, tuned for cluster health rather than for extraction completeness.

### 5.7 No OCR path (scope)

Scans are invisible, and there is no way to add Tesseract inside the cluster without replacing the plugin's Tika. A separate service can gain an OCR stage later without touching search.

### 5.8 Text is not reusable (strategy)

Whatever Option C extracts exists only as indexed terms. If the decision later moves to a separate index, or to a different engine, or needs the text for a snippet service, everything is re-extracted. The evaluation's own framing is that extraction and indexing are separate decisions; Option C fuses them.

---

## 6. Where it *would* be the right answer

Being honest about the other side:

- **A corpus of small, text-like documents** (RTF, DOCX, TXT, HTML under a few hundred KB) where re-extraction is cheap and heap pressure is negligible.
- **A system whose documents already carry their attachments inline**, so "bytes at index time" is free rather than an architectural change.
- **A throwaway demo or benchmark**: one pipeline, one `_simulate` call, no new service — genuinely the fastest way to see Tika output from a cluster.
- **As a comparison baseline** for the prototype: if someone asks "why not just use the plugin?", the answer is stronger with a measured number than with an argument.

None of these describe CDS-RDM's published-files corpus.

---

## 7. If we still want the baseline: a one-day spike

Worth doing only if the Option C question is genuinely open. It must run on a **disposable** cluster, never the shared dev one.

```bash
# 1. Install into a throwaway node (restart required)
docker run --rm -d --name tika-probe -p 127.0.0.1:9201:9200 \
  -e discovery.type=single-node -e DISABLE_SECURITY_PLUGIN=true \
  -e 'OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m' \
  opensearchproject/opensearch:3.2.0
docker exec tika-probe ./bin/opensearch-plugin install -b ingest-attachment
docker restart tika-probe

# 2. Prove it is there
curl -s localhost:9201/_cat/plugins | grep attachment

# 3. Pipeline + probe index
curl -X PUT localhost:9201/_ingest/pipeline/attachment -H 'Content-Type: application/json' -d '{
  "processors": [
    {"attachment": {"field": "data", "properties": ["content", "content_type"]}},
    {"remove": {"field": "data"}}
  ]}'

# 4. Index one real CDS PDF and look at what came out
base64 -w0 paper.pdf > /tmp/paper.b64
jq -n --rawfile d /tmp/paper.b64 '{data: $d}' > /tmp/doc.json
curl -X PUT "localhost:9201/probe/_doc/paper?pipeline=attachment" \
  -H 'Content-Type: application/json' -d @/tmp/doc.json

curl -s "localhost:9201/probe/_search" -H 'Content-Type: application/json' -d '{
  "query": {"match_phrase": {"attachment.content": "pulsed laser source"}},
  "_source": false, "highlight": {"fields": {"attachment.content": {}}}
}'
```

**What to record:** request time per MB, heap delta during a batch of 20 PDFs, extracted characters versus the standalone Tika container on the same files, and the share where `indexed_chars` truncated. The last one is usually the surprise: default truncation is invisible unless you compare lengths.

**What the spike will not answer:** anything about permissions, reindex cost, or failure handling. Those are the reasons to reject it, and they are not measurable in a day.

---

## 8. Option C versus the separate Tika service

| Dimension | `ingest-attachment` (Option C) | Tika container + Celery worker (Options A/B) |
|---|---|---|
| New service to operate | None — but a plugin install, restart and upgrade chore on every node | One small container |
| Where extraction runs | Inside the cluster's heap (1 GiB here) | Isolated process, own memory limit |
| Files reach the extractor as | Base64 inside a JSON document | Streamed PUT body, size-capped |
| Re-extraction on metadata edit | Every write, unless we build a cache | Only on checksum change |
| Text persisted outside the index | No | Yes (`rdm_fulltext_file`) |
| Per-file failure reason / retry | No | Yes |
| File-level access gate before extraction | No natural place | Explicit, before the bytes leave storage |
| Truncation limit | `indexed_chars`, cluster-tuned | Ours, per file and per record |
| OCR later | Not without replacing the plugin's Tika | Add a stage, or use the `-full` image |
| Extractor version pinning | Coupled to the OpenSearch version | Image tag, recorded per row |
| Effort to reach a prototype | ~1 day, if the write-path question is ignored | ~4–6 days shared with A and B |
| Effort to make it *correct* here | Comparable to Option B, plus Base64 transport | Already the plan |

The last two rows are the whole argument. Option C looks cheap because it stops at the first milestone; the work that makes it correct — bytes, access, retries, re-extraction — is either the same work the A/B plans already do, or work that cannot be done inside the plugin at all.

---

## 9. Verdict

- **As a production path for CDS-RDM: not recommended.** The plugin assumes documents that carry their own attachments; our records do not. Adding the bytes to the record document turns every metadata edit into a full re-extraction, and leaves file-level restrictions unexpressible.
- **As a five-minute sanity check on Tika output: fine**, on a disposable cluster, with no illusion that it answers the permission or reindex questions.
- **As a measured baseline in the prototype: acceptable if cheap.** Running the same 20 files through the standalone Tika container and through the plugin, and reporting the delta, makes the recommendation defensible — and costs a day, not a sprint.

What would change this verdict: a decision to index only **small text-like attachments** (excluding PDFs), which removes the heap and re-extraction objections and leaves the access question as the only blocker — and that question is still enough to prefer extraction outside the cluster.

## References

- Ingest-attachment plugin — processor options, Base64 input, `indexed_chars` default, installation — <https://docs.opensearch.org/latest/install-and-configure/additional-plugins/ingest-attachment-plugin/>
- Ingest pipelines (processors, `default_pipeline`, simulate API) — <https://docs.opensearch.org/latest/api-reference/ingest-apis/index/>
- Apache Tika (what the bundled parser can and cannot do) — <https://tika.apache.org/>, and [`TIKA_WORKER_EXPLAINED.md`](TIKA_WORKER_EXPLAINED.md)
- Option C in the evaluation, including the 100,000-character default — [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md)
