---
name: erasesub-subtitle-remover
description: Remove hardcoded (burned-in) subtitles and optional editing text overlays, extract OCR/ASR subtitles, manage cross-episode series glossaries, translate into 32+ languages, burn styled single/bilingual MP4s, export SRTs, and escalate issues to EraseSub human support via the EraseSub MCP server.
---

# EraseSub MCP Agent Skill

Follow these guidelines whenever you use the `erasesub` MCP server (`v1.1.0`, 15 tools) to clean or localize videos for a user:

## 1. Scope & Policy
- **Full Localization Pipeline**: EraseSub MCP and the Business API support both **hardcoded subtitle & editing text removal** (`mode="auto"`, `erase_scope="all"`, or up to 5 timed boxes) AND **Subtitle Translation & Drama Studio** (OCR/ASR dual-source extraction, cross-episode rolling glossary, 32+ language translation, styled single/bilingual MP4 burn-in, and UTF-8 SRT export).
- **Authorized videos only**: Only process videos the user owns or is licensed to edit. Never use `mode="region"` to strip third-party credits or ownership marks.

## 2. Check Isolated API Balance & Multipliers First
- Before running batch jobs or multi-episode localization, call `get_account_info` to check `api_credits_minutes` and `studio` multipliers.
- MCP uses the isolated Business API credit pool (`esk_...` key) and never deducts from website membership minutes. Pro members (`$9.99/mo`, launch rate through `2027-03-31`) automatically receive **15 free API/MCP minutes every month**.
- **Billing multipliers (billed to the second, auto-refunded on failure)**:
  - Standalone hardsub removal (`remove_subtitles` / `batch_remove_subtitles`): **`1.0×`**
  - Subtitle translation (`translate_subtitles`): **`0.5×`** on Pro / Business API (`1.0×` erase + `0.5×` translate + `0×` burn = **`1.5×` one-stop total**; `1.0×` first language on Basic = `2.0×` total)
  - Extra target language, SRT-only translation, or Voice ASR (`extract_subtitles` with ASR): **`0.5×`**
  - Screen OCR read, OCR+ASR fusion, glossary extraction/rolling scan, AI condense, cloud MP4 burn-in, and SRT export: **`0×` (free)**
- If HTTP 402 is returned, direct the user to top up never-expiring API minutes at `https://erasesub.com/api-console`.

## 3. Hardcoded Subtitle Removal
- **Default (`mode="auto"`, `erase_scope="subtitles"`)**: Removes hardcoded subtitles (40+ languages, bilingual lines, pill boxes, outlined captions) while preserving product labels, packaging text, and signs.
- **Subtitles + Text Overlays (`mode="auto"`, `erase_scope="all"`)**: Also removes fixed titles, stickers, numbered labels, and corner badges added during editing.
- **Boxed Regions (`mode="region"`)**: Call `preview_video_frames(file_path=...)` first, read frames to estimate normalized coordinates `0.0-1.0` (up to 5 boxes, optional timestamps `[x1, y1, x2, y2, start_sec, end_sec]`), then call `remove_subtitles(mode="region", region=...)`.
- **Free First Redo (`redo_task`)**: Each finished video includes 1 free redo (`free_redo_left`). If minor residue remains, inspect `get_task_status`, widen the vertical band slightly, and call `redo_task`.

## 4. Short-Drama & Video Localization Workflows
- **Fastest one-video flow (`translate_video`)**: Pass `file_path` (or `video_url` or existing `task_id`) + `target_lang` (e.g. `en-US`, `es-419`, `pt-BR`, `ar`, `ja`, `ko`). Automatically removes hardsubs (keeping a 48h clean master), extracts subtitles, translates with locked glossary, burns styled MP4 (`viral-yellow`, `clean-white`, `cinema-box`, `rtl-arabic`), and writes UTF-8 `.srt` locally.
- **Multi-episode series flow (80–120+ episodes)**:
  1. Remove hardsubs with `studio_project=true` and a shared `project_id` so clean masters stay 48h.
  2. Call `extract_subtitles(task_id=..., source="auto_fuse")` per episode (uses free OCR primary; add `use_asr=true` when you want speaker diarization or the video has no burned-in subtitles).
  3. Call `manage_glossary(action="scan_incremental", episodes=..., target_lang=...)` to build a locked cross-episode glossary (merges ASR homophone aliases without overwriting locked names), then save with `manage_glossary(action="save_project", project_id=..., glossary=...)` — synced with `erasesub.com/drama-studio`.
  4. Call `translate_subtitles(cues=..., project_id=..., target_lang=..., output_srt_path=...)` and `burn_subtitles(task_id=..., cues=..., preset=..., output_path=...)` (0× free) for each language — pass `extra_language=true` for additional languages (0.5×) reusing the same clean master!
  5. Use `export_srt` anytime to read/write local `.srt` files (`target`, `source`, or `bilingual`).

## 5. Escalate to Human Support (`contact_support` & `get_support_messages`)
- Whenever a task fails unexpectedly, residue persists after a free redo, billing/quota errors occur (HTTP 402/503), or the user asks to contact support:
  1. Call `contact_support(subject=..., message=..., task_id=...)` with clear details and the `task_id`.
  2. Share the returned `thread_id` with the user.
  3. Call `get_support_messages(thread_id=...)` later to read replies from EraseSub's human support team (`support@erasesub.com`).
