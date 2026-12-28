# Tests (`tests/`)

Automated unit tests using Python's built-in `unittest` module.

## Files

* **`test_audio.py`**: Covers pure-Python MP3/OGG header, VBR, and Opus voice-message inspection (`inspect_mp3`, `inspect_ogg`, `inspect_audio`), MIME normalization and extension fallback, duration/size/token budgeting within `MAX_CONTEXT_TOKENS`, Free-tier vs. Premium/BYOK audio gating, Discord voice message auto-triggering in chatbot channels, `/ask` `attachment` parameter and warning notes, Gemini inline `audio/mpeg` & `audio/ogg` routing (including BYOK `GEMINI_PROXY_URL`), non-audio provider omission notices, and failover preservation.
* **`test_chatbot_channels.py`**: Covers multi-channel chatbot plan limits and helpers (`DefaultSettings`), multi-channel `AI._parse_message_triggers` routing (including bot managed role pings and `@everyone`/shared-role filtering), `/settings` `ChatbotChannelsContainer` state transitions (including Discord's 40-component cap at 10 channels), and `dashboard_api.py` multi-channel + backwards-compatible `cbc_channel` handling.
* **`test_command_limits.py`**: Walks every cog under `cogs/` and validates all hybrid/app commands, parameters, choices, and serialized payloads against Discord's length and naming limits.
* **`test_concurrency.py`**: Covers thread-safe parallel OO Matplotlib chart rendering and container `asyncio.to_thread` offloading (`cogs/analytics/`), off-thread Pillow decoding for quote card avatars/emojis (`cogs/utils/quote_card.py`), and concurrent attachment downloads in `ContextManager.prepare_contents` (`cogs/ai/ai.py`).
* **`test_context_limits.py`**: Covers old cached/uncached reply targets, reply deduplication and unavailable-target fallback, plus the shared 8,192 estimated input-token budget across history, Unicode prompts, slash/reply/history file attachments, attachment download size/count limits, system/custom instructions, vision inputs, direct model queries, and failover without mutating the original contents.
* **`test_dashboard_oauth.py`**: Covers Discord OAuth2 Authorization Code flow (`/api/auth/login`, `/api/auth/callback` CSRF state validation & token exchange, `/api/auth/me`, `/api/auth/guilds`, `/api/auth/logout`), `HttpOnly` session cookies in SQLite, automatic token refresh, backward-compatible cookie/Bearer auth on guild endpoints, and credentialed CORS headers (`cogs/dashboard_api.py`).
* **`test_db.py`**: Runs `DatabaseManager.initialize()`, `initialize_default_guild_settings()`, chatbot channel CRUD/toggle operations, legacy `cbc` migration, and `pending_issues` queue CRUD + atomic resolution against a temporary SQLite database via `asqlite`.
* **`test_idea.py`**: Covers title/body formatting, GitHub REST API multi-label issue creation & `issue-assets` orphan-branch image uploads (`cogs/utils/github.py`), clarify-first AI turn JSON parsing, value-dense Markdown rendering, vision & mockup helpers (`cogs/utils/issue_drafter.py`), bare `!idea` / `!issue` starter menu & modal, `Answer` modal (`ui.Label`), `Edit Issue` direct-edit modal + `discord.ui.FileUpload` screenshots, neutral Components V2 clarify/draft cards, chatbot reply suppression, guild weekly AI token/image quota metering, owner outage fallback, community cooldowns & persistent owner DM approval/rejection (`cogs/issues.py`), and `ErrorHandler` integration (`cogs/errors.py`) with mocked HTTP/AI calls.
* **`test_math_rendering.py`**: Covers LaTeX-to-Unicode conversion, currency/code-span preservation, local `matplotlib` mathtext PNG rendering & fallback (`cogs/ai/math_renderer.py`), interleaved Components V2 delivery & pagination (`ResponseHandler`), and Components V2 chat history extraction (`ContextManager.format_history`).
* **`test_quote.py`**: Covers quote emoji tokenization, text/embed/sticker/forward extraction, async emoji/avatar prefetching, Pillow card rendering & auto-scaling (`cogs/utils/quote_card.py`), message link/DM/permission checks, `Quote` context menu registration (`cogs/fun.py`), and `QuoteError` rendering in `cogs/errors.py`.
* **`test_testing_workflow.py`**: Covers `DB_PATH`, `DEV_GUILD_ID`, `WEBHOOK_PORT`/`PORT` (including disabling with `0`), `!update bot [target]` PR/branch target parsing and prod-lock gating, `!update web [target]` PR/branch target parsing, `WEBSITE_DIR`/`VITE_DISCORD_CLIENT_ID` resolution, `update_website.sh` auto-clone/non-git-dir/PR checkout/conditional `npm ci` behavior, and `!commands sync local` copying global commands before syncing.
* **`test_vision.py`**: Covers vision token budgeting priority (direct images surviving busy chat history, image share capping so history is preserved, large text files not wiping history, ambient history images not starving history, flat image token accounting), MIME `content_type` normalization and `application/octet-stream` extension fallback, Free-tier vision-disabled notes, and BYOK Grok image forwarding / BYOK Gemini `GEMINI_PROXY_URL` proxy support.

## Running

Tests also run automatically in GitHub Actions (`.github/workflows/test.yml`) on pushes and pull requests to `main`.

```bash
python3 -m unittest discover -s tests -v
```
