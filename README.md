# ReelInbox

An on-demand Instagram/TikTok-to-Markdown workflow for a local Obsidian vault.

An iOS Shortcut appends a timestamp and original URL to an inbox. A Python script prepares media, local transcripts and timestamped frames. An interactive agent reviews that evidence and publishes source notes plus a digest of at most three items.

## Components

- `process.py`: bounded sequential retrieval, identity/cache handling, local transcription, frame sampling, safe note publication and digest history.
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

Local transcription does not imply local triage: evidence supplied to an interactive model is transmitted according to that provider's data boundary.

## Behavior

- Read the append-only inbox without modifying rows; deduplicate before selecting at most ten sources.
- Prefer oldest never-attempted sources before retries. Fetch sequentially and stop a batch on network, rate-limit or login errors.
- Reuse completed assets and resolved identities. Keep temporary failures queued. Escalate only qualified source-specific failures across separate runs.
- Preserve human review fields, next actions and notes; reject observed write conflicts.
- Record digest history in source notes. A new item can appear in two distinct weekly digests; same-week regeneration is idempotent.

Public Instagram videos and opt-in TikTok videos use the same local preparation pipeline without browser cookies. TikTok accepts canonical video URLs and guarded app share links; enable it with `"tiktok_enabled": true` in local configuration after a live smoke check. Image/mixed carousels remain unsupported: public carousel feasibility encountered a login redirect, so the planned image/OCR pipeline is not enabled. Transcription and sampled frames require review: names can be wrong and brief text can be missed. Conflict checks reduce overwrites but are not an iCloud transaction guarantee.
