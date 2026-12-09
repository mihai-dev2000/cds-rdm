# Can you JOIN two OpenSearch indexes like Postgres tables?

**Short answer: no.** OpenSearch has no cross-index join in the SQL sense, and the features that come closest cannot serve a relevance-ranked, paginated, permission-filtered search UI. What exists is a set of workarounds with very different costs: union the indexes, co-locate the data so no join is needed, join at the coordinator with the SQL/PPL plugin (analytics only), or join in the application (what Option B does).

**Scope:** written for the full-text work in [`FULLTEXT_SEARCH_EVALUATION.md`](FULLTEXT_SEARCH_EVALUATION.md), where the concrete question is "can `rdm-records` and a new content index be joined in one query?" The general answer is the same for any two indexes, and the deployment target here is OpenSearch 3.2.0.

---

## 1. The one-paragraph version

A relational database joins because a single planner sees both tables, holds statistics about them, has indexes on both sides, and executes inside one transaction with referential integrity. OpenSearch has none of that: a query is sent to the coordinator, fanned out to **one shard per index**, answered **independently and in isolation**, and merged. No shard can see another index, so there is no side to probe, no statistics to plan with, and no way to guarantee that related documents are even on the same node. Every "join" in OpenSearch is therefore one of three things: **data co-located so the join disappears** (nested objects, parent/child, denormalisation), **a coordinator-side hash join bolted on by the SQL/PPL plugin** (constrained, unscored, analytics-oriented), or **two round trips stitched together by the client**.

---

## 2. Why the engine cannot do it

```text
PostgreSQL                                  OpenSearch
──────────                                  ──────────
one planner, global catalog                 no global catalog; each index is independent
statistics on both sides                    no cross-index statistics; no cost model
B-tree/GIN indexes on both sides            one inverted index per shard, per index
hash / merge / nested-loop join             query DSL has no join operator
same transaction, MVCC, FKs                 no transactions, no foreign keys, no cascades
rows are addressable by key                 a document is addressable only by _index + _id
```

The decisive constraint is **shard locality**. A search executes per shard, and a shard's Lucene index only contains its own documents. The two built-in mechanisms that look like joins work precisely because they sidestep this:

- **`nested`** — the "children" are a single Lucene document underneath, so there is nothing to join across shards.
- **`join` field type (parent/child)** — parent and child are separate documents, but OpenSearch **requires them in the same index** and expects them on the **same shard**, which you guarantee by routing both on the parent id. Cross-index parent/child is not supported, and the open feature request for it (`opensearch-project/OpenSearch#1475`) has been open since 2021.

Anything that does span indexes must either ship one side's data to every shard or pull both sides to the coordinator. That is exactly what the SQL plugin does, which is why it is capped at two indexes and documented as best-effort.

---

## 3. What actually exists

| Capability | Syntax | What it really does | Can it drive a search UI? |
|---|---|---|---|
| Multi-index search | `GET /idx-a,idx-b/_search` | **Union.** One query executed per index, hits merged into one list | Partly — no join semantics, mapping conflicts possible |
| Multi-search | `POST /_msearch` | N independent queries, one round trip | No — still N result sets, merged by you |
| `nested` | `nested` query | Join **within one document** | Yes, for same-document structure only |
| `join` field + `has_child` / `has_parent` / `parent_id` | query DSL | Join **within one index**, same shard | **Yes** — the only index-level join that fits a search UI |
| `collapse` + `inner_hits` | `collapse: {field: record_id}` | **Group-by**, not a join — dedupes N file hits into 1 record hit | Yes — this is what per-file documents need |
| `terms` lookup | `terms` query with `index`/`id`/`path` | Pull a term list **from one document in another index** | No — filter-only, no scores, no fields, size-capped |
| `enrich` processor | ingest pipeline | **Materialised** lookup at write time | Yes — but that is denormalisation, not a query-time join |
| SQL `JOIN` | `POST _plugins/_sql` | Coordinator-side hash join over ≤2 indexes | **No** — no ordering, no aggregation, no scoring |
| PPL `join` / `lookup` | `POST _plugins/_ppl` (3.0+, Calcite) | Analytics pipeline over datasets | **No** — same class of limits |
| Cross-cluster search | `cluster-a:idx,cluster-b:idx` | Union across clusters | No |
| Application-side join | two queries + client merge | **Two round trips** | Yes — with pagination and ranking caveats |

None of these is a `JOIN ... ON`. The rest of this note goes through the ones people actually try.

---

## 4. The SQL/PPL join: real syntax, wrong tool

OpenSearch's SQL plugin does accept join syntax:

```sql
SELECT r.metadata.title, f.file_key
FROM rdm-records r
JOIN rdm-fulltext f ON r.id = f.record_id
WHERE f.content MATCH 'higgs'
LIMIT 10
```

It also documents its own constraints, which are disqualifying for a search feature:

1. **Only two indexes** per join.
2. **Aliases are mandatory** for both sides.
3. **`ON` accepts only `AND` conditions.**
4. **`WHERE` cannot mix index trees** in OR branches.
5. **No `GROUP BY` or `ORDER BY` on the joined result.**
6. **No `LIMIT ... OFFSET`** — so no pagination past the first page.
7. **No aggregations over the joined result** — so no facet counts.
8. Joins are **"best-effort"**, the project states outright that OpenSearch does not natively support relational operations.
9. They **terminate after 60 seconds** by default, and degrade past a few million matching records.
10. Implementation is a **coordinator-side hash join** — the work happens on one node's heap, not distributed.

There is a second reason the SQL path is unusable here, independent of the limits: **it returns rows, not scores.** Relevance is the entire point of a search box, and the SQL endpoint has no `_score` to sort by. `ORDER BY` is rejected anyway (point 5), so even the ordering workaround is closed.

Version reality on 3.2.0: PPL's `join` (stable since 3.0) and `lookup` require the Calcite engine (`plugins.calcite.enabled`), and the project's own limitation notes route all SQL queries to the older engine, which does not support joins. This is a moving target across minor versions. **Do not build a product feature on it without testing the exact deployed build** — and even if it works, points 5–7 still rule it out.

### 4.1 The security problem with the SQL/PPL path

This is the part that matters most at CERN. InvenioRDM's record search applies its permission filter in the **application** — the record service attaches `permission_filter(permission)` as a `bool.filter` before the query reaches OpenSearch (see [`OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md`](OPENSEARCH_SEARCH_FIELDS_AND_QUERIES.md)). A query sent straight to `_plugins/_sql` or `_plugins/_ppl` **bypasses that entirely**: it names indexes explicitly and gets back whatever matches. The OpenSearch documentation makes the same point in its own terms — SQL/PPL requests include index names in the body, so they carry the same access-policy considerations as `mget` and `msearch`, and setting `rest.action.multi.allow_explicit_index: false` disables the endpoints.

For this project that means: enabling those endpoints to get "joins" would expose restricted records and file content to anyone who can reach the cluster, with no record-service check in the path. That is a far worse trade than a second round trip.

---

## 5. The `terms` lookup: a join-shaped filter that is not a join

The DSL does have one cross-index construct:

```json
{
  "query": {
    "terms": {
      "record_id": {
        "index": "rdm-records",
        "id": "abc123",
        "path": "parent.communities.ids"
      }
    }
  }
}
```

It fetches a list of values from **one specific document** in another index and uses it as a filter. What it cannot do:

- **run a query on the other side** — it reads one document's field, by id;
- **return fields or scores** from the other side;
- **exceed the terms limit** — `index.max_terms_count` defaults to 65,536;
- **survive a large id set** — a page of results is fine, a corpus is not.

So it is useful for small allow-lists ("only these community ids"), and useless for record↔content joining, where the set is unbounded and the ranking lives on the other side.

---

## 6. What Option B actually needs: `collapse`, not a join

Per-file documents mean several hits per record. The record-level view of those hits is a **group-by**, and OpenSearch has one inside an index:

```json
{
  "query": { "match": { "content": "higgs boson" } },
  "collapse": {
    "field": "record_id",
    "inner_hits": { "name": "files", "size": 3, "highlight": { "fields": { "content": {} } } }
  },
  "sort": ["_score"]
}
```

That returns one row per record with its best file and that file's highlight. It is fast, native, and it is what makes a per-file index presentable. What it does **not** do is cross into `rdm-records` — the metadata still has to come from somewhere, which is why Option B is a two-phase design: collapse inside the content index, then `read_many` in the record service for authorization and display.

---

## 7. The one index-level join worth knowing: parent/child inside the content index

If the goal is "one query returns record-level results with metadata attached, without duplicating metadata into every file document", OpenSearch can do that **inside a single index** with the `join` field type:

```json
PUT rdm-fulltext
{
  "mappings": {
    "properties": {
      "relation": { "type": "join", "relations": { "record": "file" } },
      "title": { "type": "text" },
      "content": { "type": "text" }
    }
  }
}
```

```text
_id = record uuid,  routing = record uuid         → { "relation": "record", "title": "…" }
_id = uuid:file_key, routing = record uuid        → { "relation": { "name": "file", "parent": record_uuid }, "content": "…" }
```

```json
{
  "query": {
    "has_child": {
      "type": "file",
      "query": { "match": { "content": "higgs boson" } },
      "score_mode": "max"
    }
  },
  "collapse": { "field": "_id" }
}
```

This is genuinely a join — parent documents are returned because their children matched, with the child's score folded in. It is also the closest thing to Option H without duplication. But it comes with hard constraints that decide whether it is viable:

- **Same index only.** It cannot join `rdm-records` to a content index. It only replaces *duplicating* metadata into the content index.
- **Routing is mandatory** so parent and child land on the same shard; get this wrong and children silently become unreachable through `has_child`.
- **One join field per index**, and relations are fixed at mapping time — changing them means reindexing.
- **`has_child` is expensive.** The documentation says so directly: each `has_child` in a query can significantly affect performance, and it is blocked outright if `search.allow_expensive_queries` is `false`.
- **Authorization is unchanged.** The record service still knows nothing about this index, so the join buys query shape, not safety.

Worth evaluating against Option H's duplicated-metadata projection; not a substitute for the authorization join.

---

## 8. Application-side join: what it costs, precisely

This is Option B's design, and it is the standard answer for a reason. The costs are real and should be stated honestly rather than hidden:

| Cost | Detail |
|---|---|
| **Two round trips** | Candidate query, then `read_many`. Latency is the sum, plus one authorization call |
| **Pagination is approximate** | `from`/`size` apply per index; you cannot offset a joined result. You must over-fetch a candidate window, filter, then page — so page 3 can be short |
| **Scores are not comparable** | BM25 scores from two indexes are not on the same scale; "which index won" needs a defined merge policy, not a naive `max()` |
| **Counts are not additive** | Summing per-index `total`s double-counts records that matched in both; the visible total must be the authorized intersection |
| **No aggregation over the join** | Facet counts must be computed on one side only, or on the authorized id set |
| **Orphans are possible** | No referential integrity: deleting a record leaves content documents behind. Option B needs reconciliation, not because the design is sloppy but because the engine cannot cascade |
| **Sort stability** | `search_after` requires a total ordering that includes the join key; mixing two indexes into one ordered stream needs a deterministic tiebreaker |

The compensating benefit is the decisive one: **authorization stays in the application**, where the policy, the identity, and the record service already live. Every alternative listed above either duplicates metadata or bypasses the permission filter.

---

## 9. If you still want a single query

There are exactly three honest ways to get "one query returns complete, ranked, paginated results":

1. **Denormalise at write time** — copy metadata into the content documents (Option A, Option H). One index, one query, native ranking and pagination. Cost: duplication, drift, and a second copy of metadata to keep consistent.
2. **Co-locate at write time with parent/child** — §7. One index, no duplication, but a join field, routing discipline, and `has_child` cost.
3. **Materialise a view with the `enrich` processor** — enrich policies read from another index and stamp fields onto documents at ingest. This is a write-time join with none of the query-time flexibility, and it is the least flexible of the three for a metadata+content corpus.

Everything else is a union or a coordinator-side hash join, and neither can produce a scored, paginated result set.

---

## 10. Bottom line for this project

| Question | Answer |
|---|---|
| Can one OpenSearch query join `rdm-records` and a content index? | **No.** No cross-index join exists in the query DSL |
| Can the SQL/PPL plugin do it? | **Syntactically yes, practically no** — two indexes max, no ordering, no aggregation, no score, 60 s cap, and it bypasses the record service's permission filter |
| Can `terms` lookup do it? | **No** — one document, filter-only, 65,536 terms |
| Can `has_child` do it? | **Only within one index** — a viable variant for content+metadata (Option H shape), not a way to join two indexes |
| What should be used? | **Application-side join** (Option B), with `collapse` for per-record grouping, and `read_many` for authorization and display |
| What if a single query is required? | **Denormalise deliberately** (Option A or H) and accept the duplication, or use parent/child inside one index |

The engineering conclusion is uncomfortable but simple: **the join you want is not a query feature, it is a data-modelling decision.** Either the data is co-located when it is written, or the join happens above OpenSearch. Any attempt to get both — separate indexes *and* relational joins *and* relevance ranking — lands on the SQL plugin, which delivers none of the three reliably.

---

## 11. Worth verifying on the deployed 3.2.0

1. Is `plugins.calcite.enabled` on, and do PPL `join` / `lookup` actually execute on this build? (The docs disagree across minor versions about which engine handles joins.)
2. Is `search.allow_expensive_queries` left at its default? If it is `false`, `has_child` and `nested` are refused outright.
3. Are `_plugins/_sql` and `_plugins/_ppl` reachable from outside the cluster, and are they covered by the security plugin's index permissions? If yes, that is a standing exposure independent of this project.
4. What is `index.max_terms_count` on these indexes, in case any `terms` lookup is proposed later.
5. Does `collapse` + `inner_hits` + `highlight` compose as expected on the deployed version? (Option B depends on it.)
