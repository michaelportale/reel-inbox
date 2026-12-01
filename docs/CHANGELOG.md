# Changelog

## 2026-11-11 — TikTok support and private-data exclusions
- Added opt-in TikTok video preparation (canonical and guarded share-link resolution, numeric ID deduplication) reusing the Instagram pipeline.
- Added media-kind metadata, a global request pacing clock, Retry-After handling and monitored per-source budgets.
- Strengthened .gitignore exclusions for captures, transcripts, media, models and credentials.
- Image/mixed carousel support stays deferred: public metadata reached an Instagram login redirect, so the OCR pipeline is not enabled.

## 2026-10-19 — Media expansion decision
- Authorized implementing the audited media expansion plan (TikTok videos, carousel feasibility) with live feasibility gates and existing protections kept.
- Outcome: TikTok enabled locally after real saved-video preparations; local test suite passed; no authentication or automatic retry enabled.

## 2026-10-16 — Initial implementation
- Added the on-demand pipeline: Shortcut-written inbox, `process.py` preparation, `prompts/triage.md`, guarded note and three-item digest publication.
- Queue fairness: at most ten sources per run, never-attempted first, three separate-run ambiguous failures to block.
- Added synthetic tests and setup documentation; Python 3.12 virtualenv with yt-dlp, mlx-whisper and PyYAML.
