# LANStream plugin API design

An external script or service connects to LANStream's versioned API. The first
implementation supports catalog sync and whole-library refresh, including
manually saved title, performer, and studio metadata. Media access and
reviewable plugin suggestions are planned additions.

## Connect a plugin

Run the credential tool from the source checkout on the LANStream host. Point
it to the same local cache directory the server uses. Specify an absolute
library path from the intended profile. Repeat `--library` to grant multiple
libraries. Add `--allow-refresh` when the plugin needs to request scans.

```powershell
python plugin_catalog.py --cache-dir 'C:\LANStream-Enhanced\cache' issue 'Metadata worker' --library '\\NAS\Movies' --allow-refresh
```

Enter the configured profile password at the prompt. Use an empty entry for a
passwordless setup with no configured password. Copy the bearer token to your
worker's local secret storage. The command shows the token once and displays
its ID for revocation. Changing the profile password requires issuing a new
token for that profile.

```powershell
python plugin_catalog.py --cache-dir 'C:\LANStream-Enhanced\cache' revoke '<token-id>'
```

The API accepts direct loopback HTTP and HTTPS as observed by LANStream. This
example assumes the worker reads its token from `LANSTREAM_PLUGIN_TOKEN` and
runs on the LANStream host or through an SSH tunnel.

```powershell
$headers = @{ Authorization = "Bearer $env:LANSTREAM_PLUGIN_TOKEN" }
$base = 'http://127.0.0.1:8061/api/plugins/v1'
Invoke-RestMethod -Uri "$base/libraries" -Headers $headers
$page = Invoke-RestMethod -Uri "$base/files?kind=video" -Headers $headers
```

Keep the first page's `change_cursor`. While `next_cursor` is present, call
`/files?cursor=<next_cursor>` and save the returned `files`. Then call
`/changes?cursor=<change_cursor>`. URL-encode cursors when adding them to a
query string. Apply each `upsert` by the ID in its `file` object and each
`remove` by its `id`. Save the response's `next_cursor` after applying the page.
Fetch the next page immediately when `has_more` is true. Use a polling interval
when caught up. HTTP 409 with `resync_required` means to start a new full sync.

## Runtime and run modes

Use a versioned API with external processes. A plugin can run on the LANStream
machine or another trusted machine and can use its own language, dependencies,
and hardware. In-process Python extensions would share LANStream's process
permissions and failure modes. The HTTP boundary lets a worker restart or be
disabled independently.

- **On demand.** A user selects a video. The operator's script receives the
  corresponding file ID and revision, reads the catalog record, optionally reads
  the video, and returns suggestions.
- **Batch.** A worker builds a local index of one or more allowed libraries,
  then uses catalog changes to keep it current. It processes new or changed
  video revisions with bounded concurrency and resumes from its last checkpoint.

Both modes use the same endpoints. Start with a small external example that takes
a file ID and revision and submits mock title and performer credits. Add a
browser trigger and a batch worker once that loop is verified.

## Access

An operator enables plugin access and issues each plugin a revocable bearer token.
Bind it to a configured access profile, an explicit subset of its library roots,
and individual permissions for catalog reads, catalog refresh requests, media
reads, and metadata suggestions. Store a token verifier and show the secret at
creation. Keep the token in the worker's configuration and out of query strings
and logs.

Use the same root and exclusion checks as the browser. Recheck current access on
each request, including requests by opaque IDs. Before serving bytes or receiving
a suggestion, revalidate the live path and revision. Require TLS for non-loopback
connections. Browser login cookies and plugin tokens should be handled by their
respective authentication paths.

Catalog responses contain library-relative paths and opaque identifiers. Media
access is opt-in per plugin, so a filename or catalog-only integration can run
without video access. Access to filesystem writes, Trash, rename, server
configuration, and playback control is outside the proposed plugin permission set.

## Catalog indexing and refresh

LANStream owns the library database. A plugin can build its own index from the
catalog API, including file IDs, file revisions, relative paths, tags, and
manually entered video metadata. Video records include a `metadata` object
with `title`, `performers` (a list of names), and `studio`. Catalog access is
enough to index those fields.

1. Start a full sync. The first catalog page provides a change cursor from
   before the listing began. Follow the paging cursor in stable file ID order
   until the listing is complete, then apply changes since the starting cursor
   to catch updates that happened while paging.
2. Poll for changes. An upsert adds or updates a file record by ID. A removal
   tells the plugin to drop that ID from its index. A rename within the allowed
   scope updates the record, and a move out of scope produces a removal. Tag or
   saved metadata changes update the index without triggering video analysis
   again. The plugin queues analysis by file ID and video revision.
3. Save the cursor after applying each page. A worker can replay a page after
   interruption. Bind cursors to the plugin, effective access scope, and
   catalog filters. If the cursor expires or the allowed roots or exclusions
   change, rebuild the local index from a new full sync. Discard records from
   the old scope before serving results again.

Project changes into the plugin's allowed scope. Return current file details
only when the plugin can see the file. For a removal, return only the ID of a
record previously visible in that scope. An offline share or incomplete scan
keeps its last known catalog until a successful scan or a confirmed LANStream
file operation establishes a change.

Windows scans use the folder spelling reported by the filesystem. If an older
index contains two spellings for the same folder, refreshing its parent removes
the obsolete records and sends removal events for their IDs. Files cached by
older versions without identity information receive a new revision the first
time a scan verifies them. Workers should process that revision once.

If a plugin has refresh permission, it can ask LANStream to index an authorized
library. LANStream queues the request on its existing background indexer or
reuses the crawl already in flight for that library and profile. The returned
job ID identifies that library's current crawl for status polling. The queue
respects paused libraries and the server's scan limits. As the indexer publishes
changes, they appear in the same change feed. Scoped subtree refresh is a planned
addition.

## Catalog endpoints

All paths below use the `/api/plugins/v1` prefix.

| Request | Purpose |
| --- | --- |
| `GET /libraries` | List authorized library IDs and indexing status. |
| `GET /files?library=…&kind=video&cursor=…` | List a bounded page of visible indexed files. The first page also provides the starting change cursor for a full sync. |
| `GET /changes?cursor=…` | Return scoped upserts and removals with the next change cursor. An expired cursor or changed access scope requires a full sync. |
| `POST /index/refresh` | Send a JSON object with a `library` ID. Queue or reuse an authorized library refresh and return its job ID. |
| `GET /index/jobs/{id}` | Check the state of a refresh job the plugin is authorized to read. |
| `GET /files/{id}` | Read a single authorized catalog record. |

`/files` and `/changes` default to 100 records per page and accept `limit` from
1 to 200. Cursors expire after seven days and can also fall behind the retained
change history. Catalog records may be stale while indexing is in progress or
a library is offline. Call `/libraries` to inspect discovery status.

## Planned enrichment endpoints

| Request | Purpose |
| --- | --- |
| `GET /files/{id}/content?revision=…` | Read original bytes with HTTP byte ranges when the token has media access. |
| `PUT /files/{id}/suggestions/{submission_id}` | Save an idempotent suggestion for the given file revision. The submission ID is scoped to the plugin and file. |

A suggestion would send the following fields.

```json
{
  "revision": "opaque-file-revision",
  "title": "Example Film",
  "performers": [{"name": "Example Performer", "role": "Lead"}]
}
```

The server derives the source plugin from the token. Reject stale submissions
with HTTP 409 and require a fresh catalog read before retry. Reusing a submission
ID with an identical payload returns the prior result. Reusing it for a
different payload returns 409. Validate text lengths, array lengths, field types,
and request size before storing data. Workers page and back off on temporary
failures. They keep any progress marker locally.

## File identity and persisted metadata

Each catalog record has a persistent opaque ID within its library. App-managed
renames and Trash restores retain the ID. Overlapping library roots can expose
the same file under separate IDs, and external moves can appear as a removal
and an addition. The revision represents the observed version of the file.
The indexer uses filesystem metadata to distinguish edits and replacements.
Replacing bytes while preserving every identity and timestamp reported by the
filesystem can escape detection.

Store accepted title and performer credits in durable SQLite tables keyed by
file ID. Keep performer credits as individual names with optional roles. Store
pending suggestions separately with their file revision, plugin identity,
submission ID, and timestamps. Manual edits and accepted suggestions produce
approved metadata. Accepting a suggestion requires a deliberate action by a
user with file access and a check that the suggestion still matches the current
revision. Display metadata beside the filename and make the approved title and
performer names searchable within the existing library scope.

## Implementation order

1. Implemented the file ID and revision mapping, credential provisioning, and an
   authorized catalog with full and incremental sync. Verify paging during
   updates, exclusions, revoked tokens, renames, removals, and cursor recovery.
2. Implemented whole-library refresh requests through the existing indexer. Verify request
   deduplication, paused libraries, and that failed scans preserve records.
3. Add scoped byte-range reads, durable suggestion storage, and the example
   script. Verify that missing media permission, stale revisions, and
   duplicate submissions produce the expected responses.
4. Add suggestion review to the video details editor. Verify
   persistence, searchable title and performer credits, and that recurring
   suggestions leave the approved metadata intact.
