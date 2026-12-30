import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.asset import Asset

from cogs.tools import (
    AvatarContainer,
    AvatarView,
    Tools,
    build_avatar_media_items,
    resolve_primary_guild_tag,
)


def _make_primary_guild(tag: str | None = None, *, enabled: bool = True):
    return SimpleNamespace(id=55555, tag=tag, identity_enabled=enabled)


def _make_user(
    *,
    user_id: int = 123456789,
    name: str = "splice_dev",
    avatar_key: str | None = "abcdef123456",
    banner_key: str | None = None,
    default_index: int = 2,
    bot: bool = False,
    guild_tag: str | None = None,
    tag_enabled: bool = True,
) -> MagicMock:
    user = MagicMock(spec=discord.User)
    user.id = user_id
    user.name = name
    user.bot = bot
    user.primary_guild = (
        _make_primary_guild(guild_tag, enabled=tag_enabled)
        if guild_tag is not None
        else _make_primary_guild(None, enabled=False)
    )
    user.avatar = Asset._from_avatar(None, user_id, avatar_key) if avatar_key else None
    user.default_avatar = Asset._from_default_avatar(None, default_index)
    user.display_avatar = user.avatar or user.default_avatar
    user.banner = Asset._from_user_banner(None, user_id, banner_key) if banner_key else None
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
    default_index: int = 2,
    bot: bool = False,
    guild_tag: str | None = None,
    tag_enabled: bool = True,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.bot = bot
    member.primary_guild = (
        _make_primary_guild(guild_tag, enabled=tag_enabled)
        if guild_tag is not None
        else _make_primary_guild(None, enabled=False)
    )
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
    return member


def _get_container(view: AvatarView) -> AvatarContainer:
    containers = [c for c in view.children if isinstance(c, AvatarContainer)]
    assert len(containers) == 1
    return containers[0]


def _get_texts(container: AvatarContainer) -> list[str]:
    return [c.content for c in container.children if isinstance(c, discord.ui.TextDisplay)]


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

    def test_primary_guild_tag_requires_identity_enabled(self):
        enabled_user = _make_user(guild_tag="niri", tag_enabled=True)
        disabled_user = _make_user(guild_tag="niri", tag_enabled=False)
        no_tag_user = _make_user(guild_tag=None)

        self.assertEqual(resolve_primary_guild_tag(enabled_user), "niri")
        self.assertIsNone(resolve_primary_guild_tag(disabled_user))
        self.assertIsNone(resolve_primary_guild_tag(no_tag_user))


class TestAvatarView(unittest.IsolatedAsyncioTestCase):
    async def test_single_avatar_card_has_clean_title_and_caption_below_image(self):
        user = _make_user(user_id=42424242, name="cool_user_name", avatar_key="av1")
        view = AvatarView(user)
        container = _get_container(view)

        self.assertIsNone(container.accent_color)
        self.assertEqual(
            [type(c) for c in container.children],
            [
                discord.ui.TextDisplay,
                discord.ui.Separator,
                discord.ui.MediaGallery,
                discord.ui.TextDisplay,
            ],
        )

        texts = _get_texts(container)
        self.assertEqual(texts[0], "# Avatar")
        self.assertEqual(texts[1], "<@42424242>\n-# " + r"cool\_user\_name")

        urls = _get_gallery_urls(container)
        self.assertEqual(len(urls), 1)
        self.assertTrue(urls[0].endswith("/av1.png?size=4096"))

        self.assertEqual(_get_buttons(container), [])
        self.assertTrue(view.is_finished())
        self.assertTrue(len(view.to_components()) > 0)

    async def test_caption_shows_server_tag_or_bot_instead_of_tag(self):
        tagged_user = _make_user(user_id=111, name="robins", avatar_key="av1", guild_tag="niri")
        tagged_view = AvatarView(tagged_user)
        self.assertEqual(_get_texts(_get_container(tagged_view))[1], "<@111> • **niri**\n-# robins")

        bot_user = _make_user(user_id=222, name="spl1ceai", avatar_key="bot_av", bot=True, guild_tag="ignored")
        bot_view = AvatarView(bot_user)
        self.assertEqual(_get_texts(_get_container(bot_view))[1], "<@222> • **Bot**\n-# spl1ceai")

    async def test_avatar_and_banner_tabs_switch_cleanly_above_separator(self):
        user = _make_user(
            user_id=555,
            name="alice",
            avatar_key="global_av",
            banner_key="a_banner_gif",
            guild_tag="niri",
        )
        view = AvatarView(user)
        self.assertFalse(view.is_finished())

        container = _get_container(view)
        self.assertIsNone(container.accent_color)
        self.assertEqual(
            [type(c) for c in container.children],
            [
                discord.ui.TextDisplay,
                discord.ui.ActionRow,
                discord.ui.Separator,
                discord.ui.MediaGallery,
                discord.ui.TextDisplay,
            ],
        )
        texts = _get_texts(container)
        self.assertEqual(texts[0], "# Avatar")
        self.assertEqual(texts[1], "<@555> • **niri**\n-# alice")

        buttons = _get_buttons(container)
        self.assertEqual([b.label for b in buttons], ["Avatar", "Banner"])
        self.assertEqual(buttons[0].style, discord.ButtonStyle.primary)
        self.assertEqual(buttons[1].style, discord.ButtonStyle.secondary)
        self.assertFalse(buttons[0].disabled)
        self.assertFalse(buttons[1].disabled)

        # Clicking the already-active blurple tab defers cleanly without re-editing
        same_tab_interaction = MagicMock(spec=discord.Interaction)
        same_tab_interaction.response = MagicMock()
        same_tab_interaction.response.defer = AsyncMock()
        same_tab_interaction.response.edit_message = AsyncMock()
        await buttons[0].callback(same_tab_interaction)
        same_tab_interaction.response.defer.assert_awaited_once()
        same_tab_interaction.response.edit_message.assert_not_called()

        # Click "Banner" -> Banner becomes blurple, Avatar becomes grey
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = MagicMock()
        interaction.response.edit_message = AsyncMock()
        await buttons[1].callback(interaction)

        interaction.response.edit_message.assert_awaited_once_with(view=view)
        updated = _get_container(view)
        updated_texts = _get_texts(updated)
        self.assertEqual(updated_texts[0], "# Avatar")
        self.assertEqual(updated_texts[1], "<@555> • **niri**\n-# alice")
        self.assertTrue(_get_gallery_urls(updated)[0].endswith("/a_banner_gif.gif?size=4096"))
        updated_buttons = _get_buttons(updated)
        self.assertEqual(updated_buttons[0].style, discord.ButtonStyle.secondary)
        self.assertEqual(updated_buttons[1].style, discord.ButtonStyle.primary)
        self.assertFalse(updated_buttons[0].disabled)
        self.assertFalse(updated_buttons[1].disabled)

        view.stop()

    async def test_multi_media_tabs_switch_across_server_global_and_banner(self):
        user = _make_user(user_id=777, name="alice", avatar_key="global_av", banner_key="a_banner_gif")
        member = _make_member(user_id=777, name="alice", avatar_key="global_av", guild_avatar_key="server_av")
        view = AvatarView(user, member)

        container = _get_container(view)
        self.assertTrue(_get_gallery_urls(container)[0].endswith("/server_av.png?size=4096"))

        buttons = _get_buttons(container)
        self.assertEqual([b.label for b in buttons], ["Server Avatar", "Global Avatar", "Banner"])
        self.assertEqual(
            [b.style for b in buttons],
            [discord.ButtonStyle.primary, discord.ButtonStyle.secondary, discord.ButtonStyle.secondary],
        )
        self.assertTrue(all(not b.disabled for b in buttons))

        # Click "Global Avatar"
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = MagicMock()
        interaction.response.edit_message = AsyncMock()
        await buttons[1].callback(interaction)

        updated = _get_container(view)
        self.assertTrue(_get_gallery_urls(updated)[0].endswith("/global_av.png?size=4096"))
        updated_buttons = _get_buttons(updated)
        self.assertEqual(
            [b.style for b in updated_buttons],
            [discord.ButtonStyle.secondary, discord.ButtonStyle.primary, discord.ButtonStyle.secondary],
        )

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
        self.assertEqual([b.label for b in buttons], ["Avatar", "Banner"])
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

    async def test_command_works_in_dm_and_disables_mention_pings(self):
        author = _make_user(user_id=100, name="dm_user", avatar_key="dm_av")
        fetched = _make_user(
            user_id=100,
            name="dm_user",
            avatar_key="dm_av",
            banner_key="dm_banner",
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
        kwargs = ctx.reply.await_args.kwargs
        sent_view = kwargs["view"]
        self.assertIsInstance(sent_view, AvatarView)
        self.assertEqual(sent_view.message, sent_msg)
        self.assertEqual([i.key for i in sent_view.items], ["global_avatar", "banner"])
        self.assertIsNone(_get_container(sent_view).accent_color)
        allowed = kwargs["allowed_mentions"]
        self.assertIsInstance(allowed, discord.AllowedMentions)
        self.assertFalse(allowed.users)
        self.assertFalse(allowed.roles)
        self.assertFalse(allowed.everyone)
        sent_view.stop()

    async def test_command_in_guild_fetches_uncached_member_and_profile(self):
        plain_user = _make_user(user_id=200, name="guildie", avatar_key="glob")
        guild_member = _make_member(
            user_id=200,
            name="guildie",
            avatar_key="glob",
            guild_avatar_key="srv",
        )
        fetched = _make_user(
            user_id=200,
            name="guildie",
            avatar_key="glob",
            banner_key="bnr",
        )

        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=fetched)

        guild = MagicMock()
        guild.id = 99999
        guild.get_member = MagicMock(return_value=None)
        guild.fetch_member = AsyncMock(return_value=guild_member)

        ctx = MagicMock()
        ctx.author = _make_user(user_id=999, name="caller")
        ctx.guild = guild
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock(return_value=MagicMock())

        cog = Tools(bot)
        await cog.avatar.callback(cog, ctx, user=plain_user)

        guild.get_member.assert_called_once_with(200)
        guild.fetch_member.assert_awaited_once_with(200)
        sent_view = ctx.reply.await_args.kwargs["view"]
        self.assertEqual(
            [i.key for i in sent_view.items],
            ["server_avatar", "global_avatar", "banner"],
        )
        sent_view.stop()

    async def test_command_in_guild_handles_non_member_user_id_cleanly(self):
        external_user = _make_user(user_id=201, name="outsider", avatar_key="ext_av")
        fetched = _make_user(user_id=201, name="outsider", avatar_key="ext_av", banner_key="ext_bnr")

        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=fetched)

        guild = MagicMock()
        guild.id = 99999
        guild.get_member = MagicMock(return_value=None)
        response = MagicMock(status=404, reason="Not Found")
        guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(response, "Unknown Member"))

        ctx = MagicMock()
        ctx.author = _make_user(user_id=999, name="caller")
        ctx.guild = guild
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock(return_value=MagicMock())

        cog = Tools(bot)
        await cog.avatar.callback(cog, ctx, user=external_user)

        sent_view = ctx.reply.await_args.kwargs["view"]
        self.assertEqual([i.key for i in sent_view.items], ["global_avatar", "banner"])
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
