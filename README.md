# EraseSub MCP Server & Agent Skill

[![EraseSub/erasesub-mcp MCP server](https://glama.ai/mcp/servers/EraseSub/erasesub-mcp/badges/score.svg)](https://glama.ai/mcp/servers/EraseSub/erasesub-mcp)


[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-erasesub-erasesub-mcp-957c3b1c/badge.svg)](https://www.tensorblock.co/mcp/servers/github-erasesub-erasesub-mcp-957c3b1c)

Official zero-dependency Python stdio **Model Context Protocol (MCP)** server (`erasesub_mcp.py`, v1.1.0) and **Agent Skill** (`SKILL.md`) for **[EraseSub](https://erasesub.com)** — automated **hardcoded (burned-in) subtitle & editing text removal** AND **end-to-end Subtitle Translation & Drama Studio** (on-screen OCR + Voice ASR extraction, cross-episode rolling glossaries, 32+ language translation, styled single/bilingual MP4 burn-in, and UTF-8 SRT export).

Works out of the box with **Claude Desktop**, **Claude Code**, **Cursor**, **Antigravity**, **Windsurf**, and any stdio MCP client — **Python 3.10+ stdlib only, zero `pip install` required**.

![EraseSub Before and After Demo](assets/demo-before-after.gif)
*Real, untouched EraseSub engine output. Demo subtitles added in post; footage: Mixkit.*

![EraseSub MCP & Business API Overview](assets/mcp-overview.png)

---

## Key Highlights

- **Zero dependencies**: Single stdlib-only Python file (`erasesub_mcp.py`, Python 3.10+). No virtualenvs, no third-party packages.
- **No blur, no mosaic, no cropping**: Spatio-temporal video inpainting reconstructs background frames cleanly at original resolution (up to 4K), frame rate, and audio track.
- **Keeps product labels intact**: Optical-flow separation removes fixed burned-in subtitles (40+ languages, bilingual lines, rounded pill boxes, outlined pop-in captions) while leaving moving packaging text and signs untouched.
- **Full Drama & Video Localization Pipeline (New in v1.1.0)**:
  - **Dual-source extraction**: On-screen OCR (`0×` free) + Voice ASR with speaker diarization (`0.5×`) + `auto_fuse` dual-source fusion.
  - **Cross-episode rolling glossaries**: Lock character names, titles, places, and props across 80–120+ episode series (`manage_glossary` with `scan_incremental`), synced directly with `erasesub.com/drama-studio`.
  - **32+ target languages & styled burn-in**: Context-aware translation with glossary locking, 0× AI condense, 0× cloud FFmpeg single/bilingual MP4 burn-in (`viral-yellow`, `clean-white`, `cinema-box`, `rtl-arabic`, or custom style), and 3-way UTF-8 SRT export.
  - **One-stop `translate_video` tool**: Remove hardsubs → extract → translate → burn MP4 → export SRT in a single tool call.
- **Folder batch & URL support**: Clean a single local video, a public URL, or an entire local folder concurrently (up to 100 concurrent jobs via Business API, 60 min / 2 GB per file).
- **Free first redo & AI-to-human support**: Every cleaned video includes 1 free redo, and your agent can open or read live EraseSub human support tickets with `task_id` directly in chat.

> **Authorized use only**: Only process videos you own or are licensed to edit.

---

## One-Prompt Setup (Recommended)

Paste this prompt into **Claude Code, Cursor, Antigravity, or Windsurf**:

```text
Install the EraseSub MCP server (https://erasesub.com/mcp/erasesub_mcp.py) and Agent Skill (https://erasesub.com/mcp/SKILL.md) with ERASESUB_BASE_URL=https://erasesub.com, then ask me for my esk_ API key to finish setup.
```

---

## Manual MCP Configuration

1. Get your `esk_...` API key at [erasesub.com/api-console](https://erasesub.com/api-console) *(Pro members automatically get MCP/API access + **15 free API/MCP minutes every month**)*.
2. Clone this repo or download `erasesub_mcp.py`.
3. Add to your MCP client config (e.g. `claude_desktop_config.json`, `.cursor/mcp.json`, or Windsurf/Antigravity MCP settings):

```json
{
  "mcpServers": {
    "erasesub": {
      "command": "python",
      "args": ["/absolute/path/to/erasesub_mcp.py"],
      "env": {
        "ERASESUB_BASE_URL": "https://erasesub.com",
        "ERASESUB_API_KEY": "esk_your_api_key_here"
      }
    }
  }
}
```

---

## Available MCP Tools (15 Tools)

### Hardcoded Subtitle Removal & Account (7 Tools)
| Tool | Description |
|---|---|
| `get_account_info` | Check isolated Business API balance (`api_credits_minutes`), active translation multipliers, plan tier, and task counts. |
| `preview_video_frames` | Extract key frames locally (via `ffmpeg`) so your multimodal AI agent can inspect and pick region box coordinates. |
| `remove_subtitles` | Erase hardcoded subtitles (`1.0×` API min), optional editing text overlays (`erase_scope="all"`), or up to 5 timed boxes from a local video or URL. Set `studio_project=true` for 48h clean-master retention. |
| `batch_remove_subtitles` | Concurrently clean an entire local folder of `.mp4` / `.mov` / `.m4v` videos into `<folder>/erasesub-output/`. |
| `get_task_status` | Poll job status, detected subtitle band coordinates, and `free_redo_left`. |
| `redo_task` | Re-run a finished video with adjusted boxes or scope (first redo per video is free). |
| `download_task_output` | Download a completed clean MP4 to a local path. |

### Subtitle Translation & Drama Studio (6 Tools — New in v1.1.0)
| Tool | Description |
|---|---|
| `translate_video` | One-stop end-to-end localization: remove hardsubs (`1.0×`) → OCR/ASR extract → translate (`0.5×`) → cloud FFmpeg burn MP4 (`0×`) → export SRT (`0×`). |
| `extract_subtitles` | Extract timestamped cues via on-screen OCR (`0×` free), Voice ASR with speaker diarization (`0.5×`), or `auto_fuse` dual-source fusion; optionally save source `.srt`. |
| `manage_glossary` | Manage cross-episode glossaries & cloud Studio projects (`0×` free): `list_projects`, `get_project`, `save_project`, `extract`, and `scan_incremental` (rolling multi-episode discovery + alias merging). |
| `translate_subtitles` | Translate cues or local `.srt` into 32+ languages with glossary locking (`0.5×` on Pro/Business API, `1.0×` first language on Basic, `0.5×` extra language / SRT-only; auto-refund on failure), optional `0×` AI condense, and `.srt` export. |
| `burn_subtitles` | Cloud FFmpeg styled single-language or bilingual subtitle burn-in (`0×` free) onto clean master or original video with built-in presets (`viral-yellow`, `clean-white`, `cinema-box`, `rtl-arabic`) and MP4 download. |
| `export_srt` | Local stdlib helper (`0×` free): read or write single-language, source, or bilingual UTF-8 `.srt` files. |

### AI-to-Human Support (2 Tools)
| Tool | Description |
|---|---|
| `contact_support` | Escalate an issue with `task_id` directly to EraseSub's human support team. |
| `get_support_messages` | List support threads or read replies from EraseSub human support. |

---

## Billing & Privacy

- **Isolated API/MCP credit pool**: Billed to the exact second; failed or cancelled tasks are refunded automatically to your API pool.
- **Transparent multipliers**:
  - Standalone hardsub removal: **`1.0×`**
  - Subtitle translation: **`0.5×`** on Pro / Business API (**`1.5×` one-stop total** with hardsub removal + `0×` burn-in; `1.0×` first language on Basic = `2.0×` total)
  - Extra target language, SRT-only translation, or Voice ASR: **`0.5×`**
  - Screen OCR, dual-source fusion, cross-episode glossary AI, AI condense, cloud MP4 burn-in, and SRT export: **`0×` (free)**
- **Pro trial included**: EraseSub Pro (`$9.99/mo`, launch pricing valid through `2027-03-31`) includes **15 free API/MCP minutes every month**.
- **Never-expiring Business API packs**: `$20 / 400 min` (`$0.050/min`), `$50 / 1,100 min` (`$0.045/min`), `$100 / 2,500 min` (`$0.040/min`), and custom volume from `$0.035/min` (10,000+ min).
- **Privacy**: Account-private only; standalone cleaned videos auto-delete after 24 hours, Studio project videos & burned MP4s after 48 hours (glossaries & subtitle text stay preserved in your account).

---

## Links

- Website: [https://erasesub.com](https://erasesub.com)
- MCP Setup Guide: [https://erasesub.com/mcp](https://erasesub.com/mcp)
- Business REST API Docs: [https://erasesub.com/api-docs/](https://erasesub.com/api-docs/)
- Live Before/After Showcase: [https://erasesub.com/showcase](https://erasesub.com/showcase)
- Subtitle Translation Studio (Web): [https://erasesub.com/subtitle-translation](https://erasesub.com/subtitle-translation)
- Support: `support@erasesub.com`

## License

MIT License — see [LICENSE](LICENSE).
