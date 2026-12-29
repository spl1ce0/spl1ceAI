import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.asset import Asset

from cogs.tools import (
    AvatarContainer,
    AvatarView,
    Tools,
    build_avatar_media_items,
    resolve_profile_accent_color,
)


def _make_user(
    *,
    user_id: int = 123456789,
    name: str = "splice_dev",
    avatar_key: str | None = "abcdef123456",
    banner_key: str | None = None,
    accent_color: discord.Color | None = None,
    default_index: int = 2,
) -> MagicMock:
    user = MagicMock(spec=discord.User)
    user.id = user_id
    user.name = name
    user.avatar = Asset._from_avatar(None, user_id, avatar_key) if avatar_key else None
    user.default_avatar = Asset._from_default_avatar(None, default_index)
    user.display_avatar = user.avatar or user.default_avatar
    user.banner = Asset._from_user_banner(None, user_id, banner_key) if banner_key else None
    user.accent_color = accent_color
    return user


def _make_member(
    *,
    user_id: int = 123456789,
    guild_id: int = 987654321,
    name: str = "splice_dev",
    avatar_key: str | None = "abcdef123456",
    guild_avatar_key: str | None = None,
    guild_banner_key: str | None = None,
    banner_key: str | None = None,
    accent_color: discord.Color | None = None,
    role_color: discord.Color | None = None,
    default_index: int = 2,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.avatar = Asset._from_avatar(None, user_id, avatar_key) if avatar_key else None
    member.default_avatar = Asset._from_default_avatar(None, default_index)
    member.guild_avatar = (
        Asset._from_guild_avatar(None, guild_id, user_id, guild_avatar_key)
        if guild_avatar_key
        else None
    )
    member.display_avatar = member.guild_avatar or member.avatar or member.default_avatar
    member.guild_banner = (
        Asset._from_guild_banner(None, guild_id, user_id, guild_banner_key)
        if guild_banner_key
        else None
    )
    member.banner = Asset._from_user_banner(None, user_id, banner_key) if banner_key else None
    member.accent_color = accent_color
    member.color = role_color if role_color is not None else discord.Color.default()
    return member


def _get_container(view: AvatarView) -> AvatarContainer:
    containers = [c for c in view.children if isinstance(c, AvatarContainer)]
    assert len(containers) == 1
    return containers[0]


def _get_header_text(container: AvatarContainer) -> str:
    texts = [c.content for c in container.children if isinstance(c, discord.ui.TextDisplay)]
    return "\n".join(texts)


def _get_gallery_urls(container: AvatarContainer) -> list[str]:
    urls: list[str] = []
    for child in container.children:
        if isinstance(child, discord.ui.MediaGallery):
            for item in child.items:
                urls.append(item.media.url)
    return urls


def _get_buttons(container: AvatarContainer) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for child in container.children:
        if isinstance(child, discord.ui.ActionRow):
            for item in child.children:
                if isinstance(item, discord.ui.Button):
                    buttons.append(item)
    return buttons


class TestAvatarHelpers(unittest.TestCase):
    def test_global_custom_static_and_animated_avatar_use_4096(self):
        static_user = _make_user(avatar_key="static123")
        items = build_avatar_media_items(static_user)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].label, "Avatar")
        self.assertTrue(items[0].url.endswith("/static123.png?size=4096"))

        anim_user = _make_user(avatar_key="a_animated999")
        anim_items = build_avatar_media_items(anim_user)
        self.assertEqual(len(anim_items), 1)
        self.assertTrue(anim_items[0].url.endswith("/a_animated999.gif?size=4096"))

    def test_default_avatar_keeps_clean_url(self):
        user = _make_user(avatar_key=None, default_index=4)
        items = build_avatar_media_items(user)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://cdn.discordapp.com/embed/avatars/4.png")

    def test_server_avatar_global_avatar_and_banner_order(self):
        user = _make_user(avatar_key="global1", banner_key="banner1")
        member = _make_member(avatar_key="global1", guild_avatar_key="server1")
        items = build_avatar_media_items(user, member)

        self.assertEqual(
            [(i.key, i.label) for i in items],
            [
                ("server_avatar", "Server Avatar"),
                ("global_avatar", "Global Avatar"),
                ("banner", "Banner"),
            ],
        )
        self.assertIn("size=4096", items[0].url)
        self.assertIn("size=4096", items[1].url)
        self.assertIn("size=4096", items[2].url)

    def test_server_and_global_banners_both_exposed(self):
        user = _make_user(avatar_key="global1", banner_key="gbanner")
        member = _make_member(avatar_key="global1", guild_banner_key="sbanner")
        items = build_avatar_media_items(user, member)

        self.assertEqual(
            [(i.key, i.label) for i in items],
            [
                ("global_avatar", "Avatar"),
                ("server_banner", "Server Banner"),
                ("global_banner", "Global Banner"),
            ],
        )

    def test_accent_color_prefers_profile_then_role_then_none(self):
        profile_color = discord.Color.from_rgb(255, 100, 50)
        role_color = discord.Color.from_rgb(10, 200, 120)

        user_with_accent = _make_user(accent_color=profile_color)
        member_with_role = _make_member(role_color=role_color)
        self.assertEqual(resolve_profile_accent_color(user_with_accent, member_with_role), profile_color)

        user_no_accent = _make_user(accent_color=None)
        self.assertEqual(resolve_profile_accent_color(user_no_accent, member_with_role), role_color)

        member_default_role = _make_member(role_color=discord.Color.default())
        self.assertIsNone(resolve_profile_accent_color(user_no_accent, member_default_role))
        self.assertIsNone(resolve_profile_accent_color(user_no_accent, None))


class TestAvatarView(unittest.IsolatedAsyncioTestCase):
    async def test_single_avatar_card_has_no_buttons_no_id_and_stops_view(self):
        accent = discord.Color.from_rgb(80, 120, 255)
        user = _make_user(user_id=42424242, name="cool_user_name", avatar_key="av1", accent_color=accent)
        view = AvatarView(user)
        container = _get_container(view)

        self.assertEqual(container.accent_color, accent)
        header = _get_header_text(container)
        self.assertIn(r"cool\_user\_name", header)
        self.assertIn("-# Avatar", header)
        self.assertNotIn("42424242", header)

        urls = _get_gallery_urls(container)
        self.assertEqual(len(urls), 1)
        self.assertTrue(urls[0].endswith("/av1.png?size=4096"))

        self.assertEqual(_get_buttons(container), [])
        self.assertTrue(view.is_finished())
        # Verify Components V2 serialization succeeds cleanly.
        self.assertTrue(len(view.to_components()) > 0)

    async def test_multi_media_toggle_switches_between_server_global_and_banner(self):
        user = _make_user(name="alice", avatar_key="global_av", banner_key="a_banner_gif")
        member = _make_member(name="alice", avatar_key="global_av", guild_avatar_key="server_av")
        view = AvatarView(user, member)
        self.assertFalse(view.is_finished())

        container = _get_container(view)
        self.assertIn("-# Server Avatar", _get_header_text(container))
        self.assertTrue(_get_gallery_urls(container)[0].endswith("/server_av.png?size=4096"))

        buttons = _get_buttons(container)
        self.assertEqual([b.label for b in buttons], ["Server Avatar", "Global Avatar", "Banner"])
        self.assertTrue(buttons[0].disabled)
        self.assertFalse(buttons[1].disabled)
        self.assertFalse(buttons[2].disabled)

        # Click "Banner"
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = MagicMock()
        interaction.response.edit_message = AsyncMock()
        await buttons[2].callback(interaction)

        interaction.response.edit_message.assert_awaited_once_with(view=view)
        updated = _get_container(view)
        self.assertIn("-# Banner", _get_header_text(updated))
        self.assertTrue(_get_gallery_urls(updated)[0].endswith("/a_banner_gif.gif?size=4096"))
        updated_buttons = _get_buttons(updated)
        self.assertFalse(updated_buttons[0].disabled)
        self.assertFalse(updated_buttons[1].disabled)
        self.assertTrue(updated_buttons[2].disabled)

        # Click "Global Avatar"
        interaction2 = MagicMock(spec=discord.Interaction)
        interaction2.response = MagicMock()
        interaction2.response.edit_message = AsyncMock()
        await updated_buttons[1].callback(interaction2)

        updated2 = _get_container(view)
        self.assertIn("-# Global Avatar", _get_header_text(updated2))
        self.assertTrue(_get_gallery_urls(updated2)[0].endswith("/global_av.png?size=4096"))

        view.stop()

    async def test_on_timeout_disables_all_buttons(self):
        user = _make_user(name="alice", avatar_key="global_av", banner_key="banner_img")
        view = AvatarView(user)
        msg = MagicMock()
        msg.edit = AsyncMock()
        view.message = msg

        await view.on_timeout()

        msg.edit.assert_awaited_once_with(view=view)
        buttons = _get_buttons(_get_container(view))
        self.assertTrue(all(b.disabled for b in buttons))
        view.stop()


class TestAvatarCommand(unittest.IsolatedAsyncioTestCase):
    def test_command_allows_dms_and_keeps_aliases(self):
        bot = MagicMock()
        cog = Tools(bot)
        cmd = cog.avatar

        self.assertEqual(cmd.name, "avatar")
        self.assertEqual(list(cmd.aliases), ["av", "pfp"])
        check_names = [getattr(c, "__qualname__", "") for c in cmd.checks]
        self.assertFalse(any("guild_only" in n for n in check_names))

    async def test_command_works_in_dm_for_author_and_external_user(self):
        author = _make_user(user_id=100, name="dm_user", avatar_key="dm_av")
        fetched = _make_user(
            user_id=100,
            name="dm_user",
            avatar_key="dm_av",
            banner_key="dm_banner",
            accent_color=discord.Color.teal(),
        )
        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=fetched)

        ctx = MagicMock()
        ctx.author = author
        ctx.guild = None
        ctx.defer = AsyncMock()
        sent_msg = MagicMock()
        ctx.reply = AsyncMock(return_value=sent_msg)

        cog = Tools(bot)
        await cog.avatar.callback(cog, ctx, user=None)

        ctx.defer.assert_awaited_once()
        bot.fetch_user.assert_awaited_once_with(100)
        ctx.reply.assert_awaited_once()
        sent_view = ctx.reply.await_args.kwargs["view"]
        self.assertIsInstance(sent_view, AvatarView)
        self.assertEqual(sent_view.message, sent_msg)
        self.assertEqual([i.key for i in sent_view.items], ["global_avatar", "banner"])
        self.assertEqual(sent_view.accent_color, discord.Color.teal())
        sent_view.stop()

    async def test_command_in_guild_upgrades_user_to_member_and_fetches_profile(self):
        plain_user = _make_user(user_id=200, name="guildie", avatar_key="glob")
        guild_member = _make_member(
            user_id=200,
            name="guildie",
            avatar_key="glob",
            guild_avatar_key="srv",
            role_color=discord.Color.gold(),
        )
        fetched = _make_user(
            user_id=200,
            name="guildie",
            avatar_key="glob",
            banner_key="bnr",
            accent_color=None,
        )

        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=fetched)

        guild = MagicMock()
        guild.get_member = MagicMock(return_value=guild_member)

        ctx = MagicMock()
        ctx.author = _make_user(user_id=999, name="caller")
        ctx.guild = guild
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock(return_value=MagicMock())

        cog = Tools(bot)
        await cog.avatar.callback(cog, ctx, user=plain_user)

        guild.get_member.assert_called_once_with(200)
        sent_view = ctx.reply.await_args.kwargs["view"]
        self.assertEqual(
            [i.key for i in sent_view.items],
            ["server_avatar", "global_avatar", "banner"],
        )
        self.assertEqual(sent_view.accent_color, discord.Color.gold())
        sent_view.stop()

    async def test_command_falls_back_gracefully_when_fetch_user_fails(self):
        target = _make_user(user_id=300, name="cached_only", avatar_key="c_av")
        bot = MagicMock()
        response = MagicMock(status=429, reason="Too Many Requests")
        bot.fetch_user = AsyncMock(side_effect=discord.HTTPException(response, "rate limited"))

        ctx = MagicMock()
        ctx.author = target
        ctx.guild = None
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock(return_value=MagicMock())

        cog = Tools(bot)
        await cog.avatar.callback(cog, ctx, user=target)

        ctx.reply.assert_awaited_once()
        sent_view = ctx.reply.await_args.kwargs["view"]
        self.assertEqual([i.key for i in sent_view.items], ["global_avatar"])
        self.assertTrue(sent_view.is_finished())


if __name__ == "__main__":
    unittest.main()
