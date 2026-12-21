import base64
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.ai.ai import AIResponse, ContextManager, GeminiModel, GrokModel, Model
from cogs.ai.cog import AI
from cogs.ai.context import (
    IMAGE_TOKENS,
    MAX_CONTEXT_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    estimate_tokens,
)


def image_attachment(att_id, filename="pic.png", content_type="image/png", payload=b"PNGDATA", size=None):
    return SimpleNamespace(
        id=att_id,
        filename=filename,
        content_type=content_type,
        size=len(payload) if size is None else size,
        read=AsyncMock(return_value=payload),
    )


def text_attachment(att_id, text, filename=None, content_type="text/plain"):
    payload = text.encode("utf-8")
    return SimpleNamespace(
        id=att_id,
        filename=filename or f"notes-{att_id}.txt",
        content_type=content_type,
        size=len(payload),
        read=AsyncMock(return_value=payload),
    )


def make_message(text, attachments=(), msg_id=None, reference=None):
    return SimpleNamespace(
        id=msg_id,
        content=text,
        author=SimpleNamespace(id=1, display_name="Alice", bot=False),
        guild=None,
        attachments=list(attachments),
        reference=reference,
    )


class _RecordingModel(Model):
    def __init__(self, **config):
        super().__init__("test", {"provider": "test", "model_id": "test", **config}, {}, "System instructions")
        self.calls = []

    async def _execute_query(self, contents, timeout=15.0, custom_prompt=None, custom_key=None):
        self.calls.append((contents, custom_prompt))
        return AIResponse("OK")


class TestVisionBudgeting(unittest.IsolatedAsyncioTestCase):
    async def test_direct_image_survives_busy_chat_history(self):
        img = image_attachment(1, payload=b"\x89PNG" + b"x" * 2048)
        history = [make_message(f"history message {i} " + ("chat " * 140), msg_id=100 + i) for i in range(30)]
        trigger = make_message("what is in this image?", [img], msg_id=999)

        contents = await ContextManager.prepare_contents(
            trigger, history, "Reply to the user's question from Alice: what is in this image?", enable_vision=True
        )
        model = _RecordingModel(supports_vision=True)
        await model.query(contents, custom_prompt="Be concise.")

        sent, custom_prompt = model.calls[0]
        image_items = [item for item in sent if isinstance(item, dict)]
        self.assertEqual(len(image_items), 1)
        self.assertEqual(image_items[0]["mime_type"], "image/png")
        self.assertIn("history message 29", sent[-1])
        self.assertTrue(sent[-1].endswith("what is in this image?"))

        total = estimate_tokens(model._get_system_instructions(custom_prompt)) + REQUEST_OVERHEAD_TOKENS
        total += sum(estimate_tokens(item) if isinstance(item, str) else IMAGE_TOKENS for item in sent)
        self.assertLessEqual(total, MAX_CONTEXT_TOKENS)

    async def test_multiple_images_capped_so_chat_history_is_preserved(self):
        imgs = [image_attachment(i, filename=f"pic-{i}.png") for i in range(1, 7)]
        history = [make_message(f"msg {i} " + ("context " * 120), msg_id=i) for i in range(20)]
        trigger = make_message("compare these", imgs, msg_id=999)

        contents = await ContextManager.prepare_contents(trigger, history, "compare these", enable_vision=True)
        image_items = [item for item in contents if isinstance(item, dict)]

        self.assertGreaterEqual(len(image_items), 1)
        self.assertLess(len(image_items), len(imgs))
        self.assertIn("msg 19", contents[-1])
        self.assertTrue(contents[-1].endswith("compare these"))

    async def test_large_text_attachment_does_not_wipe_chat_history(self):
        img = image_attachment(1)
        big_txt = text_attachment(2, "log line with lots of text\n" * 1500)
        history = [make_message("important recent context", msg_id=10)]
        trigger = make_message("check both", [img, big_txt], msg_id=20)

        contents = await ContextManager.prepare_contents(trigger, history, "check both", enable_vision=True)
        self.assertTrue(any(isinstance(item, dict) for item in contents))
        self.assertIn("important recent context", contents[-1])
        self.assertTrue(any(isinstance(item, str) and "Attached File Context" in item for item in contents[:-1]))

    async def test_history_images_do_not_starve_chat_history(self):
        hist_imgs = [image_attachment(i, filename=f"hist-{i}.png") for i in range(1, 4)]
        history = [
            make_message("earlier chatter " * 500, msg_id=1),
            make_message("msg with img 1", [hist_imgs[0]], msg_id=2),
            make_message("msg with img 2", [hist_imgs[1]], msg_id=3),
            make_message("latest context " * 1400, [hist_imgs[2]], msg_id=4),
        ]
        trigger = make_message("summarize what we just talked about", [], msg_id=5)

        contents = await ContextManager.prepare_contents(
            trigger, history, "summarize what we just talked about", enable_vision=True
        )
        self.assertIn("latest context", contents[-1])
        self.assertIn("msg with img 2", contents[-1])

    async def test_image_byte_size_is_not_counted_as_text_tokens(self):
        large_payload = b"\xff\xd8\xff" + (b"A" * (2 * 1024 * 1024))
        img = image_attachment(1, filename="photo.jpg", content_type="image/jpeg", payload=large_payload)
        trigger = make_message("what is this?", [img], msg_id=10)

        contents = await ContextManager.prepare_contents(trigger, [], "what is this?", enable_vision=True)
        image_items = [item for item in contents if isinstance(item, dict)]
        self.assertEqual(len(image_items), 1)
        self.assertEqual(len(image_items[0]["data"]), len(large_payload))


class TestVisionMimeAndGating(unittest.IsolatedAsyncioTestCase):
    def test_mime_normalization_and_octet_stream_fallback(self):
        ct_params = image_attachment(1, filename="x.bin", content_type="image/png; charset=utf-8")
        self.assertTrue(ContextManager._is_image(ct_params))
        self.assertEqual(ContextManager._get_mime_type(ct_params), "image/png")

        jpg_upper = image_attachment(2, filename="x.bin", content_type="IMAGE/JPG")
        self.assertTrue(ContextManager._is_image(jpg_upper))
        self.assertEqual(ContextManager._get_mime_type(jpg_upper), "image/jpeg")

        octet_img = image_attachment(3, filename="photo.HEIC", content_type="application/octet-stream")
        self.assertTrue(ContextManager._is_image(octet_img))
        self.assertEqual(ContextManager._get_mime_type(octet_img), "image/heic")

        octet_txt = image_attachment(4, filename="notes.txt", content_type="application/octet-stream")
        self.assertFalse(ContextManager._is_image(octet_txt))

        text_fake_png = image_attachment(5, filename="fake.png", content_type="text/plain")
        self.assertFalse(ContextManager._is_image(text_fake_png))

    async def test_free_tier_direct_image_adds_vision_disabled_note_without_downloading(self):
        img = image_attachment(1)
        trigger = make_message("what is this?", [img], msg_id=10)

        contents = await ContextManager.prepare_contents(trigger, [], "what is this?", enable_vision=False)
        img.read.assert_not_awaited()
        self.assertIn(ContextManager.VISION_DISABLED_CONTEXT_NOTE, contents)
        self.assertFalse(any(isinstance(item, dict) for item in contents))

    async def test_free_tier_ambient_history_image_does_not_add_vision_disabled_note(self):
        hist_img = image_attachment(1)
        history = [make_message("check out this meme", [hist_img], msg_id=5)]
        trigger = make_message("hey bot what time is it", [], msg_id=10)

        contents = await ContextManager.prepare_contents(trigger, history, "hey bot what time is it", enable_vision=False)
        hist_img.read.assert_not_awaited()
        self.assertNotIn(ContextManager.VISION_DISABLED_CONTEXT_NOTE, contents)

    async def test_cog_vision_gating_respects_is_byok_active_and_appends_free_notice(self):
        class _AsyncTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def _make_cog(guild_settings):
            cog = object.__new__(AI)
            cog.bot = SimpleNamespace(
                settings_cache={1: guild_settings},
                user=SimpleNamespace(id=999, display_name="spl1ceAI"),
                get_context=AsyncMock(return_value=SimpleNamespace(guild=None)),
                db_manager=SimpleNamespace(
                    check_ai_quota_allowance=AsyncMock(return_value=(True, "ok", {})),
                    record_guild_ai_usage=AsyncMock(),
                    log_ai_transaction=AsyncMock(),
                ),
            )
            cog.active_summons = {}
            cog.warning_counters = {}
            cog._get_chat_history = AsyncMock(return_value=[])
            cog.model_manager = SimpleNamespace(execute=AsyncMock(return_value=AIResponse("cannot see it")))
            cog.response_orchestrator = SimpleNamespace(orchestrate_reply=AsyncMock())
            return cog

        def _make_channel_msg(img):
            msg = make_message("what is this?", [img], msg_id=50)
            msg.channel = SimpleNamespace(id=10, typing=lambda: _AsyncTyping())
            return msg

        # 1. Free guild (or stored BYOK key while byok_enabled=0) -> vision off + Free-plan notice
        free_img = image_attachment(1)
        free_cog = _make_cog({"is_premium": 0, "byok_enabled": 0, "byok_gemini_key": "key"})
        await free_cog._generate_message_reply(_make_channel_msg(free_img), guild_id=1, channel_id=10)
        free_img.read.assert_not_awaited()
        sent_response = free_cog.response_orchestrator.orchestrate_reply.await_args.args[1]
        self.assertIn("Vision is disabled on the Free plan", sent_response.text)

        # 2. Active BYOK with DeepSeek key (byok_enabled=1) -> vision enabled + no Free-plan notice
        byok_img = image_attachment(2)
        byok_cog = _make_cog({"is_premium": 0, "byok_enabled": 1, "byok_deepseek_key": "ds-key"})
        await byok_cog._generate_message_reply(_make_channel_msg(byok_img), guild_id=1, channel_id=10)
        byok_img.read.assert_awaited_once()
        sent_byok_response = byok_cog.response_orchestrator.orchestrate_reply.await_args.args[1]
        self.assertNotIn("Vision is disabled on the Free plan", sent_byok_response.text)


class TestBYOKProviderVision(unittest.IsolatedAsyncioTestCase):
    async def test_grok_byok_includes_images_in_openai_compatible_request(self):
        model = GrokModel(
            "grok-4.3",
            {"provider": "grok", "model_id": "grok-4.3", "supports_vision": True},
            clients={},
            default_instruction="System prompt",
        )
        fake_response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="It's a cat"))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=fake_response))
            )
        )
        img_bytes = b"\x89PNGtest"

        with patch("openai.AsyncOpenAI", return_value=fake_client) as mock_ctor:
            res = await model._execute_query(
                [{"data": img_bytes, "mime_type": "image/png"}, "what is this?"],
                custom_key="xai-user-key",
            )

        mock_ctor.assert_called_once_with(api_key="xai-user-key", base_url="https://api.x.ai/v1")
        sent_messages = fake_client.chat.completions.create.await_args.kwargs["messages"]
        user_parts = sent_messages[1]["content"]
        expected_url = f"data:image/png;base64,{base64.b64encode(img_bytes).decode('utf-8')}"
        self.assertIn({"type": "image_url", "image_url": {"url": expected_url}}, user_parts)
        self.assertIn({"type": "text", "text": "what is this?"}, user_parts)
        self.assertEqual(res.text, "It's a cat")

    async def test_gemini_byok_uses_gemini_proxy_url_when_configured(self):
        model = GeminiModel(
            "gemini-3.8-flash",
            {"provider": "gemini", "model_id": "gemini-3.8-flash", "supports_vision": True},
            clients={},
            default_instruction="System prompt",
        )
        fake_response = SimpleNamespace(
            text="A sunset",
            usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=4),
        )
        fake_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=AsyncMock(return_value=fake_response))
            )
        )

        with (
            patch.dict(os.environ, {"GEMINI_PROXY_URL": "https://proxy.example.com/"}, clear=False),
            patch("google.genai.Client", return_value=fake_client) as mock_ctor,
        ):
            res = await model._execute_query(["describe this"], custom_key="gemini-user-key")

        mock_ctor.assert_called_once_with(
            api_key="gemini-user-key",
            http_options={"base_url": "https://proxy.example.com"},
        )
        self.assertEqual(res.text, "A sunset")


if __name__ == "__main__":
    unittest.main()
