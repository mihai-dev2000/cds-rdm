# Option A vs Option B: where should extracted file content be indexed?

## The two approaches

- **Option A — existing metadata index:** add extracted file text to each record's normal OpenSearch document, alongside its title, description, creators, and other metadata. A content match returns the record directly through the usual record-search path.
- **Option B — separate content index:** keep the record metadata index unchanged and index extracted text separately, typically as one document per file. A content query finds candidate record IDs; the application then resolves those IDs to records and returns only results authorized for the current user. This means a second logical index in the existing OpenSearch deployment—not necessarily a second OpenSearch cluster.

## T-table: pros and cons
| **Comparison** | **Option A — content in existing metadata index** | **Option B — content in a separate index** |
|---|---|---|
| **Search path** | When content search is off, use the existing metadata-only search. When on, one record search queries metadata and content together. | When off, use the existing metadata-only search. When on, query metadata and content separately, then combine their record matches in the application (typically a deduplicated union if a match in either should qualify). This is application-side result assembly, not a direct OpenSearch cross-index join. |
| **Permissions** | Record permissions fit the usual search path; restricted-file text must still be excluded or protected. | Must check current record and matched-file permissions before revealing any match details. |
| **Ranking and pagination** | Straightforward combined ranking and native record pagination. | More involved: group file hits, preserve relevance order, and manage pagination and totals after authorization. |
| **Index size** | Extracted text can substantially increase the metadata index, storage, and search workload. | Keeps large extracted bodies out of the metadata index, but requires additional content-index storage. |
| **Reindexing and updates** | Metadata rebuilds may take longer and require content to be reprojected. | Content mappings and rebuilds can be managed independently from metadata. |
| **File-level results** | Harder to identify which file matched or provide precise file-specific snippets. | File-level documents make matching-file attribution and snippets more natural. |
| **Operations** | Fewer indexes and less separate lifecycle and monitoring machinery. | Adds index lifecycle, monitoring, snapshots, rebuild, and cleanup responsibilities. |
| **Stale or restricted content risk** | Restricted-file text in a searchable record document could leak through matches, totals, or snippets. | Stale content hits could disclose details unless access is checked at query time; cleanup alone is insufficient. |
| **Best fit** | Moderate content volume where simplicity and a single search path are priorities. | Growing or large content collections where index isolation justifies added application complexity. |

## What does the Option B permission check mean?

The table says Option B must **“check current record and matched-file permissions before revealing any match details.”** In plain language: a search hit in the separate content index is only a *possible* result. Before telling the user anything about it, the application must check that this user is allowed to see both the record and the particular file whose text matched.

These are two separate checks:

1. **Check the record now.** Can this user currently discover/read the record? Use the current permission-aware record service, not just a visibility value copied into an index earlier.
2. **Check the matched file now.** Is the exact file whose text matched currently accessible to this user? A user may be allowed to see a record's title and description but not one of its files. Checking the record alone does not authorize every attached file.

Only if both checks allow access may the application return the match. If either check denies access—or the application cannot reliably determine access—it must omit the match. It must not reveal the record ID or title as a search hit, the file name, matching phrase, snippet/highlight, result count, facet, or other information that lets the user infer the hidden match. The content index may be stale, so the fact that it contains a hit is **not** proof that the hit is still allowed to be shown.

### Example: a public record with a restricted annex

Suppose a record called **“River Monitoring Report”** is publicly visible. It has two files:

- `summary.pdf` — public;
- `internal-annex.pdf` — restricted to the project team.

The phrase **“Project Nightingale”** appears only in `internal-annex.pdf`. An anonymous visitor searches for that phrase.

| Step | What happens |
|---|---|
| 1. Search the content index | The internal service finds a candidate hit for `internal-annex.pdf`. At this point it is only an internal candidate, not a result safe to show. |
| 2. Check the record | The record is public, so the record-level check passes. This alone is not enough. |
| 3. Check the matched file | The annex is restricted and the visitor is anonymous, so the file-level check fails. |
| 4. Build the response | Drop this candidate completely. Do not show “River Monitoring Report” as a hit, the annex filename, a snippet, or a count that includes it. |

The record being public does **not** make the annex's text public. Otherwise, search would expose information the download permission is meant to protect. For a project-team member who is allowed to access the annex, a design that supports searching restricted files could return the match only after both current checks pass. The proposed public-only Option B prototype is stricter: it indexes text only from files that are public, so it would not create this restricted-file candidate in the first place. Even with that restriction, query-time checks are still needed because record or file access can change after indexing.

**Rule of thumb:** authorize the exact thing that matched, for the current user, immediately before disclosing anything about the match. A record-level “yes” is not automatically a file-level “yes.”

## Reasoning through the tradeoff

The core question is whether the cost of storing large text with the record is greater than the cost and risk of maintaining a separate result path.

**Option A makes the product path simpler.** There is one ranked record search, native pagination, and the established record permission filter. That simplicity matters: search ranking and pagination are user-facing behavior, and permission logic already has application-specific rules. The drawback is that this simplicity is bought by putting potentially large, frequently changing text into the index used for ordinary metadata search and rebuilds. It is a good baseline when the extracted corpus is modest and measured index growth and rebuild time are acceptable.

**Option B makes the data boundary cleaner, but the application pays for it.** Separating text protects metadata-index size and allows content mappings to evolve independently. But separate OpenSearch indexes cannot simply be joined like database tables to return one authorized, relevance-ranked, paginated record list. The application must do the join and authorization work. The permission challenge is more than checking whether a record is readable: a public record can have an individually restricted file, and a stale match from that file must not leak through a filename, count, or snippet. A design relying only on periodic cleanup or record-level authorization is not sufficient if file-level access can change independently.

Neither option removes the need for asynchronous extraction, limits, retries, cleanup, or a policy for stored extracted text. Nor does either make scanned documents searchable without OCR. Those are shared concerns rather than reasons to choose A or B.

## Conclusion and recommendation

**Provisional recommendation: compare both with the same extraction pipeline and representative corpus before committing to either.** The repository’s evaluation leans toward Option B as the architecture to prototype because isolating large bodies from the metadata index is attractive for a general, growing full-text capability. That is a sensible hypothesis—not yet a proven production choice.

Use **Option B** if measurements show meaningful metadata-index growth or slower record-index rebuilds, and the team can demonstrate a robust query-time authorization flow for both records and matched files. In particular, verify a supported way to check current file-level access before any match-dependent information is returned. If that cannot be guaranteed, Option B should not be shipped in a form that can expose restricted content.

Prefer **Option A** if the corpus is moderate, the measured index and rebuild overhead is acceptable, and the project values one coherent query, permission, ranking, and pagination path over index isolation. Even then, index only text from files that are currently eligible to be searched; same-index placement does not make restricted-file text safe.

So the practical decision is: **prototype Option B as the scale-oriented candidate, retain Option A as the simpler fallback, and decide using measured index growth, rebuild duration, query latency, relevance, page quality, and passing record/file permission tests.** Keep content search opt-in initially so neither design silently changes metadata-only search behavior.

## References in this repository

- [Full-text search evaluation](FULLTEXT_SEARCH_EVALUATION.md) — overall comparison and proposed evaluation criteria.
- [Option A implementation plan](FULLTEXT_OPTION_A_IMPLEMENTATION_PLAN.md) — same-index projection, indexing and lifecycle considerations.
- [Option B implementation plan](FULLTEXT_OPTION_B_IMPLEMENTATION_PLAN.md) — separate file index and candidate/authorization/result flow.
- [Option B permissions explained](OPTION_B_PERMISSIONS_EXPLAINED.md) — record vs file access and disclosure risks.
- [OpenSearch join capabilities](OPENSEARCH_JOIN_CAPABILITIES.md) — why Option B needs application-side result assembly.
