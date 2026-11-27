"""Exercise the download flow against local HTTP servers, without AstrBot."""

import asyncio
import importlib.util
import logging
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer


def load_plugin():
    def module(**attrs):
        obj = types.ModuleType("stub")
        vars(obj).update(attrs)
        return obj

    class Star:
        def __init__(self, context):
            self.context = context

    def decorate(*args, **kwargs):
        return lambda fn: fn

    event_filter = types.SimpleNamespace(
        command=decorate, event_message_type=decorate,
        EventMessageType=types.SimpleNamespace(ALL=None),
    )
    stubs = {
        "astrbot.api": module(AstrBotConfig=dict, logger=logging.getLogger("bili2.test")),
        "astrbot.api.event": module(AstrMessageEvent=object, MessageChain=list, filter=event_filter),
        "astrbot.api.message_components": module(File=object, Image=object, Plain=object, Video=object),
        "astrbot.api.star": module(Context=object, Star=Star, StarTools=object),
        "astrbot.core.star.filter.command": module(GreedyStr=str),
    }
    spec = importlib.util.spec_from_file_location("bili2_test_plugin", Path(__file__).parents[1] / "main.py")
    plugin = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**stubs, spec.name: plugin}):
        spec.loader.exec_module(plugin)
    return plugin


plugin = load_plugin()
KIB = 1024
CHUNK = 512 * KIB
PAYLOAD = b"\0\0\0\x20ftyp" + bytes(range(256)) * ((3 * CHUNK + 19) // 256)


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = plugin.BiliPlugin(None, {"threads": 8})
        self.bot.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5))
        self.addAsyncCleanup(self.bot.http.close)

    async def serve(self, handler):
        app = web.Application()
        app.router.add_get("/file", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        return str(server.make_url("/file"))

    @staticmethod
    def span(request):
        return tuple(map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups()))

    @staticmethod
    def partial(start, end, total=len(PAYLOAD)):
        return web.Response(status=206, body=PAYLOAD[start:end + 1],
                            headers={"Content-Range": f"bytes {start}-{end}/{total}"})

    async def test_repairs_tail_without_redownloading_completed_parts(self):
        requests = []
        active_repair = peak_repair = 0

        async def handler(request):
            nonlocal active_repair, peak_repair
            start, end = self.span(request)
            requests.append((start, end))
            if start < CHUNK or start == end == 0:
                return self.partial(start, end)
            if end - start + 1 > 64 * KIB:
                return web.Response(status=504)
            active_repair += 1
            peak_repair = max(peak_repair, active_repair)
            await asyncio.sleep(0.005)
            active_repair -= 1
            return self.partial(start, end)

        url = await self.serve(handler)
        self.bot.config["video_proxy"] = url + "?url={url}"
        video = plugin.Video(play_url="https://example.invalid/video.mp4")
        actual = await self.bot.download_video(video)
        self.assertEqual(actual, PAYLOAD)
        self.assertEqual([r for r in requests if r[0] < CHUNK], [(0, 0), (0, CHUNK - 1)])
        self.assertLessEqual(peak_repair, 2)

    async def test_keeps_bytes_received_before_connection_was_cut(self):
        prefix = PAYLOAD[:32768]

        async def truncated(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-65535/{len(PAYLOAD)}\r\n"
                    "Content-Length: 65536\r\nConnection: close\r\n\r\n".encode() + prefix
                )
                await writer.drain()
                await asyncio.sleep(0.03)
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(truncated, "127.0.0.1", 0)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/file"
            self.assertEqual(await self.bot.fetch_range(url, 0, 65535, len(PAYLOAD)), (prefix, 206))

    async def test_repair_resumes_partially_received_chunk(self):
        cut = 64 * KIB
        requested = []

        async def handler(request):
            start, end = self.span(request)
            requested.append((start, end))
            if start == 0 and end == CHUNK - 1:
                response = web.StreamResponse(status=206, headers={
                    "Content-Range": f"bytes 0-{end}/{len(PAYLOAD)}",
                    "Content-Length": str(CHUNK),
                })
                await response.prepare(request)
                await response.write(PAYLOAD[:cut])
                await asyncio.sleep(0.05)
                request.transport.close()
                return response
            return self.partial(start, end)

        url = await self.serve(handler)
        data = await self.bot.download_ranges(url, len(PAYLOAD), 8, "", plugin.Video(), True)
        self.assertEqual(data, PAYLOAD)
        self.assertEqual([start for start, _ in requested if start < CHUNK], [0, cut, cut + 256 * KIB])

    async def test_rejects_wrong_offset_wrong_total_and_ignored_range(self):
        async def handler(request):
            if "Range" not in request.headers:
                return web.Response(body=PAYLOAD)
            start, end = self.span(request)
            if start == 10:
                return self.partial(start + 1, end + 1)
            if start == 20:
                return self.partial(start, end, len(PAYLOAD) + 1)
            return web.Response(body=PAYLOAD)

        url = await self.serve(handler)
        for start, status in ((10, 206), (20, 206), (30, 200)):
            self.assertEqual(await self.bot.fetch_range(url, start, start + 3, len(PAYLOAD)), (b"", status))
        self.assertEqual(await self.bot.fetch_whole_video(url), PAYLOAD)

    async def test_range_probe_retries_567_with_wider_range(self):
        requests = []

        async def handler(request):
            start, end = self.span(request)
            requests.append((start, end))
            if start == end == 0:
                return web.Response(status=567)
            return self.partial(start, end)

        url = await self.serve(handler)
        self.bot.config["video_proxy"] = url + "?url={url}"
        actual = await self.bot.download_video(plugin.Video(play_url="https://example.invalid/video"))
        self.assertEqual(actual, PAYLOAD)
        self.assertEqual(requests[:2], [(0, 0), (0, 4095)])

    async def test_567_tries_official_url_through_same_worker(self):
        from unittest.mock import AsyncMock

        blocked = "https://example.invalid/blocked.mp4"
        working = "https://example.invalid/working.mp4"
        self.bot.play_url = AsyncMock(return_value=working)
        self.bot.xingzhige_url = AsyncMock()
        requests = []

        async def handler(request):
            start, end = self.span(request)
            source = request.query["url"]
            requests.append((source, start, end))
            if source == blocked:
                return web.Response(status=567)
            self.assertEqual(source, working)
            return self.partial(start, end)

        url = await self.serve(handler)
        self.bot.config["video_proxy"] = url + "?url={url}"
        video = plugin.Video(cid=1, play_url=blocked)
        self.assertEqual(await self.bot.download_video(video), PAYLOAD)
        self.assertEqual(requests[:3], [(blocked, 0, 0), (blocked, 0, 4095), (working, 0, 0)])
        self.assertEqual(self.bot.play_url.await_args.args[0].play_url, working)
        self.assertEqual(video.play_url, blocked)
        self.bot.xingzhige_url.assert_not_awaited()

    async def test_does_not_return_incomplete_video(self):
        async def handler(request):
            start, end = self.span(request)
            if end == len(PAYLOAD) - 1:
                return web.Response(status=504)
            return self.partial(start, end)

        url = await self.serve(handler)
        self.bot.config["video_proxy"] = url + "?url={url}"
        with self.assertLogs("bili2.test", "WARNING") as logs:
            self.assertIsNone(await self.bot.download_video(plugin.Video(play_url="https://example.invalid/video")))
        self.assertIn("补片后仍缺", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
