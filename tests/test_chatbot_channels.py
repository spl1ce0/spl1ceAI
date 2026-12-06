import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asqlite
import discord

from cogs import dashboard_api
from cogs.ai.cog import AI
from cogs.settings import CBCRemoveSelect, CBCSelect, SettingsView
from cogs.utils.constants import DefaultSettings
from cogs.utils.db import DatabaseManager


def _make_text_channel(channel_id: int, name: str, category_name: str = "General"):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.name = name
    ch.category = SimpleNamespace(name=category_name) if category_name else None
    return ch


def _make_guild(guild_id: int, channels: list):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "Test Guild"
    guild.channels = channels
    guild.text_channels = channels
    by_id = {ch.id: ch for ch in channels}
    guild.get_channel.side_effect = lambda cid: by_id.get(cid)
    guild.me = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True))
    return guild


def _make_interaction(user_id: int = 999):
    interaction = MagicMock()
    interaction.user = SimpleNamespace(id=user_id)
    interaction.response = MagicMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    return interaction


def _collect_items(container_or_view, item_type):
    found = []
    for child in getattr(container_or_view, "children", []):
        if isinstance(child, item_type):
            found.append(child)
        if hasattr(child, "children"):
            found.extend(_collect_items(child, item_type))
        accessory = getattr(child, "accessory", None)
        if accessory is not None and isinstance(accessory, item_type):
            found.append(accessory)
    return found


class TestChatbotChannelHelpers(unittest.TestCase):
    def test_plan_limits_for_free_premium_and_byok(self):
        free = DefaultSettings.get_defaults_dict()
        self.assertEqual(DefaultSettings.get_max_chatbot_channels(free), 2)

        premium = {**DefaultSettings.get_defaults_dict(), "is_premium": 1}
        self.assertEqual(DefaultSettings.get_max_chatbot_channels(premium), 10)

        byok = {**DefaultSettings.get_defaults_dict(), "byok_gemini_key": "key-123"}
        self.assertEqual(DefaultSettings.get_max_chatbot_channels(byok), 10)

    def test_active_channels_respects_toggle_and_downgrade_limit(self):
        settings = {
            **DefaultSettings.get_defaults_dict(),
            "is_premium": 0,
            "cbc_enabled": 1,
            "cbc_channels": [101, 102, 103, 104],
        }
        # Free plan enforces cap of 2 active channels even if more were saved previously
        self.assertEqual(DefaultSettings.get_active_chatbot_channels(settings), [101, 102])

        # Disabling returns no active channels while keeping configured list
        settings["cbc_enabled"] = 0
        self.assertEqual(DefaultSettings.get_active_chatbot_channels(settings), [])
        self.assertEqual(DefaultSettings.get_configured_chatbot_channels(settings), [101, 102, 103, 104])

    def test_legacy_single_cbc_fallback(self):
        legacy_only = {"cbc": 777}
        self.assertTrue(DefaultSettings.is_chatbot_enabled(legacy_only))
        self.assertEqual(DefaultSettings.get_active_chatbot_channels(legacy_only), [777])


class TestAIMultiChannelTriggers(unittest.IsolatedAsyncioTestCase):
    def _make_cog(self, settings_cache: dict):
        bot = SimpleNamespace(
            user=SimpleNamespace(id=5000),
            settings_cache=settings_cache,
        )
        cog = object.__new__(AI)
        cog.bot = bot
        cog.active_summons = {}
        return cog

    def _make_message(self, guild_id: int, channel_id: int, mentioned: bool = True, bot_user=None):
        msg = MagicMock(spec=discord.Message)
        msg.is_system.return_value = False
        msg.type = discord.MessageType.default
        msg.guild = SimpleNamespace(id=guild_id)
        msg.channel = SimpleNamespace(id=channel_id)
        msg.mentions = [bot_user] if (mentioned and bot_user) else []
        msg.reference = None
        return msg

    async def test_triggers_across_multiple_channels_and_respects_toggle_and_limit(self):
        guild_id = 12345
        settings = {
            **DefaultSettings.get_defaults_dict(),
            "is_premium": 0,
            "cbc_enabled": 1,
            "cbc_channels": [101, 102, 103],
        }
        cog = self._make_cog({guild_id: settings})

        # Channels 1 and 2 are active on Free plan when mentioned
        for cid in (101, 102):
            msg = self._make_message(guild_id, cid, mentioned=True, bot_user=cog.bot.user)
            should_reply, _, is_cbc = await cog._parse_message_triggers(msg)
            self.assertTrue(should_reply)
            self.assertTrue(is_cbc)

        # Unmentioned message in active chatbot channel is ignored
        unmentioned = self._make_message(guild_id, 101, mentioned=False, bot_user=cog.bot.user)
        should_reply, _, is_cbc = await cog._parse_message_triggers(unmentioned)
        self.assertFalse(should_reply)
        self.assertTrue(is_cbc)

        # Channel 3 exceeds Free cap of 2
        msg_over = self._make_message(guild_id, 103, mentioned=True, bot_user=cog.bot.user)
        should_reply, _, is_cbc = await cog._parse_message_triggers(msg_over)
        self.assertFalse(should_reply)
        self.assertFalse(is_cbc)

        # Upgrading to Premium activates channel 3 immediately
        settings["is_premium"] = 1
        should_reply, _, is_cbc = await cog._parse_message_triggers(msg_over)
        self.assertTrue(should_reply)
        self.assertTrue(is_cbc)

        # Toggling off disables all chatbot channels
        settings["cbc_enabled"] = 0
        msg_ch1 = self._make_message(guild_id, 101, mentioned=True, bot_user=cog.bot.user)
        should_reply, _, is_cbc = await cog._parse_message_triggers(msg_ch1)
        self.assertFalse(should_reply)
        self.assertFalse(is_cbc)


class TestChatbotChannelsSettingsUI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_ui.db")
        self.conn = await asqlite.connect(self.db_path)
        self.db_manager = DatabaseManager(self.conn)
        await self.db_manager.initialize()

        self.guild_id = 8888
        await self.db_manager.initialize_default_guild_settings(self.guild_id)
        settings = await self.db_manager.get_guild_settings(self.guild_id)

        self.channels = [_make_text_channel(200 + i, f"chat-{i}") for i in range(12)]
        self.guild = _make_guild(self.guild_id, self.channels)
        self.bot = SimpleNamespace(
            db_manager=self.db_manager,
            settings_cache={self.guild_id: settings},
        )

    async def asyncTearDown(self):
        await self.conn.close()
        self._tmpdir.cleanup()

    async def test_intuitive_first_enable_add_select_remove_and_toggle_flow(self):
        view = SettingsView(self.bot.settings_cache[self.guild_id], self.guild, self.bot)
        view.render_cbc_settings(reset_slots=True)

        # Initially disabled: no selects, no Add/Remove buttons
        self.assertEqual(len(_collect_items(view, CBCSelect)), 0)
        labels = [b.label for b in _collect_items(view, discord.ui.Button) if b.label]
        self.assertNotIn("Add Channel", labels)
        self.assertNotIn("Remove Channel", labels)

        # 1. Enable for the first time -> NO select menu yet, ONLY Add Channel button
        await view.toggle_cbc(_make_interaction())
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_enabled"], 1)
        self.assertEqual(len(_collect_items(view, CBCSelect)), 0)
        buttons = {b.label: b for b in _collect_items(view, discord.ui.Button) if b.label}
        self.assertIn("Add Channel", buttons)
        self.assertFalse(buttons["Add Channel"].disabled)
        self.assertNotIn("Remove Channel", buttons)

        # 2. Click Add Channel -> 1 select menu appears + Remove Channel appears + Add Channel stays
        await view.add_cbc_slot(_make_interaction())
        selects = _collect_items(view, CBCSelect)
        self.assertEqual(len(selects), 1)
        self.assertEqual(selects[0].placeholder, "Select ChatBot channel...")
        buttons = {b.label: b for b in _collect_items(view, discord.ui.Button) if b.label}
        self.assertIn("Add Channel", buttons)
        self.assertFalse(buttons["Add Channel"].disabled)
        self.assertIn("Remove Channel", buttons)

        # 3. Pick channel 200 in slot 0 -> persisted to DB and cache
        await view.update_cbc_slot(_make_interaction(), 0, 200)
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_channels"], [200])
        self.assertEqual(await self.db_manager.get_chatbot_channels(self.guild_id), [200])

        # 4. Click Add Channel again -> 2nd select appears, excludes 200, and Free limit (2) disables Add
        await view.add_cbc_slot(_make_interaction())
        selects = _collect_items(view, CBCSelect)
        self.assertEqual(len(selects), 2)
        slot2_option_values = [opt.value for opt in selects[1].options]
        self.assertNotIn("200", slot2_option_values)
        buttons = {b.label: b for b in _collect_items(view, discord.ui.Button) if b.label}
        self.assertTrue(buttons["Add Channel"].disabled)

        # 5. Pick channel 201 in slot 1 -> both saved
        await view.update_cbc_slot(_make_interaction(), 1, 201)
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_channels"], [200, 201])

        # 6. Click Remove Channel with 2 configured channels -> shows CBCRemoveSelect
        await view.begin_or_execute_cbc_remove(_make_interaction())
        remove_selects = _collect_items(view, CBCRemoveSelect)
        self.assertEqual(len(remove_selects), 1)

        # 7. Remove slot 0 (#chat-0) -> keeps slot 1 (#chat-1) and re-enables Add Channel
        await view.remove_cbc_slot(_make_interaction(), 0)
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_channels"], [201])
        self.assertEqual(await self.db_manager.get_chatbot_channels(self.guild_id), [201])
        self.assertEqual(len(_collect_items(view, CBCSelect)), 1)
        buttons = {b.label: b for b in _collect_items(view, discord.ui.Button) if b.label}
        self.assertFalse(buttons["Add Channel"].disabled)

        # 8. Toggle OFF preserves [201], toggle ON restores it
        await view.toggle_cbc(_make_interaction())
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_enabled"], 0)
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_channels"], [201])
        self.assertEqual(len(_collect_items(view, CBCSelect)), 0)

        await view.toggle_cbc(_make_interaction())
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_enabled"], 1)
        self.assertEqual(len(_collect_items(view, CBCSelect)), 1)

        # 9. Removing the single remaining slot removes it in one click -> back to 0-select state
        await view.begin_or_execute_cbc_remove(_make_interaction())
        self.assertEqual(self.bot.settings_cache[self.guild_id]["cbc_channels"], [])
        self.assertEqual(len(_collect_items(view, CBCSelect)), 0)
        buttons = {b.label: b for b in _collect_items(view, discord.ui.Button) if b.label}
        self.assertIn("Add Channel", buttons)
        self.assertNotIn("Remove Channel", buttons)

    async def test_premium_ten_channels_fits_discord_component_limit(self):
        await self.db_manager.update_guild_setting(self.guild_id, "is_premium", 1)
        await self.db_manager.set_chatbot_enabled(self.guild_id, True)
        ten_ids = [ch.id for ch in self.channels[:10]]
        await self.db_manager.set_chatbot_channels(self.guild_id, ten_ids)
        self.bot.settings_cache[self.guild_id] = await self.db_manager.get_guild_settings(self.guild_id)

        view = SettingsView(self.bot.settings_cache[self.guild_id], self.guild, self.bot)
        view.render_cbc_settings(reset_slots=True)

        self.assertEqual(len(_collect_items(view, CBCSelect)), 10)
        self.assertLessEqual(view._total_children, 40)
        self.assertTrue(len(view.to_components()) > 0)

        # Remove mode with 10 channels must also stay within Discord's 40-component cap
        await view.begin_or_execute_cbc_remove(_make_interaction())
        self.assertEqual(len(_collect_items(view, CBCRemoveSelect)), 1)
        self.assertLessEqual(view._total_children, 40)
        self.assertTrue(len(view.to_components()) > 0)


class TestDashboardAPIMultiChannel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_api.db")
        self.conn = await asqlite.connect(self.db_path)
        self.db_manager = DatabaseManager(self.conn)
        await self.db_manager.initialize()

        self.guild_id = 7777
        await self.db_manager.initialize_default_guild_settings(self.guild_id)
        settings = await self.db_manager.get_guild_settings(self.guild_id)
        channels = [_make_text_channel(300 + i, f"chan-{i}") for i in range(4)]
        self.guild = _make_guild(self.guild_id, channels)
        self.bot = SimpleNamespace(
            db_manager=self.db_manager,
            settings_cache={self.guild_id: settings},
            get_guild=lambda gid: self.guild if gid == self.guild_id else None,
        )

    async def asyncTearDown(self):
        await self.conn.close()
        self._tmpdir.cleanup()

    def _make_request(self, body=None):
        req = MagicMock()
        req.match_info = {"guild_id": str(self.guild_id)}
        req.headers = {"Authorization": "Bearer test-token"}
        req.app = {"bot": self.bot}
        req.json = AsyncMock(return_value=body if body is not None else {})
        return req

    async def test_schema_exposes_multi_channel_metadata(self):
        resp = await dashboard_api.handle_settings_schema(self._make_request())
        payload = json.loads(resp.text)
        cbc_field = next(s for s in payload["settings"] if s["id"] == "cbc_enabled")
        self.assertEqual(cbc_field["channelKey"], "cbc_channel")
        self.assertEqual(cbc_field["channelsKey"], "cbc_channels")
        self.assertTrue(cbc_field["multiSelect"])
        self.assertEqual(cbc_field["limits"]["free"], 2)
        self.assertEqual(cbc_field["limits"]["premium"], 10)

    async def test_get_and_save_multi_channel_and_legacy_compat(self):
        with patch.object(dashboard_api, "verify_user_guild_admin", AsyncMock(return_value=True)):
            # Save 2 channels (within Free limit)
            save_resp = await dashboard_api.handle_save_guild_settings(
                self._make_request({"cbc_enabled": True, "cbc_channels": ["300", "301"]})
            )
            self.assertEqual(save_resp.status, 200)

            get_resp = await dashboard_api.handle_get_guild_settings(self._make_request())
            data = json.loads(get_resp.text)["settings"]
            self.assertTrue(data["cbc_enabled"])
            self.assertEqual(data["cbc_channels"], ["300", "301"])
            self.assertEqual(data["cbc_channel"], "300")
            self.assertEqual(data["max_chatbot_channels"], 2)

            # Reject >2 channels on Free plan
            overflow_resp = await dashboard_api.handle_save_guild_settings(
                self._make_request({"cbc_enabled": True, "cbc_channels": ["300", "301", "302"]})
            )
            self.assertEqual(overflow_resp.status, 400)

            # Toggle OFF preserves saved channels
            off_resp = await dashboard_api.handle_save_guild_settings(
                self._make_request({"cbc_enabled": False})
            )
            self.assertEqual(off_resp.status, 200)
            get_off = json.loads((await dashboard_api.handle_get_guild_settings(self._make_request())).text)["settings"]
            self.assertFalse(get_off["cbc_enabled"])
            self.assertEqual(get_off["cbc_channels"], ["300", "301"])

            # Legacy single-channel payload still works
            legacy_resp = await dashboard_api.handle_save_guild_settings(
                self._make_request({"cbc_enabled": True, "cbc_channel": "302"})
            )
            self.assertEqual(legacy_resp.status, 200)
            get_legacy = json.loads((await dashboard_api.handle_get_guild_settings(self._make_request())).text)["settings"]
            self.assertTrue(get_legacy["cbc_enabled"])
            self.assertEqual(get_legacy["cbc_channels"], ["302"])
            self.assertEqual(get_legacy["cbc_channel"], "302")


if __name__ == "__main__":
    unittest.main()
