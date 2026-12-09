# "Blocking and unblocking is not good" — what Sebastian meant

A note to decode one sentence from the meeting, and to reconcile it with the line
in `FULLTEXT_SEBASTIAN_APPROACH_COMPARISON.md` that says the `unlock_media_files`
helper is "worth copying".

**The short version.** He was not talking about threads blocking. He meant the
**record file-bucket lock** (`bucket.locked`): to write extracted text into a
published record's *media files*, you must first unlock the bucket, write, and
lock it again. He needs it because media files live in a store that is
deliberately immutable after publication. He dislikes it because that unlock is
a **global, persistent, shared flag** — not a scoped permission — so a background
job ends up temporarily disabling an invariant of a published record in order to
store a cache. The helper I called "worth copying" is a patch *inside* that
pattern; his complaint is the argument for not being in the pattern at all.

The text we store instead is a `.txt` **sidecar** — `AI.in.Sport.pdf` →
`AI.in.Sport.pdf.txt` — on a shared filesystem outside the record (§5). If the
text has to live in the record instead, §7 sets out the two supported ways to get
it there without a worker ever unlocking a published bucket.

---

## 1. What "the lock" actually is

Every record with files owns a `Bucket` row in `invenio-files-rest`. One of its
columns is a boolean:

```python
# invenio_files_rest/models.py  (Bucket)
locked = db.Column(db.Boolean(name="locked"), default=False, nullable=False)
"""Lock state of bucket.

Modifications are not allowed on a locked bucket.
"""
```

The RDM record exposes it as a small state machine on its file manager:

```python
# invenio_records_resources/records/systemfields/files/manager.py
def lock(self):
    """Lock the bucket."""
    self.bucket.locked = True

def unlock(self):
    """Unlock the bucket."""
    self.bucket.locked = False
```

And the guard is enforced at the lowest level — not by a service permission, but
by the storage model itself:

```python
# invenio_files_rest/models.py  (ObjectVersion.create)
bucket = as_bucket(bucket)

if bucket.locked:
    raise BucketLockedError()
```

So "can I write this file?" is answered by a **column on a shared row**, not by
who you are or what operation you are performing.

### Why the lock exists

A published RDM record's files are immutable. That is what makes checksums, PIDs,
citations and "the PDF at this DOI is the PDF you downloaded" trustworthy. The
lock is applied at publish time:

```python
# invenio_drafts_resources/services/records/components/base.py
def _publish_new(self, identity, draft, record):
    ...
    record_files.set_bucket(draft_bucket)
    record_files.copy(draft_files, copy_obj=False)
    # Lock the bucket
    record_files.lock()
```

Editing a published record's files is therefore a deliberate, transactional
exception — the publish flow itself does the same dance, and only because it owns
the transaction:

```python
# invenio_drafts_resources/services/records/components/media_files.py
def _publish_edit(self, identity, draft, record):
    ...
    record_files.unlock()
    record_files.enabled = draft_files.enabled
    if draft_bucket:
        record_files.sync(draft_files, delete_extras=True)
    record_files.lock()
```

Upstream already has a helper for it, in the tiles processor:

```python
# invenio_rdm_records/records/processors/tiles.py
@contextmanager
def unlocked_bucket(self, files):
    """Context manager to auto lock files."""
    files.unlock()
    yield
    files.lock()
```

That is the idiom Sebastian's `editable_media_files` / `unlock_media_files` are
built on. It is not his invention, and it is not sloppy code — it is the
sanctioned way to write into a record bucket **while you already own the write**.

---

## 2. Why he needs it at all

His design stores the extracted text as a media file of the record:
`AI.in.Sport.pdf` → `AI.in.Sport.pdf.txt`, inside `record.media_files`. Three
things stand between the worker and that write:

1. **The bucket is locked.** The record was published, so `bucket.locked = True`
   and `ObjectVersion.create` raises `BucketLockedError`. Nothing can be written
   until the flag is cleared.
2. **Media files may not be enabled.** `record.media_files.enabled` defaults to
   `False` (`default_media_files_enabled` on the service config), so the write
   also has to flip a field in the record's metadata and possibly create the
   media bucket.
3. **There is no supported API for "write a derived file into a published
   record".** The user-facing route is a draft (`draft_media_files` → publish),
   which would mean a worker creating and publishing a draft on somebody's
   behalf, conflicting with their real drafts. So the only way in is to borrow
   the publish-time idiom: unlock, write, lock.

That is the whole reason the two context managers exist: they are the smallest
wrapper that makes step 1 survivable in a task that is not part of a publish
transaction.

---

## 3. What the two helpers do — and why I still said "worth copying"

The contract:

```python
with editable_media_files(record):   # enable media files if needed, create bucket
    with unlock_media_files(record.media_files):
        ...                          # write / replace / delete the .txt
# bucket is back to the lock state it had before the block
```

An illustrative implementation of the inner one:

```python
@contextmanager
def unlock_media_files(files):
    """Unlock a file bucket for the duration of the block, then restore its state."""
    was_locked = files.bucket.locked      # remember, don't assume
    files.unlock()
    try:
        yield
    finally:
        if was_locked:                    # only re-lock what we unlocked
            files.lock()
```

Two real bugs it fixes, both present in the upstream `unlocked_bucket` above:

- **No `try`/`finally`.** An exception between `unlock()` and `lock()` skips the
  re-lock entirely.
- **No state restore.** It always locks at the end, even if the bucket was
  legitimately unlocked when the block started (a draft, or a record inside
  `_publish_edit`). Nested or re-entrant blocks then lock a bucket they do not
  own.

So the "worth copying" line in the comparison doc means: *if* we ever store text
in media files, do not copy upstream's helper verbatim — copy this one. It was
never a recommendation to adopt media files. **His complaint is precisely the
reason we did not.**

---

## 4. Why he is unhappy with it

Each point is a mechanism, not a taste.

**(a) The lock is global, not scoped.** Unlocking the bucket does not grant "this
worker may write this one key". It grants everyone everything: any request, any
task, any code path in the process can now create, replace or delete files in
that record's bucket. The window is as wide as the block, and everything the
block calls runs inside it — including the network round-trip to Docling if the
extraction happens inside the `with`.

**(b) The flag is persisted state.** `bucket.locked` is a column, not a context
variable. A `try`/`finally` protects against exceptions; it does not protect
against a worker killed after a commit taken inside the window, an early `return`
in a block that commits, or any `db.session.commit()` reached while the flag is
cleared. A crash at the wrong moment leaves a **published record with an unlocked
file bucket** — the invariant silently gone, with nothing in the database to say
it was ever there.

**(c) It is racy across processes.** The restore-previous-state trick is
re-entrant *within one process*; it cannot distinguish "unlocked by me" from
"unlocked by someone else". Two workers on the same record, or a worker plus a
user editing the record, interleave like this:

```
worker A: was_locked=True, unlock()          bucket.locked = False
worker B: was_locked=False (already unlocked), unlock()
worker A: writes .txt, lock()                bucket.locked = True
worker B: writes .txt                        -> BucketLockedError, task fails
```

The failure is intermittent, load-dependent, and looks like a Docling problem.
The reverse order is worse: B finishes and re-locks while A is still writing.

**(d) It changes the record, not just the store.** A media file is part of the
record document: the payload's `media_files` block holds `enabled`,
`default_preview` and `order` (the entries come from the bucket — the field is
declared `store=False`), and `FilesField.pre_commit` re-serializes that block on
every `record.commit()`. So writing a `.txt` is a **record write**, and it has to
be ordered against every other writer of that record. The sharpest case is the media-files draft. On publish:

```python
record_files.unlock()
...
record_files.sync(draft_files, delete_extras=True)
record_files.lock()
```

`sync(delete_extras=True)` deletes record files the draft does not have — by
design ("extra ObjectVersions in dest are deleted"). A `.txt` written after the
draft was copied and before its publish is removed by that publish; one written
inside the unlock window is deleted or duplicated depending on the interleaving.
The extraction task has no way to know any of that is about to happen.

**(e) It makes a cache into a permanent, versioned artefact.** Every extraction
creates `ObjectVersion` rows and file records, consumes bucket quota, shows up in
record payloads, exports, archival copies and "download all", and must be
excluded by hand from all of them. Text that can be regenerated in a minute is
now on the same footing as the author's PDF, with the same retention and the same
backup cost.

**(f) It requires privileged writes.** A Celery task writing into a published
record's files has to bypass the permission model (system identity) and go
through user-facing services. The blast radius of a bug is no longer "the search
index is stale" — it is "a published record's files were modified".

**(g) It is a design smell, and he knows it.** Needing a re-entrant,
exception-safe, state-restoring helper to *temporarily disable an invariant* is
the code telling you the store's semantics do not fit the data. Upstream gets
away with the same three lines because it performs them **inside the publish
transaction**, where it already owns the record write and no user can be editing
concurrently. A background worker has neither property. The helper does not
remove that mismatch; it only hides it.

---

## 5. What a sidecar is, and where it lives

A **sidecar** is a file that sits beside the file it describes and carries data
derived from it, named by adding a suffix to the original name. Subtitles
(`.srt`) beside a video, `.xmp` beside a JPEG, `.nfo` beside a release — same
idea. The record's PDF is untouched; the text extracted from it lives in a
separate file whose name is the PDF's name plus `.txt`:

```
AI.in.Sport.pdf   ->   AI.in.Sport.pdf.txt
```

"Beside" is the naming convention, not literal co-location. The PDF lives in the
record's bucket, managed by `invenio-files-rest`; the `.txt` lives on a **plain
filesystem directory owned by the application**, which is why nothing has to be
unlocked to write it.

### The root

One setting decides where the directory is:

```python
# invenio.cfg
RDM_FULLTEXT_TEXT_PATH = os.environ.get(
    "RDM_FULLTEXT_TEXT_PATH", "/opt/invenio/var/instance/fulltext"
)
```

A relative value is resolved against the Flask instance path
(`current_app.instance_path`), matching the other local stores in InvenioRDM; an
absolute value is used as is. In the Compose stack that absolute path is a named
volume, `fulltext_data`, mounted into every container that may touch it:

```yaml
worker:  volumes: [..., fulltext_data:/opt/invenio/var/instance/fulltext]
web-api: volumes: [..., fulltext_data:/opt/invenio/var/instance/fulltext]
web-ui:  volumes: [..., fulltext_data:/opt/invenio/var/instance/fulltext]
```

The worker writes; the web processes read, for example when a row is re-projected
into the index after an access change without re-running the extractor. If a
container does not mount the volume, the path exists in it but is empty — a
failure that looks like "the text disappeared", which is why the mount is part of
the design and not an operational detail.

### The layout under it

```
<root>/<record-id[:2]>/<record-id[2:4]>/<record-id>/<file-key>.txt
```

so the example above becomes

```
/opt/invenio/var/instance/fulltext/3f/2b/3f2b9c4e-8a1d-4f6b-9c07-2d5e8a1b4c60/AI.in.Sport.pdf.txt
```

Three choices in that path, each with a reason:

- **Sharded on the first four hex characters** of the record UUID. That keeps
  any one directory to a bounded number of entries, and the shard is derived
  from the id — no lookup is needed to find a file.
- **The record UUID, not the DOI/PID**, is the directory name. A new version of
  a record is a new UUID, so two versions cannot overwrite each other's text and
  nothing has to be resolved before writing.
- **The file key keeps its extension** (`AI.in.Sport.pdf.txt`), so the sidecar is
  identifiable by eye and by `find`. Nested keys become subdirectories:
  `figures/plot 1.png` → `figures/plot_1.png.txt`.

So a file's location is fully determined by `(record id, file key)` — the same
two values the database row already holds. Nothing is looked up to find it, and
the whole tree can be rebuilt from `rdm_fulltext_files`.

### The key is sanitised, then the write is atomic

The key comes from user input, so it is made safe before it becomes a path:

```python
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")
...
parts = [_safe_segment(part) for part in path.parts]
parts[-1] = f"{parts[-1]}.txt"
```

Anything outside `[A-Za-z0-9._-]` becomes `_`; leading dots are stripped, so a
key cannot turn into `.` or `..` or a hidden segment; segments longer than 240
bytes are truncated and given a 12-character SHA-256 suffix, so two long keys do
not collide. Absolute paths and `..` are rejected both when the path is built
(`_safe_key`) and again when it is resolved (`_resolve`), which also refuses any
resolved path that escapes the root. The check is deliberately duplicated: the
first is about correctness, the second is about not trusting a value read back
from the database.

The write itself does not expose a partial file:

```python
fd, temporary = tempfile.mkstemp(
    dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
)
...
os.fsync(handle.fileno())
os.chmod(temporary, 0o640)
os.replace(temporary, target)
```

The temporary file is created in the destination directory, so `os.replace` is a
rename within one filesystem and therefore atomic: a reader sees either the old
text or the new text, never a half-written one. A crash leaves a stray `.tmp`
file, not a truncated `.txt`.

### What the database and the index know

The database row does **not** contain the text. It contains the relative path:

```python
# rdm_fulltext_files (fulltext/models.py)
text_path = db.Column(db.String(1024), nullable=True)
```

beside `record_id`, `parent_id`, `record_pid`, `version_index`, `file_key`,
`file_id`, `status`, `error` and the extraction provenance in `extraction`. The
relative path is stored rather than the absolute one so the root can differ per
environment without a data migration. OpenSearch (`RDM_FULLTEXT_INDEX =
"fulltext-files"`) holds a **projection** of those rows: when a document is
indexed, the text is read from the sidecar
(`text_store.read(row.text_path)`) and never from PostgreSQL.

### What it is not

- **Not a record file.** No `ObjectVersion`, no bucket, no quota, no entry in
  `files.entries` / `media_files.entries` — so it cannot appear in the record
  payload, in "download all", in exports or in archival copies.
- **Not served by the record file endpoints.** There is no `/files/.../content`
  URL for it and no record permission check to get wrong.
- **Not managed by Invenio's file lifecycle.** Deleting a record file or a record
  must delete the sidecar, and that is our code (`delete()` plus
  `_prune_empty_dirs`, which removes the record directory once it is empty).

The trade is explicit: we own cleanup, and a bug that deletes the row but not
the file leaves an orphan on disk — a sweepable condition — whereas the
equivalent bug in the media-file design modifies a published record.

---

## 6. What we do instead

We never touch the record's bucket, so there is nothing to unlock:

| | Media file (his design) | Sidecar (ours) |
| --- | --- | --- |
| Where the text lives | `record.media_files` bucket | plain filesystem: `<root>/<id[:2]>/<id[2:4]>/<id>/<key>.txt` |
| Write needs | unlock + enable + create bucket | `mkstemp` + `os.replace` in our own directory |
| Shared mutable state | `bucket.locked`, `_media_files` in the record | none |
| Concurrent user edit | a media-files publish can delete the text (`delete_extras`) | unaffected |
| Crash mid-write | may leave the bucket unlocked | at most a half-written temp file, renamed atomically |
| Published record changes | yes (payload, quota, exports) | no |
| Who can write | system identity bypassing permissions | the worker's own directory |
| What we lose | — | record tooling sees the text; lifecycle cleanup is ours |

The extracted text is a **derived cache**, and it is stored like one: outside the
record, replaceable, disposable. That is the trade we made, and the lock dance is
the price of the alternative. If the mounted directory itself is the production
objection, §7 D fixes that without changing the design; if the text has to be
attached to the record, §7 A and B are the ways to get it there.

---

## 7. Can the media-file approach be made to work?

Yes — but not with a background job that unlocks a published record's bucket.
There are three ways to land the text in `record.media_files` without our code
ever calling `unlock()`, plus one way to keep it outside the record while fixing
what makes a sidecar unfit for production. The real question behind all four is
**when the text is produced**.

### Why it is hard: the text is born after publication

The store is immutable from the moment the record is published, and extraction
finishes after that moment. Every option below is a way of either moving
extraction *before* the publish, or accepting a second publish cycle after it.
There is no third possibility: something has to give — timing, immutability, or
where the text lives.

A useful fact: **RDM never adds a file to a published record directly.** Files
are added to a draft, and the draft's bucket becomes the record's bucket at
publish. The draft's media bucket is deliberately *not* locked — upstream says so
in `DraftMediaFilesComponent.edit`:

```python
# we copy always file objects and tear them down when publish
draft_files.copy(record_files)
# in the media files we don't lock the bucket
# - they can be simply edited from draft
```

That is the opening both supported options use.

### A. Extract in the draft, ship it with the publish

Hook the draft, not the record: when a file is uploaded to a draft, extract it
and write `<key>.txt` into the **draft's media bucket**. At publish,
`_publish_new` moves the draft bucket to the record and locks it; the text is
just one more file that becomes immutable at the same moment.

- **No `unlock()` anywhere.** Our code writes into an unlocked draft bucket that
  upstream expects to be writable.
- **No extra publish, no extra revision.** The text arrives with the user's own
  publish.
- **The hard limit is time.** Publish must wait for extraction, or the text is
  simply missing from the published record. Docling takes seconds to minutes per
  PDF, so blocking the user's publish is not acceptable. Option A covers the
  files whose extraction finishes before the user clicks publish — often the
  small ones, rarely the scanned PDFs that matter most.
- **The text becomes a record file**: it counts toward the media-files quota,
  appears in the bucket, and has to be excluded from "download all", exports and
  archival copies (a hidden `access` flag is not enough by itself).

### B. One media-files publish after the fact, through the service

For everything A misses (and for backfill), use the API that exists for exactly
this: the registered `record-media-files` records service and its `media-files` /
`draft-media-files` file services. The worker, as a system identity:

1. `edit(record)` — creates or undeletes the media-files draft and copies the
   record's media files into it (`draft_files.copy(record_files)` above).
2. uploads `<key>.txt` into the draft's media bucket.
3. `publish(draft)` — upstream runs `_publish_edit`, which does the
   unlock → sync → lock inside its own unit of work.

Our code holds no lock and never touches `bucket.locked`; the flip happens inside
upstream's publish, which is exactly the context Sebastian considers acceptable.

**This is not a new invention — and that is the point.** The dance is upstream's:
`_publish_edit` above, and `TilesProcessor.unlocked_bucket` in
`invenio_rdm_records/records/processors/tiles.py` (`files.unlock(); yield;
files.lock()`), merged upstream in 2024. So "upstream does it too" is true, and it
is the strongest objection to §4. What differs is not the three calls but where
they sit: upstream unlocks *inside a publish* — the record is being written by its
owner, under the publish's unit of work, and the window closes before the
transaction ends. A worker unlocks *outside* any publish, minutes later, on a
record users can edit. Same code, different contract: upstream's unlock is a
consequence of a publish; Sebastian's is a background mutation of a published
record. (Upstream's version is also not a model of safety — no `try`/`finally` in
either place, and `sync(delete_extras=True)` — which is why §7 C says never copy it
verbatim.)

Four constraints decide whether this is usable at CDS scale:

- **One draft per record, shared with users.** `Record.edit()` returns the
  *existing* draft (undeleted if soft-deleted), and publish deletes it. Publishing
  it on behalf of a worker would therefore publish — and then discard — whatever a
  curator had in progress. The task must check `record.has_draft` and **defer**
  (requeue with backoff) while a draft exists; it must never publish someone
  else's draft.
- **`delete_extras=True` is still in the path.** `sync(draft_files,
  delete_extras=True)` deletes record media files the draft does not have. Because
  `edit()` copies the record's files into the draft, the other texts survive — but
  a text written concurrently by another worker is deleted. Serialise per record
  (one worker at a time per `record_id`), regardless of the service.
- **Every publish is a full publish**: unit of work, record commit, reindex,
  audit-log entry, notifications. One per new file, plus one per record for
  backfill — a million publishes for a million records. Bounded and off the
  request path, but not free.
- **Each edit copies the whole media bucket.** `draft_files.copy(record_files)`
  duplicates the files (bytes included) into the draft bucket before the publish
  copies them back. For a record with a hundred media files this is a hundred
  copies per text written.

One thing B does *not* do: the media-files service registers only
`DraftMediaFilesComponent`, so publishing through it applies files only and
cannot overwrite metadata. Good for safety — and the reason it is tempting to
reach for a raw unlock instead.

### C. Hardened direct write (the fallback)

The minimum that makes it defensible, in order of importance:

1. **Keep the unlocked window to the write itself.** Extract to a temp file
   first, then `unlock → rename/put → lock`. Never hold the bucket open across a
   Docling call.
2. **`try`/`finally` with saved state**, as in the helper above — never copy
   upstream's `unlocked_bucket` verbatim.
3. **Never commit inside the window.** Stage everything, restore the lock, then
   commit.
4. **Serialise per record** — a row lock on the bucket (`SELECT … FOR UPDATE`) or
   a Redis/advisory lock keyed by `record_id` — so two workers cannot interleave.
5. **Re-check `is_latest` and the revision** immediately before writing, and skip
   the task if the record moved on.
6. **Verify the invariant after the fact**: a CLI check (`fulltext verify-locks`)
   that reports published records whose `files`/`media_files` bucket is unlocked.

Even with all six, the record is still mutated by a background job. That is why
the checklist is a fallback, not a plan.

### D. Keep it out of the record — but on production storage

If the objection to the sidecar is the mounted directory rather than "the text
must be a record file", this is a backend change, not a redesign.

What is wrong with a mounted directory in production, concretely: every container
and every host has to mount the same volume; `fsync`, `rename` and ownership
behave differently across NFS/EOS clients; the uwsgi uid and the worker uid have
to agree on permissions; nothing replicates it, backs it up or applies retention;
a million small files in one tree is an inode and `find` problem; and a container
started without the volume silently has an empty directory instead of an error.

What to do instead: keep the same `.txt` objects but put them behind a filesystem
abstraction the deployment already runs. `invenio-files-rest` speaks
`pyfilesystem2` (`FILES_REST_STORAGE_FACTORY = storage_factory` in `invenio.cfg`,
built on `pyfs_storage_factory`), and production already keeps record files on
EOS through that layer. `FulltextTextStore` would hold an
`fs.open_fs(RDM_FULLTEXT_TEXT_URL)` instead of a `Path` — `osfs:///eos/...`
locally, `s3://bucket/prefix` in the cloud — and `write`/`read`/`exists`/`delete`
become the corresponding `fs` calls.

What stays identical: the database row (`text_path` is already a relative key),
the index projection, no record mutation, no bucket lock, no quota, no publish.
What changes: atomicity is no longer free (S3 has no rename), so either write a
temporary key and replace it, or content-address the object
(`texts/<sha256>.txt`) and let the row point at it — a crash then leaves an
unreferenced object instead of a half-read file; one network round-trip per read
(indexing and re-projection); lifecycle rules replace `_prune_empty_dirs`; and the
text is still invisible to record tooling.

### The four options side by side

| | Where the text lives | Who flips `locked` | When it can run | What it costs |
| --- | --- | --- | --- | --- |
| **A** extract in draft | record media bucket | nobody | only before publish | extraction must beat the publish |
| **B** media-files publish | record media bucket | upstream, inside publish | after publish, only with no draft | one publish + one bucket copy per text |
| **C** hardened unlock | record media bucket | our code | anytime | fragile; needs a per-record lock |
| **D** object-storage sidecar | separate store | nobody | anytime | backend change; no record integration |

### What I would do

1. **If the text must be attached to the record** — downloadable with it,
   versioned with it — take **A + B**: extract in the draft so the text ships
   with the user's own publish, and for everything that did not finish in time do
   one media-files publish when `has_draft` is false, serialised per record. That
   is the only combination that ends with the text in `media_files` and never
   unlocks a published bucket from our code.
2. **If the requirement is durability, backup and scale** — and not record
   integration — take **D**. It keeps every property that made us choose the
   sidecar and removes the production objection, and it is the smallest change:
   one backend behind the existing `write`/`read`/`exists`/`delete` interface.
3. **C only as a last resort**, and only for backfill, off the request path, with
   the per-record lock and the verification command.

A and B are not exclusive and should not be chosen per record type: A is the
happy path for anything Docling finishes quickly, B is the safety net for the
large scanned PDFs, which are exactly the files users care about.

---

## 8. What to say to him

> "You're right, and that's why the text is not in the bucket. We keep it as a
> sidecar outside the record, so the extraction task never unlocks anything: no
> `bucket.locked` flip, no record JSON change, no privileged write into a
> published record. The only thing we share with the request path is a directory
> and a row we own. The unlock helper was on the 'if we ever adopt media files'
> list, not on the plan."

And if he asks how you *would* do it with media files, the answer is in §7: not
with a worker that unlocks a published bucket, but with **extraction in the draft
that the publish locks**, plus **one media-files publish through the service** for
whatever finished late — never a raw unlock.

If you want to be sure you decoded the meeting correctly, the one question that
settles it: *"When you said blocking/unblocking, did you mean
`record.media_files.unlock()` / `.lock()`?"* If he says yes, everything above
applies. If he meant something else (record-level revision locking, or task
serialisation), the same conclusion holds for a different reason — a background
job should not be mutating published record state to store a cache.
