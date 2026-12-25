from dataclasses import dataclass, field
import io
import json
import logging
import os
import re
import time
from typing import Optional
import uuid

import discord
from discord import ui
from discord.ext import commands
from discord.ext.commands import Context

from cogs.utils.cards import (
    build_confirmation_card,
    build_info_card,
    build_warning_card,
)
from cogs.utils.constants import Emojis
from cogs.utils.exceptions import AIError, AIQuotaReachedError, GitHubError
from cogs.utils.github import (
    IDEA_LABEL,
    IDEA_REPO,
    MAX_ASSET_BYTES,
    AssetUploadResult,
    GitHubIssue,
    create_github_issue,
    upload_issue_assets,
)
from cogs.utils.issue_drafter import (
    MAX_ISSUE_IMAGES,
    IssueDraft,
    IssueDrafter,
    IssueImage,
    IssueTurnResult,
    build_raw_draft,
    deserialize_issue_images,
    is_mockup_request,
    render_github_issue_markdown,
    serialize_issue_images,
)

logger = logging.getLogger(__name__)

DRAFT_TIMEOUT_SECONDS = 600.0  # 10 minutes
COMMUNITY_COOLDOWN_SECONDS = 300.0  # 5 minutes between drafts for non-owners
MAX_COMMUNITY_REFINEMENTS = 3
_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_PREVIEW_TEXT_CAP = 2400


def _truncate(text: str, limit: int) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _is_image_attachment(attachment: discord.Attachment) -> bool:
    ctype = (getattr(attachment, "content_type", None) or "").split(";", 1)[0].strip().lower()
    if ctype.startswith("image/"):
        return True
    name = (getattr(attachment, "filename", None) or "").lower()
    return name.endswith(_IMAGE_EXTENSIONS)


def _guess_mime_type(attachment: discord.Attachment) -> str:
    ctype = (getattr(attachment, "content_type", None) or "").split(";", 1)[0].strip().lower()
    if ctype == "image/jpg":
        return "image/jpeg"
    if ctype.startswith("image/"):
        return ctype
    ext = os.path.splitext((getattr(attachment, "filename", "") or "").lower())[1]
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext, "image/png")


async def _collect_attachments_images(
    attachments,
    *,
    remaining_slots: int,
) -> list[IssueImage]:
    """Downloads image attachments (from a message or modal FileUpload) within size and count caps."""
    if not attachments or remaining_slots <= 0:
        return []

    collected: list[IssueImage] = []
    for att in attachments:
        if len(collected) >= remaining_slots:
            break
        if not _is_image_attachment(att):
            continue
        size = getattr(att, "size", 0) or 0
        if size > MAX_ASSET_BYTES:
            logger.info("Skipping oversized issue attachment %s (%s bytes).", getattr(att, "filename", ""), size)
            continue
        try:
            data = await att.read()
        except Exception as exc:
            logger.warning("Failed to download attachment %s: %s", getattr(att, "filename", ""), exc)
            continue
        if not data or len(data) > MAX_ASSET_BYTES:
            continue
        filename = getattr(att, "filename", None) or f"screenshot-{len(collected) + 1}.png"
        collected.append(
            IssueImage(
                filename=filename,
                mime_type=_guess_mime_type(att),
                data=data,
                source="attachment",
                caption=f"Screenshot: {filename}",
            )
        )
    return collected


async def _collect_message_images(
    message: Optional[discord.Message],
    *,
    remaining_slots: int,
) -> list[IssueImage]:
    """Downloads image attachments from a Discord message within size and count caps."""
    if not message or remaining_slots <= 0:
        return []
    return await _collect_attachments_images(
        getattr(message, "attachments", []) or [],
        remaining_slots=remaining_slots,
    )


def _build_discord_files(images: list[IssueImage]) -> list[discord.File]:
    """Creates fresh discord.File instances with unique filenames for Components V2 MediaGallery."""
    files: list[discord.File] = []
    seen_names: set[str] = set()
    for idx, img in enumerate(images[:MAX_ISSUE_IMAGES], start=1):
        if not img.data:
            continue
        base = os.path.basename(img.filename or f"image_{idx}.png")
        stem, ext = os.path.splitext(base)
        ext = ext or ".png"
        safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("_") or f"image_{idx}"
        candidate = f"{safe_stem}{ext}"
        counter = 2
        while candidate in seen_names:
            candidate = f"{safe_stem}_{counter}{ext}"
            counter += 1
        seen_names.add(candidate)
        files.append(discord.File(io.BytesIO(img.data), filename=candidate))
    return files


async def _resolve_owner_user(bot: commands.Bot) -> Optional[discord.User]:
    """Resolves the bot owner User so community issue drafts can be DMed for approval."""
    owner_id = getattr(bot, "owner_id", None)
    if not owner_id:
        owner_ids = getattr(bot, "owner_ids", None)
        if owner_ids:
            owner_id = next(iter(owner_ids), None)

    if owner_id:
        user = bot.get_user(owner_id)
        if user is not None:
            return user
        try:
            return await bot.fetch_user(owner_id)
        except Exception as exc:
            logger.warning("Could not fetch bot owner user %s: %s", owner_id, exc)

    app_info_fn = getattr(bot, "application_info", None)
    if callable(app_info_fn):
        try:
            app_info = await app_info_fn()
            if getattr(app_info, "team", None) and getattr(app_info.team, "owner", None):
                return app_info.team.owner
            if getattr(app_info, "owner", None):
                return app_info.owner
        except Exception as exc:
            logger.warning("Could not resolve bot owner from application_info: %s", exc)
    return None


def _build_filed_footer(issue: GitHubIssue, asset_result: Optional[AssetUploadResult] = None) -> str:
    if issue.labels:
        label_str = ", ".join(issue.labels)
        footer = f"Repository: {IDEA_REPO} • Labels: {label_str}"
    elif issue.labeled:
        footer = f"Repository: {IDEA_REPO} • Label: {IDEA_LABEL}"
    else:
        footer = f"Repository: {IDEA_REPO} • Created without labels"

    if asset_result:
        if asset_result.uploaded:
            count = len(asset_result.uploaded)
            footer += f" • {count} image{'s' if count != 1 else ''} uploaded"
        if asset_result.missing_contents_permission:
            footer += " • Add Contents (Read & write) to GITHUB_TOKEN to host images"
        elif asset_result.failed_count:
            footer += f" • {asset_result.failed_count} image upload(s) failed"
    return footer


def _format_draft_preview(draft: IssueDraft) -> str:
    """Formats a concise, value-dense IssueDraft for Discord Components V2 preview."""
    lines = [f"**{draft.title}**"]
    if draft.summary:
        lines.append(draft.summary.strip())

    if draft.expected_behavior:
        bullets = "\n".join(f"• {item}" for item in draft.expected_behavior[:6])
        lines.append(f"\n**Expected Behavior**\n{bullets}")

    return _truncate("\n".join(lines), _PREVIEW_TEXT_CAP)


def _build_loading_view(title: str, subtitle: str) -> ui.LayoutView:
    """Builds a clean neutral Components V2 loading card while the AI is thinking."""
    view = ui.LayoutView(timeout=None)
    container = ui.Container()
    container.add_item(ui.TextDisplay(f"### ⏳ {title}\n-# {subtitle}"))
    view.add_item(container)
    return view


@dataclass
class IssueDraftSession:
    """Holds live state for a collaborative Discord issue-drafting session."""

    author_id: int
    author_name: str
    guild_id: Optional[int]
    guild_name: Optional[str]
    channel_id: int
    is_owner: bool
    command_used: str
    raw_text: str
    draft: IssueDraft
    issue_type: str = "idea"  # "idea" or "bug"
    stage: str = "draft"  # "clarifying" or "draft"
    understanding: str = ""
    questions: list[str] = field(default_factory=list)
    images: list[IssueImage] = field(default_factory=list)
    conversation_turns: list[str] = field(default_factory=list)
    refinement_count: int = 0
    status_notice: Optional[str] = None
    busy: bool = False
    closed: bool = False
    message: Optional[discord.Message] = None

    @property
    def has_mockup(self) -> bool:
        return any(img.source == "mockup" for img in self.images)


class IssueStartModal(ui.Modal):
    """Quick modal launched from the bare !issue / !idea starter menu."""

    def __init__(
        self,
        cog: "Issues",
        *,
        issue_type: str,
        menu_view: "IssueMenuView",
    ):
        title = "New Bug Report" if issue_type == "bug" else "New Feature / Idea"
        super().__init__(title=title, timeout=300.0)
        self.cog = cog
        self.issue_type = issue_type
        self.menu_view = menu_view

        self.topic_input = ui.TextInput(
            label="What's the idea or bug?",
            placeholder=(
                "e.g. Quote card clips long messages"
                if issue_type == "bug"
                else "e.g. Support MP3 files in AI chat"
            ),
            style=discord.TextStyle.short,
            required=True,
            max_length=150,
        )
        self.details_input = ui.TextInput(
            label="Intended behavior (optional)",
            placeholder="Briefly describe what should happen — I'll ask quick follow-ups if anything is unclear.",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1000,
        )
        self.add_item(self.topic_input)
        self.add_item(self.details_input)

        self.file_upload = None
        remaining_slots = max(0, MAX_ISSUE_IMAGES - len(menu_view.initial_images))
        file_upload_cls = getattr(ui, "FileUpload", None)
        if file_upload_cls is not None and remaining_slots > 0:
            self.file_upload = file_upload_cls(required=False, max_values=remaining_slots)
            self.add_item(
                ui.Label(
                    text="Screenshots (optional)",
                    description=f"Attach up to {remaining_slots} image{'s' if remaining_slots != 1 else ''} to illustrate the issue.",
                    component=self.file_upload,
                )
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        topic = (self.topic_input.value or "").strip()
        details = (self.details_input.value or "").strip()
        combined = f"{topic}\n\n{details}" if details else topic

        await interaction.response.defer()
        uploaded_images: list[IssueImage] = []
        if self.file_upload is not None and getattr(self.file_upload, "values", None):
            remaining_slots = max(0, MAX_ISSUE_IMAGES - len(self.menu_view.initial_images))
            uploaded_images = await _collect_attachments_images(
                self.file_upload.values,
                remaining_slots=remaining_slots,
            )

        await self.cog._start_session_from_menu(
            interaction,
            menu_view=self.menu_view,
            issue_type=self.issue_type,
            raw_text=combined,
            extra_images=uploaded_images,
        )


class IssueAnswersModal(ui.Modal):
    """Modal displaying each clarifying question above its own free-text answer input."""

    def __init__(self, cog: "Issues", session: IssueDraftSession):
        super().__init__(title="Answer Questions", timeout=300.0)
        self.cog = cog
        self.session = session
        self.question_inputs: list[tuple[str, ui.TextInput]] = []

        for idx, question in enumerate(session.questions[:5], start=1):
            text_input = ui.TextInput(
                style=discord.TextStyle.paragraph,
                placeholder="Type your answer…",
                required=True,
                max_length=500,
            )
            label = ui.Label(
                text=f"Question {idx}",
                description=_truncate(question, 100),
                component=text_input,
            )
            self.add_item(label)
            self.question_inputs.append((question, text_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        qa_pairs = [
            (question, (inp.value or "").strip())
            for question, inp in self.question_inputs
            if (inp.value or "").strip()
        ]
        await interaction.response.defer()
        await self.cog._handle_answers_modal(interaction, self.session, qa_pairs)


class IssueTweakModal(ui.Modal):
    """Modal launched from Tweak Issue to edit the draft and/or attach screenshots."""

    def __init__(self, cog: "Issues", session: IssueDraftSession):
        super().__init__(title="Tweak Issue", timeout=300.0)
        self.cog = cog
        self.session = session

        self.tweak_input = ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Describe what to change, add, or remove (or ask for a visual mockup)…",
            required=False,
            max_length=1000,
        )
        self.add_item(
            ui.Label(
                text="What would you like to tweak?",
                description="Leave blank if you are only attaching screenshots.",
                component=self.tweak_input,
            )
        )

        self.file_upload = None
        existing_attachments = len([img for img in session.images if img.source != "mockup"])
        remaining_slots = max(0, MAX_ISSUE_IMAGES - existing_attachments)
        file_upload_cls = getattr(ui, "FileUpload", None)
        if file_upload_cls is not None and remaining_slots > 0:
            self.file_upload = file_upload_cls(required=False, max_values=remaining_slots)
            self.add_item(
                ui.Label(
                    text="Attach screenshots (optional)",
                    description=f"Upload up to {remaining_slots} image{'s' if remaining_slots != 1 else ''} to include with the issue.",
                    component=self.file_upload,
                )
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        tweak_text = (self.tweak_input.value or "").strip()
        uploaded_attachments = (
            list(getattr(self.file_upload, "values", None) or [])
            if self.file_upload is not None
            else []
        )

        if not tweak_text and not uploaded_attachments:
            await interaction.response.send_message(
                f"{Emojis.WARNING} Enter what you'd like to tweak or attach at least one screenshot.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        existing_attachments = len([img for img in self.session.images if img.source != "mockup"])
        remaining_slots = max(0, MAX_ISSUE_IMAGES - existing_attachments)
        new_images = await _collect_attachments_images(
            uploaded_attachments,
            remaining_slots=remaining_slots,
        )

        if not tweak_text and not new_images:
            await interaction.followup.send(
                f"{Emojis.WARNING} Only image files (PNG, JPG, WebP, GIF up to 4 MB) can be attached.",
                ephemeral=True,
            )
            return

        await self.cog._handle_tweak_modal(
            interaction,
            self.session,
            tweak_text=tweak_text,
            new_images=new_images,
        )


class IssueMenuView(ui.LayoutView):
    """Minimal neutral starter menu shown when running bare !issue or !idea."""

    def __init__(
        self,
        cog: "Issues",
        *,
        author_id: int,
        author_name: str,
        guild_id: Optional[int],
        guild_name: Optional[str],
        channel_id: int,
        is_owner: bool,
        command_used: str,
        initial_images: Optional[list[IssueImage]] = None,
        reply_context: str = "",
    ):
        super().__init__(timeout=180.0)
        self.cog = cog
        self.author_id = author_id
        self.author_name = author_name
        self.guild_id = guild_id
        self.guild_name = guild_name
        self.channel_id = channel_id
        self.is_owner = is_owner
        self.command_used = command_used
        self.initial_images = list(initial_images or [])
        self.reply_context = reply_context
        self.message: Optional[discord.Message] = None
        self.closed = False
        self._build()

    def _build(self) -> None:
        self.clear_items()
        container = ui.Container()

        role_hint = "Posts directly to GitHub" if self.is_owner else "Sent to the bot owner for quick approval"
        container.add_item(
            ui.TextDisplay(
                "### Open a GitHub Issue\n"
                f"Pick what you're filing and I'll help shape it into a clear issue for `{IDEA_REPO}`.\n"
                f"-# {role_hint}"
            )
        )
        container.add_item(ui.Separator())

        row = ui.ActionRow()
        feature_btn = ui.Button(label="Feature / Idea", emoji="💡", style=discord.ButtonStyle.primary)
        feature_btn.callback = self._on_feature
        row.add_item(feature_btn)

        bug_btn = ui.Button(label="Bug Report", emoji="🐛", style=discord.ButtonStyle.secondary)
        bug_btn.callback = self._on_bug
        row.add_item(bug_btn)

        cancel_btn = ui.Button(label="Cancel", style=discord.ButtonStyle.danger)
        cancel_btn.callback = self._on_cancel
        row.add_item(cancel_btn)

        container.add_item(row)
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                f"{Emojis.WARNING} Run `!issue` yourself to open your own draft.",
                ephemeral=True,
            )
            return False
        if self.closed:
            await interaction.response.send_message(
                f"{Emojis.WARNING} This menu is already closed.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.message:
            try:
                expired = build_info_card(
                    title="Issue Menu Closed",
                    description="Timed out without a selection. Run `!issue` anytime to start again.",
                )
                await self.message.edit(view=expired)
            except Exception:
                pass

    async def _on_feature(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            IssueStartModal(self.cog, issue_type="idea", menu_view=self)
        )

    async def _on_bug(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            IssueStartModal(self.cog, issue_type="bug", menu_view=self)
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.closed = True
        cancelled = build_info_card(title="Cancelled", description="Closed the issue menu.")
        await interaction.response.edit_message(view=cancelled)


class IssueDraftView(ui.LayoutView):
    """Neutral Components V2 view for both Stage 2 (Clarify) and Stage 3 (Final Draft)."""

    def __init__(self, cog: "Issues", session: IssueDraftSession):
        super().__init__(timeout=DRAFT_TIMEOUT_SECONDS)
        self.cog = cog
        self.session = session
        self.files: list[discord.File] = []
        self._build()

    def _build(self) -> None:
        self.clear_items()
        container = ui.Container()

        if self.session.stage == "clarifying":
            self._build_clarifying(container)
        else:
            self._build_draft(container)

        self.add_item(container)

    def _build_clarifying(self, container: ui.Container) -> None:
        header_lines = [
            "### Quick Questions",
            "-# Let's pin down the intended behavior before writing the issue.",
        ]
        if self.session.status_notice:
            header_lines.append(f"-# {self.session.status_notice}")
        container.add_item(ui.TextDisplay("\n".join(header_lines)))
        container.add_item(ui.Separator())

        body_parts: list[str] = []
        if self.session.understanding:
            body_parts.append(self.session.understanding)

        if self.session.questions:
            q_lines = "\n".join(f"{i}. {q}" for i, q in enumerate(self.session.questions, start=1))
            body_parts.append(q_lines)

        if self.session.is_owner:
            reply_hint = "Click Answer to respond to these questions."
        else:
            remaining = max(0, MAX_COMMUNITY_REFINEMENTS - self.session.refinement_count)
            reply_hint = (
                f"Click Answer to respond ({remaining} "
                f"{'round' if remaining == 1 else 'rounds'} left)."
            )
        body_parts.append(f"-# {reply_hint}")
        container.add_item(ui.TextDisplay("\n\n".join(body_parts)))

        self.files = _build_discord_files(self.session.images)
        if self.files:
            container.add_item(ui.Separator())
            container.add_item(ui.MediaGallery(*(discord.MediaGalleryItem(media=f) for f in self.files)))

        container.add_item(ui.Separator())
        row = ui.ActionRow()
        disabled = self.session.busy or self.session.closed

        answer_btn = ui.Button(
            label="Answer",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
        )
        answer_btn.callback = self._on_answer
        row.add_item(answer_btn)

        cancel_btn = ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.danger,
            disabled=disabled,
        )
        cancel_btn.callback = self._on_cancel
        row.add_item(cancel_btn)

        container.add_item(row)

    def _build_draft(self, container: ui.Container) -> None:
        draft = self.session.draft
        labels_str = " • ".join(f"`{lbl}`" for lbl in (draft.labels or [IDEA_LABEL]))
        role_hint = "Posts to GitHub" if self.session.is_owner else "Sent to owner for review"

        header_lines = [
            "### Issue Draft",
            f"-# {IDEA_REPO} • {labels_str} • {role_hint}",
        ]
        if self.session.status_notice:
            header_lines.append(f"-# {self.session.status_notice}")
        container.add_item(ui.TextDisplay("\n".join(header_lines)))
        container.add_item(ui.Separator())

        container.add_item(ui.TextDisplay(_format_draft_preview(draft)))

        self.files = _build_discord_files(self.session.images)
        if self.files:
            container.add_item(ui.Separator())
            container.add_item(ui.MediaGallery(*(discord.MediaGalleryItem(media=f) for f in self.files)))

        if self.session.is_owner:
            hint = "Click Tweak Issue to refine or attach screenshots, or Post Issue to publish."
        else:
            remaining = max(0, MAX_COMMUNITY_REFINEMENTS - self.session.refinement_count)
            hint = (
                f"Click Tweak Issue to refine or attach screenshots ({remaining} left), or Submit for Review."
                if remaining > 0
                else "Ready to ship — click Submit for Review or Cancel."
            )
        container.add_item(ui.TextDisplay(f"-# {hint}"))
        container.add_item(ui.Separator())

        row = ui.ActionRow()
        disabled = self.session.busy or self.session.closed

        submit_btn = ui.Button(
            label="Post Issue" if self.session.is_owner else "Submit for Review",
            style=discord.ButtonStyle.success,
            disabled=disabled,
        )
        submit_btn.callback = self._on_submit
        row.add_item(submit_btn)

        can_tweak = self.session.is_owner or self.session.refinement_count < MAX_COMMUNITY_REFINEMENTS
        tweak_btn = ui.Button(
            label="Tweak Issue",
            style=discord.ButtonStyle.primary,
            disabled=disabled or not can_tweak,
        )
        tweak_btn.callback = self._on_tweak
        row.add_item(tweak_btn)

        if self.session.has_mockup:
            remove_mockup_btn = ui.Button(
                label="Remove Mockup",
                style=discord.ButtonStyle.secondary,
                disabled=disabled,
            )
            remove_mockup_btn.callback = self._on_remove_mockup
            row.add_item(remove_mockup_btn)

        cancel_btn = ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.danger,
            disabled=disabled,
        )
        cancel_btn.callback = self._on_cancel
        row.add_item(cancel_btn)

        container.add_item(row)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.author_id:
            await interaction.response.send_message(
                f"{Emojis.WARNING} Only the person who started this issue draft can use these buttons.",
                ephemeral=True,
            )
            return False
        if self.session.closed:
            await interaction.response.send_message(
                f"{Emojis.WARNING} This issue draft is already closed.",
                ephemeral=True,
            )
            return False
        if self.session.busy:
            await interaction.response.send_message(
                f"{Emojis.WARNING} Still working on the previous action — please wait a moment.",
                ephemeral=True,
            )
            return False
        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: ui.Item,
    ) -> None:
        self.session.busy = False
        from cogs.errors import build_github_error_card, build_quota_card, build_unexpected_card

        if isinstance(error, GitHubError):
            err_view = build_github_error_card(error)
        elif isinstance(error, AIQuotaReachedError):
            err_view = build_quota_card(error)
        else:
            incident_id = f"ERR-{uuid.uuid4().hex[:6].upper()}"
            logger.error("IssueDraftView error [%s]: %s", incident_id, error, exc_info=error)
            err_view = build_unexpected_card(incident_id)

        try:
            if interaction.response.is_done():
                await interaction.followup.send(view=err_view, ephemeral=True)
            else:
                await interaction.response.send_message(view=err_view, ephemeral=True)
        except Exception as exc:
            logger.error("Failed to send IssueDraftView error card: %s", exc)

    async def on_timeout(self) -> None:
        if self.session.closed:
            return
        self.session.closed = True
        self.cog._unregister_draft(self.session)
        if self.session.message:
            try:
                expired_view = build_info_card(
                    title="Issue Draft Expired",
                    description=f"**{self.session.draft.title}**\nTimed out after 10 minutes of inactivity.",
                )
                await self.session.message.edit(view=expired_view, attachments=[])
            except Exception:
                pass

    async def _on_answer(self, interaction: discord.Interaction) -> None:
        if not self.session.questions:
            await interaction.response.send_message(
                f"{Emojis.WARNING} There are no open questions to answer.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(IssueAnswersModal(self.cog, self.session))

    async def _on_tweak(self, interaction: discord.Interaction) -> None:
        if not self.session.is_owner and self.session.refinement_count >= MAX_COMMUNITY_REFINEMENTS:
            await interaction.response.send_message(
                f"{Emojis.WARNING} You've reached the {MAX_COMMUNITY_REFINEMENTS}-round refinement limit for this draft.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(IssueTweakModal(self.cog, self.session))

    async def _on_submit(self, interaction: discord.Interaction) -> None:
        self.session.busy = True
        await interaction.response.defer()
        try:
            if self.session.is_owner:
                issue, asset_result = await self.cog._file_draft_to_github(self.session)
                self.session.closed = True
                self.cog._unregister_draft(self.session)
                open_btn = ui.Button(label="Open Issue", url=issue.url, style=discord.ButtonStyle.link)
                done_view = build_confirmation_card(
                    title=f"Issue Filed (#{issue.number})",
                    description=f"**{issue.title}**\n{issue.url}",
                    footer=_build_filed_footer(issue, asset_result),
                    buttons=[open_btn],
                )
                await interaction.edit_original_response(view=done_view, attachments=[])
            else:
                pending_id, dm_sent = await self.cog._submit_community_draft(self.session)
                self.session.closed = True
                self.cog._unregister_draft(self.session)
                detail = (
                    "Sent to the bot owner for one-click approval before posting to GitHub."
                    if dm_sent
                    else "Saved to the owner review queue (could not DM the owner directly)."
                )
                queued_view = build_warning_card(
                    title=f"Submitted for Review (#{pending_id})",
                    description=f"**{self.session.draft.title}**\n{detail}",
                    footer=f"Repository: {IDEA_REPO} • Status: Pending Owner Approval",
                )
                await interaction.edit_original_response(view=queued_view, attachments=[])
        except Exception:
            self.session.busy = False
            raise

    async def _on_remove_mockup(self, interaction: discord.Interaction) -> None:
        self.session.images = [img for img in self.session.images if img.source != "mockup"]
        self.session.status_notice = "Removed visual mockup."
        updated = IssueDraftView(self.cog, self.session)
        await interaction.response.edit_message(view=updated, attachments=updated.files)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.session.closed = True
        self.cog._unregister_draft(self.session)
        cancelled_view = build_info_card(
            title="Issue Draft Cancelled",
            description=f"Discarded draft for **{self.session.draft.title}**.",
        )
        await interaction.response.edit_message(view=cancelled_view, attachments=[])


class ApprovePendingIssueButton(
    ui.DynamicItem[ui.Button],
    template=r"issue_approve:(?P<id>[0-9]+)",
):
    """Persistent button allowing the bot owner to approve and post a queued community issue."""

    def __init__(self, pending_id: int):
        self.pending_id = pending_id
        super().__init__(
            ui.Button(
                label="Approve & Post",
                style=discord.ButtonStyle.success,
                custom_id=f"issue_approve:{pending_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
    ) -> "ApprovePendingIssueButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        cog: Optional["Issues"] = bot.get_cog("Issues")
        if cog is None:
            await interaction.response.send_message(
                f"{Emojis.ERROR} Issues module is not loaded.",
                ephemeral=True,
            )
            return
        await cog._handle_owner_decision(interaction, self.pending_id, approve=True)


class RejectPendingIssueButton(
    ui.DynamicItem[ui.Button],
    template=r"issue_reject:(?P<id>[0-9]+)",
):
    """Persistent button allowing the bot owner to reject a queued community issue."""

    def __init__(self, pending_id: int):
        self.pending_id = pending_id
        super().__init__(
            ui.Button(
                label="Reject",
                style=discord.ButtonStyle.danger,
                custom_id=f"issue_reject:{pending_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Button,
        match: re.Match[str],
    ) -> "RejectPendingIssueButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        cog: Optional["Issues"] = bot.get_cog("Issues")
        if cog is None:
            await interaction.response.send_message(
                f"{Emojis.ERROR} Issues module is not loaded.",
                ephemeral=True,
            )
            return
        await cog._handle_owner_decision(interaction, self.pending_id, approve=False)


class IssueApprovalView(ui.LayoutView):
    """Persistent neutral Components V2 card DMed to the bot owner to approve or reject a community issue."""

    def __init__(
        self,
        *,
        pending_id: int,
        requester_name: str,
        requester_id: int,
        guild_name: Optional[str],
        title: str,
        body_preview: str,
        labels: list[str],
        images: Optional[list[IssueImage]] = None,
    ):
        super().__init__(timeout=None)
        self.files = _build_discord_files(images or [])

        container = ui.Container()

        origin = f"Server: **{guild_name}**" if guild_name else "Direct Message"
        label_str = " • ".join(f"`{lbl}`" for lbl in (labels or [IDEA_LABEL]))
        container.add_item(
            ui.TextDisplay(
                f"### Community Issue Request (#{pending_id})\n"
                f"-# From **{requester_name}** (`{requester_id}`) • {origin} • {label_str}"
            )
        )
        container.add_item(ui.Separator())
        container.add_item(ui.TextDisplay(f"**{title}**\n\n{_truncate(body_preview, _PREVIEW_TEXT_CAP)}"))

        if self.files:
            container.add_item(ui.Separator())
            container.add_item(ui.MediaGallery(*(discord.MediaGalleryItem(media=f) for f in self.files)))

        container.add_item(ui.Separator())
        row = ui.ActionRow()
        row.add_item(ApprovePendingIssueButton(pending_id))
        row.add_item(RejectPendingIssueButton(pending_id))
        container.add_item(row)
        self.add_item(container)


class Issues(commands.Cog):
    """Collaborative AI-assisted GitHub issue builder and owner DM review queue."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._active_drafts: dict[int, IssueDraftSession] = {}
        self._user_cooldowns: dict[int, float] = {}
        self._in_flight_approvals: set[int] = set()
        self._fallback_model_manager = None

    def _get_drafter(self) -> IssueDrafter:
        ai_cog = self.bot.get_cog("AI")
        manager = getattr(ai_cog, "model_manager", None) if ai_cog else None
        if manager is None:
            if self._fallback_model_manager is None:
                from cogs.ai.ai import ModelManager
                self._fallback_model_manager = ModelManager()
            manager = self._fallback_model_manager
        return IssueDrafter(manager)

    def _register_draft(self, session: IssueDraftSession) -> None:
        if session.message is not None:
            self._active_drafts[session.message.id] = session

    def _unregister_draft(self, session: IssueDraftSession) -> None:
        if session.message is not None:
            self._active_drafts.pop(session.message.id, None)

    def is_active_draft_reply(self, message: discord.Message) -> bool:
        """Returns True when a Discord message is a reply targeted at an active issue draft."""
        ref = getattr(message, "reference", None)
        ref_id = getattr(ref, "message_id", None) if ref is not None else None
        if not ref_id:
            return False
        session = self._active_drafts.get(ref_id)
        if session is None or session.closed:
            return False
        if getattr(message.author, "id", None) != session.author_id:
            return False
        if getattr(message.channel, "id", None) != session.channel_id:
            return False
        return True

    def _get_guild_settings(self, guild_id: Optional[int]) -> dict:
        if not guild_id:
            return {}
        cache = getattr(self.bot, "settings_cache", None)
        if isinstance(cache, dict):
            return cache.get(guild_id, {}) or {}
        return {}

    async def _enforce_guild_ai_quota(self, guild_id: Optional[int], *, is_image: bool = False) -> None:
        """Checks the server's weekly AI token or image quota and raises AIQuotaReachedError if exhausted."""
        if not guild_id or not getattr(self.bot, "db_manager", None):
            return
        guild_settings = self._get_guild_settings(guild_id)
        allowed, reason, usage = await self.bot.db_manager.check_ai_quota_allowance(
            guild_id,
            guild_settings,
            is_image=is_image,
        )
        if not allowed:
            reset_ts = (
                usage.get("next_image_reset_ts") or usage.get("next_reset_ts")
                if is_image
                else usage.get("next_reset_ts")
            )
            raise AIQuotaReachedError(
                reason or "Server AI quota reached.",
                reset_ts=reset_ts,
                is_image=is_image,
            )

    async def _record_guild_ai_usage(
        self,
        guild_id: Optional[int],
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        is_image: bool = False,
    ) -> None:
        """Records token or image usage from issue drafting against the server's weekly AI quota."""
        if not guild_id or not getattr(self.bot, "db_manager", None):
            return
        if not is_image and input_tokens <= 0 and output_tokens <= 0:
            return
        await self.bot.db_manager.record_guild_ai_usage(
            guild_id,
            max(0, int(input_tokens)),
            max(0, int(output_tokens)),
            is_image=is_image,
        )

    def _check_community_cooldown(self, user_id: int) -> Optional[float]:
        now = time.monotonic()
        expires_at = self._user_cooldowns.get(user_id, 0.0)
        if expires_at > now:
            return expires_at - now
        return None

    def _set_community_cooldown(self, user_id: int) -> None:
        self._user_cooldowns[user_id] = time.monotonic() + COMMUNITY_COOLDOWN_SECONDS

    async def _upload_session_images(self, images: list[IssueImage]) -> AssetUploadResult:
        if not images:
            return AssetUploadResult()
        payload = [
            {
                "filename": img.filename,
                "data": img.data,
                "caption": img.caption or img.filename,
            }
            for img in images
        ]
        return await upload_issue_assets(self.bot.web_client, payload)

    async def _file_draft_to_github(
        self,
        session: IssueDraftSession,
    ) -> tuple[GitHubIssue, AssetUploadResult]:
        asset_result = await self._upload_session_images(session.images)
        body = render_github_issue_markdown(
            session.draft,
            command_used=session.command_used,
            requester_name=session.author_name,
            guild_name=session.guild_name,
            is_owner=True,
            uploaded_assets=asset_result.uploaded,
        )
        issue = await create_github_issue(
            self.bot.web_client,
            title=session.draft.title,
            body=body,
            labels=session.draft.labels or [IDEA_LABEL],
        )
        return issue, asset_result

    async def _submit_community_draft(self, session: IssueDraftSession) -> tuple[int, bool]:
        """Persists a non-owner draft in SQLite and DMs the bot owner for one-click approval."""
        labels = list(session.draft.labels or [IDEA_LABEL])
        if "community" not in labels:
            labels.append("community")

        rendered_body = render_github_issue_markdown(
            session.draft,
            command_used=session.command_used,
            requester_name=session.author_name,
            guild_name=session.guild_name,
            is_owner=False,
            uploaded_assets=(),
        )
        attachments_json = serialize_issue_images(session.images)

        pending_id = await self.bot.db_manager.create_pending_issue(
            requester_id=session.author_id,
            requester_name=session.author_name,
            guild_id=session.guild_id,
            guild_name=session.guild_name,
            channel_id=session.channel_id,
            command_used=session.command_used,
            raw_text=session.raw_text,
            title=session.draft.title,
            body=rendered_body,
            labels_json=json.dumps(labels),
            mermaid_diagram=None,
            attachments_json=attachments_json,
        )

        dm_sent = False
        owner = await _resolve_owner_user(self.bot)
        if owner is not None:
            try:
                approval_view = IssueApprovalView(
                    pending_id=pending_id,
                    requester_name=session.author_name,
                    requester_id=session.author_id,
                    guild_name=session.guild_name,
                    title=session.draft.title,
                    body_preview=rendered_body,
                    labels=labels,
                    images=session.images,
                )
                dm_msg = await owner.send(view=approval_view, files=approval_view.files)
                dm_sent = True
                if getattr(dm_msg, "channel", None) and getattr(dm_msg, "id", None):
                    await self.bot.db_manager.set_pending_issue_dm_message(
                        pending_id,
                        dm_msg.channel.id,
                        dm_msg.id,
                    )
            except Exception as exc:
                logger.warning("Failed to DM owner for pending issue #%s: %s", pending_id, exc)
        return pending_id, dm_sent

    async def _run_initial_turn(
        self,
        *,
        raw_input: str,
        raw_text: str,
        issue_type: str,
        images: list[IssueImage],
        is_owner: bool,
        author_id: int,
        guild_id: Optional[int] = None,
    ) -> tuple[IssueTurnResult, Optional[str]]:
        """Runs the first AI turn with guild quota enforcement, falling back to raw draft for owner on outage."""
        await self._enforce_guild_ai_quota(guild_id, is_image=False)
        try:
            drafter = self._get_drafter()
            result = await drafter.process_turn(
                raw_input,
                issue_type=issue_type,
                images=images,
                guild_settings=self._get_guild_settings(guild_id),
            )
            await self._record_guild_ai_usage(
                guild_id,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                is_image=False,
            )
            return result, None
        except AIQuotaReachedError:
            self._user_cooldowns.pop(author_id, None)
            raise
        except AIError:
            if not is_owner:
                self._user_cooldowns.pop(author_id, None)
                raise
            logger.warning("AI issue drafting unavailable for owner; falling back to raw draft.")
            fallback = IssueTurnResult(
                needs_clarification=False,
                understanding="",
                questions=[],
                draft=build_raw_draft(raw_text, issue_type=issue_type),
            )
            return fallback, "AI drafting is temporarily unavailable — showing your raw draft."

    async def _start_session_from_menu(
        self,
        interaction: discord.Interaction,
        *,
        menu_view: IssueMenuView,
        issue_type: str,
        raw_text: str,
        extra_images: Optional[list[IssueImage]] = None,
    ) -> None:
        menu_view.closed = True
        if not menu_view.is_owner:
            retry_after = self._check_community_cooldown(menu_view.author_id)
            if retry_after is not None:
                from cogs.errors import build_cooldown_card

                await interaction.followup.send(view=build_cooldown_card(retry_after), ephemeral=True)
                return
            self._set_community_cooldown(menu_view.author_id)

        all_images = (list(menu_view.initial_images) + list(extra_images or []))[:MAX_ISSUE_IMAGES]
        raw_input = (
            f"{raw_text}\n\nReferenced message context:\n{menu_view.reply_context}"
            if menu_view.reply_context
            else raw_text
        )

        # Give immediate visible feedback while the AI reviews the request
        if menu_view.message is not None:
            try:
                await menu_view.message.edit(
                    view=_build_loading_view(
                        "Thinking…",
                        "Reviewing your request to see if anything needs clarifying before drafting.",
                    )
                )
            except Exception:
                pass

        try:
            result, status_notice = await self._run_initial_turn(
                raw_input=raw_input,
                raw_text=raw_text,
                issue_type=issue_type,
                images=all_images,
                is_owner=menu_view.is_owner,
                author_id=menu_view.author_id,
                guild_id=menu_view.guild_id,
            )
        except AIQuotaReachedError as exc:
            from cogs.errors import build_quota_card

            quota_view = build_quota_card(exc)
            if menu_view.message is not None:
                try:
                    await menu_view.message.edit(view=quota_view)
                except Exception:
                    await interaction.followup.send(view=quota_view, ephemeral=True)
            else:
                await interaction.followup.send(view=quota_view, ephemeral=True)
            return
        except AIError as exc:
            from cogs.errors import build_ai_busy_card

            logger.warning("AI failed when starting issue from modal: %s", exc)
            if menu_view.message is not None:
                try:
                    await menu_view.message.edit(view=build_ai_busy_card())
                except Exception:
                    await interaction.followup.send(view=build_ai_busy_card(), ephemeral=True)
            else:
                await interaction.followup.send(view=build_ai_busy_card(), ephemeral=True)
            return

        session = IssueDraftSession(
            author_id=menu_view.author_id,
            author_name=menu_view.author_name,
            guild_id=menu_view.guild_id,
            guild_name=menu_view.guild_name,
            channel_id=menu_view.channel_id,
            is_owner=menu_view.is_owner,
            command_used=menu_view.command_used,
            raw_text=raw_text,
            draft=result.draft,
            issue_type=issue_type,
            stage="clarifying" if result.needs_clarification else "draft",
            understanding=result.understanding,
            questions=result.questions,
            images=all_images,
            status_notice=status_notice,
            message=menu_view.message,
        )

        view = IssueDraftView(self, session)
        if menu_view.message is not None:
            await menu_view.message.edit(view=view, attachments=view.files)
        else:
            sent = await interaction.followup.send(view=view, files=view.files, wait=True)
            session.message = sent
        self._register_draft(session)

    async def _handle_answers_modal(
        self,
        interaction: discord.Interaction,
        session: IssueDraftSession,
        qa_pairs: list[tuple[str, str]],
    ) -> None:
        if session.closed or session.busy or not qa_pairs:
            return

        try:
            await self._enforce_guild_ai_quota(session.guild_id, is_image=False)
        except AIQuotaReachedError as exc:
            from cogs.errors import build_quota_card

            await interaction.followup.send(view=build_quota_card(exc), ephemeral=True)
            return

        session.busy = True
        if session.message is not None:
            try:
                await session.message.edit(
                    view=_build_loading_view(
                        "Thinking…",
                        "Putting together your issue from your answers.",
                    ),
                    attachments=[],
                )
            except Exception:
                pass

        formatted_qa = "\n".join(f"Q: {q}\nA: {a}" for q, a in qa_pairs)
        session.conversation_turns.append(formatted_qa)
        next_count = session.refinement_count + 1
        must_finalize = (not session.is_owner) and next_count >= MAX_COMMUNITY_REFINEMENTS

        try:
            drafter = self._get_drafter()
            result = await drafter.process_turn(
                session.raw_text,
                issue_type=session.issue_type,
                images=session.images,
                conversation_turns=session.conversation_turns,
                current_draft=session.draft,
                force_draft=must_finalize,
                guild_settings=self._get_guild_settings(session.guild_id),
            )
            await self._record_guild_ai_usage(
                session.guild_id,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                is_image=False,
            )
            session.draft = result.draft
            session.understanding = result.understanding
            session.questions = result.questions
            session.refinement_count = next_count

            if result.needs_clarification and not must_finalize:
                session.stage = "clarifying"
                session.status_notice = None
            else:
                session.stage = "draft"
                session.status_notice = None
        except AIError as exc:
            logger.warning("Issue answer modal refinement failed: %s", exc)
            session.status_notice = f"Could not update right now ({exc}); please try again."
        except Exception as exc:
            logger.error("Unexpected error handling issue answer modal: %s", exc, exc_info=True)
            session.status_notice = "Unexpected error while updating — please try again."
        finally:
            session.busy = False

        if session.message is not None and not session.closed:
            updated = IssueDraftView(self, session)
            try:
                await session.message.edit(view=updated, attachments=updated.files)
            except Exception as exc:
                logger.warning("Failed to update issue card after answer modal: %s", exc)

    def _merge_session_images(self, session: IssueDraftSession, new_images: list[IssueImage]) -> None:
        if not new_images:
            return
        mockups = [img for img in session.images if img.source == "mockup"]
        attachments = ([img for img in session.images if img.source != "mockup"] + new_images)[:MAX_ISSUE_IMAGES]
        if mockups and len(attachments) < MAX_ISSUE_IMAGES:
            session.images = attachments + mockups[:1]
        else:
            session.images = attachments

    async def _handle_tweak_modal(
        self,
        interaction: discord.Interaction,
        session: IssueDraftSession,
        *,
        tweak_text: str,
        new_images: list[IssueImage],
    ) -> None:
        if session.closed or session.busy:
            return
        if not session.is_owner and session.refinement_count >= MAX_COMMUNITY_REFINEMENTS:
            await interaction.followup.send(
                f"{Emojis.WARNING} You've reached the {MAX_COMMUNITY_REFINEMENTS}-round refinement limit for this draft.",
                ephemeral=True,
            )
            return

        # Fast path: only attaching screenshots with no text edits needs no AI tokens
        if new_images and not tweak_text:
            self._merge_session_images(session, new_images)
            session.status_notice = f"Attached {len(new_images)} screenshot{'s' if len(new_images) != 1 else ''} to the draft."
            if session.message is not None and not session.closed:
                updated = IssueDraftView(self, session)
                await session.message.edit(view=updated, attachments=updated.files)
            return

        is_mockup = is_mockup_request(tweak_text)
        try:
            await self._enforce_guild_ai_quota(session.guild_id, is_image=is_mockup)
        except AIQuotaReachedError as exc:
            from cogs.errors import build_quota_card

            await interaction.followup.send(view=build_quota_card(exc), ephemeral=True)
            return

        session.busy = True
        if session.message is not None:
            try:
                await session.message.edit(
                    view=_build_loading_view(
                        "Generating mockup…" if is_mockup else "Updating draft…",
                        "Creating a visual mockup for your draft."
                        if is_mockup
                        else "Applying your tweaks to the issue draft.",
                    ),
                    attachments=[],
                )
            except Exception:
                pass

        try:
            self._merge_session_images(session, new_images)
            drafter = self._get_drafter()

            if is_mockup:
                mockup = await drafter.generate_mockup(session.draft)
                if mockup:
                    await self._record_guild_ai_usage(session.guild_id, is_image=True)
                    non_mockups = [img for img in session.images if img.source != "mockup"]
                    if len(non_mockups) >= MAX_ISSUE_IMAGES:
                        non_mockups = non_mockups[: MAX_ISSUE_IMAGES - 1]
                    session.images = non_mockups + [mockup]
                    session.refinement_count += 1
                    session.status_notice = "Attached an AI mockup — click Remove Mockup if you don't want it."
                else:
                    session.status_notice = "Could not generate a mockup right now."
            else:
                session.conversation_turns.append(tweak_text)
                result = await drafter.process_turn(
                    session.raw_text,
                    issue_type=session.issue_type,
                    images=session.images,
                    conversation_turns=session.conversation_turns,
                    current_draft=session.draft,
                    force_draft=True,
                    guild_settings=self._get_guild_settings(session.guild_id),
                )
                await self._record_guild_ai_usage(
                    session.guild_id,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    is_image=False,
                )
                session.draft = result.draft
                session.stage = "draft"
                session.questions = []
                session.refinement_count += 1
                session.status_notice = "Updated draft from your tweak."
        except AIError as exc:
            logger.warning("Issue tweak modal failed: %s", exc)
            session.status_notice = f"Could not update right now ({exc}); kept previous draft."
        except Exception as exc:
            logger.error("Unexpected error handling issue tweak modal: %s", exc, exc_info=True)
            session.status_notice = "Unexpected error while updating — kept previous draft."
        finally:
            session.busy = False

        if session.message is not None and not session.closed:
            updated = IssueDraftView(self, session)
            try:
                await session.message.edit(view=updated, attachments=updated.files)
            except Exception as exc:
                logger.warning("Failed to update issue card after tweak modal: %s", exc)

    async def _handle_owner_decision(
        self,
        interaction: discord.Interaction,
        pending_id: int,
        *,
        approve: bool,
    ) -> None:
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message(
                f"{Emojis.ERROR} Only the bot owner can review community issue submissions.",
                ephemeral=True,
            )
            return

        if pending_id in self._in_flight_approvals:
            await interaction.response.send_message(
                f"{Emojis.WARNING} This submission is already being processed.",
                ephemeral=True,
            )
            return

        row = await self.bot.db_manager.get_pending_issue(pending_id)
        if not row:
            await interaction.response.send_message(
                f"{Emojis.WARNING} Pending issue `#{pending_id}` was not found.",
                ephemeral=True,
            )
            return

        if row.get("status") != "pending":
            await interaction.response.send_message(
                f"{Emojis.WARNING} Submission `#{pending_id}` was already marked as **{row.get('status')}**.",
                ephemeral=True,
            )
            return

        if not approve:
            resolved = await self.bot.db_manager.resolve_pending_issue(
                pending_id,
                status="rejected",
                reviewed_by=interaction.user.id,
                clear_attachments=True,
            )
            if not resolved:
                await interaction.response.send_message(
                    f"{Emojis.WARNING} Submission `#{pending_id}` was already resolved.",
                    ephemeral=True,
                )
                return
            rejected_view = build_info_card(
                title=f"Submission Rejected (#{pending_id})",
                description=f"**{row['title']}**\nSubmitted by **{row['requester_name']}**.",
                footer="Not posted to GitHub",
            )
            await interaction.response.edit_message(view=rejected_view, attachments=[])
            return

        self._in_flight_approvals.add(pending_id)
        await interaction.response.defer()
        try:
            images = deserialize_issue_images(row.get("attachments_json"))
            asset_result = await self._upload_session_images(images)

            body = row["body"]
            if asset_result.uploaded:
                img_lines = "\n\n".join(
                    f"![{(a.caption or a.filename).replace('[', '').replace(']', '')}]({a.url})"
                    for a in asset_result.uploaded
                )
                if "\n\n---\n" in body:
                    head, tail = body.rsplit("\n\n---\n", 1)
                    body = f"{head}\n\n## Visuals & Attachments\n{img_lines}\n\n---\n{tail}"
                else:
                    body = f"{body}\n\n## Visuals & Attachments\n{img_lines}"

            try:
                labels = json.loads(row.get("labels_json") or "[]")
                if not isinstance(labels, list):
                    labels = [IDEA_LABEL, "community"]
            except Exception:
                labels = [IDEA_LABEL, "community"]

            issue = await create_github_issue(
                self.bot.web_client,
                title=row["title"],
                body=body,
                labels=labels,
            )

            await self.bot.db_manager.resolve_pending_issue(
                pending_id,
                status="approved",
                reviewed_by=interaction.user.id,
                github_issue_number=issue.number,
                github_issue_url=issue.url,
                clear_attachments=True,
            )

            open_btn = ui.Button(label="Open Issue", url=issue.url, style=discord.ButtonStyle.link)
            approved_view = build_confirmation_card(
                title=f"Approved & Filed (#{issue.number})",
                description=(
                    f"**{issue.title}**\n{issue.url}\n"
                    f"-# Originally submitted by **{row['requester_name']}** (request #{pending_id})"
                ),
                footer=_build_filed_footer(issue, asset_result),
                buttons=[open_btn],
            )
            await interaction.edit_original_response(view=approved_view, attachments=[])

            try:
                requester = self.bot.get_user(row["requester_id"]) or await self.bot.fetch_user(row["requester_id"])
                if requester is not None:
                    notify_view = build_confirmation_card(
                        title=f"Your Issue Was Approved (#{issue.number})",
                        description=f"**{issue.title}**\n{issue.url}",
                        footer=f"Repository: {IDEA_REPO}",
                        buttons=[ui.Button(label="Open Issue", url=issue.url, style=discord.ButtonStyle.link)],
                    )
                    await requester.send(view=notify_view)
            except Exception:
                pass
        except GitHubError as exc:
            from cogs.errors import build_github_error_card

            await interaction.followup.send(view=build_github_error_card(exc), ephemeral=True)
        except Exception as exc:
            from cogs.errors import build_unexpected_card

            incident_id = f"ERR-{uuid.uuid4().hex[:6].upper()}"
            logger.error("Owner issue approval error [%s]: %s", incident_id, exc, exc_info=exc)
            await interaction.followup.send(view=build_unexpected_card(incident_id), ephemeral=True)
        finally:
            self._in_flight_approvals.discard(pending_id)

    @commands.command(name="idea", aliases=["issue"])
    async def idea(self, ctx: Context, *, text: Optional[str] = None):
        """Opens a guided GitHub issue builder for spl1ce0/spl1ceAI (run bare or with a short description)."""
        is_owner = await self.bot.is_owner(ctx.author)
        if not is_owner:
            retry_after = self._check_community_cooldown(ctx.author.id)
            if retry_after is not None:
                raise commands.CommandOnCooldown(
                    commands.Cooldown(1, COMMUNITY_COOLDOWN_SECONDS),
                    retry_after,
                    commands.BucketType.user,
                )

        # Collect image attachments & optional replied-to message context
        images: list[IssueImage] = []
        reply_context = ""
        trigger_msg = getattr(ctx, "message", None)
        images.extend(await _collect_message_images(trigger_msg, remaining_slots=MAX_ISSUE_IMAGES))

        ref = getattr(trigger_msg, "reference", None)
        if ref is not None:
            ref_msg = getattr(ref, "resolved", None)
            if ref_msg is None and getattr(ref, "message_id", None) and getattr(ctx, "channel", None):
                try:
                    ref_msg = await ctx.channel.fetch_message(ref.message_id)
                except Exception:
                    ref_msg = None
            if isinstance(ref_msg, discord.Message):
                reply_context = (ref_msg.content or "").strip()
                remaining = MAX_ISSUE_IMAGES - len(images)
                if remaining > 0:
                    images.extend(await _collect_message_images(ref_msg, remaining_slots=remaining))

        cleaned = (text or "").strip()
        command_used = getattr(ctx, "invoked_with", None) or "idea"
        author_name = getattr(ctx.author, "display_name", None) or str(ctx.author)
        guild_id = ctx.guild.id if getattr(ctx, "guild", None) else None
        guild_name = ctx.guild.name if getattr(ctx, "guild", None) else None
        channel_id = ctx.channel.id if getattr(ctx, "channel", None) else 0

        # Stage 1: bare !issue / !idea opens the clean starter menu
        if not cleaned:
            menu_view = IssueMenuView(
                self,
                author_id=ctx.author.id,
                author_name=author_name,
                guild_id=guild_id,
                guild_name=guild_name,
                channel_id=channel_id,
                is_owner=is_owner,
                command_used=command_used,
                initial_images=images,
                reply_context=reply_context,
            )
            sent_menu = await ctx.reply(view=menu_view)
            menu_view.message = sent_menu
            return

        if not is_owner:
            self._set_community_cooldown(ctx.author.id)

        raw_input = (
            f"{cleaned}\n\nReferenced message context:\n{reply_context}"
            if reply_context
            else cleaned
        )

        async with ctx.typing():
            result, status_notice = await self._run_initial_turn(
                raw_input=raw_input,
                raw_text=cleaned,
                issue_type="idea",
                images=images,
                is_owner=is_owner,
                author_id=ctx.author.id,
                guild_id=guild_id,
            )

        session = IssueDraftSession(
            author_id=ctx.author.id,
            author_name=author_name,
            guild_id=guild_id,
            guild_name=guild_name,
            channel_id=channel_id,
            is_owner=is_owner,
            command_used=command_used,
            raw_text=cleaned,
            draft=result.draft,
            issue_type="idea",
            stage="clarifying" if result.needs_clarification else "draft",
            understanding=result.understanding,
            questions=result.questions,
            images=images,
            status_notice=status_notice,
        )

        view = IssueDraftView(self, session)
        if view.files:
            sent = await ctx.reply(view=view, files=view.files)
        else:
            sent = await ctx.reply(view=view)
        session.message = sent
        self._register_draft(session)

    @commands.Cog.listener("on_message")
    async def on_draft_reply(self, message: discord.Message) -> None:
        """Handles user replies to an active clarify or draft card."""
        if message.author.bot:
            return
        ref = getattr(message, "reference", None)
        if not ref or not getattr(ref, "message_id", None):
            return

        session = self._active_drafts.get(ref.message_id)
        if session is None or session.closed:
            return
        if message.author.id != session.author_id:
            return
        if getattr(message.channel, "id", None) != session.channel_id:
            return
        if session.busy:
            return

        if not session.is_owner and session.refinement_count >= MAX_COMMUNITY_REFINEMENTS:
            try:
                await message.reply(
                    f"{Emojis.WARNING} You've reached the {MAX_COMMUNITY_REFINEMENTS}-reply limit for this draft. "
                    "Click **Submit for Review** or **Cancel** on the card above.",
                    mention_author=False,
                )
            except Exception:
                pass
            return

        reply_text = (message.content or "").strip()
        remaining_slots = MAX_ISSUE_IMAGES - len([img for img in session.images if img.source != "mockup"])
        new_images = await _collect_message_images(message, remaining_slots=max(0, remaining_slots))

        if not reply_text and not new_images:
            return

        session.busy = True
        try:
            await message.add_reaction("🔄")
        except Exception:
            pass

        try:
            if new_images:
                mockups = [img for img in session.images if img.source == "mockup"]
                attachments = [img for img in session.images if img.source != "mockup"] + new_images
                attachments = attachments[:MAX_ISSUE_IMAGES]
                if mockups and len(attachments) < MAX_ISSUE_IMAGES:
                    session.images = attachments + mockups[:1]
                else:
                    session.images = attachments

            drafter = self._get_drafter()

            # On-demand AI mockup generation when explicitly requested in a reply
            if session.stage == "draft" and is_mockup_request(reply_text):
                await self._enforce_guild_ai_quota(session.guild_id, is_image=True)
                mockup = await drafter.generate_mockup(session.draft)
                if mockup:
                    await self._record_guild_ai_usage(session.guild_id, is_image=True)
                    non_mockups = [img for img in session.images if img.source != "mockup"]
                    if len(non_mockups) >= MAX_ISSUE_IMAGES:
                        non_mockups = non_mockups[: MAX_ISSUE_IMAGES - 1]
                    session.images = non_mockups + [mockup]
                    session.refinement_count += 1
                    session.status_notice = "Attached an AI mockup — click Remove Mockup if you don't want it."
                else:
                    session.status_notice = "Could not generate a mockup right now."
            else:
                await self._enforce_guild_ai_quota(session.guild_id, is_image=False)
                if reply_text:
                    session.conversation_turns.append(reply_text)
                elif new_images:
                    session.conversation_turns.append(
                        f"Attached {len(new_images)} screenshot(s): "
                        + ", ".join(img.filename for img in new_images)
                    )

                next_count = session.refinement_count + 1
                must_finalize = (
                    session.stage == "draft"
                    or (not session.is_owner and next_count >= MAX_COMMUNITY_REFINEMENTS)
                )

                result = await drafter.process_turn(
                    session.raw_text,
                    issue_type=session.issue_type,
                    images=session.images,
                    conversation_turns=session.conversation_turns,
                    current_draft=session.draft,
                    force_draft=must_finalize,
                    guild_settings=self._get_guild_settings(session.guild_id),
                )
                await self._record_guild_ai_usage(
                    session.guild_id,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    is_image=False,
                )
                session.draft = result.draft
                session.understanding = result.understanding
                session.questions = result.questions
                session.refinement_count = next_count

                if result.needs_clarification and not must_finalize:
                    session.stage = "clarifying"
                    session.status_notice = None
                else:
                    session.stage = "draft"
                    session.status_notice = (
                        "Updated draft from your reply."
                        if must_finalize
                        else None
                    )
        except AIQuotaReachedError as exc:
            from cogs.errors import build_quota_card

            try:
                await message.reply(view=build_quota_card(exc), mention_author=False)
            except Exception:
                pass
            session.status_notice = "Server AI quota reached — kept previous draft."
        except AIError as exc:
            logger.warning("Issue draft reply handling failed: %s", exc)
            session.status_notice = f"Could not update right now ({exc}); kept previous state."
        except Exception as exc:
            logger.error("Unexpected error handling issue draft reply: %s", exc, exc_info=True)
            session.status_notice = "Unexpected error while updating — kept previous state."
        finally:
            session.busy = False
            try:
                await message.remove_reaction("🔄", self.bot.user)
            except Exception:
                pass

        if session.message is not None and not session.closed:
            updated_view = IssueDraftView(self, session)
            try:
                await session.message.edit(view=updated_view, attachments=updated_view.files)
            except Exception as exc:
                logger.warning("Failed to update issue card after reply: %s", exc)


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(ApprovePendingIssueButton, RejectPendingIssueButton)
    await bot.add_cog(Issues(bot))
