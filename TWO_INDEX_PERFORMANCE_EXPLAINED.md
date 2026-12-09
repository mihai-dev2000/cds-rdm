# Two-index full-text search: why it is not exponential

This note expands **item 3, “Two-index performance”**, from
[`FULLTEXT_DESIGN_QA.md`](FULLTEXT_DESIGN_QA.md). It is written to be forwarded
to a manager or used as a briefing: it explains the concern, gives a worked
example, separates real costs from theoretical ones, and ends with a benchmark
plan.

**The short version:** searching two indexes and merging the results is normally
**linear or log-linear** in the number of candidates, plus network and
authorization overhead. It is **not exponential** merely because there are two
indexes. The expensive part is usually re-checking permissions for each
candidate, especially one at a time, and filling pages when many candidates are
restricted.

The numbers in the worked example are **illustrative planning numbers, not
measurements**. The recommendation is to replace them with a benchmark before
making a capacity or architecture commitment.

---

## 1. The one-minute briefing

A normal two-index search does five things:

```text
1. query index A                 (for example, metadata)
2. query index B                 (for example, extracted file text)
3. merge and deduplicate          the two candidate lists
4. re-authorize                   the candidates against current RDM access
5. fetch and return               only the visible page
```

Each step is bounded:

- each index returns a **candidate window**, not the entire corpus;
- merging two lists is proportional to the combined list size;
- authorization is proportional to the number of candidates, and can be
  batched;
- only one page of full records is fetched.

The cost is therefore roughly:

```text
query A + query B + merge + authorize + fetch page
```

It is **not**:

```text
every metadata hit × every content hit
```

That cross-product is a different, badly designed join. A normal search does not
do it.

| Manager question | Answer |
|---|---|
| Will two indexes make search exponentially slower? | No, not in the normal design. Expect linear or log-linear candidate work plus fixed overhead. |
| What actually makes it slow? | Per-hit authorization, sparse pages after access checks, deep pagination, network tail latency, and exact counts/facets. |
| Does the current POC join two indexes? | No. It queries one content index and loads each hit’s record separately. Its main issue is an N+1 pattern, not a two-index join. |
| What should we do? | Batch authorization, cap candidate windows, avoid exact combined totals for now, and benchmark p95 at 1×/10×/100× scale. |
| What decision does this support? | Prototype the design with guardrails; do not reject it on an “exponential” claim that has no nested loop or recursive expansion behind it. |

---

## 2. What “two-index search” means here

CDS-RDM already has a metadata search index. A full-text design can add a second
logical index for extracted file text.

There are two broad layouts:

| Layout | What is searched | Performance shape |
|---|---|---|
| **Option A: one index** | Metadata and extracted text in the same record index | One index query, but larger documents, larger index, and more reindexing cost |
| **Option B: two indexes** | Metadata index plus a separate content index | Two bounded queries, a merge, and a permission pass |
| **Current POC** | Content index only, then per-hit record checks | One index query, but N+1 record loads and approximate pagination |

This note is about **Option B**, because that is where the “two indexes” concern
applies.

### Two indexes do not require two clusters

A separate logical index can live in the **same OpenSearch cluster** as the
metadata index. It can have its own mapping, alias, shards, and lifecycle without
adding a second search service.

That matters for performance:

- two indexes in one cluster can be queried with one `_msearch` round trip, or
  two cheap local queries;
- two separate clusters add another network hop and another tail-latency risk;
- the merge still happens in the application either way.

So “two indexes” is not shorthand for “two clusters and twice the infrastructure.”
That is a separate architecture and capacity decision.

---

## 3. Why merging two lists is not a cross-product

Suppose index A returns 100 candidates and index B returns 100 candidates.

A normal merge examines each list once:

```text
100 + 100 = 200 candidate visits
```

A cross-product would compare every A candidate with every B candidate:

```text
100 × 100 = 10,000 comparisons
```

A cross-product is **quadratic**, not exponential, and it is not what a search
merge does. The lists are combined by record identifier or by rank; they are not
compared all-to-all.

A useful analogy: merging two sorted lists of 100 names takes about 200 steps.
It does not require checking whether every name in the first list matches every
name in the second.

### The complexity in one table

Let:

- `C1`, `C2` = candidates fetched from each index;
- `C` = unique candidates after deduplication;
- `P` = page size;
- `A` = authorization cost per candidate;
- `B` = batch size for record reads.

| Operation | Typical cost | Plain-language meaning |
|---|---|---|
| Query one index | Roughly proportional to matching/scoring work; returned candidates bounded by `C1` | The index does not return the whole corpus. |
| Query two indexes independently | `O(C1 + C2)` candidates | Two bounded result sets. |
| Merge two ranked lists | `O(C1 + C2)` for a two-way merge; add a `log` factor if the combined list is sorted from scratch | Merge, not all-to-all comparison. |
| Authorize one by one | `O(C × A)` | One record load and permission check per candidate. |
| Authorize in batches | `O(ceil(C / B) × batch_cost)` | Fewer database round trips; the dominant practical fix. |
| Cross-product join | `O(C1 × C2)` | Quadratic; avoid. |
| Recursive query expansion | Potentially `O(b^d)` | Exponential only with branching and depth; a different algorithm. |

The important line is the last two. “Two indexes” alone gives you the first four
rows. It does not give you the last two.

### Quadratic versus exponential, concretely

This distinction is worth stating plainly to a non-specialist:

| Candidate count | Linear (~`C`) | Quadratic (~`C²`) | Exponential (~`2^C`) |
|---:|---:|---:|---:|
| 20 | 20 | 400 | about 1 million |
| 30 | 30 | 900 | about 1 billion |
| 50 | 50 | 2,500 | about 1 quadrillion |

Exponential growth is catastrophic very quickly. If a two-index search were
truly exponential in candidate count, a page of 30 candidates would already be
impossible. Normal search does not behave that way.

If someone says “exponential,” the useful follow-up is:

> What is the branching factor, and what is the recursion depth?

Without recursive expansion or an unbounded fan-out, the answer is usually
“linear with some expensive constants,” not exponential.

---

## 4. Worked example: one search for “Higgs”

This example models the proposed two-index layout. It is deliberately small and
uses round planning numbers so the arithmetic is easy to follow.

### 4.1 The user request

A user searches for **“Higgs”** and asks for page 1, with 10 results per page.

Assume:

- the metadata index has **300 matching records**;
- the content index has **800 matching file rows**, because one record can have
  several files;
- we fetch a bounded candidate window from each index;
- some candidates will fail authorization because the user cannot read those
  files.

### 4.2 Step 1: query both indexes

Fetch:

- top **20** metadata candidates;
- top **30** content candidates, over-fetching because file rows may duplicate a
  record.

Run the two queries in parallel.

| Index | Candidates fetched | Illustrative latency |
|---|---:|---:|
| Metadata | 20 | 25 ms |
| Content | 30 | 30 ms |
| Both in parallel | — | about **30 ms** (the slower one) |

If the queries are sequential, the same step is about 55 ms. Parallelism saves
wall-clock time but does not change the amount of work.

### 4.3 Step 2: merge and deduplicate

The 50 raw candidates contain duplicate record versions because several files
can point to the same record.

```text
20 metadata + 30 content = 50 raw candidates
50 raw candidates -> 32 unique record versions
```

Deduplicating before authorization is important. Authorizing the same record
three times because it has three files is wasted work.

Illustrative merge/dedupe cost: **2 ms**.

### 4.4 Step 3: authorize the candidates

Authorization is the step that checks the **current** record and file access,
not a stale snapshot in the search index.

Assume 40% of the 32 candidates are not readable by this user:

```text
32 candidates
- 40% denied
= about 19 authorized candidates
```

That is enough to fill a page of 10.

If authorization is done **one candidate at a time**:

```text
32 candidates × 8 ms per record load and check ≈ 256 ms
```

If authorization is done in **batches of 20**:

```text
2 batches × 15 ms per batch = 30 ms
```

The batch numbers are illustrative, but the shape is the point: batching removes
most of the per-candidate overhead. It does not change the fact that the work is
proportional to the number of candidates.

### 4.5 Step 4: fetch only the visible page

Once 19 candidates are authorized, take the first 10 in rank order and fetch the
full records needed for display.

Illustrative hydration cost: **10 ms**.

### 4.6 The two totals

| Stage | Per-hit authorization | Batched authorization |
|---|---:|---:|
| Query both indexes (parallel) | 30 ms | 30 ms |
| Merge/dedupe | 2 ms | 2 ms |
| Authorize 32 candidates | 256 ms | 30 ms |
| Fetch 10 visible records | 10 ms | 10 ms |
| **Illustrative total** | **about 298 ms** | **about 72 ms** |

Both versions do the same search and return the same page. The difference is a
**constant-factor** improvement from batching, not a change from exponential to
linear.

### 4.7 What happens at 10× the candidates?

Suppose the candidate window grows to 320 record versions, for example because
the query is broad or many results are restricted.

| Work | Per-hit authorization | Batched authorization |
|---|---:|---:|
| Authorization work | 320 × 8 ms = **2,560 ms** | 16 batches × 15 ms = **240 ms** |
| Index queries and merge | about 32 ms | about 32 ms |
| **Illustrative total** | **about 2.6 s** | **about 0.27 s** |

The underlying candidate count grew **10×**: 32 to 320 candidates. The per-hit
path therefore grew 10× in authorization work (256 ms to 2.56 s). The batched
path grew from 2 to 16 batches (8×) because of rounding at 20 records per batch,
so its authorization time went from 30 ms to 240 ms. Neither result is
exponential: the work grew by roughly the same order as the candidate count, not
by `2^C`. That is the difference between linear work and exponential work.

The batched total grows by less than 10× in this example because the fixed query
and merge costs dominate more at small candidate counts. That is a normal
constant-factor effect, not a different complexity class.

### 4.8 The important caveat

The 40% denial rate is an assumption. A restricted-heavy collection could deny
80–90% of candidates. Then the service may need to examine more candidates to
fill one page.

That is a real cost, and it is why the design needs a **candidate-window policy**.
But even a high denial rate produces cost proportional to the number of
candidates examined. It does not produce exponential cost unless the service
keeps expanding recursively or compares every hit with every other hit.

---

## 5. Where the time actually goes

The two-index merge itself is rarely the dominant cost. These are the usual
suspects, in rough order of importance.

### 5.1 Per-hit authorization (N+1)

Two indexes do **not** automatically create an N+1 query. Two index queries plus
a merge are three operations, not N+1. The N+1 appears in the **join step**, when
the application turns each search hit into a result by fetching the record
separately.

That join is necessary because neither index is authoritative for everything
the page needs:

- the content index has text and record/file identifiers, but not current
  metadata or current permissions;
- the metadata index has metadata, but not extracted file text;
- the RDM database has the authoritative record, parent, files and access rules.

A typical first implementation does this:

```text
1 request to the content index -> N hits
for each hit:
    read the record from the RDM database -> 1 request
    check permissions -> possibly more queries
return the results
```

This is **1 search + N record reads**, hence “N+1.” It is not caused by the
number of indexes; it is caused by doing the application-side join **one hit at
a time**.

#### Concrete example: “Higgs”, page of 10

Suppose the content index returns 10 file hits for “Higgs.” Those 10 files belong
to 8 record versions, because two records have two matching files each.

```text
one content search
        │
        ├── hit 1  (record R1, file paper.pdf)  ──> read R1  (query 1)
        ├── hit 2  (record R1, file annex.pdf)  ──> read R1  (query 2, duplicate!)
        ├── hit 3  (record R2, file thesis.pdf) ──> read R2  (query 3)
        ├── hit 4  (record R3, file report.pdf) ──> read R3  (query 4)
        ├── hit 5  (record R4, file notes.pdf)  ──> read R4  (query 5)
        ├── hit 6  (record R5, file slides.pdf) ──> read R5  (query 6)
        ├── hit 7  (record R6, file draft.pdf)  ──> read R6  (query 7)
        ├── hit 8  (record R7, file paper.pdf)  ──> read R7  (query 8)
        ├── hit 9  (record R7, file data.pdf)   ──> read R7  (query 9, duplicate!)
        └── hit 10 (record R8, file thesis.pdf) ──> read R8  (query 10)
```

If the implementation is naive:

```python
hits = content_index.search("Higgs", size=10)  # 1 search

results = []
for hit in hits:
    # One record read for every hit, including repeated records.
    record = records_service.read(identity, hit["record_id"])
    if record and can_read_files(identity, record, hit["file_key"]):
        results.append(make_result(record, hit))
```

For this page:

| Work | Count |
|---|---:|
| Content-index searches | 1 |
| Record reads | 10, because the loop runs once per hit |
| Unique records that needed reading | 8 |
| Record `R1` read twice? | Yes, for hit 1 and hit 2 |
| Record `R7` read twice? | Yes, for hit 8 and hit 9 |
| Database round trips before display | 1 + 10 = **11** |

That is the N+1. At page size 100 it becomes 1 search + 100 reads, even if those
100 hits contain only 40 unique records. The work grows with **hits**, not with
**unique records**, and duplicate files make it worse.

If each hit also triggers a separate file-access lookup, it is worse than N+1:

```text
1 search + 10 record reads + 10 file-access checks = 21 round trips
```

This is linear rather than exponential, but it is a large constant, and it is what
makes a small page slow.

#### Why “just join in OpenSearch” does not remove it

OpenSearch does not have a general cross-index join. The SQL plugin can perform a
limited join, but it is not a substitute for the RDM record service: it does not
apply the current permission policy and it has its own limits. `_msearch` only
runs several searches in one round trip; it does not join their results.

So the application still has to combine:

- content hits;
- record metadata;
- current access decisions.

The fix is to perform that combination in **batches**, not per hit.

#### The solution: a batched application-side join

Use this pattern:

1. Query the content index for candidate IDs and scores. Do not fetch records.
2. Deduplicate candidates by record version before any lookup.
3. Fetch and authorize all unique record IDs in one batch.
4. Batch the per-file access check for the matched `(record_id, file_key)` pairs.
5. Keep the content-index ranking, filter to authorized candidates, and hydrate
   only the visible page.

```python
# 1. One search. Return only identifiers and ranking metadata.
hits = content_index.search(query, size=candidate_window)

# 2. Deduplicate while preserving the best content rank per record.
candidate_ids = unique_in_order(hit["record_id"] for hit in hits)

# 3. One batch call, not one read per hit.
records = current_rdm_records_service.read_many(
    identity,
    candidate_ids,
)
records_by_id = {record["id"]: record for record in records}

# 4. One batch file check, not one call per file hit.
matched_pairs = unique_pairs(hits)
allowed_files = batch_check_file_access(identity, matched_pairs)

# 5. Filter, restore content ranking, hydrate only the page.
authorized = [
    hit for hit in hits
    if hit["record_id"] in records_by_id
    and (hit["record_id"], hit["file_key"]) in allowed_files
]
page = authorized[:page_size]
return hydrate_page(page, records_by_id)
```

`unique_in_order`, `unique_pairs`, `batch_check_file_access` and
`hydrate_page` are illustrative helpers. The exact service API and the file-check
helper must be confirmed against the target InvenioRDM version. The important
property is not a particular method name; it is that **the number of calls is
tied to batches, not to hits**.

For the same 10 hits:

| Work | Naive loop | Batched join |
|---|---:|---:|
| Content-index searches | 1 | 1 |
| Record reads | 10 | 1 batch call for 8 unique IDs |
| File-access checks | 10 | 1 batch call for the matched pairs |
| Total round trips | 21 | **3** |

The batched version still examines every candidate, but it does not pay a
database round trip for every candidate. That is the difference between “linear
work” and “linear work with a large per-hit constant.”

If `read_many` still evaluates permissions one record at a time in memory, that
is fine as long as it does not issue one database query per record. Verify the
actual SQL count with query logging or profiling; do not infer it from the number
of Python function calls.

#### What not to do

- Do not call `records_service.read(...)` inside a loop over search hits.
- Do not fetch the same record twice because two files in it matched.
- Do not fetch snippets, filenames or record titles before authorization.
- Do not “fix” N+1 by caching each record after the first read unless the cache
  is invalidated when access changes; batching is simpler and safer.

> **Important distinction:** the current POC described in Section 7 is not even a
true two-index join. It queries one content index and then performs N record
loads. A real two-index design adds a second search query, but the N+1 remains a
join-phase problem, not a property of having two indexes.

### 5.2 Sparse pages after authorization

If the first 20 candidates contain only 4 readable results, the service fetches
another window. The cost grows with the **authorization drop rate**.

This can look like runaway growth when a collection is mostly restricted. It is
still bounded if the design has a maximum candidate window and a defined
behavior when the page cannot be filled:

- return fewer results and say so;
- continue with another bounded window;
- ask the user to narrow the query.

What it must **not** do is loop without a cap until it finds 10 readable results.

### 5.3 Deep pagination

Page 10 is not just “skip 90 rows” when authorization happens after the search.
The service may need to examine and authorize many candidates before it knows
which results belong on that page.

This is linear in page depth, but the slope can be steep. It is a product and
API-design issue as much as a search issue.

Possible mitigations:

- cursor-based pagination over authorized results;
- shorter maximum page depth;
- caching authorized result sets for a short time;
- a visibility-aware pre-filter where the security model allows it.

### 5.4 Network fan-out and tail latency

Two indexes mean two chances for a slow response.

- If the queries run in parallel, normal latency is roughly the slower of the
  two.
- At p99, the chance that at least one of two services is slow is higher than
  with one service.
- Retries can turn one slow dependency into several attempts.

This is an availability and tail-latency concern, not exponential algorithmic
growth. It is a reason to measure p95/p99 and set timeouts, not a reason to
reject two indexes outright.

### 5.5 Ranking fusion

Metadata relevance and full-text relevance are not directly comparable. A naive
merge may:

- fetch too many candidates to compensate for incompatible scores;
- re-score everything;
- let one index dominate the other;
- produce duplicate results before deduplication.

This is mostly a quality and tuning cost. It can increase the candidate window,
which then increases authorization work, but it does not create exponential
complexity by itself.

### 5.6 Counts and facets

An exact combined total is more expensive than a page.

To know that there are exactly 322 matching records across two indexes, the
service would need to:

1. collect all matches, not just the page;
2. merge and deduplicate them;
3. authorize all of them, because unauthorized matches must not be counted;
4. only then report a total.

That cost is proportional to the full match set, not the page size. It can look
like a sudden jump even though it is still polynomial.

For the first version, avoid promising an exact combined total. Options include:

- show “at least N” based on authorized candidates;
- use an approximate count with a clear label;
- omit the count;
- compute an exact count asynchronously and cache it.

Facets have the same issue: a facet computed over unauthorized content can leak
information or be misleading. Compute facets after authorization, or restrict
facets to metadata-only fields.

### 5.7 Index refresh and write cost

Search performance is not only query latency. A separate content index also has:

- extraction and indexing work;
- refresh intervals and segment merges;
- reindexing after mapping changes;
- storage and snapshot cost.

Those are operational costs of Option B, but they are not query-time
exponential growth. They should be estimated separately.

---

## 6. Why it can *feel* exponential

A manager may understandably see several multipliers at once:

```text
2 indexes
× more candidates because of file-level hits
× a permission check per candidate
× a database read per candidate
× retries or multiple pages
```

Independent constant factors multiply. Four 2× effects produce 16×, which feels
explosive even though the algorithm is still polynomial.

There are also two effects that make the curve look steeper than it is:

1. **Tail latency.** A p99 that is 10× the median can dominate user experience,
   especially with two services.
2. **Sparse pages.** When most candidates are restricted, filling one page can
   require many candidates. The work grows with the denial rate and page depth.

The right response is not to assume `2^N`. It is to measure the actual curve and
attack the largest constant:

- batch the authorization;
- deduplicate before authorization;
- cap the candidate window;
- avoid exact totals;
- instrument the denial rate and DB queries per page.

---

## 7. What the current POC actually does

This is important because it changes the risk statement.

The current POC does **not** query two search indexes and join them. It:

1. queries one content index (`cds-rdm-fulltext-files`);
2. gets one page of hits (default 10, maximum 100);
3. for each hit, loads the record version and checks `read` and `read_files`.

So its current query path is approximately:

```text
O(page_size) record loads
```

not:

```text
metadata candidates × content candidates
```

Its main weaknesses are:

| Risk / weakness | Effect | Fix |
|---|---|---|
| Per-hit record loads | N+1 database and permission work | Batch `read_many` or equivalent |
| `total` is the current page length | Not a true result count | Define count semantics; likely approximate or omitted |
| `has_more` is a page-length heuristic | Pagination can be imprecise | Cursor or bounded-window pagination |
| Sparse pages after authorization | May return fewer than requested | Bounded over-fetch policy and explicit UX |
| No candidate-window cap | Work can grow with restricted collections | Hard cap plus documented behavior |
| Snippets or text prepared before authorization | Can leak restricted content | Authorize first; return snippets only for allowed hits |

The good news: none of these require abandoning the two-index design. They are
implementation fixes in the service layer.

### A sketch of the improved path

The following is pseudocode; the exact service API names should be confirmed
against the codebase.

```python
# 1. Query bounded candidate windows. Do not fetch full records here.
metadata_hits = metadata_index.search(query, size=window_meta)
content_hits = content_index.search(query, size=window_content)

# 2. Merge, deduplicate, and keep only identifiers and ranking metadata.
candidates = dedupe_by_record_version(metadata_hits + content_hits)
candidates = candidates[:max_candidates]

# 3. Authorize in batches against current RDM state.
allowed_ids = record_service.read_many(
    identity=identity,
    ids=[c.record_version_id for c in candidates],
    # plus the file-content permission where required
)

# 4. Return only the authorized page; hydrate only those records.
page = [c for c in candidates if c.record_version_id in allowed_ids][:page_size]
return hydrate(page)
```

The key performance property is that the expensive authorization step sees **one
bounded candidate list**, not a cross-product and not an unbounded scan.

---

## 8. How to settle the claim with evidence

Do not argue from complexity alone. Measure the actual path.

### 8.1 Workloads to test

Run the same query set through:

1. **Metadata-only** search;
2. **Content-only** search;
3. **Combined** two-index search.

Then repeat with different access mixes:

- 100% public records;
- a mixed corpus, for example 50% restricted;
- a restricted-heavy corpus, for example 90% restricted.

The last case is where sparse pages and authorization cost will show up.

### 8.2 Metrics to collect

| Metric | Why it matters |
|---|---|
| p50, p95, p99 latency | Averages hide the tail that users feel |
| Queries per second and error rate | Capacity and stability |
| Database queries per result page | Detects N+1 behavior |
| Candidates examined per returned hit | Measures over-fetch and denial impact |
| Authorization drop rate | Explains why a page needs more candidates |
| CPU and memory per service | Capacity planning |
| Index size, shard count, segment count | Query and operational cost |
| Extraction/indexing backlog | Write-side cost of Option B |

### 8.3 Scale points

Test at:

- **1×** the expected corpus;
- **10×** the expected corpus;
- **100×** the expected corpus, if feasible.

The shape matters more than any single number. If latency grows roughly linearly
with candidates and corpus, the exponential claim is false. If it grows
combinatorially, find the nested loop, recursive expansion, or unbounded fan-out
that causes it.

### 8.4 Proposed acceptance guardrails

These are examples to discuss, not measured commitments:

| Guardrail | Example target |
|---|---|
| p95 search latency | Under 500 ms at agreed target load |
| Database round trips per page | At most 3 |
| Candidate window | 4× page size in the normal case, with a hard cap (for example 100); a short page is allowed when the cap is reached |
| Exact combined total | Deferred or explicitly approximate |
| Restricted-content handling | No snippet or text before authorization |

The important management point is that these are **engineering budgets**. They
turn “will it be fast?” into a testable acceptance criterion.

### 8.5 What evidence would change the conclusion

The two-index design could still be a bad choice if:

- **the denial rate is so high** that filling a page requires an unacceptable
  number of candidates, even with a cap;
- **exact totals or content facets** are mandatory and require authorizing the
  entire match set;
- **the indexes are in separate clusters** and p99 tail latency exceeds the
  product budget;
- **ranking fusion** requires expensive re-scoring of a very large candidate
  set;
- **operational complexity** of a second index outweighs the search-quality
  benefit.

Those are legitimate reasons to choose Option A or change the product behavior.
“Two indexes are exponential” is not, by itself, one of them.

---

## 9. What to tell the manager

A concise talk track:

> We are not proposing to compare every metadata hit with every full-text hit.
> We query each index once with a bounded candidate window, merge the two ranked
> lists, re-check permissions, and return one page. That merge is linear or
> log-linear. The real cost is authorization per candidate and filling pages when
> many results are restricted. We can batch the authorization and cap the
> candidate window. The current POC does not even join two indexes; it does
> per-hit record loads, which is the N+1 problem we should fix first. Before we
> commit, we will benchmark metadata-only, content-only, and combined search at
> 1×, 10×, and 100× scale, and report p95, database queries per page, and the
> authorization drop rate.

If the conversation needs one sentence:

> Two-index search is normally linear or log-linear in candidate count; it
> becomes quadratic only with an all-to-all join and exponential only with
> recursive or combinatorial expansion. We should benchmark the real merge and
> authorization path rather than assume exponential cost.

---

## 10. Questions a manager may ask

### “So it will be twice as slow?”

Not necessarily. The extra work is a second bounded query, a merge, and the same
authorization pass over a slightly larger candidate set. In a well-batched
implementation, the increase may be modest at p50. The bigger risk is p95/p99
tail latency and authorization-heavy pages, which is why the benchmark must
report percentiles, not just averages.

### “Why not put the text in the record index and avoid the merge?”

That is Option A. It removes the merge but has other costs:

- larger record documents and a larger index;
- more expensive reindexing when extraction changes;
- a larger blast radius for mapping changes;
- the same authorization problem remains;
- full-text fields and metadata fields have different query and ranking needs.

Option A is a valid comparison. The choice should be based on measured
performance, search quality, and operational cost, not on an assumption that
“one index is always faster.”

### “Can we just cache search results?”

Caching can help repeated queries, but it does not fix the first request and it
creates an authorization problem: a cached result must not be served to an
identity that cannot see it. If caching is used, key it by a safe authorization
scope and re-check access at return time.

### “What is the biggest performance risk?”

Per-hit authorization and sparse pages under restricted collections. The number
of indexes is secondary.

### “How will we know?”

The benchmark in Section 8. The decision should be made from measured p95,
database queries per page, candidate counts, and denial rates, not from an
intuition about “two indexes.”

---

## 11. Recommendation

Proceed with a **bounded, batched two-index prototype**, and make the performance
case measurable:

1. Use one OpenSearch cluster with separate logical indexes unless there is a
   concrete reason to split clusters.
2. Query bounded candidate windows; never scan until an unbounded page is filled.
3. Deduplicate to record versions before authorization.
4. Batch authorization with `read_many` or an equivalent service API.
5. Fetch full records only for the visible page.
6. Do not generate snippets or return text before authorization.
7. Avoid exact combined totals and content facets in the first version.
8. Instrument p50/p95/p99, DB queries per page, candidates per hit, and denial
   rate.
9. Benchmark 1×, 10×, and 100× scale with public, mixed, and restricted-heavy
   corpora.
10. Set explicit p95 and database-round-trip budgets before rollout.

If the benchmark shows unacceptable latency, the cause will usually be visible
in the candidate count, the denial rate, the number of database calls, or the
pagination depth. Fix that cause. Do not reject the architecture on the basis of
an exponential claim that the implementation never made.

---

## Appendix A: The formula on one line

For a bounded two-index query with batched authorization:

```text
T ≈ max(t_metadata, t_content)
  + O(C1 + C2)                        # two-way merge
  + O(ceil(C / B) × t_batch)          # batched authorization
  + O(P × t_hydrate)                  # visible page
```

For the current per-hit path, the middle term becomes:

```text
+ O(C × t_auth)
```

There is no `2^C` term, and no `C1 × C2` term, unless the implementation adds a
recursive expansion or an all-to-all join.

## Appendix B: Glossary

| Term | Meaning |
|---|---|
| **Candidate** | A search hit being considered for the result page, before final authorization and display. |
| **Candidate window** | The bounded number of hits fetched from an index, usually larger than the page size. |
| **Page size (`P`)** | Number of results actually shown to the user. |
| **Authorization** | Checking current RDM record/file permissions for a specific identity. |
| **N+1** | One query to get a list, followed by one additional query per item; here, one record load per search hit. |
| **Batch authorization** | Checking many records in a small number of service/database calls. |
| **Cross-product** | Comparing every item in one list with every item in another; quadratic and usually a bug. |
| **Ranking fusion** | Combining relevance scores from two indexes into one ordering. |
| **p95 / p99** | The latency below which 95% / 99% of requests finish; used to see tail latency. |
| **Sparse page** | A page with fewer readable results than requested because many candidates failed authorization. |

---

## Source and scope

This note expands Section 3 of [`FULLTEXT_DESIGN_QA.md`](FULLTEXT_DESIGN_QA.md).
The current-POC behavior described in Section 7 (one content index, default page
10, maximum 100, per-hit record authorization, page-length total) comes from that
design review. The latency figures in the worked example are illustrative and
must be replaced by measurements from the actual deployment before they are used
for capacity planning.
