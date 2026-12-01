# ReelInbox

An on-demand Instagram/TikTok-to-Markdown workflow for a local Obsidian vault.

An iOS Shortcut appends a timestamp and original URL to an inbox. A Python script prepares media, local transcripts and timestamped Apple Vision OCR from selected frames. An interactive agent reviews that evidence and publishes source notes plus a digest of at most three recommendations.

## Components

- `process.py`: bounded sequential retrieval, identity/cache handling, local transcription, frame sampling, safe note publication and digest history.
- `tools/vision_ocr.swift` reads local frame images. Build it once with the macOS Swift toolchain as described in setup.
- `prompts/triage.md`: evidence verification and publication contract for an interactive agent.
- `tests/`: synthetic policy and adapter tests; no network or model downloads.
- `requirements.txt` and `.python-version`: project runtime dependencies.

## Setup and use

See [technical setup](docs/setup.md). Runtime configuration, models, downloaded media, transcripts, capture logs, profiles and generated notes remain local and are ignored by Git.

```sh
.venv/bin/python process.py
.venv/bin/python process.py --publish .work/review-bundle.json
.venv/bin/python -m unittest discover -s tests -v
```

The first command prepares evidence; it does not perform reasoning or publish notes. An interactive agent applies the triage prompt and creates the publication bundle. Processing stays on demand; no service, database, background agent or model API integration is included.

Transcription and OCR run on the Mac. Evidence supplied to an interactive model, including OCR text and selected verification frames, is transmitted under that provider's data boundary.

## Behavior

- Read the append-only inbox without modifying rows; deduplicate before selecting at most ten sources.
- Prefer oldest never-attempted sources before retries. Fetch sequentially and stop a batch on network, rate-limit or login errors.
- Reuse completed assets and resolved identities. Keep temporary failures queued. Escalate only qualified source-specific failures across separate runs.
- Preserve human review fields, next actions and notes; reject observed write conflicts.
- During preparation, match each source against earlier source notes using artifact references and shared terms. Up to five related notes give triage a way to spot repeats, earlier decisions and conflicting claims. Their excerpts, including Human notes, share the interactive provider's data boundary when used in triage.
- Record digest history in source notes. A new item can appear in two distinct weekly digests, and same-week regeneration is idempotent. A footer shows open decisions and queue health as of publication. Its links do not use a digest appearance.

Public Instagram videos and opt-in TikTok videos use the same local preparation pipeline without browser cookies. TikTok accepts canonical video URLs and guarded app share links. Enable it with `"tiktok_enabled": true` in local configuration after a live smoke check. New video preparations combine scene changes and sparse uniform sampling within a 24-frame cap. OCR helps locate artifacts for visual confirmation. Legacy receipts remain usable. Image and mixed carousel retrieval is still deferred at the public login redirect. Conflict checks reduce overwrites but are not an iCloud transaction guarantee.
