# When and where should full-text indexing happen?

**Question:** should document content be indexed at upload time, at approval time, or somewhere else — and where is metadata indexed today?
**Scope:** a decision note for the full-text options in [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md). It applies unchanged to Option A (text in the record index), Option B (separate content index) and Option H (hybrid read-model): all three need the *same* trigger, and only the destination differs.
**Companions:** [`FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md), [`FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md`](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md), [`FULLTEXT_OPTION_H_HYBRID_INDEX_PLAN.md`](FULLTEXT_OPTION_H_HYBRID_INDEX_PLAN.md).

---

## 1. Short answer

> **Index at the publish of the version of record — not at upload, and not at "approval" as a separate concept.**
>
> Then apply a **public-access gate** at that moment, and make the trigger **two-directional**: it must *delete* documents when a record stops qualifying.
>
> For CDS's committee-approval records, "approved time" is already a publish — but of a **different record** (the public approved copy created at accept). So the rule needs an exclusion for the internal review copy, or those documents are indexed twice.

Three sentences, in the order that matters:

1. **Upload is the wrong moment** because a draft's files and identity are not final, and indexing draft content puts unpublished text into a cluster that has no per-document authorization.
2. **Publish is the right moment** because it is the first point where the version identity, the bytes, and the access settings are all final — and `RDM_LOCK_EDIT_PUBLISHED_FILES` in this repo makes the bytes stable afterwards.
3. **"Approved" is not a general moment.** Most records are never approved by a committee, and CDS's approval is modelled as publishing a second, public record. The general hook must be publish + eligibility, not a stage name.

---

## 2. Where metadata is indexed today

### 2.1 The chain

Metadata is **not** indexed by a cron job, and not by the file storage layer. It is indexed **inside the record service action**, as one of its components:

```text
POST /records  /  PUT .../draft  /  POST .../draft/actions/publish
        │
        ▼
RDMRecordsService  (invenio-rdm-records)
        │  runs RDM_RECORDS_SERVICE_COMPONENTS in order
        │      SubjectsValidationComponent
        │      CommitteeApprovalComponent
        │      *DefaultRecordsComponents   ← includes the indexer component
        │      CDSResourcePublication
        │      ClcSyncComponent
        │      MintAlternateIdentifierComponent
        │      VCSComponent
        ▼
UnitOfWork  ──►  DB commit  ──►  post-commit index operation
        │
        ▼
RecordIndexer.index(record)   ── record dumper ──►  OpenSearch bulk
        │                          (site/cds_rdm/api.py overrides the parent dumper)
        ▼
record index alias  (prefix: cds-rdm-)
```

Concretely in this repository:

| Fact | Where |
|---|---|
| The component list is configured explicitly | `invenio.cfg:807` `RDM_RECORDS_SERVICE_COMPONENTS` |
| The framework's default components — which include indexing — are pulled in wholesale | `invenio.cfg:810` `*DefaultRecordsComponents` |
| The search document is produced by the record dumper, with a CDS extension | `site/cds_rdm/api.py` (`_StripCommitteeApprovalDumperExt`, `CDSRDMParent.dumper`) |
| Index prefix | `invenio.cfg` `SEARCH_INDEX_PREFIX = "cds-rdm-"` |
| Drafts have their **own** indexer/index, separate from the published-record index | `site/cds_rdm/cli.py:245-247` (`indexer.delete(...)` then `draft_indexer.delete(...)`) |
| Parent-level changes (grants, permission flags) are flushed with an indexer context so they reach the search index | `site/cds_rdm/requests/committee_approval.py:160-167` |

Two consequences worth carrying into the full-text design:

- **There are already separate indexes for published records and drafts, with different lifecycles.** `draft_indexer` and `indexer` are different objects: one handles draft documents, the other published-record documents. The repository shows those separate indexers and their separate deletion calls; the exact OpenSearch alias names are supplied by Invenio's framework configuration. **This does not mean CDS already has a separate full-text/content index. It does not.** Adding a content index (Option B) or a hybrid index (Option H) would still be a new index for a new purpose; the existing draft index is only an example that the application already has separate indexing paths.
- **Indexing is synchronous with the service action, but the write is deferred to post-commit.** That ordering is what makes "index exactly at publish" safe: the worker sees a committed record and committed file entries, never a half-written draft.

### 2.2 The service actions that touch the index

| Service action | What happens to search today |
|---|---|
| `create` (new draft) | draft indexed; not in the public record index |
| `update_draft` | draft re-indexed |
| `publish` | record document written to the record index |
| `update` of a published record (via its draft) | record document rewritten |
| `delete_record` / `delete_version` | record document removed (see `cli.py:245` for an explicit deletion path) |
| Parent commit (community added, grant created, permission flags changed) | parent flushed with `indexer_context`, reaching the record index without a publish |

That last row is the one that catches people out: **some access-relevant changes do not go through `publish` at all.** A referee grant is created on the parent (`committee_approval.py:150-161`), and a community change is a parent operation. If the full-text trigger only ever listens to `publish`, those changes will not remove or refresh content documents. §5.4 covers what to do about it.

---

## 3. Candidate moments, one by one

| Moment | Content final? | Version identity final? | Access final? | Verdict |
|---|---|---|---|---|
| File uploaded to draft | **No** — can be replaced, removed, still being scanned | No — draft id is not a record id | No — draft is private | **Never index.** Cache extraction by checksum at most |
| Draft metadata saved | No | No | No | Never index |
| Submitted for community / committee review | Usually, not guaranteed | No | No | Never index |
| **Published (v1, v2, …)** | **Yes** — files locked after publish | **Yes** — record id + version index | **Yes** — access pair is set | **Index, if the public gate passes** |
| Committee approval accepted (public copy published by system) | Yes | Yes (new recid) | Yes (forced public) | **Index — it arrives as a publish** |
| Access changed to restricted | Unchanged | Unchanged | **Changed** | **Delete documents** |
| New version published | New bytes | New identity | New access | Index new; keep or drop old per versioning policy |
| Record/version deleted | — | — | — | Delete documents |
| Backfill / migration / harvester import | Yes | Yes | Yes | Index through the same gate, batch-wise |

### 3.1 Why upload is wrong

1. **The bytes are not final.** A draft file can be replaced or removed before publish. Extracting at upload means either re-extracting on every change or serving text that no longer matches the file.
2. **There is no identity to authorize against.** Authorization in this system is per record version (`read` on the record, `read_files` on the record's files). A draft has no version index and no published record to grant or deny.
3. **It indexes text that may never exist publicly.** Abandoned drafts are common. Putting their extracted text into a search cluster that is not access-controlled per document creates a permanent copy of content the repository never agreed to publish.
4. **It inverts the trust boundary.** Draft files are visible only to their owner. The content index (Option B/H) is outside the app's per-request authorization by construction. Indexing at upload means the *least* trusted content lands in the *least* protected store.
5. **Extraction failures would surface at the wrong time.** A malformed 300 MB PDF failing during upload either blocks the upload (bad UX) or is silently dropped (bad search). At publish, a failure is a normal background retry.

**What *is* right at upload:** a **checksum-keyed extraction cache**. Extract opportunistically, store the text by `md5:...` (Option B already keys documents on the checksum), and let the publish-time step reuse it if present. That gives you warm text for the common case without ever indexing a draft. It is an optimisation, not a lifecycle.

### 3.2 Why "approval" is not the general answer

Two independent reasons.

**(a) Approval does not exist for most records.** Committee approval is scoped to communities enrolled via `committee_approval_enrollments` (`site/cds_rdm/requests/committee_approval.py:70-90`). Ordinary records, harvested records, and theses outside that workflow never pass through it. A trigger on "approved" would leave them without full text forever.

**(b) Where approval does exist, CDS implements it as a *second record*.** From this repository:

```text
upload ──► publish internal record  ──► submit CommitteeApprovalRequest ──► referees get
                 (metadata indexed)        (grant created on parent)         a version-scoped
                                                                             read grant
                                                                                  │
                                                          accept ─────────────────┘
                                                             │
                                    system creates a NEW draft from the internal record:
                                      access: {record: public, files: public}      ← views.py:207
                                      files.copy(src.files)                       ← views.py:219
                                      permission_flags.committee_approval.source_internal_version
                                                                                  ← views.py:223-227
                                                             │
                                    publish as system_identity                    ← views.py:235
                                                             │
                                    public record exists, metadata indexed
```

So the "approved" moment is a `publish` of a **different record** (`site/cds_rdm/requests/views.py:207-235`). This has three practical consequences for full-text indexing:

- The trigger does not need an "approval" branch at all — approval arrives as a publish and is handled for free.
- **The internal record is a duplication hazard.** If the internal version is public with public files, a naive publish trigger indexes its content, and then the public copy is published at accept and indexed again. Two records, same bytes, two hits, one of which may later be withdrawn.
- **The public copy has a different recid**, so any snippet, "open file", or citation link built from the content index must use the public record's id — not the internal one. This is the same attribution problem as Option B's per-file documents, with an extra trap.

**Recommended eligibility predicate** at the trigger (to be confirmed with the workflow owners):

```python
def should_have_fulltext(record) -> bool:
    if record.access.record != "public" or record.access.files != "public":
        return False                       # restricted, embargoed, or metadata-only
    if not record.files.enabled or not record.files.entries:
        return False                       # nothing to extract
    if record.parent.get("permission_flags", {}).get("committee_approval", {}).get(
        "source_internal_version"
    ):
        return True                        # public approved copy — index it
    if is_internal_review_copy(record):     # topic of an open approval request
        return False                       # working copy — do not index
    return True
```

`is_internal_review_copy` is the piece that needs a decision: the cleanest definition is "this record is the topic of a committee approval request that is not yet accepted/declined", which is a cheap indexed lookup at trigger time. Without it, approval-workflow records are indexed twice. This is the one point in this note where the answer is "decide explicitly" rather than "the code already tells you".

---

## 4. The recommended moment

### 4.1 Definition

> Index at **`publish`** (and at the published-record `update` path), **for versions that pass the public gate**, **in a post-commit background task**, **and delete documents on every transition out of the gate**.

"At publish" is doing three jobs at once: the bytes are locked, the version identity exists, and the access settings are final. Nothing earlier has all three. Nothing later is needed.

### 4.2 Why publish is safe in this codebase specifically

`invenio.cfg` sets:

```python
RDM_LOCK_EDIT_PUBLISHED_FILES = lock_edit_record_published_files
"""Lock editing already published files (enforce record versioning)."""
```

and `site/cds_rdm/permissions.py:49` implements it so that even administrators do not silently unlock files on edit — they must go through an explicit, logged file-modification process. The practical effect for full text: **a published version's bytes do not change underneath the index.** The text you extracted at publish remains valid for that version for its whole life, and a content change arrives as a new version with a new id. That removes the entire class of "the index describes a file that no longer exists" bugs — but only because the trigger is publish rather than upload.

### 4.3 Where in the code

The hook is a `ServiceComponent` on `publish`, exactly as Option B already specifies:

```python
# site/cds_rdm/fulltext/components.py
class FulltextIndexingComponent(ServiceComponent):
    """Schedule full-text extraction when a published version qualifies."""

    def publish(self, identity, draft=None, record=None, **kwargs):
        if not should_have_fulltext(record):
            return
        self.uow.register(
            TaskOp(extract_and_index_record_fulltext, record_id=str(record.id))
        )

    def delete_record(self, identity, record=None, **kwargs):
        self.uow.register(
            TaskOp(delete_record_fulltext_documents, record_id=str(record.id))
        )
```

registered in `invenio.cfg` **after** the defaults and after `CDSResourcePublication`, alongside the existing CDS components:

```python
RDM_RECORDS_SERVICE_COMPONENTS = [
    SubjectsValidationComponent,
    CommitteeApprovalComponent,
    *DefaultRecordsComponents,
    CDSResourcePublication,
    ClcSyncComponent,
    MintAlternateIdentifierComponent,
    FulltextIndexingComponent,        # new
    VCSComponent,
]
```

**Why a component and not the indexer.** Overriding `RecordIndexer` would fire on *every* index operation, including parent reindexes, reconciliation runs, and reindexing triggered by unrelated fields. Each of those would re-extract a 50 MB PDF. A component fires once, at the semantically meaningful action, with the identity and the record in hand. The `TaskOp` pattern is already used in this codebase for exactly this kind of side effect — `MintAlternateIdentifierComponent.publish` at `site/cds_rdm/components.py:353-365`.

**Why `TaskOp` and not inline extraction.** `TaskOp.on_post_commit` runs the job after the transaction commits, so the worker sees committed files, and the publish request is not blocked by a Tika run. Extraction of large PDFs or ZIP checks must never happen in the request thread — a slow file would turn a 200 ms publish into a timeout, and a retry would extract again.

### 4.4 The trigger must be two-directional

This is the most common mistake in this kind of integration, and it is a security bug rather than a quality bug.

| Transition | Action |
|---|---|
| not indexed → eligible | extract + index |
| indexed → still eligible, metadata or files changed | re-extract if checksum changed; otherwise re-index |
| **indexed → no longer eligible** (restricted, embargo activated, files removed, record deleted) | **delete documents** |
| indexed → new version published | index the new version; keep or drop the old per the versioning policy |
| extraction failed | no documents; retry with backoff; never fall back to "index the draft" |

Because the gate is evaluated *at publish*, and access changes on a published record also pass through the draft + publish path, the same component handles restriction: the record is republished with `access: restricted`, `should_have_fulltext` returns `False`, and the delete branch removes the documents. That is the design working as intended — a **positive** signal (the record is now restricted) rather than a stale document quietly surviving in the index.

### 4.5 What publish-time triggering does *not* cover

1. **Parent-level changes.** Grants and community membership are parent operations (`committee_approval.py:160-167`) and do not republish the record. If a referee grant is the *only* thing that made a record visible, revoking it removes visibility without touching the record's own access pair. Full text does not solve this — the public gate means the document was never indexed — but be precise in the write-up: the gate is evaluated on the record's own access, and parent-derived visibility is handled by the join/reauthorization step (Options B and H), as analysed in [`OPTION_B_PERMISSIONS_EXPLAINED.md`](OPTION_B_PERMISSIONS_EXPLAINED.md).
2. **Records published before the feature existed.** Backfill required: iterate records via the record service, evaluate the same predicate, enqueue the same task. Idempotent by design (see §5.2).
3. **Extractor upgrades.** A new Tika version means new text. Either re-extract on version bump (a filtered backfill) or accept mixed quality. Record `extractor_version` on the document so this is measurable rather than invisible.
4. **Bulk imports and the harvester.** These go through the service `publish` path, so they are covered — but at volume. Extraction must be queue-limited, and a bulk import of 5,000 records must not starve interactive publishes. This is a capacity decision, not a correctness one.

---

## 5. Consequences and how to handle them

### 5.1 Freshness: publish is instant, full text is not

Metadata is searchable the moment publish returns. Extracted text arrives seconds to minutes later, depending on file size and queue depth. Three options, in order of preference:

1. **Accept it and be honest in the UI.** Content search simply does not find the record for a short window. Cheapest, and correct.
2. **Show indexing state.** `files.entries` (or a status field) marked "full text indexing" until the document exists. Helpful for submitters who immediately search for their own record.
3. **Prioritise freshly published records in the extraction queue.** Better perceived latency, more queue complexity.

Do not "solve" this by extracting at upload. The window is small, and the fix trades a latency problem for a confidentiality problem.

### 5.2 Idempotency

The task must be safe to run twice, because retries, backfills, and reindexing will all run it more than once:

- key documents on `record_id` + `file_key` (and store `checksum`);
- if the stored checksum matches and `extractor_version` matches, skip extraction and rewrite the document;
- deletion is `delete_by_query` on `record_id`, which is naturally idempotent;
- a record that no longer qualifies must be deleted even if the task was queued while it did.

### 5.3 What "index the document" does not mean

Do not confuse the trigger with the **scope** of the document. Options A, B and H disagree about the document; they do not disagree about the trigger. Keep the two questions separate in any design review, or the discussion will drift into index layout when the topic is lifecycle.

| | Option A | Option B | Option H |
|---|---|---|---|
| Trigger | publish + gate | publish + gate | publish + gate |
| Document | record document + text | per-file document | per-file document + metadata projection |
| Deletion on restriction | reindex record without text | delete file documents | delete file documents |

### 5.4 Access changes that bypass publish

A short list, so the risk is visible rather than assumed:

| Change | Path today | Reaches a publish-only trigger? |
|---|---|---|
| Record access public → restricted | draft + publish | **Yes** |
| Files access public → restricted | draft + publish | **Yes** |
| Embargo activation | time-based, no request | **No** — needs a scheduled reconciliation or a query-time embargo filter |
| Committee referee grant revoked | parent commit | **No** — but documents were never indexed under the public gate |
| Community removal | parent commit | No (visibility only; the record's own access is unchanged) |
| Admin hard delete / migration scripts | CLI (`cli.py`), direct DB | **No** — CLI paths must delete documents explicitly |

The embargo row is the one that can produce a real leak if it is ignored: an embargoed record with public-looking access settings becomes restricted by the passage of time, with no service action. Either the content index stores the embargo end date and phase 1 filters on it, or a scheduled job re-evaluates. This is independent of Option A/B/H and should be an explicit line in every plan.

---

## 6. Decision summary

| Question | Answer |
|---|---|
| Index at upload? | **No.** Drafts have no final bytes, no version identity, and no access model. Cache extraction by checksum at most |
| Index at approval? | **Not as a general rule.** Approval exists only in enrolled communities, and CDS implements it as publishing a *second, public* record, which a publish trigger already catches |
| Index at publish? | **Yes**, for versions that pass the public gate, in a post-commit background task |
| Where in the code? | `FulltextIndexingComponent(ServiceComponent)` on `publish` (and `delete_record`), registered in `RDM_RECORDS_SERVICE_COMPONENTS` after `*DefaultRecordsComponents`, using `TaskOp` — same pattern as `MintAlternateIdentifierComponent` (`site/cds_rdm/components.py:353`) |
| What else must exist? | A delete branch for every exit from the gate; an exclusion for internal review copies; a backfill CLI; embargo handling; extractor-version tracking |
| What is the security invariant? | Every indexed document corresponds to a version that was **public on both axes at index time**, and is deleted when that stops being true |

---

## 7. Open questions to settle before implementation

1. **Internal review copies.** Confirm the predicate that identifies an internal committee-review version (topic of an open approval request), so the public approved copy is not indexed twice.
2. **Embargo.** Is the gate "public now", or "public now or embargo will end"? If the latter, phase 1 must filter on the embargo date, and the index must store it.
3. **Versioning policy.** When v2 is published, do v1's content documents stay (searchable, with an "older version" label) or go? This mirrors the existing record-search behaviour and must match it, or the two result sets will disagree.
4. **Bulk volume.** What is the publish rate on the harvester/import path, and what extraction throughput is available? This sets queue limits and the freshness target.
5. **Trusted-file policy.** Is there any file validation (malware scanning, type allowlist) before a published file is sent to Tika? If not, extraction runs on whatever was uploaded — a decision to make explicitly.
6. **Failed extraction.** Should a record with a failed extraction still surface in content search (metadata-only, no snippet), or be absent? Absent is simpler and more honest.
7. **Backfill ownership.** One-off CLI run for the existing corpus, or a continuous reconciliation? For a first prototype, a CLI with `--limit` and `--community` filters is enough.

---

## 8. One-page mental model

```text
UPLOAD                REVIEW                 PUBLISH                LATER
──────                ──────                 ───────                ─────
file bytes      →     draft revisions   →    record vN          →   access changes
not final             still mutable          bytes locked           embargo ends
private               private                access set             version deleted
INDEX: never          INDEX: never           INDEX: yes, if         INDEX: delete
EXTRACT: cache        EXTRACT: cache         public+public          when gate fails
                                             EXTRACT: yes, async
                                             via post-commit task
```

The single sentence to remember: **finality, not workflow stage, is what makes a moment safe to index.** Publish is the first moment where all three kinds of finality — bytes, identity, access — coincide, and that is why it is the answer.
