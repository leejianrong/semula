# How to record and replay prompts that contain images

This guide shows you how to use semula as the model for an agent that sends screenshots, such as a computer-use agent. Use it when your app puts `image_url` parts in its messages. Replay works with no setup; this is what to know when you record.

An image is sent as a `data:` URL in a message part:

```json
{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBOR..."}}
```

## Let the answering agent see it

In record mode a call with images parks like any other. The agent reads it with `get_pending` (or `claim_next`) and each kept image arrives after the result as an image block, so a model that can see reads the screenshot. A person can do the same from the CLI or the dashboard:

```bash
semula show <id> --save-images ./shots     # writes m0-p1-<hash>.png and prints the paths with --json
```

The dashboard's Pending screen shows the images under the messages. Over REST, each call lists its `images` and `GET /api/v1/images/{sha256}` serves the bytes (a `record` token or a signed-in viewer).

`wait_for_pending` lists the calls with their image metadata only. Read the call you will answer with `get_pending`.

## What an image counts for when matching

By default nothing. A screenshot never repeats exactly, so the words decide: the same words with a new screenshot replay the recorded answer. Turn on exact matching for a project that must tell screens apart:

```bash
semula project settings game --set '{"image_match": "exact"}'
```

With `exact`, the same text with a different image misses, and so does a close match found by word overlap or meaning. Changing it re-keys the project. Recordings made before images were keyed have no image keys and match only in `ignore`.

A loop that sends its whole history each turn (earlier screenshots and the actions it took) replays in order. To commit one run, export its conversation:

```bash
semula conversations --project game --log     # find a call id of the run
semula export game --dir recordings/run-1 --conversation <call id>
```

## What is kept, and for how long

- Only `data:` URLs are read. An `http(s)` image URL is recorded as text and never fetched.
- The bytes of a parked call's images are kept per workspace by hash, for `SEMULA_IMAGE_RETENTION_DAYS` (default 7) after they were last used. Entries keep no images, and an export has none, only a short key per image.
- Screenshots can show secrets, and pixels cannot be redacted. To keep none, set `SEMULA_IMAGES=off` for the server or `{"store_images": false}` for one project. The call still parks, with each image's hash, and the answer is up to the agent without the picture.
- Limits: `SEMULA_IMAGE_MAX_BYTES` (5 MiB each), `SEMULA_IMAGE_MAX_COUNT` (10 per request) and `SEMULA_IMAGE_MAX_REQUEST_BYTES` (20 MiB in all). Over a limit the request fails with 413 `semula_image_limit` and says which.

## Related

- [Configuration](../reference/configuration.md) lists the settings.
- [Errors](../reference/errors.md) explains `semula_image_limit` and `semula_bad_image`.
