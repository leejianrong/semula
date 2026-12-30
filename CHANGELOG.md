# Changelog

All notable changes to semula are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). semula is 0.x: a minor release may change
behaviour, and each such change is listed under "Changed". Recordings made with one release
open in the next; the database upgrades itself on start and cannot be downgraded.

## [Unreleased]

## [0.9.0] - 2026-12-30

### Added

- Prompts with images. A call whose messages carry `image_url` parts with `data:` URLs now parks with its images stored once per workspace by hash (kept 7 days after last use; `SEMULA_IMAGES=off` or the project setting `store_images` turns it off). `http(s)` image URLs are never fetched. Migration 0025 adds the `image_blob` table (SEM-168, SEM-169; ADR-0015).
- The answerer sees them: a parked call lists its images, `GET /api/v1/images/{sha256}` serves the bytes (record-scope token), MCP `get_pending` and `claim_next` return image blocks, `semula show <id> --save-images DIR` saves them, and the dashboard Pending screen shows them (SEM-170, SEM-171).
- A per-project `image_match` setting, `ignore` (default) or `exact` (the image hashes join the fingerprint, so a different screenshot is a miss). Changing it re-keys the project (SEM-172).
- Multi-turn screenshot loops record once and replay in order. `semula export <project> --dir D --conversation <call id>` (and `?conversation=` on the export route) exports one conversation in turn order (SEM-173).
- Limits, each a 413 that names it: `SEMULA_IMAGE_MAX_BYTES` (5 MiB an image), `SEMULA_IMAGE_MAX_COUNT` (10 a request), `SEMULA_IMAGE_MAX_REQUEST_BYTES` (20 MiB in all). A malformed `data:` URL is a 400 (SEM-174, SEM-175).
- A guide page, *Prompts with images*.

### Changed

- With `image_match=ignore`, fingerprints are byte-for-byte what they were, so existing recordings still match. Exports carry only short image keys, never image bytes.

## [0.8.0] - 2026-12-21

### Added

- `semula run -- <command>`: starts a throwaway server on a free port (no Docker), runs the command with `OPENAI_BASE_URL` (and `SEMULA_URL`, plus any `--env NAME`) pointing at it, prints the miss report and stops. `--mode replay` (default) answers from recordings, `strict` also exits 1 on a miss the command ignored, `record` parks a miss for an agent. `--store DIR` keeps recordings between runs; `--project` aims the calls at one project. The exit code is the command's own (SEM-105).
- A pytest plugin, loaded when semula is installed: the `semula` fixture starts a throwaway server, sets `OPENAI_BASE_URL`, and errors the test on any call with no recorded answer, naming each call and its nearest entry. `--semula-store` or `semula_store` keeps recordings, `--semula-record` records, `@pytest.mark.semula_allow_misses` allows misses in one test.
- `integrations/vitest/semula.mjs`, a dependency-free Node helper (`startSemula`, `assertNoMisses`) that does the same for vitest and other Node runners (SEM-107).
- `scripts/loadtest.py`, a load generator for any semula URL (hits, held calls, and whether one tenant's flood slows another), and `docs/guide/operate.md` with what it measured: about 600 replay hits a second per core, cheap parked calls, and tenants isolated under the default quotas (SEM-121).

### Changed

- The droplet compose files cap a workspace at 10 active tokens (`SEMULA_QUOTA_TOKENS`, change it in `.env`). The server's own hosted default is still 50.
- A request with a token already in the cache is authenticated on the event loop instead of in the thread pool, which trims about a millisecond from replay hits under load.

## [0.7.0] - 2026-11-24

### Added

- `semula check` and `GET /api/v1/check`: the miss report for a run. It lists every call that had no recorded answer, with a preview of the prompt and the nearest recorded entry and its score, and exits 1 if there is any miss, so a test or CI step can fail on it. `--since` sets where the run began (default: where `max_misses` last began). Replay mode already refuses a miss, so it is the strict mode. Migration 0024 adds the nearest entry to the call log (SEM-104).

### Changed

- The project switcher and the Replay or Record control show on a project's screens only. Members, tokens, audit and usage belong to the workspace, so they no longer carry a mode that is one slip from changing a project (SEM-148).
- Errors on the dashboard's forms say what went wrong and how to fix it, and nothing else: the error code (`invalid_email`) and the `(at email)` tail are gone from the sentence (the API's error body keeps them). A refusal about a field (the invitation email, a token's name, scope or project) shows under that field in the error colour, through indah's `error=`; one that belongs to no field is an error-coloured line, and takes no room when there is nothing to say. The last-admin refusals now say to make someone else an admin first (SEM-149).
- The sidebar's account block is quieter: your name and role in the workspace on one line above the navigation, and Sign out as a plain text link at the foot of the rail instead of the largest control in it. The page for someone who belongs to no workspace (or only to a suspended one) is now one of the site's own pages, with the same card, wordmark and footer as sign-in, the terms and the 404, and still has a Sign out (SEM-150).
- Remove (a member) and Revoke (an invitation or a token) in the Members and Tokens tables are indah's danger button, like Reject and Delete, so the ways to throw something away read the same on every screen. They keep the 44 px target on a phone (SEM-152).
- Some error messages from the service now say what to do, not only what went wrong, in the REST and MCP bodies, the CLI and the dashboard alike: a role refusal (`This needs the editor role; you are a viewer.`) adds `Ask an admin of this workspace for the editor role.`; a tool call with no tools offered says to write a plain answer or have the app send the tool; a scope refusal says to use a token with the needed scope; "Tokens cannot manage tokens" points to the operator's CLI or a signed-in admin; a project-bound token that cannot create projects is told to use an unbound token. The codes and the first sentence are unchanged (SEM-154).

### Fixed

- On the Pending screen, Send answer stays disabled until the server holds the text you typed. The editor's text and the click travel as separate requests with no order between them, so a quick click could be answered "Write an answer first." beside text the page showed (SEM-151).

## [0.6.0] - 2026-11-05

### Changed

- The dashboard runs on indah 0.13 (was 0.11). Nothing on screen changes yet; it brings the font files and font slots, the danger button, the newest-first table and the quiet connection status that the next dashboard changes use.

### Added

- Dashboard keyboard use: a "Skip to content" link is the first Tab stop and moves focus into the page; the navigation links take the same 2 px accent ring as every button and input (they were the browser's thin default) and show the Review and Pending counts as indah's own badge, which hides at zero; `g` then `l`, `e`, `p` or `r` goes to the log, entries, pending or review, `A` and `R` approve or reject the selected near miss, and `?` lists them. The sidebar and the Review screen say so (SEM-137).

### Changed

- The dashboard on a phone (under 560 px): every button, field, menu and switch is at least 44 px; tables become cards, each value labelled with its column and the row actions wrapping inside the card instead of being cut off; the project switcher and the Replay or Record control take the full width; the entry editor no longer scrolls sideways (the long id wraps); and a review diff opens unified, with whole words, though Split is one tap away. It is a stylesheet and a small script served by the dashboard itself until indah has its own support (IND-257, IND-258, IND-259; SEM-136). Desktop layout is unchanged.
- The dashboard's connection status is silent while connected (the always-on "live" line is gone). When the connection is lost it appears in the top bar beside the theme switch, a red dot and "reconnecting…" (SEM-139, indah `quiet_status`).
- The live log shows the newest call at the top (indah's `newest_first`; a new call lands at the top and the view stays there). Reject, Delete entry and Delete workspace are indah's red-outlined danger button instead of a ghost button, so the ways to throw something away look different from the safe ones (SEM-141).
- The dashboard uses the design's type faces: Hanken Grotesk for text, Bricolage Grotesque for headings, IBM Plex Mono for data (it was IBM Plex Sans for text). Hanken Grotesk is a 35 KB Latin file under SIL OFL 1.1 shipped in the package (`src/semula/dashboard/fonts/`, licence beside it) and served from the dashboard's own origin; the other two were already inside indah's page. No font is fetched from another host and the content security policy is unchanged (SEM-135).
- The page for a signed-in person with no workspace, and the one for a suspended workspace, have a **Sign out** button. *Delete workspace* on the Usage screen is a ghost button, off until the workspace id is typed back (the service still refuses a wrong id). The review of the hosted screens (members, tokens, audit, usage, new entry, sign-up, device approval) is in `docs/design/screens-review-2.md` (SEM-138).

## [0.5.1] - 2026-11-05

### Changed

- The live log's *When* column reads "just now", "12s ago", "3m ago" and a date for older calls, with the exact time on hover. Every call ends as Hit, Miss, Error or Parked (a recorded or forwarded call is a Hit, a dry run a Miss, a timed-out wait an Error; what kind of hit moves to the *Matched by* column, which now draws the five tiers as dots with the answering one ringed). The empty detail pane says "Select a call to see which tier answered it." and the median no longer breaks across two lines on a phone (SEM-134). Newest-first order waits for indah's `newest_first` (IND-254), now in use (SEM-141).

- Each dashboard view has one filled button. Reject, Delete, Reload, Pin, Previous, Next, Cancel and Sign out are ghost buttons, and Delete entry sits apart from Save. Approve, Reject, Send answer and Open the entry are disabled until there is something selected (or found) to act on, and the empty panels say what to select. "Back to entries" is a link. The entry editor shows the answer once (read-only viewers still get the Answers card). Previous and Next are disabled at the ends of the list (SEM-133).
- The dashboard puts the project's mode in the top bar next to the project switcher, as a labelled **Replay | Record** control (Record in red), instead of a switch under the navigation; people who may not edit see it as plain text. The log's **Live** switch became a **Pause / Resume** button beside the **Show** filter, with the state in words (Live, or Paused and how many new calls it holds). The token form's project menu is now "Limit to project", so the top bar's "Project" is the only one by that name. Nothing else about the mode or the stream changed (SEM-132).
- The pages a hosted server serves itself (sign-in, sign-up, invitations, the CLI approval, the terms, the rate-limit page) share one styled page: the mark, a card, light and dark by your system setting, 44 px controls and a readable terms page. A browser that asks for a missing page on a hosted server now gets the same page with a 404 status instead of JSON; API clients still get JSON. Nothing is loaded from outside and the policy is unchanged.

### Fixed

- The droplet compose files hand `SEMULA_ABUSE_CONTACT` and `SEMULA_SIGNUP` to the app. Setting them in `.env` did nothing before, so the sign-in page and terms could not show an abuse address and open signup could not be turned on.
- `deploy/droplet/deploy.sh` pulls with `--ignore-buildable` and starts with `--build`, so a stack that includes the backup overlay (built from the checkout) deploys instead of failing on a pull.

## [0.5.0] - 2026-11-02

### Fixed

- The live log was 7 px wider than a phone; its five stats now sit in two rows. On the log, pending, review and entries screens a row can now be chosen with the keyboard (arrow keys, then Enter), and the pending answer box says that Ctrl-S sends and Ctrl-M then Tab leaves it.

### Changed

- The dashboard runs on indah 0.11 (was 0.4). A tab's session id now travels in a per-tab cookie instead of the stream URL, so it stays out of access and proxy logs; a malformed route in the address no longer errors; the page's image policy lists no map host (semula has no map).

### Added

- `deploy/droplet/deploy.sh`, `.github/actions/deploy` and `.github/workflows/deploy.yml`: a release deploys to the droplet after you approve the `production` environment, over an SSH key locked to the script, and puts the previous version back if the new one is not healthy. *Actions > Deploy* redeploys or rolls back any released version.
- `scripts/backup.py` backs up and restores the database, SQLite or Postgres, by `SEMULA_DATABASE_URL`: SQLite through its online backup API with an integrity check (a copied file would miss the write-ahead log), Postgres through `pg_dump`. Optional AES-256 encryption, upload to any S3-compatible bucket (a DigitalOcean Space), 14-day retention, an alert ping and a `check` for a missed backup. `deploy/droplet/backup` runs it daily beside either compose file, and `scripts/smoke_backup.sh` is the restore drill.
- `semula admin copy-to --database-url ...`: copy a whole SQLite deployment (every table, with ids and token hashes unchanged, so tokens and sign-ins keep working) into an empty Postgres database in one transaction. It refuses a non-empty target, checks every table's row count, and rebuilds the search index and quota counters. Steps in the hosted guide.
- `deploy/droplet/compose.sqlite.yaml`: the hosted stack on SQLite for a 1 GB droplet (no Postgres container, one app process, a `data` volume). `make droplet-smoke VARIANT=sqlite` and the CI `droplet` job check both variants, including 40 simultaneous writes and a restart.
- `semula mcp-config`: prints (or with `--install claude|codex` runs) the line that connects an agent client to the hosted MCP for the login `semula login` stored. It names the stdio proxy `semula mcp`, which reads the stored token, so the token is in no command or config file. `--client json` prints an `mcpServers` block; `--http` prints the HTTP form that reads `$SEMULA_API_KEY`. The hosted guide shows the path from an invite code to a first replay.
- Open signup: `SEMULA_SIGNUP=open` lets any signed-in person (the provider verified their email) make a workspace of their own, once each, within `SEMULA_SIGNUP_PER_ADDRESS` (3) and `SEMULA_SIGNUP_PER_DAY` (100) a day, counted in the database. The default is still invite codes only, and invite codes keep working. A person with a suspended workspace cannot make a new one.
- `semula admin workspace-suspend` and `workspace-resume`: refuse a workspace's tokens and sign-ins with a clear `workspace_suspended` answer on every surface while its data stays, audited. `/terms` serves a terms and acceptable-use page when hosted, and `SEMULA_ABUSE_CONTACT` puts an abuse address on it and on the sign-in page.
- `semula login`, `whoami` and `logout`: sign the CLI in to a hosted server by approving a short code in a browser (a device flow). The token is bound to the workspace the approving person is in, never more than their role allows, optionally to one project, and is stored mode 0600; after login every command uses it without flags. Codes last ten minutes and work once.
- Invite codes for signing up: `semula admin signup-code-create` (and `-list`, `-revoke`) makes a code; a person who has signed in enters it at `/auth/signup` and gets a workspace of their own, as its admin. A code works for a set number of people, once each, for a set time, and says the same thing whatever is wrong with it. `SEMULA_SIGNUP` (`code`) is the setting a later open signup would change. Migration 0020 adds two tables.
- A hosted server limits the sign-in routes per client address (`SEMULA_AUTH_RATE`, 30 a minute) and the dashboard per address and per person (`SEMULA_UI_STREAMS_PER_ADDRESS`, `SEMULA_UI_TABS_PER_PERSON`, `SEMULA_UI_SESSIONS`), and passes indah's per-address rates on the dashboard's event, stream and upload routes. The dashboard had none of these before.

## [0.4.1] - 2026-10-31

A patch for running semula as a public hosted service: a proxy-aware client address, a compose
project for one machine, and the fixes and headers from a security review of the dashboard. A
local server is unchanged apart from the two items under "Changed".

### Added

- `deploy/droplet`: the hosted server on one machine as a compose project: Caddy with automatic TLS and HSTS, semula on the hosted image, Postgres with a separate owner and app role (so row-level security applies), a migrate step before the app, a daily workspace purge and an `admin` service for operator commands. Only ports 80 and 443 are published. `make droplet-smoke` runs the whole stack and checks it.
- `SEMULA_TRUSTED_PROXIES`: behind a reverse proxy, the failed-token limit, a token's last-used network and the audit log use the real client from `X-Forwarded-For` instead of the proxy's address, believed only from the proxies you name.

### Fixed

- A malformed or unknown project in a dashboard address no longer gives a 500 or an error, with the text typed, in the server log: it opens the default project.
- A signed-in person's display name is shown as plain text. It was markdown, so a link in it was live in their own sidebar.
- A sign-in provider that is down no longer gives a bare 500: the person gets a page that says so (502).

### Security

- The sign-in and invitation pages send a strict content security policy (no script), refuse to be framed, are not cached and set `Permissions-Policy`. Every API response carries `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.
- A hosted server keeps the sign-in `code` and `state`, the dashboard stream's session id and an invitation token out of uvicorn's access log; `deploy/droplet` does the same for Caddy's and adds `Permissions-Policy`, `Cross-Origin-Opener-Policy` and `Cross-Origin-Resource-Policy`.
- `make test-browser` (a CI job, Chromium and Firefox) opens every dashboard screen with attacker text in every field a person or an app controls and fails if any of it runs, builds an element, or links off-site. The evaluation is the amendment to ADR-0012.

### Changed

- A hosted server no longer prints the "no SEMULA_API_KEY" warning when it listens beyond loopback: tokens protect it.
- `semula serve` no longer lets uvicorn rewrite the client address from `X-Forwarded-For` for a peer on loopback. Set `SEMULA_TRUSTED_PROXIES` if a proxy on the same host should be believed.

## [0.4.0] - 2026-10-27

This release is for answering at scale: a ceiling on runaway misses, a way to read what an answer
must look like, several workers sharing one queue, long games read as conversations, and an
answerer that runs your command once per parked call. Everything new is off by default or only
adds fields, so nothing changes for anyone who does not use it.

**Before you upgrade, back up your data** (see [Upgrade and back up](docs/guide/upgrade-and-backup.md)).
Migration 0019 runs on start; it adds two nullable columns to `pending` and cannot be undone by
installing 0.3.0 again.

### Changed

- A parked call in `GET /api/v1/pending` gains `claimed_by`, `claimed_until` and `conversation`;
  `GET /api/v1/pending/{id}` (and `semula show`, MCP `get_pending`) gains `shape` and a fuller
  `conversation`. Nothing was removed. A project's settings gain `max_misses`, `misses_since` and
  `answerer`; none is exported.

### Added

- The answerer hook (ADR-0014): set `SEMULA_ANSWERER_COMMAND` (a JSON argv, for example `claude -p ...`) or `SEMULA_ANSWERER_URL`, then turn on the project setting `answerer`. Each parked call is answered by one fresh process (or one webhook POST) with the request on stdin as JSON, in an empty directory with a stripped environment, a timeout, an output cap and a concurrency cap. A rejected answer is sent back once with the reason; a failure or timeout leaves the call parked. Off by default, admin-only and audited, and refused on a hosted server. `semula claim` skips a call the hook holds. No migration.
- Group calls by conversation (`semula conversations`, `GET /api/v1/conversations`, MCP `list_conversations`, a Conversation column and an "added since the previous call" row on the dashboard's pending page). A call whose messages extend an earlier call's joins its group and shows the messages it added; `semula show` and `get_pending` carry the same under `conversation`. Prefix only, no semantic grouping. No migration.
- `claim_next` (`semula claim`, `POST /api/v1/pending/claim`, MCP `claim_next`): take the oldest unclaimed parked call, in full, held for a lease so several workers never answer the same one. An expired lease frees the call. The pending list shows `claimed_by` and `claimed_until`. Migration 0019 adds two nullable columns to `pending`; it runs on start and cannot be undone by installing an older version.
- A parked call now shows the shape of the answer it allows (`shape` on `GET /api/v1/pending/{id}`, `semula show`, the MCP `get_pending` and the dashboard): each offered tool with its argument schema and a skeleton answer that passes validation, and the `max_tokens` limit when the app set one.
- `max_misses`, a project setting: the most distinct misses (parked or answered) a project takes in a run. After that a miss fails with 429 `semula_miss_ceiling` and is not parked, so a loop in the app cannot park hundreds of calls. Replay hits are never counted. Setting it to a new value starts a new run. No migration.

### Fixed

- Ids made in the same millisecond could sort out of the order they were made, so "oldest first" (the pending list, `claim_next`, conversation grouping) could be wrong for calls that close together. Ids from one process now strictly increase.

## [0.3.0] - 2026-10-25

This release adds record-through: a project can capture a real model's answers once and replay
them free. It is off by default and changes nothing for anyone who does not turn it on.

**Before you upgrade, back up your data** (see [Upgrade and back up](docs/guide/upgrade-and-backup.md)).
Migration 0018 runs on start; it adds one table and cannot be undone by installing 0.2.0 again.

### Changed

- `GET /api/v1/log/stats` (and `semula log --stats`, the MCP `log_stats` tool) gains `forwarded` in
  its totals and in each bucket, and an `upstream` object with the calls and tokens forwarded so
  far. Nothing was removed. A project's settings gain `record_through`, `upstream_model`,
  `upstream_max_calls`, `upstream_max_tokens` and `upstream_dry_run`; none is exported.

### Added

- `.env.example`: the variables for a record-through trial against OpenRouter (or any
  OpenAI-compatible provider), to copy to the git-ignored `.env` and start with
  `uv run --env-file .env semula serve`.
- **Record-through** (SEM-92, [ADR-0013](docs/adr/0013-record-through-and-its-budget.md)): a project
  can forward a miss to a real OpenAI-compatible provider, save the answer (chunks and usage when
  streamed) and replay it free afterwards. Off by default and per project: set `record_through`
  with the project in record mode and `SEMULA_UPSTREAM_KEY` on the server. The key lives only in
  the server's environment and is never stored, logged, exported or echoed in an error. Each
  project has a hard cap, `upstream_max_calls` (default 100); past it a miss fails with
  `semula_upstream_budget`. Replay mode never forwards. Migration 0018 adds the counter table.
- **A budget and a dry run for record-through** (SEM-93): `upstream_max_tokens` caps tokens too,
  `upstream_dry_run` forwards nothing and lists the prompts that would have been called, and
  `semula project upstream <id>` (REST, MCP `get_upstream_usage`) shows calls and tokens against the
  caps, with `--reset` to start again. Stats gain `forwarded` and `upstream`; the dashboard log page
  shows both.
- **A hosted image**, `ghcr.io/leejianrong/semula:<version>-hosted` (also `<major>.<minor>-hosted`
  and `latest-hosted`), published beside the default one from the next release on. It adds the
  sign-in (PyJWT) and Postgres (psycopg) drivers and is about 22 MB larger; the release smoke-tests
  it by minting a token in it and calling with and without that token. Hosting 0.2.0 still needs
  your own build (`--build-arg UV_EXTRAS="--extra hosted --extra postgres"`).
- **A workspace switcher** in the hosted dashboard for people who belong to more than one
  workspace. The choice is kept by the sign-in; the open tab ends and a reload opens the new
  workspace (the dashboard framework cannot reload a page from the server).

## [0.2.0] - 2026-10-23

This release adds hosted semula (one server for several teams, with sign-in, roles and API
tokens) and the rest of the dashboard. Local use is unchanged.

**Before you upgrade, back up your data** (see [Upgrade and back up](docs/guide/upgrade-and-backup.md)).
Migrations 0010 to 0017 run on start. On SQLite, 0010 rebuilds six tables, so it takes longer on a
large file and cannot be undone by installing 0.1.0 again.

**Hosted mode needs more than the default image.** Signing in uses PyJWT (the `hosted` extra),
and hosting wants Postgres (the `postgres` extra); the published image has neither, to stay
small. Build your own with
`docker build --build-arg UV_EXTRAS="--extra hosted --extra postgres" .`
(see [Host semula for a team](docs/guide/hosted.md)). The published image and the CLI binaries
are for local use.

### Changed

- The always-on laptop service (`deploy/laptop`) listens on port 8731 by default instead of 8787.
  Set `SEMULA_PORT` to keep the old one.

### Added

- **The hosted dashboard** (ADR-0010): with a sign-in provider set up, `/ui` is behind sign-in.
  A page load without one goes to the sign-in page and the app's own calls get a 401; a session
  belongs to one person and one workspace and sees only its data. Viewers, editors and admins are
  given different controls (a control a role may not use is not sent to the browser) and the role
  is read again on every action, so a demotion or removal takes effect at the next click. Admins
  get Members (roles, remove, invite: the link is shown once), Tokens (create, rotate, revoke:
  the secret is shown once), Audit (filter, paging) and Usage, with deleting the workspace by
  typing its id back. A strict content security policy and security headers are on.
- **Members, roles and invitations** (migration 0017, ADR-0010): viewer, editor and admin, per
  workspace; the last admin cannot leave or be demoted; invitations by email, single use, seven
  days, accepted only by a signed-in person whose verified email matches; `/auth/invite/<token>`;
  `semula admin invite` and `members`. A role is enforced in the service on every method a person
  reaches (a decorator, and a test fails for a method without one).
- **People can sign in** (migration 0016, ADR-0010): OpenID Connect (Google, or any issuer) and
  GitHub, with PKCE, `state`, `nonce`, issuer and audience checks, signature and expiry
  verification and verified-email-only; a person is (issuer, subject), never an email. Opaque
  server-side sessions (12 h idle, 7 days), a new one at each sign-in, sign-out with a CSRF token.
  Install the `hosted` extra for PyJWT.
- **Replicas** (ADR-0011): on Postgres, replicas share live events and wake held calls over
  `LISTEN/NOTIFY`; publishing never waits for the network and the waits look again each second.
  `SEMULA_MIGRATE=off` with `semula admin migrate` migrates once before rollout; starts that do
  migrate together take turns.
- **Deleting a workspace** (migration 0015, ADR-0011): marked deleted with the id typed back,
  its tokens stop at once, restorable for 30 days, then purged in dependency order; the audit log
  keeps the fact. `semula admin workspace-delete`, `-restore` and `-purge`.
- **Quotas and limits** for a hosted workspace (migration 0014, ADR-0011): projects, entries,
  stored bytes, parked calls, tokens, request body size, `record_timeout`, and a per-token rate
  limit, each with a clear error naming the limit. Counters are kept in the write's own
  transaction, so replay hits never pay for them. `semula usage`, `GET /api/v1/usage` and
  `semula admin recount`. A local server has no limits.
- **Audit log** (migration 0013, ADR-0010): an append-only record of tokens, projects (create,
  rename, delete, settings, mode, import), entry deletes, forced writes and deletes, and review
  decisions, with the principal, request id and address. It stores ids and counts, never content;
  a trigger refuses edits and early deletes. `semula audit` and `GET /api/v1/audit` read it.
- **Hosted mode and API tokens** (`SEMULA_HOSTED=on`, ADR-0010): every call needs an opaque,
  hashed `smla_live_` token that names its workspace, one of three scopes (`replay`, `record`,
  `admin`) and optionally one project. A replay token never parks a call; a record token cannot
  delete, approve, force past a pin or change settings; the actor comes from the token, not a
  header; failed attempts are rate limited; revoking is immediate in-process and within 30 s
  elsewhere. `semula admin` creates workspaces and mints, lists, rotates and revokes tokens.
  Tokens in prompts are redacted. A project-bound token reaches its project and nothing else,
  through REST and through MCP (each tool has a scope; browser `Origin`s are refused). The open
  dashboard stays off in hosted mode.
- **Postgres row-level security** (migration 0011): tenant tables carry a policy on
  `workspace_id`, and every transaction states which workspace it acts for, so a query that forgot
  its filter sees nothing of another workspace's. Owners and superusers bypass it; see the
  configuration reference.
- **Composite keys** (migration 0010): an entry, pending request, review candidate or alias is
  keyed by its workspace and id, and its children point at their entry inside the same workspace.
  The same id can now live in two workspaces, so importing one bundle into two workspaces works
  and a row cannot name another workspace's entry. The migration keeps every row; SQLite rebuilds
  six tables, so back up first, as with any upgrade.
- **Workspace isolation in the service** (groundwork for hosting, ADR-0011): the service is bound
  to one workspace per request, every query is filtered by it, events and the log stream carry
  their workspace, and a test calls every method as another workspace to prove nothing leaks.
  It found one leak, fixed: a waiter could read another workspace's answer by pending id. Local
  use has one workspace and sees no change.
- **Playground**: type a prompt (with an optional system prompt and tools) and see what semula
  would do with it in this project: the tier that answers and its score, the recorded answer, or
  the nearest prompt on a miss, and whether the call would park or fail. Nothing is served,
  logged or counted.
- **Review screen**: the near misses of a project with their score and tier, a side-by-side
  comparison of the new prompt against the recorded one (changed words marked), the recorded
  answer with a reminder to check it fits, and Approve and Reject. The nav shows how many wait.
- **New entry** on the Entries screen: write a prompt (with an optional system prompt and
  tools) and its answer, optionally pin it, and see the reason beside the field when it is
  rejected. An existing prompt is never overwritten from the form.
- **Entries screen** in the dashboard: every recorded entry of a project with search, a filter
  menu (pinned, never hit, tool calls, aliases), sort, hit counts and flags, kept up to date as
  entries are recorded. Selecting one opens it at its own address with its request, answers and
  history. The entry page is also an editor: change the answer (plain text, or JSON for a tool call or
  a stream), choose how several answers are picked, add another answer, pin or unpin, delete.
  Edits are made as a person, so a pin does not stop them, and a stale edit meets a version
  conflict instead of overwriting someone else's change. The service now announces entry writes (`entries` events) for live views.

## [0.1.0] - 2026-10-22

The first public release. semula is a fake OpenAI-compatible server for development and tests:
unknown prompts are held for a coding agent (or you) to answer, and every later identical
prompt replays that answer for free.

### Added

- **Record and replay** for `/v1/chat/completions` (JSON and streaming, tool calls) and
  `/v1/models`. In record mode a prompt with no stored answer is held; answering it (MCP, CLI,
  REST) saves it and releases the call. In replay mode it fails fast, so a test never invents an
  answer.
- **Matching in tiers.** Exact, then normalised (timestamps, ids and paths ignored, configurable
  per project), then approved aliases, then word overlap. Near misses go to a review queue and are
  never served until a human approves them. An optional embedding tier (the `embeddings` extra)
  finds paraphrases and also goes to review.
- **Projects and entries.** Several answers per prompt (first, sequence, cycle), templates in
  answers (`{{now}}`, `{{uuid}}`), pins, versioned edits with conflict detection, and a history of
  the last 50 versions of each entry. List filters, sort and flags.
- **Waiting for work.** The MCP tool `wait_for_pending`, `semula pending --wait SECONDS` and
  `GET /api/v1/pending?wait=` return the moment a call is parked (or at once if some wait), and
  empty at the timeout (at most 60 s). No database connection is held while waiting.
- **`semula entry add`** authors a request and its answer up front (text, files, stdin, tool
  calls), the same upsert as MCP; `--version` replaces, `--pin` pins, exit 4 if one exists.
- **Pending screen** in the dashboard (`/ui`): parked calls appear live with a count in the nav;
  select one to read it, answer it in a text box (plain text, or JSON for tool calls and
  streams) and the held call is released. A rejected answer shows the server's error beside the
  field and the call stays held.
- **The CLI as a standalone binary** (about 22 MB, no Python needed) for Linux and macOS, amd64
  and arm64, attached to each GitHub Release with checksums. It has the HTTP commands; `serve`
  and `mcp` stay in the image and the Python package.
- **Documentation site** (Zensical, on GitHub Pages): a tutorial of nine short pages, an install
  and operations guide, and reference tables for the CLI, MCP tools, REST API, settings and
  errors that tests keep equal to the code. `make docs` builds it, `make docs-serve` previews it.
- **A clear refusal to downgrade.** Starting semula on a database that a newer release migrated
  now says so and exits, instead of printing an Alembic traceback.
- **Mode per project**, kept across restarts (`semula mode record --project <id>`).
- **Redaction** of secrets in everything stored, export and import of a project as JSON files.
- **Observability.** A call log with a live tail, per-minute stats and a prompt preview;
  `test_match` explains each matching tier.
- **A CLI** (`semula`) with `--json` and stable exit codes, and **23 MCP tools** over HTTP and
  stdio, for coding agents (checked with Claude Code and Codex). See `docs/agents/PLAYBOOK.md`.
- **A dashboard at `/ui`:** the live log and the Pending screen. It switches itself off when
  `SEMULA_API_KEY` is set.
- **Databases:** SQLite (a file in the data directory) or Postgres.
- **A container image** at `ghcr.io/leejianrong/semula` (amd64 and arm64), about 244 MB, non-root, starting in about two seconds, with all state on
  one volume.

### Known limits

- Only Chat Completions. Clients that use the OpenAI Responses API or Anthropic Messages cannot
  point at semula yet.
- One shared API key and no accounts; the dashboard is local-only. It has the live log and the
  Pending screen; browsing and editing entries, the review queue and a playground are in the
  CLI, MCP and REST for now.
- The standalone CLI binary has the HTTP commands only (no `serve`, `mcp` or `embeddings fetch`).
