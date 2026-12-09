# Highlight: what it is and how it works

A companion to `FULLTEXT_IMPLEMENTATION_WALKTHROUGH.md` §8 and
`FULLTEXT_SEARCH_AND_OPENSEARCH.md` step 3. This file explains only the
`"highlight"` block of the search body, because it is the one part of the request
that is neither a filter nor a ranking rule, and the empty tag strings make it
look like a no-op.

All code references are to
`invenio-rdm-records/invenio_rdm_records/fulltext/service.py` unless stated
otherwise.

---

## 1. The one-paragraph answer

`highlight` is a **presentation** instruction, not a query. It tells OpenSearch:
"for every document that already matched, go back to the stored text of the
`content` field, find where the query's terms occur in it, cut a few short
passages around those occurrences, and return those passages in the response."
It does not change which documents match, how they are scored, or how they are
paged. It only adds an extra `highlight` array to each hit, next to `_source`.
Our code then joins that array into the single `snippet` string the UI shows.

If you removed the block entirely, the search would return exactly the same
records in exactly the same order — every result would just have no snippet.

---

## 2. Where it sits in the request

```python
# service.py:303-313
body = {
    "query": {"bool": {"must": [query], "filter": filters}},
    "from": (page - 1) * size,
    "size": size,
    "highlight": {
        # Fragments are rendered as escaped text by the UI, so do not
        # inject HTML tags from indexed attachment content.
        "pre_tags": [""],
        "post_tags": [""],
        "fields": {"content": {"fragment_size": 220, "number_of_fragments": 3}},
    },
}
```

Three things are being said here, and they are independent of each other:

| Line | Meaning |
| --- | --- |
| `"fields": {"content": ...}` | Only the `content` field is highlighted. `title` is not. |
| `fragment_size: 220` | Each returned passage should be about 220 characters long. |
| `number_of_fragments: 3` | Return at most three such passages per document. |
| `pre_tags`/`post_tags` `[""]` | Wrap matches in nothing. No `<em>`, no marker of any kind. |

Note that `title` being absent is not an oversight. The title is already stored
on the record and rendered from the record metadata; highlighting it would send
back a string we already have, wrapped in nothing.

---

## 3. What OpenSearch actually does

When the request arrives, the query runs normally and produces hits. Then, for
each hit, the highlighter (`unified` by default in OpenSearch) does this:

1. **Takes the query's terms, not your raw string.** For the
   `simple_query_string` we send over `content^2` and `title`, the highlighter
   extracts the analyzed terms. That means it looks for *stems*, as the field
   analyzer produced them — querying `calibration` also matches `calibrated` and
   `calibrations`, because all three analyse to `calibrat`.
2. **Reads the text of the field.** By default it does not use a separate
   stored copy: it re-analyzes the original value from `_source`, which is why
   highlighting costs CPU proportional to the length of the text. Keeping
   `term_vector` off (as the mapping does) saves index space and pays for it
   here.
3. **Records the offsets of each matching term.**
4. **Breaks the field into fragments** of roughly `fragment_size` characters,
   preferring to cut at a sentence or word boundary rather than mid-word, and
   keeping the windows that contain the most matches. At most
   `number_of_fragments` windows survive, ordered by how well they match.
5. **Wraps each match** in `pre_tags`/`post_tags` and returns the fragments as an
   array of strings under `highlight.content`.

Step 5 is where our configuration matters. With `["", ""]` as the tags, step 5
adds nothing: the fragments come back as plain text, and you cannot see from the
output *which* words in them matched. The value of the block is therefore not
the marking — it is steps 2–4: **selecting the right 220-character windows out
of a two-million-character document and throwing the rest away.**

Also note where this happens in our flow: highlighting is computed for every hit
on the page, *before* `_authorized_record` runs. Fragments are produced for
records the caller may not read, and then discarded when the hit is dropped.
Nothing leaks, because `snippet` is only ever built for hits that survive the
check (see §6).

---

## 4. A worked example

### 4.1 The indexed document

One PDF, extracted and projected by `to_search_document`. `content` is the whole
sidecar text, one string:

```json
PUT cds-rdm-fulltext/_doc/0f1c2a9e:detector-notes.pdf
{
  "record_id": "0f1c2a9e-...",
  "file_key": "detector-notes.pdf",
  "title": "Silicon detector calibration and test beam results",
  "content": "The silicon detector was calibrated using a pulsed laser source. The calibration procedure reduced timing uncertainty to below 20 ps across the full module. Each module was characterised at three temperatures before installation.\n\nDuring the 2025 test beam campaign the detector recorded more than two million tracks. Reconstruction efficiency remained above 98% for hits with a signal-to-noise ratio greater than 12. A small fraction of channels showed gain drift after irradiation.\n\nThe calibration constants are stored in a conditions database and are applied during reconstruction.",
  "is_latest": true,
  "access": { "record": "public", "files": "public", "embargo": { "active": false } }
}
```

Roughly 700 characters — deliberately longer than three 220-character fragments,
so the fragment count matters.

### 4.2 The request the user's query produces

Query `silicon detector calibration` is wrapped by the service as:

```json
{
  "query": {
    "bool": {
      "must": [{
        "simple_query_string": {
          "query": "silicon detector calibration",
          "fields": ["content^2", "title"],
          "default_operator": "and",
          "lenient": true
        }
      }],
      "filter": [{ "term": { "is_latest": true } }]
    }
  },
  "from": 0,
  "size": 10,
  "highlight": {
    "pre_tags": [""],
    "post_tags": [""],
    "fields": { "content": { "fragment_size": 220, "number_of_fragments": 3 } }
  }
}
```

`and` means all three terms must be present somewhere in the document (the
document qualifies: `silicon`, `detector` and `calibrat` all occur).

### 4.3 The response

```json
{
  "hits": {
    "total": { "value": 1, "relation": "eq" },
    "hits": [
      {
        "_id": "0f1c2a9e:detector-notes.pdf",
        "_score": 6.42,
        "_source": {
          "record_id": "0f1c2a9e-...",
          "file_key": "detector-notes.pdf",
          "title": "Silicon detector calibration and test beam results",
          "content": "The silicon detector was calibrated using a pulsed laser source. ..."
        },
        "highlight": {
          "content": [
            "The silicon detector was calibrated using a pulsed laser source. The calibration procedure reduced timing uncertainty to below 20 ps across the full module. Each module was characterised at three temperatures before installation.",
            "The calibration constants are stored in a conditions database and are applied during reconstruction."
          ]
        }
      }
    ]
  }
}
```

Four things to read out of that:

- **`_source` is unchanged.** The full text is still there, untouched. `highlight`
  is an *addition*, never a replacement. This also means our request currently
  ships the entire `content` back for every hit even though the UI shows about
  660 characters of it — the snippet is convenience, not a bandwidth saving. If
  payload size ever matters, the fix is a `_source` filter, not a highlight
  change.
- **Two fragments, not three.** The text only produced two windows dense enough
  in matches to survive; the cap is a maximum, not a guarantee.
- **The fragments are not the start of the text.** The first one happens to
  begin at the start; the second is lifted from the end, skipping the test-beam
  paragraph in the middle where nothing matched. That is the whole point: the
  user sees the two places where the query lives, not the first 300 characters.
- **No markup.** `calibrated` and `calibration` appear as-is. Nothing marks them,
  and nothing tells the client that they were the match. With `<em>` tags they
  would have come back as `The silicon detector was <em>calibrated</em> ...`
  (both words, because both stem to `calibrat`).

### 4.4 What the service returns to the UI

```python
# service.py:333-334
"snippet": " … ".join(hit.get("highlight", {}).get("content", []))
           or (source.get("content") or "")[:300],
```

`" … ".join(...)` glues the fragments into one string, separated by an ellipsis,
because the fragments arrive with no separator and no leading/trailing markers:

```
The silicon detector was calibrated using a pulsed laser source. The calibration procedure reduced timing uncertainty to below 20 ps across the full module. Each module was characterised at three temperatures before installation. … The calibration constants are stored in a conditions database and are applied during reconstruction.
```

The `or` is the fallback for the cases in §5.

---

## 5. When there is no highlight at all

`highlight` is best-effort. It returns nothing — the key is absent from the hit —
whenever the highlighter cannot find a term from the query in that field. Three
cases matter in practice:

**Title-only match.** `q = "test beam"` matches this document through the title
(and through content, in this example), but a document whose *title* matches and
whose abstract never repeats the phrase produces no `content` fragment. The
lookup yields `[]`, the join yields `""`, `""` is falsy, and the fallback returns
`content[:300]` — the first 300 characters of the file, which may not contain the
query at all. The UI then shows a plausible-looking snippet that has nothing to
do with what was searched.

**No query at all.** `q` is optional. With `q=None` the query becomes
`{"match_all": {}}`, which has no terms, so there is nothing to highlight and
every hit falls back to its first 300 characters. That is reasonable for a
"browse the index" call and misleading if it is presented as a search result.

**A term past the fragment budget.** Three fragments is a hard cap. A query whose
terms appear only in the fourth-densest region of a long document returns three
fragments that may not contain the rarest term. The document still matches; the
snippet just does not show why.

The fallback also explains why `snippet` is never empty for a hit that has text:
it degrades to the head of the document rather than to nothing. The cost of that
choice is that "no fragment" and "fragment at position zero" look identical to
the user.

---

## 6. Why the tags are empty strings

The default is `pre_tags: ["<em>"]`, `post_tags: ["</em>"]`. We override both to
`""` deliberately, and the comment in the code says why: **the text being
highlighted is untrusted.** It comes from a PDF someone uploaded, converted by
Docling, and stored verbatim. It can contain `<script>`, `<img onerror=...>`, or
a stray `<em>` of its own. If the pipeline adds HTML around matches and the UI
then renders the snippet as HTML, the attachment's text is being interpreted as
markup — a stored-XSS path from "upload a PDF" to "run script in a search page".

Empty tags remove the ambiguity: the returned string contains no markup that the
pipeline added, so the client can escape the entire snippet and render it as
text. The comment's phrase "rendered as escaped text by the UI" is the other half
of that contract.

What is given up:

- **No server-side emphasis.** The UI cannot bold the match without doing it
  itself. Two ways to get it back, in increasing cost:
  - client-side: escape the fragment, then wrap occurrences of the *user's own
    query terms* in `<em>` (terms come from the user, not from the PDF, so they
    are safe to mark);
  - server-side offsets: request the highlighter's offsets
    (`"encoder": "html"` is the wrong tool here; the options are term vectors or
    a two-pass scheme), which the current mapping deliberately does not pay for.
- **No "matched in `file.pdf`" signal from the fragment itself.** Not a highlight
  problem — `file_key` is on the hit — but worth remembering when reading a
  snippet: it comes from exactly one document, because the index is one document
  per file.

The alternative — keep `<em>` and sanitise the fragment — is not obviously
wrong, but it requires a sanitiser that tolerates the attachment's own HTML while
keeping exactly the tags we injected, and it must run on every result. Plain text
plus empty tags is the version with no sanitiser to get wrong.

---

## 7. Limits worth knowing

| Behaviour | Consequence |
| --- | --- |
| `fragment_size` is approximate | A fragment can be shorter than 220 chars (it prefers a sentence boundary) or a little longer (it will not split a long token). Do not hard-code widths around it. |
| Matches, not substrings | Because the analyzer stems, `calibration` and `calibrated` both match and both would be marked. Conversely a term the analyzer discards (a stop word, punctuation-only) never produces a fragment. |
| Only `content` is highlighted | A title match yields no fragment (§5). |
| Highlighting re-analyzes `_source` | Cost grows with text length. With `RDM_FULLTEXT_MAX_CHARS = 2_000_000` and no term vectors, a long PDF is re-analyzed on every page that includes it. |
| `index.highlight.max_analyzed_offset` | OpenSearch refuses to highlight beyond a configured offset in the text (default 1,000,000 characters). Since we cap content at 2,000,000, a single very long document can cross it and fail the highlight for that hit. Not observed in testing yet — worth a deliberate check with a >1M-character extraction before snippets are promised for large PDFs. |
| Highlighting does not filter | It cannot hide a hit, and it cannot add one. Access is decided afterwards, per hit, on the live record. |
| Zero fragments is legal | Prefer `number_of_fragments: 0` when the whole field should be returned; the current value is a cap, not a target. |

One configuration note that follows from all of this: because the tags are empty,
a fragment is *right* when it contains the query and *wrong* when it is the
300-character fallback, and the client cannot tell the two apart from the string
alone. If that distinction ever needs to reach the UI, it has to be a field on
the result (for example `"snippet_source": "highlight" | "fallback"`), not
something inferred from the snippet's content.

---

## 8. One-line answers

- **What is `highlight`?** A request-time instruction to return selected passages
  around the matched terms; it never changes which documents match.
- **Why is it in the body at all?** To turn a 2 MB text field into a few hundred
  readable characters, chosen where the query occurs.
- **Where does the response land?** `hits.hits[].highlight.content`, an array of
  strings; the service joins it into `snippet` with `" … "`.
- **Why empty tags?** So the snippet contains no HTML we injected, and the whole
  string can be escaped and rendered as text.
- **What if it returns nothing?** `snippet` falls back to `content[:300]`, which
  is why a title-only match can display text unrelated to the query.
