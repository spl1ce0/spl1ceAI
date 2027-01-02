import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs.ai.ai import (
    AIResponse,
    AnthropicModel,
    ContextManager,
    GeminiModel,
    GrokModel,
    Model,
    ModelManager,
    OpenAIModel,
)
from cogs.ai.cog import AI
from cogs.ai.context import (
    MAX_AUDIO_ATTACHMENT_BYTES,
    MAX_CONTEXT_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    estimate_audio_tokens,
    estimate_item_tokens,
    estimate_tokens,
    inspect_audio,
    inspect_mp3,
    inspect_ogg,
    is_audio_item,
)


def make_ogg_opus_bytes(duration_seconds: float = 5.0, *, pre_skip: int = 312) -> bytes:
    """Builds a minimal valid two-page Ogg/Opus stream with exact granule duration."""
    def _ogg_page(header_type: int, granule: int, seq: int, payload: bytes) -> bytes:
        segments = []
        rem = len(payload)
        while rem >= 255:
            segments.append(255)
            rem -= 255
        segments.append(rem)
        return (
            b"OggS"
            + bytes([0, header_type])
            + int(granule).to_bytes(8, "little", signed=True)
            + (1).to_bytes(4, "little")
            + seq.to_bytes(4, "little")
            + (0).to_bytes(4, "little")
            + bytes([len(segments)])
            + bytes(segments)
            + payload
        )

    opus_head = (
        b"OpusHead"
        + bytes([1, 1])  # version=1, channels=1
        + pre_skip.to_bytes(2, "little")
        + (48000).to_bytes(4, "little")
        + (0).to_bytes(2, "little")
        + bytes([0])
    )
    end_granule = int(duration_seconds * 48000) + pre_skip
    return _ogg_page(0x02, 0, 0, opus_head) + _ogg_page(0x04, end_granule, 1, b"\x00" * 32)


def make_mp3_bytes(num_frames: int = 10, *, id3v2: bool = False, id3v1: bool = False, xing_frames: int | None = None) -> bytes:
    """Builds a deterministic valid MPEG1 Layer III (128 kbps, 44.1 kHz, stereo) byte stream."""
    # Header bytes: 0xFF 0xFB (sync + MPEG1 + Layer III + no CRC), 0x90 (128 kbps + 44100 Hz + pad=0), 0x00 (stereo)
    # Frame size = 144 * 128000 // 44100 = 417 bytes
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    frame_size = 417
    frames = []
    for i in range(num_frames):
        payload = bytearray(frame_size - 4)
        if i == 0 and xing_frames is not None:
            # MPEG1 stereo side-info is 32 bytes -> Xing tag starts at offset 32 inside payload
            payload[32:36] = b"Xing"
            payload[36:40] = (1).to_bytes(4, "big")  # frames flag
            payload[40:44] = xing_frames.to_bytes(4, "big")
        frames.append(header + bytes(payload))

    out = bytearray()
    if id3v2:
        tag_body = b"TIT2" + b"\x00" * 20
        size = len(tag_body)
        syncsafe = bytes([
            (size >> 21) & 0x7F,
            (size >> 14) & 0x7F,
            (size >> 7) & 0x7F,
            size & 0x7F,
        ])
        out.extend(b"ID3\x03\x00\x00" + syncsafe + tag_body)
    for frame in frames:
        out.extend(frame)
    if id3v1:
        out.extend(b"TAG" + b"\x00" * 125)
    return bytes(out)


def audio_attachment(att_id, filename="voice.mp3", content_type="audio/mpeg", payload=None, size=None):
    data = make_mp3_bytes(20) if payload is None else payload
    return SimpleNamespace(
        id=att_id,
        filename=filename,
        content_type=content_type,
        size=len(data) if size is None else size,
        read=AsyncMock(return_value=data),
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


class TestMP3Inspection(unittest.TestCase):
    def test_valid_cbr_mp3_with_and_without_id3_tags(self):
        # 38 frames at 1152 samples / 44100 Hz ~= 0.99s
        raw = make_mp3_bytes(38)
        info = inspect_mp3(raw)
        self.assertEqual(info.bitrate_kbps, 128)
        self.assertEqual(info.sample_rate, 44100)
        self.assertAlmostEqual(info.duration_seconds, 1.0, delta=0.1)

        tagged = make_mp3_bytes(38, id3v2=True, id3v1=True)
        info_tagged = inspect_mp3(tagged)
        self.assertAlmostEqual(info_tagged.duration_seconds, info.duration_seconds, delta=0.05)

    def test_vbr_xing_header_duration(self):
        # 3828 frames * 1152 / 44100 ~= 100.0 seconds
        vbr = make_mp3_bytes(4, xing_frames=3828)
        info = inspect_mp3(vbr)
        self.assertAlmostEqual(info.duration_seconds, 100.0, delta=0.1)

    def test_invalid_and_corrupted_mp3_rejected(self):
        for bad in (
            b"",
            b"abc",
            b"not an mp3 file at all, just plain text",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 200,
            b"ID3\x03\x00\x00\x00",  # truncated ID3v2
            b"ID3\x03\x00\x00\xFF\x00\x00\x00" + b"\x00" * 20,  # invalid syncsafe
            b"ID3\x03\x00\x00\x00\x00\x00\x20" + b"\x00" * 10,  # ID3 larger than file
        ):
            with self.assertRaises(ValueError):
                inspect_mp3(bad)


    def test_valid_ogg_opus_and_invalid_ogg_rejected(self):
        ogg = make_ogg_opus_bytes(12.5)
        info = inspect_ogg(ogg)
        self.assertEqual(info.sample_rate, 48000)
        self.assertAlmostEqual(info.duration_seconds, 12.5, delta=0.05)

        info_via_dispatch = inspect_audio(ogg, "audio/ogg")
        self.assertAlmostEqual(info_via_dispatch.duration_seconds, 12.5, delta=0.05)

        for bad in (b"", b"OggS" + b"\x00" * 10, b"not an ogg file" * 5, b"OggS\x00\x02" + b"\x00" * 21 + b"\x04FAKE"):
            with self.assertRaises(ValueError):
                inspect_ogg(bad)


class TestAudioMimeAndHistory(unittest.TestCase):
    def test_audio_mime_normalization_and_extension_fallback(self):
        self.assertTrue(ContextManager._is_audio(audio_attachment(1, filename="x.bin", content_type="audio/mpeg; charset=binary")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(2, filename="x.bin", content_type="AUDIO/MP3")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(3, filename="x.bin", content_type="audio/x-mp3")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(4, filename="x.bin", content_type="audio/x-mpeg")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(5, filename="voice-message.ogg", content_type="audio/ogg")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(6, filename="voice.opus", content_type="audio/opus")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(7, filename="CLIP.MP3", content_type="application/octet-stream")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(8, filename="voice-message.ogg", content_type="application/octet-stream")))
        self.assertTrue(ContextManager._is_audio(audio_attachment(9, filename="clip.mp3", content_type=None)))
        self.assertFalse(ContextManager._is_audio(audio_attachment(10, filename="notes.txt", content_type="application/octet-stream")))
        self.assertFalse(ContextManager._is_audio(audio_attachment(11, filename="fake.mp3", content_type="text/plain")))
        self.assertFalse(ContextManager._is_audio(audio_attachment(12, filename="pic.png", content_type="image/png")))
        self.assertEqual(ContextManager._get_audio_mime_type(audio_attachment(13, filename="voice-message.ogg", content_type="audio/ogg")), "audio/ogg")
        self.assertEqual(ContextManager._get_audio_mime_type(audio_attachment(14, filename="voice-message.ogg", content_type="application/octet-stream")), "audio/ogg")
        self.assertEqual(ContextManager._get_audio_mime_type(audio_attachment(15, filename="song.mp3", content_type="audio/x-mpeg")), "audio/mpeg")

    def test_format_history_labels_audio_attachments(self):
        msg = make_message("listen to this", [audio_attachment(1, filename="note.mp3")], msg_id=1)
        formatted = ContextManager.format_history([msg])
        self.assertIn("[Audio Attachment: note.mp3]", formatted)


class TestAudioBudgetingAndLimits(unittest.IsolatedAsyncioTestCase):
    async def test_direct_mp3_survives_busy_chat_history_within_budget(self):
        # 2-minute VBR MP3 (~3,840 tokens)
        mp3_payload = make_mp3_bytes(4, xing_frames=4594)
        att = audio_attachment(1, filename="memo.mp3", payload=mp3_payload)
        history = [make_message(f"history message {i} " + ("chat " * 140), msg_id=100 + i) for i in range(30)]
        trigger = make_message("transcribe this", [att], msg_id=999)

        warnings = []
        contents = await ContextManager.prepare_contents(
            trigger, history, "Reply to the user's question from Alice: transcribe this",
            enable_vision=True, enable_audio=True, audio_warnings=warnings,
        )
        self.assertEqual(warnings, [])

        model = _RecordingModel(supports_vision=True, supports_audio=True)
        await model.query(contents, custom_prompt="Be concise.")

        sent, custom_prompt = model.calls[0]
        audio_items = [item for item in sent if is_audio_item(item)]
        self.assertEqual(len(audio_items), 1)
        self.assertEqual(audio_items[0]["mime_type"], "audio/mpeg")
        self.assertIn("history message 29", sent[-1])
        self.assertTrue(sent[-1].endswith("transcribe this"))

        total = estimate_tokens(model._get_system_instructions(custom_prompt)) + REQUEST_OVERHEAD_TOKENS
        total += sum(estimate_item_tokens(item) for item in sent)
        self.assertLessEqual(total, MAX_CONTEXT_TOKENS)

    async def test_oversized_mp3_not_downloaded_and_reports_warning(self):
        huge = audio_attachment(1, filename="huge.mp3", size=MAX_AUDIO_ATTACHMENT_BYTES + 1)
        warnings = []
        contents = await ContextManager.prepare_contents(
            make_message("summarize", [huge], msg_id=10),
            [],
            "summarize",
            enable_audio=True,
            audio_warnings=warnings,
        )
        huge.read.assert_not_awaited()
        self.assertFalse(any(is_audio_item(item) for item in contents))
        self.assertTrue(any("8 MB" in w for w in warnings))
        self.assertTrue(any("8 MB" in item for item in contents if isinstance(item, str)))

    async def test_corrupted_mp3_adds_context_note_and_user_warning(self):
        corrupt = audio_attachment(1, filename="broken.mp3", payload=b"definitely not mp3 bytes")
        warnings = []
        contents = await ContextManager.prepare_contents(
            make_message("what does this say?", [corrupt], msg_id=10),
            [],
            "what does this say?",
            enable_audio=True,
            audio_warnings=warnings,
        )
        corrupt.read.assert_awaited_once()
        self.assertFalse(any(is_audio_item(item) for item in contents))
        self.assertTrue(any("corrupted" in w.lower() for w in warnings))
        self.assertTrue(any("corrupted" in item.lower() for item in contents if isinstance(item, str)))

    async def test_too_long_mp3_rejected_with_duration_warning(self):
        # 5 minutes (~11,484 frames at 44.1 kHz)
        long_mp3 = make_mp3_bytes(4, xing_frames=11484)
        att = audio_attachment(1, filename="podcast.mp3", payload=long_mp3)
        warnings = []
        contents = await ContextManager.prepare_contents(
            make_message("summarize", [att], msg_id=10),
            [],
            "summarize",
            enable_audio=True,
            audio_warnings=warnings,
        )
        self.assertFalse(any(is_audio_item(item) for item in contents))
        self.assertTrue(any("too long" in w.lower() for w in warnings))

    async def test_audio_download_error_produces_warning_without_crashing(self):
        att = audio_attachment(1, filename="flaky.mp3")
        att.read = AsyncMock(side_effect=RuntimeError("CDN timeout"))
        warnings = []
        contents = await ContextManager.prepare_contents(
            make_message("listen", [att], msg_id=10),
            [],
            "listen",
            enable_audio=True,
            audio_warnings=warnings,
        )
        self.assertFalse(any(is_audio_item(item) for item in contents))
        self.assertTrue(any("Couldn't download" in w for w in warnings))


class TestAudioGatingAndCog(unittest.IsolatedAsyncioTestCase):
    async def test_free_tier_direct_mp3_adds_disabled_note_without_downloading(self):
        att = audio_attachment(1, filename="voice.mp3")
        contents = await ContextManager.prepare_contents(
            make_message("", [att], msg_id=10),
            [],
            "Reply to this message from Alice: ",
            enable_vision=False,
            enable_audio=False,
        )
        att.read.assert_not_awaited()
        self.assertIn(ContextManager.AUDIO_DISABLED_CONTEXT_NOTE, contents)
        self.assertFalse(any(is_audio_item(item) for item in contents))

    async def test_free_tier_ambient_history_mp3_does_not_add_disabled_note(self):
        hist_att = audio_attachment(1, filename="old.mp3")
        history = [make_message("check this out", [hist_att], msg_id=5)]
        trigger = make_message("hey bot what time is it", [], msg_id=10)

        contents = await ContextManager.prepare_contents(
            trigger, history, "hey bot what time is it", enable_vision=False, enable_audio=False
        )
        hist_att.read.assert_not_awaited()
        self.assertNotIn(ContextManager.AUDIO_DISABLED_CONTEXT_NOTE, contents)

    async def test_cog_audio_gating_corrupted_note_and_unsupported_model_notice(self):
        class _AsyncTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def _make_cog(guild_settings, ai_response):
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
            cog.model_manager = SimpleNamespace(execute=AsyncMock(return_value=ai_response))
            cog.response_orchestrator = SimpleNamespace(orchestrate_reply=AsyncMock())
            return cog

        def _make_channel_msg(att, text=""):
            msg = make_message(text, [att], msg_id=50)
            msg.channel = SimpleNamespace(id=10, typing=lambda: _AsyncTyping())
            return msg

        # 1. Free tier audio-only message -> answers normally + appends Free-plan audio notice
        free_att = audio_attachment(1)
        free_cog = _make_cog({"is_premium": 0, "byok_enabled": 0}, AIResponse("I can't hear audio right now."))
        await free_cog._generate_message_reply(_make_channel_msg(free_att, ""), guild_id=1, channel_id=10)
        free_att.read.assert_not_awaited()
        sent_free = free_cog.response_orchestrator.orchestrate_reply.await_args.args[1]
        self.assertIn("Audio input is disabled on the Free plan", sent_free.text)

        # 2. Premium with corrupted MP3 -> AI still answers + warning note appended
        bad_att = audio_attachment(2, filename="corrupt.mp3", payload=b"garbage")
        prem_cog = _make_cog({"is_premium": 1}, AIResponse("Looks like the file couldn't be read."))
        await prem_cog._generate_message_reply(_make_channel_msg(bad_att, "transcribe"), guild_id=1, channel_id=10)
        bad_att.read.assert_awaited_once()
        sent_bad = prem_cog.response_orchestrator.orchestrate_reply.await_args.args[1]
        self.assertIn("corrupt.mp3", sent_bad.text)
        self.assertIn("corrupted", sent_bad.text.lower())

        # 3. BYOK non-audio model -> appends unsupported-model notice
        good_att = audio_attachment(3, filename="voice.mp3")
        byok_resp = AIResponse("Couldn't hear it.", display_name="Claude Sonnet 5", audio_unsupported=True)
        byok_cog = _make_cog({"is_premium": 0, "byok_enabled": 1, "byok_anthropic_key": "sk-ant"}, byok_resp)
        await byok_cog._generate_message_reply(_make_channel_msg(good_att, "listen"), guild_id=1, channel_id=10)
        good_att.read.assert_awaited_once()
        sent_byok = byok_cog.response_orchestrator.orchestrate_reply.await_args.args[1]
        self.assertIn("Audio input isn't supported by Claude Sonnet 5", sent_byok.text)

    async def test_ask_command_uses_attachment_param_and_logs_ask_audio(self):
        class _AsyncTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        cog = object.__new__(AI)
        cog.bot = SimpleNamespace(
            settings_cache={1: {"is_premium": 1}},
            user=SimpleNamespace(id=999, display_name="spl1ceAI"),
            db_manager=SimpleNamespace(
                check_ai_quota_allowance=AsyncMock(return_value=(True, "ok", {})),
                record_guild_ai_usage=AsyncMock(),
                log_ai_transaction=AsyncMock(),
            ),
        )
        cog.active_summons = {}
        cog.warning_counters = {}
        cog._get_chat_history = AsyncMock(return_value=[])
        cog.model_manager = SimpleNamespace(execute=AsyncMock(return_value=AIResponse("Transcript: hello")))
        cog.response_orchestrator = SimpleNamespace(orchestrate_reply=AsyncMock())

        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1, get_member=lambda uid: None),
            channel=SimpleNamespace(id=10),
            author=SimpleNamespace(id=42, display_name="Bob"),
            message=SimpleNamespace(attachments=[], reference=None, guild=None),
            defer=AsyncMock(),
            typing=lambda: _AsyncTyping(),
        )
        mp3 = audio_attachment(10, filename="clip.mp3")
        await AI.ask.callback(cog, ctx, "transcribe this", attachment=mp3)

        mp3.read.assert_awaited_once()
        executed_contents = cog.model_manager.execute.await_args.args[1]
        self.assertTrue(any(is_audio_item(item) for item in executed_contents))
        log_kwargs = cog.bot.db_manager.log_ai_transaction.await_args.kwargs
        self.assertEqual(log_kwargs["trigger_type"], "ask_audio")

    async def test_discord_voice_message_requires_explicit_trigger_and_sends_ogg(self):
        import discord

        class _AsyncTyping:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        cog = object.__new__(AI)
        cog.bot = SimpleNamespace(
            settings_cache={1: {"is_premium": 1, "cbc_enabled": 1, "cbc_channels": [10]}},
            user=SimpleNamespace(id=999, display_name="spl1ceAI"),
            get_context=AsyncMock(return_value=SimpleNamespace(guild=None)),
            db_manager=SimpleNamespace(
                check_ai_quota_allowance=AsyncMock(return_value=(True, "ok", {})),
                record_guild_ai_usage=AsyncMock(),
                log_ai_transaction=AsyncMock(),
            ),
        )
        cog.active_summons = {20: {"expiry": 9999999999, "tokens": 0}}
        cog.warning_counters = {}
        cog._get_chat_history = AsyncMock(return_value=[])
        cog.model_manager = SimpleNamespace(execute=AsyncMock(return_value=AIResponse("Heard your voice note!")))
        cog.response_orchestrator = SimpleNamespace(orchestrate_reply=AsyncMock())

        ogg_bytes = make_ogg_opus_bytes(4.0)
        voice_att = audio_attachment(20, filename="voice-message.ogg", content_type="audio/ogg", payload=ogg_bytes)
        voice_att.duration = 4.0

        def _make_voice_msg(channel_id, *, reply_author_id=None, mentioned=False):
            reference = None
            msg_type = discord.MessageType.default
            if reply_author_id is not None:
                ref_msg = SimpleNamespace(
                    id=50,
                    content="How can I help?",
                    author=SimpleNamespace(id=reply_author_id, display_name="spl1ceAI", bot=(reply_author_id == 999)),
                    attachments=[],
                    reference=None,
                )
                reference = SimpleNamespace(message_id=50, resolved=ref_msg)
                msg_type = discord.MessageType.reply
            msg = SimpleNamespace(
                id=77,
                content="",
                author=SimpleNamespace(id=1, display_name="Marcelo", bot=False),
                guild=SimpleNamespace(id=1, self_role=None, get_member=lambda uid: None),
                channel=SimpleNamespace(id=channel_id, typing=lambda: _AsyncTyping()),
                attachments=[voice_att],
                mentions=[cog.bot.user] if mentioned else [],
                role_mentions=[],
                reference=reference,
                type=msg_type,
                flags=SimpleNamespace(voice=True),
                is_system=lambda: False,
            )
            return msg

        # Unprompted voice message in configured chatbot channel does NOT trigger
        should_in_cbc, _, is_cbc = await cog._parse_message_triggers(_make_voice_msg(10))
        self.assertFalse(should_in_cbc)
        self.assertTrue(is_cbc)

        # Unprompted voice message in actively summoned channel does NOT trigger
        should_in_summon, is_summoned, _ = await cog._parse_message_triggers(_make_voice_msg(20))
        self.assertFalse(should_in_summon)
        self.assertTrue(is_summoned)

        # Voice message replying to another human in a chatbot channel does NOT trigger
        should_human_reply, _, is_cbc = await cog._parse_message_triggers(_make_voice_msg(10, reply_author_id=2))
        self.assertFalse(should_human_reply)
        self.assertTrue(is_cbc)

        # Voice message replying to the bot in a chatbot channel DOES trigger
        reply_to_bot_msg = _make_voice_msg(10, reply_author_id=999)
        should_bot_reply, _, is_cbc = await cog._parse_message_triggers(reply_to_bot_msg)
        self.assertTrue(should_bot_reply)
        self.assertTrue(is_cbc)

        # Voice message mentioning the bot in a chatbot channel DOES trigger
        should_mentioned, _, is_cbc = await cog._parse_message_triggers(_make_voice_msg(10, mentioned=True))
        self.assertTrue(should_mentioned)
        self.assertTrue(is_cbc)

        # Voice message replying to the bot outside chatbot/summon channels does NOT trigger
        should_outside, _, _ = await cog._parse_message_triggers(_make_voice_msg(99, reply_author_id=999))
        self.assertFalse(should_outside)

        # Sends audio/ogg bytes + non-empty voice prompt to model when triggered via reply
        await cog._generate_message_reply(reply_to_bot_msg, guild_id=1, channel_id=10, trigger_type="cbc")
        voice_att.read.assert_awaited_once()
        sent_contents = cog.model_manager.execute.await_args.args[1]
        audio_items = [item for item in sent_contents if is_audio_item(item)]
        self.assertEqual(len(audio_items), 1)
        self.assertEqual(audio_items[0]["mime_type"], "audio/ogg")
        self.assertIn("voice message", sent_contents[-1].lower())


class TestProviderAudioRouting(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_sends_mp3_as_inline_audio_part_including_byok_proxy(self):
        model = GeminiModel(
            "gemini-3.8-flash",
            {"provider": "gemini", "model_id": "gemini-3.8-flash", "supports_vision": True, "supports_audio": True},
            clients={},
            default_instruction="System prompt",
        )
        fake_response = SimpleNamespace(
            text="The clip says hello.",
            usage_metadata=SimpleNamespace(prompt_token_count=200, candidates_token_count=10),
        )
        fake_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=AsyncMock(return_value=fake_response))
            )
        )
        mp3_bytes = make_mp3_bytes(10)
        audio_item = {
            "type": "audio",
            "data": mp3_bytes,
            "mime_type": "audio/mpeg",
            "filename": "hello.mp3",
            "duration_seconds": 0.26,
            "estimated_tokens": estimate_audio_tokens(0.26),
        }

        with (
            patch.dict(os.environ, {"GEMINI_PROXY_URL": "https://worker.example.com/"}, clear=False),
            patch("google.genai.Client", return_value=fake_client) as mock_ctor,
        ):
            res = await model.query([audio_item, "transcribe this"], custom_key="gemini-key")

        mock_ctor.assert_called_once_with(
            api_key="gemini-key",
            http_options={"base_url": "https://worker.example.com"},
        )
        sent_contents = fake_client.aio.models.generate_content.await_args.kwargs["contents"]
        audio_parts = [p for p in sent_contents if getattr(p, "inline_data", None) is not None]
        self.assertEqual(len(audio_parts), 1)
        self.assertEqual(audio_parts[0].inline_data.mime_type, "audio/mpeg")
        self.assertEqual(audio_parts[0].inline_data.data, mp3_bytes)
        self.assertFalse(res.audio_unsupported)
        self.assertEqual(res.text, "The clip says hello.")

    async def test_non_audio_providers_omit_mp3_with_note_and_never_encode_as_image(self):
        mp3_bytes = make_mp3_bytes(5)
        audio_item = {"type": "audio", "data": mp3_bytes, "mime_type": "audio/mpeg", "filename": "clip.mp3"}

        # OpenAI
        openai_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="No audio."))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )
        openai_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=openai_resp)))
        )
        openai_model = OpenAIModel(
            "gpt-5.6-luna",
            {"provider": "openai", "name": "GPT-5.6 Luna", "model_id": "gpt-5.6-luna", "supports_vision": True, "supports_audio": False},
            clients={"openai": openai_client},
            default_instruction="System prompt",
        )
        res = await openai_model.query([audio_item, "listen"])
        self.assertTrue(res.audio_unsupported)
        sent_msgs = openai_client.chat.completions.create.await_args.kwargs["messages"]
        user_parts = sent_msgs[1]["content"]
        self.assertFalse(any(p.get("type") in ("image_url", "input_image") for p in user_parts))
        self.assertTrue(any("does not support audio input" in p.get("text", "") for p in user_parts))

        # Anthropic
        anthropic_resp = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="No audio.")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )
        anthropic_client = SimpleNamespace(
            messages=SimpleNamespace(create=AsyncMock(return_value=anthropic_resp))
        )
        anthropic_model = AnthropicModel(
            "claude-sonnet-5",
            {"provider": "anthropic", "name": "Claude Sonnet 5", "model_id": "claude-sonnet-5", "supports_vision": True, "supports_audio": False},
            clients={"anthropic": anthropic_client},
            default_instruction="System prompt",
        )
        res_ant = await anthropic_model.query([audio_item, "listen"])
        self.assertTrue(res_ant.audio_unsupported)
        ant_parts = anthropic_client.messages.create.await_args.kwargs["messages"][0]["content"]
        self.assertFalse(any(p.get("type") == "image" for p in ant_parts))
        self.assertTrue(any("does not support audio input" in p.get("text", "") for p in ant_parts))

        # Grok BYOK (OpenAI-compatible helper)
        grok_parts = GrokModel._build_openai_user_content([audio_item, "listen"])
        self.assertFalse(any(p.get("type") == "image_url" for p in grok_parts))

    async def test_failover_preserves_audio_for_audio_capable_backup(self):
        primary = _RecordingModel(supports_vision=True, supports_audio=False)
        primary._execute_query = AsyncMock(side_effect=RuntimeError("Transient failure"))
        backup = _RecordingModel(supports_vision=True, supports_audio=True)

        manager = object.__new__(ModelManager)
        manager.models = {"primary": primary, "backup": backup}
        manager.pipeline = ["primary", "backup"]

        audio_item = {"type": "audio", "data": make_mp3_bytes(5), "mime_type": "audio/mpeg", "filename": "clip.mp3"}
        original = [audio_item, "transcribe"]
        res = await manager.execute({}, original)

        self.assertTrue(res.failover_occurred)
        self.assertFalse(res.audio_unsupported)
        backup_sent, _ = backup.calls[0]
        self.assertTrue(any(is_audio_item(item) for item in backup_sent))
        self.assertEqual(len(original), 2)

    def test_models_json_sets_supports_audio_for_gemini_only(self):
        models_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cogs", "ai", "models.json")
        with open(models_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for key, cfg in data.items():
            if key in ("pipeline", "default_instruction"):
                continue
            self.assertIn("supports_audio", cfg, f"Missing supports_audio on {key}")
            if cfg["provider"] == "gemini":
                self.assertTrue(cfg["supports_audio"], f"Expected supports_audio=True on {key}")
            else:
                self.assertFalse(cfg["supports_audio"], f"Expected supports_audio=False on {key}")


if __name__ == "__main__":
    unittest.main()
