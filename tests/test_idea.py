import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import asqlite
import discord
from discord import app_commands
from discord.ext import commands

from cogs.errors import ErrorCardView, ErrorHandler
from cogs.help import HelpView, get_command_permissions
from cogs.issues import (
    ApprovePendingIssueButton,
    IssueApprovalView,
    IssueDraftSession,
    IssueDraftView,
    Issues,
    MAX_COMMUNITY_REFINEMENTS,
    RejectPendingIssueButton,
)
from cogs.utils.cards import NotificationCardView
from cogs.utils.db import DatabaseManager
from cogs.utils.exceptions import AIServiceUnavailableError, GitHubAPIError, GitHubConfigError
from cogs.utils.github import (
    GITHUB_API_BASE,
    IDEA_LABEL,
    IDEA_REPO,
    ISSUE_ASSETS_BRANCH,
    UploadedAsset,
    build_idea_body,
    build_idea_title,
    create_github_issue,
    create_idea_issue,
    upload_issue_assets,
)
from cogs.utils.issue_drafter import (
    IssueDraft,
    IssueDrafter,
    IssueImage,
    deserialize_issue_images,
    parse_draft_json,
    render_github_issue_markdown,
    serialize_issue_images,
)


class FakeResponse:
    """Async context manager mocking an aiohttp.ClientResponse."""

    def __init__(self, status: int, json_data=None, text_data: str = "", headers=None):
        self.status = status
        self._json_data = json_data
        self._text_data = text_data
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data

    async def text(self):
        return self._text_data


class FakeSession:
    """Mock aiohttp.ClientSession recording GET/POST/PUT calls and returning queued responses."""

    def __init__(self, get_responses=None, post_responses=None, put_responses=None):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.put_responses = list(put_responses or [])
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        resp = self.get_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        resp = self.post_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        resp = self.put_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


class _DummyTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _extract_view_text(view: discord.ui.LayoutView) -> str:
    """Collects all TextDisplay content from a Components V2 LayoutView."""
    parts = []
    for item in view.children:
        if isinstance(item, discord.ui.Container):
            for child in item.children:
                if isinstance(child, discord.ui.TextDisplay):
                    parts.append(child.content)
    return "\n".join(parts)


def _extract_view_button_labels(view: discord.ui.LayoutView) -> list[str]:
    """Collects all button labels from ActionRows inside a Components V2 LayoutView."""
    labels = []
    for item in view.children:
        if isinstance(item, discord.ui.Container):
            for child in item.children:
                if isinstance(child, discord.ui.ActionRow):
                    for btn in child.children:
                        label = getattr(btn, "label", None)
                        if label is None and hasattr(btn, "item"):
                            label = getattr(btn.item, "label", None)
                        if label:
                            labels.append(label)
    return labels


class TestIdeaFormatting(unittest.TestCase):
    def test_short_title_preserved(self):
        self.assertEqual(build_idea_title("Add music queue command"), "Add music queue command")

    def test_multiline_title_collapsed_and_body_preserved(self):
        raw = "  Add slash command\nwith details on line two  "
        self.assertEqual(build_idea_title(raw), "Add slash command with details on line two")
        body = build_idea_body(raw)
        self.assertTrue(body.startswith("Add slash command\nwith details on line two"))
        self.assertIn("!idea", body)

    def test_long_title_trimmed_cleanly(self):
        raw = (
            "Add a rich daily digest summary command that aggregates server activity, "
            "highlights popular threads, and posts a neat recap every morning"
        )
        title = build_idea_title(raw)
        self.assertLessEqual(len(title), 80)
        self.assertTrue(title.endswith("…"))
        self.assertNotIn("  ", title)

    def test_unbroken_long_token_trimmed_to_80(self):
        raw = "x" * 120
        title = build_idea_title(raw)
        self.assertEqual(len(title), 80)
        self.assertTrue(title.endswith("…"))


class TestGitHubIssueCreation(unittest.IsolatedAsyncioTestCase):
    async def test_missing_token_raises_config_error(self):
        session = FakeSession()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GitHubConfigError) as ctx:
                await create_idea_issue(session, "Add dark mode")
        self.assertIn("GITHUB_TOKEN", str(ctx.exception))
        self.assertEqual(session.calls, [])

    async def test_creates_issue_when_label_exists(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/42"
        session = FakeSession(
            get_responses=[FakeResponse(200, {"name": IDEA_LABEL})],
            post_responses=[
                FakeResponse(
                    201,
                    {
                        "number": 42,
                        "title": "Add reminder command",
                        "html_url": issue_url,
                    },
                )
            ],
        )

        issue = await create_idea_issue(session, "Add reminder command", token="ghp_test_token")

        self.assertEqual(issue.number, 42)
        self.assertEqual(issue.url, issue_url)
        self.assertTrue(issue.labeled)

        self.assertEqual(len(session.calls), 2)
        method_get, url_get, kwargs_get = session.calls[0]
        self.assertEqual(method_get, "GET")
        self.assertEqual(url_get, f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/labels/{IDEA_LABEL}")
        self.assertEqual(kwargs_get["headers"]["Authorization"], "Bearer ghp_test_token")

        method_post, url_post, kwargs_post = session.calls[1]
        self.assertEqual(method_post, "POST")
        self.assertEqual(url_post, f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/issues")
        self.assertEqual(kwargs_post["json"]["labels"], [IDEA_LABEL])
        self.assertEqual(kwargs_post["json"]["title"], "Add reminder command")
        self.assertIn("Add reminder command", kwargs_post["json"]["body"])
        self.assertIn("!idea", kwargs_post["json"]["body"])

    async def test_creates_missing_label_then_files_issue(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/43"
        session = FakeSession(
            get_responses=[FakeResponse(404, {"message": "Not Found"})],
            post_responses=[
                FakeResponse(201, {"name": IDEA_LABEL}),
                FakeResponse(201, {"number": 43, "title": "New idea", "html_url": issue_url}),
            ],
        )

        issue = await create_idea_issue(session, "New idea", token="ghp_test_token")

        self.assertEqual(issue.url, issue_url)
        self.assertTrue(issue.labeled)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[1][1], f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/labels")
        self.assertEqual(session.calls[1][2]["json"]["name"], IDEA_LABEL)
        self.assertEqual(session.calls[2][1], f"{GITHUB_API_BASE}/repos/{IDEA_REPO}/issues")
        self.assertEqual(session.calls[2][2]["json"]["labels"], [IDEA_LABEL])

    async def test_create_github_issue_multiple_labels(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/50"
        session = FakeSession(
            get_responses=[
                FakeResponse(200, {"name": "idea"}),
                FakeResponse(200, {"name": "games"}),
            ],
            post_responses=[
                FakeResponse(201, {"number": 50, "title": "Leaderboard", "html_url": issue_url}),
            ],
        )

        issue = await create_github_issue(
            session,
            title="Leaderboard",
            body="## Summary\nAdd leaderboard",
            labels=["idea", "games", "idea"],
            token="ghp_test_token",
        )
        self.assertEqual(issue.labels, ("idea", "games"))
        self.assertEqual(session.calls[2][2]["json"]["labels"], ["idea", "games"])

    async def test_gracefully_handles_label_creation_failure(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/44"
        session = FakeSession(
            get_responses=[FakeResponse(404, {"message": "Not Found"})],
            post_responses=[
                FakeResponse(403, {"message": "Resource not accessible by personal access token"}),
                FakeResponse(201, {"number": 44, "title": "Fallback idea", "html_url": issue_url}),
            ],
        )

        issue = await create_idea_issue(session, "Fallback idea", token="ghp_test_token")

        self.assertEqual(issue.url, issue_url)
        self.assertFalse(issue.labeled)
        self.assertNotIn("labels", session.calls[2][2]["json"])

    async def test_retries_without_label_on_422_label_validation_error(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/45"
        session = FakeSession(
            get_responses=[FakeResponse(200, {"name": IDEA_LABEL})],
            post_responses=[
                FakeResponse(
                    422,
                    {"message": "Validation Failed", "errors": [{"field": "labels", "code": "invalid"}]},
                ),
                FakeResponse(201, {"number": 45, "title": "Retry idea", "html_url": issue_url}),
            ],
        )

        issue = await create_idea_issue(session, "Retry idea", token="ghp_test_token")

        self.assertEqual(issue.url, issue_url)
        self.assertFalse(issue.labeled)
        self.assertEqual(session.calls[1][2]["json"]["labels"], [IDEA_LABEL])
        self.assertNotIn("labels", session.calls[2][2]["json"])

    async def test_invalid_token_raises_config_error(self):
        session = FakeSession(get_responses=[FakeResponse(401, {"message": "Bad credentials"})])
        with self.assertRaises(GitHubConfigError) as ctx:
            await create_idea_issue(session, "Some idea", token="bad_token")
        self.assertIn("401", str(ctx.exception))

    async def test_forbidden_issue_creation_raises_config_error(self):
        session = FakeSession(
            get_responses=[FakeResponse(200, {"name": IDEA_LABEL})],
            post_responses=[FakeResponse(403, {"message": "Resource not accessible by personal access token"})],
        )
        with self.assertRaises(GitHubConfigError) as ctx:
            await create_idea_issue(session, "Some idea", token="limited_token")
        self.assertIn("403", str(ctx.exception))

    async def test_api_server_error_raises_api_error(self):
        session = FakeSession(
            get_responses=[FakeResponse(200, {"name": IDEA_LABEL})],
            post_responses=[FakeResponse(502, text_data="Bad Gateway")],
        )
        with self.assertRaises(GitHubAPIError) as ctx:
            await create_idea_issue(session, "Some idea", token="ghp_test_token")
        self.assertEqual(ctx.exception.status, 502)

    async def test_network_timeout_raises_api_error(self):
        session = FakeSession(get_responses=[asyncio.TimeoutError("timed out")])
        with self.assertRaises(GitHubAPIError):
            await create_idea_issue(session, "Some idea", token="ghp_test_token")

    async def test_aiohttp_client_error_raises_api_error(self):
        session = FakeSession(get_responses=[aiohttp.ClientError("connection reset")])
        with self.assertRaises(GitHubAPIError):
            await create_idea_issue(session, "Some idea", token="ghp_test_token")

    async def test_upload_issue_assets_creates_orphan_branch_then_uses_contents_api(self):
        session = FakeSession(
            get_responses=[FakeResponse(404, {"message": "Not Found"})],
            post_responses=[
                FakeResponse(201, {"sha": "blob_sha_1"}),
                FakeResponse(201, {"sha": "tree_sha_1"}),
                FakeResponse(201, {"sha": "commit_sha_1"}),
                FakeResponse(201, {"ref": f"refs/heads/{ISSUE_ASSETS_BRANCH}"}),
            ],
            put_responses=[FakeResponse(201, {"content": {"path": "assets/second.png"}})],
        )

        result = await upload_issue_assets(
            session,
            [
                {"filename": "first.png", "data": b"\x89PNGfirst", "caption": "Bug screenshot"},
                {"filename": "second.png", "data": b"\x89PNGsecond", "caption": "AI mockup"},
            ],
            token="ghp_test_token",
        )

        self.assertEqual(len(result.uploaded), 2)
        self.assertEqual(result.failed_count, 0)
        self.assertFalse(result.missing_contents_permission)
        self.assertTrue(result.uploaded[0].url.startswith(f"https://raw.githubusercontent.com/{IDEA_REPO}/{ISSUE_ASSETS_BRANCH}/assets/"))
        self.assertTrue(result.uploaded[1].url.endswith("-second.png"))

        # Verify orphan commit had no parents
        commit_call = [c for c in session.calls if c[1].endswith("/git/commits")][0]
        self.assertEqual(commit_call[2]["json"]["parents"], [])
        # Second upload used PUT /contents/
        put_calls = [c for c in session.calls if c[0] == "PUT"]
        self.assertEqual(len(put_calls), 1)
        self.assertEqual(put_calls[0][2]["json"]["branch"], ISSUE_ASSETS_BRANCH)

    async def test_upload_issue_assets_handles_missing_contents_permission_403(self):
        session = FakeSession(
            get_responses=[FakeResponse(200, {"ref": f"refs/heads/{ISSUE_ASSETS_BRANCH}"})],
            put_responses=[FakeResponse(403, {"message": "Resource not accessible by personal access token"})],
        )

        result = await upload_issue_assets(
            session,
            [{"filename": "shot.png", "data": b"\x89PNGdata", "caption": "Shot"}],
            token="ghp_test_token",
        )

        self.assertEqual(result.uploaded, ())
        self.assertEqual(result.failed_count, 1)
        self.assertTrue(result.missing_contents_permission)


class TestIssueDrafter(unittest.IsolatedAsyncioTestCase):
    def test_parse_draft_json_strips_fences_filters_labels_and_validates_mermaid(self):
        raw_llm = """```json
        {
          "title": "Add Blackjack Leaderboard Command",
          "summary": "Show top 10 Blackjack winners.",
          "details": "Toggle global vs server rankings.",
          "acceptance_criteria": ["Global and per-server toggle", "Top 10 players"],
          "likely_areas": ["cogs/games/cog.py", "cogs/utils/db.py"],
          "labels": ["enhancement", "games", "nonexistent_label", "community"],
          "questions": ["Rank by net profit or total won?", "Standalone command?"],
          "mermaid_diagram": "```mermaid\\nflowchart LR\\nA[Command] --> B[Card]\\n```",
          "mockup_prompt": "Dark Discord leaderboard card"
        }
        ```"""
        draft = parse_draft_json(raw_llm, fallback_text="add blackjack leaderboard")

        self.assertEqual(draft.title, "Add Blackjack Leaderboard Command")
        self.assertEqual(draft.labels, ["idea", "enhancement", "games"])
        self.assertEqual(len(draft.questions), 2)
        self.assertEqual(draft.mermaid_diagram, "flowchart LR\nA[Command] --> B[Card]")
        self.assertTrue(draft.include_mermaid)
        self.assertEqual(draft.mockup_prompt, "Dark Discord leaderboard card")

    def test_parse_draft_json_falls_back_cleanly_on_non_json(self):
        draft = parse_draft_json("Just a plain sentence", fallback_text="Fix broken quote font")
        self.assertEqual(draft.title, "Fix broken quote font")
        self.assertEqual(draft.summary, "Just a plain sentence")
        self.assertEqual(draft.labels, [IDEA_LABEL])

    def test_render_github_issue_markdown_owner_and_community(self):
        draft = IssueDraft(
            title="Add Leaderboard",
            summary="Show top players.",
            details="Supports Global and Server views.",
            acceptance_criteria=["Show top 10", "Toggle sort order"],
            likely_areas=["cogs/games/cog.py"],
            labels=["idea", "games"],
            mermaid_diagram="flowchart LR\nA --> B",
            include_mermaid=True,
        )
        assets = [
            UploadedAsset(
                filename="ui.png",
                caption="Mockup",
                path="assets/2026-12/abc-ui.png",
                url="https://raw.githubusercontent.com/spl1ce0/spl1ceAI/issue-assets/assets/2026-12/abc-ui.png",
            )
        ]

        owner_md = render_github_issue_markdown(
            draft,
            command_used="issue",
            is_owner=True,
            uploaded_assets=assets,
        )
        self.assertIn("## Summary", owner_md)
        self.assertIn("- [ ] Show top 10", owner_md)
        self.assertIn("```mermaid\nflowchart LR\nA --> B\n```", owner_md)
        self.assertIn("![Mockup](https://raw.githubusercontent.com/", owner_md)
        self.assertIn("_Filed from Discord via `!issue`_", owner_md)

        community_md = render_github_issue_markdown(
            draft,
            command_used="idea",
            requester_name="Alex",
            guild_name="Test Server",
            is_owner=False,
            include_mermaid=False,
        )
        self.assertNotIn("```mermaid", community_md)
        self.assertIn("Alex", community_md)
        self.assertIn("Test Server", community_md)
        self.assertIn("approved by owner", community_md)

    def test_serialize_and_deserialize_issue_images_roundtrip(self):
        imgs = [
            IssueImage(filename="shot.png", mime_type="image/png", data=b"\x89PNG123", source="attachment", caption="Bug"),
            IssueImage(filename="mock.png", mime_type="image/png", data=b"\x89PNG456", source="mockup", caption="Mock"),
        ]
        raw = serialize_issue_images(imgs)
        restored = deserialize_issue_images(raw)
        self.assertEqual(len(restored), 2)
        self.assertEqual(restored[0].data, b"\x89PNG123")
        self.assertEqual(restored[1].source, "mockup")

    async def test_drafter_passes_vision_images_and_generate_mockup(self):
        mock_manager = MagicMock()
        mock_manager.execute = AsyncMock(
            return_value=MagicMock(
                text=json.dumps(
                    {
                        "title": "Fix quote card padding",
                        "summary": "Increase bottom margin on quote cards.",
                        "details": "Text clips on long quotes.",
                        "acceptance_criteria": ["No text clipping"],
                        "likely_areas": ["cogs/utils/quote_card.py"],
                        "labels": ["bug", "ui"],
                        "questions": [],
                        "mermaid_diagram": None,
                        "mockup_prompt": "Quote card with padded footer",
                    }
                )
            )
        )
        fake_model = MagicMock()
        fake_model._generate_image = AsyncMock(return_value=(b"\x89PNGmockup", "ai_mockup.png"))
        mock_manager.pipeline = ["gemini-3.8-flash"]
        mock_manager.models = {"gemini-3.8-flash": fake_model}

        drafter = IssueDrafter(mock_manager)
        screenshot = IssueImage(filename="clip.png", mime_type="image/png", data=b"\x89PNGclip")
        draft = await drafter.draft_issue("quote text gets clipped", images=[screenshot])

        self.assertEqual(draft.title, "Fix quote card padding")
        self.assertEqual(draft.labels, ["bug", "ui"])
        passed_contents = mock_manager.execute.call_args.kwargs["contents"]
        self.assertEqual(len(passed_contents), 2)
        self.assertEqual(passed_contents[1]["mime_type"], "image/png")
        self.assertEqual(passed_contents[1]["data"], b"\x89PNGclip")

        mockup = await drafter.generate_mockup(draft)
        self.assertIsNotNone(mockup)
        self.assertEqual(mockup.source, "mockup")
        self.assertEqual(mockup.data, b"\x89PNGmockup")


class TestIssuesCogFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_issues.db")
        self.conn = await asqlite.connect(self.db_path)
        self.db_manager = DatabaseManager(self.conn)
        await self.db_manager.initialize()

    async def asyncTearDown(self):
        await self.conn.close()
        self._tmpdir.cleanup()

    def _make_bot_and_ctx(
        self,
        *,
        is_owner: bool,
        web_client=None,
        user_id: int = 123456789,
        model_manager=None,
        attachments=None,
    ):
        bot = MagicMock()
        bot.is_owner = AsyncMock(return_value=is_owner)
        bot.web_client = web_client or FakeSession()
        bot.db_manager = self.db_manager
        bot.user = MagicMock(id=999000)
        bot.tree = MagicMock()

        ai_cog = MagicMock()
        ai_cog.model_manager = model_manager or MagicMock()
        bot.get_cog = MagicMock(side_effect=lambda name: ai_cog if name == "AI" else None)

        ctx = MagicMock()
        ctx.bot = bot
        ctx.author = MagicMock(id=user_id, display_name="Marcelo" if is_owner else "Alex")
        ctx.guild = MagicMock(id=55555)
        ctx.guild.name = "Spl1ce Hangout"
        ctx.channel = MagicMock(id=77777)
        ctx.invoked_with = "issue"
        ctx.typing = MagicMock(return_value=_DummyTyping())
        ctx.message = MagicMock(attachments=list(attachments or []), reference=None)

        sent_msg = MagicMock(id=888001)
        sent_msg.edit = AsyncMock()
        ctx.reply = AsyncMock(return_value=sent_msg)
        return bot, ctx, sent_msg

    async def test_idea_and_issue_are_prefix_only_and_listed_in_tools_help(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        cog = Issues(bot)
        await bot.add_cog(cog)

        prefix_cmd = bot.get_command("idea")
        alias_cmd = bot.get_command("issue")
        self.assertIsNotNone(prefix_cmd)
        self.assertIs(alias_cmd, prefix_cmd)
        self.assertIn("issue", prefix_cmd.aliases)
        self.assertIsInstance(prefix_cmd, commands.Command)
        self.assertNotIsInstance(prefix_cmd, commands.HybridCommand)
        self.assertIsNone(getattr(prefix_cmd, "app_command", None))
        self.assertIsNone(bot.tree.get_command("idea"))
        self.assertIsNone(bot.tree.get_command("issue"))
        self.assertEqual(get_command_permissions(cog.idea), "Public (Available to everyone)")

        help_view = HelpView(bot, MagicMock(id=123456789))
        found_cmd, category = help_view.find_command("issue")
        self.assertIs(found_cmd, cog.idea)
        self.assertEqual(category, "tools")

    async def test_owner_blank_text_gets_warning(self):
        session = FakeSession()
        bot, ctx, _ = self._make_bot_and_ctx(is_owner=True, web_client=session)
        cog = Issues(bot)

        await cog.idea.callback(cog, ctx, text="   \n\t  ")

        ctx.reply.assert_awaited_once()
        self.assertEqual(session.calls, [])

    async def test_owner_interactive_draft_refine_mockup_and_post(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/99"
        gh_session = FakeSession(
            get_responses=[
                FakeResponse(200, {"ref": f"refs/heads/{ISSUE_ASSETS_BRANCH}"}),
                FakeResponse(200, {"name": "idea"}),
                FakeResponse(200, {"name": "games"}),
            ],
            put_responses=[
                FakeResponse(201, {"content": {"path": "assets/s.png"}}),
                FakeResponse(201, {"content": {"path": "assets/m.png"}}),
            ],
            post_responses=[
                FakeResponse(201, {"number": 99, "title": "Add Blackjack Leaderboard", "html_url": issue_url}),
            ],
        )

        initial_draft_json = json.dumps(
            {
                "title": "Add Blackjack Leaderboard",
                "summary": "Show top Blackjack winners.",
                "details": "Display top winners.",
                "acceptance_criteria": ["Show top 10"],
                "likely_areas": ["cogs/games/cog.py"],
                "labels": ["idea", "games"],
                "questions": ["Global or per-server?"],
                "mermaid_diagram": "flowchart LR\nA --> B",
                "mockup_prompt": "Discord leaderboard card",
            }
        )
        refined_draft_json = json.dumps(
            {
                "title": "Add Blackjack Leaderboard",
                "summary": "Show top 10 Blackjack winners globally and per-server.",
                "details": "Toggle Global vs Server.",
                "acceptance_criteria": ["Show top 10", "Global and server toggle"],
                "likely_areas": ["cogs/games/cog.py", "cogs/utils/db.py"],
                "labels": ["idea", "games"],
                "questions": [],
                "mermaid_diagram": "flowchart LR\nA --> B",
                "mockup_prompt": "Discord leaderboard card",
            }
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(
            side_effect=[MagicMock(text=initial_draft_json), MagicMock(text=refined_draft_json)]
        )
        fake_model = MagicMock()
        fake_model._generate_image = AsyncMock(return_value=(b"\x89PNGmockup", "ai_mockup.png"))
        model_manager.pipeline = ["gemini-3.8-flash"]
        model_manager.models = {"gemini-3.8-flash": fake_model}

        att = MagicMock()
        att.filename = "bug.png"
        att.content_type = "image/png"
        att.size = 128
        att.read = AsyncMock(return_value=b"\x89PNGscreenshot")

        bot, ctx, sent_msg = self._make_bot_and_ctx(
            is_owner=True,
            web_client=gh_session,
            model_manager=model_manager,
            attachments=[att],
        )
        cog = Issues(bot)

        # 1. Start draft
        await cog.idea.callback(cog, ctx, text="add blackjack leaderboard")
        ctx.reply.assert_awaited_once()
        draft_view = ctx.reply.call_args.kwargs["view"]
        self.assertIsInstance(draft_view, IssueDraftView)
        labels = _extract_view_button_labels(draft_view)
        self.assertIn("Post Issue", labels)
        self.assertIn("Post As-Is", labels)
        self.assertIn("Generate Mockup", labels)
        self.assertIn("Hide Diagram", labels)
        self.assertIn("Cancel", labels)

        # 2. Reply to refine draft
        reply_msg = MagicMock()
        reply_msg.author = ctx.author
        reply_msg.author.bot = False
        reply_msg.channel = ctx.channel
        reply_msg.content = "Global and per-server toggle"
        reply_msg.attachments = []
        reply_msg.reference = MagicMock(message_id=sent_msg.id)
        reply_msg.add_reaction = AsyncMock()
        reply_msg.remove_reaction = AsyncMock()

        await cog.on_draft_reply(reply_msg)
        sent_msg.edit.assert_awaited_once()
        self.assertEqual(draft_view.session.refinement_count, 1)
        self.assertEqual(draft_view.session.draft.questions, [])

        # 3. Generate AI mockup
        mockup_interaction = MagicMock()
        mockup_interaction.user = ctx.author
        mockup_interaction.response = MagicMock(defer=AsyncMock())
        mockup_interaction.edit_original_response = AsyncMock()
        await draft_view._on_toggle_mockup(mockup_interaction)
        self.assertTrue(draft_view.session.has_mockup)
        self.assertEqual(len(draft_view.session.images), 2)

        # 4. Post issue to GitHub
        submit_interaction = MagicMock()
        submit_interaction.user = ctx.author
        submit_interaction.response = MagicMock(defer=AsyncMock())
        submit_interaction.edit_original_response = AsyncMock()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}):
            await draft_view._on_submit(submit_interaction)

        submit_interaction.edit_original_response.assert_awaited_once()
        done_view = submit_interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIsInstance(done_view, NotificationCardView)
        self.assertIn(issue_url, _extract_view_text(done_view))
        self.assertNotIn(sent_msg.id, cog._active_drafts)

        # Verify GitHub issue body includes both uploaded images and Mermaid block
        post_issue_call = [c for c in gh_session.calls if c[0] == "POST" and c[1].endswith("/issues")][0]
        posted_body = post_issue_call[2]["json"]["body"]
        self.assertIn("## Visuals & Attachments", posted_body)
        self.assertIn("```mermaid", posted_body)
        self.assertIn("https://raw.githubusercontent.com/", posted_body)

    async def test_owner_post_as_is_and_ai_outage_fallback(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/101"
        gh_session = FakeSession(
            get_responses=[FakeResponse(200, {"name": IDEA_LABEL})],
            post_responses=[FakeResponse(201, {"number": 101, "title": "Raw quick note", "html_url": issue_url})],
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(side_effect=AIServiceUnavailableError("Gemini down"))

        bot, ctx, _ = self._make_bot_and_ctx(
            is_owner=True,
            web_client=gh_session,
            model_manager=model_manager,
        )
        cog = Issues(bot)

        # AI failure gracefully falls back to raw draft for owner
        await cog.idea.callback(cog, ctx, text="Raw quick note")
        draft_view = ctx.reply.call_args.kwargs["view"]
        self.assertFalse(draft_view.session.draft.ai_generated)
        self.assertIn("temporarily unavailable", draft_view.session.status_notice)

        interaction = MagicMock()
        interaction.user = ctx.author
        interaction.response = MagicMock(defer=AsyncMock())
        interaction.edit_original_response = AsyncMock()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}):
            await draft_view._on_post_raw(interaction)

        done_view = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIsInstance(done_view, NotificationCardView)
        self.assertIn(issue_url, _extract_view_text(done_view))

    async def test_community_user_cooldown_dm_approval_and_rejection_flow(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/102"
        gh_session = FakeSession(
            get_responses=[
                FakeResponse(200, {"ref": f"refs/heads/{ISSUE_ASSETS_BRANCH}"}),
                FakeResponse(200, {"name": "idea"}),
                FakeResponse(200, {"name": "community"}),
            ],
            put_responses=[FakeResponse(201, {"content": {"path": "assets/c.png"}})],
            post_responses=[
                FakeResponse(201, {"number": 102, "title": "Community Feature", "html_url": issue_url}),
            ],
        )

        draft_json = json.dumps(
            {
                "title": "Community Feature",
                "summary": "Community requested feature.",
                "details": "Helpful details.",
                "acceptance_criteria": ["Works well"],
                "likely_areas": ["cogs/tools.py"],
                "labels": ["idea"],
                "questions": ["Any preference?"],
                "mermaid_diagram": None,
                "mockup_prompt": None,
            }
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(return_value=MagicMock(text=draft_json))

        att = MagicMock()
        att.filename = "example.png"
        att.content_type = "image/png"
        att.size = 64
        att.read = AsyncMock(return_value=b"\x89PNGcommunity")

        bot, ctx, sent_msg = self._make_bot_and_ctx(
            is_owner=False,
            user_id=222222,
            web_client=gh_session,
            model_manager=model_manager,
            attachments=[att],
        )
        owner_user = MagicMock(id=111111)
        dm_msg = MagicMock(id=999001, channel=MagicMock(id=999000))
        owner_user.send = AsyncMock(return_value=dm_msg)
        requester_user = MagicMock(id=222222)
        requester_user.send = AsyncMock()
        bot.owner_id = 111111
        bot.get_user = MagicMock(side_effect=lambda uid: owner_user if uid == 111111 else requester_user)
        bot.fetch_user = AsyncMock(return_value=requester_user)

        cog = Issues(bot)

        # 1. Community user starts draft (no Post As-Is button!)
        await cog.idea.callback(cog, ctx, text="add a cool tool")
        draft_view = ctx.reply.call_args.kwargs["view"]
        btn_labels = _extract_view_button_labels(draft_view)
        self.assertIn("Submit for Review", btn_labels)
        self.assertNotIn("Post As-Is", btn_labels)

        # 2. Immediate second command hits per-user cooldown
        with self.assertRaises(commands.CommandOnCooldown):
            await cog.idea.callback(cog, ctx, text="spam another one")

        # 3. Exceeding refinement limit warns and does not call AI
        draft_view.session.refinement_count = MAX_COMMUNITY_REFINEMENTS
        extra_reply = MagicMock()
        extra_reply.author = ctx.author
        extra_reply.author.bot = False
        extra_reply.channel = ctx.channel
        extra_reply.content = "one more tweak"
        extra_reply.attachments = []
        extra_reply.reference = MagicMock(message_id=sent_msg.id)
        extra_reply.reply = AsyncMock()
        await cog.on_draft_reply(extra_reply)
        extra_reply.reply.assert_awaited_once()
        self.assertEqual(model_manager.execute.await_count, 1)

        # 4. Community user submits for owner approval (does NOT hit GitHub yet)
        submit_inter = MagicMock()
        submit_inter.user = ctx.author
        submit_inter.response = MagicMock(defer=AsyncMock())
        submit_inter.edit_original_response = AsyncMock()
        await draft_view._on_submit(submit_inter)

        self.assertEqual(gh_session.calls, [])
        owner_user.send.assert_awaited_once()
        approval_view = owner_user.send.call_args.kwargs["view"]
        self.assertIsInstance(approval_view, IssueApprovalView)
        self.assertTrue(approval_view.is_persistent())

        pending_rows = await self.db_manager.list_pending_issues(status="pending")
        self.assertEqual(len(pending_rows), 1)
        pending_id = pending_rows[0]["id"]

        # 5. Owner approves via DM persistent handler -> uploads asset + creates GitHub issue
        bot.is_owner = AsyncMock(return_value=True)
        approve_inter = MagicMock()
        approve_inter.user = owner_user
        approve_inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        approve_inter.edit_original_response = AsyncMock()
        approve_inter.followup = MagicMock(send=AsyncMock())

        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}):
            await cog._handle_owner_decision(approve_inter, pending_id, approve=True)

        stored = await self.db_manager.get_pending_issue(pending_id)
        self.assertEqual(stored["status"], "approved")
        self.assertEqual(stored["github_issue_number"], 102)
        self.assertEqual(stored["attachments_json"], "[]")
        requester_user.send.assert_awaited_once()

        # 6. Double-clicking Approve is safely ignored
        dup_inter = MagicMock()
        dup_inter.user = owner_user
        dup_inter.response = MagicMock(send_message=AsyncMock())
        await cog._handle_owner_decision(dup_inter, pending_id, approve=True)
        dup_inter.response.send_message.assert_awaited_once()
        self.assertIn("approved", dup_inter.response.send_message.call_args.args[0])

        # 7. Rejecting a separate pending issue never calls GitHub
        gh_calls_before = len(gh_session.calls)
        second_id = await self.db_manager.create_pending_issue(
            requester_id=333333,
            requester_name="Troll",
            guild_id=55555,
            guild_name="Spl1ce Hangout",
            channel_id=77777,
            command_used="issue",
            raw_text="junk",
            title="Junk",
            body="Junk body",
            labels_json='["idea", "community"]',
            attachments_json='[{"filename":"x.png","b64":"AAAA"}]',
        )
        reject_inter = MagicMock()
        reject_inter.user = owner_user
        reject_inter.response = MagicMock(edit_message=AsyncMock(), send_message=AsyncMock())
        await cog._handle_owner_decision(reject_inter, second_id, approve=False)

        rejected = await self.db_manager.get_pending_issue(second_id)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["attachments_json"], "[]")
        self.assertEqual(len(gh_session.calls), gh_calls_before)
        reject_inter.response.edit_message.assert_awaited_once()

    async def test_dynamic_approval_buttons_parse_custom_id(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        bot.add_dynamic_items(ApprovePendingIssueButton, RejectPendingIssueButton)
        a_btn = ApprovePendingIssueButton(42)
        r_btn = RejectPendingIssueButton(42)
        self.assertEqual(a_btn.custom_id, "issue_approve:42")
        self.assertEqual(r_btn.custom_id, "issue_reject:42")

    async def test_error_handler_renders_prefix_github_config_error(self):
        bot = MagicMock()
        bot.tree = MagicMock()
        handler = ErrorHandler(bot)

        ctx = MagicMock()
        ctx.command = MagicMock(spec=["qualified_name", "signature"])
        ctx.command.qualified_name = "idea"
        ctx.command.signature = "<text>"
        ctx.cog = MagicMock()
        ctx.cog.qualified_name = "Dev"
        ctx.prefix = "!"
        ctx.reply = AsyncMock()

        gh_err = GitHubConfigError("GITHUB_TOKEN is not configured.")
        wrapped = commands.CommandInvokeError(gh_err)

        await handler.on_command_error(ctx, wrapped)

        ctx.reply.assert_awaited_once()
        reply_kwargs = ctx.reply.call_args.kwargs
        self.assertNotIn("ephemeral", reply_kwargs)
        view = reply_kwargs.get("view")
        self.assertIsInstance(view, ErrorCardView)
        self.assertIn("GITHUB_TOKEN is not configured.", _extract_view_text(view))

    async def test_error_handler_renders_wrapped_hybrid_app_command_cooldown(self):
        bot = MagicMock()
        bot.tree = MagicMock()
        handler = ErrorHandler(bot)

        ctx = MagicMock()
        ctx.command = MagicMock(spec=["qualified_name", "signature"])
        ctx.command.qualified_name = "ytmp3"
        ctx.command.signature = "<url>"
        ctx.cog = MagicMock()
        ctx.cog.qualified_name = "Dev"
        ctx.prefix = "/"
        ctx.reply = AsyncMock()

        cooldown_err = app_commands.CommandOnCooldown(app_commands.Cooldown(1, 10.0), retry_after=4.5)
        wrapped = commands.HybridCommandError(cooldown_err)

        await handler.on_command_error(ctx, wrapped)

        ctx.reply.assert_awaited_once()
        view = ctx.reply.call_args.kwargs.get("view")
        self.assertIsInstance(view, ErrorCardView)
        text = _extract_view_text(view)
        self.assertIn("Command on Cooldown", text)
        self.assertIn("4.5s", text)

    async def test_error_handler_renders_wrapped_hybrid_transformer_error(self):
        bot = MagicMock()
        bot.tree = MagicMock()
        handler = ErrorHandler(bot)

        ctx = MagicMock()
        ctx.command = MagicMock(spec=["qualified_name", "signature"])
        ctx.command.qualified_name = "givemoney"
        ctx.command.signature = "<user> <amount>"
        ctx.cog = MagicMock()
        ctx.cog.qualified_name = "Dev"
        ctx.prefix = "/"
        ctx.reply = AsyncMock()

        transformer_err = app_commands.TransformerError(
            "not-a-number",
            discord.AppCommandOptionType.integer,
            MagicMock(),
        )
        wrapped = commands.HybridCommandError(transformer_err)

        await handler.on_command_error(ctx, wrapped)

        ctx.reply.assert_awaited_once()
        view = ctx.reply.call_args.kwargs.get("view")
        self.assertIsInstance(view, ErrorCardView)
        self.assertIn("Invalid Argument Passed", _extract_view_text(view))

    async def test_app_command_error_handler_renders_github_api_error(self):
        bot = MagicMock()
        bot.tree = MagicMock()
        handler = ErrorHandler(bot)

        interaction = MagicMock()
        interaction.command = MagicMock()
        interaction.command.name = "idea"
        interaction.command.binding = MagicMock(qualified_name="Dev")
        interaction.response = MagicMock()
        interaction.response.is_done.return_value = True
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        err = app_commands.CommandInvokeError(MagicMock(), GitHubAPIError("GitHub API error (HTTP 500)", status=500))
        await handler.on_app_command_error(interaction, err)

        interaction.followup.send.assert_awaited_once()
        kwargs = interaction.followup.send.call_args.kwargs
        self.assertTrue(kwargs.get("ephemeral"))
        view = kwargs.get("view")
        self.assertIsInstance(view, ErrorCardView)
        self.assertIn("HTTP 500", _extract_view_text(view))


if __name__ == "__main__":
    unittest.main()
