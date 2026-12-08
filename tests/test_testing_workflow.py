import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot as bot_module
from cogs.billing.cog import Billing, resolve_webhook_port
from cogs.dev import Dev
from cogs.utils.constants import Emojis


class TestRuntimeEnvOverrides(unittest.TestCase):
    def test_resolve_db_path_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot_module.resolve_db_path(), "bot.db")

        with patch.dict(os.environ, {"DB_PATH": "  bot_test.db  "}, clear=True):
            self.assertEqual(bot_module.resolve_db_path(), "bot_test.db")

    def test_resolve_dev_guild_id_handles_empty_valid_and_invalid(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(bot_module.resolve_dev_guild_id())

        with patch.dict(os.environ, {"DEV_GUILD_ID": "1027212609608491148"}, clear=True):
            self.assertEqual(bot_module.resolve_dev_guild_id(), 1027212609608491148)

        with patch.dict(os.environ, {"DEV_GUILD_ID": "not-an-id"}, clear=True):
            self.assertIsNone(bot_module.resolve_dev_guild_id())

    def test_resolve_webhook_port_precedence_and_disable(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8080)

        with patch.dict(os.environ, {"PORT": "9090"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 9090)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "8081", "PORT": "9090"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8081)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "0"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 0)

        with patch.dict(os.environ, {"WEBHOOK_PORT": "invalid"}, clear=True):
            self.assertEqual(resolve_webhook_port(), 8080)


class TestBillingWebhookDisableAndDevSync(unittest.IsolatedAsyncioTestCase):
    async def test_billing_skips_webhook_server_when_port_is_zero(self):
        fake_bot = MagicMock()
        with patch.dict(os.environ, {"WEBHOOK_PORT": "0"}, clear=True):
            cog = Billing(fake_bot)
            self.assertIsNone(cog.webhook_server)
            cog.billing_service.sync_active_subscriptions = AsyncMock()
            await cog.cog_load()
            await cog.cog_unload()

    async def test_commands_sync_local_copies_global_before_syncing(self):
        fake_bot = MagicMock()
        fake_bot.tree = MagicMock()
        fake_bot.tree.copy_global_to = MagicMock()
        fake_bot.tree.sync = AsyncMock(return_value=[])

        guild = MagicMock(spec=discord.Guild)
        guild.id = 123456

        ctx = MagicMock()
        ctx.guild = guild
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()

        cog = Dev(fake_bot)
        with patch("cogs.dev.GuildConverter.convert", new=AsyncMock(return_value=guild)):
            await cog.sync.callback(cog, ctx, scope="local", target=None)

        fake_bot.tree.copy_global_to.assert_called_once_with(guild=guild)
        fake_bot.tree.sync.assert_awaited_once_with(guild=guild)
        ctx.message.add_reaction.assert_awaited_once_with(Emojis.SUCCESS)

    async def test_commands_sync_global_does_not_copy_global(self):
        fake_bot = MagicMock()
        fake_bot.tree = MagicMock()
        fake_bot.tree.copy_global_to = MagicMock()
        fake_bot.tree.sync = AsyncMock(return_value=[])

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()

        cog = Dev(fake_bot)
        await cog.sync.callback(cog, ctx, scope="global", target=None)

        fake_bot.tree.copy_global_to.assert_not_called()
        fake_bot.tree.sync.assert_awaited_once_with(guild=None)
        ctx.message.add_reaction.assert_awaited_once_with(Emojis.SUCCESS)


if __name__ == "__main__":
    unittest.main()
