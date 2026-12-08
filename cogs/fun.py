import discord
from discord import app_commands, ui
from discord.ext import commands
import yt_dlp
import asyncio
import random
import logging
import tempfile
import os
import re
from discord.ext.commands import MemberConverter
from cogs.utils.constants import Emojis, ErrorMessages
from cogs.utils.exceptions import QuoteError
from cogs.utils.quote_card import (
    download_avatar,
    extract_message_text,
    fetch_emoji_images,
    render_quote_card,
    sanitize_reply_text,
)

logger = logging.getLogger(__name__)

MESSAGE_LINK_RE = re.compile(
    r"^<?https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)/?(?:\?[^>\s]*)?>?$"
)



class FakeBanContainer(ui.Container):
    
    BANNED_EMOJI = Emojis.BANNED

    def __init__(self, user: discord.Member, reason: str):
        super().__init__()
        self.user = user
        self.reason = reason
        self._make_container()


    def _make_container(self):
        banDisplay = ui.TextDisplay(f"### {self.BANNED_EMOJI} {self.user.mention} has been banned.\n")
        self.add_item(banDisplay)

        reasonDisplay = ui.TextDisplay(f"- **Reason:** {self.reason}")
        self.add_item(reasonDisplay)
        
        self.accent_color = discord.Color.red()



class Fun(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sealion_collection_url = "https://www.tiktok.com/@lukysgaming/collection/seelion-7603137602169932566"
        self.anoomals_collection_url = "https://www.tiktok.com/@lukysgaming/collection/anoomols-7629020086997371670"
        self.common_ydl_opts = {
            'no_warnings': True,
            'quiet': True,
            'extractor_args': {
                'tiktok': {
                    'api_hostname': 'api22-normal-c-useast2a.tiktokv.com'
                }
            }
        }
        self.quote_context_menu = app_commands.ContextMenu(
            name="Quote",
            callback=self.quote_context_menu_callback,
        )

    async def cog_load(self):
        self.bot.tree.add_command(self.quote_context_menu, override=True)

    async def cog_unload(self):
        self.bot.tree.remove_command(
            self.quote_context_menu.name,
            type=self.quote_context_menu.type,
        )

    @commands.hybrid_command(name="are_you_alive", aliases=["alive", "are_u_alive", "areualive"])
    async def are_you_alive(self, ctx):
        """Tells if the bot is alive."""
        await ctx.reply(f"Yes I'm alive, broski. {Emojis.YELLOW_LOOK}")

    async def _send_random_tiktok(self, ctx, collection_url: str, command_name: str, emoji: str):
        await ctx.defer()
        
        typing_context = ctx.typing() if ctx.interaction is None else asyncio.Lock()
        
        async with typing_context:
            try:
                ydl_opts_info = {
                    **self.common_ydl_opts,
                    'extract_flat': True,
                }
                
                with yt_dlp.YoutubeDL(ydl_opts_info) as ydl:
                    info = await asyncio.to_thread(ydl.extract_info, collection_url, download=False)
                    
                if 'entries' not in info:
                    return await ctx.reply(ErrorMessages.TIKTOK_NO_VIDEOS)
                
                urls = [entry.get('url') or f"https://www.tiktok.com/video/{entry['id']}" for entry in info['entries']]
                random.shuffle(urls)

                MAX_ATTEMPTS = min(len(urls), 3)
                last_error = ""

                for attempt in range(MAX_ATTEMPTS):
                    video_url = urls[attempt]
                    
                    try:
                        with yt_dlp.YoutubeDL(self.common_ydl_opts) as ydl:
                            real_info = await asyncio.to_thread(ydl.extract_info, video_url, download=False)
                            duration = real_info.get('duration')
                        
                        import shutil
                        tmpdir = await asyncio.to_thread(tempfile.mkdtemp)
                        try:
                            target_mb = 7
                            audio_bitrate_kbps = 96
                            
                            if duration:
                                total_bits = target_mb * 8 * 1024 * 1024
                                audio_bits = audio_bitrate_kbps * 1000 * duration
                                video_bitrate_kbps = max(int((total_bits - audio_bits) / duration / 1000), 100)
                            else:
                                video_bitrate_kbps = 1000 

                            ydl_opts_temp = {
                                **self.common_ydl_opts,
                                'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
                                'merge_output_format': 'mp4',
                                'outtmpl': f'{tmpdir}/video_%(id)s.%(ext)s',
                                'postprocessor_args': {
                                    'ffmpeg': [
                                        '-c:v', 'libx264',
                                        '-profile:v', 'baseline',   
                                        '-level', '3.0',
                                        '-pix_fmt', 'yuv420p',
                                        '-r', '30',
                                        '-b:v', f'{video_bitrate_kbps}k',
                                        '-maxrate', f'{video_bitrate_kbps}k',
                                        '-bufsize', f'{video_bitrate_kbps * 2}k',
                                        '-preset', 'veryfast',
                                        '-c:a', 'aac',
                                        '-b:a', f'{audio_bitrate_kbps}k',
                                        '-movflags', '+faststart',
                                    ]
                                },
                            }
                            
                            with yt_dlp.YoutubeDL(ydl_opts_temp) as ydl:
                                await asyncio.to_thread(ydl.download, [video_url])
                            
                            files = [f for f in os.listdir(tmpdir) if not f.endswith('.part')]
                            if not files:
                                continue
                            
                            actual_filename = files[0]
                            video_path = os.path.join(tmpdir, actual_filename)
                            
                            with open(video_path, 'rb') as f:
                                discord_file = discord.File(f, filename="tiktok.mp4")
                                await ctx.reply(file=discord_file)
                                return 
                        finally:
                            await asyncio.to_thread(shutil.rmtree, tmpdir, ignore_errors=True)
                                
                    except Exception as e:
                        last_error = str(e)
                        logger.warning(f"Attempt {attempt + 1} failed for {video_url}: {e}")
                        continue

                await ctx.reply(ErrorMessages.tiktok_failed(last_error))
                        
            except Exception as e:
                logger.error(f"{command_name.capitalize()} command failed: {e}")
                await ctx.reply(ErrorMessages.tiktok_general_error(command_name, emoji, str(e)))

    @commands.hybrid_command(name="sealion")
    async def sealion(self, ctx):
        """Sends a random sealion video from lukysgaming's collection!"""
        await self._send_random_tiktok(
            ctx, 
            self.sealion_collection_url, 
            command_name="sealion", 
            emoji="🦭"
        )

    @commands.hybrid_command(name="anoomals", aliases=["anoomols"])
    async def anoomals(self, ctx):
        """Sends a random anoomals video from lukysgaming's collection!"""
        await self._send_random_tiktok(
            ctx, 
            self.anoomals_collection_url, 
            command_name="anoomals", 
            emoji="🐾"
        )


    
    @commands.hybrid_command(name="ban", aliases=[])
    async def fakeban(self, ctx, member, *, reason):
        """Sends a fake ban message."""

        try:
            user = await MemberConverter().convert(ctx, member)
        except commands.MemberNotFound:  
            await ctx.reply(ErrorMessages.QUOTE_MEMBER_NOT_FOUND, ephemeral=True)  
            return
        
        ban_container = FakeBanContainer(user, reason)
        
        view = ui.LayoutView()
        view.add_item(ban_container)

        await ctx.reply(view=view)

    async def _resolve_channel(self, guild: discord.Guild | None, channel_id: int):
        if guild is not None:
            channel = guild.get_channel_or_thread(channel_id)
            if channel is not None:
                return channel
            fetched = await self.bot.fetch_channel(channel_id)
            if getattr(fetched, "guild", None) != guild:
                raise QuoteError(ErrorMessages.QUOTE_NO_PERMISSION)
            return fetched
        return await self.bot.fetch_channel(channel_id)

    def _ensure_author_can_view(self, channel, author, guild: discord.Guild | None) -> None:
        if guild is None:
            return
        perms_for = getattr(channel, "permissions_for", None)
        if perms_for is None:
            return
        perms = perms_for(author)
        if not (perms.view_channel and perms.read_message_history):
            raise QuoteError(ErrorMessages.QUOTE_NO_PERMISSION)

    async def _fetch_target_message(self, ctx, query: str = None) -> discord.Message:
        if not query:
            ref = getattr(getattr(ctx, "message", None), "reference", None)
            if ref and ref.message_id:
                if isinstance(ref.resolved, discord.Message):
                    return ref.resolved
                ref_channel_id = getattr(ref, "channel_id", None)
                try:
                    if ref_channel_id and ref_channel_id != ctx.channel.id:
                        ref_channel = await self._resolve_channel(ctx.guild, ref_channel_id)
                        self._ensure_author_can_view(ref_channel, ctx.author, ctx.guild)
                        return await ref_channel.fetch_message(ref.message_id)
                    return await ctx.channel.fetch_message(ref.message_id)
                except QuoteError:
                    raise
                except Exception:
                    raise QuoteError(ErrorMessages.QUOTE_ID_FETCH_FAILED)
            raise QuoteError(ErrorMessages.QUOTE_BAD_ARGUMENT)

        cleaned = query.strip()

        # Check if it is a Discord message link
        match = MESSAGE_LINK_RE.match(cleaned)
        if match:
            link_guild_raw, channel_id_raw, message_id_raw = match.groups()
            channel_id = int(channel_id_raw)
            message_id = int(message_id_raw)

            if ctx.guild is None:
                if link_guild_raw != "@me" or channel_id != ctx.channel.id:
                    raise QuoteError(ErrorMessages.QUOTE_NO_PERMISSION)
                channel = ctx.channel
            else:
                if link_guild_raw == "@me" or int(link_guild_raw) != ctx.guild.id:
                    raise QuoteError(ErrorMessages.QUOTE_NO_PERMISSION)
                try:
                    channel = await self._resolve_channel(ctx.guild, channel_id)
                except QuoteError:
                    raise
                except Exception:
                    raise QuoteError(ErrorMessages.QUOTE_LINK_FETCH_FAILED)
                self._ensure_author_can_view(channel, ctx.author, ctx.guild)

            try:
                return await channel.fetch_message(message_id)
            except Exception:
                raise QuoteError(ErrorMessages.QUOTE_LINK_FETCH_FAILED)

        # Check if it is a digit string (message ID)
        if cleaned.isdigit():
            try:
                return await ctx.channel.fetch_message(int(cleaned))
            except Exception:
                raise QuoteError(ErrorMessages.QUOTE_ID_FETCH_FAILED)

        raise QuoteError(ErrorMessages.QUOTE_INVALID_FORMAT)

    async def _fetch_reply_context(
        self,
        target_msg: discord.Message,
        guild: discord.Guild | None,
    ) -> tuple[str | None, str | None]:
        ref = getattr(target_msg, "reference", None)
        if not (ref and ref.message_id):
            return None, None

        try:
            ref_msg = ref.resolved
            if isinstance(ref_msg, discord.DeletedReferencedMessage):
                return None, None
            if not isinstance(ref_msg, discord.Message):
                ref_channel_id = ref.channel_id
                if guild is None:
                    if ref_channel_id != getattr(target_msg.channel, "id", None):
                        return None, None
                    ref_channel = target_msg.channel
                else:
                    ref_channel = await self._resolve_channel(guild, ref_channel_id)
                ref_msg = await ref_channel.fetch_message(ref.message_id)

            reply_author = ref_msg.author.display_name
            reply_content = sanitize_reply_text(extract_message_text(ref_msg))
            return reply_author, reply_content
        except Exception as e:
            logger.warning(f"Failed to fetch reply reference: {e}")
            return None, None

    async def _build_quote_file(
        self,
        target_msg: discord.Message,
        *,
        guild: discord.Guild | None,
        color: bool = False,
    ) -> discord.File:
        author = target_msg.author
        quote_text = extract_message_text(target_msg)
        reply_author, reply_content = await self._fetch_reply_context(target_msg, guild)

        avatar_url = author.display_avatar.with_format("png").with_size(1024).url
        web_client = getattr(self.bot, "web_client", None)

        avatar, emoji_images = await asyncio.gather(
            download_avatar(web_client, avatar_url),
            fetch_emoji_images(
                web_client,
                (quote_text, author.display_name, reply_author or "", reply_content or ""),
            ),
        )

        try:
            image_bytes = await asyncio.to_thread(
                render_quote_card,
                avatar=avatar,
                quote_text=quote_text,
                quote_author=author.display_name,
                reply_author=reply_author,
                reply_content=reply_content,
                emoji_images=emoji_images,
                color=color,
            )
        except Exception as e:
            logger.exception("Failed to generate quote card image")
            raise QuoteError(ErrorMessages.QUOTE_RENDER_FAILED) from e

        return discord.File(image_bytes, filename="quote.png")

    @commands.hybrid_command(name="quote")
    @app_commands.describe(
        message_id_or_link="Message link or ID (or reply to a message with !quote)",
        color="Keep original colors instead of monochrome (default: False)",
    )
    async def quote(self, ctx, message_id_or_link: str = None, color: bool = False):
        """Generates a quote card image of a message."""
        await ctx.defer()
        target_msg = await self._fetch_target_message(ctx, message_id_or_link)
        discord_file = await self._build_quote_file(target_msg, guild=ctx.guild, color=color)
        await ctx.reply(file=discord_file)

    async def quote_context_menu_callback(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ):
        """Right-click Apps -> Quote message context menu handler."""
        await interaction.response.defer()
        discord_file = await self._build_quote_file(message, guild=interaction.guild, color=False)
        await interaction.followup.send(file=discord_file)


async def setup(bot):
    await bot.add_cog(Fun(bot))
