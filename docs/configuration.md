# Configuration

All configuration is done via environment variables, typically stored in a `.env` file.

## Setup

```bash
cp .env.example .env
# Edit .env with your settings
```

## Core Settings

| Variable | Description | Default |
|----------|-------------|---------|
| `STORAGE_PATH` | Base directory for all data | `./data` |
| `DATABASE_URL` | Postgres connection string; when set, the Postgres repositories are used (spec #44) | - (empty = SQLite) |
| `DATABASE_PATH` | SQLite database location; ignored when `DATABASE_URL` is set | `{STORAGE_PATH}/podcasts.db` |
| `MIGRATE_ON_STARTUP` | Run `alembic upgrade head` in-process before the web server starts serving (spec #66; Postgres only, advisory-lock-safe) | `false` |

`DATABASE_URL` selects the persistence backend via
`repositories/factory.py`: empty means SQLite at `DATABASE_PATH`, any
Postgres URL switches every repository to Postgres. Production
deployments run Postgres.

## File Storage Backend

Spec #35 — selects where pipeline artefacts (audio, transcripts, summaries,
corpus pages, briefings) are stored. `local` keeps the historical on-disk
layout under `STORAGE_PATH`; `s3` routes them to AWS S3.

| Variable | Description | Default |
|----------|-------------|---------|
| `STORAGE_BACKEND` | `local` or `s3` | `local` |
| `S3_BUCKET` | Bucket name (required when `STORAGE_BACKEND=s3`) | - |
| `S3_REGION` | AWS region; must match compute region | `us-east-1` |
| `S3_PREFIX` | Optional key prefix (e.g. `prod/`) | - |
| `S3_ENDPOINT_URL` | Override for LocalStack / MinIO / S3-compatible stores; leave empty for real AWS | - |
| `S3_KMS_KEY_ID` | Customer-managed KMS key for SSE-KMS; empty = SSE-S3 (AES256) | - |

For an end-to-end walkthrough of deploying with S3 on AWS, see
[storage-backends.md](storage-backends.md).

## Transcription Provider

| Variable | Description | Default |
|----------|-------------|---------|
| `TRANSCRIPTION_PROVIDER` | Provider to use: `whisper`, `parakeet`, `google`, `elevenlabs`, `dalston` | `whisper` |
| `WHISPER_MODEL` | Whisper model size: `tiny`, `base`, `small`, `medium`, `large` | `base` |
| `WHISPER_DEVICE` | Device for inference: `auto`, `cpu`, `cuda` | `auto` |
| `ENABLE_DIARIZATION` | Enable speaker identification | `false` |
| `DIARIZATION_MODEL` | pyannote.audio diarization model | `pyannote/speaker-diarization-3.1` |
| `HUGGINGFACE_TOKEN` | Token for pyannote.audio (Whisper diarization) | - |
| `MIN_SPEAKERS` | Minimum speakers (leave empty for auto) | - |
| `MAX_SPEAKERS` | Maximum speakers (leave empty for auto) | - |

See [transcription-providers.md](transcription-providers.md) for provider-specific setup.

## Google Cloud (for Google transcription)

| Variable | Description | Default |
|----------|-------------|---------|
| `GOOGLE_APP_CREDENTIALS` | Path to service account JSON key | - |
| `GOOGLE_CLOUD_PROJECT_ID` | GCP project ID | - |
| `GOOGLE_STORAGE_BUCKET` | GCS bucket for large files (>10MB) | - |

## ElevenLabs

| Variable | Description | Default |
|----------|-------------|---------|
| `ELEVENLABS_API_KEY` | ElevenLabs API key | - |
| `ELEVENLABS_BASE_URL` | API base URL override (empty = official API) | - |
| `ELEVENLABS_MODEL` | Model: `scribe_v1`, `scribe_v1_experimental` | `scribe_v1` |
| `ELEVENLABS_ASYNC_THRESHOLD_MB` | File size above which transcription goes async via webhook (0 = always sync) | `0` |
| `ELEVENLABS_WEBHOOK_SECRET` | Webhook signature verification | - |
| `ELEVENLABS_WEBHOOK_REQUIRE_METADATA` | Require episode_id in webhook | `true` |

## Spotify (optional)

Spotify episode and show links are resolved by matching Spotify's metadata
against the Apple Podcasts directory (see [imports.md](imports.md)). No
credentials are needed: the public `open.spotify.com` page is read for the
title, show name, release date and duration. Setting both variables switches
that first step to the Spotify Web API (client-credentials flow), which does
not depend on Spotify's page layout and also returns the publisher.

| Variable | Description | Default |
|----------|-------------|---------|
| `SPOTIFY_CLIENT_ID` | Spotify developer app client id | - |
| `SPOTIFY_CLIENT_SECRET` | Spotify developer app client secret | - |

## Dalston

| Variable | Description | Default |
|----------|-------------|---------|
| `DALSTON_BASE_URL` | Dalston server base URL | - |
| `DALSTON_API_KEY` | Dalston API key | - |
| `DALSTON_MODEL` | Model to request | - |

## LLM Providers (for cleaning/summarization)

| Variable | Description | Default |
|----------|-------------|---------|
| `LLM_PROVIDER` | Pipeline LLM: `openai`, `anthropic`, `gemini`, `mistral`, `ollama` | `openai` |
| `OPENAI_API_KEY` | OpenAI API key | - |
| `OPENAI_MODEL` | OpenAI model | `gpt-5.2` |
| `OPENAI_REASONING_EFFORT` | Reasoning effort for GPT-5.x: `none`/`low`/`medium`/`high`/`xhigh` | - (unset) |
| `ANTHROPIC_API_KEY` | Anthropic API key | - |
| `ANTHROPIC_MODEL` | Anthropic model | `claude-sonnet-4-5-20250929` |
| `GEMINI_API_KEY` | Google Gemini API key | - |
| `GEMINI_MODEL` | Gemini model | `gemini-3.1-pro-preview` |
| `GEMINI_THINKING_LEVEL` | Thinking level: `low`/`high` for Pro, `minimal`/`low`/`medium`/`high` for Flash | - (unset) |
| `MISTRAL_API_KEY` | Mistral AI API key | - |
| `MISTRAL_MODEL` | Mistral model | `mistral-large-latest` |
| `OLLAMA_BASE_URL` | Ollama server URL | `http://localhost:11434` |
| `OLLAMA_MODEL` | Ollama model | `gemma3:4b` |

The API key matching `LLM_PROVIDER` is required at startup; the others
are optional.

## Episode Management

| Variable | Description | Default |
|----------|-------------|---------|
| `MAX_EPISODES_PER_PODCAST` | Limit episodes tracked per podcast | - (no limit) |
| `DELETE_AUDIO_AFTER_PROCESSING` | Delete audio after each stage | `false` |
| `SYNC_TRACKS_ENABLED` | Write a sync track for each transcribed episode (see [spec #116](../specs/116-timestamp-drift-alignment.md)) | `true` |
| `DRIFT_ALIGNMENT_ENABLED` | Browsers align a transcript with the copy of the audio they are served, correct seeks and karaoke with the result, and offer Skip ahead past ads (see [spec #116](../specs/116-timestamp-drift-alignment.md)). Who gets it is the `drift_alignment_audience` runtime setting: `users` (every signed-in user on desktop Chrome or Mac Safari, the default) or `admins` (`thestill settings set drift_alignment_audience admins`). Admins also get it in browsers it is not yet verified in (iPhone, iPad, Android, Firefox), to check it there; `thestill settings set drift_unverified_browsers off` stops that. On by default; set to `false` to turn it off for everyone | `true` |
| `REFRESH_MAX_WORKERS` | Parallel workers for `thestill refresh` (see [spec #19](../specs/19-refresh-performance.md)) | `1` |
| `REFRESH_MAX_PER_HOST` | Cap on concurrent HTTP fetches per host during refresh | `2` |
| `REFRESH_QUARANTINE_PROBE_INTERVAL_SECONDS` | Spec #60: how long a `feed_gone`/`invalid_content` quarantine sits before one automatic re-probe (`auth_required`/`blocked_unsafe` are never auto-probed) | `604800` (weekly) |

### MAX_EPISODES_PER_PODCAST

Prevents database from becoming unmanageable for podcasts with hundreds of episodes:

- Only the N most recent episodes (by `pub_date`) are kept per podcast
- Already-processed episodes are never removed, even if total exceeds limit
- New unprocessed episodes fill available slots up to the limit
- Applied during `thestill refresh` command
- Override per-run: `thestill refresh --max-episodes 10`

**Example**: With limit of 50 and podcast has 200 episodes:

- First refresh: Discovers 50 most recent episodes
- After processing 10: Next refresh keeps those 10 processed + 40 most recent unprocessed
- Result: Always stays at ≤50 total episodes per podcast

### SYNC_TRACKS_ENABLED

A sync track is a small file (about 36 KB per hour of audio) of landmarks
taken from the exact audio an episode was transcribed from. It lets the
reader correct transcript timestamps when a listener's copy carries
different ads. It is written when an episode is transcribed:

- With local transcription, from the downloaded file.
- With Dalston's URL fetch, from the original audio Dalston stores for the
  job. This reads the audio once more from Dalston after each job.

Only MP3 audio gets a track. A failure to write one is logged as
`sync_track_failed` and never fails the episode. Set to `false` to stop
writing new tracks; existing ones are kept.

### DELETE_AUDIO_AFTER_PROCESSING

Saves disk space by removing intermediate audio files:

- After successful **downsampling**: Deletes the original audio file (MP3/M4A)
- After successful **transcription**: Deletes the downsampled audio file (WAV)
- Database path fields are cleared to indicate files no longer exist
- Episode state is preserved (determined by furthest completed stage)

**Important**: Once deleted, audio files must be re-downloaded to re-process.

## Processing & Concurrency

| Variable | Description | Default |
|----------|-------------|---------|
| `MAX_WORKERS` | Thread pool size for parallel processing | `3` |
| `PARALLEL_JOBS` | Default per-stage task queue capacity | `1` |
| `DOWNLOAD_PARALLEL_JOBS` | Per-stage override for the download stage | - (falls back to `PARALLEL_JOBS`) |
| `DOWNSAMPLE_PARALLEL_JOBS` | Per-stage override for the downsample stage | - (falls back to `PARALLEL_JOBS`) |
| `TRANSCRIBE_PARALLEL_JOBS` | Per-stage override for the transcribe stage | - (falls back to `PARALLEL_JOBS`) |
| `CLEAN_PARALLEL_JOBS` | Per-stage override for the clean stage | - (falls back to `PARALLEL_JOBS`) |
| `SUMMARIZE_PARALLEL_JOBS` | Per-stage override for the summarize stage | - (falls back to `PARALLEL_JOBS`) |
| `EXTRACT_ENTITIES_PARALLEL_JOBS` | Per-stage override for entity extraction | - (falls back to `PARALLEL_JOBS`) |
| `RESOLVE_ENTITIES_PARALLEL_JOBS` | Per-stage override for entity resolution | - (falls back to `PARALLEL_JOBS`) |
| `REINDEX_PARALLEL_JOBS` | Per-stage override for corpus reindexing | - (falls back to `PARALLEL_JOBS`) |
| `REFRESH_FEED_PARALLEL_JOBS` | Per-stage override for queued feed refreshes | `2` |
| `CHUNK_DURATION_MINUTES` | Audio chunk length for chunked transcription | `30` |
| `CLEANUP_DAYS` | Age threshold for cleanup of old artefacts | `30` |
| `DEBUG_CLIP_DURATION` | Clip audio to N seconds for debugging | - (unset = full audio) |

## Refresh Scheduler (spec #48)

Per-feed adaptive (AIMD) refresh intervals, optionally driven by a
background scheduler in the web server. Ships dark — both queue mode and
the scheduler are off by default.

| Variable | Description | Default |
|----------|-------------|---------|
| `REFRESH_DEFAULT_INTERVAL_SECONDS` | Seeded/initial per-feed refresh interval | `3600` |
| `REFRESH_MIN_INTERVAL_SECONDS` | AIMD lower clamp — never poll a feed faster than this | `900` |
| `REFRESH_MAX_INTERVAL_SECONDS` | AIMD upper clamp — back off no slower than this | `86400` |
| `REFRESH_VIA_QUEUE` | Enqueue `REFRESH_FEED` tasks instead of running the inline batch | `false` |
| `REFRESH_SCHEDULER_ENABLED` | Run the background tick that enqueues due feeds | `false` |
| `REFRESH_SCHEDULER_TICK_SECONDS` | How often the scheduler scans for due feeds (granularity, not poll interval) | `60` |
| `REFRESH_ON_OPEN_ENABLED` | Opening a podcast detail page enqueues one throttled `REFRESH_FEED` (spec #74); discovery only for feeds nobody follows. Set `false` on scratch/E2E servers | `true` |
| `PLATFORM_LINKS_ENABLED` | Resolve per-episode Apple Podcasts, Spotify and YouTube links after each refresh and via `thestill link-platforms` (spec #87); at most one iTunes lookup and one flat yt-dlp channel listing per show, only while it has unlinked recent episodes | `true` |
| `PLATFORM_LINKS_RECHECK_HOURS` | How long a "checked, not found" platform link suppresses another lookup for that episode | `24` |
| `PLATFORM_LINKS_YOUNG_RECHECK_HOURS` | The shorter suppression for an episode published within the last `PLATFORM_LINKS_YOUNG_AGE_HOURS`: platforms index a fresh episode with a lag, and Spotify's probe only sees the show's newest | `2` |
| `PLATFORM_LINKS_YOUNG_AGE_HOURS` | Hours after `pub_date` during which the young interval applies; `0` disables it | `48` |
| `PLATFORM_LINKS_YOUTUBE_DISCOVERY_DAYS` | Days before a show with no YouTube channel (or a chart channel that matches none of its episodes) is searched again (spec #87 Phase 3d). One attempt is one or two channel searches plus up to ten flat listings; a channel is stored only when its uploads match at least 3 of the show's newest episodes. `0` disables discovery; roll back with `thestill link-platforms --forget-discovered` | `7` |

## Summary Profiles (spec #98)

Each podcast's summaries use a genre profile, chosen by the operator
override (`thestill set-summary-profile`), then the feed's Apple
category, then `general`. Run `thestill summary-profiles` to see each
podcast's effective profile and why.

| Variable | Description | Default |
|----------|-------------|---------|
| `SUMMARY_PROFILES_ENABLED` | Comma-separated genre profiles that may be chosen (e.g. `news,sports`). `general` is always on; a podcast whose category maps to a profile not listed here gets `general` | - (empty) |

## Queue Auto-Heal, Circuit Breaker & Watchdog (spec #49)

The task worker auto-requeues infra-class failures once the dependency
recovers, pauses a stage via a circuit breaker while a dependency is
down, and frees slots held by wedged handlers.

| Variable | Description | Default |
|----------|-------------|---------|
| `QUEUE_AUTO_HEAL` | Auto-requeue infra-class `failed` tasks | `true` |
| `QUEUE_HEAL_INTERVAL_SECONDS` | How often the heal loop sweeps for healable tasks | `300` |
| `QUEUE_HEAL_COOLDOWN_MINUTES` | Minimum age since last failure before requeue | `10` |
| `QUEUE_MAX_HEAL_ATTEMPTS` | Per-task cap on auto-heal rounds | `2` |
| `QUEUE_CIRCUIT_BREAKER` | Per-stage circuit breaker on repeated infra failures | `true` |
| `QUEUE_CIRCUIT_FAILURE_THRESHOLD` | Infra failures within the window that trip a stage OPEN | `3` |
| `QUEUE_CIRCUIT_WINDOW_SECONDS` | Rolling window over which failures are counted | `120` |
| `QUEUE_CIRCUIT_COOLDOWN_SECONDS` | How long a breaker stays OPEN before a half-open probe | `60` |
| `QUEUE_STAGE_WATCHDOG_SECONDS` | Uniform handler watchdog timeout for every stage; `0` disables everywhere | - (unset = per-stage defaults) |
| `QUEUE_STALE_TIMEOUT_SECONDS` | Global floor for how long a `processing` row may sit before the stale sweep presumes its worker died and requeues it. Rows this process is still running are never requeued (2026-09-16) | `1800` |
| `QUEUE_STALE_TIMEOUT_MARGIN_SECONDS` | Added to a stage's watchdog to form that stage's stale window (`max(global, watchdog + margin)`), so a handler the watchdog still tolerates is never swept | `600` |
| `QUEUE_EXIT_ON_DEGRADED` | When the worker crosses `QUEUE_ABANDONED_THREAD_BUDGET` it sends itself `SIGTERM` (after a 2 s log flush) so the container's restart policy brings up a fresh process. Docker never restarts on a failed health check alone, which is how production sat unready for days on 2026-09-16. Set `false` to only fail readiness and stop claiming | `true` |
| `QUEUE_ABANDONED_THREAD_BUDGET` | Watchdog-abandoned handler threads tolerated before the worker declares itself degraded, stops claiming, and fails `/health/ready`. Abandoned threads cannot be killed, so each one permanently consumes an executor slot — only a restart recovers | `8` |

## Transcript Cleaning (legacy inline path)

These variables configure the legacy inline cleaning that can run during the
transcription step only. The standalone `thestill clean-transcript` pipeline
stage ignores them — it uses the main `LLM_PROVIDER` configuration above.

| Variable | Description | Default |
|----------|-------------|---------|
| `ENABLE_TRANSCRIPT_CLEANING` | Enable legacy inline LLM cleaning during transcription | `false` |
| `CLEANING_PROVIDER` | Provider: `gemini`, `ollama`, `openai`, `anthropic` | `gemini` |
| `CLEANING_MODEL` | Model to use | `gemini-3-flash-preview` |
| `CLEANING_CHUNK_SIZE` | Max tokens per chunk | `20000` |
| `CLEANING_OVERLAP_PCT` | Overlap between chunks | `0.15` |
| `CLEANING_EXTRACT_ENTITIES` | Extract names/terms for consistency | `true` |

See [transcript-cleaning.md](transcript-cleaning.md) for details on the
current cleaning pipeline.

## Eval Judge (spec #53)

| Variable | Description | Default |
|----------|-------------|---------|
| `EVAL_JUDGE_PROVIDER` | LLM-as-judge provider for `thestill eval run`, pinned independently of the pipeline LLM | `` (falls back to pipeline, marked unpinned) |
| `EVAL_JUDGE_MODEL` | Judge model — use a dated snapshot, not a floating alias | `` (provider's configured model) |
| `EVAL_JUDGE_TEMPERATURE` | Judge sampling temperature | `0.0` |

Prefer a judge from a different model family than the one producing the
judged artifacts (self-preference bias). See [evals.md](evals.md).

## Web Server

The bind address and port are CLI flags on `thestill server`, not
environment variables:

```bash
thestill server --host 127.0.0.1 --port 8000   # or -h / -p
```

Both default as shown. The only port-related environment variable is
`WEBHOOK_SERVER_PORT`:

| Variable | Description | Default |
|----------|-------------|---------|
| `WEBHOOK_SERVER_PORT` | Port advertised for transcription webhook callbacks | `8000` |
| `THESTILL_STATIC_DIR` | Directory of the built web frontend the server serves (the SPA shell and its assets) | `thestill/web/static` |

## Authentication

| Variable | Description | Default |
|----------|-------------|---------|
| `MULTI_USER` | Enable multi-user mode with Google OAuth | `false` |
| `GOOGLE_CLIENT_ID` | Google OAuth 2.0 Client ID | - |
| `GOOGLE_CLIENT_SECRET` | Google OAuth 2.0 Client Secret | - |
| `JWT_SECRET_KEY` | Secret for JWT signing (required in every mode — startup fails if unset; generate with `openssl rand -hex 32`) | - |
| `JWT_ALGORITHM` | JWT signing algorithm | `HS256` |
| `JWT_EXPIRE_DAYS` | JWT token expiration in days | `30` |

### Single-User Mode (Default)

When `MULTI_USER=false`:

- No login required
- All API endpoints are accessible without authentication
- A default user is automatically created for ownership tracking
- Best for personal deployments

### Multi-User Mode

When `MULTI_USER=true`:

- Google OAuth authentication required
- Users must log in to access the application
- Each user's data is isolated
- Requires Google OAuth credentials:

1. Go to [Google Cloud Console](https://console.cloud.google.com/apis/credentials)
2. Create OAuth 2.0 Client ID (type: "Web application")
3. Add authorized redirect URI: `http://localhost:8000/auth/google/callback`
4. Copy Client ID and Secret to `.env`

## Abuse Prevention & Runtime Switches (spec #104)

The env vars below are *defaults*. An operator overrides them at runtime,
without a redeploy, with `thestill settings set <key> <value>`; every server
process picks the change up within 15 seconds. `thestill settings get`
shows each value and whether it comes from `env` or `runtime`.
Two runtime settings have no env variable: `entity_noindex`, a list of
entity ids (`["person:altruist"]`) kept out of search whatever the
indexing rule of spec #105 says, and `quota_overrides` (below).

| Variable | Description | Default |
|----------|-------------|---------|
| `SIGNUP_MODE` | Who may create an account: `open`, `allowlist` or `closed`. Existing users always sign in (setting `signup_mode`) | `open` |
| `SIGNUP_ALLOWLIST` | Comma-separated emails or `@domains` allowed to sign up in `allowlist` mode (setting `signup_allowlist`) | - |
| `ADMIN_CONTACT_EMAIL` | Address `/login` offers when an account is disabled or signups are paused | - |

Runtime-only switches (no env var; on unless noted):

| Setting | Off means |
|---------|-----------|
| `new_feeds_enabled` | No action may take a feed from zero followers to one (add, resolve, MCP `add_podcast`, or a follow of a feed nobody follows). Following a followed feed still works |
| `imports_enabled` | `POST /api/imports` returns 503 |
| `translations_enabled` | Existing summary translations are served; a missing one returns 503 |
| `narration_enabled` | Manual and scheduled briefing narration stop. Defaults to `NARRATION_ENABLED` |
| `read_only` (default off) | Panic mode: every non-admin `POST`/`PATCH`/`PUT`/`DELETE` under `/api` returns 503, every non-admin MCP mutating tool returns an error, and all four switches above count as off |

In single-user mode the switches apply; account status and the signup gate
do not. Accounts are managed with `thestill user ...` and `thestill admin ...`.

### Quotas (spec #104 Phase 2)

Per-user limits on the actions that cost money, over a rolling 24 hours,
counted in the `usage_events` ledger. `0` means unlimited. Admins are
exempt (their usage is still recorded), and quotas don't apply in
single-user mode. `thestill user quota <email> <quota> <limit|default>`
overrides one limit for one user (the `quota_overrides` setting). A refusal
is a 429 with `Retry-After` and a `quota_exceeded` body.

| Variable | Description | Default |
|----------|-------------|---------|
| `QUOTA_FEEDS_INTRODUCED_PER_DAY` | Feeds a user may bring in (take from zero followers to one) per day — the expensive action | `10` |
| `QUOTA_FOLLOWS_TOTAL` | Follows a user may hold at once | `200` |
| `QUOTA_FOLLOWS_PER_DAY` | Follows per day, of any feed | `50` |
| `QUOTA_IMPORTS_PER_DAY` | Imports that create a new episode, per day | `5` |
| `QUOTA_TRANSLATIONS_PER_DAY` | Summary translations generated per day (serving an existing one is free) | `20` |
| `QUOTA_NARRATIONS_PER_DAY` | Briefing narrations per day, manual and scheduled | `3` |
| `REPORTS_PER_DAY` | Spec #121: quote reports ("Report a mistake") one reader may send in 24 hours, counted from their own rows in `reports` rather than the quota ledger; `0` turns the limit off | `20` |
| `QUOTA_ENFORCE` | `false` records usage and logs `quota_would_refuse` without refusing — run this way first and compare real usage to the defaults | `true` |
| `QUOTA_RESERVATION_TTL_SECONDS` | A reservation left unsettled this long (a process died mid-action) is released by housekeeping | `900` |

### Operator alerts (spec #104 Phase 3)

Every 5 minutes the server checks six conditions and alerts the operator.
Each kind is sent at most once an hour (per user, where it names one),
across all workers. Every alert is also logged as `admin_alert`. Email goes
through `EMAIL_PROVIDER`; with `EMAIL_PROVIDER=none` alerts are log-only and
`thestill status` says so. A threshold trips when the reading reaches it;
`0` turns that alert off. Check delivery with `thestill alerts test`; preview
the digest with `thestill alerts digest`. Thresholds can be changed at
runtime: `thestill settings set alerts '{"queue_backlog": 1000}'`.

| Variable | Description | Default |
|----------|-------------|---------|
| `ADMIN_ALERT_EMAIL` | Comma-separated addresses that get alerts and the daily digest | - |
| `ALERT_WEBHOOK_URL` | Optional webhook that gets `{"text", "content", "title", "alert", "details"}`: Slack shows `text`, Discord `content`; use ntfy's JSON publishing URL. The text names the user an alert is about (their email). 5 s timeout, no retry; the URL is treated as a secret and never logged | - |
| `ADMIN_DIGEST_HOUR` | Server-local hour of the daily digest (0–23) | `8` |
| `ADMIN_DIGEST_ALWAYS` | Send the digest even on a day with no signups, quota hits or alerts | `false` |
| `ALERT_QUOTA_PRESSURE` | Quota refusals by one user in an hour | `5` |
| `ALERT_RATE_LIMIT_PRESSURE` | Rate-limit hits by one user in an hour, counted per worker | `50` |
| `ALERT_SIGNUP_SPIKE` | New accounts in an hour | `10` |
| `ALERT_FEED_SPIKE` | Feeds brought in (zero followers to one), all users, in an hour | `30` |
| `ALERT_QUEUE_BACKLOG` | Pending pipeline tasks | `500` |
| `ALERT_SPEND_BREAKER_MINUTES` | Audio minutes queued for transcription in 24 hours; `0` turns the breaker off | `0` |
| `ALERT_SPEND_BREAKER_ACTION` | `pause_new_feeds` also switches `new_feeds_enabled` off when the breaker trips; `none` only alerts | `none` |

## Deployment & Web Surface (spec #25)

| Variable | Description | Default |
|----------|-------------|---------|
| `ENVIRONMENT` | Deployment mode: `production` or `development` | `production` |
| `COOKIE_SECURE` | Set the `Secure` flag on auth cookies | `true` |
| `ALLOWED_ORIGINS` | Comma-separated CORS origins | - (empty) |
| `TRUSTED_PROXIES` | Comma-separated proxy IPs or CIDR ranges (e.g. `172.16.0.0/12`) whose `X-Forwarded-*` headers are honored. Without it, every request behind a reverse proxy looks like the proxy: one shared rate-limit bucket, no IP region detection. The EC2 compose file sets it to Docker's bridge range | - (empty) |
| `PUBLIC_BASE_URL` | Operator-declared external base URL (OAuth callbacks, email links) | - |
| `PUBLIC_PAGES_ENABLED` | Serve the signed-out public pages, `/api/public`, `robots.txt` and `sitemap.xml` in multi-user mode (spec #94); `false` restores the sign-in wall | `true` |
| `PUBLIC_PRERENDER_ENABLED` | Write each public page's main content into the HTML for signed-out requests, so crawlers that do not run JavaScript can read it (spec #105). Env default of the `public_prerender_enabled` runtime switch: `thestill settings set public_prerender_enabled false` turns it off without a deploy | `true` |
| `INDEXNOW_KEY` | IndexNow key (8–128 letters, digits or dashes; e.g. `python -c "import secrets; print(secrets.token_hex(16))"`), served at `/<key>.txt`. When set, a newly published public episode and `thestill set-podcast-visibility` ping `api.indexnow.org` with the affected URLs, so Bing and the other IndexNow engines see them in minutes (spec #105 Phase 4). Empty turns pings off | - (off) |
| `PRERENDER_MAX_CONCURRENT` | Uncached server-written pages built at once per process; past it a request waits for a slot, and only when none frees up in time gets the head-only shell (logged as `public_prerender.shed`; an entity page answers 503 instead, since its head needs the build) | `4` |
| `PRERENDER_SLOT_WAIT_SECONDS` | How long a request over `PRERENDER_MAX_CONCURRENT` waits for a slot before it is shed. `0` sheds at once, as before v1.31 | `5` |
| `ENABLE_DOCS` | Expose FastAPI docs endpoints (`/docs`, `/redoc`) | `false` |
| `MAX_AUDIO_BYTES` | Upper bound on downloaded audio size | `2147483648` (2 GiB) |
| `MAX_WEBHOOK_BODY_BYTES` | Upper bound on webhook request bodies | `1048576` (1 MiB) |

Startup guards:

- `COOKIE_SECURE=false` is refused when `ENVIRONMENT=production` —
  switch to `ENVIRONMENT=development` to opt out locally.
- `MULTI_USER=true` requires `PUBLIC_BASE_URL`, so the OAuth redirect
  URI can never be derived from an attacker-controllable `Host` header.

## Product Analytics (spec #95)

Usage events go to PostHog Cloud (EU) only when a project key is set, and
never in single-user mode. See [analytics.md](analytics.md) for what is sent
and the PostHog project settings this relies on.

| Variable | Description | Default |
|----------|-------------|---------|
| `POSTHOG_PROJECT_KEY` | PostHog project key (`phc_…`). Public by design: it can only send events. Empty turns usage events off | - (empty) |
| `POSTHOG_HOST` | Where the server SDK sends events. The browser always sends through the same-origin `/ingest` proxy | `https://eu.i.posthog.com` |
| `ANALYTICS_ENABLED` | Kill switch for usage events without removing the key. Ignored (off) in single-user mode | `true` |

The admin `/analytics` page and `thestill analytics` (Layer A) read product
tables and need neither variable.

## Rate Limits

In-memory per-client rate limiting on the sensitive web surfaces.

| Variable | Description | Default |
|----------|-------------|---------|
| `RATE_LIMIT_MCP_MISS_MAX` | Unknown/revoked/expired remote-MCP tokens per client IP per window before the guard stops looking them up (spec #78) | `120` |
| `RATE_LIMIT_OAUTH_REGISTRATION_MAX` | Dynamic client registrations (`POST /register`) per client IP per window (spec #109); above it `429` | `10` |
| `RATE_LIMIT_OAUTH_REGISTRATION_WINDOW_SECONDS` | Registration budget window length | `3600` |
| `RATE_LIMIT_MCP_MISS_WINDOW_SECONDS` | Window for the MCP token-miss budget | `60` |
| `RATE_LIMIT_PUBLIC_MAX` | Signed-out `/api/public` and page-shell lookups per client IP per window (spec #94); signed-in requests skip it | `120` |
| `RATE_LIMIT_PUBLIC_WINDOW_SECONDS` | Public budget window length | `60` |
| `RATE_LIMIT_AUTH_MAX` | Auth endpoint requests per window | `10` |
| `RATE_LIMIT_AUTH_WINDOW_SECONDS` | Auth window length | `60` |
| `RATE_LIMIT_WEBHOOK_MAX` | Webhook requests per window | `60` |
| `RATE_LIMIT_WEBHOOK_WINDOW_SECONDS` | Webhook window length | `60` |
| `RATE_LIMIT_MCP_MUTATION_MAX` | MCP mutating tool calls per window | `30` |
| `RATE_LIMIT_MCP_MUTATION_WINDOW_SECONDS` | MCP mutation window length | `60` |
| `RATE_LIMIT_USER_MAX` | Requests per signed-in user per window on every `/api` session route, multi-user mode only (spec #104) | `300` |
| `RATE_LIMIT_USER_WINDOW_SECONDS` | Per-user window length | `60` |
| `RATE_LIMIT_USER_SEARCH_MAX` | Per-user `/api/search` requests per window, on top of the general budget | `30` |
| `RATE_LIMIT_USER_SEARCH_WINDOW_SECONDS` | Per-user search window length | `60` |

## Briefings & Inbox

| Variable | Description | Default |
|----------|-------------|---------|
| `NARRATION_ENABLED` | Default for the runtime `narration_enabled` switch (spec #104): briefing narration from the web route and the scheduler | `false` |
| `NARRATION_DEFAULT_DURATION_SECONDS` | Target narration length | `300` |
| `NARRATION_ANCHOR_PROMPT` | Anchor voice file under `thestill/services/narration_prompts/` (basename): `conversational_anchor` (one narrator talking to a friend), `conversational_v2` (same narrator with a point of view, reaction blocks, one claim per show) or `newsroom_anchor` (measured news-anchor). Spec #77 | `conversational_v2` |
| `NARRATION_STATED_TARGET_RATIO` | Share of the narration word budget the writer is told to aim for; validation keeps the full budget (+15 %). Range `0.5`–`1.0`. Spec #77 | `0.8` |
| `NARRATION_MATERIAL_MAX_WORDS` | Per-episode cap on the claim plus colour (one Key Takeaway, one Drama round) fed to the writer. Spec #77 | `400` |
| `INBOX_SEED_ON_FOLLOW` | Recent episodes seeded into the inbox when following a podcast | `2` |
| `BRIEFING_MIN_INTERVAL_SECONDS` | Minimum gap between briefings per user | `21600` (6h) |
| `BRIEFING_READINESS_GRACE_MINUTES` | How long to wait for in-flight episodes before generating anyway | `60` |

## Briefing Scheduler (spec #50)

The scheduler always runs, and the schedule slot is the only automatic
trigger (spec #84): opening the inbox returns the latest edition and never
generates one, users without a schedule are seeded a daily 08:00 row in their
browser timezone on first inbox open, and "Generate now" is the manual
override. A user who turns their schedule off gets briefings generated lazily
on inbox open instead (spec #36).

A briefing covers every inbox episode delivered since the previous one,
read or unread; only dismissed episodes are left out.

| Variable | Description | Default |
|----------|-------------|---------|
| `BRIEFING_SCHEDULER_TICK_SECONDS` | How often the scheduler scans for due schedules (granularity, not cadence) | `60` |
| `BRIEFING_SCHEDULER_MAX_PER_TICK` | Cap on briefings generated per tick | `50` |

## Briefing Email Delivery (spec #51)

Scheduled briefings can be emailed to each user when their slot fires.
Delivery is opt-in per user (an "Email each briefing to me" checkbox on
the briefing schedule in Settings) and disabled globally until an email
provider is configured. The delivery pass runs inside the briefing
scheduler tick.

| Variable | Description | Default |
|----------|-------------|---------|
| `EMAIL_PROVIDER` | `smtp`, `ses`, or `none` (delivery off globally) | `none` |
| `EMAIL_FROM` | From address, display form allowed (`Thestill <briefings@example.com>`) | - |
| `SMTP_HOST` | SMTP relay host (required for `smtp`) | - |
| `SMTP_PORT` | SMTP relay port | `587` |
| `SMTP_USERNAME` | SMTP auth username (empty = no auth) | - |
| `SMTP_PASSWORD` | SMTP auth password | - |
| `SMTP_STARTTLS` | Upgrade the connection with STARTTLS | `true` |
| `SES_REGION` | AWS SES region (required for `ses`; uses the ambient AWS credential chain) | - |
| `BRIEFING_EMAIL_MAX_ATTEMPTS` | Send attempts before a delivery parks as `failed` | `3` |
| `BRIEFING_EMAIL_BACKOFF_SECONDS` | First-retry delay, doubled per attempt | `300` |
| `UNSUBSCRIBE_SECRET` | Signs unsubscribe tokens; falls back to `JWT_SECRET_KEY` | - |

The `ses` provider needs `boto3`, which is not in the base install —
install it with `pip install "thestill[ses]"` (already present if the
deployment uses the `[s3]` storage extra).

Also required when a provider is configured:

- `PUBLIC_BASE_URL` — email bodies link back to episodes, the in-app
  briefing, and the unsubscribe page with absolute URLs.
- `UNSUBSCRIBE_SECRET` (recommended) — signs the one-click unsubscribe
  token (`/unsubscribe/briefings?token=…`, honored without login per
  CAN-SPAM/RFC 8058). Unset, it falls back to `JWT_SECRET_KEY`; set it
  explicitly so rotating the auth secret never dead-links the
  unsubscribe URLs in already-delivered email.

A misconfigured provider (e.g. `EMAIL_PROVIDER=smtp` without
`SMTP_HOST`) fails at server startup rather than silently at send time.
Each briefing is emailed at most once — deliveries are tracked in the
`briefing_deliveries` table with bounded retries, and a failed send never
blocks briefing generation.

### Welcome and product-tips email (spec #118)

A short sequence for new accounts: a welcome email a day after signup,
then a few tips (follow a show, connect Claude, search). It uses the same
provider and `EMAIL_FROM` as briefing emails, and needs multi-user mode.
Each message has a send window (days after signup), a condition (for
example "has not followed a show yet") and is sent at most once, tracked
in the `user_messages` table. A reader gets at most one every two days,
none within 12 hours of a briefing email, and only between 09:00 and 19:00
in their briefing time zone (UTC without one).

Readers control it with **Product tips by email** in Settings, separate
from the usage-events switch. It is on for accounts created while tips can
be sent, because the sign-in page then tells new readers about them;
accounts created before this feature, or while `EMAIL_PROVIDER` was
`none`, stay off.
Every tips email carries a one-click unsubscribe
(`/unsubscribe/tips?token=…`) that turns tips off and leaves briefing
emails alone.

| Variable | Description | Default |
|----------|-------------|---------|
| `LIFECYCLE_EMAIL_ENABLED` | Default for the `lifecycle_email_enabled` runtime switch; off means nothing is queued or sent | `false` |

Before switching it on, read the copy and the plan:

```bash
thestill lifecycle status                           # the switch, the sequence, sends per message
thestill lifecycle plan                             # dry run: who would get what now, and why
thestill lifecycle preview welcome --follows 0 --out /tmp/preview
thestill lifecycle send-test welcome --to you@example.com
thestill settings set lifecycle_email_enabled true  # start (no restart needed)
```

## Related Episodes (spec #46, #56)

| Variable | Description | Default |
|----------|-------------|---------|
| `RELATED_INCREMENTAL_POOL_K` | Seed-pool size per leg for the incremental `compute-related` update: one vector and one lexical query of this many candidates per new episode, and pool members rescored against the pool plus their stored rail. Fixed, so work per episode never grows with the corpus (spec #56 Phase 1). The full rebuild (`thestill related build`) keeps its own 2,000 cap | `150` |

## Corpus Search (sqlite-vec)

Hybrid lexical + semantic search over transcript chunks lives in the
`chunks`, `chunks_vec`, and `chunks_fts` tables of `podcasts.db`. The
embedding model that produces vectors for both indexing and querying
is configurable.

| Variable | Description | Default |
|----------|-------------|---------|
| `EMBEDDING_MODEL` | sentence-transformers model name (must be in `EMBEDDING_MODEL_DIMS`) | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` |

**Default model** is multilingual (50+ languages including Croatian,
German, French, Polish, Mandarin, Japanese, Arabic) at 384 dim and
~470 MB on disk.

**English-only swap** for ~5–10% better English recall:

```bash
EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
```

Both ship in the `[entities]` optional extra. Adding a model with a
different dimension requires extending `EMBEDDING_MODEL_DIMS` in
`thestill/search/base.py` and re-running the chunks migration against
an empty `chunks` table.

**Backfill the index** for an existing corpus:

```bash
make corpus-backfill         # or: thestill chunks backfill
thestill chunks backfill --force   # re-embed everything (after a model or writer change)
```

The writer follows `DATABASE_URL`: pgvector on Postgres, sqlite-vec
otherwise. Segments under four words are not indexed; a forced backfill is
how rows written before that rule leave the index.

**Verify the index** when semantic results look like noise (short generic
fragments outranking exact matches):

```bash
thestill chunks verify --sample 50
```

It re-embeds a random sample and prints the cosine distance between the
stored and the fresh vector. A healthy index reads ~0.0; a larger gap means
the rows were embedded by a different model or runtime than the one
answering queries, and the verdict line says whether a forced backfill
fixes it. Exit code 2 on disagreement, so it can gate a deploy check.

The running server guards the other side: every forward pass on the shared
embedding model is serialised, and a fixed probe sentence is re-embedded at
most once a minute and compared with the vector taken at load. Drift logs
`embedding_model_drift_detected` (with the distance and the model's age)
and the model is reloaded; a healthy instance reproduces the probe to
~1e-6. Grep the logs for that event when semantic results turn to noise
while `chunks verify` says the index is fine.

`thestill status` reports current chunk count and the embedding model
in use.

**Repair double-encoded text** when names read like `Max JungestÃ¥l`
instead of `Max Jungestål`. Feed bodies used to be decoded with a guessed
charset; a wrong guess double-encoded every accented character, and the
damage was copied from episode descriptions into facts, speaker names,
cleaned transcripts, summaries, entities and the search index. The fetch
now decodes from bytes (strict UTF-8, then the XML declaration), and what
was stored before that fix is repaired with:

```bash
thestill repair-mojibake                  # dry run: lists every affected row and file
thestill repair-mojibake --apply          # write the repairs
thestill repair-mojibake --podcast-id ID  # one podcast (corpus-global entities are skipped)
```

Rows and files are repaired in place. Episodes whose cleaned-transcript
sidecar changed, or whose chunk rows are damaged, are re-indexed through
the configured chunk writer, which re-embeds those episodes only. An
episode with damaged chunks but no sidecar is listed for re-cleaning
instead. The command is idempotent; a second run reports nothing.

### Reranking and search quality (spec #89)

Hybrid search can rerank with a multilingual cross-encoder that reads the
query and each passage together. Off by default.

| Variable | Description | Default |
|----------|-------------|---------|
| `SEARCH_RERANKER_MODEL` | Cross-encoder for hybrid reranking; the measured choice is `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` | empty (reranker off) |
| `SEARCH_RERANK_POOL` | Candidates per leg (lexical, entity, semantic) | `20` |
| `SEARCH_RERANK_MIN_SCORE` | Floor for rows the lexical or entity leg found | `0.01` |
| `SEARCH_RERANK_SEMANTIC_MIN_SCORE` | Floor for rows only the semantic leg found | `0.05` |
| `SEARCH_ENTITY_LEG` | Add chunks where the query name was said or linked | `false` |

Rows that literally contain the query only have to avoid being clearly
unrelated; rows found only by vector similarity must earn a higher score.
Latency grows roughly linearly with the pool (about 0.3-0.6 s on 2 CPU
threads for a full pool); the server warms the model at startup. Measure any
change with `thestill eval search` (see [evals.md](evals.md)).

## Entity Linking (spec #81)

Which linker `resolve-entities` uses to turn a spoken name into a Wikidata
QID.

| Variable | Description | Default |
|----------|-------------|---------|
| `ENTITY_LINKER` | `live` (live Wikidata search, then an LLM chooses among the candidates) or `refined` (ReFinED, knowledge frozen in 2022; needs the `entities` extra) | `live` |
| `ENTITY_LINKING_PROVIDER` | LLM provider for the `live` linker's choice | `` (uses `CLEANING_PROVIDER`) |
| `ENTITY_LINKING_MODEL` | Model for that provider | `` (uses `CLEANING_MODEL` when the provider is the cleaning provider, else the provider's configured model) |
| `ENTITY_LINKING_MIN_CONFIDENCE` | Lowest chooser confidence that links a name: `low`, `medium` or `high` | `medium` |
| `ENTITY_LINKING_NONE_TTL_DAYS` | A name that did not link is looked up again after this many days | `30` |
| `WIKIDATA_MAX_RPS` | Process-wide ceiling on Wikidata search requests per second | `5` |
| `ENTITY_RESOURCE_SEEDS_ENABLED` | Spec #92: names in the summary's Resource List that the transcript says become entity mentions, and the linker sees each item's kind and description. Off, extraction and resolution read no summary; `thestill eval run --rubric summary` still measures the Resource List (`resource_list` check) so a baseline exists first | `false` |
| `RESOURCE_GROUNDING_WINDOW_S` | How close (seconds) to its citation a Resource List item must be said to count as `near`; a one-word item must be `near` | `90` |

The `live` linker needs no extra install: its dependencies are Wikidata and
the LLM. Decisions are remembered in `entity_link_decisions`, so a recurring
host or company is looked up once.

## Entity Model Cache

| Variable | Description | Default |
|----------|-------------|---------|
| `REFINED_DATA_DIR` | Where ReFinED downloads its Wikidata index (several GB). Set it to a persistent volume in containers; the prod image uses `/data/.cache/refined` | `~/.cache/refined` |

GLiNER downloads through Hugging Face and follows `HF_HOME`.

## Entity Enrichment (spec #45)

Wikipedia/Wikidata lookups that enrich resolved entities.

| Variable | Description | Default |
|----------|-------------|---------|
| `ENRICHMENT_REQUEST_DELAY_SEC` | Delay between outbound enrichment requests | `0.5` |
| `ENRICHMENT_WIKIPEDIA_LANG` | Wikipedia language edition | `en` |
| `ENRICHMENT_MAX_AGE_DAYS` | Re-enrich entities older than this | `30` |
| `ENRICHMENT_USER_AGENT` | User-Agent for Wikipedia/Wikidata requests | `thestill-podcast-pipeline/0.1 (https://github.com/sasasarunic/thestill)` |
| `ENRICHMENT_MAX_PER_TASK` | Cap on entities enriched per queue task | `200` |

## Logging

Structured logging via `structlog` — see
[logging-configuration.md](logging-configuration.md) for the full guide.

| Variable | Description | Default |
|----------|-------------|---------|
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` | `INFO` |
| `LOG_FORMAT` | `console`, `json`, `ecs`, `gcp`, `cloudwatch`, or `auto` (TTY-detected) | `auto` |
| `LOG_FILE` | Optional file path for log output | - (stderr only) |
| `SERVICE_NAME` | Service name stamped on log records (`gcp` format only) | `thestill` |
| `SERVICE_VERSION` | Service version stamped on log records (`gcp` format only) | `1.0.0` |

## MCP Server

The MCP server logs through the shared logging setup — use `LOG_LEVEL`,
`LOG_FORMAT`, and `LOG_FILE` above.

| Variable | Description | Default |
|----------|-------------|---------|
| `MCP_SESSION_KEY` | Per-session quota key for MCP rate limiting | - (random per-process key) |
| `THESTILL_ENV_FILE` | Absolute path to the `.env` to load — useful for MCP clients like Claude Desktop that launch servers with CWD=`$HOME` | - (walk upward from package/CWD) |
| `MCP_HTTP_ENABLED` | Mount the remote MCP endpoint (Streamable HTTP) on the web server at `/mcp/{token}` for claude.ai custom connectors / Claude mobile (spec #78). Inert until a user mints a token from Settings; set `false` to opt out | `true` |
| `MCP_TOKEN_TTL_DAYS` | Lifetime of a remote MCP token in days; rotating resets it. `0` = never expires (spec #78 Phase 2) | `90` |
| `MCP_TOKEN_REQUESTS_PER_MINUTE` | Per-token HTTP request limit on `/mcp/{token}`; above it the server answers `429` with `Retry-After` (spec #78 Phase 2) | `120` |
| `MCP_OAUTH_ENABLED` | Standard OAuth on the remote MCP server (spec #109): thestill acts as its own authorization server and `https://<host>/mcp` accepts bearer tokens, so readers connect by pasting the address and signing in. Needs `MCP_HTTP_ENABLED` and an `https` `PUBLIC_BASE_URL`. Personal `/mcp/{token}` URLs keep working | `false` |

## Security & Misc

| Variable | Description | Default |
|----------|-------------|---------|
| `URL_GUARD_ALLOWLIST` | Comma-separated hostnames exempted from the SSRF URL guard (e.g. a Dalston on `localhost`) | - (empty) |
| `EDITOR` | Editor opened by the facts-editing CLI command | `nano` |

## Configuration Hierarchy

1. Environment variables (highest priority)
2. `.env` file
3. Code defaults (lowest priority)

## Example .env

```bash
# Storage
STORAGE_PATH=./data

# Transcription
TRANSCRIPTION_PROVIDER=google
GOOGLE_APP_CREDENTIALS=/path/to/credentials.json
GOOGLE_CLOUD_PROJECT_ID=my-project
ENABLE_DIARIZATION=true

# LLM (for cleaning/summarization)
OPENAI_API_KEY=sk-...

# Episode management
MAX_EPISODES_PER_PODCAST=50
DELETE_AUDIO_AFTER_PROCESSING=false

# Cleaning (standalone clean-transcript stage uses LLM_PROVIDER above;
# the CLEANING_* vars only affect legacy inline cleaning during transcription)
LLM_PROVIDER=openai
OPENAI_MODEL=gpt-5.2
```
