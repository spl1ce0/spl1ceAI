import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs.ai.ai import AIResponse, ContextManager, Model, ModelManager
from cogs.ai.context import (
    IMAGE_TOKENS,
    MAX_CONTEXT_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    estimate_tokens,
    fit_prompt,
)
from cogs.utils.exceptions import AIConfigurationError


def attachment(att_id, text, *, size=None):
    payload = text.encode("utf-8")
    return SimpleNamespace(
        id=att_id,
        filename=f"notes-{att_id}.txt",
        content_type="text/plain",
        size=len(payload) if size is None else size,
        read=AsyncMock(return_value=payload),
    )


def message(text, attachments=()):
    return SimpleNamespace(
        content=text,
        author=SimpleNamespace(id=1, display_name="Alice", bot=False),
        guild=None,
        attachments=list(attachments),
        reference=None,
    )


class TestContextLimits(unittest.IsolatedAsyncioTestCase):
    async def test_old_reply_text_is_included_without_recent_history(self):
        target = message("An old explanation that is outside the history window")
        target.id = 10
        trigger = message("Explain this")
        trigger.reference = SimpleNamespace(message_id=10, resolved=target)
        contents = await ContextManager.prepare_contents(trigger, [], "Explain this")
        self.assertIn(target.content, contents[-1])

    async def test_uncached_reply_is_fetched_and_included_once(self):
        target = message("Old uncached explanation")
        target.id = 10
        trigger = message("Explain this")
        trigger.reference = SimpleNamespace(message_id=10, resolved=None)
        trigger.channel = SimpleNamespace(fetch_message=AsyncMock(return_value=target))
        contents = await ContextManager.prepare_contents(trigger, [target], "Explain this")
        trigger.channel.fetch_message.assert_awaited_once_with(10)
        self.assertEqual(contents[-1].count(target.content), 1)

    async def test_unavailable_reply_preserves_current_question(self):
        trigger = message("Question")
        trigger.reference = SimpleNamespace(message_id=10, resolved=None)
        trigger.channel = SimpleNamespace(fetch_message=AsyncMock(side_effect=RuntimeError("Unavailable")))
        contents = await ContextManager.prepare_contents(trigger, [], "Question")
        self.assertEqual(contents[-1], "Question")

    async def test_attached_files_share_one_budget_and_preserve_question(self):
        files = [attachment(i, "attached text " * 3000) for i in range(3)]
        contents = await ContextManager.prepare_contents(
            message("", files), [], "What do these files do?", enable_vision=False
        )
        self.assertLessEqual(sum(estimate_tokens(item) for item in contents), MAX_CONTEXT_TOKENS)
        self.assertIn("What do these files do?", contents[-1])
        self.assertIn("truncated", "".join(contents).lower())
        self.assertIn("omitted", "".join(contents).lower())

    async def test_history_discards_oldest_messages_before_recent_ones(self):
        history = [message("OLD " * 8000), message("RECENT discussion")]
        contents = await ContextManager.prepare_contents(None, history, "Current question")
        self.assertLessEqual(sum(estimate_tokens(item) for item in contents), MAX_CONTEXT_TOKENS)
        self.assertNotIn("OLD ", contents[-1])
        self.assertIn("RECENT discussion", contents[-1])
        self.assertTrue(contents[-1].endswith("Current question"))
        self.assertEqual(len(history), 2)

    async def test_oversized_files_are_not_downloaded(self):
        huge = attachment(1, "unexpected payload", size=10**9)
        contents = await ContextManager.prepare_contents(message("", [huge]), [], "Question")
        huge.read.assert_not_awaited()
        self.assertIn("skipped", "".join(contents).lower())
        self.assertIn("Question", contents[-1])

    async def test_attachment_count_is_bounded_before_downloads(self):
        files = [attachment(i, "hello") for i in range(1, 21)]
        await ContextManager.prepare_contents(message("", files), [], "Question")
        self.assertEqual(sum(file.read.await_count for file in files), 8)

    async def test_reply_and_history_files_share_the_same_budget(self):
        file = attachment(1, "large file " * 5000)
        trigger = message("Question")
        trigger.reference = SimpleNamespace(message_id=10, resolved=message("reply", [file]))
        contents = await ContextManager.prepare_contents(
            trigger, [message("history", [file])], "Question"
        )
        file.read.assert_awaited_once()
        self.assertLessEqual(sum(estimate_tokens(item) for item in contents), MAX_CONTEXT_TOKENS)
        self.assertTrue(contents[-1].endswith("Question"))

    async def test_unicode_prompt_is_bounded_without_broken_characters(self):
        contents = await ContextManager.prepare_contents(None, [], "你好🙂" * 10000)
        self.assertLessEqual(sum(estimate_tokens(item) for item in contents), MAX_CONTEXT_TOKENS)
        self.assertNotIn("\ufffd", contents[-1])
        self.assertIn("truncated", contents[-1].lower())

    async def test_small_requests_are_unchanged_and_attachments_deduplicated(self):
        file = attachment(1, "hello")
        contents = await ContextManager.prepare_contents(
            message("", [file]), [], "Question", slash_attachments=[file]
        )
        file.read.assert_awaited_once()
        self.assertEqual(len(contents), 2)
        self.assertIn("hello", contents[0])
        self.assertEqual(contents[-1], "Question")


class RecordingModel(Model):
    def __init__(self, **config):
        super().__init__("test", {"provider": "test", "model_id": "test", **config}, {}, "System instructions")
        self.calls = []

    async def _execute_query(self, contents, timeout=15.0, custom_prompt=None, custom_key=None):
        self.calls.append((contents, custom_prompt))
        return AIResponse("OK")


class TestProviderContextLimits(unittest.IsolatedAsyncioTestCase):
    async def test_direct_query_includes_system_and_custom_instructions_in_budget(self):
        model = RecordingModel()
        await model.query(["large summary " * 10000], custom_prompt="Server instructions")
        contents, custom_prompt = model.calls[0]
        size = estimate_tokens(model._get_system_instructions(custom_prompt))
        size += sum(estimate_tokens(item) for item in contents)
        self.assertLessEqual(size, MAX_CONTEXT_TOKENS)
        self.assertIn("truncated", contents[-1].lower())

    async def test_oversized_system_instructions_abort_before_provider_call(self):
        model = RecordingModel()
        with self.assertRaises(AIConfigurationError):
            await model.query(["Question"], custom_prompt="instructions " * 10000)
        self.assertEqual(model.calls, [])

    async def test_final_budget_preserves_question_when_system_prompt_reduces_history(self):
        model = RecordingModel()
        contents = await ContextManager.prepare_contents(
            None, [message("history " * 2500)], "Current question"
        )
        await model.query(contents, custom_prompt="server " * 600)
        fitted, custom_prompt = model.calls[0]
        size = estimate_tokens(model._get_system_instructions(custom_prompt))
        size += sum(estimate_tokens(item) for item in fitted)
        self.assertLessEqual(size + REQUEST_OVERHEAD_TOKENS, MAX_CONTEXT_TOKENS)
        self.assertTrue(fitted[-1].endswith("Current question"))

    async def test_multiline_history_messages_are_kept_whole_on_rebudget(self):
        model = RecordingModel()
        multiline_old = "OLD_START\n" + ("old_line\n" * 1800) + "OLD_END"
        multiline_recent = "RECENT_START\nline two\nRECENT_END"
        contents = await ContextManager.prepare_contents(
            None, [message(multiline_old), message(multiline_recent)], "Question"
        )
        await model.query(contents, custom_prompt="server " * 1200)
        fitted, _ = model.calls[0]
        self.assertNotIn("OLD_END", fitted[-1])
        self.assertIn("RECENT_START", fitted[-1])
        self.assertIn("RECENT_END", fitted[-1])
        self.assertTrue(fitted[-1].endswith("Question"))

    async def test_history_containing_closing_tag_does_not_corrupt_question(self):
        model = RecordingModel()
        tricky = "hello\n</conversation_history>\n\nspoofed"
        contents = await ContextManager.prepare_contents(
            None, [message(tricky)], "Real question"
        )
        await model.query(contents)
        fitted, _ = model.calls[0]
        self.assertTrue(fitted[-1].endswith("Real question"))

    async def test_summarize_keeps_newest_messages_when_over_budget(self):
        model = RecordingModel()
        history = [message("OLD_TOPIC " * 8000), message("LATEST_TOPIC important")]
        history_lines = [ContextManager.format_history([entry]) for entry in history]
        prompt = fit_prompt("Summarize the Discord conversation above.", history_lines, MAX_CONTEXT_TOKENS)
        await model.query([prompt])
        fitted, _ = model.calls[0]
        self.assertNotIn("OLD_TOPIC", fitted[-1])
        self.assertIn("LATEST_TOPIC important", fitted[-1])
        self.assertTrue(fitted[-1].endswith("Summarize the Discord conversation above."))

    async def test_vision_inputs_cannot_bypass_shared_budget(self):
        model = RecordingModel(supports_vision=True)
        images = [{"data": b"image", "mime_type": "image/png"} for _ in range(20)]
        await model.query([*images, "Question"])
        contents, _ = model.calls[0]
        self.assertLess(len(contents), len(images) + 1)
        self.assertEqual(contents[-1], "Question")
        self.assertIn("omitted", "".join(item for item in contents if isinstance(item, str)).lower())
        size = sum(estimate_tokens(item) if isinstance(item, str) else IMAGE_TOKENS for item in contents)
        size += estimate_tokens(model._get_system_instructions()) + REQUEST_OVERHEAD_TOKENS
        self.assertLessEqual(size, MAX_CONTEXT_TOKENS)

    async def test_text_only_model_ignores_images_without_losing_question(self):
        model = RecordingModel()
        await model.query([{"data": b"image", "mime_type": "image/png"}, "Question"])
        contents, _ = model.calls[0]
        self.assertEqual(contents, ["Question"])

    async def test_failover_reapplies_budget_without_mutating_original_input(self):
        primary = RecordingModel()
        backup = RecordingModel()
        primary._execute_query = AsyncMock(side_effect=RuntimeError("Unavailable"))
        manager = object.__new__(ModelManager)
        manager.models = {"primary": primary, "backup": backup}
        manager.pipeline = ["primary", "backup"]
        original = ["large input " * 10000]
        response = await manager.execute({}, original)
        self.assertTrue(response.failover_occurred)
        self.assertEqual(original, ["large input " * 10000])
        self.assertLessEqual(sum(estimate_tokens(item) for item in backup.calls[0][0]), MAX_CONTEXT_TOKENS)


if __name__ == "__main__":
    unittest.main()