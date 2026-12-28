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
    IssueAnswersModal,
    IssueApprovalView,
    IssueDraftView,
    IssueEditModal,
    IssueMenuView,
    IssueStartModal,
    Issues,
    MAX_COMMUNITY_REFINEMENTS,
    RejectPendingIssueButton,
)
from cogs.utils.cards import NotificationCardView
from cogs.utils.db import DatabaseManager
from cogs.utils.exceptions import AIQuotaReachedError, AIServiceUnavailableError, GitHubAPIError, GitHubConfigError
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
    DEFAULT_CONTEXT_MAX_CHARS,
    IssueDraft,
    IssueDrafter,
    IssueImage,
    VISION_CONTEXT_MAX_CHARS,
    _build_system_instruction,
    build_product_context,
    deserialize_issue_images,
    is_mockup_request,
    parse_turn_json,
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


def _extract_container_accent(view: discord.ui.LayoutView):
    for item in view.children:
        if isinstance(item, discord.ui.Container):
            return item.accent_color
    return None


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
            body="Add leaderboard",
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
        self.assertTrue(
            result.uploaded[0].url.startswith(
                f"https://raw.githubusercontent.com/{IDEA_REPO}/{ISSUE_ASSETS_BRANCH}/assets/"
            )
        )
        self.assertTrue(result.uploaded[1].url.endswith("-second.png"))

        commit_call = [c for c in session.calls if c[1].endswith("/git/commits")][0]
        self.assertEqual(commit_call[2]["json"]["parents"], [])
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
    def test_parse_turn_json_clarifying_and_force_draft(self):
        raw_llm = """```json
        {
          "needs_clarification": true,
          "understanding": "Got it — you want MP3 file support.",
          "questions": [
            "Where should MP3s work — AI chat attachments or a command?",
            "Should the bot transcribe/understand the audio?"
          ],
          "draft": {
            "title": "Add MP3 audio support",
            "summary": "Allow users to attach MP3 audio files.",
            "expected_behavior": ["Accept .mp3 attachments"],
            "labels": ["enhancement", "ai", "nonexistent_label", "community"]
          }
        }
        ```"""
        clarify = parse_turn_json(raw_llm, fallback_text="support for mp3 files")
        self.assertTrue(clarify.needs_clarification)
        self.assertEqual(len(clarify.questions), 2)
        self.assertEqual(clarify.draft.labels, ["idea", "enhancement", "ai"])

        forced = parse_turn_json(raw_llm, fallback_text="support for mp3 files", force_draft=True)
        self.assertFalse(forced.needs_clarification)
        self.assertEqual(forced.questions, [])

    def test_parse_turn_json_bug_type_ensures_bug_label(self):
        raw_llm = json.dumps(
            {
                "needs_clarification": False,
                "understanding": "",
                "questions": [],
                "draft": {
                    "title": "Quote card clips long text",
                    "summary": "Long quotes get cut off at the bottom.",
                    "expected_behavior": ["Wrap text cleanly without clipping"],
                    "labels": ["ui"],
                },
            }
        )
        result = parse_turn_json(raw_llm, fallback_text="quote clips", issue_type="bug")
        self.assertIn("bug", result.draft.labels)
        self.assertEqual(result.draft.issue_type, "bug")

    def test_parse_turn_json_falls_back_cleanly_on_non_json(self):
        result = parse_turn_json("Just a plain sentence", fallback_text="Fix broken quote font")
        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.draft.title, "Fix broken quote font")
        self.assertEqual(result.draft.summary, "Just a plain sentence")
        self.assertEqual(result.draft.labels, [IDEA_LABEL])

    def test_parse_turn_json_recovers_truncated_clarifying_json(self):
        truncated = (
            '{\n'
            '  "needs_clarification": true,\n'
            '  "understanding": "You want to redesign the update command into an interactive Discord modal and menu interface similar to !issue.",\n'
            '  "questions": [\n'
            '    "Does the update command deploy bot updates, or broadcast changelog announcements?",\n'
            '    "What specific steps or form fields should the interactive menu/modal collect?",\n'
            '    "Who should have access to this command (bot owner/devs only, or server admins)?"\n'
            '  ],\n'
            '  "draft": {\n'
            '    "title": "Interactive modal workfl'
        )
        result = parse_turn_json(
            truncated,
            fallback_text="remake the update command make it an interactive menu like !issue command",
        )
        self.assertTrue(result.needs_clarification)
        self.assertEqual(len(result.questions), 3)
        self.assertIn("redesign the update command", result.understanding)
        self.assertNotIn("{", result.draft.summary)

    def test_parse_turn_json_never_dumps_broken_json_into_draft_summary(self):
        broken_json = '{"needs_clarification": false, "draft": {"title": "Cut off mid-str'
        result = parse_turn_json(
            broken_json,
            fallback_text="remake the update command make it an interactive menu",
        )
        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.draft.summary, "remake the update command make it an interactive menu")
        self.assertFalse(result.draft.ai_generated)
        self.assertNotIn("needs_clarification", result.draft.summary)

    def test_parse_turn_json_handles_trailing_commas_and_unclosed_fence(self):
        raw = (
            '```json\n'
            '{\n'
            '  "needs_clarification": false,\n'
            '  "understanding": "Ready to draft.",\n'
            '  "questions": [],\n'
            '  "draft": {\n'
            '    "title": "Interactive update menu",\n'
            '    "summary": "Turn !update into an interactive Components V2 menu.",\n'
            '    "expected_behavior": ["Show menu on !update",],\n'
            '    "labels": ["idea", "ui",],\n'
            '  },\n'
            '}'
        )
        result = parse_turn_json(raw, fallback_text="interactive update menu")
        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.draft.title, "Interactive update menu")
        self.assertEqual(result.draft.expected_behavior, ["Show menu on !update"])
        self.assertEqual(result.draft.labels, ["idea", "ui"])

    def test_render_github_issue_markdown_is_value_dense(self):
        draft = IssueDraft(
            title="Support MP3 audio attachments in AI chat",
            summary="Allow users to attach MP3 files when chatting with the AI so it can listen and respond.",
            expected_behavior=[
                "Accept `.mp3` attachments alongside text prompts",
                "Show a clear error if the file exceeds size limits",
            ],
            labels=["idea", "ai"],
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
        self.assertIn("Allow users to attach MP3 files", owner_md)
        self.assertIn("## Expected Behavior", owner_md)
        self.assertIn("- Accept `.mp3` attachments alongside text prompts", owner_md)
        self.assertNotIn("## Likely Area", owner_md)
        self.assertIn("![Mockup](https://raw.githubusercontent.com/", owner_md)
        self.assertIn("_Filed from Discord via `!issue`_", owner_md)

        community_md = render_github_issue_markdown(
            draft,
            command_used="idea",
            requester_name="Alex",
            guild_name="Test Server",
            is_owner=False,
        )
        self.assertIn("Alex", community_md)
        self.assertIn("Test Server", community_md)
        self.assertIn("approved by owner", community_md)

    def test_is_mockup_request_detection(self):
        self.assertTrue(is_mockup_request("can you generate a mockup for this?"))
        self.assertTrue(is_mockup_request("add a visual wireframe"))
        self.assertFalse(is_mockup_request("it should work in AI chat for premium servers"))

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
                        "needs_clarification": False,
                        "understanding": "Fixing quote card bottom margin.",
                        "questions": [],
                        "draft": {
                            "title": "Fix quote card padding",
                            "summary": "Increase bottom margin so long quotes never clip.",
                            "expected_behavior": ["No text clipping on multi-line quotes"],
                            "labels": ["bug", "ui"],
                        },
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
        result = await drafter.process_turn("quote text gets clipped", issue_type="bug", images=[screenshot])

        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.draft.title, "Fix quote card padding")
        self.assertEqual(result.draft.labels, ["bug", "ui"])
        passed_contents = mock_manager.execute.call_args.kwargs["contents"]
        self.assertEqual(len(passed_contents), 2)
        self.assertEqual(passed_contents[1]["mime_type"], "image/png")
        self.assertEqual(passed_contents[1]["data"], b"\x89PNGclip")
        sys_override = mock_manager.execute.call_args.kwargs.get("system_instruction_override", "")
        self.assertIn("HOW SPL1CEAI WORKS:", sys_override)
        self.assertIn("spl1ceAI Discord bot features", sys_override)
        self.assertEqual(mock_manager.execute.call_args.kwargs.get("response_mime_type"), "application/json")
        self.assertEqual(mock_manager.execute.call_args.kwargs.get("max_output_tokens"), 4096)

        mockup = await drafter.generate_mockup(result.draft)
        self.assertIsNotNone(mockup)
        self.assertEqual(mockup.source, "mockup")
        self.assertEqual(mockup.data, b"\x89PNGmockup")

    def test_build_product_context_selects_relevant_readmes_within_token_budget(self):
        from cogs.ai.context import MAX_CONTEXT_TOKENS, REQUEST_OVERHEAD_TOKENS, estimate_tokens

        ai_ctx = build_product_context("support for mp3 files in ai chat")
        self.assertIn("spl1ceAI Discord bot features", ai_ctx)
        self.assertIn("cogs/ai/README.md", ai_ctx)
        ai_sys = _build_system_instruction(ai_ctx)
        self.assertLessEqual(estimate_tokens(ai_sys), 1200)

        games_ctx = build_product_context("add a blackjack leaderboard")
        self.assertIn("cogs/games/README.md", games_ctx)

        billing_ctx = build_product_context("fix polar premium checkout plan")
        self.assertIn("cogs/billing/README.md", billing_ctx)

        # Even with 4 screenshots attached, system instructions stay lean and leave plenty of room
        vision_ctx = build_product_context("support for mp3 files", max_chars=VISION_CONTEXT_MAX_CHARS)
        sys_inst = _build_system_instruction(vision_ctx, has_images=True)
        self.assertLessEqual(estimate_tokens(sys_inst), 1000)
        remaining = MAX_CONTEXT_TOKENS - REQUEST_OVERHEAD_TOKENS - estimate_tokens(sys_inst)
        self.assertGreater(remaining, 6500)

    async def test_model_query_system_instruction_override_replaces_persona_and_resets(self):
        from cogs.ai.ai import AIResponse, Model

        seen_instructions: list[str] = []

        class DummyModel(Model):
            async def _execute_query(self, contents, timeout=15.0, custom_prompt=None, custom_key=None):
                seen_instructions.append(self._get_system_instructions(custom_prompt))
                return AIResponse("ok", prompt_tokens=10, completion_tokens=5)

        model = DummyModel(
            "dummy",
            {"provider": "gemini", "model_id": "dummy"},
            clients={},
            default_instruction="CHILL DISCORD BOT PERSONA",
        )

        await model.query(["hello"], system_instruction_override="MAINTAINER OVERRIDE")
        await model.query(["hello again"])

        self.assertEqual(seen_instructions[0], "MAINTAINER OVERRIDE")
        self.assertEqual(seen_instructions[1], "CHILL DISCORD BOT PERSONA")

    async def test_gemini_model_json_mode_sets_mime_disables_tools_and_resets(self):
        from cogs.ai.ai import GeminiModel

        captured_configs = []

        async def fake_generate_content(*, model, contents, config):
            captured_configs.append(config)
            return MagicMock(
                text='{"ok": true}',
                usage_metadata=MagicMock(prompt_token_count=10, candidates_token_count=5),
            )

        fake_client = MagicMock()
        fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)

        gemini = GeminiModel(
            "gemini-test",
            {"provider": "gemini", "model_id": "gemini-test", "supports_search": True},
            clients={"gemini": fake_client},
            default_instruction="DEFAULT",
        )

        await gemini.query(
            ["draft this"],
            system_instruction_override="JSON ONLY",
            response_mime_type="application/json",
            max_output_tokens=4096,
        )
        await gemini.query(["normal chat"])

        self.assertEqual(captured_configs[0].response_mime_type, "application/json")
        self.assertEqual(captured_configs[0].max_output_tokens, 4096)
        self.assertIsNone(captured_configs[0].tools)

        self.assertIsNone(captured_configs[1].response_mime_type)
        self.assertEqual(captured_configs[1].max_output_tokens, 2048)
        self.assertIsNotNone(captured_configs[1].tools)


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
        bot.settings_cache = {}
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

    async def test_bare_issue_opens_neutral_starter_menu_and_modal(self):
        clarify_json = json.dumps(
            {
                "needs_clarification": True,
                "understanding": "Got it — you want MP3 file support.",
                "questions": ["Should MP3s work in AI chat or a separate command?"],
                "draft": {
                    "title": "Add MP3 support",
                    "summary": "Support MP3 files.",
                    "expected_behavior": [],
                    "labels": ["idea"],
                },
            }
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(return_value=MagicMock(text=clarify_json))

        bot, ctx, sent_msg = self._make_bot_and_ctx(is_owner=True, model_manager=model_manager)
        cog = Issues(bot)

        # Bare !issue opens minimal neutral menu
        await cog.idea.callback(cog, ctx, text=None)
        ctx.reply.assert_awaited_once()
        menu_view = ctx.reply.call_args.kwargs["view"]
        self.assertIsInstance(menu_view, IssueMenuView)
        self.assertIsNone(_extract_container_accent(menu_view))
        self.assertEqual(_extract_view_button_labels(menu_view), ["Feature / Idea", "Bug Report", "Cancel"])

        # Clicking Feature / Idea sends modal (including FileUpload when running discord.py >= 2.7)
        btn_inter = MagicMock()
        btn_inter.user = ctx.author
        btn_inter.response = MagicMock(send_modal=AsyncMock())
        await menu_view._on_feature(btn_inter)
        btn_inter.response.send_modal.assert_awaited_once()
        modal = btn_inter.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal, IssueStartModal)
        if hasattr(discord.ui, "FileUpload"):
            self.assertIsNotNone(modal.file_upload)
            start_dict = modal.to_dict()
            self.assertTrue(all(c.get("type") == 18 for c in start_dict["components"]))
            upload_comps = [c["component"] for c in start_dict["components"] if c.get("component", {}).get("type") == 19]
            self.assertEqual(len(upload_comps), 1)
            self.assertEqual(upload_comps[0]["min_values"], 0)

        # Submitting modal shows immediate Thinking card, then transitions to Stage 2 (Quick Questions)
        modal_inter = MagicMock()
        modal_inter.user = ctx.author
        modal_inter.response = MagicMock(defer=AsyncMock())
        modal_inter.followup = MagicMock(send=AsyncMock())
        await cog._start_session_from_menu(
            modal_inter,
            menu_view=menu_view,
            issue_type="idea",
            raw_text="support for mp3 files",
        )
        self.assertEqual(sent_msg.edit.await_count, 2)
        loading_view = sent_msg.edit.call_args_list[0].kwargs["view"]
        self.assertIn("Thinking", _extract_view_text(loading_view))
        self.assertIsNone(_extract_container_accent(loading_view))

        clarify_view = sent_msg.edit.call_args_list[1].kwargs["view"]
        self.assertIsInstance(clarify_view, IssueDraftView)
        self.assertEqual(clarify_view.session.stage, "clarifying")
        self.assertIsNone(_extract_container_accent(clarify_view))
        self.assertEqual(_extract_view_button_labels(clarify_view), ["Answer", "Cancel"])
        self.assertIn("Quick Questions", _extract_view_text(clarify_view))

        # Clicking Answer sends IssueAnswersModal with ui.Label per question within Discord limits
        answer_btn_inter = MagicMock()
        answer_btn_inter.user = ctx.author
        answer_btn_inter.response = MagicMock(send_modal=AsyncMock())
        await clarify_view._on_answer(answer_btn_inter)
        answer_btn_inter.response.send_modal.assert_awaited_once()
        ans_modal = answer_btn_inter.response.send_modal.call_args.args[0]
        self.assertIsInstance(ans_modal, IssueAnswersModal)
        modal_dict = ans_modal.to_dict()
        self.assertEqual(len(modal_dict["components"]), 1)
        self.assertEqual(modal_dict["components"][0]["label"], "Question 1")
        self.assertLessEqual(len(modal_dict["components"][0]["description"]), 100)

    async def test_ai_chatbot_ignores_replies_to_active_issue_draft(self):
        from cogs.ai.cog import AI

        turn1_clarify = json.dumps(
            {
                "needs_clarification": True,
                "understanding": "MP3 support.",
                "questions": ["Where should MP3s work?"],
                "draft": {
                    "title": "Support MP3",
                    "summary": "Support MP3.",
                    "expected_behavior": [],
                    "labels": ["idea"],
                },
            }
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(return_value=MagicMock(text=turn1_clarify))

        bot, ctx, sent_msg = self._make_bot_and_ctx(is_owner=True, model_manager=model_manager)
        issues_cog = Issues(bot)
        bot.blacklist_cache = set()
        bot.get_cog = MagicMock(
            side_effect=lambda name: issues_cog if name == "Issues" else MagicMock(model_manager=model_manager)
        )

        await issues_cog.idea.callback(issues_cog, ctx, text="support for mp3 files")

        reply_msg = MagicMock()
        reply_msg.author = ctx.author
        reply_msg.author.bot = False
        reply_msg.type = discord.MessageType.reply
        reply_msg.is_system = MagicMock(return_value=False)
        reply_msg.content = "In AI chat"
        reply_msg.attachments = []
        reply_msg.channel = ctx.channel
        reply_msg.guild = ctx.guild
        reply_msg.reference = MagicMock(message_id=sent_msg.id)

        self.assertTrue(issues_cog.is_active_draft_reply(reply_msg))

        ai_cog = object.__new__(AI)
        ai_cog.bot = bot
        ai_cog._parse_message_triggers = AsyncMock(return_value=(True, False, True))
        await ai_cog.on_message(reply_msg)
        ai_cog._parse_message_triggers.assert_not_awaited()

    async def test_issue_drafting_and_mockups_count_toward_guild_ai_quota(self):
        from cogs.ai.ai import AIUsage
        from cogs.utils.constants import DefaultSettings

        draft_json = json.dumps(
            {
                "needs_clarification": False,
                "understanding": "Clear request.",
                "questions": [],
                "draft": {
                    "title": "Add polls",
                    "summary": "Add polls command.",
                    "expected_behavior": ["Create polls"],
                    "labels": ["idea"],
                },
            }
        )
        fake_response = MagicMock(
            text=draft_json,
            usage_metadata=AIUsage(prompt_tokens=600, completion_tokens=250),
            model_name="gemini-3.8-flash",
            provider="gemini",
            estimated_cost=0.0002,
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(return_value=fake_response)
        fake_model = MagicMock()
        fake_model._generate_image = AsyncMock(return_value=(b"\x89PNGmock", "ai_mockup.png"))
        model_manager.pipeline = ["gemini-3.8-flash"]
        model_manager.models = {"gemini-3.8-flash": fake_model}

        bot, ctx, sent_msg = self._make_bot_and_ctx(is_owner=True, model_manager=model_manager)
        cog = Issues(bot)

        # 1. Drafting records input + output tokens against guild_weekly_usage
        await cog.idea.callback(cog, ctx, text="add polls command")
        usage = await self.db_manager.get_guild_weekly_ai_usage(ctx.guild.id)
        self.assertEqual(usage["input_tokens"], 600)
        self.assertEqual(usage["output_tokens"], 250)
        self.assertEqual(usage["total_tokens"], 850)
        self.assertEqual(usage["image_count"], 0)

        # 2. On-demand mockup records image_count against guild_weekly_usage
        mockup_reply = MagicMock()
        mockup_reply.author = ctx.author
        mockup_reply.author.bot = False
        mockup_reply.channel = ctx.channel
        mockup_reply.content = "generate a mockup"
        mockup_reply.attachments = []
        mockup_reply.reference = MagicMock(message_id=sent_msg.id)
        mockup_reply.add_reaction = AsyncMock()
        mockup_reply.remove_reaction = AsyncMock()
        mockup_reply.reply = AsyncMock()
        await cog.on_draft_reply(mockup_reply)

        usage_after_img = await self.db_manager.get_guild_weekly_ai_usage(ctx.guild.id)
        self.assertEqual(usage_after_img["image_count"], 1)

        # 3. Second mockup on Free plan is blocked by image quota
        fake_model._generate_image.reset_mock()
        await cog.on_draft_reply(mockup_reply)
        fake_model._generate_image.assert_not_awaited()
        mockup_reply.reply.assert_awaited_once()

        # 4. Exhausting Free weekly token quota blocks new !issue requests before calling AI
        await self.db_manager.record_guild_ai_usage(
            ctx.guild.id,
            DefaultSettings.FREE_WEEKLY_TOKEN_LIMIT,
            0,
            is_image=False,
        )
        model_manager.execute.reset_mock()
        with self.assertRaises(AIQuotaReachedError):
            await cog.idea.callback(cog, ctx, text="another idea")
        model_manager.execute.assert_not_awaited()

    async def test_owner_clarify_then_draft_mockup_reply_and_post(self):
        issue_url = f"https://github.com/{IDEA_REPO}/issues/99"
        gh_session = FakeSession(
            get_responses=[
                FakeResponse(200, {"ref": f"refs/heads/{ISSUE_ASSETS_BRANCH}"}),
                FakeResponse(200, {"name": "idea"}),
                FakeResponse(200, {"name": "ai"}),
            ],
            put_responses=[
                FakeResponse(201, {"content": {"path": "assets/s.png"}}),
                FakeResponse(201, {"content": {"path": "assets/m.png"}}),
            ],
            post_responses=[
                FakeResponse(201, {"number": 99, "title": "Support MP3 files in AI chat", "html_url": issue_url}),
            ],
        )

        turn1_clarify = json.dumps(
            {
                "needs_clarification": True,
                "understanding": "Got it — you want MP3 support.",
                "questions": ["Where should MP3s be supported?", "Should AI transcribe/listen to them?"],
                "draft": {
                    "title": "Support MP3 files",
                    "summary": "Add MP3 support.",
                    "expected_behavior": [],
                    "labels": ["idea"],
                },
            }
        )
        turn2_ready = json.dumps(
            {
                "needs_clarification": False,
                "understanding": "MP3 attachments for AI chat.",
                "questions": [],
                "draft": {
                    "title": "Support MP3 files in AI chat",
                    "summary": "Let users attach MP3 audio files to AI prompts so the bot can listen and reply.",
                    "expected_behavior": [
                        "Accept .mp3 attachments in /ask and chatbot channels",
                        "Reject files over the attachment size limit with a clear message",
                    ],
                    "labels": ["idea", "ai"],
                },
            }
        )
        model_manager = MagicMock()
        model_manager.execute = AsyncMock(
            side_effect=[MagicMock(text=turn1_clarify), MagicMock(text=turn2_ready)]
        )
        fake_model = MagicMock()
        fake_model._generate_image = AsyncMock(return_value=(b"\x89PNGmockup", "ai_mockup.png"))
        model_manager.pipeline = ["gemini-3.8-flash"]
        model_manager.models = {"gemini-3.8-flash": fake_model}

        att = MagicMock()
        att.filename = "audio_example.png"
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

        # 1. Start with vague request -> Stage 2 Clarifying card (only Answer + Cancel, no Draft Now)
        await cog.idea.callback(cog, ctx, text="support for mp3 files")
        clarify_view = ctx.reply.call_args.kwargs["view"]
        self.assertEqual(clarify_view.session.stage, "clarifying")
        self.assertEqual(_extract_view_button_labels(clarify_view), ["Answer", "Cancel"])

        # 2. Submit answers via Answer modal -> shows Thinking card then transitions to Stage 3 Final Draft
        modal_inter = MagicMock()
        modal_inter.user = ctx.author
        modal_inter.response = MagicMock(defer=AsyncMock())
        modal_inter.followup = MagicMock(send=AsyncMock())

        await cog._handle_answers_modal(
            modal_inter,
            clarify_view.session,
            [
                ("Where should MP3s be supported?", "In AI chat and /ask"),
                ("Should AI transcribe/listen to them?", "Yes, so Gemini can listen to voice notes/mp3s"),
            ],
        )
        self.assertEqual(clarify_view.session.stage, "draft")
        self.assertEqual(sent_msg.edit.await_count, 2)
        self.assertIn("Thinking", _extract_view_text(sent_msg.edit.call_args_list[0].kwargs["view"]))
        draft_view = sent_msg.edit.call_args_list[1].kwargs["view"]
        self.assertIsNone(_extract_container_accent(draft_view))
        self.assertEqual(_extract_view_button_labels(draft_view), ["Post Issue", "Edit Issue", "Cancel"])
        self.assertIn("Expected Behavior", _extract_view_text(draft_view))

        # 3. Clicking Edit Issue opens pre-filled IssueEditModal (with FileUpload on discord.py >= 2.7)
        edit_btn_inter = MagicMock()
        edit_btn_inter.user = ctx.author
        edit_btn_inter.response = MagicMock(send_modal=AsyncMock())
        await draft_view._on_edit(edit_btn_inter)
        edit_btn_inter.response.send_modal.assert_awaited_once()
        edit_modal = edit_btn_inter.response.send_modal.call_args.args[0]
        self.assertIsInstance(edit_modal, IssueEditModal)
        self.assertEqual(edit_modal.title_input.default, "Support MP3 files in AI chat")
        if hasattr(discord.ui, "FileUpload"):
            edit_dict = edit_modal.to_dict()
            self.assertTrue(all(c.get("type") == 18 for c in edit_dict["components"]))
            upload_comps = [c["component"] for c in edit_dict["components"] if c.get("component", {}).get("type") == 19]
            self.assertEqual(len(upload_comps), 1)
            self.assertEqual(upload_comps[0]["min_values"], 0)

        # 3b. Direct edit modal updates fields + attaches screenshot with zero extra AI calls
        calls_before = model_manager.execute.await_count
        extra_shot = IssueImage(filename="extra.png", mime_type="image/png", data=b"\x89PNGextra")
        await cog._handle_edit_modal(
            draft_view.session,
            title="Support MP3 audio files in AI chat",
            summary="Let users attach MP3 audio files to AI prompts.",
            expected_behavior=["Accept .mp3 attachments in /ask", "Show clear error if oversized"],
            new_images=[extra_shot],
        )
        self.assertEqual(model_manager.execute.await_count, calls_before)
        self.assertEqual(draft_view.session.draft.title, "Support MP3 audio files in AI chat")
        self.assertEqual(len(draft_view.session.images), 2)
        updated_view = sent_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_view_button_labels(updated_view), ["Post Issue", "Edit Issue", "Cancel"])

        # 4. Post issue to GitHub
        submit_interaction = MagicMock()
        submit_interaction.user = ctx.author
        submit_interaction.response = MagicMock(defer=AsyncMock())
        submit_interaction.edit_original_response = AsyncMock()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}):
            await updated_view._on_submit(submit_interaction)

        done_view = submit_interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIsInstance(done_view, NotificationCardView)
        self.assertIn(issue_url, _extract_view_text(done_view))
        self.assertNotIn(sent_msg.id, cog._active_drafts)

        post_issue_call = [c for c in gh_session.calls if c[0] == "POST" and c[1].endswith("/issues")][0]
        self.assertEqual(post_issue_call[2]["json"]["title"], "Support MP3 audio files in AI chat")
        posted_body = post_issue_call[2]["json"]["body"]
        self.assertIn("## Expected Behavior", posted_body)
        self.assertIn("## Visuals & Attachments", posted_body)
        self.assertNotIn("## Likely Area", posted_body)

    async def test_owner_ai_outage_falls_back_to_raw_draft(self):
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

        await cog.idea.callback(cog, ctx, text="Raw quick note")
        draft_view = ctx.reply.call_args.kwargs["view"]
        self.assertEqual(draft_view.session.stage, "draft")
        self.assertFalse(draft_view.session.draft.ai_generated)
        self.assertIn("temporarily unavailable", draft_view.session.status_notice)

        interaction = MagicMock()
        interaction.user = ctx.author
        interaction.response = MagicMock(defer=AsyncMock())
        interaction.edit_original_response = AsyncMock()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}):
            await draft_view._on_submit(interaction)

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
                "needs_clarification": False,
                "understanding": "Clear community feature.",
                "questions": [],
                "draft": {
                    "title": "Community Feature",
                    "summary": "Add a small utility command.",
                    "expected_behavior": ["Returns a clean response"],
                    "labels": ["idea"],
                },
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

        # 1. Community user gets ready draft with clean minimal buttons
        await cog.idea.callback(cog, ctx, text="add a cool tool")
        draft_view = ctx.reply.call_args.kwargs["view"]
        self.assertEqual(_extract_view_button_labels(draft_view), ["Submit for Review", "Edit Issue", "Cancel"])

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
        self.assertIsNone(_extract_container_accent(approval_view))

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
        ctx.command.signature = "[text]"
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
