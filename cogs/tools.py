import os
import re
import tempfile
import shutil
import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Union
import yt_dlp
import discord
from discord.ext import commands
from discord import app_commands, ui
from cogs.utils.constants import Emojis
from cogs.utils.exceptions import InvalidURLError, MediaTooLongError, MediaDownloadError

logger = logging.getLogger(__name__)

AVATAR_ASSET_SIZE = 4096
AVATAR_VIEW_TIMEOUT = 300.0


@dataclass(frozen=True)
class AvatarMediaItem:
    key: str
    label: str
    url: str
    is_animated: bool = False


def _asset_max_url(asset: discord.Asset, *, is_default: bool = False) -> str:
    """Returns the highest-resolution CDN URL for a Discord asset (preserving GIFs)."""
    if is_default:
        return asset.url
    try:
        return asset.with_size(AVATAR_ASSET_SIZE).url
    except ValueError:
        return asset.url


def _asset_is_animated(asset: Optional[discord.Asset]) -> bool:
    if asset is None:
        return False
    is_anim = getattr(asset, "is_animated", None)
    return bool(is_anim()) if callable(is_anim) else False


def _to_unix_ts(dt) -> Optional[int]:
    if dt is None or not hasattr(dt, "timestamp"):
        return None
    return int(dt.timestamp())


def build_avatar_caption(
    user_id: int,
    username: str,
    active_item: AvatarMediaItem,
    *,
    created_ts: Optional[int] = None,
    joined_ts: Optional[int] = None,
    is_bot: bool = False,
) -> str:
    """Formats the user info caption rendered directly underneath the avatar/banner image."""
    safe_handle = username.replace("`", "")
    header_line = f"<@{user_id}> (`{safe_handle}`)"
    meta_parts: list[str] = []
    if is_bot:
        meta_parts.append("Bot")
    if created_ts is not None:
        meta_parts.append(f"Created <t:{created_ts}:D>")
    if joined_ts is not None:
        meta_parts.append(f"Joined <t:{joined_ts}:D>")
    meta_parts.append("GIF" if active_item.is_animated else "PNG")
    return f"{header_line}\n-# {' • '.join(meta_parts)}"


def build_avatar_media_items(
    user: Union[discord.User, discord.Member],
    member: Optional[discord.Member] = None,
) -> list[AvatarMediaItem]:
    """Builds the ordered list of switchable avatar/banner views for a user."""
    server_avatar = getattr(member, "guild_avatar", None) if member is not None else None
    custom_global_avatar = getattr(user, "avatar", None)
    global_avatar_asset = custom_global_avatar or user.default_avatar

    global_avatar_url = _asset_max_url(
        global_avatar_asset,
        is_default=(custom_global_avatar is None),
    )
    global_avatar_animated = _asset_is_animated(custom_global_avatar)
    server_avatar_url = _asset_max_url(server_avatar) if server_avatar is not None else None
    if server_avatar_url == global_avatar_url:
        server_avatar_url = None

    items: list[AvatarMediaItem] = []
    if server_avatar_url is not None:
        items.append(
            AvatarMediaItem(
                key="server_avatar",
                label="Server Avatar",
                url=server_avatar_url,
                is_animated=_asset_is_animated(server_avatar),
            )
        )
        items.append(
            AvatarMediaItem(
                key="global_avatar",
                label="Global Avatar",
                url=global_avatar_url,
                is_animated=global_avatar_animated,
            )
        )
    else:
        items.append(
            AvatarMediaItem(
                key="global_avatar",
                label="Avatar",
                url=global_avatar_url,
                is_animated=global_avatar_animated,
            )
        )

    server_banner = getattr(member, "guild_banner", None) if member is not None else None
    global_banner = getattr(user, "banner", None)
    server_banner_url = _asset_max_url(server_banner) if server_banner is not None else None
    global_banner_url = _asset_max_url(global_banner) if global_banner is not None else None

    if server_banner_url and global_banner_url and server_banner_url != global_banner_url:
        items.append(
            AvatarMediaItem(
                key="server_banner",
                label="Server Banner",
                url=server_banner_url,
                is_animated=_asset_is_animated(server_banner),
            )
        )
        items.append(
            AvatarMediaItem(
                key="global_banner",
                label="Global Banner",
                url=global_banner_url,
                is_animated=_asset_is_animated(global_banner),
            )
        )
    elif server_banner_url:
        items.append(
            AvatarMediaItem(
                key="server_banner",
                label="Server Banner",
                url=server_banner_url,
                is_animated=_asset_is_animated(server_banner),
            )
        )
    elif global_banner_url:
        items.append(
            AvatarMediaItem(
                key="banner",
                label="Banner",
                url=global_banner_url,
                is_animated=_asset_is_animated(global_banner),
            )
        )

    return items


class AvatarContainer(ui.Container):
    def __init__(
        self,
        user_id: int,
        username: str,
        items: list[AvatarMediaItem],
        active_key: str,
        *,
        created_ts: Optional[int] = None,
        joined_ts: Optional[int] = None,
        is_bot: bool = False,
        on_select: Optional[Callable[[str, discord.Interaction], Awaitable[None]]] = None,
        disabled: bool = False,
    ):
        super().__init__()

        active_item = next((item for item in items if item.key == active_key), items[0])
        self.add_item(ui.TextDisplay("# Avatar"))

        if len(items) > 1:
            nav_row = ui.ActionRow()
            for item in items[:5]:
                is_active = item.key == active_item.key
                btn = ui.Button(
                    label=item.label,
                    style=discord.ButtonStyle.primary if is_active else discord.ButtonStyle.secondary,
                    disabled=disabled,
                )
                if on_select is not None and not disabled:
                    def _make_callback(target_key: str):
                        async def _callback(interaction: discord.Interaction):
                            await on_select(target_key, interaction)
                        return _callback

                    btn.callback = _make_callback(item.key)
                nav_row.add_item(btn)
            self.add_item(nav_row)

        self.add_item(ui.Separator())
        self.add_item(
            ui.MediaGallery(
                discord.MediaGalleryItem(
                    media=active_item.url,
                    description=f"{username}'s {active_item.label}",
                )
            )
        )
        self.add_item(
            ui.TextDisplay(
                build_avatar_caption(
                    user_id,
                    username,
                    active_item,
                    created_ts=created_ts,
                    joined_ts=joined_ts,
                    is_bot=is_bot,
                )
            )
        )


class AvatarView(ui.LayoutView):
    def __init__(
        self,
        user: Union[discord.User, discord.Member],
        member: Optional[discord.Member] = None,
        *,
        timeout: Optional[float] = AVATAR_VIEW_TIMEOUT,
    ):
        self.user_id = user.id
        self.username = user.name
        self.created_ts = _to_unix_ts(getattr(user, "created_at", None))
        self.joined_ts = _to_unix_ts(getattr(member, "joined_at", None)) if member is not None else None
        self.is_bot = bool(getattr(user, "bot", False))
        self.items = build_avatar_media_items(user, member)
        self.active_key = self.items[0].key
        self.message: Optional[discord.Message] = None

        effective_timeout = timeout if len(self.items) > 1 else None
        super().__init__(timeout=effective_timeout)
        self._render()
        if len(self.items) <= 1:
            self.stop()

    def _render(self, *, disabled: bool = False) -> None:
        self.clear_items()
        self.add_item(
            AvatarContainer(
                user_id=self.user_id,
                username=self.username,
                items=self.items,
                active_key=self.active_key,
                created_ts=self.created_ts,
                joined_ts=self.joined_ts,
                is_bot=self.is_bot,
                on_select=self._select_item,
                disabled=disabled,
            )
        )

    async def _select_item(self, target_key: str, interaction: discord.Interaction) -> None:
        if target_key == self.active_key:
            await interaction.response.defer()
            return
        if any(item.key == target_key for item in self.items):
            self.active_key = target_key
        self._render()
        await interaction.response.edit_message(view=self)

    async def on_timeout(self) -> None:
        if len(self.items) <= 1 or self.message is None:
            return
        self._render(disabled=True)
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


class Tools(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.max_duration_seconds = 15 * 60  # 15 minutes

    @commands.hybrid_command(name="ytmp3", aliases=["mp3", "download"])
    @commands.cooldown(1, 10, commands.BucketType.user)  # Prevent spamming
    async def ytmp3(self, ctx, url: str):
        """Converts a YouTube video to an MP3 audio file and sends it to you."""
        await ctx.defer()

        # Loose validation to support all YouTube subdomains (m., music., etc.) and share links
        if not ("youtube.com" in url.lower() or "youtu.be" in url.lower()):
            raise InvalidURLError("Invalid YouTube URL. Please provide a valid youtube.com or youtu.be link.")

        # Common yt-dlp options for metadata extraction
        ydl_opts_info = {
            'extract_flat': True,
            'skip_download': True,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts_info) as ydl:
                info = await asyncio.to_thread(ydl.extract_info, url, download=False)
                
            duration = info.get('duration')
            if duration and duration > self.max_duration_seconds:
                raise MediaTooLongError(max_minutes=15)
        except MediaTooLongError:
            raise
        except Exception as e:
            logger.error(f"Failed to extract video info: {e}")
            raise InvalidURLError("Could not access video. Please verify the URL and that the video is public.")

        # Prepare temporary directory for download
        tmpdir = await asyncio.to_thread(tempfile.mkdtemp)
        
        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': os.path.join(tmpdir, '%(title)s.%(ext)s'),
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'quiet': True,
            'no_warnings': True,
        }

        try:
            # Download and convert
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                await asyncio.to_thread(ydl.download, [url])
            
            files = os.listdir(tmpdir)
            mp3_file = None
            for f in files:
                if f.endswith('.mp3'):
                    mp3_file = os.path.join(tmpdir, f)
                    break

            if not mp3_file or not os.path.exists(mp3_file):
                raise MediaDownloadError("MP3 conversion failed or output file could not be generated.")

            # Check filesize to make sure it is under the Discord limit
            file_size = os.path.getsize(mp3_file)
            max_size = 25 * 1024 * 1024  # 25 MB
            if file_size > max_size:
                raise MediaDownloadError(f"Converted audio file ({file_size / (1024*1024):.1f}MB) exceeds Discord's 25MB upload limit.")

            with open(mp3_file, 'rb') as f:
                discord_file = discord.File(f, filename=os.path.basename(mp3_file))
                await ctx.reply(file=discord_file)

        except (InvalidURLError, MediaTooLongError, MediaDownloadError):
            raise
        except Exception as e:
            logger.error(f"Failed to convert YouTube to MP3: {e}")
            raise MediaDownloadError(f"Failed to download or convert the video: {e}")
        finally:
            # Cleanup temp directory
            await asyncio.to_thread(shutil.rmtree, tmpdir, ignore_errors=True)

    @commands.hybrid_command(name="avatar", aliases=["av", "pfp"])
    @app_commands.describe(user="User to view (mention, username, or user ID)")
    async def avatar(
        self,
        ctx: commands.Context,
        user: Optional[Union[discord.Member, discord.User]] = None,
    ):
        """Shows a user's full-size avatar and banner."""
        await ctx.defer()

        target = user or ctx.author
        member: Optional[discord.Member] = target if isinstance(target, discord.Member) else None
        if member is None and ctx.guild is not None:
            member = ctx.guild.get_member(target.id)
            if member is None:
                try:
                    member = await ctx.guild.fetch_member(target.id)
                except discord.HTTPException:
                    logger.debug("User %s is not a member of guild %s.", target.id, ctx.guild.id)

        profile_user: Union[discord.User, discord.Member] = target
        try:
            fetched = await self.bot.fetch_user(target.id)
            if fetched is not None:
                profile_user = fetched
        except discord.HTTPException:
            logger.debug("Could not fetch full user profile for %s; using cached object.", target.id)

        view = AvatarView(profile_user, member)
        message = await ctx.reply(
            view=view,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = message

    @commands.hybrid_command(name="invite", aliases=["addbot", "add"])
    async def invite(self, ctx):
        """Get the official invite link to add spl1ceAI to your server."""
        from cogs.utils.cards import build_invite_card
        view = build_invite_card(self.bot)
        await ctx.reply(view=view, mention_author=False)

    @commands.hybrid_command(name="support", aliases=["helpdesk", "community"])
    async def support(self, ctx):
        """Get the link to the official spl1ceAI support and community server."""
        from cogs.utils.cards import build_support_card
        view = build_support_card(self.bot)
        await ctx.reply(view=view, mention_author=False)


async def setup(bot):
    await bot.add_cog(Tools(bot))
