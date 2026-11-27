"""B站视频解析 v2 —— 干净重写版。

设计原则：
* 配置项尽量少，没有历史兼容开关
* 视频走配置的 Worker/中转或第三方下载代理，不直接请求 B 站 CDN
* 并行分片，失败后保留已下载数据并降低并发补片
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File, Image, Plain, Video
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr

PLUGIN_NAME = "astrbot_plugin_bili_parser_v2"
BILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}
DEFAULT_PROXY_API = "https://dy.kukutool.com/api/download-proxy-url"
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
SHORT_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+")
URL_RE = re.compile(r"https?://[^\s，,]+")

CARD_TEMPLATE = "【{title}】\nUP主：{up} · {duration}\n播放 {view} · 点赞 {like}\n{desc}\n{url}"


@dataclass
class Video:
    bvid: str = ""
    title: str = ""
    desc: str = ""
    cover: str = ""
    owner: str = ""
    duration: int = 0
    view: int = 0
    like: int = 0
    page: int = 1
    cid: int = 0
    url: str = ""
    play_url: str = ""


def fmt_count(value: Any) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "0"
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def fmt_duration(seconds: Any) -> str:
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return "-"
    return f"{s // 60}:{s % 60:02d}"


class BiliPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self.http: aiohttp.ClientSession | None = None
        self.data_dir: Path | None = None
        self._tasks: set[asyncio.Task] = set()

    async def initialize(self) -> None:
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        connector = aiohttp.TCPConnector(family=2)  # AF_INET
        self.http = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=60),
            headers=BILI_HEADERS,
        )

    async def terminate(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self.http is not None:
            await self.http.close()

    # -- 解析 ---------------------------------------------------------------
    async def resolve_short(self, url: str) -> str:
        if self.http is None or "b23.tv" not in url:
            return url
        try:
            async with self.http.get(url, allow_redirects=True) as resp:
                return str(resp.url)
        except Exception as exc:
            logger.warning("[bili2] 短链解析失败：%s", exc)
            return url


    def miniapp_url(self, event: AstrMessageEvent) -> str:
        """从 QQ 小程序 / 结构化卡片里提取 B 站链接。"""
        import html as _html
        from urllib.parse import unquote

        def scan(text: str) -> str:
            if not text:
                return ""
            text = _html.unescape(str(text)).replace("\\/", "/")
            try:
                text = unquote(text)
            except Exception:
                pass
            for match in re.finditer(r"https?://[^\s\"'<>\\]+", text):
                url = match.group(0)
                if "bilibili.com" in url or "b23.tv" in url:
                    return url
            return ""

        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        message = None
        try:
            message = raw.get("message") if hasattr(raw, "get") else None
        except Exception:
            message = None
        kinds = []
        if isinstance(message, list):
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                kinds.append(str(seg.get("type")))
                if str(seg.get("type")) not in ("json", "light_app", "xml", "share"):
                    continue
                data = seg.get("data") or {}
                for key in ("data", "content", "xml", "url", "jumpUrl", "qqdocurl"):
                    found = scan(data.get(key) if isinstance(data, dict) else "")
                    if found:
                        return found
                found = scan(json.dumps(data, ensure_ascii=False))
                if found:
                    return found
        return ""

    async def extract(self, text: str) -> tuple[str, int]:
        match = BV_RE.search(text)
        if match:
            page = 1
            page_match = re.search(r"[?&]p=(\d+)", text)
            if page_match:
                page = max(1, int(page_match.group(1)))
            return match.group(1), page
        short = SHORT_RE.search(text)
        if short:
            resolved = await self.resolve_short(short.group(0))
            match = BV_RE.search(resolved)
            if match:
                return match.group(1), 1
        return "", 1

    async def fetch_info(self, bvid: str, page: int) -> Video | None:
        video = await self.fetch_xingzhige(bvid, page)
        if video is not None:
            return video
        return await self.fetch_official(bvid, page)

    async def fetch_xingzhige(self, bvid: str, page: int) -> Video | None:
        if self.http is None:
            return None
        target = quote(f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else ""), safe="")
        url = f"https://api.xingzhige.com/API/b_parse/?url={target}"
        try:
            async with self.http.get(url) as resp:
                if resp.status != 200:
                    return None
                data = (await resp.json()).get("data") or {}
        except Exception as exc:
            logger.info("[bili2] 星之阁失败：%s", exc)
            return None
        if not data.get("bvid") or not data.get("title"):
            return None
        return Video(
            bvid=str(data.get("bvid") or bvid),
            title=str(data.get("title") or ""),
            desc=str(data.get("desc") or ""),
            cover=str(data.get("pic") or ""),
            owner=str((data.get("owner") or {}).get("name") or ""),
            duration=int(data.get("duration") or 0),
            view=int((data.get("stat") or {}).get("view") or 0),
            like=int((data.get("stat") or {}).get("like") or 0),
            page=page,
            cid=int(data.get("cid") or 0),
            url=f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else ""),
            play_url=str((data.get("video") or {}).get("url") or ""),
        )

    async def fetch_official(self, bvid: str, page: int) -> Video | None:
        if self.http is None:
            return None
        payload = {}
        for attempt in range(2):
            buvid3 = "%032xinfoc" % random.getrandbits(128)
            try:
                async with self.http.get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params={"bvid": bvid},
                    headers={**BILI_HEADERS, "Cookie": f"buvid3={buvid3}"},
                ) as resp:
                    if resp.status == 412:
                        continue
                    payload = await resp.json(content_type=None)
                    break
            except Exception as exc:
                logger.warning("[bili2] 官方接口失败：%s", exc)
        if not payload:
            return None
        data = payload.get("data") or {}
        if not data.get("bvid"):
            return None
        pages = data.get("pages") or [{}]
        index = min(max(page, 1), len(pages)) - 1
        return Video(
            bvid=str(data.get("bvid")),
            title=str(data.get("title") or ""),
            desc=str(data.get("desc") or ""),
            cover=str(data.get("pic") or ""),
            owner=str((data.get("owner") or {}).get("name") or ""),
            duration=int(data.get("duration") or 0),
            view=int((data.get("stat") or {}).get("view") or 0),
            like=int((data.get("stat") or {}).get("like") or 0),
            page=page,
            cid=int(pages[index].get("cid") or (data.get("cid") if page == 1 else 0) or 0),
            url=f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else ""),
        )

    # -- 封面 ---------------------------------------------------------------
    async def cover_bytes(self, video: Video) -> bytes | None:
        if self.http is None or not video.cover:
            return None
        candidates = [video.cover, video.cover + "@480w_270h_1c.jpg"]
        for url in candidates:
            try:
                async with self.http.get(url, headers={"Range": "bytes=0-1048575"}) as resp:
                    data = await resp.read()
            except Exception:
                continue
            if data and len(data) > 1024 and (
                data[:2] == b"\xff\xd8" or data[:4] == b"\x89PNG" or data[:4] == b"RIFF"
            ):
                return data
            if data and b"ftyp" in data[:12]:
                continue
        return None

    # -- 代理视频下载 --------------------------------------------------------
    async def proxy_token(self) -> str:
        if self.http is None:
            return ""
        api = str(self.config.get("proxy_api") or DEFAULT_PROXY_API).strip()
        payload = {"url": "", "sourceUrl": "", "type": "video"}
        return api, payload  # type: ignore

    async def get_proxy_url(self, api: str, video: Video) -> str:
        if self.http is None:
            return ""
        payload = {
            "url": await self.play_url(video),
            "sourceUrl": video.url,
            "type": "video",
        }
        headers = {"Origin": "https://dy.kukutool.com", "Referer": "https://dy.kukutool.com/bilibili"}
        try:
            async with self.http.post(api, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    return ""
                data = await resp.json()
                return str((data or {}).get("url") or "")
        except Exception as exc:
            logger.info("[bili2] 申请代理 token 失败：%s", exc)
            return ""

    @staticmethod
    def _content_range(resp: aiohttp.ClientResponse) -> tuple[int, int, int] | None:
        match = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)",
                             resp.headers.get("Content-Range", ""), re.IGNORECASE)
        if not match or resp.headers.get("Content-Encoding", "identity").lower() != "identity":
            return None
        try:
            start, end, total = map(int, match.groups())
        except ValueError:
            return None
        if not 0 <= start <= end < total:
            return None
        if resp.content_length is not None and resp.content_length != end - start + 1:
            return None
        return start, end, total

    async def _probe_range(self, url: str, end: int) -> tuple[int, int, str]:
        if self.http is None:
            return 0, -1, "HTTP 未初始化"
        status = -1
        reason = ""
        try:
            async with self.http.get(
                url, headers={"Range": f"bytes=0-{end}", "Accept-Encoding": "identity"},
                auto_decompress=False, timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                status = resp.status
                if status != 206:
                    # 不记录 URL、响应正文或签名，只保留可用于定位的状态信息。
                    return 0, status, ""
                span = self._content_range(resp)
                if span is None or span[0] != 0 or span[1] > end:
                    return 0, status, "Content-Range 无效或超出探测范围"
                await resp.content.readexactly(span[1] + 1)
                return span[2], status, ""
        except (aiohttp.ClientError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError) as exc:
            reason = type(exc).__name__
        return 0, status, reason

    async def total_size(self, url: str, source: str) -> tuple[int, int]:
        status = -1
        for end in (0, 4095):
            total, status, reason = await self._probe_range(url, end)
            if total:
                logger.info("[bili2] %s Range 探测成功：0-%d，视频共 %d 字节", source, end, total)
                return total, status
            logger.info("[bili2] %s Range 0-%d 探测失败：HTTP %s%s",
                        source, end, status if status >= 0 else "无响应",
                        f"（{reason}）" if reason else "")
            if status == 200 or status in (401, 403, 404, 410):
                break
        return 0, status

    async def fetch_range(
        self, url: str, start: int, end: int, total: int,
    ) -> tuple[bytes, int]:
        if self.http is None:
            return b"", -1
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        received = bytearray()
        status = -1
        try:
            async with self.http.get(url, headers=headers, auto_decompress=False) as resp:
                status = resp.status
                if status != 206:
                    return b"", status
                span = self._content_range(resp)
                if not span or span[0] != start or span[1] > end or span[2] != total:
                    logger.debug("[bili2] 忽略不匹配的 Content-Range：请求 %d-%d/%d", start, end, total)
                    return b"", status
                expected = span[1] - start + 1
                async for block in resp.content.iter_chunked(64 * 1024):
                    if len(received) + len(block) > expected:
                        return b"", status
                    received.extend(block)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            # 响应头、起点和总长已校验；继续使用断开前真正收到的字节。
            logger.debug("[bili2] Range 读取中断：%s，已收 %d 字节", type(exc).__name__, len(received))
        return bytes(received), status

    async def fetch_whole_video(self, url: str) -> bytes | None:
        """仅在中转忽略 Range 时，尝试一次有体积上限的整包下载。"""
        if self.http is None:
            return None
        limit = 10 * 1024 * 1024
        data = bytearray()
        try:
            async with self.http.get(
                url, headers={"Accept-Encoding": "identity"}, auto_decompress=False,
            ) as resp:
                if (resp.status != 200 or resp.headers.get("Content-Range")
                        or resp.headers.get("Content-Encoding", "identity").lower() != "identity"):
                    return None
                declared = resp.content_length
                if declared is not None and declared > limit:
                    return None
                async for block in resp.content.iter_chunked(64 * 1024):
                    if len(data) + len(block) > limit:
                        return None
                    data.extend(block)
                if declared is not None and len(data) != declared:
                    return None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.debug("[bili2] 整包读取失败：%s", type(exc).__name__)
            return None
        return bytes(data) if data[4:8] == b"ftyp" else None

    async def xingzhige_url(self, video: Video) -> str:
        if self.http is None:
            return ""
        target = quote(video.url, safe="")
        try:
            async with self.http.get(f"https://api.xingzhige.com/API/b_parse/?url={target}") as resp:
                logger.info("[bili2] 星之阁取直链 status=%s", resp.status)
                if resp.status != 200:
                    return ""
                data = (await resp.json(content_type=None)).get("data") or {}
                return str((data.get("video") or {}).get("url") or "")
        except Exception as exc:
            logger.warning("[bili2] 星之阁取直链异常：%s", exc)
            return ""

    async def play_url(self, video: Video) -> str:
        if video.play_url:
            return video.play_url
        if self.http is None or not video.cid:
            return ""
        for _ in range(2):
            buvid3 = "%032xinfoc" % random.getrandbits(128)
            try:
                async with self.http.get(
                    "https://api.bilibili.com/x/player/playurl",
                    params={"bvid": video.bvid, "cid": video.cid, "fnval": 1, "qn": 64},
                    headers={**BILI_HEADERS, "Cookie": f"buvid3={buvid3}"},
                ) as resp:
                    if resp.status == 412:
                        continue
                    data = await resp.json(content_type=None)
                durl = ((data.get("data") or {}).get("durl") or [])
                if durl:
                    return str(durl[0].get("url") or "")
            except Exception:
                continue
        return ""

    async def download_video(self, video: Video) -> bytes | None:
        template = str(self.config.get("video_proxy") or "").strip()
        api = str(self.config.get("proxy_api") or DEFAULT_PROXY_API).strip()
        logger.info("[bili2] download_video 入口：template=%s api=%s", bool(template), bool(api))
        if self.http is None:
            return None

        if not template and not api:
            logger.warning("[bili2] 未配置代理接口")
            return None

        seen: set[str] = set()
        # 只有上一个地址未通过探测时才查询下一个来源，不增加正常请求的延迟。
        for source in ("当前播放地址", "官方 playurl", "星之阁"):
            attempt = replace(video, play_url="")
            if source == "当前播放地址":
                direct = video.play_url
            elif source == "官方 playurl":
                if not attempt.cid and video.bvid:
                    info = await self.fetch_official(video.bvid, video.page)
                    if info is not None:
                        attempt.cid = info.cid
                direct = await self.play_url(attempt)
            else:
                direct = await self.xingzhige_url(attempt)
            if not direct or direct in seen:
                continue
            seen.add(direct)
            attempt.play_url = direct

            if template:
                try:
                    base = template.format(url=quote(direct, safe=""), raw_url=direct)
                except (KeyError, ValueError, IndexError):
                    logger.warning("[bili2] video_proxy 模板无效")
                    return None
                if not base.startswith(("https://", "http://")):
                    logger.warning("[bili2] video_proxy 模板无效")
                    return None
                logger.info("[bili2] 使用 Worker/中转下载，来源：%s", source)
            else:
                base = await self.get_proxy_url(api, attempt)
                if not base:
                    logger.info("[bili2] %s：代理接口未返回地址，尝试下一来源", source)
                    continue
                logger.info("[bili2] 使用第三方代理下载，来源：%s", source)

            total, status = await self.total_size(base, source)
            if not total:
                if status == 200:
                    logger.info("[bili2] %s：中转忽略 Range，尝试整包下载（上限 10 MiB）", source)
                    data = await self.fetch_whole_video(base)
                    if data is not None:
                        return data
                continue

            threads = max(1, min(128, int(self.config.get("threads") or 4)))
            data = await self.download_ranges(base, total, threads, api, attempt, bool(template))
            if data is not None and data[4:8] != b"ftyp":
                logger.warning("[bili2] 视频文件头不是 MP4，跳过发送")
                return None
            return data

        logger.warning("[bili2] %s，未开始分片下载", "中转未能取得可下载视频" if seen else "没有可用的播放地址")
        return None

    async def download_ranges(
        self, base: str, total: int, threads: int, api: str, video: Video, use_template: bool,
    ) -> bytes | None:
        chunk = max(512 * 1024, min(2 * 1024 * 1024, total // threads))
        ranges = [(start, min(start + chunk - 1, total - 1)) for start in range(0, total, chunk)]
        buffers = [bytearray() for _ in ranges]
        threads = min(threads, len(ranges))
        done = last_percent = 0
        mib = 1024 * 1024
        started = time.monotonic()
        logger.info("[bili2] 开始下载：%.1f MiB，%d 路并发，%d 个分片", total / mib, threads, len(ranges))

        def missing() -> list[int]:
            return [i for i, (start, end) in enumerate(ranges) if len(buffers[i]) < end - start + 1]

        async def run_round(
            url: str, pending: list[int], concurrency: int, span_size: int, extra_attempts: int,
        ) -> dict[str, int]:
            errors: dict[str, int] = {}
            indices = iter(pending)

            async def worker() -> None:
                nonlocal done, last_percent
                for i in indices:
                    start, end = ranges[i]
                    buf = buffers[i]
                    remaining = end - start + 1 - len(buf)
                    budget = (remaining + span_size - 1) // span_size + extra_attempts
                    empty_reads = 0
                    for attempt in range(budget):
                        offset = start + len(buf)
                        upper = min(offset + span_size - 1, end)
                        part, status = await self.fetch_range(url, offset, upper, total)
                        buf.extend(part)
                        done += len(part)
                        percent = done * 100 // total
                        if done == total or percent - last_percent >= 5:
                            last_percent = percent
                            elapsed = max(0.001, time.monotonic() - started)
                            logger.info("[bili2] 下载进度：%d%%（%.1f/%.1f MiB，%.1f MiB/s）",
                                        percent, done / mib, total / mib, done / elapsed / mib)
                        if len(part) != upper - offset + 1:
                            key = "传输异常" if status < 0 else f"HTTP {status}"
                            if status == 206:
                                key = "206 短读或范围不符"
                            errors[key] = errors.get(key, 0) + 1
                            empty_reads = 0 if part else empty_reads + 1
                            if empty_reads > extra_attempts:
                                break
                            if attempt + 1 < budget:
                                await asyncio.sleep(min(2, 0.25 * (empty_reads + 1)) + random.uniform(0, 0.25))
                        else:
                            empty_reads = 0
                        if start + len(buf) > end:
                            break

            await asyncio.gather(*(worker() for _ in range(min(concurrency, len(pending)))))
            return errors

        current_url = base
        stages = (
            (threads, chunk, 0),
            (max(1, min(4, threads // 2)), 256 * 1024, 2),
            (max(1, min(2, threads // 4)), 64 * 1024, 4),
        )
        for index, (concurrency, span_size, extra) in enumerate(stages):
            pending = missing()
            if not pending:
                break
            if index:
                logger.info("[bili2] 补片第 %d 轮：保留 %d/%d 字节，剩 %d 片；%d 路并发，Range 最大 %d KiB",
                            index, done, total, len(pending), min(concurrency, len(pending)), span_size // 1024)
                await asyncio.sleep(0.5 * index + random.uniform(0, 0.3))
                if not use_template:
                    current_url = await self.get_proxy_url(api, video) or current_url
            try:
                repair = run_round(current_url, pending, concurrency, span_size, extra)
                errors = await asyncio.wait_for(repair, 120) if index else await repair
            except asyncio.TimeoutError:
                errors = {"本轮补片超时": 1}
            if errors:
                stats = "、".join(f"{key} × {count}" for key, count in sorted(errors.items()))
                logger.info("[bili2] 下载第 %d 轮：收到 %d/%d 字节，%s", index + 1, done, total, stats)

        if done != total or missing():
            logger.warning("[bili2] 补片后仍缺 %d 字节（%d 片），不发送残缺视频", total - done, len(missing()))
            return None
        return b"".join(buffers)

    # -- 组装与发送 ----------------------------------------------------------
    def card_text(self, video: Video) -> str:
        desc = re.sub(r"\s+", " ", video.desc or "").strip()
        if len(desc) > 80:
            desc = desc[:80] + "…"
        template = str(self.config.get("template") or CARD_TEMPLATE)
        try:
            return template.format(
                title=video.title, up=video.owner or "未知",
                duration=fmt_duration(video.duration),
                view=fmt_count(video.view), like=fmt_count(video.like),
                desc=desc, url=video.url,
            )
        except Exception:
            return f"{video.title}\n{video.url}"

    async def send_card(self, event: AstrMessageEvent, video: Video) -> None:
        chain: list[Any] = []
        if bool(self.config.get("send_cover", True)):
            cover = await self.cover_bytes(video)
            if cover:
                chain.append(Image(file="base64://" + base64.b64encode(cover).decode()))
        chain.append(Plain(self.card_text(video)))
        try:
            await event.send(MessageChain(chain))
        except Exception as exc:
            logger.warning("[bili2] 卡片发送失败：%s", exc)
            await event.send(MessageChain([Plain(self.card_text(video))]))

    async def send_video_later(self, event: AstrMessageEvent, video: Video) -> None:
        logger.info("[bili2] 视频任务开始：%s", video.bvid)
        try:
            data = await self.download_video(video)
        except Exception:
            logger.exception("[bili2] 视频任务异常")
            return
        logger.info("[bili2] 视频任务结束：%d 字节", len(data or b""))
        if not data:
            return
        if len(data) < 65536:
            return
        if self.data_dir is None:
            return
        path = self.data_dir / f"bili_{int(time.time())}_{random.randint(1000, 9999)}.mp4"
        await asyncio.to_thread(path.write_bytes, data)
        comp = None
        for factory in (
            lambda: Video(file=str(path)),
            lambda: Video(path=str(path)),
            lambda: Video(str(path)),
            lambda: Video(url="file://" + str(path)),
        ):
            try:
                comp = factory()
                break
            except TypeError:
                continue
        if comp is None:
            logger.warning("[bili2] 无法构造 Video 组件")
            return
        try:
            await event.send(MessageChain([comp]))
            logger.info("[bili2] 视频已发送")
        except Exception as exc:
            logger.warning("[bili2] 视频组件发送失败，改用 OneBot 原始发送：%s", exc)
            try:
                bot = getattr(event, "bot", None)
                if bot is None:
                    raise RuntimeError("没有可用的 bot 实例")
                raw = path.read_bytes()
                b64 = base64.b64encode(raw).decode()
                segment = [{"type": "video", "data": {"file": "base64://" + b64}}]
                group_id = event.get_group_id()
                if group_id:
                    await bot.call_action(
                        "send_group_msg", group_id=int(group_id), message=segment
                    )
                else:
                    await bot.call_action(
                        "send_private_msg",
                        user_id=int(event.get_sender_id()),
                        message=segment,
                    )
                logger.info("[bili2] 视频已通过 OneBot 原始接口发送")
            except Exception as exc2:
                logger.warning("[bili2] OneBot 发送也失败：%s", exc2)
        finally:
            await asyncio.sleep(600)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def schedule_video(self, event: AstrMessageEvent, video: Video) -> None:
        task = asyncio.create_task(self.send_video_later(event, video))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- 指令 ---------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def auto_parse(self, event: AstrMessageEvent):
        text = ""
        for seg in getattr(getattr(event, "message_obj", None), "message", []) or []:
            if isinstance(seg, Plain) and getattr(seg, "text", None):
                text += seg.text
        card_url = self.miniapp_url(event)
        if card_url:
            text = card_url
        if not ("bilibili.com" in text or "b23.tv" in text or BV_RE.search(text)):
            return
        bvid, page = await self.extract(text)
        if not bvid:
            return
        try:
            event.call_llm = True
        except Exception:
            pass
        video = await self.fetch_info(bvid, page)
        if video is None:
            return
        logger.info("[bili2] 解析成功：%s %s", video.bvid, video.title[:40])
        await self.send_card(event, video)
        logger.info("[bili2] 卡片已发送")
        if bool(self.config.get("send_video")):
            self.schedule_video(event, video)

    @filter.command("bili", alias={"b站解析", "哔哩哔哩解析"})
    async def bili(self, event: AstrMessageEvent, args: GreedyStr):
        text = str(args or "").strip()
        if not text:
            await event.send(MessageChain([Plain("用法：/bili BV号 或 视频链接")]))
            return
        bvid, page = await self.extract(text)
        if not bvid:
            if self.config.get("show_error"):
                await event.send(MessageChain([Plain("没有识别到 B 站链接或 BV 号")]))
            return
        video = await self.fetch_info(bvid, page)
        if video is None:
            if self.config.get("show_error"):
                await event.send(MessageChain([Plain("解析失败，请稍后再试")]))
            return
        logger.info("[bili2] 解析成功：%s %s", video.bvid, video.title[:40])
        await self.send_card(event, video)
        logger.info("[bili2] 卡片已发送")
        if bool(self.config.get("send_video")):
            self.schedule_video(event, video)

