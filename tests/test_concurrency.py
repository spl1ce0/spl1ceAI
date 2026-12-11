import asyncio
import datetime
import io
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from cogs.ai.ai import ContextManager
from cogs.analytics.charts import (
    generate_ai_traffic_chart,
    generate_errors_chart,
    generate_servers_chart,
    generate_uptime_chart,
)
from cogs.analytics.containers.ai import AnalyticsAIContainer
from cogs.analytics.containers.errors import AnalyticsErrorsContainer
from cogs.analytics.containers.servers import AnalyticsServersContainer
from cogs.analytics.containers.uptime import AnalyticsUptimeContainer
from cogs.utils import quote_card


def _make_png_bytes(color=(64, 128, 255, 255), size=(24, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeBinaryResponse:
    def __init__(self, status: int, data: bytes):
        self.status = status
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self):
        return self._data


class _FakeWebSession:
    def __init__(self, routes: dict[str, _FakeBinaryResponse]):
        self.routes = routes

    def get(self, url: str, **kwargs):
        return self.routes.get(url, _FakeBinaryResponse(404, b""))


class TestAnalyticsChartOffloading(unittest.IsolatedAsyncioTestCase):
    async def test_all_charts_render_safely_in_parallel_worker_threads(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        ts_iso = now.isoformat()
        ts_hour = now.strftime("%Y-%m-%d %H:00")

        snapshots = [(1, 10.0, 20.0, 30.0, 50, ts_iso)] * 6
        growth = [(ts_iso, 3), (ts_iso, 5), (ts_iso, 6), (ts_iso, 7), (ts_iso, 8)]
        errors = [(ts_hour, 2)]
        traffic = [(ts_hour, 14)]

        results = await asyncio.gather(
            asyncio.to_thread(generate_uptime_chart, snapshots),
            asyncio.to_thread(generate_servers_chart, growth, "1d", 8),
            asyncio.to_thread(generate_errors_chart, errors),
            asyncio.to_thread(generate_ai_traffic_chart, traffic),
            asyncio.to_thread(generate_uptime_chart, snapshots),
            asyncio.to_thread(generate_servers_chart, growth, "1w", 8),
        )

        buffers = [results[0][0], results[1], results[2], results[3], results[4][0], results[5]]
        for buf in buffers:
            raw = buf.getvalue()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(io.BytesIO(raw)) as img:
                self.assertGreater(img.width, 100)
                self.assertGreater(img.height, 50)

    async def test_analytics_containers_offload_chart_rendering_to_worker_thread(self):
        main_thread_id = threading.get_ident()
        observed_threads: dict[str, int] = {}

        def _wrap(name, fn):
            def _wrapped(*args, **kwargs):
                observed_threads[name] = threading.get_ident()
                return fn(*args, **kwargs)
            return _wrapped

        now = datetime.datetime.now(datetime.timezone.utc)
        db = SimpleNamespace(
            get_analytics_home_summary=AsyncMock(return_value={"hourly_snapshots": [(1, 1, 1, 1, 10, now.isoformat())]}),
            get_guild_analytics_summary=AsyncMock(return_value={"total_joins": 2, "total_leaves": 0, "recent_events": []}),
            get_server_growth_history=AsyncMock(return_value=[(now.isoformat(), 4)]),
            get_ai_analytics_summary=AsyncMock(return_value={"hourly_traffic": [(now.strftime("%Y-%m-%d %H:00"), 5)]}),
            get_error_analytics_summary=AsyncMock(return_value={"hourly_errors": [(now.strftime("%Y-%m-%d %H:00"), 1)]}),
        )
        bot = SimpleNamespace(
            db_manager=db,
            guilds=[SimpleNamespace(member_count=10)],
            latency=0.042,
            start_time=now,
        )
        view = SimpleNamespace(bot=bot)

        with (
            patch("cogs.analytics.containers.uptime.generate_uptime_chart", side_effect=_wrap("uptime", generate_uptime_chart)),
            patch("cogs.analytics.containers.servers.generate_servers_chart", side_effect=_wrap("servers", generate_servers_chart)),
            patch("cogs.analytics.containers.ai.generate_ai_traffic_chart", side_effect=_wrap("ai", generate_ai_traffic_chart)),
            patch("cogs.analytics.containers.errors.generate_errors_chart", side_effect=_wrap("errors", generate_errors_chart)),
        ):
            uptime_c = await AnalyticsUptimeContainer.create(view)
            servers_c = await AnalyticsServersContainer.create(view, timeframe="1d")
            ai_c = await AnalyticsAIContainer.create(view)
            errors_c = await AnalyticsErrorsContainer.create(view)

        self.assertIsNotNone(uptime_c.file)
        self.assertIsNotNone(servers_c.file)
        self.assertIsNotNone(ai_c.file)
        self.assertIsNotNone(errors_c.file)
        self.assertEqual(set(observed_threads.keys()), {"uptime", "servers", "ai", "errors"})
        for name, tid in observed_threads.items():
            self.assertNotEqual(tid, main_thread_id, f"{name} chart ran on the event loop thread")


class TestQuoteCardOffThreadDecoding(unittest.IsolatedAsyncioTestCase):
    async def test_avatar_and_emoji_decoding_runs_off_event_loop(self):
        main_thread_id = threading.get_ident()
        decode_threads: list[int] = []
        orig_decode = quote_card._decode_image_rgba

        def _tracking_decode(data: bytes) -> Image.Image:
            decode_threads.append(threading.get_ident())
            return orig_decode(data)

        png_bytes = _make_png_bytes()
        avatar_url = "https://cdn.discordapp.com/avatars/1/test.png"
        emoji_url = quote_card.DISCORD_EMOJI_CDN.format(emoji_id="999")
        session = _FakeWebSession(
            {
                avatar_url: _FakeBinaryResponse(200, png_bytes),
                emoji_url: _FakeBinaryResponse(200, png_bytes),
            }
        )

        with patch.object(quote_card, "_decode_image_rgba", side_effect=_tracking_decode):
            avatar_img = await quote_card.download_avatar(session, avatar_url)
            emoji_imgs = await quote_card.fetch_emoji_images(session, ["Hello <:cool:999>"])

        self.assertEqual(avatar_img.mode, "RGBA")
        self.assertIn(("discord", "999"), emoji_imgs)
        self.assertEqual(emoji_imgs[("discord", "999")].mode, "RGBA")
        self.assertEqual(len(decode_threads), 2)
        for tid in decode_threads:
            self.assertNotEqual(tid, main_thread_id)


class TestParallelAttachmentDownloads(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_contents_downloads_attachments_concurrently_and_preserves_order(self):
        in_flight = 0
        max_in_flight = 0
        both_started = asyncio.Event()

        def _make_attachment(att_id: int, filename: str, content_type: str, payload: bytes | Exception):
            att = MagicMock()
            att.id = att_id
            att.filename = filename
            att.content_type = content_type

            async def _read():
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                if in_flight >= 2:
                    both_started.set()
                try:
                    await asyncio.wait_for(both_started.wait(), timeout=1.0)
                    if isinstance(payload, Exception):
                        raise payload
                    return payload
                finally:
                    in_flight -= 1

            att.read = _read
            return att

        img_att = _make_attachment(1, "pic.png", "image/png", b"PNGDATA")
        dup_img_att = _make_attachment(1, "pic.png", "image/png", b"SHOULD_BE_SKIPPED")
        txt_att = _make_attachment(2, "notes.txt", "text/plain", b"hello file")
        broken_att = _make_attachment(3, "broken.txt", "text/plain", RuntimeError("download failed"))

        message = MagicMock()
        message.attachments = [img_att, dup_img_att, txt_att, broken_att]
        message.reference = None
        message.guild = None

        contents = await ContextManager.prepare_contents(
            message,
            history=[],
            prompt="Check these files",
            enable_vision=True,
        )

        self.assertGreaterEqual(max_in_flight, 2, "Attachments were not downloaded concurrently")
        self.assertEqual(len(contents), 3)
        self.assertEqual(contents[0], {"data": b"PNGDATA", "mime_type": "image/png"})
        self.assertIn("Attached File Context: notes.txt", contents[1])
        self.assertIn("hello file", contents[1])
        self.assertEqual(contents[2], "Check these files")


if __name__ == "__main__":
    unittest.main()
