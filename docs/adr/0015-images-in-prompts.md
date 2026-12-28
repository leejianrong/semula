# ADR-0015: Images in prompts are stored once by hash, shown to the answerer, and ignored when matching

- Status: Accepted (2026-12-29, request from the Kilat computer-use agent; cards SEM-168 to SEM-175)
- Date: 2026-12-29
- Deciders: Jian (owner)
- Builds on: [ADR-0002](0002-record-mode-park-and-answer-queue.md), [ADR-0003](0003-tiered-matching-safe-by-default.md), [ADR-0011](0011-workspace-tenancy-and-per-project-mode.md)

## Context

A computer-use agent sends one screenshot per step as an `image_url` part (a `data:` URL) in a `chat/completions` message. Today `canonical._content` turns every non-text part into a placeholder such as `[image_url]`. That has two effects. Matching ignores image bytes, which suits screenshots that never repeat exactly, but nothing guarantees or documents it. And the answering agent cannot see the image, because the bytes are gone before the call is parked, so record mode is blind for any vision workload.

Screenshots can show secrets, and pixels cannot be redacted the way text can (ADR-0007). So the design is mostly about what to keep, for how long, and who can fetch it.

## Decision

**Matching ignores images by default.** A project setting `image_match` (an ordinary project setting, exported, and a matching setting, so changing it re-keys the project) is `ignore` (default) or `exact`. Each message keeps one short key per image part in an `images` list beside its text: the hash of the part's URL as sent (no pixels, no decoding, and the same whether the bytes were stored or not). In `ignore` the list never enters a fingerprint, so every fingerprint is exactly what it was before images were keyed and no recording is orphaned (a test pins one). In `exact` the keys join the exact and normalised fingerprints and the shape, so a lexical or embedding near-match with other images is reviewed, not served. A recording made before keys existed has none, so it matches only in `ignore`. A perceptual-hash tier is out of scope; the setting leaves room for it.

**One blob store, a table.** Bytes go in `image_blob(workspace_id, sha256, media_type, size, data, created_at, last_used_at)`, primary key `(workspace_id, sha256)`, with Postgres row-level security like the other tenant tables. A table, not files on disk, because the nightly backup and `copydb` already move the database, replicas share it, and a disk path would need its own backup and its own tenancy rules. Dedupe is per workspace on purpose: a global store would let one tenant learn that another holds a given image. Rows that refer to an image (a parked call, a log row) keep the hash, media type, size and position, never the bytes. The call log keeps only the count and hashes.

**Only `data:` URLs are stored.** An `http(s)` image URL is recorded as text and never fetched: fetching it would make the server an SSRF client.

**What is stored and for how long.** An image is stored when a call parks, because that is when someone has to see it. Entries do not keep images: they match on text and answer from the recording. A blob is deleted `image_retention_days` (server setting, default 7) after it was last used by a pending call, the review queue or the dashboard, by the existing pruning pass. Opt-out at two levels: `SEMULA_IMAGES=off` (server) and a project setting `store_images` (default on). With storage off the call still parks with the hashes and media types, and the answerer is told the images were not kept.

**Limits.** `SEMULA_IMAGE_MAX_COUNT` (default 10 per request), `SEMULA_IMAGE_MAX_BYTES` (default 5 MiB each, decoded) and `SEMULA_IMAGE_MAX_REQUEST_BYTES` (default 20 MiB in all). Over a limit the request fails with 413 `semula_image_limit` naming the limit. A malformed `data:` URL fails 400 before anything is stored.

**What the answerer sees.** A parked call's detail lists its images as `{hash, media_type, size, message, part, url}`. REST serves the bytes at `GET /api/v1/images/{sha256}` behind the usual auth, scoped to the workspace (a hash from another workspace is 404). MCP `get_pending` and `claim_next` return the images as image content blocks after the structured result; `wait_for_pending` and the list views carry the metadata only (a list of parked calls would otherwise carry every screenshot), so an agent that waits then reads the call it will answer. The CLI's `semula show <id> --save-images DIR` writes the files and `--json` carries the refs. The dashboard Pending screen shows thumbnails; stored text and images never run as markup, and the image route sends `Content-Type` from the checked media type with `X-Content-Type-Options: nosniff`.

**Export and import.** An export never has image bytes: entries keep none (they match on text and answer from the recording), so a bundle carries only each message's short image keys. There is no `--include-images`; there is nothing to include. Import applies no image rules because a bundle has no images. One conversation exports alone with `--conversation <call id>`.

**Multi-turn loops.** Prior assistant turns are text, so they are already part of the key. Each turn's new screenshot is ignored in the default mode, so a recorded sequence replays turn by turn. SEM-173 proves it and adds an ordered export of one conversation.

## Alternatives considered

| Option | Why not |
|--------|---------|
| Keep inline base64 in the stored request | Bloats the database, the log and every export, and puts secrets in the places that are hardest to purge. |
| Files on disk, content-addressed | Misses the database backup and the tenancy rules, and breaks with more than one replica. |
| Global dedupe across workspaces | A cross-tenant existence oracle for any image. |
| Match on image hash by default | Screenshots never repeat exactly, so every call would miss. |
| Fetch `http` image URLs and store them | SSRF, and a record of whatever the URL served that day. |
| Store images for every entry forever | Retention of screenshots no one will look at again; text matching does not need them. |

## Consequences

Kilat's record mode works: the answering agent sees the screenshot. Costs: a table and an Alembic revision, a retention sweep, image blocks in MCP (larger responses to the answerer), and a privacy default that operators must know about (images are kept for 7 days unless switched off). Screenshots in a pending call can contain secrets; the opt-out and the short retention are the mitigation, not redaction. Work is split across SEM-169 to SEM-175.
