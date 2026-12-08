import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot as bot_module
from cogs.billing.cog import Billing, resolve_webhook_port
from cogs.dev import Dev, is_branch_update_allowed, parse_update_target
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

    def test_parse_update_target_main_pr_branch_and_validation(self):
        # Default / main works even when non-main updates are disabled (prod)
        self.assertEqual(parse_update_target(None, allow_non_main=False), ("branch", "main", "main"))
        self.assertEqual(parse_update_target("main", allow_non_main=False), ("branch", "main", "main"))

        with self.assertRaises(ValueError):
            parse_update_target("19", allow_non_main=False)
        with self.assertRaises(ValueError):
            parse_update_target("fix/quote-command", allow_non_main=False)

        # PR formats when enabled (test bot)
        self.assertEqual(parse_update_target("19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(parse_update_target("#19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(parse_update_target("pr/19", allow_non_main=True), ("pr", "19", "PR #19"))
        self.assertEqual(
            parse_update_target("<https://github.com/spl1ce0/spl1ceAI/pull/19>", allow_non_main=True),
            ("pr", "19", "PR #19"),
        )

        # Branch names when enabled
        self.assertEqual(
            parse_update_target("fix/quote-command", allow_non_main=True),
            ("branch", "fix/quote-command", "branch `fix/quote-command`"),
        )

        # Reject unsafe refs / injection attempts
        for bad in ("; rm -rf /", "../main", "-flag", "foo..bar", "bad name"):
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}"):
                parse_update_target(bad, allow_non_main=True)

    def test_is_branch_update_allowed_env_flag(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(is_branch_update_allowed())
        with patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "1"}, clear=True):
            self.assertTrue(is_branch_update_allowed())
        with patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "false"}, clear=True):
            self.assertFalse(is_branch_update_allowed())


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

    async def test_update_bot_rejects_pr_when_locked_to_main(self):
        fake_bot = MagicMock()
        fake_bot.db_manager = MagicMock()
        fake_bot.db_manager.save_system_state = AsyncMock()

        ctx = MagicMock()
        ctx.message = MagicMock()
        ctx.message.add_reaction = AsyncMock()
        ctx.reply = AsyncMock()

        cog = Dev(fake_bot)
        with patch.dict(os.environ, {}, clear=True):
            await cog.update_bot.callback(cog, ctx, target="#19")

        ctx.message.add_reaction.assert_awaited_once_with(Emojis.ERROR)
        ctx.reply.assert_awaited_once()
        self.assertIn("ALLOW_BRANCH_UPDATE=1", ctx.reply.call_args.args[0])
        fake_bot.db_manager.save_system_state.assert_not_awaited()

    async def test_update_bot_invokes_script_with_pr_and_bot_pid_and_cleans_up_on_error(self):
        fake_bot = MagicMock()
        fake_bot.user = MagicMock()
        fake_bot.db_manager = MagicMock()
        fake_bot.db_manager.save_system_state = AsyncMock()
        fake_bot.db_manager.delete_system_state = AsyncMock()

        status_msg = MagicMock()
        status_msg.id = 999
        status_msg.edit = AsyncMock()

        ctx = MagicMock()
        ctx.channel = MagicMock(id=10)
        ctx.message = MagicMock(id=20)
        ctx.message.add_reaction = AsyncMock()
        ctx.message.remove_reaction = AsyncMock()
        ctx.reply = AsyncMock(return_value=status_msg)

        fake_proc = MagicMock()
        fake_proc.returncode = 1
        fake_proc.communicate = AsyncMock(return_value=(b"", b"fatal: couldn't find remote ref pull/999/head"))

        cog = Dev(fake_bot)
        with (
            patch.dict(os.environ, {"ALLOW_BRANCH_UPDATE": "1"}, clear=True),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec,
        ):
            await cog.update_bot.callback(cog, ctx, target="#999")

        mock_exec.assert_awaited_once()
        args = mock_exec.call_args.args
        kwargs = mock_exec.call_args.kwargs
        self.assertEqual(args, ("./update.sh", "pr", "999"))
        self.assertEqual(kwargs["env"]["BOT_PID"], str(os.getpid()))
        fake_bot.db_manager.delete_system_state.assert_awaited_once_with("restart_info")
        status_msg.edit.assert_awaited_once()
        self.assertIn("PR #999", status_msg.edit.call_args.kwargs["content"])


if __name__ == "__main__":
    unittest.main()
