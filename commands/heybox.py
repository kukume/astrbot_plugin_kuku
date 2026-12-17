from __future__ import annotations

import asyncio
import base64
import re

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.heybox import (
    HeyboxDetail,
    HeyboxService,
    extract_heybox_url,
    is_heybox_url,
    is_heybox_video_url,
)
from ..services.posts import render_heybox
from ..utils.messages import find_json_segment, png_component

_MEDIA_CONCURRENCY = 6


def _is_explicit_command(event: AstrMessageEvent) -> bool:
    # AstrBot 已匹配的指令元数据不受唤醒前缀、@机器人或监听器顺序影响。
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        main_module = __package__.removesuffix(".commands") + ".main"
        for handler in get_extra("activated_handlers") or ():
            if (
                getattr(handler, "handler_module_path", None) == main_module
                and getattr(handler, "handler_name", None) == "xhh"
            ):
                return True
    # 兼容没有 activated_handlers 元数据的调用方。
    text = (getattr(event, "message_str", "") or "").lstrip()
    return re.match(r"^/?(?:xhh|heybox)(?:\s|$)", text) is not None


def _jump_url(node: dict) -> str:
    meta = node.get("meta") or {}
    for key in ("news", "detail_1", "music", "video"):
        block = meta.get(key) or {}
        if not isinstance(block, dict):
            continue
        for field in ("jumpUrl", "qqdocurl", "preview", "url"):
            url = block.get(field)
            if isinstance(url, str) and url:
                return url
    return ""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def _media_node(
    uin: str,
    name: str,
    url: str,
    *,
    video: bool,
    image_cache: dict[str, bytes] | None = None,
) -> Comp.Node | None:
    try:
        data = await HeyboxService.fetch_media(url)
        if not data:
            return None
        if video:
            b64 = _b64(data)
            if hasattr(Comp.Video, "fromBase64"):
                seg = Comp.Video.fromBase64(b64)
            else:
                seg = Comp.Video(file="base64://" + b64)
        else:
            if image_cache is not None:
                image_cache[url] = data
            seg = png_component(data)
        return Comp.Node(uin=uin, name=name, content=[seg])
    except Exception as e:
        logger.warning(f"heybox media fetch failed: {e}")
        return None


async def _build_heybox_forward(
    event: AstrMessageEvent,
    detail: HeyboxDetail,
    image_cache: dict[str, bytes] | None = None,
) -> Comp.Nodes:
    lines = [
        f"标题：{detail.title}",
        f"正文：{detail.description}",
        f"作者：{detail.username}",
        f"时间：{detail.push_time}",
    ]
    if detail.ip_location:
        lines.append(f"IP：{detail.ip_location}")
    if detail.topic:
        lines.append(f"社区：{detail.topic}")
    text = "\n".join(lines)
    uin = event.get_self_id()
    name = "小黑盒"
    nodes = [Comp.Node(uin=uin, name=name, content=[Comp.Plain(text)])]

    targets: list[tuple[str, bool]] = [(video, True) for video in detail.video_urls]
    targets.extend((image, False) for image in detail.images if not is_heybox_video_url(image))
    if targets:
        sem = asyncio.Semaphore(_MEDIA_CONCURRENCY)

        async def fetch_one(media_url: str, is_video: bool) -> Comp.Node | None:
            async with sem:
                return await _media_node(
                    uin, name, media_url, video=is_video, image_cache=image_cache
                )

        fetched = await asyncio.gather(*(fetch_one(u, is_v) for u, is_v in targets))
        nodes.extend(node for node in fetched if node is not None)
    return Comp.Nodes(nodes)


async def xhh(event: AstrMessageEvent, url: str):
    """小黑盒帖子解析，附带评论。用法: xhh https://www.xiaoheihe.cn/app/bbs/link/..."""
    # 分享文案会被空格切成多个词，优先从完整消息里取链接。
    url = extract_heybox_url(getattr(event, "message_str", "") or "") or (url or "").strip()
    if not url:
        yield event.plain_result("请提供小黑盒链接")
        return
    detail = await HeyboxService.detail(url)
    prefetched: dict[str, bytes] = {}
    yield event.chain_result([await _build_heybox_forward(event, detail, image_cache=prefetched)])
    try:
        pic = (
            await render_heybox(url, detail, prefetched_images=prefetched)
            if prefetched
            else await render_heybox(url, detail)
        )
        yield event.chain_result([png_component(pic)])
    except Exception as e:
        logger.warning(f"heybox render failed: {e}")


async def check_heybox_card(event: AstrMessageEvent):
    """自动识别小黑盒卡片或链接"""
    if _is_explicit_command(event):
        return
    url = ""
    json_node = find_json_segment(event)
    if json_node:
        url = _jump_url(json_node)
    if not url:
        url = extract_heybox_url(event.message_str or "")
    if not url or not is_heybox_url(url):
        return
    try:
        detail = await HeyboxService.detail(url)
        prefetched: dict[str, bytes] = {}
        yield event.chain_result(
            [await _build_heybox_forward(event, detail, image_cache=prefetched)]
        )
        pic = (
            await render_heybox(url, detail, prefetched_images=prefetched)
            if prefetched
            else await render_heybox(url, detail)
        )
        yield event.chain_result([png_component(pic)])
        event.stop_event()
    except Exception as e:
        logger.warning(f"check heybox card failed: {e}")
