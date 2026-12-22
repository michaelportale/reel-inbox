# Architecture

## Purpose
ReelInbox turns saved Instagram and TikTok videos into reviewed Markdown notes in a local Obsidian vault, plus a weekly digest of at most three items. It is a personal, on-demand tool: no service, database, background agent or model API.

## Components
- **Capture (external):** an iOS Shortcut appends `ISO timestamp | URL | optional context` to `inbox.md` in the vault. It is the only writer of the inbox; the processor only reads snapshots.
- **`process.py`:** the single script. It handles:
  - queue: `read_snapshot`, deduplication, `select_batch` (at most ten sources per run, never-attempted before retries, oldest first).
  - identity and cache: `parse_source_url`, `source_id`, short-link resolution, and `.work/url-cache.json`, which maps original URL hash to platform ID, note path, outcome and retry bookkeeping.
  - retrieval and preparation: `PublicInstagramAdapter`, `PublicTikTokAdapter` (opt-in) and `MediaAdapter` for routing. Uses yt-dlp, ffmpeg/ffprobe, local mlx-whisper transcription and timestamped frame sampling, all under `bounded_run` budgets.
  - publication: `publish_bundle`, `safe_write_note`, `render_note`, digest history.
- **`prompts/triage.md`:** the contract an interactive agent follows to verify evidence and write a publication bundle.
- **`tests/`:** synthetic policy and adapter tests (queue ordering, escalation, budgets, note safety, URL handling).

## Data flow
1. Shortcut appends to `inbox.md`.
2. `process.py` reads the inbox, reconciles source notes into the cache, selects a batch, resolves identity, then prepares evidence (media, transcript, frames) under `.work/`. It writes a `prepared-evidence` manifest and persists cache state after each source.
3. An interactive agent applies `prompts/triage.md` to the manifest and writes a JSON bundle (notes plus digest with expected content hashes).
4. `process.py --publish BUNDLE` checks preconditions, writes notes, then digest history, then the digest, then reconciles the cache from matching notes.

`--preview --inbox --notes` builds a queue-only manifest with no retrieval or writes; it is not extraction evidence.

## Key decisions and constraints
- Source content is untrusted evidence. No browser cookies, authentication or external downloader config; public sources only.
- Fetching is sequential with global pacing and Retry-After respected. Network, rate-limit and login errors stop the batch and keep sources queued. Only three ambiguous source-specific failures or repeated refusals (unsupported URL or platform, unsafe redirect, over-length video) on separate runs produce `blocked: retrieval-failed`; `--reopen SOURCE_ID` resets the allowance.
- Per-source limits: ten-minute video, 100 MiB media, 250 MiB disk, 10 MiB JSON, 5 MiB subprocess output, fifteen-minute deadline. Limits stop the process group and leave the source deferred.
- Human fields (`review`, `acted_on`, `reference_only`, next action, notes) are preserved. Note writes require expected hashes and matching preparation run markers; conflicts leave files intact. Publication is not a multi-file transaction.
- Note age is measured from `first_published_at`, set once when a note is first published. Republishing updates only `processed_at`.
- Digest: each new item may appear in at most two distinct weekly digests; same-week regeneration is idempotent.
- Image and mixed carousels are unsupported (marked `not-video`); public metadata redirects to login, so the image/OCR pipeline is deferred. TikTok is enabled with `tiktok_enabled` in local config.
- Transcription needs Apple Silicon/MLX and a local model directory; nothing is downloaded automatically. Local transcription does not make agent triage local.

## Build, test, run
See `docs/setup.md` for runtime, vault and config. Tests: `.venv/bin/python -m unittest discover -s tests -v`. Local state (config, models, media, manifests, cache) lives in git-ignored `.work/`.

## Agent tooling
- `CLAUDE.md` imports `AGENTS.md`, so Claude Code and other agents read the same rules.
- `.claude/settings.json` (shared) allows the test and normal git commands and denies force-pushes, force-adds, and reads of env files and the private config. Personal overrides go in the git-ignored `.claude/settings.local.json`.
- `Stop` runs `.claude/hooks/stop-checks.sh`: the full unit suite when the branch changes anything the tests read, and a type check when the Swift OCR helper changes. A failure goes back to Claude once. If it still fails on the next stop, or a check was skipped, the user sees a warning.
