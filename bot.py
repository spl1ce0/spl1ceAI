import asyncio
import logging
import json
import time
from logging import handlers
from typing import List, Optional

import discord
import asqlite
from aiohttp import ClientSession
from discord.ext import commands
from dotenv import load_dotenv
import os
from cogs.utils.constants import DefaultSettings

load_dotenv(os.getenv("ENV_FILE") or None)

TEST_GUILD_ID = 1027212609608491148

log = logging.getLogger(__name__)


def resolve_db_path() -> str:
    """Returns the SQLite database path from DB_PATH (default: 'bot.db')."""
    return (os.getenv("DB_PATH") or "").strip() or "bot.db"


def resolve_dev_guild_id() -> Optional[int]:
    """Returns the optional guild ID configured for instant slash-command sync on startup."""
    raw = (os.getenv("DEV_GUILD_ID") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        log.warning(f"Ignoring invalid DEV_GUILD_ID value: {raw!r}")
        return None


async def get_prefix(bot, message):
    if not message.guild:
        return DefaultSettings.PREFIX
    
    return bot.settings_cache.get(message.guild.id, {}).get("prefix", DefaultSettings.PREFIX)

class Spl1ceAI(commands.AutoShardedBot):
    def __init__(
        self,
        *args,
        initial_extensions: List[str],
        web_client: ClientSession,
        testing_guild_id: Optional[int] = None,
        **kwargs,
    ):

        super().__init__(
            command_prefix=get_prefix,
            help_command=None,
            *args, 
            **kwargs
        )
        self.web_client = web_client
        self.testing_guild_id = testing_guild_id
        self.initial_extensions = initial_extensions
        self.db: asqlite.Connection = None
        self.db_manager = None
        self.settings_cache = {}
        self.blacklist_cache = set()
        import datetime
        self.start_time = datetime.datetime.now(datetime.timezone.utc)

    async def setup_hook(self) -> None:
        db_path = resolve_db_path()
        self.db = await asqlite.connect(db_path)
        from cogs.utils.db import DatabaseManager
        self.db_manager = DatabaseManager(self.db)
        
        await self.db_manager.initialize()
        self.blacklist_cache = await self.db_manager.get_all_blacklisted_users()
        log.info(f"Loaded {len(self.blacklist_cache)} blacklisted user(s) into cache.")

        # Global command & interaction blacklist guards
        self.add_check(lambda ctx: ctx.author.id not in self.blacklist_cache)

        async def _global_interaction_check(interaction: discord.Interaction) -> bool:
            return interaction.user.id not in self.blacklist_cache
        self.tree.interaction_check = _global_interaction_check

        restart_info_str = await self.db_manager.get_system_state('restart_info')
        if restart_info_str:
            restart_data = json.loads(restart_info_str)
            self.loop.create_task(self.handle_restart_reaction(restart_data))
            await self.db_manager.delete_system_state('restart_info')

        rows = await self.db_manager.get_all_guild_settings()
        for row in rows:
            data = dict(row)
            guild_id = data.pop("guild_id")
            self.settings_cache[guild_id] = data

        for extension in self.initial_extensions:
            log.info(f"Extension {extension} loaded")
            await self.load_extension(extension)

        dev_guild_id = resolve_dev_guild_id()
        if dev_guild_id is not None:
            dev_guild = discord.Object(id=dev_guild_id)
            self.tree.copy_global_to(guild=dev_guild)
            synced = await self.tree.sync(guild=dev_guild)
            log.info(f"Synced {len(synced)} app command(s) to dev guild {dev_guild_id}.")
        

    async def handle_restart_reaction(self, data):
        """Re-fetches the restart message once the bot is ready to react and report time."""
        await self.wait_until_ready()
        
        channel = self.get_channel(data['channel_id'])
        if channel:
            try:
                message = await channel.fetch_message(data['message_id'])
                try:
                    await message.remove_reaction('🔄', self.user)
                except Exception:
                    pass
                
                await message.add_reaction('✅')
                
                end_time = time.time()
                duration = end_time - data['start_time']

                action = data.get('action', 'restart')
                target_label = data.get('target_label')
                if action == 'update':
                    if target_label and target_label != 'main':
                        confirmation_text = f"✅ **Bot updated to {target_label}!** Back online in `{duration:.2f}s`"
                    else:
                        confirmation_text = f"✅ **Bot updated successfully!** Back online in `{duration:.2f}s`"
                else:
                    confirmation_text = f"🚀 Back online! Boot time: `{duration:.2f}s`"

                status_msg_id = data.get('status_message_id')
                if status_msg_id:
                    try:
                        status_msg = await channel.fetch_message(status_msg_id)
                        await status_msg.edit(content=confirmation_text)
                    except Exception:
                        await channel.send(confirmation_text, reference=message)
                else:
                    await channel.send(confirmation_text, reference=message)
            except Exception as e:
                log.error(f"Failed to react to restart message: {e}")


    async def on_ready(self) -> None:
        log.info(f"Logged in as {self.user} (ID: {self.user.id})")
        for guild in self.guilds:
            if guild.id not in self.settings_cache:
                log.info(f"Initializing default settings for guild: {guild.name} ({guild.id})")
                await self.db_manager.initialize_default_guild_settings(guild.id)
                self.settings_cache[guild.id] = DefaultSettings.get_defaults_dict()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info(f"Joined new guild: {guild.name} ({guild.id})")
        await self.db_manager.initialize_default_guild_settings(guild.id)
        self.settings_cache[guild.id] = DefaultSettings.get_defaults_dict()
        await self.send_guild_welcome(guild)

    async def send_guild_welcome(self, guild: discord.Guild) -> None:
        """Sends the Discord Components V2 welcome message to the guild upon joining."""
        try:
            target_channel = None
            if guild.system_channel and guild.system_channel.permissions_for(guild.me).send_messages:
                target_channel = guild.system_channel
            else:
                for channel in guild.text_channels:
                    perms = channel.permissions_for(guild.me)
                    if perms.send_messages and perms.view_channel:
                        target_channel = channel
                        break

            from cogs.utils.cards import build_guild_welcome_card
            view = build_guild_welcome_card(self)

            if target_channel:
                await target_channel.send(view=view)
            elif guild.owner:
                await guild.owner.send(view=view)
        except Exception as e:
            log.error(f"Failed to send welcome message to guild {guild.id}: {e}")


    async def close(self) -> None:
        if self.db:
            await self.db.close()
        await super().close()

    async def start(self) -> None:
        token = os.getenv("DISCORD_TOKEN")
        if not token:
            log.error("DISCORD_TOKEN not found in environment variables.")
            return
        await super().start(token, reconnect=True)
        

async def main():
    
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.INFO)

    handler = logging.handlers.RotatingFileHandler(
        filename="discord.log",
        encoding="utf-8",
        maxBytes=32 * 1024 * 1024, 
        backupCount=5,  
    )

    dt_fmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(
        "[{asctime}] [{levelname:<8}] {name}: {message}", dt_fmt, style="{"
    )
    handler.setFormatter(formatter)
    # logger.addHandler(handler)

    discord.utils.setup_logging(handler=handler, formatter=formatter, root=True)

    # Separate AI chatbot related logs into ai.log
    ai_logger = logging.getLogger("cogs.ai")
    ai_logger.setLevel(logging.INFO)
    ai_logger.propagate = False
    ai_handler = logging.handlers.RotatingFileHandler(
        filename="ai.log",
        encoding="utf-8",
        maxBytes=32 * 1024 * 1024,
        backupCount=5,
    )
    ai_handler.setFormatter(formatter)
    ai_logger.addHandler(ai_handler)


    async with ClientSession() as client:
        # starting the bot

        # intents
        intents = discord.Intents.default()
        intents.message_content = True
        exts = ["cogs.games", "cogs.dev", "cogs.fun", "cogs.ai", "cogs.settings", "cogs.logs", "cogs.tools", "cogs.issues", "cogs.errors", "cogs.analytics", "cogs.billing", "cogs.help"]

        async with Spl1ceAI(
            # db_pool=pool,
            web_client=client,
            initial_extensions=exts,
            intents=intents,
            testing_guild_id=TEST_GUILD_ID,
        ) as bot:
            await bot.start()


if __name__ == "__main__":
    asyncio.run(main())
