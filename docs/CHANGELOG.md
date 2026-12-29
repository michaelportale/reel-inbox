# Changelog

## 2026-12-29 - Choices come back until they are finished
- Why: the tool recorded choices and never brought them up again, and `trial` could be chosen with no trial behind it.
- The manifest lists `open_items`, and `process.py --open` prints them with the open trials. The review starts with them and asks: done, start now, or drop?
- A new trial needs a first step and an end date within 14 days, and only two can be open. A new `trial` choice is refused unless its trial is open or opens in the same file. Older trials and choices are left as they are.
- The 14 days, the limit of two and the five items per review are judgment calls, not measured values.
- Checked with synthetic tests, and `open_items` on a copy of 48 older notes and the 59 starting rows. Not tried on the real vault.

## 2026-12-29 - Login pages are no longer mistaken for rate limits
- Why: Instagram's redirect to its login page mentions a rate limit, so one such post stopped every run and could never close. A post ID containing 429 did the same.
- A login redirect is now a `login` failure: one does not stop a run, a second does, and it can close after three proven runs. Only an HTTP 429 or a plain rate-limit message is a `rate-limit`.
- The last error line of a failed download, transcription or slide fetch is kept and listed as `detail` under `waiting`.
- Checked with synthetic tests, using the wording in yt-dlp 2026.8.19. Not tried against Instagram.

## 2026-12-29 - certifi pinned
- Why: the installed 2026.7.22 trusts a certificate authority with compromised keys (GHSA-6q48-6c7w-9gw2, fixed in 2026.10.18). It is used by requests, which instaloader needs. Run the requirements install again.

## 2026-12-27 - YouTube left out
- YouTube links stay unsupported. The plan was to add them only if a public Short could be read without a login.
- Checked with `yt-dlp[default]` 2026.8.19, which adds `yt-dlp-ejs` 0.8.0, and Deno 2.7.4. YouTube refused the first request for a public Short's details with "Sign in to confirm you're not a bot".
- Only that one video was tried, on one network. Getting past the check would take account cookies or a workaround, and this tool uses neither.
- No code changed, and `requirements.txt` still asks for plain `yt-dlp`. To check again later, repeat Step 1 of Task 8 in `docs/plans/2026-12-27-review-conversation.md`.

## 2026-12-27 - A reopened share link keeps its note
- Why: a save published before its post was known has a `url-` ID. If a reopened link then gave up its post, the cache took the real ID and the note did not, so every later command stopped with "Note/cache identity conflict".
- The note is now recognized by its cached path and takes the real ID when its refresh is published. Its filename, Next action, Human notes and decision stay. A cache already stuck this way recovers on the next command, unless the post was also saved by its own link or already had another note. Those two still stop with the conflict, with the notes unchanged, and must be reconciled by hand.
- If the same post was also saved by its own link but has no note yet, both saves join under the existing note.
- If that post already has another note, both notes stay as they are and the reopened save waits as `already-noted` until it is dropped.
- A note whose link belongs to a different save is still refused.
- Ledger rows that name the old `url-` ID in `sources` keep it.
- Checked with synthetic tests only, not with real share links.

## 2026-12-27 - GitHub and article links
- Why: some saves are a repository or an article, not a post, and those links closed as unsupported.
- A link to any page in a GitHub repository is prepared from its description, license, last push date, archived flag and README. Other HTTPS pages are prepared from their text. Neither uses a login, cookie or token.
- New reasons a save waits: `page-unavailable`, `page-not-readable` and `page-unreachable`. None of them stops a run.
- Every address must be public, now also when an IPv6 address carries an IPv4 one. TikTok share links use the same check, and each of their redirects now waits three seconds too.
- Links that closed as unsupported stay closed. `--reopen` reads them now. YouTube is still unsupported.
- More GitHub pages, such as `/explore` and `/apps`, are no longer mistaken for repositories in notes and the ledger.
- Pages are left out of the carousel shares.
- A malformed page or answer costs only its own save, never the run, and no answer can send much more than the 2 MiB limit. A page is asked for with its query exactly as saved, apart from tracking parts.
- Tried on 2026-12-27, before that last fix: one public repository and one public article (which redirected) were prepared in a scratch folder. Both were ready with checked evidence, in about 10 seconds together. Everything else is checked with synthetic tests only.

## 2026-12-27 - Closer reading of text-heavy videos
- Why: videos that flash a new list card every second or two lost much of their on-screen text.
- Videos get a second pass at about one frame per second. Up to 24 more frames are kept where they show text the first frames missed, so evidence holds at most 48. Older preparations still verify.
- The scan has 60 seconds. If it does not finish, the first frames are kept and the gap says so.
- A repo or link read from only one video frame, and not in the caption or transcript, is marked `seen_once`.
- A frame is kept for text seen in two neighboring samples, or for 20 or more new words in a single sample.
- If the text helper exits with an error during this pass, the first frames are kept too.
- Tried on nine saved videos: on-screen words found that were in neither speech nor caption rose from 65% to 93%, at 5 to 17 more seconds per video. The 20-word rule was tuned on those same videos, so expect less on others. Unit tests are synthetic.

## 2026-12-27 - Dead saves no longer block retries
- Why: one post that always needed a login stopped every run before the posts behind it, and posts that always failed for an unclear reason held all ten slots forever.
- One login wall no longer stops the run; a second different post does.
- Login and unexplained failures now close as `retrieval-failed` after three counted runs. Such a failure counts only if another post from the same platform downloaded in that run; refusals share the count.
- Every unfinished save takes turns, longest wait first. The manifest lists them under `waiting` with the saved date and advice.
- `process.py --drop SOURCE_ID` closes a waiting save when the owner says so.
- A reopened save that already has a note keeps it when it is dropped or fails three times. Only the refresh ends.
- Checked with synthetic tests only. Not tried on the real vault.

## 2026-12-27 - Small trials
- Why: some keeps are only settled by trying the tool, and two tools with one job are best compared on the same task.
- Bundles and `--decide` files take `trials`: open one (one or two tools, 5 to 240 minutes, a success test and a project name) or close it with a result and an optional winner. Both need the owner's words.
- The command prints a brief for each open trial the file opens. The tool starts and installs nothing, and closing a trial decides nothing about its tools.
- The manifest lists `open_trials`. Rows from `known_items` and `--known` carry a `key`.
- Checked with synthetic tests only. Not tried on the real vault.

## 2026-12-27 - One ledger of tools
- Why: many posts are lists of tools, and the same tool turns up again and again. A decided tool should not be brought up twice.
- `ledger.json` at the vault root holds one row per tool: link, job, finding, source posts, decision and earlier decisions. Bundles and `--decide` files add to it with `items`.
- Each pending entry in the manifest lists `known_items`. `process.py --known TEXT` prints matching rows without the owner's words. Both also list every recorded job under `jobs`.
- Running the same bundle or `--decide` file again now finishes an interrupted write instead of reporting a conflict.
- Misspelled note, decision, item or top-level payload fields and a missing `source_id` are refused with a clear message.
- A ledger that iCloud has not downloaded yet is reported, not treated as empty.
- An item that would give one tool another tool's decision (same repository link, or one name-only row and several links) is refused, as is text the ledger cannot store.
- Checked with synthetic tests only. Not tried on the real vault. Starting rows from earlier decisions are not filled in yet.

## 2026-12-27 - Weekly digest retired
- Why: decisions now happen in the conversation, and saves arrive slower than a weekly digest assumes.
- The publisher no longer writes `digest.md`. A bundle that still lists digest items is refused before anything is written. An existing `digest.md` is never read or changed.
- The counts it showed are in the `summary` that `--publish` prints, and the agent reports them in chat. The links to kept-pending notes and the count of saves unreviewed after two digest weeks are gone.
- Older notes keep `digest_weeks`, which is still checked and cannot be changed. New notes do not get it.
- Checked with synthetic tests only. Not tried on the real vault.

## 2026-12-27 - Decisions in the write-up
- Why: recording a choice meant opening a note and filling in fields. The owner now says it in chat and the publisher writes it down.
- A bundle note can carry a `decision`, and `process.py --decide FILE` records one on a published note without changing its text. Each keeps the owner's words and the date.
- Choices are `decline`, `later`, `reference`, `trial` and `adopt`. They set `review` and `reference_only`; `used_on` sets `acted_on`.
- `--decide` does not index earlier notes. `--publish` reports `decisions_recorded` too.
- Without a decision, a publish still cannot change those fields. Saves the owner did not mention stay undecided.
- A new note gets its name only once it is fully written, and text a note cannot store is refused before any write. An unreadable note is named in the error.
- The end of the frontmatter is now a line that is exactly `---`, so quoted words containing dashes cannot cut it short.
- Checked with synthetic tests only. Not tried on the real vault.

## 2026-12-27 - Deferred carousel edge cases
- Why: six narrow problems were left open when carousel support landed (issues 16 to 21). Each was reproduced with a failing test first.
- Share links: a `/share/` link to a carousel is now read when yt-dlp can tell which post it leads to, and a share save that closed as `instagram-POST_ID` can be reopened. A link that gives no post ID still closes as `not-video`. Not tried with a real share link.
- Clearer causes: a slide that cannot be written waits as `local-slide-write-error`. A post whose images OCR cannot read waits as `slide-images-unreadable` and gets a screenshot folder. An instaloader older than the pinned version is reported as `local-fetch-setup-error`, and nothing is requested.
- A `/p/` video that was already downloaded resumes without asking Instagram for slides.
- A `/reel/` save that once used slides keeps taking turns when later runs fail on the video path.
- Changed screenshots no longer reset a save that has left the inbox. Its evidence is kept and reported as unavailable.
- `waiting_slides` also lists saves whose folder could not be created, with `folder` set to null. A save reset because its screenshots changed shows `screenshots-changed`.
- A note with reordered owner sections and no final newline can be republished.

## 2026-12-22 - Instagram carousel support
- Why: saved carousels closed as `not-video`, although they often hold tool lists and complete prompts. The owner asked for them directly, so the rule that waited for a one-third carousel share is gone.
- Carousels and single photos now become evidence in two ways: a login-free fetch with instaloader, or screenshots in the vault's `slides/` folder when a fetch fails. Run the requirements install again for the new dependency.
- A refused fetch never closes a save and does not stop reels. Unavailable or unreadable posts still close after three separate runs. Existing `not-video` notes stay closed unless reopened.
- After two refusals a run stops asking Instagram. The saves it passes over wait as `carousel-fetch-skipped` and go first next time, so two refused posts cannot hold up a healthy one.
- A `slides/` folder that cannot be read no longer holds up other saves. The run reports it.
- Fixed an older bug: republishing a note dropped anything the owner had written after their own `## ` heading in Next action or Human notes. Those sections now end only at the other protected heading or the end of the note.
- Notes state how many slides were read and where they came from. List posts get a verdict per item, and prompt posts get the full text. Prompts found on slides are copied, never followed.
- Confirmed 2026-12-22 with instaloader 4.16.1: the finished code fetched a saved photo carousel without a login, 7 of 7 slides, and local OCR read text from every slide. An earlier test script did the same for three other carousels (24 of 24 slides). The note opened with "7 of 7 slides, fetched".
- Checked the screenshot route on the same save, in a temporary vault. The refusal was staged, and the images were phone-sized stand-ins made from the slides (six PNG, one HEIC). The save waited, the folder appeared, all seven images were read in order and left unchanged, and the note said "7 screenshots supplied, total unknown". A screenshot added late stopped publishing, and nothing was written.
- Checked one saved reel with the old and new code. The video, transcript, sampled frames and on-screen text were the same.
- Not tried for real: screenshots taken on an iPhone, an actual refusal by Instagram, posts mixing photos and videos, and single photos.
- Not supported: video slides, TikTok photo posts and `/share/` links to carousels.

## 2026-12-22 - Stop hook warnings
- Why: a live test showed two silent gaps. After blocking once, the Stop hook skipped its checks on the next stop, and a missing tool or environment skipped them with no visible message.
- The next stop now runs the checks again. It never blocks twice in a row, so it cannot loop, but the user sees a warning if a check still fails or was skipped.

## 2026-12-22 - Codex follows the Claude rules
- Why: Codex had none of this repository's own deny rules or end-of-turn checks.
- Codex now follows the same rules as Claude: `.codex/config.toml` runs `.claude/hooks/codex-guard.py`, which applies the deny list in `.claude/settings.json`, and the same Stop checks.
- Replaced em dashes in prose, comments and headings.

## 2026-12-21 - Shared Claude settings and Stop hook
- Why: without a `CLAUDE.md`, Claude Code never loaded `AGENTS.md`, and nothing stopped a turn from ending with failing tests.
- Added `CLAUDE.md`, `.claude/settings.json` and a Stop hook that runs the unit suite on changed code.
- `.gitignore` now covers the remaining personal agent files and local databases.

## 2026-12-20 - Retire dead saves and name the real provider
- Unsupported URLs or platforms, unsafe redirects and over-length videos now count toward the three-separate-runs rule and then become `blocked: retrieval-failed`. Before, they stayed queued and were retried on every run.
- The preparation manifest no longer says evidence goes to OpenAI. It names `agent_provider` from the local config, or says "the reviewing agent's provider" when that is unset.

## 2026-12-16 - Keep each note's first publish date
- New notes get `first_published_at`, which never changes; republishing updates only `processed_at`. An older note without the field uses its previous `processed_at` the next time it is republished.

## 2026-12-16 - Kill criterion evaluated: keep the full flow
- Result: 14 of 43 eligible notes were useful (32.6%), dating republished notes by first publication. Dated by `processed_at`, it is 8 of 33 (24.2%), because ten notes first published in October were republished in the 2026-12-15 run, which reset that field. Three saves were waiting in the queue.
- Decision: note age counts from first publication, because reprocessing does not make a note new. This rule was chosen after both rates were computed. Thresholds are unchanged.
- Outcome: above 25%, so keep the full flow, including full triage for habit, hobby and business reels.
- Check on 2027-01-15 whether any of the ten habit, hobby and business items chosen on 2026-12-15 were done.
- Evidence came from `profile.md` decisions and the owner's answers in a review session; use was not checked against logs. "Try" and "reference" decisions first made in that session were not counted.

## 2026-12-16 - Correction to the pre-registered kill criterion
- The entry below said it was written before anything was published. That was false: at least 33 notes had been published by 2026-10-20, and 48 exist after the 2026-12-15 run. No rate had been computed.
- Decisions are not recorded in note frontmatter: 47 of 48 notes are still `review: new`. Verdicts were given in agent-led review sessions on 2026-10-20 and 2026-10-21 that read the notes, and were written to `profile.md`. Counted from frontmatter alone the rate is near zero, which measures where decisions are written rather than whether the notes helped.
- What counts is unchanged: a note is useful if its tool or advice was acted on, or deliberately kept as reference. Where to look widens to note frontmatter, or a `profile.md` decision traceable to the note.
- Thresholds are unchanged. The 40-note evaluation point has passed: evaluate now with this correction, and do not restart the window.

## 2026-12-16 - Pre-registered kill criterion for the triage step
- Written before any source has been triaged or published, so no results have been seen.
- Evaluation point: 40 published notes or 8 weeks after the first publish, whichever comes first.
- Metric: the useful-outcome rate. Numerator: notes with `acted_on` set or `reference_only: true`. Denominator: published `ready`/`partial` notes at least 14 days old. Blocked notes are excluded, and `keep` alone does not count as useful.
- Below 10%: stop the triage step (capture only, or stop using the tool). 10–25%: shrink to capture, transcript and a one-line verdict. Above 25%: keep the full flow.
- Report the number of saves still waiting in the queue next to the rate.
- Changing a threshold takes a new dated entry with a reason; this entry is not edited.

## 2026-12-07 - Dead-code cleanup
- Dropped the unreachable `µg` owner exclusion because MEMORY_REPO only matches ASCII owners.

## 2026-12-01 - Public release preparation
- Added MIT LICENSE and a "Responsible use" README section describing the actual fetch limits.
- Made environment-specific wording in the triage prompt, setup guide and agent rules generic.

## 2026-11-11 - TikTok support and private-data exclusions
- Added opt-in TikTok video preparation (canonical and guarded share-link resolution, numeric ID deduplication) reusing the Instagram pipeline.
- Added media-kind metadata, a global request pacing clock, Retry-After handling and monitored per-source budgets.
- Strengthened .gitignore exclusions for captures, transcripts, media, models and credentials.
- Image/mixed carousel support stays deferred: public metadata reached an Instagram login redirect, so the OCR pipeline is not enabled.

## 2026-10-19 - Media expansion decision
- Authorized implementing the audited media expansion plan (TikTok videos, carousel feasibility) with live feasibility gates and existing protections kept.
- Outcome: TikTok enabled locally after real saved-video preparations; local test suite passed; no authentication or automatic retry enabled.

## 2026-10-16 - Initial implementation
- Added the on-demand pipeline: Shortcut-written inbox, `process.py` preparation, `prompts/triage.md`, guarded note and three-item digest publication.
- Queue fairness: at most ten sources per run, never-attempted first, three separate-run ambiguous failures to block.
- Added synthetic tests and setup documentation; Python 3.12 virtualenv with yt-dlp, mlx-whisper and PyYAML.
