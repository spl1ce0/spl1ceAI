import discord
from cogs.utils.constants import Emojis, DefaultSettings
from discord import ui
from discord.ext import commands
import logging
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)


# =========================================================================
# --- MODALS ---
# =========================================================================

class PrefixModal(ui.Modal, title="Change Prefix"):
    prefix_input = ui.TextInput(
        label="Command Prefix",
        placeholder="e.g. !, ?, =",
        default="=",
        max_length=10,
        required=True
    )

    def __init__(self, prefix, guild_id, parent_view):
        super().__init__()
        self.prefix_input.default = prefix
        self.guild_id = guild_id
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        new_prefix = self.prefix_input.value
        old_prefix = self.parent_view.bot.settings_cache.get(self.guild_id, {}).get("prefix", DefaultSettings.PREFIX)

        await self.parent_view.bot.db_manager.update_guild_setting(self.guild_id, "prefix", new_prefix)
        await self.parent_view.bot.db_manager.log_settings_change(self.guild_id, interaction.user.id, "prefix", str(old_prefix), str(new_prefix))

        self.parent_view.bot.settings_cache.setdefault(self.guild_id, {})["prefix"] = new_prefix
        self.parent_view.guild_settings["prefix"] = new_prefix

        self.parent_view.render_general()
        await interaction.response.edit_message(view=self.parent_view)


class CustomPromptModal(ui.Modal, title="System instructions"):
    prompt_input = ui.TextInput(
        label="System instructions",
        placeholder="Enter custom system instructions for this server...",
        style=discord.TextStyle.paragraph,
        max_length=2000,
        required=False
    )

    def __init__(self, current_prompt, guild_id, parent_view):
        super().__init__()
        if current_prompt:
            self.prompt_input.default = current_prompt
        self.guild_id = guild_id
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        new_prompt = self.prompt_input.value.strip() if self.prompt_input.value else None
        guild_settings = self.parent_view.bot.settings_cache.get(self.guild_id, {})
        is_paid_or_byok = bool(
            guild_settings.get("is_premium") or 
            any(guild_settings.get(k) for k in ["byok_gemini_key", "byok_xai_key", "byok_openai_key", "byok_anthropic_key", "byok_deepseek_key", "byok_glm_key"])
        )
        if new_prompt and not is_paid_or_byok:
            await interaction.response.send_message(
                "Custom system instructions require Premium (2.99€/mo) or BYOK mode.",
                ephemeral=True
            )
            return

        old_prompt = guild_settings.get("custom_prompt")
        await self.parent_view.bot.db_manager.update_guild_setting(self.guild_id, "custom_prompt", new_prompt)
        await self.parent_view.bot.db_manager.log_settings_change(self.guild_id, interaction.user.id, "custom_prompt", str(old_prompt), str(new_prompt))

        self.parent_view.bot.settings_cache.setdefault(self.guild_id, {})["custom_prompt"] = new_prompt
        self.parent_view.guild_settings["custom_prompt"] = new_prompt

        self.parent_view.render_prompt_settings()
        await interaction.response.edit_message(view=self.parent_view)


class BYOKModal(ui.Modal, title="Link Custom API Keys"):
    gemini_key = ui.TextInput(
        label="Google Gemini Key",
        placeholder="Google AI Studio key (or leave blank)",
        required=False,
        max_length=200
    )
    xai_key = ui.TextInput(
        label="xAI Grok Key",
        placeholder="xAI API key (or leave blank)",
        required=False,
        max_length=200
    )
    openai_key = ui.TextInput(
        label="OpenAI Key",
        placeholder="OpenAI API key (or leave blank)",
        required=False,
        max_length=200
    )
    anthropic_key = ui.TextInput(
        label="Anthropic Claude Key",
        placeholder="Anthropic API key (or leave blank)",
        required=False,
        max_length=200
    )
    deepseek_key = ui.TextInput(
        label="DeepSeek Key",
        placeholder="DeepSeek API key (or leave blank)",
        required=False,
        max_length=200
    )

    def __init__(self, guild_settings: dict, guild_id: int, parent_view):
        super().__init__()
        self.guild_id = guild_id
        self.parent_view = parent_view
        if guild_settings.get("byok_gemini_key"):
            self.gemini_key.default = guild_settings["byok_gemini_key"]
        if guild_settings.get("byok_xai_key"):
            self.xai_key.default = guild_settings["byok_xai_key"]
        if guild_settings.get("byok_openai_key"):
            self.openai_key.default = guild_settings["byok_openai_key"]
        if guild_settings.get("byok_anthropic_key"):
            self.anthropic_key.default = guild_settings["byok_anthropic_key"]
        if guild_settings.get("byok_deepseek_key"):
            self.deepseek_key.default = guild_settings["byok_deepseek_key"]

    async def on_submit(self, interaction: discord.Interaction):
        g_key = self.gemini_key.value.strip() if self.gemini_key.value else None
        x_key = self.xai_key.value.strip() if self.xai_key.value else None
        o_key = self.openai_key.value.strip() if self.openai_key.value else None
        a_key = self.anthropic_key.value.strip() if self.anthropic_key.value else None
        d_key = self.deepseek_key.value.strip() if self.deepseek_key.value else None

        key_updates = [
            ("byok_gemini_key", g_key),
            ("byok_xai_key", x_key),
            ("byok_openai_key", o_key),
            ("byok_anthropic_key", a_key),
            ("byok_deepseek_key", d_key)
        ]

        for col, val in key_updates:
            old_val = self.parent_view.guild_settings.get(col)
            await self.parent_view.bot.db_manager.update_guild_setting(self.guild_id, col, val)
            await self.parent_view.bot.db_manager.log_settings_change(self.guild_id, interaction.user.id, col, str(old_val), str(val))
            self.parent_view.bot.settings_cache.setdefault(self.guild_id, {})[col] = val
            self.parent_view.guild_settings[col] = val
        if hasattr(self.parent_view, "render_plan") and getattr(self.parent_view, "plan_page_idx", None) is not None and getattr(self.parent_view, "plan_page_idx", None) == 2:
            await self.parent_view.render_plan(interaction, page_idx=2)
        elif hasattr(self.parent_view, "render_byok_settings"):
            self.parent_view.render_byok_settings()
            await interaction.response.edit_message(view=self.parent_view)
        elif hasattr(self.parent_view, "render_ai"):
            self.parent_view.render_ai()
            await interaction.response.edit_message(view=self.parent_view)
        elif hasattr(self.parent_view, "switch_page"):
            self.parent_view.switch_page(2)
            await interaction.response.edit_message(view=self.parent_view)
        else:
            await interaction.response.defer()


# =========================================================================
# --- CHANNEL SELECTS ---
# =========================================================================

class CBCSelect(ui.Select):
    PAGE_SIZE = 21

    def __init__(
        self,
        guild: discord.Guild,
        bot,
        slot_index: int = 0,
        selected_id: Optional[int] = None,
        excluded_ids: Optional[Set[int]] = None,
        page: int = 0,
    ):
        self.guild = guild
        self.bot = bot
        self.slot_index = slot_index
        self.selected_id = selected_id
        excluded = set(excluded_ids or ())

        text_channels = [
            ch for ch in guild.channels
            if isinstance(ch, discord.TextChannel) and (ch.id == selected_id or ch.id not in excluded)
        ]
        total_channels = len(text_channels)
        max_page = max(0, (total_channels - 1) // self.PAGE_SIZE) if total_channels else 0
        self.page = max(0, min(page, max_page))
        start_idx = self.page * self.PAGE_SIZE
        end_idx = start_idx + self.PAGE_SIZE
        page_channels = text_channels[start_idx:end_idx]

        selected_ch = guild.get_channel(selected_id) if selected_id else None
        if selected_ch:
            placeholder = f"#{selected_ch.name}"[:100]
        elif selected_id:
            placeholder = f"#deleted-channel ({selected_id})"[:100]
        else:
            placeholder = "Select ChatBot channel..."

        total_pages = ((total_channels - 1) // self.PAGE_SIZE) + 1 if total_channels else 1
        options = []
        if self.page > 0:
            options.append(discord.SelectOption(
                label=f"< Previous ({self.page}/{total_pages})",
                value="action_prev_page",
                description="View previous page"
            ))

        has_selected_on_page = any(ch.id == selected_id for ch in page_channels)
        if selected_ch and not has_selected_on_page:
            cat_name = selected_ch.category.name[:90] if selected_ch.category else "No Category"
            options.append(discord.SelectOption(
                label=f"#{selected_ch.name}"[:100],
                value=str(selected_ch.id),
                default=True,
                description=f"Current • {cat_name}"[:100]
            ))

        for ch in page_channels:
            is_default = (ch.id == selected_id)
            category_name = ch.category.name[:100] if ch.category else "No Category"
            options.append(discord.SelectOption(
                label=f"#{ch.name}"[:100],
                value=str(ch.id),
                default=is_default,
                description=category_name
            ))

        if end_idx < total_channels:
            options.append(discord.SelectOption(
                label=f"Next > ({self.page + 2}/{total_pages})",
                value="action_next_page",
                description="View next page"
            ))

        if not options:
            options.append(discord.SelectOption(label="No text channels available", value="none"))

        super().__init__(
            placeholder=placeholder,
            options=options,
            custom_id=f"cbc_select_{slot_index}",
        )

    async def callback(self, interaction: discord.Interaction):
        selected_val = self.values[0]

        if selected_val == "action_prev_page":
            self.view.cbc_pages[self.slot_index] = max(0, self.page - 1)
            self.view.render_cbc_settings()
            await interaction.response.edit_message(view=self.view)
            return
        elif selected_val == "action_next_page":
            self.view.cbc_pages[self.slot_index] = self.page + 1
            self.view.render_cbc_settings()
            await interaction.response.edit_message(view=self.view)
            return

        if selected_val == "none":
            await interaction.response.defer()
            return

        await self.view.update_cbc_slot(interaction, self.slot_index, int(selected_val), page=self.page)


class CBCRemoveSelect(ui.Select):
    """Select menu shown when removing one of multiple configured chatbot channels."""

    def __init__(self, guild: discord.Guild, slots: List[Optional[int]]):
        self.guild = guild
        options = []
        for idx, ch_id in enumerate(slots[:25]):
            if ch_id is None:
                label = f"Slot #{idx + 1} (Unselected)"
                desc = "Remove this empty channel slot"
            else:
                ch = guild.get_channel(ch_id)
                if ch:
                    label = f"#{ch.name}"[:100]
                    cat = ch.category.name[:90] if getattr(ch, "category", None) else "No Category"
                    desc = f"Slot #{idx + 1} • {cat}"[:100]
                else:
                    label = f"Deleted Channel ({ch_id})"[:100]
                    desc = f"Slot #{idx + 1} • Channel no longer exists"
            options.append(discord.SelectOption(label=label, value=str(idx), description=desc))

        if not options:
            options.append(discord.SelectOption(label="No channels to remove", value="none"))

        super().__init__(
            placeholder="Select a channel to remove...",
            options=options,
            custom_id="cbc_remove_select",
        )

    async def callback(self, interaction: discord.Interaction):
        selected_val = self.values[0]
        if selected_val == "none":
            await interaction.response.defer()
            return
        await self.view.remove_cbc_slot(interaction, int(selected_val))


class LogChannelSelect(ui.Select):
    PAGE_SIZE = 21

    def __init__(self, guild: discord.Guild, bot, selected_id=None, page: int = 0):
        self.guild = guild
        self.bot = bot
        self.selected_id = selected_id
        self.page = page

        text_channels = [ch for ch in guild.channels if isinstance(ch, discord.TextChannel)]
        total_channels = len(text_channels)
        start_idx = page * self.PAGE_SIZE
        end_idx = start_idx + self.PAGE_SIZE
        page_channels = text_channels[start_idx:end_idx]

        selected_ch = guild.get_channel(selected_id) if selected_id else None
        placeholder = f"#{selected_ch.name}"[:100] if selected_ch else "Select Chat Logs channel..."

        options = []
        if page > 0:
            options.append(discord.SelectOption(
                label=f"< Previous ({page}/{((total_channels-1)//self.PAGE_SIZE)+1})",
                value="action_prev_page",
                description="View previous page"
            ))

        has_selected_on_page = any(ch.id == selected_id for ch in page_channels)
        if selected_ch and not has_selected_on_page:
            cat_name = selected_ch.category.name[:90] if selected_ch.category else "No Category"
            options.append(discord.SelectOption(
                label=f"#{selected_ch.name}"[:100],
                value=str(selected_ch.id),
                default=True,
                description=f"Current • {cat_name}"[:100]
            ))

        for ch in page_channels:
            is_default = (ch.id == selected_id)
            category_name = ch.category.name[:100] if ch.category else "No Category"
            options.append(discord.SelectOption(
                label=f"#{ch.name}"[:100],
                value=str(ch.id),
                default=is_default,
                description=category_name
            ))

        if end_idx < total_channels:
            options.append(discord.SelectOption(
                label=f"Next > ({page+2}/{((total_channels-1)//self.PAGE_SIZE)+1})",
                value="action_next_page",
                description="View next page"
            ))

        if not options:
            options.append(discord.SelectOption(label="No text channels available", value="none"))

        super().__init__(placeholder=placeholder, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        selected_val = self.values[0]

        if selected_val == "action_prev_page":
            self.view.render_logs(log_page=self.page - 1)
            await interaction.response.edit_message(view=self.view)
            return
        elif selected_val == "action_next_page":
            self.view.render_logs(log_page=self.page + 1)
            await interaction.response.edit_message(view=self.view)
            return

        if selected_val == "none":
            await interaction.response.defer()
            return

        new_log = int(selected_val)
        old_log = self.view.guild_settings.get("log_channel")

        await self.bot.db_manager.update_guild_setting(self.guild.id, "log_channel", new_log)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "log_channel", str(old_log), str(new_log))

        self.bot.settings_cache.setdefault(self.guild.id, {})["log_channel"] = new_log
        self.view.guild_settings["log_channel"] = new_log

        self.view.render_logs(log_page=self.page)
        await interaction.response.edit_message(view=self.view)


# =========================================================================
# --- CATEGORY CONTAINERS ---
# =========================================================================

class GeneralSettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _make_container(self):
        titleDisplay = ui.TextDisplay("## Server Settings")
        self.add_item(titleDisplay)
        self.add_item(self.parent_view.create_nav_row("general"))
        self.add_item(ui.Separator())

        prefix = self.guild_settings.get("prefix", "!")
        prefix_display = ui.TextDisplay(
            f"**Command Prefix:** `{prefix}`\n"
            f"-# Prefix used to trigger bot commands."
        )
        prefix_btn = ui.Button(emoji=Emojis.EDIT, style=discord.ButtonStyle.gray)
        prefix_btn.callback = self.prefix_change
        self.add_item(ui.Section(prefix_display, accessory=prefix_btn))

    async def prefix_change(self, interaction: discord.Interaction):
        prefix = self.guild_settings.get("prefix", "!")
        await interaction.response.send_modal(PrefixModal(prefix, self.guild.id, self.parent_view))


def get_model_emoji(model_id: str) -> str:
    """Helper to return provider emoji for a given model ID."""
    m = (model_id or "").lower()
    if "gemini" in m or "google" in m:
        return Emojis.GEMINI
    elif "gpt" in m or "openai" in m or "chatgpt" in m:
        return Emojis.CHATGPT
    elif "claude" in m or "anthropic" in m:
        return Emojis.CLAUDE
    elif "grok" in m or "xai" in m:
        return Emojis.GROK
    elif "deepseek" in m:
        return Emojis.DEEPSEEK
    elif "glm" in m or "zhipu" in m:
        return "🇨🇳"
    return "🤖"


class AISettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _make_container(self):
        titleDisplay = ui.TextDisplay("## Server Settings")
        self.add_item(titleDisplay)
        self.add_item(self.parent_view.create_nav_row("ai"))
        self.add_item(ui.Separator())

        # 1. ChatBot Channels (Submenu)
        cbc_enabled = DefaultSettings.is_chatbot_enabled(self.guild_settings)
        saved_channels = DefaultSettings.get_configured_chatbot_channels(self.guild_settings)
        max_channels = DefaultSettings.get_max_chatbot_channels(self.guild_settings)
        if not cbc_enabled:
            cbc_summary = "Disabled • Configure channels where the AI responds to mentions & replies."
        elif not saved_channels:
            cbc_summary = f"Enabled • No channels added yet (0/{max_channels})."
        else:
            cbc_summary = f"Enabled • {len(saved_channels)}/{max_channels} channel(s) configured."

        cbc_display = ui.TextDisplay(
            f"**Chat Bot Channels**\n"
            f"-# {cbc_summary}"
        )
        cbc_button = ui.Button(emoji=Emojis.ARROW, style=discord.ButtonStyle.gray)
        cbc_button.callback = self.cbc_submenu_open
        self.add_item(ui.Section(cbc_display, accessory=cbc_button))
        self.add_item(ui.Separator())

        # 2. System instructions
        prompt_display = ui.TextDisplay(
            f"**System instructions**\n"
            f"-# Set custom system instructions or guidelines for the AI."
        )
        prompt_button = ui.Button(emoji=Emojis.ARROW, style=discord.ButtonStyle.gray)
        prompt_button.callback = self.prompt_submenu_open
        self.add_item(ui.Section(prompt_display, accessory=prompt_button))
        self.add_item(ui.Separator())

        # 3. Bring Your Own Key (BYOK) Submenu
        byok_display = ui.TextDisplay(
            f"**Bring Your Own Key (BYOK)**\n"
            f"-# Use your own API keys for unmetered AI usage and custom models."
        )
        byok_button = ui.Button(emoji=Emojis.ARROW, style=discord.ButtonStyle.gray)
        byok_button.callback = self.byok_submenu_open
        self.add_item(ui.Section(byok_display, accessory=byok_button))
        self.add_item(ui.Separator())

        # 4. AI Response Footer (Submenu)
        footer_display = ui.TextDisplay(
            f"**AI Reply Footer**\n"
            f"-# Customize the metadata displayed in AI response footers."
        )
        footer_button = ui.Button(emoji=Emojis.ARROW, style=discord.ButtonStyle.gray)
        footer_button.callback = self.footer_submenu_open
        self.add_item(ui.Section(footer_display, accessory=footer_button))
        self.add_item(ui.Separator())

        # 5. Reply Ping
        reply_ping = self.guild_settings.get("reply_ping", 1)
        ping_state = "on" if reply_ping == 1 else "off"
        ping_display = ui.TextDisplay(
            f"**Reply Ping**\n"
            f"-# Mentions the user when replying."
        )
        ping_button = ui.Button(emoji=Emojis.ON if ping_state == "on" else Emojis.OFF, style=discord.ButtonStyle.gray)
        ping_button.callback = self.reply_ping_toggle
        self.add_item(ui.Section(ping_display, accessory=ping_button))

    async def cbc_submenu_open(self, interaction: discord.Interaction):
        self.parent_view.render_cbc_settings(reset_slots=True)
        await interaction.response.edit_message(view=self.parent_view)

    async def prompt_submenu_open(self, interaction: discord.Interaction):
        self.parent_view.render_prompt_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def custom_prompt_configure(self, interaction: discord.Interaction):
        self.parent_view.render_prompt_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def byok_submenu_open(self, interaction: discord.Interaction):
        self.parent_view.render_byok_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def footer_submenu_open(self, interaction: discord.Interaction):
        self.parent_view.render_footer_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def reply_ping_toggle(self, interaction: discord.Interaction):
        current_ping = self.guild_settings.get("reply_ping", 1)
        new_ping = 0 if current_ping == 1 else 1

        await self.bot.db_manager.update_guild_setting(self.guild.id, "reply_ping", new_ping)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "reply_ping", str(current_ping), str(new_ping))

        self.bot.settings_cache.setdefault(self.guild.id, {})["reply_ping"] = new_ping
        self.guild_settings["reply_ping"] = new_ping

        self.parent_view.render_ai()
        await interaction.response.edit_message(view=self.parent_view)


class ChatbotChannelsContainer(ui.Container):
    """Subpage for toggling and managing multiple AI chatbot channels."""

    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _compute_initial_page(self, selected_id: Optional[int], excluded_ids: Set[int]) -> int:
        if not selected_id:
            return 0
        text_channels = [
            ch for ch in self.guild.channels
            if isinstance(ch, discord.TextChannel) and (ch.id == selected_id or ch.id not in excluded_ids)
        ]
        for idx, ch in enumerate(text_channels):
            if ch.id == selected_id:
                return idx // CBCSelect.PAGE_SIZE
        return 0

    def _make_container(self):
        # 1. Header with < Back button
        back_btn = ui.Button(label="< Back", style=discord.ButtonStyle.gray)
        back_btn.callback = self._on_back
        header_section = ui.Section(
            ui.TextDisplay("## Chat Bot Channels\n-# Choose which channels the AI responds to mentions and replies in."),
            accessory=back_btn
        )
        self.add_item(header_section)
        self.add_item(ui.Separator())

        # 2. Master Enable/Disable Toggle
        cbc_enabled = DefaultSettings.is_chatbot_enabled(self.guild_settings)
        saved_channels = DefaultSettings.get_configured_chatbot_channels(self.guild_settings)
        max_channels = DefaultSettings.get_max_chatbot_channels(self.guild_settings)

        toggle_desc = "Enable or disable the AI chatbot across all configured channels."
        if not cbc_enabled and saved_channels:
            toggle_desc += f" ({len(saved_channels)} saved channel(s) paused.)"

        toggle_display = ui.TextDisplay(
            f"**Chat Bot Channels**\n"
            f"-# {toggle_desc}"
        )
        toggle_btn = ui.Button(emoji=Emojis.ON if cbc_enabled else Emojis.OFF, style=discord.ButtonStyle.gray)
        toggle_btn.callback = self._on_toggle
        self.add_item(ui.Section(toggle_display, accessory=toggle_btn))

        if not cbc_enabled:
            return

        self.add_item(ui.Separator())

        slots = list(self.parent_view.cbc_slots or [])
        text_channels = [ch for ch in self.guild.channels if isinstance(ch, discord.TextChannel)]

        # 3. Channels count & plan status note
        status_lines = [f"**Channels ({len(saved_channels)}/{max_channels})**"]
        if len(saved_channels) > max_channels:
            status_lines.append(
                f"-# Plan limit exceeded — only the first {max_channels} channel(s) are active."
            )
        elif not slots:
            status_lines.append("-# Click **Add Channel** to select your first chatbot channel.")
        elif len(slots) >= max_channels and max_channels < DefaultSettings.PREMIUM_MAX_CHATBOT_CHANNELS:
            status_lines.append(
                f"-# Channel limit reached ({max_channels}/{max_channels}). "
                f"Upgrade to Premium for up to {DefaultSettings.PREMIUM_MAX_CHATBOT_CHANNELS} channels."
            )
        self.add_item(ui.TextDisplay("\n".join(status_lines)))

        # 4. Select menu per channel slot (none shown when first enabled)
        for idx, ch_id in enumerate(slots[:DefaultSettings.PREMIUM_MAX_CHATBOT_CHANNELS]):
            other_selected = {cid for j, cid in enumerate(slots) if j != idx and cid is not None}
            if idx not in self.parent_view.cbc_pages:
                self.parent_view.cbc_pages[idx] = self._compute_initial_page(ch_id, other_selected)
            page = self.parent_view.cbc_pages[idx]
            cbc_select = CBCSelect(
                guild=self.guild,
                bot=self.bot,
                slot_index=idx,
                selected_id=ch_id,
                excluded_ids=other_selected,
                page=page,
            )
            self.add_item(ui.ActionRow(cbc_select))

        # 5. Remove picker or Add/Remove buttons
        if self.parent_view.cbc_removing and slots:
            remove_select = CBCRemoveSelect(guild=self.guild, slots=slots)
            self.add_item(ui.ActionRow(remove_select))

            cancel_btn = ui.Button(label="Cancel", style=discord.ButtonStyle.gray)
            cancel_btn.callback = self._on_cancel_remove
            self.add_item(ui.ActionRow(cancel_btn))
            return

        controls_row = ui.ActionRow()
        can_add = (len(slots) < max_channels) and (len(slots) < len(text_channels))
        add_btn = ui.Button(
            label="Add Channel",
            emoji="➕",
            style=discord.ButtonStyle.green,
            disabled=not can_add,
        )
        add_btn.callback = self._on_add_channel
        controls_row.add_item(add_btn)

        if slots:
            remove_btn = ui.Button(
                label="Remove Channel",
                emoji="➖",
                style=discord.ButtonStyle.red,
            )
            remove_btn.callback = self._on_remove_channel
            controls_row.add_item(remove_btn)

        self.add_item(controls_row)

    async def _on_back(self, interaction: discord.Interaction):
        self.parent_view.render_ai()
        await interaction.response.edit_message(view=self.parent_view)

    async def _on_toggle(self, interaction: discord.Interaction):
        await self.parent_view.toggle_cbc(interaction)

    async def _on_add_channel(self, interaction: discord.Interaction):
        await self.parent_view.add_cbc_slot(interaction)

    async def _on_remove_channel(self, interaction: discord.Interaction):
        await self.parent_view.begin_or_execute_cbc_remove(interaction)

    async def _on_cancel_remove(self, interaction: discord.Interaction):
        self.parent_view.cbc_removing = False
        self.parent_view.render_cbc_settings()
        await interaction.response.edit_message(view=self.parent_view)


class SystemInstructionsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _make_container(self):
        # 1. Header with < Back button
        back_btn = ui.Button(label="< Back", style=discord.ButtonStyle.gray)
        back_btn.callback = self._on_back
        header_section = ui.Section(
            ui.TextDisplay("## System Instructions\n-# Set custom system instructions or guidelines for the AI."),
            accessory=back_btn
        )
        self.add_item(header_section)
        self.add_item(ui.Separator())

        # Section 1: Showcase of current system instructions
        current_prompt = self.guild_settings.get("custom_prompt")
        if current_prompt and current_prompt.strip():
            preview = current_prompt.strip()
            if len(preview) > 1500:
                preview = preview[:1500] + "..."
            showcase_text = (
                f"**Current instructions**\n"
                f"```{preview}```"
            )
        else:
            showcase_text = (
                f"**Current instructions**\n"
                f"-# *No custom instructions set (using default spl1ceAI persona).*"
            )

        self.add_item(ui.TextDisplay(showcase_text))
        self.add_item(ui.Separator())

        # Section 2: Edit button section
        edit_display = ui.TextDisplay(
            f"**Change instructions**\n"
            f"-# Customize the AI's tone, guidelines and behaviour."
        )
        edit_button = ui.Button(emoji=Emojis.EDIT, style=discord.ButtonStyle.gray)
        edit_button.callback = self._on_edit
        self.add_item(ui.Section(edit_display, accessory=edit_button))

    async def _on_back(self, interaction: discord.Interaction):
        self.parent_view.render_ai()
        await interaction.response.edit_message(view=self.parent_view)

    async def _on_edit(self, interaction: discord.Interaction):
        current_prompt = self.guild_settings.get("custom_prompt")
        await interaction.response.send_modal(CustomPromptModal(current_prompt, self.guild.id, self.parent_view))


class LogsSettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view, log_page: Optional[int] = None):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view

        log_channel = self.guild_settings.get("log_channel")
        if log_page is None:
            if log_channel:
                text_channels = [ch for ch in guild.channels if isinstance(ch, discord.TextChannel)]
                try:
                    idx = next(i for i, ch in enumerate(text_channels) if ch.id == log_channel)
                    log_page = idx // LogChannelSelect.PAGE_SIZE
                except StopIteration:
                    log_page = 0
            else:
                log_page = 0

        self.log_page = log_page
        self._make_container()

    def _make_container(self):
        titleDisplay = ui.TextDisplay("## Server Settings")
        self.add_item(titleDisplay)
        self.add_item(self.parent_view.create_nav_row("logs"))
        self.add_item(ui.Separator())

        log_channel = self.guild_settings.get("log_channel")
        log_state = "off" if log_channel is None else "on"

        log_display = ui.TextDisplay(
            f"**Chat Logs Channel**\n"
            f"-# Channel where message edits and deletions are logged."
        )
        log_button = ui.Button(emoji=Emojis.ON if log_state == "on" else Emojis.OFF, style=discord.ButtonStyle.gray)
        log_button.callback = self.log_toggle
        self.add_item(ui.Section(log_display, accessory=log_button))

        if log_channel is not None:
            log_select = LogChannelSelect(guild=self.guild, bot=self.bot, selected_id=log_channel, page=self.log_page)
            select_row = ui.ActionRow()
            select_row.add_item(log_select)
            self.add_item(select_row)

    async def log_toggle(self, interaction: discord.Interaction):
        current_log = self.guild_settings.get("log_channel")
        if current_log is None:
            default = next((ch.id for ch in self.guild.text_channels if ch.permissions_for(self.guild.me).send_messages), None)
            if not default:
                default = next((ch.id for ch in self.guild.channels if isinstance(ch, discord.TextChannel)), None)
            new_log = default
        else:
            new_log = None

        await self.bot.db_manager.update_guild_setting(self.guild.id, "log_channel", new_log)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "log_channel", str(current_log), str(new_log))

        self.bot.settings_cache.setdefault(self.guild.id, {})["log_channel"] = new_log
        self.guild_settings["log_channel"] = new_log
        self.parent_view.guild_settings["log_channel"] = new_log

        self.parent_view.render_logs(log_page=None)
        await interaction.response.edit_message(view=self.parent_view)


class FooterSettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _make_container(self):
        # 1. Header with < Back button
        back_btn = ui.Button(label="< Back", style=discord.ButtonStyle.gray)
        back_btn.callback = self._on_back
        header_section = ui.Section(
            ui.TextDisplay("## AI Reply Footer\n-# Customize the elements displayed on AI replies."),
            accessory=back_btn
        )
        self.add_item(header_section)
        self.add_item(ui.Separator())

        # 1. Model Provider Icon
        icon_on = self.guild_settings.get("footer_show_icon", DefaultSettings.FOOTER_SHOW_ICON) == 1
        icon_disp = ui.TextDisplay(
            f"**Model Provider Icon**\n"
            f"-# Shows the AI provider logo emoji (e.g. {Emojis.GEMINI}, {Emojis.GROK})."
        )
        icon_btn = ui.Button(emoji=Emojis.ON if icon_on else Emojis.OFF, style=discord.ButtonStyle.gray)
        icon_btn.callback = self._toggle_icon
        self.add_item(ui.Section(icon_disp, accessory=icon_btn))
        self.add_item(ui.Separator())

        # 2. Model Name
        name_on = self.guild_settings.get("footer_show_name", DefaultSettings.FOOTER_SHOW_NAME) == 1
        name_disp = ui.TextDisplay(
            f"**Model Name**\n"
            f"-# Shows the clean model name (e.g. Gemini 3.8 Flash)."
        )
        name_btn = ui.Button(emoji=Emojis.ON if name_on else Emojis.OFF, style=discord.ButtonStyle.gray)
        name_btn.callback = self._toggle_name
        self.add_item(ui.Section(name_disp, accessory=name_btn))
        self.add_item(ui.Separator())

        # 3. Tokens Used
        tokens_on = self.guild_settings.get("footer_show_tokens", DefaultSettings.FOOTER_SHOW_TOKENS) == 1
        tokens_disp = ui.TextDisplay(
            f"**Tokens Consumed**\n"
            f"-# Displays total input + output tokens for the response."
        )
        tokens_btn = ui.Button(emoji=Emojis.ON if tokens_on else Emojis.OFF, style=discord.ButtonStyle.gray)
        tokens_btn.callback = self._toggle_tokens
        self.add_item(ui.Section(tokens_disp, accessory=tokens_btn))
        self.add_item(ui.Separator())

        # 4. Latency Time
        latency_on = self.guild_settings.get("footer_show_latency", DefaultSettings.FOOTER_SHOW_LATENCY) == 1
        latency_disp = ui.TextDisplay(
            f"**Response Latency**\n"
            f"-# Displays AI execution duration in milliseconds or seconds."
        )
        latency_btn = ui.Button(emoji=Emojis.ON if latency_on else Emojis.OFF, style=discord.ButtonStyle.gray)
        latency_btn.callback = self._toggle_latency
        self.add_item(ui.Section(latency_disp, accessory=latency_btn))
        self.add_item(ui.Separator())

        # Live Simulated Preview
        parts = []
        if icon_on and name_on:
            parts.append(f"{Emojis.GEMINI} Gemini 3.8 Flash")
        elif icon_on:
            parts.append(f"{Emojis.GEMINI}")
        elif name_on:
            parts.append("Gemini 3.8 Flash")

        if tokens_on:
            parts.append("345 tokens")
        if latency_on:
            parts.append("1.2s")

        preview_footer = f"-# {' • '.join(parts)}" if parts else "-# *(Footer disabled - nothing shown)*"
        preview_text = (
            f"**Live Preview:**\n"
            f"{preview_footer}"
        )
        self.add_item(ui.TextDisplay(preview_text))

    async def _on_back(self, interaction: discord.Interaction):
        self.parent_view.render_ai()
        await interaction.response.edit_message(view=self.parent_view)

    async def _toggle_icon(self, interaction: discord.Interaction):
        curr = self.guild_settings.get("footer_show_icon", DefaultSettings.FOOTER_SHOW_ICON)
        new_val = 0 if curr == 1 else 1
        await self._save_setting(interaction, "footer_show_icon", curr, new_val)

    async def _toggle_name(self, interaction: discord.Interaction):
        curr = self.guild_settings.get("footer_show_name", DefaultSettings.FOOTER_SHOW_NAME)
        new_val = 0 if curr == 1 else 1
        await self._save_setting(interaction, "footer_show_name", curr, new_val)

    async def _toggle_tokens(self, interaction: discord.Interaction):
        curr = self.guild_settings.get("footer_show_tokens", DefaultSettings.FOOTER_SHOW_TOKENS)
        new_val = 0 if curr == 1 else 1
        await self._save_setting(interaction, "footer_show_tokens", curr, new_val)

    async def _toggle_latency(self, interaction: discord.Interaction):
        curr = self.guild_settings.get("footer_show_latency", DefaultSettings.FOOTER_SHOW_LATENCY)
        new_val = 0 if curr == 1 else 1
        await self._save_setting(interaction, "footer_show_latency", curr, new_val)

    async def _save_setting(self, interaction: discord.Interaction, key: str, old_val: int, new_val: int):
        await self.bot.db_manager.update_guild_setting(self.guild.id, key, new_val)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, key, str(old_val), str(new_val))
        self.bot.settings_cache.setdefault(self.guild.id, {})[key] = new_val
        self.guild_settings[key] = new_val
        self.parent_view.render_footer_settings()
        await interaction.response.edit_message(view=self.parent_view)


class BYOKSettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self._make_container()

    def _get_available_models(self) -> dict:
        """Returns dict of {model_id: (display_name, provider)} based strictly on configured BYOK keys."""
        allowed_providers = set()
        if self.guild_settings.get("byok_gemini_key"): allowed_providers.add("gemini")
        if self.guild_settings.get("byok_xai_key"): allowed_providers.add("grok")
        if self.guild_settings.get("byok_openai_key"): allowed_providers.add("openai")
        if self.guild_settings.get("byok_anthropic_key"): allowed_providers.add("anthropic")
        if self.guild_settings.get("byok_deepseek_key"): allowed_providers.add("deepseek")
        if self.guild_settings.get("byok_glm_key"): allowed_providers.add("glm")

        models_data = {}
        ai_cog = self.bot.get_cog("AI")
        if ai_cog and hasattr(ai_cog, "model_manager") and ai_cog.model_manager.models:
            for mid, m in ai_cog.model_manager.models.items():
                if m.provider in allowed_providers:
                    models_data[mid] = (m.display_name, m.provider)
        else:
            import json, os
            cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai", "models.json")
            if os.path.exists(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for mid, m in data.items():
                        if mid in ["default_instruction", "pipeline"]: continue
                        if m.get("provider") in allowed_providers:
                            models_data[mid] = (m.get("name", mid), m.get("provider"))

        return models_data

    def _make_container(self):
        # 1. Header with < Back button (ui.Section)
        back_btn = ui.Button(label="< Back", style=discord.ButtonStyle.gray)
        back_btn.callback = self._on_back
        header_section = ui.Section(
            ui.TextDisplay("## Bring Your Own Key (BYOK)"),
            accessory=back_btn
        )
        self.add_item(header_section)

        # Small description
        self.add_item(ui.TextDisplay("-# Link your own LLM provider keys for unmetered model usage and custom failover."))
        self.add_item(ui.Separator())

        # Section 1: Toggle section
        byok_enabled = self.guild_settings.get("byok_enabled", DefaultSettings.BYOK_ENABLED) == 1
        toggle_state = "on" if byok_enabled else "off"
        toggle_disp = ui.TextDisplay(
            "**BYOK Status**\n"
            "-# Route AI queries through your linked API keys."
        )
        toggle_btn = ui.Button(emoji=Emojis.ON if toggle_state == "on" else Emojis.OFF, style=discord.ButtonStyle.gray)
        toggle_btn.callback = self._on_toggle_byok
        self.add_item(ui.Section(toggle_disp, accessory=toggle_btn))
        self.add_item(ui.Separator())

        # Section 2: Edit keys section
        linked_keys = []
        if self.guild_settings.get("byok_gemini_key"): linked_keys.append("Gemini")
        if self.guild_settings.get("byok_xai_key"): linked_keys.append("Grok")
        if self.guild_settings.get("byok_openai_key"): linked_keys.append("OpenAI")
        if self.guild_settings.get("byok_anthropic_key"): linked_keys.append("Claude")
        if self.guild_settings.get("byok_deepseek_key"): linked_keys.append("DeepSeek")
        if self.guild_settings.get("byok_glm_key"): linked_keys.append("GLM")

        keys_summary = f"Linked: {', '.join(linked_keys)}" if linked_keys else "No API keys linked yet"
        keys_disp = ui.TextDisplay(
            f"**Provider API Keys**\n"
            f"-# {keys_summary}."
        )
        keys_btn = ui.Button(emoji=Emojis.EDIT, style=discord.ButtonStyle.gray)
        keys_btn.callback = self._on_edit_keys
        self.add_item(ui.Section(keys_disp, accessory=keys_btn))
        self.add_item(ui.Separator())

        # Section 3: Edit the 2 model fallback stack directly on page
        available_models = self._get_available_models()
        if not available_models:
            stack_disp = ui.TextDisplay(
                "**Model Fallback Stack**\n"
                "-# Link at least one provider API key above to configure fallback models."
            )
            self.add_item(stack_disp)
            return

        current_primary = self.guild_settings.get("byok_primary_model")
        current_fallback = self.guild_settings.get("byok_fallback_model")

        first_mid = list(available_models.keys())[0]
        if current_primary not in available_models:
            current_primary = first_mid
        if current_fallback not in available_models:
            current_fallback = list(available_models.keys())[1] if len(available_models) > 1 else first_mid

        stack_disp = ui.TextDisplay("**Model Fallback Stack**")
        self.add_item(stack_disp)

        primary_options = []
        for mid, (name, prov) in available_models.items():
            primary_options.append(
                discord.SelectOption(
                    label=name,
                    value=mid,
                    description=f"Provider: {prov.title()}",
                    emoji=get_model_emoji(mid),
                    default=(mid == current_primary)
                )
            )

        primary_select = discord.ui.Select(
            placeholder="Select Primary Model (Tier 1)...",
            options=primary_options[:25],
            custom_id="byok_primary_select"
        )
        primary_select.callback = self._on_select_primary
        self.add_item(ui.ActionRow(primary_select))

        self.add_item(ui.TextDisplay(f"{Emojis.EMPTY * 10}⭣"))

        fallback_options = []
        for mid, (name, prov) in available_models.items():
            fallback_options.append(
                discord.SelectOption(
                    label=name,
                    value=mid,
                    description=f"Provider: {prov.title()}",
                    emoji=get_model_emoji(mid),
                    default=(mid == current_fallback)
                )
            )

        fallback_select = discord.ui.Select(
            placeholder="Select Fallback Model (Tier 2)...",
            options=fallback_options[:25],
            custom_id="byok_fallback_select"
        )
        fallback_select.callback = self._on_select_fallback
        self.add_item(ui.ActionRow(fallback_select))

    async def _on_back(self, interaction: discord.Interaction):
        self.parent_view.render_ai()
        await interaction.response.edit_message(view=self.parent_view)

    async def _on_toggle_byok(self, interaction: discord.Interaction):
        curr = self.guild_settings.get("byok_enabled", DefaultSettings.BYOK_ENABLED)
        new_val = 0 if curr == 1 else 1

        await self.bot.db_manager.update_guild_setting(self.guild.id, "byok_enabled", new_val)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "byok_enabled", str(curr), str(new_val))
        self.bot.settings_cache.setdefault(self.guild.id, {})["byok_enabled"] = new_val
        self.guild_settings["byok_enabled"] = new_val

        self.parent_view.render_byok_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def _on_edit_keys(self, interaction: discord.Interaction):
        await interaction.response.send_modal(BYOKModal(self.guild_settings, self.guild.id, self.parent_view))

    async def _on_select_primary(self, interaction: discord.Interaction):
        new_val = interaction.data["values"][0]
        old_val = self.guild_settings.get("byok_primary_model")
        await self.bot.db_manager.update_guild_setting(self.guild.id, "byok_primary_model", new_val)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "byok_primary_model", str(old_val), str(new_val))
        self.bot.settings_cache.setdefault(self.guild.id, {})["byok_primary_model"] = new_val
        self.guild_settings["byok_primary_model"] = new_val

        self.parent_view.render_byok_settings()
        await interaction.response.edit_message(view=self.parent_view)

    async def _on_select_fallback(self, interaction: discord.Interaction):
        new_val = interaction.data["values"][0]
        old_val = self.guild_settings.get("byok_fallback_model")
        await self.bot.db_manager.update_guild_setting(self.guild.id, "byok_fallback_model", new_val)
        await self.bot.db_manager.log_settings_change(self.guild.id, interaction.user.id, "byok_fallback_model", str(old_val), str(new_val))
        self.bot.settings_cache.setdefault(self.guild.id, {})["byok_fallback_model"] = new_val
        self.guild_settings["byok_fallback_model"] = new_val

        self.parent_view.render_byok_settings()
        await interaction.response.edit_message(view=self.parent_view)


class PlanSettingsContainer(ui.Container):
    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, parent_view, is_premium: bool, has_byok: bool, checkout_url: Optional[str] = None, portal_url: Optional[str] = None, page_idx: int = 1):
        super().__init__()
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.parent_view = parent_view
        self.is_premium = is_premium
        self.has_byok = has_byok
        self.checkout_url = checkout_url
        self.portal_url = portal_url
        self.page_idx = max(0, min(2, page_idx))
        self._make_container()

    def _make_container(self):
        # 1. Title & Server Name + Nav Category Row
        self.add_item(ui.TextDisplay(f"## Server Settings\n-# {self.guild.name}"))
        self.add_item(self.parent_view.create_nav_row("plan"))
        self.add_item(ui.Separator())

        # Determine active status per plan
        is_free_current = (not self.is_premium and not self.has_byok)
        is_premium_current = self.is_premium
        is_byok_current = (self.has_byok and not self.is_premium)

        # 2. Page Content Rendering
        if self.page_idx == 0:
            # --- PAGE 1: FREE PLAN ---
            curr_tag = " (Current)" if is_free_current else ""
            content = (
                f"## Free Plan{curr_tag}\n"
                f"**0.00€ / month**\n\n"
                f"✅ 100k tokens/week\n"
                f"✅ Up to {DefaultSettings.FREE_MAX_CHATBOT_CHANNELS} chatbot channels\n"
                f"✅ 5–10 message context window\n"
                f"✅ 2 image gens/month\n"
                f"✅ Websearch\n"
                f"❌ Vision\n"
                f"❌ Custom system instructions"
            )
        elif self.page_idx == 1:
            # --- PAGE 2: PREMIUM PLAN ---
            curr_tag = " (Current)" if is_premium_current else ""
            content = (
                f"## Premium Plan{curr_tag}\n"
                f"**2.99€ / month**\n\n"
                f"✅ 1M tokens/week\n"
                f"✅ Up to {DefaultSettings.PREMIUM_MAX_CHATBOT_CHANNELS} chatbot channels\n"
                f"✅ 30 message context window\n"
                f"✅ 20 image gens/month\n"
                f"✅ Websearch\n"
                f"✅ Vision\n"
                f"✅ Custom system instructions"
            )
        else:
            # --- PAGE 3: BYOK ---
            curr_tag = " (Current)" if is_byok_current else ""
            content = (
                f"## Bring Your Own Key{curr_tag}\n"
                f"**0.00€ / month**\n\n"
                f"✅ ∞ tokens/week\n"
                f"✅ Up to {DefaultSettings.BYOK_MAX_CHATBOT_CHANNELS} chatbot channels\n"
                f"✅ 30 message context window\n"
                f"✅ ∞ image gens/week\n"
                f"✅ Websearch\n"
                f"✅ Vision\n"
                f"✅ Custom system instructions\n"
                f"✅ Customizable settings"
            )

        self.add_item(ui.TextDisplay(content))
        self.add_item(ui.Separator())

        # 3. Dynamic 3-Button Navigation Row: [ ◀ ] [ Action Button ] [ ▶ ]
        nav_row = ui.ActionRow()

        # Prev Button
        prev_btn = ui.Button(
            label="◀",
            style=discord.ButtonStyle.gray,
            disabled=(self.page_idx == 0)
        )
        async def _on_prev(interaction: discord.Interaction):
            await self.parent_view.switch_plan_page(interaction, self.page_idx - 1)
        prev_btn.callback = _on_prev
        nav_row.add_item(prev_btn)

        # Center Action Button
        if self.page_idx == 0:
            status_label = "Current Plan" if is_free_current else "Default Plan"
            action_btn = ui.Button(
                label=status_label,
                style=discord.ButtonStyle.gray,
                disabled=True
            )
            nav_row.add_item(action_btn)
        elif self.page_idx == 1:
            if not self.is_premium:
                final_checkout = self.checkout_url or "https://polar.sh"
                upgrade_btn = ui.Button(
                    label="👑 Upgrade",
                    url=final_checkout,
                    style=discord.ButtonStyle.link
                )
                nav_row.add_item(upgrade_btn)
            else:
                final_portal = self.portal_url or "https://polar.sh/spl1ceai/portal"
                portal_btn = ui.Button(
                    label="Manage Billing",
                    url=final_portal,
                    style=discord.ButtonStyle.link
                )
                nav_row.add_item(portal_btn)
        else:
            byok_label = "⚙️ Manage Keys" if self.has_byok else "⚙️ Setup Keys"
            byok_btn = ui.Button(
                label=byok_label,
                style=discord.ButtonStyle.gray
            )
            async def _on_byok_click(interaction: discord.Interaction):
                await interaction.response.send_modal(BYOKModal(self.guild_settings, self.guild.id, self.parent_view))
            byok_btn.callback = _on_byok_click
            nav_row.add_item(byok_btn)

        # Next Button
        next_btn = ui.Button(
            label="▶",
            style=discord.ButtonStyle.gray,
            disabled=(self.page_idx == 2)
        )
        async def _on_next(interaction: discord.Interaction):
            await self.parent_view.switch_plan_page(interaction, self.page_idx + 1)
        next_btn.callback = _on_next
        nav_row.add_item(next_btn)

        self.add_item(nav_row)


# =========================================================================
# --- MAIN VIEW ---
# =========================================================================

class SettingsView(ui.LayoutView):

    def __init__(self, guild_settings: dict, guild: discord.Guild, bot, *, timeout=None):
        super().__init__(timeout=timeout)
        self.guild_settings = guild_settings
        self.guild = guild
        self.bot = bot
        self.plan_checkout_url = None
        self.plan_portal_url = None
        self.plan_page_idx = 1
        self.cbc_slots: Optional[List[Optional[int]]] = None
        self.cbc_pages: Dict[int, int] = {}
        self.cbc_removing: bool = False
        self.render_general()

    def create_nav_row(self, active_cat: str) -> ui.ActionRow:
        row = ui.ActionRow()

        categories = [
            ("General", "general"),
            ("AI", "ai"),
            ("Chat Logs", "logs"),
            ("Server Plan", "plan"),
        ]

        for label, cat_key in categories:
            is_active = (cat_key == active_cat)
            style = discord.ButtonStyle.blurple if is_active else discord.ButtonStyle.gray
            btn = ui.Button(label=label, style=style)

            if cat_key == "general":
                btn.callback = self._on_nav_general
            elif cat_key == "ai":
                btn.callback = self._on_nav_ai
            elif cat_key == "logs":
                btn.callback = self._on_nav_logs
            elif cat_key == "plan":
                btn.callback = self._on_nav_plan

            row.add_item(btn)

        return row

    async def _on_nav_general(self, interaction: discord.Interaction):
        self.render_general()
        await interaction.response.edit_message(view=self)

    async def _on_nav_ai(self, interaction: discord.Interaction):
        self.render_ai()
        await interaction.response.edit_message(view=self)

    async def _on_nav_logs(self, interaction: discord.Interaction):
        self.render_logs()
        await interaction.response.edit_message(view=self)

    async def _on_nav_plan(self, interaction: discord.Interaction):
        await self.render_plan(interaction)

    def render_general(self):
        self.clear_items()
        container = GeneralSettingsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def render_ai(self):
        self.cbc_slots = None
        self.cbc_pages = {}
        self.cbc_removing = False
        self.clear_items()
        container = AISettingsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def render_cbc_settings(self, reset_slots: bool = False):
        if reset_slots or self.cbc_slots is None:
            self.cbc_slots = list(DefaultSettings.get_configured_chatbot_channels(self.guild_settings))
            self.cbc_pages = {}
            self.cbc_removing = False
        self.clear_items()
        container = ChatbotChannelsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def _sync_cbc_cache(self, enabled: int, channels: List[int]) -> None:
        legacy_cbc = channels[0] if (enabled and channels) else None
        cache_entry = self.bot.settings_cache.setdefault(self.guild.id, {})
        cache_entry["cbc_enabled"] = enabled
        cache_entry["cbc_channels"] = list(channels)
        cache_entry["cbc"] = legacy_cbc
        self.guild_settings["cbc_enabled"] = enabled
        self.guild_settings["cbc_channels"] = list(channels)
        self.guild_settings["cbc"] = legacy_cbc

    async def toggle_cbc(self, interaction: discord.Interaction):
        was_enabled = DefaultSettings.is_chatbot_enabled(self.guild_settings)
        new_enabled = await self.bot.db_manager.set_chatbot_enabled(self.guild.id, not was_enabled)
        saved_channels = DefaultSettings.get_configured_chatbot_channels(self.guild_settings)
        await self.bot.db_manager.log_settings_change(
            self.guild.id,
            interaction.user.id,
            "cbc_enabled",
            str(int(was_enabled)),
            str(new_enabled),
        )
        self._sync_cbc_cache(new_enabled, saved_channels)
        self.render_cbc_settings(reset_slots=True)
        await interaction.response.edit_message(view=self)

    async def add_cbc_slot(self, interaction: discord.Interaction):
        if self.cbc_slots is None:
            self.cbc_slots = list(DefaultSettings.get_configured_chatbot_channels(self.guild_settings))
        max_channels = DefaultSettings.get_max_chatbot_channels(self.guild_settings)
        text_channels = [ch for ch in self.guild.channels if isinstance(ch, discord.TextChannel)]
        if len(self.cbc_slots) >= max_channels or len(self.cbc_slots) >= len(text_channels):
            await interaction.response.defer()
            return
        self.cbc_removing = False
        self.cbc_slots.append(None)
        self.render_cbc_settings()
        await interaction.response.edit_message(view=self)

    async def update_cbc_slot(self, interaction: discord.Interaction, slot_index: int, channel_id: int, page: int = 0):
        if self.cbc_slots is None:
            self.cbc_slots = list(DefaultSettings.get_configured_chatbot_channels(self.guild_settings))
        if slot_index < 0 or slot_index >= len(self.cbc_slots):
            await interaction.response.defer()
            return

        old_channels = DefaultSettings.get_configured_chatbot_channels(self.guild_settings)
        self.cbc_slots[slot_index] = channel_id
        self.cbc_pages[slot_index] = page
        self.cbc_removing = False

        persisted_input = [cid for cid in self.cbc_slots if cid is not None]
        saved_channels = await self.bot.db_manager.set_chatbot_channels(self.guild.id, persisted_input)
        await self.bot.db_manager.log_settings_change(
            self.guild.id,
            interaction.user.id,
            "cbc_channels",
            str(old_channels),
            str(saved_channels),
        )
        enabled_int = 1 if DefaultSettings.is_chatbot_enabled(self.guild_settings) else 0
        self._sync_cbc_cache(enabled_int, saved_channels)

        # Keep any trailing unselected slots intact while deduplicating saved channels
        trailing_blanks = [None for cid in self.cbc_slots if cid is None]
        self.cbc_slots = list(saved_channels) + trailing_blanks
        self.render_cbc_settings()
        await interaction.response.edit_message(view=self)

    async def begin_or_execute_cbc_remove(self, interaction: discord.Interaction):
        if self.cbc_slots is None:
            self.cbc_slots = list(DefaultSettings.get_configured_chatbot_channels(self.guild_settings))
        if not self.cbc_slots:
            await interaction.response.defer()
            return

        # Single slot or trailing unselected slot: remove directly in one click
        if len(self.cbc_slots) == 1 or self.cbc_slots[-1] is None:
            await self.remove_cbc_slot(interaction, len(self.cbc_slots) - 1)
            return

        # Multiple configured channels: show selector so any channel can be removed
        self.cbc_removing = True
        self.render_cbc_settings()
        await interaction.response.edit_message(view=self)

    async def remove_cbc_slot(self, interaction: discord.Interaction, slot_index: int):
        if self.cbc_slots is None:
            self.cbc_slots = list(DefaultSettings.get_configured_chatbot_channels(self.guild_settings))
        if slot_index < 0 or slot_index >= len(self.cbc_slots):
            self.cbc_removing = False
            self.render_cbc_settings()
            await interaction.response.edit_message(view=self)
            return

        removed_val = self.cbc_slots.pop(slot_index)
        self.cbc_removing = False

        # Re-index pagination state after slot removal
        new_pages: Dict[int, int] = {}
        for idx, p in self.cbc_pages.items():
            if idx < slot_index:
                new_pages[idx] = p
            elif idx > slot_index:
                new_pages[idx - 1] = p
        self.cbc_pages = new_pages

        if removed_val is not None:
            old_channels = DefaultSettings.get_configured_chatbot_channels(self.guild_settings)
            persisted_input = [cid for cid in self.cbc_slots if cid is not None]
            saved_channels = await self.bot.db_manager.set_chatbot_channels(self.guild.id, persisted_input)
            await self.bot.db_manager.log_settings_change(
                self.guild.id,
                interaction.user.id,
                "cbc_channels",
                str(old_channels),
                str(saved_channels),
            )
            enabled_int = 1 if DefaultSettings.is_chatbot_enabled(self.guild_settings) else 0
            self._sync_cbc_cache(enabled_int, saved_channels)

        self.render_cbc_settings()
        await interaction.response.edit_message(view=self)

    def render_prompt_settings(self):
        self.clear_items()
        container = SystemInstructionsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def render_footer_settings(self):
        self.clear_items()
        container = FooterSettingsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def render_byok_settings(self):
        self.clear_items()
        container = BYOKSettingsContainer(self.guild_settings, self.guild, self.bot, self)
        self.add_item(container)

    def render_logs(self, log_page: Optional[int] = None):
        self.clear_items()
        container = LogsSettingsContainer(self.guild_settings, self.guild, self.bot, self, log_page=log_page)
        self.add_item(container)

    async def render_plan(self, interaction: discord.Interaction, page_idx: typing.Optional[int] = None):
        if page_idx is not None:
            self.plan_page_idx = page_idx

        if not self.plan_checkout_url:
            billing_cog = self.bot.get_cog("Billing")
            if billing_cog and hasattr(billing_cog, "billing_service") and billing_cog.billing_service.is_configured:
                try:
                    self.plan_checkout_url = await billing_cog.billing_service.create_checkout_session(
                        guild_id=self.guild.id,
                        user_id=interaction.user.id,
                        guild_name=self.guild.name,
                        user_name=str(interaction.user)
                    )
                    sub = await self.bot.db_manager.get_subscription(self.guild.id)
                    if sub and sub.get("customer_id"):
                        self.plan_portal_url = billing_cog.billing_service.get_customer_portal_url(sub["customer_id"])
                    else:
                        self.plan_portal_url = "https://polar.sh/spl1ceai/portal"
                except Exception as e:
                    logger.error(f"Error getting billing links in settings: {e}")
                    self.plan_portal_url = "https://polar.sh/spl1ceai/portal"

        is_premium = bool(self.guild_settings.get("is_premium", 0))
        has_byok = bool(
            self.guild_settings.get("byok_gemini_key") or 
            self.guild_settings.get("byok_xai_key") or 
            self.guild_settings.get("byok_openai_key") or 
            self.guild_settings.get("byok_anthropic_key") or
            self.guild_settings.get("byok_deepseek_key") or
            self.guild_settings.get("byok_glm_key")
        )

        self.clear_items()
        container = PlanSettingsContainer(
            self.guild_settings,
            self.guild,
            self.bot,
            self,
            is_premium,
            has_byok,
            checkout_url=self.plan_checkout_url,
            portal_url=self.plan_portal_url,
            page_idx=self.plan_page_idx
        )
        self.add_item(container)
        await interaction.response.edit_message(view=self)

    async def switch_plan_page(self, interaction: discord.Interaction, page_idx: int):
        await self.render_plan(interaction, page_idx=page_idx)


class Settings(commands.Cog):
    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    @commands.hybrid_command(name="settings", aliases=["config"])
    @commands.guild_only()
    async def settings(self, ctx: commands.Context):
        """Opens the interactive server configuration panel."""
        guild_id = ctx.guild.id
        if guild_id not in self.bot.settings_cache:
            self.bot.settings_cache[guild_id] = DefaultSettings.get_defaults_dict()
        view = SettingsView(self.bot.settings_cache[guild_id], ctx.guild, self.bot)
        await ctx.reply(view=view)


async def setup(bot):
    await bot.add_cog(Settings(bot))
