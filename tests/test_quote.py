import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image

from cogs.errors import ErrorCardView, ErrorHandler
from cogs.fun import Fun
from cogs.utils.constants import ErrorMessages
from cogs.utils.exceptions import QuoteError
from cogs.utils.quote_card import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    Token,
    _load_font,
    _truncate_tokens,
    _wrap_tokens,
    download_avatar,
    extract_message_text,
    fetch_emoji_images,
    render_quote_card,
    sanitize_reply_text,
    tokenize_emojis,
    unicode_to_twemoji_codepoint,
)


def _make_png_bytes(color=(255, 0, 0, 255), size=(32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FakeBinaryResponse:
    def __init__(self, status: int, data: bytes = b""):
        self.status = status
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self):
        return self._data


class FakeWebSession:
    def __init__(self, routes: dict[str, FakeBinaryResponse | Exception]):
        self.routes = routes
        self.requested_urls: list[str] = []

    def get(self, url: str, **kwargs):
        self.requested_urls.append(url)
        res = self.routes.get(url, FakeBinaryResponse(404, b"not found"))
        if isinstance(res, Exception):
            raise res
        return res


def _extract_view_text(view: discord.ui.LayoutView) -> str:
    parts = []
    for item in view.children:
        if isinstance(item, discord.ui.Container):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    parts.append(child.content)
    return "\n".join(parts)


def _make_mock_message(
    *,
    clean_content: str = "Hello world",
    author_name: str = "Alice",
    avatar_url: str = "https://cdn.discordapp.com/avatars/1/abc.png?size=1024",
    embeds=None,
    stickers=None,
    attachments=None,
    message_snapshots=None,
    reference=None,
    channel=None,
):
    msg = MagicMock(spec=discord.Message)
    msg.clean_content = clean_content
    msg.content = clean_content
    msg.embeds = embeds or []
    msg.stickers = stickers or []
    msg.attachments = attachments or []
    msg.message_snapshots = message_snapshots or []
    msg.reference = reference
    msg.channel = channel or MagicMock(id=200)

    avatar_asset = MagicMock()
    avatar_asset.with_format.return_value = avatar_asset
    avatar_asset.with_size.return_value = avatar_asset
    avatar_asset.url = avatar_url

    author = MagicMock()
    author.display_name = author_name
    author.display_avatar = avatar_asset
    msg.author = author
    return msg


class TestQuoteCardHelpers(unittest.TestCase):
    def test_tokenize_emojis_custom_and_unicode(self):
        tokens = tokenize_emojis("Hi <:wave:12345> <a:spin:67890> 😂 🏳️‍🌈 ❤️")
        self.assertEqual(
            [(t.kind, t.value, t.key) for t in tokens],
            [
                ("text", "Hi ", None),
                ("discord_emoji", ":wave:", ("discord", "12345")),
                ("text", " ", None),
                ("discord_emoji", ":spin:", ("discord", "67890")),
                ("text", " ", None),
                ("unicode_emoji", "😂", ("twemoji", "1f602")),
                ("text", " ", None),
                ("unicode_emoji", "🏳️‍🌈", ("twemoji", "1f3f3-fe0f-200d-1f308")),
                ("text", " ", None),
                ("unicode_emoji", "❤️", ("twemoji", "2764")),
            ],
        )

    def test_twemoji_codepoint_strips_fe0f_only_without_zwj(self):
        self.assertEqual(unicode_to_twemoji_codepoint("❤️"), "2764")
        self.assertEqual(unicode_to_twemoji_codepoint("1️⃣"), "31-20e3")
        self.assertEqual(unicode_to_twemoji_codepoint("🏳️‍🌈"), "1f3f3-fe0f-200d-1f308")
        self.assertEqual(unicode_to_twemoji_codepoint("🇺🇸"), "1f1fa-1f1f8")

    def test_extract_message_text_fallbacks_and_timestamps(self):
        msg_ts = _make_mock_message(clean_content="Meet at <t:1700000000:R>!")
        self.assertEqual(extract_message_text(msg_ts), "Meet at 2023-11-14 22:13 UTC!")

        embed = SimpleNamespace(title="Patch Notes", description="Fixed quote card")
        msg_embed = _make_mock_message(clean_content="", embeds=[embed])
        self.assertEqual(extract_message_text(msg_embed), "Patch Notes\nFixed quote card")

        sticker = SimpleNamespace(name="wumpus_wave")
        msg_sticker = _make_mock_message(clean_content="", stickers=[sticker])
        self.assertEqual(extract_message_text(msg_sticker), "[Sticker: wumpus_wave]")

        msg_attach = _make_mock_message(clean_content="", attachments=[MagicMock()])
        self.assertEqual(extract_message_text(msg_attach), ErrorMessages.QUOTE_ATTACHMENT_PLACEHOLDER)
        self.assertNotIn("*", extract_message_text(msg_attach))

        snap = SimpleNamespace(content="Forwarded wisdom", embeds=[], stickers=[], attachments=[])
        msg_fwd = _make_mock_message(clean_content="", message_snapshots=[snap])
        self.assertEqual(extract_message_text(msg_fwd), "Forwarded wisdom")

        msg_empty = _make_mock_message(clean_content="")
        self.assertEqual(extract_message_text(msg_empty), ErrorMessages.QUOTE_NO_TEXT_PLACEHOLDER)
        self.assertNotIn("*", extract_message_text(msg_empty))

    def test_sanitize_reply_text_collapses_newlines(self):
        self.assertEqual(sanitize_reply_text("line one\n\nline   two\tthree"), "line one line two three")

    def test_wrap_preserves_newlines_and_breaks_long_unbroken_words(self):
        img = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT))
        from PIL import ImageDraw

        draw = ImageDraw.Draw(img)
        font = _load_font((), 24)
        long_url = "https://example.com/" + "a" * 120
        lines = _wrap_tokens(f"First line\n{long_url}", draw, font, 24, 300, {})
        self.assertGreaterEqual(len(lines), 3)
        self.assertEqual("".join(t.value for t in lines[0]), "First line")
        for line in lines:
            line_text = "".join(t.value for t in line)
            self.assertLessEqual(draw.textlength(line_text, font=font), 305)

    def test_truncate_tokens_never_slices_inside_custom_emoji(self):
        img = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT))
        from PIL import ImageDraw

        draw = ImageDraw.Draw(img)
        font = _load_font((), 20)
        emoji_img = Image.new("RGBA", (32, 32), (255, 255, 0, 255))
        emojis = {("discord", "999999999999999999"): emoji_img}
        tokens = tokenize_emojis("@Bob: check out this super long reply <:custom:999999999999999999> end")
        truncated = _truncate_tokens(tokens, draw, font, 20, 260, emojis)
        rendered_text = "".join(t.value for t in truncated if t.kind == "text")
        self.assertNotIn("<:custom", rendered_text)
        self.assertTrue(rendered_text.endswith("…"))


class TestQuoteCardRenderingAndFetching(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_emoji_images_handles_404_corrupt_and_deduplicates(self):
        good_png = _make_png_bytes((0, 255, 0, 255))
        session = FakeWebSession(
            {
                "https://cdn.discordapp.com/emojis/111.png?size=96": FakeBinaryResponse(200, good_png),
                "https://cdn.discordapp.com/emojis/222.png?size=96": FakeBinaryResponse(404, b"<html>404</html>"),
                "https://cdn.discordapp.com/emojis/333.png?size=96": FakeBinaryResponse(200, b"not-a-png"),
                "https://cdn.jsdelivr.net/gh/twitter/twemoji@14.0.2/assets/72x72/1f602.png": FakeBinaryResponse(
                    200, good_png
                ),
            }
        )

        images = await fetch_emoji_images(
            session,
            ["<:ok:111> <:ok:111> <:missing:222> <:bad:333> 😂"],
        )

        self.assertIn(("discord", "111"), images)
        self.assertIn(("twemoji", "1f602"), images)
        self.assertNotIn(("discord", "222"), images)
        self.assertNotIn(("discord", "333"), images)
        self.assertEqual(len(session.requested_urls), 4)

    async def test_download_avatar_falls_back_on_error(self):
        session = FakeWebSession({"https://example.com/bad.png": FakeBinaryResponse(500, b"err")})
        img = await download_avatar(session, "https://example.com/bad.png")
        self.assertEqual(img.mode, "RGBA")
        self.assertEqual(img.size, (600, 600))

    def test_render_quote_card_monochrome_vs_color_and_long_text(self):
        avatar = Image.new("RGBA", (256, 256), (40, 120, 220, 128))
        emoji_img = Image.new("RGBA", (64, 64), (255, 200, 0, 255))
        emojis = {("discord", "111"): emoji_img}

        # Default monochrome card
        buf_bw = render_quote_card(
            avatar=avatar,
            quote_text="Hello <:ok:111>\nSecond line!\n" + ("Very long quote sentence. " * 60),
            quote_author="Alice",
            reply_author="Bob",
            reply_content="Replying\nwith newlines <:ok:111> and lots of extra words that must truncate cleanly",
            emoji_images=emojis,
            color=False,
        )
        with Image.open(buf_bw) as out_bw:
            self.assertEqual(out_bw.size, (CANVAS_WIDTH, CANVAS_HEIGHT))
            self.assertEqual(out_bw.mode, "L")

        # Full-color card
        buf_color = render_quote_card(
            avatar=avatar,
            quote_text="Colorful quote <:ok:111> <:missing:999>",
            quote_author="Alice",
            emoji_images=emojis,
            color=True,
        )
        with Image.open(buf_color) as out_color:
            self.assertEqual(out_color.size, (CANVAS_WIDTH, CANVAS_HEIGHT))
            self.assertEqual(out_color.mode, "RGB")


class TestQuoteCommandAndPermissions(unittest.IsolatedAsyncioTestCase):
    def _make_ctx(self, *, guild_id=100, channel_id=200, can_view=True, can_history=True):
        bot = MagicMock()
        bot.tree = MagicMock()
        bot.web_client = FakeWebSession(
            {
                "https://cdn.discordapp.com/avatars/1/abc.png?size=1024": FakeBinaryResponse(
                    200, _make_png_bytes((120, 180, 240, 255), (128, 128))
                )
            }
        )
        bot.fetch_channel = AsyncMock()

        ctx = MagicMock()
        ctx.bot = bot
        ctx.author = MagicMock(id=42)
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock()
        ctx.message = MagicMock()
        ctx.message.reference = None

        channel = MagicMock()
        channel.id = channel_id
        perms = SimpleNamespace(view_channel=can_view, read_message_history=can_history)
        channel.permissions_for = MagicMock(return_value=perms)
        channel.fetch_message = AsyncMock()
        ctx.channel = channel

        if guild_id is not None:
            guild = MagicMock()
            guild.id = guild_id
            guild.get_channel_or_thread = MagicMock(return_value=channel)
            ctx.guild = guild
            channel.guild = guild
        else:
            ctx.guild = None
            channel.guild = None

        return bot, ctx

    async def test_fetch_rejects_cross_guild_link(self):
        bot, ctx = self._make_ctx(guild_id=100, channel_id=200)
        cog = Fun(bot)

        with self.assertRaises(QuoteError) as err:
            await cog._fetch_target_message(ctx, "https://discord.com/channels/999/300/400")
        self.assertEqual(str(err.exception), ErrorMessages.QUOTE_NO_PERMISSION)
        bot.fetch_channel.assert_not_awaited()

    async def test_fetch_rejects_private_channel_without_permissions(self):
        bot, ctx = self._make_ctx(guild_id=100, channel_id=200, can_view=False, can_history=True)
        cog = Fun(bot)

        with self.assertRaises(QuoteError) as err:
            await cog._fetch_target_message(ctx, "https://discord.com/channels/100/200/400")
        self.assertEqual(str(err.exception), ErrorMessages.QUOTE_NO_PERMISSION)
        ctx.channel.fetch_message.assert_not_awaited()

    async def test_fetch_supports_discordapp_and_angle_brackets_and_threads(self):
        bot, ctx = self._make_ctx(guild_id=100, channel_id=200)
        target = _make_mock_message(clean_content="From thread!")
        ctx.channel.fetch_message.return_value = target
        cog = Fun(bot)

        msg = await cog._fetch_target_message(ctx, "<https://discordapp.com/channels/100/200/555/>")
        self.assertIs(msg, target)
        ctx.guild.get_channel_or_thread.assert_called_once_with(200)
        ctx.channel.fetch_message.assert_awaited_once_with(555)

    async def test_fetch_handles_dm_links_safely_without_crashing(self):
        bot, ctx = self._make_ctx(guild_id=None, channel_id=200)
        target = _make_mock_message(clean_content="In DM!")
        ctx.channel.fetch_message.return_value = target
        cog = Fun(bot)

        msg = await cog._fetch_target_message(ctx, "https://discord.com/channels/@me/200/777")
        self.assertIs(msg, target)

        with self.assertRaises(QuoteError):
            await cog._fetch_target_message(ctx, "https://discord.com/channels/100/200/777")

    async def test_quote_command_sends_png_file_from_reply(self):
        bot, ctx = self._make_ctx(guild_id=100, channel_id=200)
        target = _make_mock_message(clean_content="Wise words")
        ctx.message.reference = SimpleNamespace(message_id=888, channel_id=200, resolved=target)

        cog = Fun(bot)
        await cog.quote.callback(cog, ctx)

        ctx.defer.assert_awaited_once()
        ctx.reply.assert_awaited_once()
        sent_file = ctx.reply.call_args.kwargs.get("file")
        self.assertIsInstance(sent_file, discord.File)
        self.assertEqual(sent_file.filename, "quote.png")

    async def test_context_menu_registers_unloads_and_renders(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        bot.web_client = FakeWebSession(
            {
                "https://cdn.discordapp.com/avatars/1/abc.png?size=1024": FakeBinaryResponse(
                    200, _make_png_bytes((200, 100, 50, 255), (128, 128))
                )
            }
        )
        cog = Fun(bot)
        await bot.add_cog(cog)

        ctx_cmd = bot.tree.get_command("Quote", type=discord.AppCommandType.message)
        self.assertIsInstance(ctx_cmd, app_commands.ContextMenu)

        interaction = MagicMock()
        interaction.guild = None
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        target = _make_mock_message(clean_content="Right-clicked quote!")
        await cog.quote_context_menu_callback(interaction, target)

        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        sent_file = interaction.followup.send.call_args.kwargs.get("file")
        self.assertIsInstance(sent_file, discord.File)
        self.assertEqual(sent_file.filename, "quote.png")

        await bot.remove_cog("Fun")
        self.assertIsNone(bot.tree.get_command("Quote", type=discord.AppCommandType.message))

    async def test_error_handler_renders_quote_error_for_prefix_and_app_commands(self):
        bot = MagicMock()
        bot.tree = MagicMock()
        handler = ErrorHandler(bot)

        # Prefix / hybrid path
        ctx = MagicMock()
        ctx.command = MagicMock(spec=["qualified_name", "signature"])
        ctx.command.qualified_name = "quote"
        ctx.command.signature = "[message_id_or_link] [color=False]"
        ctx.cog = MagicMock(qualified_name="Dev")  # skip db telemetry in unit test
        ctx.prefix = "!"
        ctx.reply = AsyncMock()

        await handler.on_command_error(ctx, commands.CommandInvokeError(QuoteError(ErrorMessages.QUOTE_BAD_ARGUMENT)))
        ctx.reply.assert_awaited_once()
        view = ctx.reply.call_args.kwargs.get("view")
        self.assertIsInstance(view, ErrorCardView)
        self.assertIn(ErrorMessages.QUOTE_BAD_ARGUMENT, _extract_view_text(view))

        # App command / context menu path
        interaction = MagicMock()
        interaction.command = MagicMock()
        interaction.command.name = "Quote"
        interaction.command.binding = MagicMock(qualified_name="Dev")
        interaction.response = MagicMock()
        interaction.response.is_done.return_value = True
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        err = app_commands.CommandInvokeError(MagicMock(), QuoteError(ErrorMessages.QUOTE_RENDER_FAILED))
        await handler.on_app_command_error(interaction, err)
        interaction.followup.send.assert_awaited_once()
        self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))
        app_view = interaction.followup.send.call_args.kwargs.get("view")
        self.assertIsInstance(app_view, ErrorCardView)
        self.assertIn(ErrorMessages.QUOTE_RENDER_FAILED, _extract_view_text(app_view))


if __name__ == "__main__":
    unittest.main()
