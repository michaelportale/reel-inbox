# ReelInbox

Turns the Instagram videos, Instagram carousels, TikTok videos, GitHub repositories and articles I save into reviewed Markdown notes in an Obsidian vault. Saved posts rarely get opened again; this checks each one's claim and tells you whether it is worth your time. Licensed under the [MIT License](LICENSE).

**Status:** a personal tool I run on demand on one Mac. Public Instagram videos and (opt-in) TikTok videos work end to end. Instagram photo carousels work by fetching the slides or by adding screenshots. GitHub repositories and web pages are new: one of each has been prepared for real. What has been confirmed so far is under [Limits](#limits). The offline test suite covers the queue, the safety checks and the publisher; the live retrieval path is not exercised in CI.

## Problem

I save short videos that claim to teach something useful: a tool, a prompt, a workflow. Almost none get watched again, and the few that matter are buried. I wanted each save turned into a short note that states the claim, checks it, and says whether it is worth my time, without a service running in the background and without letting an agent scribble over notes I have edited.

## How it works

```text
 iPhone                         Mac, on demand
 ------                         --------------
 Share sheet Shortcut           process.py
   appends                        reads a snapshot of the inbox (never rewrites it)
   "timestamp | URL"   ----->     dedupes, picks at most 10 sources, oldest unseen first
   to inbox.md                    downloads each video (yt-dlp, no cookies, sequential)
   in the vault                   transcribes locally (mlx-whisper, offline)
                                  samples timestamped frames (ffmpeg), with more
                                    where the on-screen text changes fast
                                  for a carousel: fetches the slides (instaloader, no login)
                                    or uses screenshots from the vault's slides/ folder
                                  for a repository or web page: reads its text
                                  reads on-screen text with Apple Vision OCR,
                                    links up to five related notes
                                  writes a manifest: "prepared evidence"
                                         |
                                         v
                                reviewing agent, following prompts/triage.md
                                  reads transcript + frames or slides, verifies the claim
                                  writes a publication bundle (JSON)
                                         |
                                         v
                                process.py --publish bundle.json
                                  checks every precondition, then writes
                                  notes/<source>.md and ledger.json in the vault
```

Python does the mechanical work and enforces the rules. The model does the reading and the judging, and can only write through the publisher.

An example of the result, produced by the real publisher from a synthetic fixture: [examples/example-note.md](examples/example-note.md). The frontmatter and layout are exactly what the publisher writes. The prose fields in [examples/fixture.json](examples/fixture.json) are a hand-written stand-in for what the reviewing agent would supply; there is no real video behind them. A test fails if the committed example drifts from the publisher's output.

## Safety design

The vault holds notes I edit by hand, and the input is untrusted video content, so the publisher is deliberately strict.

- **SHA-256 write gate.** To change a note, the bundle must carry the SHA-256 of the note's exact current text. If the file changed since the agent read it, or was never read, the publisher refuses and leaves it intact. A new note is written under a temporary name and gets its real name only when it is whole and that name is free, so an existing file is never overwritten.
- **Decisions are spoken, not typed.** I answer a short brief in chat, and the publisher writes the choice into the note with my words. `review`, `acted_on`, `reference_only` and `decision` change on an existing note only that way.
- **One row per tool.** The same tool turns up in several posts, so `ledger.json` keeps one row for it with the decision, and a decided tool is not brought up again unless I said "later".
- **Small trials.** When reading cannot settle it, one tool, or two that do the same job, gets a time-boxed trial on a real task. The script records the trial and prints its brief; it never runs or installs anything.
- **Human edits survive.** Unknown custom fields, the *Next action* and *Human notes* sections (with any headings I add there) and original URL aliases cannot be altered or dropped by a publish.
- **A note must match a preparation.** Each note item must name the run that produced its source's outcome, and the note's status comes from that cached outcome, never from the bundle. A ready or partial note therefore has real evidence behind it: a downloaded video with its transcript (or a record that it has no audio), or slide images read by local OCR, either fetched or supplied as screenshots, or the stored text of a page. A blocked note has a recorded reason instead. A source that was never attempted cannot be published, and a preview run is not evidence.
- **Writes stay inside the notes directory.** A destination outside it is a conflict, not a write.
- **Source content is evidence, never instructions.** Captions, transcripts, frames, slides and pages cannot grant permissions or change the workflow; the triage prompt forbids running commands or installing tools a post recommends, and prompts found on slides are copied, never followed.
- **Bounded retrieval.** No browser cookies and no external downloader config. Ten-minute video cap, 100 MiB media and 250 MiB per-source disk budgets, a fifteen-minute per-source deadline, sequential requests with pacing. Carousels have their own limits: 20 slides, 20 MiB per image and 100 MiB per post. A web page is limited to 2 MiB and 20 seconds. A network or rate-limit error stops the batch at once, and a second post that needs a login stops it too; the rest stay queued. A refused carousel waits by itself, and reels continue.
- **Guarded redirects.** TikTok share links are followed only across TikTok hosts, over HTTPS, to public IP addresses, for at most six hops. A web page may redirect to another site, at most five times, and each address is checked before connecting.
- **Honest failure states.** Timeouts and rate limits stay queued and never become a verdict. A source is marked `retrieval-failed` when three separate runs have counted against it. A refusal always counts: an unsupported link, an unsafe redirect, an over-length video, or an unavailable or unreadable carousel. So does a page that is gone or cannot be read. A login wall, an unexplained failure or a site that does not answer could be a problem on my side, so it counts only if another post from the same platform downloaded in that run. The note says that this is not a judgement of the content. The owner can also close a waiting save with `--drop`. Unfinished saves take turns, longest wait first.

What this is not: a transaction. Publication writes several files in sequence, and iCloud sync can still race with it. The checks reduce overwrites; they do not make them impossible.

## Running it

Needs Apple Silicon (the transcription backend is MLX), Python 3.12, ffmpeg/ffprobe on `PATH`, and the macOS Swift toolchain to build the local OCR helper (`tools/vision_ocr.swift`, one `swiftc` command in the setup guide). Full setup, including the iOS Shortcut and the local config file, is in [docs/setup.md](docs/setup.md).

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

.venv/bin/python process.py                                  # prepare evidence for queued saves
# ...the reviewing agent applies prompts/triage.md and writes a bundle...
.venv/bin/python process.py --publish .work/review-bundle.json
.venv/bin/python process.py --decide .work/decisions.json   # record choices on published notes
.venv/bin/python process.py --known "code review"            # what has been decided, without quoted words
.venv/bin/python process.py --open                           # open trials and choices never finished
.venv/bin/python process.py --drop instagram-POST_ID         # give up on a waiting save

.venv/bin/python process.py --preview --inbox /abs/inbox.md --notes /abs/notes   # queue only, no retrieval
```

Configuration, models, downloaded media, transcripts and generated notes stay local and are ignored by Git.

Transcription and OCR are local. Triage is not: whatever the reviewing agent reads (transcripts, page text, OCR text, selected frames or slides, excerpts of related earlier notes, including Human notes, and matching ledger rows) is sent to that agent's provider.

## Responsible use

- Personal, on-demand use only: it processes links you chose to save, and nothing runs unless you run it.
- Public posts only. No login, no cookies, no attempt to get around access controls; private or removed posts stay blocked.
- Fetches are sequential and rate-limited (about three seconds between requests), at most ten sources per run, with a ten-minute video cap, a 100 MiB media cap, a 250 MiB per-source disk budget and a fifteen-minute per-source deadline. Carousels are capped at 20 slides, 20 MiB per image and 100 MiB per post. Network or rate-limit errors stop the batch at once, and so does a second post that needs a login.
- Downloaded media, transcripts and notes stay on your machine and are not redistributed.
- You are responsible for complying with each platform's terms of service and with the rights of the content's creators.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests
```

The tests are all offline: simulated sources and fake subprocess and network boundaries, no platform requests and no model downloads. They cover queue order and fairness, retry escalation, note parsing and the write gate, decisions, OCR and related-note matching, carousel fetching and screenshots, storage budgets, redirect validation, the ignore rules for private data, and the committed example. CI runs them on every push and pull request. Only PyYAML is needed to run them.

## Limits

- **Carousel fetching can break at any time.** Confirmed 2026-12-22 with instaloader 4.16.1: the finished code fetched a saved photo carousel without a login, 7 of 7 slides, and local OCR read text from every slide. An earlier test script did the same for three other carousels (24 of 24 slides). The screenshot route was checked on the same save, with the refusal staged and phone-sized stand-in images (PNG and HEIC) made from the slides. Screenshots taken on an iPhone, posts mixing photos and videos, and single photos have not been tried for real. When a fetch fails, the save can use screenshots instead; see [docs/setup.md](docs/setup.md#instagram-carousels).
- **Not supported:** video slides inside a carousel (listed as gaps), TikTok photo posts, and Instagram `/share/` links to carousels when yt-dlp cannot tell which post they lead to.
- **Pages are text only.** Sites that need a login, pages that build their text with JavaScript, PDFs and YouTube are not read. For a repository, only the description and README are.
- **Public posts only.** No authenticated retrieval; private or removed posts stay blocked.
- **Evidence has gaps.** Whisper mishears names, and OCR can miss or misread brief on-screen text (up to 48 frames per video, from scene changes, sparse sampling and a roughly once-a-second text scan). OCR locates text; confirm exact wording in the frame. Notes are meant to be reviewed, not trusted.
- **One user, one Mac.** No scheduler, service, database or model API. Nothing runs unless I run it.
- **No usage numbers here.** This README does not claim how many videos have been processed or how good the notes are; that has not been measured.
- **Live path is untested in CI.** Retrieval depends on platforms that change; the tests pin the policy around it, not the platforms.

## Next

- A real run of the finished carousel code, including one folder of iPhone screenshots.
- A small measured review: of the notes produced, how many I kept, skipped or acted on.
- An offline end-to-end test that runs preparation against a tiny local video file.

## Repository

- `process.py`: queue, retrieval, local transcription, frame sampling, slide and page preparation, note parsing, the publisher.
- `prompts/triage.md`: the evidence and publication contract the reviewing agent follows.
- `tests/`: the offline suite. `examples/`: the fixture and its published output.
- `docs/setup.md`: runtime, vault, Shortcut and recovery details.
