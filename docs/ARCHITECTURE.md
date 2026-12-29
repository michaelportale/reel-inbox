# Architecture

## Purpose
ReelInbox turns saved Instagram videos and carousels, TikTok videos, GitHub repositories and web articles into reviewed Markdown notes in a local Obsidian vault. It is a personal, on-demand tool: no service, database, background agent or model API.

## Components
- **Capture (external):** an iOS Shortcut appends `ISO timestamp | URL | optional context` to `inbox.md` in the vault. It is the only writer of the inbox; the processor only reads snapshots.
- **`process.py`:** the single script. It handles:
  - queue: `read_snapshot`, deduplication, `select_batch` (at most ten sources per run, untried saves first, oldest first, then retries by last attempt).
  - identity and cache: `parse_source_url`, `source_id`, short-link resolution, and `.work/url-cache.json`, which maps original URL hash to platform ID, note path, outcome and retry bookkeeping.
  - retrieval and preparation: `PublicInstagramAdapter`, `PublicTikTokAdapter` (opt-in), `InstagramSlideAdapter` for image posts, `PageAdapter` for GitHub repositories and web pages, and `MediaAdapter` for routing and request spacing. Uses yt-dlp, ffmpeg/ffprobe, local mlx-whisper transcription and timestamped frame sampling, all under `bounded_run` budgets. Slides are fetched by instaloader in a separate worker process (`fetch_slides`).
  - publication: `publish_bundle`, `safe_write_note`, `render_note`.
  - decisions: `checked_decision`, `apply_decision`, `record_decisions` (`--decide`).
  - ledger: `load_ledger`, `merge_items`, `write_ledger`, `known_items` (`--known`).
  - trials: `apply_trials`, `trial_brief`, `open_trials`, `check_new_trial_choices`.
  - follow-up: `open_items` (also `--open`).
- **`prompts/triage.md`:** the contract an interactive agent follows to verify evidence and write a publication bundle.
- **`tests/`:** synthetic policy and adapter tests (queue ordering, escalation, budgets, note safety, URL handling).

## Data flow
1. Shortcut appends to `inbox.md`.
2. `process.py` reads the inbox, reconciles source notes into the cache, selects a batch, resolves identity, then prepares evidence (media, transcript and frames, slide images, or page text) under `.work/`. When a slide fetch fails and screenshots could help, it also creates an empty folder in the vault's `slides/`. It writes a `prepared-evidence` manifest and persists cache state after each source.
3. An interactive agent applies `prompts/triage.md` to the manifest and briefs the owner in chat, then writes a JSON bundle (notes with any decisions, with expected content hashes).
4. `process.py --publish BUNDLE` checks preconditions, including that screenshots have not changed since preparation, writes notes, then `ledger.json`, then reconciles the cache from matching notes. It prints the counts, and the agent gives the run summary in chat.

A later choice on a published note goes through `process.py --decide FILE`, which rewrites only its frontmatter and needs no model or network.

`ledger.json` at the vault root holds one row per tool across posts, with the owner's decision. Bundles and `--decide` files add to it, the manifest lists matching rows as `known_items` on each pending entry and every recorded job as `jobs`, and `process.py --known TEXT` reads it without printing the owner's words.

The ledger also holds trials: one tool, or two with the same job, tried for a set time. The same files open and close them, after their items and in the same ledger write. The command prints a brief built from reviewed fields, the manifest lists `open_trials`, and the trial itself runs elsewhere.

The manifest's `open_items` lists choices that were never finished: put off, chosen for trial without one, tried without a decision, saves kept without use, or undecided. Tools marked `adopt` in the ledger are not listed. `process.py --open` prints it with the open trials. Both are read only and leave out the owner's words.

`--preview --inbox --notes` builds a queue-only manifest with no retrieval or writes; it is not extraction evidence.

## Key decisions and constraints
- Source content is untrusted evidence. No browser cookies, authentication or external downloader config; public sources only.
- Fetching is sequential with global pacing and Retry-After respected. `RULES` in `process.py` holds one row per failure kind: whether it stops the batch, how it can close a save, whether it takes a turn, and the advice shown to the owner. A kind without a row never stops the run or closes a save. Network and rate-limit errors stop the batch at once, and a second post that needs a login stops it too. A redirect to the login page counts as `login` even when its message mentions a rate limit, because only an HTTP 429 proves one. The last error line of a failed download is kept as `error_detail`, without link queries, link logins or the home-folder path, and shown as `detail` under `waiting`.
- `blocked: retrieval-failed` comes from three refusals on separate runs (unsupported URL or platform, unsafe redirect, over-length video, `post-unavailable`, `carousel-not-readable`), or from a `login` or `ambiguous` result in a proven run that makes three counted runs (the count is shared with refusals), or from `--drop SOURCE_ID`, which the owner asks for. `--reopen SOURCE_ID` resets the allowance. A reopened save that already has a note is never closed this way: the refresh is cancelled and the note's outcome stands.
- A run is proven for a failed save when another post on the same platform had its media or slides downloaded in that run. Reused files, cached metadata and screenshots do not count. The mark is the `Downloaded` result type and a `downloaded` flag on the manifest attempt, so no receipt or cache carries it into a later run. Proof is counted once, at the end of the run.
- Unfinished saves that have been tried take turns, longest wait first, so failing ones cannot hold the ten slots. A rate limit, lost network or skipped slide fetch keeps a save's place. The manifest's `waiting` lists them with their saved date and advice.
- Per-source limits: ten-minute video, 100 MiB media, 250 MiB disk, 10 MiB JSON, 5 MiB subprocess output, fifteen-minute deadline. Fetched slide posts: 20 slides, 20 MiB per image, 100 MiB per post. Limits stop the process group and leave the source deferred.
- Decision fields (`review`, `acted_on`, `reference_only`, `decision`) change only with a decision that quotes the owner (`said`), and every decision is checked before the first write. Choices: `decline`, `later`, `reference`, `trial`, `adopt`. Something not mentioned stays undecided.
- A ledger row is keyed by its link, or by name when there is none. A link holds one name, so another tool in the same GitHub repository is recorded by name only. Items, decisions and notes are all checked before the first write, notes are written first, and the ledger is written last and only if it has not changed since it was read. Running the same bundle or `--decide` file again finishes an interrupted write: a note that already holds the result, apart from `processed_at`, is left alone. A damaged ledger stops preparation; it is never treated as empty.
- A trial's id is its opening date and question. Opening with identical fields finds the stored trial, whose brief is printed only while it is open, and closing with identical values changes nothing, so reruns are harmless. A brief carries only the question, tool names and links, time limit, success test and a line to ask before installing. A new trial needs a `next_step` and a `due_on` within 14 days, and at most two are open at once. A new `trial` choice needs a trial that is open or closed that day or later, unless it carries `used_on`; choices and trials stored before this rule still load. Trials follow a name-only row when it gains a link. Closing a trial never changes a tool's decision.
- Human fields (next action, notes, custom fields) are preserved, including text under headings the owner added to the last two sections: a protected section ends only at the other protected heading or the end of the note. Note writes require expected hashes and matching preparation run markers; conflicts leave files intact. A new note is written under a temporary name and hard-linked to its final one, so it is never half-written and never replaces a file; a disk without hard links gets an exclusive create instead. Publication is not a multi-file transaction.
- Note age is measured from `first_published_at`, set once when a note is first published. Republishing updates only `processed_at`.
- There is no digest file. A bundle that still lists digest items is refused, an existing `digest.md` is never read or changed, and `digest_weeks` on older notes is kept as history.
- Instagram image posts have two ways in: a login-free fetch, or screenshots the user puts in the vault's `slides/` folder. If the folder already holds images when a save is prepared, they are used and nothing is fetched. The tool copies them and never changes the originals. A `slides/` folder that cannot be read counts as having no screenshots, so other saves carry on, and the run reports it.
- `/p/` links try slides first, and `/reel/`, `/reels/` and `/tv/` links try video first. Each can fall back to the other path. A `/share/` link is resolved by yt-dlp and then handled like a `/reel/` link to that post. If yt-dlp finds no video and gives no post ID, the save closes as `not-video`. A `/p/` video whose download finished in an interrupted run resumes without a slide request.
- A refused slide fetch (`carousel-fetch-unavailable`) never closes a save and does not stop the batch. After two different posts are refused in one run, that run makes no more slide fetches, and the saves it passes over wait as `carousel-fetch-skipped`. A skipped post has not had its turn, even if its video attempt then fails.
- Video frames come from scene cuts and coverage points (at most 24), then one ffmpeg pass at about one frame per second (`scan_times`) whose images are kept only for text the others missed (`frames_worth_adding`, at most 24 more). A word counts when two neighboring scan frames have it; after that, a single frame is still kept if it has 20 or more words not yet in the evidence, which is a whole card rather than a misread. The scan works in `text-scan/` inside the run folder, which is removed afterwards, and has its own 60 seconds inside the source deadline; its failure (including a pass with no images, or kept images that cannot be moved) adds a gap and keeps the first frames. Slide posts are not scanned.
- Slide evidence uses the same `frames` and `ocr.json` as video, with `slide` in place of `seconds`. Fetched posts record the expected slide count; screenshots record null, so they are always `partial`.
- Slide fetching was confirmed 2026-12-22 with instaloader 4.16.1: one saved photo carousel with the finished code, and three others with an earlier test script.
- A link to any page inside a GitHub repository has the ID `github-<owner>--<repo>`. Any other HTTPS page on a DNS host name is `url-<hash of the saved link>`, the ID unsupported links always had, so a link closed earlier stays closed. A save already filed under a `url-` ID keeps it. YouTube, `http://` links and IP addresses stay unsupported.
- Pages are read with one GET per hop (`https_get`), pinned to an address that passed `is_public_address`, with no cookies or token. Every redirect is checked the same way before connecting: HTTPS only, at most five, never into Instagram, TikTok or YouTube. Limits: 2 MiB and 20 seconds for a whole request, `text/html` or `text/plain` only, at least 200 characters of text. An oversized page is refused, never cut, and the bytes are counted as they arrive, because the sizes an answer states cannot be trusted.
- A repository is read from `api.github.com` (repository, then README) and its redirects must stay there. GitHub allows 60 such requests an hour without a token; running out is a `rate-limit`, which stops the run like any other.
- A broken web page never stops a run. `page-unavailable` and `page-not-readable` (which includes 401 and 403) close after three runs, `page-unreachable` only after three proven ones. Losing `api.github.com` is `network` or `timeout`.
- Page evidence is `assets/<id>/<run>/page.json`, held to its path and hash by `verify_page_evidence`. It has media kind `page`, which is left out of the carousel shares. `page_text` drops a script, menu, header or footer only when its own end tag closes it, so broken markup adds noise instead of losing the page.
- TikTok is enabled with `tiktok_enabled` in local config. Video slides and TikTok photo posts are not supported.
- Transcription needs Apple Silicon/MLX and a local model directory; nothing is downloaded automatically. Local transcription does not make agent triage local.

## Build, test, run
See `docs/setup.md` for runtime, vault and config. Tests: `.venv/bin/python -m unittest discover -s tests -v`. Local state (config, models, media, manifests, cache) lives in git-ignored `.work/`.

## Agent tooling
- `CLAUDE.md` imports `AGENTS.md`, so Claude Code and other agents read the same rules.
- `.claude/settings.json` (shared) allows the test and normal git commands and denies force-pushes, force-adds, and reads of env files and the private config. Personal overrides go in the git-ignored `.claude/settings.local.json`.
- `Stop` runs `.claude/hooks/stop-checks.sh`: the full unit suite when the branch changes anything the tests read, and a type check when the Swift OCR helper changes. A failure goes back to Claude once. If it still fails on the next stop, or a check was skipped, the user sees a warning.
