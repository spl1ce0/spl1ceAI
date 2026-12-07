import os
import tempfile
import unittest

import asqlite

from cogs.utils.constants import DefaultSettings
from cogs.utils.db import DatabaseManager


class TestDatabaseManagerGuildDefaults(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_bot.db")
        self.conn = await asqlite.connect(self.db_path)
        self.db_manager = DatabaseManager(self.conn)
        await self.db_manager.initialize()

    async def asyncTearDown(self):
        await self.conn.close()
        self._tmpdir.cleanup()

    async def test_initialize_default_guild_settings_inserts_row(self):
        guild_id = 987654321012345678

        await self.db_manager.initialize_default_guild_settings(guild_id)

        stored = await self.db_manager.get_guild_settings(guild_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored, DefaultSettings.get_defaults_dict())

    async def test_initialize_default_guild_settings_is_idempotent(self):
        guild_id = 111222333444555666

        await self.db_manager.initialize_default_guild_settings(guild_id)
        await self.db_manager.update_guild_setting(guild_id, "prefix", "?")
        await self.db_manager.initialize_default_guild_settings(guild_id)

        stored = await self.db_manager.get_guild_settings(guild_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored["prefix"], "?")

    async def test_chatbot_channels_crud_and_toggle_preserves_channels(self):
        guild_id = 4242424242

        await self.db_manager.initialize_default_guild_settings(guild_id)
        await self.db_manager.set_chatbot_enabled(guild_id, True)
        saved = await self.db_manager.set_chatbot_channels(guild_id, [1001, 1002, 1001])
        self.assertEqual(saved, [1001, 1002])

        stored = await self.db_manager.get_guild_settings(guild_id)
        self.assertEqual(stored["cbc_enabled"], 1)
        self.assertEqual(stored["cbc_channels"], [1001, 1002])
        self.assertEqual(stored["cbc"], 1001)

        # Disabling preserves saved channels while clearing legacy cbc
        await self.db_manager.set_chatbot_enabled(guild_id, False)
        stored_off = await self.db_manager.get_guild_settings(guild_id)
        self.assertEqual(stored_off["cbc_enabled"], 0)
        self.assertEqual(stored_off["cbc_channels"], [1001, 1002])
        self.assertIsNone(stored_off["cbc"])

        # Re-enabling restores legacy cbc from first saved channel
        await self.db_manager.set_chatbot_enabled(guild_id, True)
        stored_on = await self.db_manager.get_guild_settings(guild_id)
        self.assertEqual(stored_on["cbc_enabled"], 1)
        self.assertEqual(stored_on["cbc_channels"], [1001, 1002])
        self.assertEqual(stored_on["cbc"], 1001)

        all_rows = await self.db_manager.get_all_guild_settings()
        by_guild = {row["guild_id"]: row for row in all_rows}
        self.assertEqual(by_guild[guild_id]["cbc_channels"], [1001, 1002])

    async def test_legacy_cbc_column_migrates_to_chatbot_channels_table(self):
        legacy_path = os.path.join(self._tmpdir.name, "legacy_bot.db")
        legacy_conn = await asqlite.connect(legacy_path)
        try:
            async with legacy_conn.cursor() as cursor:
                await cursor.execute(
                    "CREATE TABLE guild_settings ("
                    "guild_id INTEGER PRIMARY KEY, "
                    "prefix TEXT NOT NULL DEFAULT '!', "
                    "cbc INTEGER, "
                    "log_channel INTEGER, "
                    "llm_primary TEXT NOT NULL DEFAULT 'gemini-3.8-flash', "
                    "llm_backup1 TEXT NOT NULL DEFAULT 'gemini-3.7-flash', "
                    "llm_backup2 TEXT NOT NULL DEFAULT 'anthropic', "
                    "llm_backup3 TEXT NOT NULL DEFAULT 'deepseek', "
                    "llm_timeout INTEGER NOT NULL DEFAULT 15, "
                    "reply_ping INTEGER NOT NULL DEFAULT 1)"
                )
                await cursor.execute("INSERT INTO guild_settings (guild_id, cbc) VALUES (?, ?)", (10, 555001))
                await cursor.execute("INSERT INTO guild_settings (guild_id, cbc) VALUES (?, ?)", (20, None))
                await legacy_conn.commit()

            legacy_db = DatabaseManager(legacy_conn)
            await legacy_db.initialize()

            g10 = await legacy_db.get_guild_settings(10)
            g20 = await legacy_db.get_guild_settings(20)
            self.assertEqual(g10["cbc_enabled"], 1)
            self.assertEqual(g10["cbc_channels"], [555001])
            self.assertEqual(g10["cbc"], 555001)
            self.assertEqual(g20["cbc_enabled"], 0)
            self.assertEqual(g20["cbc_channels"], [])
            self.assertIsNone(g20["cbc"])
        finally:
            await legacy_conn.close()


if __name__ == "__main__":
    unittest.main()
