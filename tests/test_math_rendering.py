import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord import ui
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cogs.ai.ai import AIResponse, ContextManager, ResponseHandler
from cogs.ai.math_renderer import (
    CARD_BG_COLOR,
    MAX_CARD_WIDTH,
    MIN_CARD_WIDTH,
    convert_inline_math_in_text,
    latex_to_unicode,
    parse_math_segments,
    render_latex_to_png,
    render_math_segments,
)


class TestLatexToUnicode(unittest.TestCase):
    def test_basic_polynomials_and_scripts(self):
        self.assertEqual(latex_to_unicode(r"x^2 + 2x + 1 = 0"), "x² + 2x + 1 = 0")
        self.assertEqual(latex_to_unicode(r"a_{n+1} = a_n + 1"), "aₙ₊₁ = aₙ + 1")

    def test_fractions_and_roots(self):
        self.assertEqual(
            latex_to_unicode(r"\frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"),
            "(-b ± √(b² - 4ac))/(2a)",
        )
        self.assertEqual(latex_to_unicode(r"\frac{1}{2}"), "1/2")
        self.assertEqual(latex_to_unicode(r"\sqrt[3]{27} = 3"), "∛27 = 3")

    def test_symbols_greek_and_blackboard(self):
        self.assertEqual(
            latex_to_unicode(r"x \in \mathbb{R}, \theta \le \frac{\pi}{2}"),
            "x ∈ ℝ, θ ≤ π/2",
        )
        self.assertEqual(latex_to_unicode(r"A \implies B \iff C"), "A ⇒ B ⇔ C")
        self.assertEqual(latex_to_unicode(r"\vec{F} = m\vec{a}"), "F⃗ = ma⃗")

    def test_environments_fallback_cleanly(self):
        self.assertEqual(
            latex_to_unicode(r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}"),
            "[1, 2; 3, 4]",
        )
        self.assertEqual(
            latex_to_unicode(r"\begin{cases} x^2 & x \ge 0 \\ -x & x < 0 \end{cases}"),
            "x² (x ≥ 0); -x (x < 0)",
        )


class TestInlineAndCodeProtection(unittest.TestCase):
    def test_inline_math_converts_while_preserving_currency_and_code(self):
        text = (
            r"Area is $\pi r^2$ and root is \(\sqrt{x}\). "
            r"Tickets cost $5 to $10 or $15-$20. "
            r"Code: `$x^2$` and ```python\nval = '$$a/b$$'\n```"
        )
        out = convert_inline_math_in_text(text)
        self.assertIn("Area is π r² and root is √x.", out)
        self.assertIn("Tickets cost $5 to $10 or $15-$20.", out)
        self.assertIn("`$x^2$`", out)
        self.assertIn("val = '$$a/b$$'", out)

    def test_parse_merges_adjacent_block_equations_and_skips_code_blocks(self):
        text = (
            "intro $x^2$\n"
            "$$a = 1$$\n"
            "$$b = 2$$\n"
            "```tex\n$$ignored$$\n```\n"
            r"\[c = \frac{1}{2}\]"
        )
        segs = parse_math_segments(text)
        eq_segs = [s for s in segs if s.kind == "equation"]
        text_segs = [s for s in segs if s.kind == "text"]
        self.assertEqual(len(eq_segs), 2)
        self.assertIn(r"\\", eq_segs[0].latex)
        self.assertEqual(eq_segs[1].latex, r"c = \frac{1}{2}")
        self.assertTrue(any("$$ignored$$" in s.content for s in text_segs))
        self.assertTrue(any("intro x²" in s.content for s in text_segs))


class TestMatplotlibPngRenderer(unittest.TestCase):
    def test_renders_standard_and_normalized_latex_to_dark_png(self):
        exprs = [
            r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}",
            r"\int_{-\infty}^{\infty} e^{-x^2}\,dx = \sqrt{\pi}",
            r"\boxed{a \le b \implies c \ne d}",
            r"\begin{aligned} m\frac{d^2 x}{dt^2} + kx &= 0 \\ \omega_0 &= \sqrt{\frac{k}{m}} \end{aligned}",
        ]
        for expr in exprs:
            png = render_latex_to_png(expr)
            self.assertIsNotNone(png, f"Expected PNG render for {expr}")
            img = Image.open(io.BytesIO(png))
            self.assertGreaterEqual(img.width, MIN_CARD_WIDTH)
            self.assertLessEqual(img.width, MAX_CARD_WIDTH)
            self.assertGreater(img.height, 40)
            # Inside padding should match dark Discord background
            self.assertEqual(img.getpixel((5, 5)), CARD_BG_COLOR[:3])

    def test_unsupported_environment_returns_none_cleanly(self):
        self.assertIsNone(render_latex_to_png(r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}"))
        self.assertIsNone(render_latex_to_png(r"\begin{cases} x & x \ge 0 \\ -x & x < 0 \end{cases}"))
        self.assertIsNone(render_latex_to_png(""))


class TestResponseHandlerMathDelivery(unittest.IsolatedAsyncioTestCase):
    def _make_target(self, guild_id: int = 123):
        channel = SimpleNamespace(send=AsyncMock())
        target = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id),
            channel=channel,
            reply=AsyncMock(),
            send=AsyncMock(),
        )
        return target

    def _make_bot(self, guild_id: int = 123, **overrides):
        settings = {
            "footer_show_icon": 0,
            "footer_show_name": 1,
            "footer_show_tokens": 0,
            "footer_show_latency": 0,
            "reply_ping": 1,
        }
        settings.update(overrides)
        return SimpleNamespace(settings_cache={guild_id: settings})

    async def test_plain_text_without_math_stays_plain_message(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        resp = AIResponse("just a normal reply costing $5 to $10", model_name="gemini-3.8-flash", display_name="Gemini 3.8 Flash")

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        args, kwargs = target.reply.await_args
        self.assertIn("just a normal reply costing $5 to $10", args[0])
        self.assertNotIn("view", kwargs)

    async def test_inline_only_math_uses_plain_message_with_unicode(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        resp = AIResponse(r"the area is $\pi r^2$ and $\theta \le \pi/2$", model_name="gemini-3.8-flash", display_name="Gemini 3.8 Flash")

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        args, kwargs = target.reply.await_args
        self.assertIn("the area is π r² and θ ≤ π/2", args[0])
        self.assertNotIn("view", kwargs)

    async def test_scattered_block_equations_use_interleaved_components_v2(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        reply_text = (
            r"first compute Newton's 2nd law with mass $m$:"
            "\n"
            r"$$m\frac{d^2 x}{dt^2} + c\frac{dx}{dt} + kx = 0$$"
            "\n"
            r"then define the damping ratio:"
            "\n"
            r"$$\zeta = \frac{c}{2\sqrt{mk}}$$"
            "\n"
            r"when $\zeta < 1$ it oscillates."
        )
        resp = AIResponse(reply_text, model_name="gemini-3.8-flash", display_name="Gemini 3.8 Flash")

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        target.channel.send.assert_not_awaited()
        args, kwargs = target.reply.await_args
        self.assertEqual(args, ())
        view = kwargs["view"]
        files = kwargs["files"]
        self.assertIsInstance(view, ui.LayoutView)
        self.assertEqual(len(files), 2)

        # Verify alternating TextDisplay -> MediaGallery -> TextDisplay -> MediaGallery -> TextDisplay
        children = view.children
        self.assertEqual(len(children), 5)
        self.assertIsInstance(children[0], ui.TextDisplay)
        self.assertIn("mass m:", children[0].content)
        self.assertIsInstance(children[1], ui.MediaGallery)
        self.assertIsInstance(children[2], ui.TextDisplay)
        self.assertIn("damping ratio:", children[2].content)
        self.assertIsInstance(children[3], ui.MediaGallery)
        self.assertIsInstance(children[4], ui.TextDisplay)
        self.assertIn("when ζ < 1 it oscillates.", children[4].content)
        self.assertIn("-# Gemini 3.8 Flash", children[4].content)

        # Verify serialized payload stays under Discord's V2 limits and omits ALT descriptions
        payload = view.to_components()
        self.assertEqual([c["type"] for c in payload], [10, 12, 10, 12, 10])
        self.assertNotIn("description", payload[1]["items"][0])
        self.assertNotIn("description", payload[3]["items"][0])
        self.assertLessEqual(view.total_children_count, 40)

    async def test_failed_block_render_falls_back_to_unicode_plain_message(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        resp = AIResponse(
            r"here is the matrix: $$\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}$$",
            model_name="gemini-3.8-flash",
            display_name="Gemini 3.8 Flash",
        )

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        args, kwargs = target.reply.await_args
        self.assertNotIn("view", kwargs)
        self.assertIn("[1, 2; 3, 4]", args[0])
        self.assertNotIn(r"\begin{pmatrix}", args[0])

    async def test_preserves_generated_image_alongside_math_equations(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        img_buf = io.BytesIO()
        Image.new("RGB", (16, 16), (0, 128, 255)).save(img_buf, format="PNG")
        resp = AIResponse(
            r"formula: $$E = mc^2$$",
            model_name="gemini-3.8-flash",
            display_name="Gemini 3.8 Flash",
            image_bytes=img_buf.getvalue(),
            image_filename="generated_image.png",
        )

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        _, kwargs = target.reply.await_args
        self.assertEqual(len(kwargs["files"]), 2)
        self.assertEqual([f.filename for f in kwargs["files"]], ["equation_1.png", "generated_image.png"])

    async def test_many_equations_paginate_within_discord_limits(self):
        bot = self._make_bot()
        handler = ResponseHandler(bot)
        target = self._make_target()
        # 10 distinct block equations interleaved with text -> exceeds 8 files/msg limit
        blocks = [f"step {i}:\n$$x_{i} = \\frac{{{i}}}{{2}}$$" for i in range(1, 11)]
        resp = AIResponse("\n".join(blocks), model_name="gemini-3.8-flash", display_name="Gemini 3.8 Flash")

        await handler.orchestrate_reply(target, resp)

        target.reply.assert_awaited_once()
        self.assertGreaterEqual(target.channel.send.await_count, 1)

        all_calls = [target.reply.await_args] + list(target.channel.send.await_args_list)
        total_files = 0
        for _, kwargs in all_calls:
            view = kwargs["view"]
            files = kwargs["files"]
            self.assertLessEqual(len(files), 10)
            self.assertLessEqual(view.total_children_count, 40)
            text_chars = sum(len(c.content) for c in view.children if isinstance(c, ui.TextDisplay))
            self.assertLessEqual(text_chars, 4000)
            total_files += len(files)
        self.assertEqual(total_files, 10)


class TestContextHistoryV2Extraction(unittest.TestCase):
    def test_format_history_reads_components_v2_text_and_equation_descriptions(self):
        bot_user = SimpleNamespace(id=999, display_name="spl1ceAI", bot=True)
        v2_msg = SimpleNamespace(
            author=bot_user,
            guild=None,
            content="",
            attachments=[],
            reference=None,
            components=[
                SimpleNamespace(content="first compute:"),
                SimpleNamespace(items=[SimpleNamespace(description="x = (-b ± √(b² - 4ac))/(2a)")]),
                SimpleNamespace(content="that gives both roots."),
            ],
        )

        formatted = ContextManager.format_history([v2_msg], bot_user=bot_user)
        self.assertIn("[You (spl1ceAI)]:", formatted)
        self.assertIn("first compute:", formatted)
        self.assertIn("x = (-b ± √(b² - 4ac))/(2a)", formatted)
        self.assertIn("that gives both roots.", formatted)


if __name__ == "__main__":
    unittest.main()
