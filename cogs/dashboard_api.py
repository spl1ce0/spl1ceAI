import asyncio
import logging
import json
import os
import secrets
import time
from collections.abc import Mapping
from typing import Optional
from urllib.parse import urlencode, urlparse
from weakref import WeakValueDictionary

import discord
from aiohttp import web
from cogs.utils.constants import DefaultSettings

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_AUTHORIZE_URL = "https://discord.com/api/oauth2/authorize"
DISCORD_TOKEN_URL = f"{DISCORD_API_BASE}/oauth2/token"
DISCORD_OAUTH_SCOPE = "identify guilds"

SESSION_COOKIE_NAME = "spl1ce_session"
OAUTH_STATE_COOKIE_NAME = "spl1ce_oauth_state"
OAUTH_STATE_MAX_AGE = 600  # 10 minutes
SESSION_COOKIE_MAX_AGE = 30 * 24 * 60 * 60  # 30 days
TOKEN_REFRESH_BUFFER_SECONDS = 300  # Refresh access tokens 5 minutes before expiry

_DEFAULT_ALLOWED_ORIGINS = frozenset({
    "https://spl1ceai.com",
    "https://www.spl1ceai.com",
    "https://test.spl1ceai.com",
})

_session_refresh_locks: WeakValueDictionary = WeakValueDictionary()


def get_dashboard_url() -> str:
    """Returns the configured dashboard base URL without a trailing slash."""
    raw = (os.getenv("DASHBOARD_URL") or "").strip().rstrip("/")
    return raw or "https://spl1ceai.com"


def get_discord_client_secret() -> str:
    """Returns the configured Discord OAuth2 client secret."""
    return (os.getenv("DISCORD_CLIENT_SECRET") or "").strip()


def get_discord_client_id(bot) -> str:
    """Returns the Discord application/client ID from the running bot user or env fallback."""
    user = getattr(bot, "user", None)
    if user is not None and getattr(user, "id", None):
        return str(user.id)
    return (os.getenv("DISCORD_CLIENT_ID") or "").strip()


def _is_secure_cookie() -> bool:
    return get_dashboard_url().lower().startswith("https://")


def _origin_from_url(url: str) -> Optional[str]:
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return None


def _is_allowed_origin(origin: Optional[str]) -> bool:
    """Validates whether an Origin header is permitted for credentialed CORS requests."""
    if not origin:
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False

    normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    if parsed.hostname in ("localhost", "127.0.0.1"):
        return True
    if normalized in _DEFAULT_ALLOWED_ORIGINS:
        return True

    dashboard_origin = _origin_from_url(get_dashboard_url())
    if dashboard_origin and normalized == dashboard_origin:
        return True

    extra_raw = os.getenv("CORS_ALLOWED_ORIGINS", "")
    for item in extra_raw.split(","):
        extra_origin = _origin_from_url(item.strip())
        if extra_origin and normalized == extra_origin:
            return True

    return False


def _get_cookie(request: web.Request, name: str) -> Optional[str]:
    cookies = getattr(request, "cookies", None)
    if not isinstance(cookies, Mapping):
        return None
    value = cookies.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _set_auth_cookie(response: web.Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=_is_secure_cookie(),
    )


def _clear_auth_cookie(response: web.Response, name: str) -> None:
    response.set_cookie(
        name,
        "",
        max_age=0,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=_is_secure_cookie(),
    )


def _build_discord_avatar_url(user_data: dict) -> str:
    """Builds the canonical Discord CDN avatar URL for a /users/@me payload."""
    user_id = str(user_data.get("id", "0"))
    avatar = user_data.get("avatar")
    if avatar:
        ext = "gif" if str(avatar).startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.{ext}?size=128"

    discriminator = str(user_data.get("discriminator") or "0")
    if discriminator and discriminator != "0":
        try:
            index = int(discriminator) % 5
        except ValueError:
            index = 0
    else:
        try:
            index = (int(user_id) >> 22) % 6
        except ValueError:
            index = 0
    return f"https://cdn.discordapp.com/embed/avatars/{index}.png"


def _get_refresh_lock(session_id: str) -> asyncio.Lock:
    lock = _session_refresh_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_refresh_locks[session_id] = lock
    return lock


async def _refresh_session_tokens(session: dict, bot, *, force: bool = False) -> Optional[dict]:
    """Refreshes a session's Discord OAuth2 access token using its stored refresh_token."""
    session_id = session["session_id"]
    lock = _get_refresh_lock(session_id)

    async with lock:
        latest = await bot.db_manager.get_dashboard_session(session_id)
        if not latest:
            return None

        now = time.time()
        if not force and now < latest["expires_at"] - TOKEN_REFRESH_BUFFER_SECONDS:
            return latest

        refresh_token = latest.get("refresh_token")
        client_id = get_discord_client_id(bot)
        client_secret = get_discord_client_secret()

        if not refresh_token or not client_id or not client_secret:
            return latest if (not force and now < latest["expires_at"]) else None

        try:
            async with bot.web_client.post(
                DISCORD_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                if resp.status == 200:
                    token_data = await resp.json()
                    new_access_token = token_data.get("access_token")
                    if not new_access_token:
                        logger.warning("Discord token refresh response missing access_token.")
                        return latest if (not force and now < latest["expires_at"]) else None

                    new_refresh_token = token_data.get("refresh_token") or refresh_token
                    expires_in = float(token_data.get("expires_in", 604800))
                    new_expires_at = time.time() + expires_in

                    await bot.db_manager.update_dashboard_session_tokens(
                        session_id=session_id,
                        access_token=new_access_token,
                        refresh_token=new_refresh_token,
                        expires_at=new_expires_at,
                    )
                    updated = dict(latest)
                    updated["access_token"] = new_access_token
                    updated["refresh_token"] = new_refresh_token
                    updated["expires_at"] = new_expires_at
                    return updated

                if resp.status in (400, 401):
                    logger.info(f"Discord refresh token rejected (status {resp.status}); invalidating session.")
                    await bot.db_manager.delete_dashboard_session(session_id)
                    return None

                logger.warning(f"Transient Discord token refresh failure: status {resp.status}")
                return latest if (not force and now < latest["expires_at"]) else None
        except Exception as e:
            logger.error(f"Error refreshing Discord OAuth token: {e}")
            return latest if (not force and now < latest["expires_at"]) else None


async def get_valid_session(request: web.Request, bot) -> Optional[dict]:
    """Resolves the active dashboard session from the HttpOnly cookie, refreshing tokens if needed."""
    session_id = _get_cookie(request, SESSION_COOKIE_NAME)
    if not session_id or not getattr(bot, "db_manager", None):
        return None

    session = await bot.db_manager.get_dashboard_session(session_id)
    if not session:
        return None

    now = time.time()
    if now >= session["expires_at"] - TOKEN_REFRESH_BUFFER_SECONDS:
        return await _refresh_session_tokens(session, bot)

    return session


async def resolve_request_access_token(request: web.Request, bot) -> str:
    """Extracts a Discord OAuth2 access token from either the HttpOnly session cookie or Bearer header."""
    session = await get_valid_session(request, bot)
    if session and session.get("access_token"):
        return session["access_token"]

    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        return auth_header.replace("Bearer ", "").strip()
    return ""


@web.middleware
async def cors_middleware(request: web.Request, handler):
    """Handles CORS preflight and headers for web dashboard integration."""
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as ex:
            response = ex
        except Exception as e:
            logger.error(f"Unhandled error in dashboard API handler: {e}", exc_info=True)
            response = web.json_response({"error": "Internal server error"}, status=500)

    origin = request.headers.get("Origin")
    if _is_allowed_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        existing_vary = response.headers.get("Vary", "")
        if "Origin" not in [v.strip() for v in existing_vary.split(",") if v.strip()]:
            response.headers["Vary"] = f"{existing_vary}, Origin".lstrip(", ") if existing_vary else "Origin"

    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, Accept"
    return response


async def handle_auth_login(request: web.Request) -> web.Response:
    """Starts the Discord OAuth2 Authorization Code flow with a CSRF state cookie."""
    client_secret = get_discord_client_secret()
    if not client_secret:
        return web.json_response(
            {"error": "Discord OAuth is not configured (DISCORD_CLIENT_SECRET is missing)."},
            status=503,
        )

    bot = request.app["bot"]
    client_id = get_discord_client_id(bot)
    if not client_id:
        return web.json_response(
            {"error": "Discord bot client ID is not ready yet."},
            status=503,
        )

    dashboard_url = get_dashboard_url()
    state = secrets.token_urlsafe(32)
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": f"{dashboard_url}/api/auth/callback",
        "response_type": "code",
        "scope": DISCORD_OAUTH_SCOPE,
        "state": state,
    })
    authorize_url = f"{DISCORD_AUTHORIZE_URL}?{params}"

    response = web.Response(status=302, headers={"Location": authorize_url})
    _set_auth_cookie(response, OAUTH_STATE_COOKIE_NAME, state, OAUTH_STATE_MAX_AGE)
    return response


async def handle_auth_callback(request: web.Request) -> web.Response:
    """Validates CSRF state, exchanges the authorization code, creates a session, and redirects to /dashboard."""
    client_secret = get_discord_client_secret()
    if not client_secret:
        return web.json_response(
            {"error": "Discord OAuth is not configured (DISCORD_CLIENT_SECRET is missing)."},
            status=503,
        )

    bot = request.app["bot"]
    client_id = get_discord_client_id(bot)
    if not client_id:
        return web.json_response(
            {"error": "Discord bot client ID is not ready yet."},
            status=503,
        )

    dashboard_url = get_dashboard_url()
    oauth_error = (request.query.get("error") or "").strip()
    if oauth_error:
        error_query = urlencode({"auth_error": oauth_error})
        resp = web.Response(status=302, headers={"Location": f"{dashboard_url}/dashboard?{error_query}"})
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    expected_state = _get_cookie(request, OAUTH_STATE_COOKIE_NAME)
    returned_state = (request.query.get("state") or "").strip()
    code = (request.query.get("code") or "").strip()

    if not expected_state or not returned_state or not secrets.compare_digest(returned_state, expected_state):
        resp = web.json_response({"error": "Invalid or missing OAuth state."}, status=400)
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    if not code:
        resp = web.json_response({"error": "Missing authorization code."}, status=400)
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    redirect_uri = f"{dashboard_url}/api/auth/callback"

    try:
        async with bot.web_client.post(
            DISCORD_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ) as token_resp:
            if token_resp.status != 200:
                logger.warning(f"Discord OAuth token exchange failed: status {token_resp.status}")
                resp = web.json_response({"error": "Failed to exchange authorization code."}, status=401)
                _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
                return resp
            token_data = await token_resp.json()
    except Exception as e:
        logger.error(f"Error exchanging Discord OAuth code: {e}")
        resp = web.json_response({"error": "Failed to contact Discord OAuth service."}, status=502)
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")
    expires_in = float(token_data.get("expires_in", 604800))
    if not access_token:
        resp = web.json_response({"error": "Discord token response missing access_token."}, status=502)
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    try:
        async with bot.web_client.get(
            f"{DISCORD_API_BASE}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
        ) as user_resp:
            if user_resp.status != 200:
                logger.warning(f"Failed to fetch Discord /users/@me: status {user_resp.status}")
                resp = web.json_response({"error": "Failed to fetch Discord user profile."}, status=502)
                _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
                return resp
            user_data = await user_resp.json()
    except Exception as e:
        logger.error(f"Error fetching Discord user profile: {e}")
        resp = web.json_response({"error": "Failed to fetch Discord user profile."}, status=502)
        _clear_auth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    user_id = str(user_data.get("id", ""))
    username = user_data.get("username") or ""
    display_name = user_data.get("global_name") or username
    avatar = user_data.get("avatar")
    avatar_url = _build_discord_avatar_url(user_data)

    now = time.time()
    session_id = secrets.token_urlsafe(32)
    await bot.db_manager.create_dashboard_session(
        session_id=session_id,
        user_id=user_id,
        username=username,
        display_name=display_name,
        avatar=avatar,
        avatar_url=avatar_url,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=now + expires_in,
        created_at=now,
    )

    try:
        await bot.db_manager.delete_expired_dashboard_sessions()
    except Exception as e:
        logger.debug(f"Best-effort expired dashboard session cleanup failed: {e}")

    response = web.Response(status=302, headers={"Location": f"{dashboard_url}/dashboard"})
    _set_auth_cookie(response, SESSION_COOKIE_NAME, session_id, SESSION_COOKIE_MAX_AGE)
    _clear_auth_cookie(response, OAUTH_STATE_COOKIE_NAME)
    return response


async def handle_auth_me(request: web.Request) -> web.Response:
    """Returns the authenticated user's profile from the HttpOnly session cookie."""
    bot = request.app["bot"]
    session = await get_valid_session(request, bot)
    if not session:
        return web.json_response({"error": "Not authenticated"}, status=401)

    return web.json_response({
        "user": {
            "id": session["user_id"],
            "username": session["username"],
            "displayName": session["display_name"] or session["username"],
            "avatar": session["avatar"],
            "avatarUrl": session["avatar_url"],
        }
    })


async def handle_auth_guilds(request: web.Request) -> web.Response:
    """Proxies Discord /users/@me/guilds using the session's server-side access token."""
    bot = request.app["bot"]
    session = await get_valid_session(request, bot)
    if not session:
        return web.json_response({"error": "Not authenticated"}, status=401)

    async def _fetch_guilds(token: str):
        async with bot.web_client.get(
            f"{DISCORD_API_BASE}/users/@me/guilds",
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            if resp.status == 200:
                return 200, await resp.json()
            return resp.status, None

    try:
        status, guilds = await _fetch_guilds(session["access_token"])
        if status == 401 and session.get("refresh_token"):
            refreshed = await _refresh_session_tokens(session, bot, force=True)
            if refreshed and refreshed.get("access_token"):
                status, guilds = await _fetch_guilds(refreshed["access_token"])
    except Exception as e:
        logger.error(f"Error fetching Discord user guilds: {e}")
        return web.json_response({"error": "Failed to fetch Discord guilds"}, status=502)

    if status == 200:
        return web.json_response(guilds)
    if status == 401:
        await bot.db_manager.delete_dashboard_session(session["session_id"])
        return web.json_response({"error": "Session expired"}, status=401)
    if status == 429:
        return web.json_response({"error": "Discord rate limited"}, status=429)
    return web.json_response({"error": "Failed to fetch Discord guilds"}, status=502)


async def handle_auth_logout(request: web.Request) -> web.Response:
    """Deletes the session from SQLite and clears the session cookie."""
    bot = request.app["bot"]
    session_id = _get_cookie(request, SESSION_COOKIE_NAME)
    if session_id and getattr(bot, "db_manager", None):
        await bot.db_manager.delete_dashboard_session(session_id)

    response = web.json_response({"ok": True})
    _clear_auth_cookie(response, SESSION_COOKIE_NAME)
    return response


async def verify_user_guild_admin(token: str, guild_id: int, bot) -> bool:
    """Verifies that the user holding the Discord OAuth2 bearer token has Administrator or Manage Guild permissions, or is the bot owner."""
    if not token:
        return False

    try:
        # Check if the user is the bot owner
        try:
            async with bot.web_client.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": f"Bearer {token}"}
            ) as me_resp:
                if me_resp.status == 200:
                    user_info = await me_resp.json()
                    user_id = int(user_info.get("id", 0))
                    if getattr(bot, "owner_id", None) and user_id == bot.owner_id:
                        return True
                    if getattr(bot, "owner_ids", None) and user_id in bot.owner_ids:
                        return True
                    if hasattr(bot, "is_owner"):
                        try:
                            if await bot.is_owner(discord.Object(id=user_id)):
                                return True
                        except Exception:
                            pass
        except Exception as e:
            logger.debug(f"Bot owner check failed: {e}")

        # Check through Discord API using user's bearer token
        async with bot.web_client.get(
            "https://discord.com/api/v10/users/@me/guilds",
            headers={"Authorization": f"Bearer {token}"}
        ) as resp:
            if resp.status != 200:
                logger.warning(f"Failed to verify Discord token: status {resp.status}")
                return False
            guilds = await resp.json()
            for g in guilds:
                if str(g.get("id")) == str(guild_id):
                    perms = int(g.get("permissions", 0))
                    is_admin = bool(perms & 0x8)
                    is_manage = bool(perms & 0x20)
                    is_owner = bool(g.get("owner", False))
                    return is_admin or is_manage or is_owner
            return False
    except Exception as e:
        logger.error(f"Error validating user guild permissions: {e}")
        return False


async def get_guild_settings_dict(bot, guild_id: int) -> dict:
    """Retrieves live settings for a guild, ensuring sync with SQLite database."""
    try:
        data = await bot.db_manager.get_guild_settings(guild_id)
        if data:
            bot.settings_cache[guild_id] = data
            return data
    except Exception as e:
        logger.error(f"Error fetching settings for guild {guild_id} from DB: {e}")

    settings = bot.settings_cache.get(guild_id)
    if not settings:
        settings = DefaultSettings.get_defaults_dict()
        bot.settings_cache[guild_id] = settings
    return settings


async def handle_settings_schema(request: web.Request) -> web.Response:
    """Returns the canonical settings schema for dynamic dashboard rendering."""
    schema = {
        "version": "1.0.0",
        "defaults": DefaultSettings.get_defaults_dict(),
        "categories": [
            {"id": "general", "label": "General", "icon": "Sliders"},
            {"id": "ai", "label": "AI", "icon": "Bot"},
            {"id": "logs", "label": "Chat Logs", "icon": "FileText"},
            {"id": "plan", "label": "Server Plan", "icon": "Crown"},
        ],
        "settings": [
            {
                "id": "prefix",
                "category": "general",
                "name": "Command Prefix",
                "description": "Prefix used to trigger bot commands.",
                "type": "text_modal",
                "default": DefaultSettings.PREFIX,
                "subpage": "prefix",
                "accessoryLabel": "Edit",
                "accessoryIcon": "Edit3",
            },
            {
                "id": "cbc_enabled",
                "channelKey": "cbc_channel",
                "channelsKey": "cbc_channels",
                "category": "ai",
                "name": "Chat Bot Channels",
                "description": "Responds to mentions and replies in configured channels.",
                "type": "channel_toggle",
                "multiSelect": True,
                "limits": {
                    "free": DefaultSettings.FREE_MAX_CHATBOT_CHANNELS,
                    "premium": DefaultSettings.PREMIUM_MAX_CHATBOT_CHANNELS,
                    "byok": DefaultSettings.BYOK_MAX_CHATBOT_CHANNELS,
                },
                "default": False,
                "defaultChannel": "general",
            },
            {
                "id": "custom_prompt",
                "category": "ai",
                "name": "System Instructions",
                "description": "Set custom system instructions or guidelines for the AI.",
                "type": "subpage_button",
                "subpage": "prompt",
                "accessoryLabel": "Configure",
                "accessoryIcon": "ChevronRight",
            },
            {
                "id": "byok",
                "category": "ai",
                "name": "Bring Your Own Key (BYOK)",
                "description": "Use your own API keys for unmetered AI usage and custom models.",
                "type": "subpage_button",
                "subpage": "byok",
                "accessoryLabel": "Manage",
                "accessoryIcon": "ChevronRight",
            },
            {
                "id": "footer",
                "category": "ai",
                "name": "AI Reply Footer",
                "description": "Customize the metadata displayed in AI response footers.",
                "type": "subpage_button",
                "subpage": "footer",
                "accessoryLabel": "Customize",
                "accessoryIcon": "ChevronRight",
            },
            {
                "id": "reply_ping",
                "category": "ai",
                "name": "Reply Ping",
                "description": "Mentions the user when replying.",
                "type": "toggle",
                "default": bool(DefaultSettings.REPLY_PING),
            },
            {
                "id": "log_enabled",
                "channelKey": "log_channel",
                "category": "logs",
                "name": "Chat Logs Channel",
                "description": "Channel where message edits and deletions are logged.",
                "type": "channel_toggle",
                "default": False,
                "defaultChannel": "chat-logs",
            },
        ],
    }
    return web.json_response(schema)


async def handle_get_guild_settings(request: web.Request) -> web.Response:
    """Fetches live settings for a specific guild."""
    guild_id_str = request.match_info.get("guild_id")
    try:
        guild_id = int(guild_id_str)
    except ValueError:
        return web.json_response({"error": "Invalid guild ID"}, status=400)

    bot = request.app["bot"]
    token = await resolve_request_access_token(request, bot)

    is_allowed = await verify_user_guild_admin(token, guild_id, bot)
    if not is_allowed:
        return web.json_response({"error": "Unauthorized or not admin in guild"}, status=403)

    settings = await get_guild_settings_dict(bot, guild_id)

    cbc_enabled = DefaultSettings.is_chatbot_enabled(settings)
    cbc_channels = DefaultSettings.get_configured_chatbot_channels(settings)
    max_chatbot_channels = DefaultSettings.get_max_chatbot_channels(settings)

    # Formatted response for frontend consumption
    data = {
        "prefix": settings.get("prefix", DefaultSettings.PREFIX),
        "cbc_enabled": cbc_enabled,
        "cbc_channel": str(cbc_channels[0]) if cbc_channels else "",
        "cbc_channels": [str(cid) for cid in cbc_channels],
        "max_chatbot_channels": max_chatbot_channels,
        "reply_ping": bool(settings.get("reply_ping", 1)),
        "custom_prompt": settings.get("custom_prompt", "") or "",
        "log_enabled": settings.get("log_channel") is not None,
        "log_channel": str(settings.get("log_channel")) if settings.get("log_channel") else "",
        "footer_show_icon": bool(settings.get("footer_show_icon", DefaultSettings.FOOTER_SHOW_ICON)),
        "footer_show_name": bool(settings.get("footer_show_name", DefaultSettings.FOOTER_SHOW_NAME)),
        "footer_show_tokens": bool(settings.get("footer_show_tokens", DefaultSettings.FOOTER_SHOW_TOKENS)),
        "footer_show_latency": bool(settings.get("footer_show_latency", DefaultSettings.FOOTER_SHOW_LATENCY)),
        "byok_enabled": bool(settings.get("byok_enabled", 0)),
        "byok_primary_model": settings.get("byok_primary_model", "gemini-3.8-flash"),
        "byok_gemini_key": settings.get("byok_gemini_key", "") or "",
        "byok_xai_key": settings.get("byok_xai_key", "") or "",
        "byok_openai_key": settings.get("byok_openai_key", "") or "",
        "byok_anthropic_key": settings.get("byok_anthropic_key", "") or "",
        "byok_deepseek_key": settings.get("byok_deepseek_key", "") or "",
        "is_premium": bool(settings.get("is_premium", 0)),
    }

    # Also include available text channels, active threads, and bot permissions if bot is in guild
    guild = bot.get_guild(guild_id)
    channels = []
    threads = []
    bot_in_guild = guild is not None
    bot_has_permissions = False
    missing_permissions = []

    REQUIRED_PERMISSIONS = {
        "view_channel": "View Channels",
        "send_messages": "Send Messages",
        "embed_links": "Embed Links",
        "read_message_history": "Read Message History",
    }

    if guild:
        channels = [{"id": str(c.id), "name": c.name, "type": "text"} for c in guild.text_channels]
        threads = [
            {
                "id": str(t.id),
                "name": t.name,
                "type": "thread",
                "parent_id": str(t.parent_id) if getattr(t, "parent_id", None) else "",
                "parent_name": t.parent.name if getattr(t, "parent", None) else "",
            }
            for t in getattr(guild, "threads", [])
            if not getattr(t, "archived", False)
        ]
        me = guild.me
        if me:
            perms = me.guild_permissions
            if perms.administrator:
                bot_has_permissions = True
            else:
                for perm_attr, perm_name in REQUIRED_PERMISSIONS.items():
                    if not getattr(perms, perm_attr, False):
                        missing_permissions.append(perm_name)
                bot_has_permissions = (len(missing_permissions) == 0)
        else:
            bot_has_permissions = True
    else:
        missing_permissions = list(REQUIRED_PERMISSIONS.values())

    return web.json_response({
        "success": True,
        "settings": data,
        "channels": channels,
        "threads": threads,
        "bot_in_guild": bot_in_guild,
        "bot_has_permissions": bot_has_permissions,
        "missing_permissions": missing_permissions
    })


async def handle_get_guild_quota(request: web.Request) -> web.Response:
    """Fetches live AI quota telemetry for a specific guild."""
    guild_id_str = request.match_info.get("guild_id")
    try:
        guild_id = int(guild_id_str)
    except ValueError:
        return web.json_response({"error": "Invalid guild ID"}, status=400)

    bot = request.app["bot"]
    token = await resolve_request_access_token(request, bot)

    is_allowed = await verify_user_guild_admin(token, guild_id, bot)
    if not is_allowed:
        return web.json_response({"error": "Unauthorized or not admin in guild"}, status=403)

    settings = await get_guild_settings_dict(bot, guild_id)

    usage = await bot.db_manager.get_guild_weekly_ai_usage(guild_id)
    is_premium = bool(settings.get("is_premium", 0))
    token_limit = DefaultSettings.PREMIUM_WEEKLY_TOKEN_LIMIT if is_premium else DefaultSettings.FREE_WEEKLY_TOKEN_LIMIT
    image_limit = DefaultSettings.PREMIUM_IMAGE_GEN_LIMIT_WEEKLY if is_premium else 1

    has_byok = bool(settings.get("byok_enabled", DefaultSettings.BYOK_ENABLED)) and bool(
        settings.get("byok_gemini_key") or
        settings.get("byok_xai_key") or
        settings.get("byok_openai_key") or
        settings.get("byok_anthropic_key") or
        settings.get("byok_deepseek_key") or
        settings.get("byok_glm_key")
    )

    return web.json_response({
        "success": True,
        "token_usage": usage.get("total_tokens", 0),
        "token_limit": token_limit,
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "image_usage": usage.get("image_count", 0),
        "image_limit": image_limit,
        "next_reset_ts": usage.get("next_reset_ts"),
        "prompt_count": usage.get("prompt_count", 0),
        "is_premium": is_premium,
        "has_byok": has_byok,
    })


async def handle_save_guild_settings(request: web.Request) -> web.Response:
    """Updates and commits settings changes to the bot's database and memory cache."""
    guild_id_str = request.match_info.get("guild_id")
    try:
        guild_id = int(guild_id_str)
    except ValueError:
        return web.json_response({"error": "Invalid guild ID"}, status=400)

    bot = request.app["bot"]
    token = await resolve_request_access_token(request, bot)

    is_allowed = await verify_user_guild_admin(token, guild_id, bot)
    if not is_allowed:
        return web.json_response({"error": "Unauthorized or not admin in guild"}, status=403)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    # Translate frontend schema keys to DB column names
    db_updates = {}
    current_settings = await get_guild_settings_dict(bot, guild_id)

    if "prefix" in body:
        db_updates["prefix"] = str(body["prefix"])[:10]
    if "reply_ping" in body:
        db_updates["reply_ping"] = 1 if body["reply_ping"] else 0
    if "custom_prompt" in body:
        db_updates["custom_prompt"] = str(body["custom_prompt"])[:2000] if body["custom_prompt"] else None

    # Log channel logic
    if "log_enabled" in body:
        if not body["log_enabled"]:
            db_updates["log_channel"] = None
        elif "log_channel" in body:
            try:
                db_updates["log_channel"] = int(body["log_channel"])
            except (TypeError, ValueError):
                pass

    # Footer toggles
    for f in ["footer_show_icon", "footer_show_name", "footer_show_tokens", "footer_show_latency"]:
        if f in body:
            db_updates[f] = 1 if body[f] else 0

    # BYOK keys & toggle
    if "byok_enabled" in body:
        db_updates["byok_enabled"] = 1 if body["byok_enabled"] else 0
    for k in ["byok_gemini_key", "byok_xai_key", "byok_openai_key", "byok_anthropic_key", "byok_deepseek_key"]:
        if k in body:
            db_updates[k] = str(body[k]).strip() if body[k] else None

    if "byok_primary_model" in body:
        db_updates["byok_primary_model"] = str(body["byok_primary_model"])

    # CBC channel logic (supports multi-channel `cbc_channels` and legacy single `cbc_channel`)
    effective_settings = {**current_settings, **db_updates}
    max_chatbot_channels = DefaultSettings.get_max_chatbot_channels(effective_settings)
    cbc_enabled_update: Optional[bool] = None
    cbc_channels_update: Optional[list[int]] = None

    if "cbc_enabled" in body:
        cbc_enabled_update = bool(body["cbc_enabled"])

    if "cbc_channels" in body:
        raw_channels = body["cbc_channels"]
        if not isinstance(raw_channels, list):
            return web.json_response({"error": "cbc_channels must be a list of channel IDs"}, status=400)
        parsed_channels: list[int] = []
        seen_ids: set[int] = set()
        for item in raw_channels:
            if item is None or str(item).strip() == "":
                continue
            try:
                cid = int(item)
            except (TypeError, ValueError):
                return web.json_response({"error": f"Invalid channel ID in cbc_channels: {item!r}"}, status=400)
            if cid not in seen_ids:
                seen_ids.add(cid)
                parsed_channels.append(cid)
        if len(parsed_channels) > max_chatbot_channels:
            return web.json_response(
                {"error": f"Maximum of {max_chatbot_channels} chatbot channels allowed for this server plan."},
                status=400,
            )
        cbc_channels_update = parsed_channels
    elif "cbc_channel" in body and (cbc_enabled_update is not False):
        raw_single = body["cbc_channel"]
        if raw_single is None or str(raw_single).strip() == "":
            cbc_channels_update = []
        else:
            try:
                cbc_channels_update = [int(raw_single)]
            except (TypeError, ValueError):
                # If channel name string passed, ignore just like before
                pass

    # Persist all standard column updates to DatabaseManager
    updated_keys = list(db_updates.keys())
    for key, val in db_updates.items():
        try:
            await bot.db_manager.update_guild_setting(guild_id, key, val)
            bot.settings_cache.setdefault(guild_id, {})[key] = val
        except Exception as e:
            logger.error(f"Failed to update setting {key} for guild {guild_id}: {e}")

    # Persist chatbot toggle & channels (order ensures legacy `cbc` stays synced)
    if cbc_enabled_update is not None:
        try:
            enabled_int = await bot.db_manager.set_chatbot_enabled(guild_id, cbc_enabled_update)
            cache_entry = bot.settings_cache.setdefault(guild_id, {})
            cache_entry["cbc_enabled"] = enabled_int
            channels_now = DefaultSettings.get_configured_chatbot_channels(cache_entry)
            cache_entry["cbc"] = channels_now[0] if (enabled_int and channels_now) else None
            updated_keys.append("cbc_enabled")
        except Exception as e:
            logger.error(f"Failed to update cbc_enabled for guild {guild_id}: {e}")

    if cbc_channels_update is not None:
        try:
            saved_channels = await bot.db_manager.set_chatbot_channels(guild_id, cbc_channels_update)
            cache_entry = bot.settings_cache.setdefault(guild_id, {})
            cache_entry["cbc_channels"] = saved_channels
            is_enabled_now = DefaultSettings.is_chatbot_enabled(cache_entry)
            cache_entry["cbc"] = saved_channels[0] if (is_enabled_now and saved_channels) else None
            updated_keys.append("cbc_channels")
        except Exception as e:
            logger.error(f"Failed to update cbc_channels for guild {guild_id}: {e}")

    return web.json_response({
        "success": True,
        "message": "Settings updated successfully",
        "updated": updated_keys
    })


async def handle_get_bot_guilds(request: web.Request) -> web.Response:
    """Returns a map of all guilds the bot is currently in and their permission status."""
    bot = request.app["bot"]
    REQUIRED_PERMISSIONS = {
        "view_channel": "View Channels",
        "send_messages": "Send Messages",
        "embed_links": "Embed Links",
        "read_message_history": "Read Message History",
    }

    result = {}
    for guild in getattr(bot, "guilds", []):
        me = guild.me
        if not me:
            result[str(guild.id)] = {
                "in_guild": True,
                "has_permissions": False,
                "missing_permissions": list(REQUIRED_PERMISSIONS.values())
            }
            continue

        perms = me.guild_permissions
        if perms.administrator:
            has_perms = True
            missing = []
        else:
            missing = [label for key, label in REQUIRED_PERMISSIONS.items() if not getattr(perms, key, False)]
            has_perms = (len(missing) == 0)

        result[str(guild.id)] = {
            "in_guild": True,
            "has_permissions": has_perms,
            "missing_permissions": missing
        }

    return web.json_response({
        "success": True,
        "guilds": result
    })


def setup_dashboard_routes(app: web.Application, bot):
    """Mounts dashboard API routes and CORS middleware on the aiohttp application."""
    app["bot"] = bot
    app.middlewares.append(cors_middleware)

    # Discord OAuth2 session auth endpoints
    app.router.add_get("/api/auth/login", handle_auth_login)
    app.router.add_get("/api/auth/callback", handle_auth_callback)
    app.router.add_get("/api/auth/me", handle_auth_me)
    app.router.add_get("/api/auth/guilds", handle_auth_guilds)
    app.router.add_post("/api/auth/logout", handle_auth_logout)

    app.router.add_get("/api/settings/schema", handle_settings_schema)
    app.router.add_get("/api/bot/guilds", handle_get_bot_guilds)
    app.router.add_get("/api/guilds/{guild_id}/settings", handle_get_guild_settings)
    app.router.add_post("/api/guilds/{guild_id}/settings", handle_save_guild_settings)
    app.router.add_get("/api/guilds/{guild_id}/quota", handle_get_guild_quota)

    # Preflight routes
    app.router.add_route("OPTIONS", "/api/auth/me", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/auth/guilds", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/auth/logout", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/settings/schema", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/bot/guilds", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/guilds/{guild_id}/settings", lambda r: web.Response(status=204))
    app.router.add_route("OPTIONS", "/api/guilds/{guild_id}/quota", lambda r: web.Response(status=204))

    logger.info("Dashboard REST API routes mounted successfully.")
