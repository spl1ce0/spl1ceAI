# AI Subsystem (`cogs/ai/`)

This package manages LLM calls, the hosted two-model failover list, weekly token quotas, Bring Your Own Key (BYOK) routing, and message replies.

---

## 📁 Files & Structure

* **`cog.py` (`AI`)**: Discord cog. Slash names are `quota`, `ask`, `summarize`, and `summon`. Prefix aliases: `quota` → `usage`, `aiquota`, `budget`; `ask` → `llm`, `ai`; `summarize` → `tldr`, `aint_readin_allat`. Also listens on `on_message`. Checks weekly quotas and writes `ai_telemetry`.
* **`ai.py`**: Provider clients, prompt assembly (including a server custom prompt when Premium or BYOK applies), the failover loop in `ModelManager.execute`, per-model token/image cost fields from `models.json`, and reply formatting/chunking.
* **`math_renderer.py`**: Hybrid math formatter (`latex_to_unicode`, `render_latex_to_png`, `render_math_segments`). Converts inline `$...$` / `\(...\)` expressions to Unicode (preserving code spans and currency amounts) and renders display `$$...$$` / `\[...\]` equations locally to dark-mode PNGs via `matplotlib` mathtext (`Agg`) + Pillow, falling back to Unicode on unsupported LaTeX environments.
* **`context.py`**: Provider-independent input budget constants, conservative token estimation, UTF-8-safe truncation, and recent-history selection.
* **`models.json`**: Catalog of provider, model id, vision/audio/search/image flags, and prices. Providers present in the file: Google Gemini, OpenAI, Anthropic, xAI, DeepSeek, and Z.ai GLM. The hosted order is the top-level `pipeline` array.

---

## 🛡️ Failover pipeline

`ModelManager.execute` walks a list inside `asyncio.wait_for`. Safety and configuration errors abort the loop. Timeouts, rate limits, and other service errors try the next name.

Hosted servers (BYOK off, or BYOK on without a primary/fallback selection) use `models.json` → `pipeline`:

1. `gemini-3.8-flash`
2. `gemini-3.7-flash`

Both entries set `supports_vision` and `supports_search`. Whether search is actually attached depends on that provider client's code path, not on the flag alone.

`guild_settings.llm_primary` and `llm_backup1`–`llm_backup3` are stored and shown on the analytics settings card. `execute` does not read them. `/settings` does not edit them. New guilds are filled from `DefaultSettings` (`llm_backup2` defaults to `grok-4.3`, `llm_backup3` to `disabled`), which can differ from the `CREATE TABLE` defaults in `db.py`.

### Image generation

If the model text contains `[GENERATE_IMAGE: ...]`, `Model._generate_image` calls xAI `grok-imagine-image` when the Grok OpenAI-compatible client exists (`XAI_API_KEY` or `GROK_API_KEY`). On failure, `GeminiModel` tries `gemini-2.5-flash-image` and `OpenAIModel` tries `gpt-image-2`. DeepSeek and GLM catalog rows set `supports_image_gen` to false, so those models do not enter this path. Claude rows omit the flag, which defaults to false.

### BYOK two-model list

With `byok_enabled` and at least one stored provider key, `/settings` can set `byok_primary_model` and `byok_fallback_model`. The menu lists catalog models for providers that have a key on that guild (Gemini, xAI, OpenAI, Anthropic, DeepSeek, GLM). Those two names replace `pipeline` for that request. The per-call timeout starts at `llm_timeout` (default 15 seconds) and adds 90 seconds when the selected model has `supports_image_gen`.

---

## 💳 Quota & Monetization Tiers

Limits below are the constants and branches in `DefaultSettings`, `check_ai_quota_allowance`, and `cogs/ai/cog.py`. The `2.99€` figure is the in-bot label, not a price this repo sends to Polar.

| Feature | Free (`is_premium` off, BYOK not active) | Premium (`is_premium`) | BYOK |
| :--- | :--- | :--- | :--- |
| **Weekly tokens** | 100,000 (`FREE_WEEKLY_TOKEN_LIMIT`) | 1,000,000 (`PREMIUM_WEEKLY_TOKEN_LIMIT`) | Quota check returns early when `byok_enabled` is on and any stored provider key is non-empty |
| **Reset** | Monday 00:00 UTC (`DatabaseManager._get_current_week_start` / `_get_next_week_reset_ts`) | Same | Not metered by this bot |
| **Models** | `models.json` `pipeline` | Same pipeline | `byok_primary_model` then `byok_fallback_model` when those columns are set |
| **History depth** | 5 messages on `/ask`, 15 on mention/reply chat | 30 in both paths | 30 in both paths (when `byok_enabled` is on and any BYOK key is stored) |
| **Vision & Audio** | Off (direct image/MP3 attachments append a Free-plan notice) | On (images + MP3 audio) | On (when `byok_enabled` is on and any BYOK key is stored; MP3 audio requires a model with `supports_audio`, currently Gemini) |
| **Images** | 1 generation, then a 14-day wait from `last_image_ts` | 7 per week (`PREMIUM_IMAGE_GEN_LIMIT_WEEKLY`) | Not metered when the BYOK quota short-circuit applies |
| **Custom instructions** | Ignored | `custom_prompt` is appended | Appended when the same BYOK short-circuit is true |
| **Chatbot channels** | Up to 2 (`FREE_MAX_CHATBOT_CHANNELS`) | Up to 10 (`PREMIUM_MAX_CHATBOT_CHANNELS`) | Up to 10 (`BYOK_MAX_CHATBOT_CHANNELS`, when `byok_enabled` is on and any BYOK key is stored) |

History depth, `enable_vision`, and `enable_audio` use `DefaultSettings.is_byok_active(guild_settings)` (matching the quota short-circuit and chatbot channel limits): they turn on when `is_premium` is set **or** `byok_enabled` is enabled with any stored provider key (`gemini`, `xai`, `openai`, `anthropic`, `deepseek`, or `glm`). When vision or audio is disabled and a user attaches an image or MP3 directly (or replies to one), `ContextManager` notes the omission for the model without downloading the file and the cog appends a Free-plan notice to the reply. If a BYOK server selects a model with `supports_audio: false`, `Model.query` omits the MP3 bytes, informs the model, and the cog appends a notice explaining that the active model does not support audio input.

The counters above are what `check_ai_quota_allowance` enforces. Several Discord cards describe different image allowances and were not changed here:

* `cogs/billing/cog.py` Premium page: "30 image gens/month". Free page: "5–10 message context window" and "2 image gens/month".
* `cogs/settings.py` plan page: Premium "20 image gens/month", and the same free-plan lines as billing.
* `cogs/errors.py` `build_quota_card`: "20 images/month".

Free history is 5 messages on `/ask` and 15 on chatbot mentions, not a 5–10 window. Free images are one generation, then 14 days, not two per month. Max completion length is `DEFAULT_MAX_OUTPUT_TOKENS` (2048). Hosted Gemini models attach Google Search grounding whenever `supports_search` is true, including on the free tier. That tool attachment was read from `GeminiModel._execute_query` and was not checked against a live API response.

---

## 🎯 Message Trigger Mechanics

1. **Chatbot channels (`guild_settings.cbc_enabled` + `guild_chatbot_channels`)**: when enabled, replies to direct @mentions of the bot, pings of the bot's own managed role (`_is_bot_role_mentioned`), and replies to the bot (including Discord voice messages sent as a reply) in active configured channels (capped at the guild's plan limit via `DefaultSettings.get_active_chatbot_channels`). Unprompted Discord voice messages, unrelated/shared roles, `@everyone`/`@here`, replies targeted at an active `!issue` / `!idea` draft card (`Issues.is_active_draft_reply`), and other chatter are ignored. System messages and messages with neither text nor attachments are ignored before that check.
2. **`/summon`**: default duration `10m`. `parse_time` accepts `<number><s|m|h>`. The row is stored in `ai_summon` and in memory. The same mention (user or bot's managed role) / reply rule applies until expiry, then the bot posts the session token total from `InfoMessages.summon_ended`.
3. **Everywhere else**: no `on_message` reply. `/ask` and `/summarize` still run. `/ask` is guild-only and takes a question plus an optional `attachment` (image, MP3 audio, or text file; images and MP3s are only sent to the model when Premium or active BYOK applies).

---

## 🧩 Key Architecture Components (`ai.py`)

### 1. `ModelManager`
* Walks the hosted `pipeline` or the BYOK pair inside `asyncio.wait_for`, as described above.
* Appends `custom_prompt` only when Premium or the BYOK quota short-circuit is true.
* Supports optional per-call `system_instruction_override`, `response_mime_type`, and `max_output_tokens` overrides (scoped via `contextvars.ContextVar` inside `Model.query`) so internal tools like the issue drafter can bypass the default Discord chat persona, enforce structured JSON output (disabling search grounding / image-gen tag parsing in JSON mode), and raise completion token budgets without mutating shared model instances.
* Requests up to `DEFAULT_MAX_OUTPUT_TOKENS` (2,048) completion tokens.

### 2. `ContextManager`
* History length is chosen by the cog (5, 15, or 30). `_get_chat_history` stops once a message is older than 45 minutes (`max_age_minutes=45`) because `channel.history` is newest-first.
* Authors are resolved to `discord.Member` when the guild cache or `fetch_member` succeeds, so the prompt can use the server display name.
* Lines look like `[User: DisplayName] (replying to OtherName): text` or `[You (BotName)]: text`. The trigger's reply target is resolved from Discord's cache or fetched by ID and included once, even outside the history age/count window. It takes priority over ambient history within the shared token budget; an unavailable target leaves the current question usable. When `message.content` is empty on a Components V2 message (such as a bot math reply), `_extract_message_text` reads `TextDisplay` contents and `MediaGalleryItem` descriptions so the model retains continuity.
* `enable_vision` gates images and `enable_audio` gates `.mp3` audio (normalizing `content_type` parameters and falling back to extensions when Discord sends `application/octet-stream`). Text files are read as UTF-8. Deduplicated attachments download concurrently via `asyncio.gather` in order.
* Image suffixes: `.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.heic`, `.bmp`. Audio: `.mp3` (`audio/mpeg`), `.ogg`/`.opus` (`audio/ogg`, including Discord voice messages), validated in pure Python (`inspect_audio` in `context.py`) for valid MP3/OGG headers and duration; corrupted, oversized (> 8 MiB), or over-long (> 3 min) audio is skipped with a model note and reply warning. Text suffixes: `.txt`, `.py`, `.js`, `.ts`, `.json`, `.csv`, `.md`, `.html`, `.css`, `.yml`, `.yaml`, `.ini`, `.xml`, `.log`, `.sh`, `.bat`, `.sql`, plus `text/*`, JSON, and JavaScript content types.
* `HISTORY_ATTACHMENT_LIMIT = 3` limits how many recent history messages are scanned for attachments when vision or audio is on.

### Input context budget

All plans, including BYOK, share `context.py` → `MAX_CONTEXT_TOKENS = 8192` estimated input tokens per provider attempt. `Model.query` reserves the rendered system/custom instructions and 256 tokens for request framing before fitting the contents. This also covers `/summarize`, direct model queries, and each failover attempt; the 2,048-token completion limit remains separate. Oversized system instructions raise `AIConfigurationError` before any provider call.

Text is conservatively estimated at 1 token per 3 UTF-8 bytes (`BYTES_PER_TOKEN = 3`, rounded up). Images reserve a flat `IMAGE_TOKENS = 1024`, and MP3 audio reserves ~32 tokens/sec (`AUDIO_TOKENS_PER_SECOND = 32`, min `256`, max `180`s) rather than counting raw bytes as text. Models without `supports_vision` drop images; models without `supports_audio` omit MP3s with an explanatory note.

Priority order: current question (or `/summarize` prompt), direct/replied-to media (images capped at half the remaining budget when history is present; a single direct MP3 can use up to the remaining budget minus a 1,024-token history reserve), newest whole history messages, and remaining attachments (text files and history/overflow media). Oversized text is UTF-8-safely truncated and overflow media is omitted with a note; inputs are copied rather than mutated for failover.

Before concurrent downloads, attachment metadata limits each request to 8 files and 16 MiB total, with per-file limits of 256 KiB for text and 8 MiB for images or MP3 audio. Oversized/excess files are skipped with a context note (and a user-facing warning for direct MP3s); decoded text files still share the same aggregate token budget, including slash, trigger, reply, and history attachments.

### 3. `ResponseHandler`
* Runs `render_math_segments` on text replies: replies without rendered block equations stay plain Discord messages (with inline math converted to Unicode); replies with rendered block equations are delivered as Discord Components V2 (`ui.LayoutView`) interleaving `ui.TextDisplay` and `ui.MediaGallery` equation PNGs in-place (`_build_v2_pages`), respecting Discord's 4,000-char, 10-attachment, and 40-component limits per message.
* `split_text_into_chunks` defaults to 1,950 characters and tries to keep fenced code blocks intact, then keeps the footer inside Discord's 2,000-character message limit for plain replies.
* The last chunk/page can append a footer from `footer_show_icon`, `footer_show_name`, `footer_show_tokens`, and `footer_show_latency`. Those columns default to off.
* Discord reply routing for both interactions and messages.
