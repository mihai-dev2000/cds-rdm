# Option H — Hybrid index: metadata **and** content in a new search index

**Status:** proposal for discussion, not approved architecture and not implemented code.
**Audience:** the manager / upstream reviewers choosing between the options in [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md).
**Companions:** [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md), [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md), [`OPTION_B_PERMISSIONS_EXPLAINED.md`](OPTION_B_PERMISSIONS_EXPLAINED.md), [`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md).

> **Naming.** The evaluation document already uses "Option C" for the OpenSearch `ingest-attachment` plugin. To avoid a collision, the option proposed here is called **Option H** ("hybrid"). It is the third *placement* option, not a new extraction technology.

---

## 1. Executive summary

**The idea.** Keep the normal RDM record index untouched, but do not create a content-only index either. Create **one new index that holds a record-level document containing both a searchable metadata projection and the extracted text**. One query then has everything it needs to rank, filter, facet, and paginate — without joining a text index back to the record index.

**The honest verdict.** The idea is sound and it is the option most likely to *feel* like the best product, but it is **not** a shortcut around Option B's hardest problem: the new index is still outside the RDM record service's authorization path. If you trust the metadata copy in the new index for authorization, you have rebuilt the record index's security model by hand and you will get it wrong — CDS's read rules include grant-based generators (`ArchiverRead`, `CommitteeRefereeVersionGrant`, `InspireHarvester`), community scoping, embargoes, and per-file access.

So the version worth proposing is not "a self-contained second record index". It is:

> **A search read-model**: the new index exists to *find and rank candidates well*, and the record service remains the *only* authority for what a caller may read and what metadata is displayed.

Call that **H2**. The naive version — in-index filtering with copied `access.*` fields treated as an ACL — call **H1**, and recommend against it explicitly, because someone will propose it in the meeting.

**Recommendation to put in front of the manager**

| | Recommendation |
|---|---|
| Baseline to prototype **now** | **Option B** (unchanged: separate content index, three-phase query). |
| Add as a **second, cheap extension** of the same prototype | **H2**: grow B's content documents into a metadata+content read-model and measure what it buys (page fullness, relevance, filter support) and what it costs (duplication, refresh amplification). |
| Reject | **H1** — authorization encoded from copied access fields. |
| Do **not** do | Fund H as a *third parallel* architecture. H2 only makes sense as a superset of B's pipeline, sharing extraction, storage, and the projection step. |

**Why bother at all.** H2 fixes three concrete Option B weaknesses that a reviewer will otherwise raise: sparse pages after authorization filtering, no metadata filtering/faceting inside content mode, and content-only relevance that ignores a perfect title match. That is a real product gap, not a preference.

---

## 2. Precise definition — what H is and is not

### 2.1 What the user's idea describes

- **Option A:** add a `fulltext` field to the *existing* record document. One index, one query, but the critical metadata index grows and every rebuild carries text.
- **Option B:** a *separate, content-only* index; join hits back to records; authorize in between.
- **Option H:** a *separate* index whose documents contain **both** metadata and content, so the query does not need the record index for search purposes.

### 2.2 The three shapes inside that idea

| Shape | Document contains | Authorization source | Verdict |
|---|---|---|---|
| **H1 — self-contained record store** | metadata + content + `access.record`, `access.files`, communities, embargo, grants | the new index's own filter | **Reject.** Re-implements the policy; drift becomes a security bug |
| **H2 — search read-model** | searchable metadata subset + content + coarse filter hints | the RDM record service, on every request | **The version to propose** |
| **H3 — content + display copy, public-only, no join** | metadata + content, populated only from public record + public file | "it's all public anyway" | **Reject as architecture, useful only as a throwaway relevance probe.** It silently becomes H1 the day a non-public document is indexed |

H3 deserves a sentence in the meeting because it is tempting: for a public-only corpus, "everything in the index is public" sounds like it makes authorization unnecessary. It does not. Records move to restricted, files move to restricted, embargoes activate, and versions are withdrawn; the index is asynchronous. The moment one such document survives in the index, H3 is a leak. H2 keeps the join precisely because the index cannot be trusted to be current.

### 2.3 What H2 is **not**

- Not a second record index for the REST API. No endpoint may serve documents out of it directly.
- Not a copy of the record JSON. Only an allowlisted searchable projection.
- Not an authorization boundary. Nothing in it is evidence that a caller may read the record.
- Not a replacement for extraction, persistence, Tika, or reconciliation. It **reuses** all of Option B's shared layer and changes one thing: what the projection contains.

---

## 3. How the three options differ

```text
Option A                          Option B                        Option H2
────────                          ────────                        ─────────
record index                      record index   (untouched)      record index   (untouched)
 ├─ metadata                       │                               │
 └─ fulltext  ← text added          └─ metadata                     └─ metadata
                                     │                               │
                                   content index                   hybrid index
                                    ├─ content                      ├─ searchable metadata subset
                                    ├─ record_id                    ├─ content (per file)
                                    └─ file_key                     ├─ record_id / file_key
                                                                    └─ filter hints (non-authoritative)

1 query                          2–3 queries                     2 queries (same index can
authorization: inherited         authorization: read_many         filter + rank + highlight)
result doc: complete             result doc: minimal              authorization: read_many
display: from record doc         display: from read_many          display: from read_many
```

| Aspect | A | B | **H2** |
|---|---|---|---|
| Where text lives | existing record document | new content index | new hybrid index |
| Record index size growth | **yes** | none | none |
| Record index rebuild cost | grows with text | unchanged | unchanged |
| Number of OpenSearch requests per content search | 1 | 2–3 | 2 |
| Metadata filters/facets inside content mode | native | **not available** | native (on the projection) |
| Ranking across title/abstract + body | native | content-only | **one relevance model** |
| Page fullness after authorization | good | **sparse pages** | good (buffer + hints) |
| Authorization risk | low (inherited) | **high (join required)** | **high (join required, plus duplication drift)** |
| Index duplication | none | none | **metadata duplicated** |
| New failure mode | bloat, slow migrations | stale docs, sparse pages | stale docs + **metadata drift** |
| Analyzer/mapping changes | record rebuild | new index + alias swap | new index + alias swap |
| Upstream architectural objection | "pollutes the record index" | "second store, unsafe join" | "second record store, now with drift" |

The important reading of that last row: **H2 is the option with the most explaining to do upstream.** Its technical merits are real, but it asks maintainers to accept a projected copy of record metadata, which is a bigger governance question than "can we index text separately".

---

## 4. Architecture of H2

### 4.1 Index and documents

Reuse Option B's index layout, alias strategy, template registration, and `dynamic: strict` mapping discipline. The difference is the document body:

```json
{
  "record_id": "0f1e...-version-uuid",
  "file_key": "paper.pdf",
  "checksum": "md5:...",
  "content": "<normalized extracted text, truncated>",
  "search": {
    "title": "Measurement of the Higgs boson mass ...",
    "description": "…",
    "creators": ["Smith, J.", "Müller, A."],
    "subjects": ["Higgs physics"],
    "resource_type": "publication-article",
    "publication_date": "2024-03-11",
    "language": "en",
    "identifiers": ["CERN-EP-2024-01"]
  },
  "hints": {
    "record_public": true,
    "files_public": true,
    "communities": ["cern-scientific"],
    "is_latest": true
  },
  "char_count": 184320,
  "truncated": false,
  "extractor": "tika",
  "extractor_version": "3.2.3.0",
  "indexed_at": "2026-11-20T10:15:00Z"
}
```

Three rules make this safe rather than dangerous:

1. **`search` is a projection, not the record.** Allowlisted paths only — the fields a user would type into a search box. No `access`, no `permission_flags`, no `files.entries`, no owner identity, no internal workflow state. (The repo already has a precedent for *removing* internal state from a search document for exactly this reason: `_StripCommitteeApprovalDumperExt` in [`site/cds_rdm/api.py`](site/cds_rdm/api.py).)
2. **`hints` is explicitly non-authoritative.** It exists to make candidate selection cheaper and pages fuller. Code that reads `hints` for a *decision* rather than a *filter* is a bug. Name it `hints` (not `acl`, not `permissions`) so the intent survives code review.
3. **`record_id` stays version-scoped**, as in Option B: each version is its own document and its own authorization unit.

### 4.2 Deriving `search` instead of re-implementing mappings

The cheapest way to keep the projection honest is to **derive it from the record's own dump** rather than hand-copying field paths:

```python
# sketch — site/cds_rdm/fulltext/hybrid.py
SEARCHABLE_PATHS = (
    "metadata.title",
    "metadata.description",
    "metadata.creators.person_or_org.name",
    "metadata.subjects.subject",
    "metadata.resource_type.id",
    "metadata.publication_date",
    "metadata.languages.id",
    "metadata.identifiers.identifier",
)

def build_search_projection(record):
    dumped = record.dumper.dump(record)          # same document the record index sees
    return {path: dig(dumped, path) for path in SEARCHABLE_PATHS}
```

Why this matters: it means one source of truth for *what a field means*, and it avoids a second, hand-maintained copy of the RDM mapping. It is still coupled to the `invenio-rdm-records` dump shape — but so is Option A, and that coupling is unavoidable for any design that copies metadata.

**Caveat to verify in Phase 0:** `dump()` may include computed fields, parent expansion, or hydrated objects. The allowlist must be validated against a real dumped document, and the extraction must not persist anything outside the allowlist. This is a "read one document and diff it" task, not a research project.

### 4.3 Query path — still two phases

The single most important thing to be clear about with stakeholders:

> H2 does **not** eliminate the authorization join. It eliminates the *second round trip for snippets and page filling*.

```text
request: query + optional metadata filters
   │
   ├─ phase 1 — hybrid index
   │     one query: bool(must: content and/or metadata terms)
   │                filter: hints (public flags, community, latest)
   │                sort: _score, metadata boosts
   │                collapse: record_id
   │                _source: false     ← still no text out yet
   │     → ordered candidate record ids (+ best file_key per record)
   │
   ├─ phase 2 — record service
   │     read_many(identity, candidate ids)  → authorized ids + authoritative metadata
   │     reorder by phase-1 score; page from the authorized intersection
   │
   └─ phase 3 — snippets for the authorized page only
         terms filter on authorized ids, _source: [file_key], highlight: content
```

So H2 and B have the **same security shape**. The gains are all in phase 1 and in page assembly:

- filters apply *inside* the candidate query, so a user can ask "content about X, published after 2020, in community Y" and get a proper candidate set instead of searching text globally and filtering afterwards;
- the candidate window is more likely to contain enough *authorized* records, because you can reduce obviously irrelevant candidates before spending the window;
- one relevance model covers title, abstract, and body, with boosts — instead of content-only scoring that returns a record whose title is the exact phrase somewhere down the page.

### 4.4 The sparse-page problem, concretely

This is the strongest argument for H. Option B takes a fixed candidate window (for example 200), reauthorizes it, drops what the caller cannot read, and paginates the remainder. For an anonymous user on a mostly public corpus that is fine. For a signed-in user in a community-scoped view, or when a batch of records was recently restricted, the drop rate can be high and page 1 shows 9 of 25 results.

H2 offers three mitigations that B cannot, because the candidate query knows about metadata:

1. **Filter before the window.** Community, `is_latest`, publication date, resource type are `filter` clauses inside phase 1, not post-processing.
2. **Over-fetch with a buffer.** Request `size = page_size × factor` and stop once enough *authorized* hits exist; H2's filter reduces the chance the buffer is wasted on obviously out-of-scope documents.
3. **Report a defensible count.** The displayed total is the authorized intersection (never the index total), but because the candidate set is better scoped, "approximate" is needed less often.

None of this removes the fundamental compromise: **the candidate window is a limit, and a high authorization drop rate still produces short pages.** H2 reduces the frequency; it does not repeal arithmetic.

### 4.5 Optional hardening — closing the staleness window

B's approved position is "reauthorize before disclosure, reconcile afterwards", and that leaves a real window for *file-level* restriction (see [`OPTION_B_PERMISSIONS_EXPLAINED.md`](OPTION_B_PERMISSIONS_EXPLAINED.md), §6). H2 can be paired with a cheaper variant of the same idea:

- keep a small `visibility_epoch` per record, bumped synchronously by the record service whenever access-relevant state changes;
- store the epoch in the hybrid document;
- on query, drop candidates whose epoch is older than the cached current epoch.

This is a real design option, not a proven one, and it adds a cache-coherence problem of its own. **Mark it as Phase 3+ hardening, not as a v1 promise.** Do not let it become the reason H2 is chosen.

---

## 5. What problem it solves

| Problem | Whose problem | How H2 addresses it |
|---|---|---|
| Text bloats the critical record index; migrations and rebuilds slow down | A | Text stays out of the record index entirely |
| Content-only search cannot filter by metadata (date, type, community) | B | Filters run inside phase 1 on the `search`/`hints` projection |
| Content-only ranking ignores an exact title match | B | Single `_score` over metadata + content, with boosts |
| Sparse pages after authorization filtering | B | Better-scoped candidate set + over-fetch buffer |
| "Which file matched?" is unreliable in A | A | Per-file documents keep honest attribution |
| Analyzer experiments would require rebuilding the record index | A | New index + alias swap |
| Two separate mental models for users ("normal search" vs "content search") | A + B | Closer to one query model; one relevance layer |
| Content search cannot be combined with facets/filters in one request | B | Facets can be computed on the candidate set (authorized-count caveat below) |

The last row is where honesty is required: **facet counts computed on the hybrid index would be candidate counts, not authorized counts.** For a public-only v1 population that is often the same number; the moment the population includes restricted or grant-visible documents, in-index facets leak. So facets in content mode are either (a) computed only over authorized ids, which means a second aggregation, or (b) deferred. Present them as deferred.

---

## 6. What problems it raises

| # | Problem | Severity | Why it is real here | Mitigation |
|---|---|---|---|---|
| 1 | **Metadata drift** — copied fields go stale when a record is edited | High | Every metadata edit must refresh the hybrid document, not just publishes | Refresh trigger covers update *and* publish; reconciliation compares `updated` timestamps and re-projects mismatches |
| 2 | **Authorization duplication temptation** — `hints` looks like an ACL | **Severe** | CDS's read rules are grant-based (`ArchiverRead`, `CommitteeRefereeVersionGrant`, `InspireHarvester`) plus community scoping | Never branch on `hints` for a decision; code review rule; a test that a record restricted after indexing is still dropped |
| 3 | **Refresh amplification** — each metadata edit now writes two indexes | Medium–high | Bulk metadata imports, harvester syncs, admin edits | Async queue-fed refresh, batched; measure write rate on the harvester path before committing |
| 4 | **Mapping/version coupling** — the projection mirrors `invenio-rdm-records` field paths | Medium | Upstream mapping changes silently stop projecting a field | Derive from `dump()` with an allowlist; a test that asserts every allowlisted path resolves |
| 5 | **Facet counts vs authorized counts** | High if shipped carelessly | In-index aggregation counts documents the caller cannot read | Defer content-mode facets; if added, aggregate on authorized ids only |
| 6 | **Storage and snapshot cost higher than B** | Medium | Duplicated metadata per file document (a 10-file record duplicates its title 10×) | Collapse metadata to record-level documents + child per-file documents only if measurement demands it; otherwise cap |
| 7 | **Two things to keep consistent instead of one** | Medium | Every lifecycle event now affects two projections | One reconciliation job owning both; shared status model |
| 8 | **Upstream acceptability** — "a second record store" | High (architectural/political) | Maintainers already flagged index placement as the sensitive decision | Frame as a *non-authoritative search read-model*, with the invariant stated first and the duplication acknowledged |
| 9 | **More code than B** | Medium | Projection builder, refresh trigger, drift reconciliation, filter translation | Reuse B wholesale; the delta is roughly one module plus tests |
| 10 | **Query translation drift** — the app's Lucene aliases target record paths | Medium | `RDM_SEARCH` maps `title` → `metadata.title`; the hybrid index uses different paths, and unknown fields fail *silently* with 0 hits (verified behaviour) | Reuse the same alias table to build the hybrid query; a test comparing `title:` results in both modes |

Row 10 is easy to underestimate and worth stating plainly: in this codebase an unmapped field in `q` returns zero hits with HTTP 200 and no warning. A hybrid index with slightly different field paths will therefore look like "no results" rather than "misconfigured". That is a support burden, not just a bug.

---

## 7. Permissions — the section that decides it

### 7.1 Why copying `access.*` into the new index does not work

CDS's record read policy is not a field. It is a list of generators evaluated per request:

```python
# site/cds_rdm/permissions.py
can_read = RDMRecordPermissionPolicy.can_read + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
can_read_files = RDMRecordPermissionPolicy.can_read_files + [
    ArchiverRead(),
    CommitteeRefereeVersionGrant(),
    InspireHarvester(),
]
```

`CommitteeRefereeVersionGrant` is *version-scoped and identity-scoped*. There is no value of `access.record` you can write into a document that means "readable by this referee for this version only". Encoding it would mean copying the generator chain into the index — which is how H1 becomes a permanent security maintenance job.

The current record search does not do this either. As documented in [`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md), the service attaches `permission_filter(permission)` as a **`bool.filter`** derived from the policy, and that filter is what stands between a query and restricted records. A new index inherits none of it.

### 7.2 The invariant H2 must satisfy

> No content result, record identifier, filename, snippet, count, facet, or match-dependent detail is returned unless the **current** request identity is authorized for that record **and** the specific matched file.

Operationally, for the proposed v1:

1. index only documents whose record **and** file are public (the public-both-axes gate from Option B);
2. reauthorize every candidate through `current_rdm_records_service.read_many` before returning anything;
3. display metadata from the record service's result, **not** from `search` in the index — this is what makes drift a *search-quality* problem instead of a *correctness* problem;
4. verify current access for the specific matched file before disclosing a filename or snippet (the open item flagged in the Option B and permissions documents);
5. reconcile, and treat reconciliation as repair, not as the guarantee;
6. never return the index's `hits.total` or in-index facets.

Step 3 is the single design decision that makes H2 defensible. If results are rendered from the index copy, then metadata drift becomes a disclosure bug ("this record's title says X" when the title was changed, or an old title that was removed for legal reasons). If results are rendered from the record service, the copy is only ever a retrieval hint.

### 7.3 What H2 does *not* fix

H2 does not make per-file authorization easier. A public record with a restricted annex still has a file whose access differs from its record's, and a record-level `read_many` still cannot see that difference. The hybrid index makes the temptation worse, because `hints.files_public` exists and looks authoritative. It is a snapshot, taken at extraction time, and it is wrong the moment the file's access changes.

---

## 8. Viability assessment

### 8.1 Effort

| Option | Prototype effort | Delta vs B |
|---|---|---|
| A | ~8–12 dev days | — |
| B | ~9–13 dev days | baseline |
| **H2** | **~12–18 dev days** | +3–5 days: projection builder, refresh trigger, drift reconciliation, filter/alias translation, extra tests |
| H1 | 20+ days and open-ended risk | not estimated further; it is a policy engine |

### 8.2 Weighted comparison (judgement, to be replaced by measurements)

Scores 1–5, higher is better. Weights reflect what the evaluation says the decision actually turns on.

| Criterion | Weight | A | B | **H2** |
|---|---:|---:|---:|---:|
| Security/authorization risk (5 = lowest risk) | 30% | 5 | 2 | 2 |
| Result quality / UX (page fullness, filters, relevance) | 20% | 4 | 2 | **5** |
| Isolation of the metadata index (size, rebuild, migrations) | 20% | 1 | 5 | 5 |
| Implementation complexity (5 = simplest) | 15% | 4 | 3 | **2** |
| Upstream acceptability | 15% | 3 | 4 | **2** |
| **Weighted score** | | **3.6** | **3.1** | **3.2** |

The scores are close, and that is the point to make to the manager: **H2 is not dominated by B, and B is not dominated by H2.** They trade UX and filter capability against simplicity and a smaller governance surface. What separates them is not the score but the *risk profile*: B's risks are known and bounded by the join design; H2 adds a drift surface that has no natural owner in the current codebase.

### 8.3 So how viable is it?

- **As a replacement for B in the first prototype: no.** It costs more, it needs the same security work, and it adds a failure mode before you have measured whether B's weaknesses actually bite.
- **As B's phase 2, driven by measurement: yes, strongly.** If the B prototype shows a high authorization drop rate, sparse pages, or complaints that "content search can't be filtered", H2 is the principled answer, and it costs 3–5 incremental days because everything else is already built.
- **As the long-term upstream architecture: plausible but not ours to decide.** A projected search read-model is a legitimate, well-understood pattern. Whether InvenioRDM wants to own a second projection of record metadata is a maintainer decision about ownership and upgrade coupling. Present it as an option with its costs, not as the recommendation.

### 8.4 Gates that would justify promoting H2

Promote H2 from "phase 2 candidate" to "recommended" only if the B prototype shows:

1. authorization drop rate above roughly 20% on a realistic signed-in corpus, producing pages materially shorter than page size;
2. at least one required user journey that cannot be expressed without metadata filters inside content mode;
3. relevance complaints traceable to content-only scoring where the title match was ignored;
4. and the duplication cost measured at under roughly 15% additional index size versus B on the same corpus.

If none of those happen, B stays and H2 stays a documented option. That is a successful outcome, not a wasted design.

---

## 9. How to present it to the manager

Three slides, in this order:

1. **The problem H2 targets** — not "we need a third option" but "Option B has three known UX costs: sparse pages, no filters in content mode, content-only ranking. Here is one design that removes all three and what it costs."
2. **The trap to avoid** — H1. Show that copying `access.record` cannot express `CommitteeRefereeVersionGrant`, so any in-index authorization is a re-implementation of policy. This is the slide that earns credibility, because it rejects the attractive-but-wrong version of the idea.
3. **The recommendation** — B now; H2 as a measured phase 2; not a third parallel track. State the four gates from §8.4 as the trigger.

Questions to put to upstream, in this order:

- Would InvenioRDM accept a **non-authoritative search read-model** that duplicates a subset of record metadata into a separate index, or does that cross a line the project is not willing to maintain?
- If yes, who owns the refresh trigger — the record indexer, a service component, or a periodic reconciliation?
- Is a metadata copy acceptable at all for a licence/retention-sensitive deployment, given it duplicates titles and abstracts outside the record store?

Those are the questions that decide H2's fate. Everything else is engineering.

---

## 10. Phased plan (matures the idea cheaply)

The sequencing is deliberately "B first, H as an extension", so no work is thrown away.

### Phase 0 — decisions (0.5 day, inside B's Phase 0)
- Confirm whether `record.dumper.dump(record)` output is stable enough to derive the allowlist from, on the targeted `invenio-rdm-records` version.
- Confirm that `collapse` + `inner_hits` + metadata `filter` clauses compose on the deployed OpenSearch 3.2.0.
- Decide the allowlist with the product owner (which fields a user would search by).
- **Exit:** a one-page note with the allowlist and the dump sample.

### Phase 1 — B's pipeline, unchanged (as already planned)
Extraction, `rdm_fulltext_file`, Tika, task, publish component, content-only index, three-phase query.
**Exit:** the Option B leak tests pass. Nothing about H2 starts before this.

### Phase 2 — widen the projection (2–3 days)
- Add `search` and `hints` to the document, derived from the dump with an allowlist.
- Translate the existing `RDM_SEARCH` alias table into hybrid field paths, with a test that `title:` and `creator:` return the same records in both modes.
- Refresh on metadata update as well as publish; batched.
- **Exit:** editing a record's title changes its hybrid document within the staleness target; no allowlisted path resolves to `None` unexpectedly.

### Phase 3 — query improvements (2 days)
- Metadata filters and boosts inside phase 1; over-fetch buffer; authorized-count reporting.
- Measure sparse-page rate and relevance against B on the same query set.
- **Exit:** numbers that either clear the §8.4 gates or close the H2 discussion.

### Phase 4 — drift control (1–2 days)
- Reconciliation comparing record `updated` timestamp to the document's projection timestamp; re-project mismatches.
- Alert on projection lag and on documents whose `search` no longer matches the record.
- **Exit:** a deliberately edited-then-restricted record produces neither a stale title nor a stale hit.

### Phase 5 — optional hardening (only if justified)
- Visibility epoch for restriction staleness; content-mode facets over authorized ids; page-level anchors.
- Each of these is a separate decision with its own measurement.

Total incremental cost over B: **~5–7 days**, not a second prototype.

---

## 11. What to measure (added to the shared corpus plan)

Use the same corpus, query set, and lifecycle scenarios as A and B, then add:

| Metric | Why it decides something |
|---|---|
| Hybrid index size vs content-only index size | The duplication cost, in bytes, per 1,000 records with N files each |
| Write amplification: records written per metadata edit | Whether refresh is viable on the harvester/import path |
| Projection lag (record `updated` → document refreshed) | The drift window users could observe in search |
| Sparse-page rate, B vs H2, same queries | The main UX claim |
| Relevance: queries where title match should win | The main ranking claim |
| Facet/count disagreement between modes | Whether content-mode facets can be offered at all |
| Staleness leak tests (restrict after indexing) | Must pass exactly as in B; H2 gets no discount |
| Alias/field-path mismatches | The silent-zero-hits failure mode |

Acceptance for H2 promotion: sparse-page rate materially better than B, relevance better on the fixed query set, zero leak-test failures, and duplication under the agreed budget. If only the first two improve, H2 is a UX win with a governance cost — that is a decision for the manager, not for the prototype.

---

## 12. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Restricted record or text returned from a stale hybrid document | **Severe** | Same invariant as B: public-both-axes gate, `read_many` before disclosure, reconciliation, stale-case tests |
| `hints` treated as an ACL somewhere in the code | **Severe** | Naming, review rule, and a test asserting decisions use the record service |
| Stale title/abstract displayed from the index copy | High | Render results from the record service; index copy is a retrieval hint only |
| Metadata drift makes search miss edited records | Medium | Refresh on update, drift reconciliation, lag alert |
| Write amplification on bulk edits | Medium–high | Async batched refresh; measure on the harvester path; consider debounce per record |
| Facet counts leak restricted documents | High | No in-index facets; aggregate on authorized ids only if added |
| Silent zero hits from mismatched field paths | Medium | Shared alias table; cross-mode equivalence test |
| Mapping/upgrade coupling to `invenio-rdm-records` | Medium | Derive from `dump()`; assert allowlisted paths resolve; re-project on upgrade |
| Upstream rejects a duplicated metadata projection | High | Present as non-authoritative read-model; keep B as the shippable option |
| Larger index and snapshot footprint than B | Medium | Record-level metadata with per-file children if measurement demands; cap |
| Duplicate implementation drift from B | Medium–high | H2 extends B's indexer and document; never a parallel code path |

---

## 13. Open questions

1. Would upstream accept a non-authoritative projection of record metadata in a separate index, and if so under what ownership?
2. Is the `dump()` output stable enough to derive the allowlist, or must the allowlist be a hand-maintained mapping file?
3. Which fields are legitimately searchable for CDS (in particular: are CERN custom fields in scope, given that bare terms do not search them today)?
4. Can content-mode metadata filters be offered without implying that the counts are exact?
5. What is the acceptable projection lag after a metadata edit, and does the UI need to say anything about it?
6. Is the duplication of titles/abstracts acceptable under the repository's retention and licence rules, given it is a second copy outside the record store?
7. Does H2 need per-file metadata at all, or is record-level metadata duplicated onto every file document acceptable at CDS scale?
8. If the visibility-epoch hardening is needed for per-file restrictions, does that change which option is chosen — or is it an independent requirement that B needs too? (It is independent; do not let it be used as an argument for H2.)

---

## 14. Bottom line

Option H is the right idea to bring to the table, but only in its disciplined form. **H1 — a self-contained second record index with copied access fields — should be rejected on the record**, because CDS's read policy is a chain of grant-based generators that no document field can represent. **H2 — a non-authoritative search read-model, authorized on every request through the record service — is viable, genuinely solves Option B's product weaknesses, and costs roughly 5–7 incremental days on top of B.**

It is not the option to prototype first: it inherits B's full security burden and adds a drift surface, so it should earn its place with measurements. The defensible position for the manager is: **prototype B, build its projection step so that H2 is a document change rather than a rewrite, and promote H2 only if authorization drop rates, filter requirements, or relevance complaints cross the stated gates.** If they do not, recording H2 as an evaluated-and-deferred option is the correct outcome.
