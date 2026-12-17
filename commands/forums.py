from __future__ import annotations

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.posts import (
    render_linuxdo,
    render_nodeseek,
    render_v2ex,
)
from ..utils.messages import extract_url, png_component


def _pick(event: AstrMessageEvent, url: str, pattern: str) -> str:
    """AstrBot 按空格把参数切给 url，分享文案会被截断；优先从完整消息里取。"""
    return extract_url(getattr(event, "message_str", "") or "", pattern) or (url or "").strip()


async def ns(event: AstrMessageEvent, url: str):
    """NodeSeek 帖子截图，附带评论。用法: ns 链接"""
    url = _pick(event, url, r"https://www\.nodeseek\.com/post-\d+(?:-\d+)?")
    if not url:
        yield event.plain_result("未找到 NodeSeek 链接")
        return
    try:
        data = await render_nodeseek(url)
    except Exception as e:
        logger.warning(f"nodeseek render failed: {e}")
        yield event.plain_result(f"生成失败: {e}")
        return
    yield event.chain_result([png_component(data)])


async def ld(event: AstrMessageEvent, url: str):
    """Linux.do 帖子截图，附带评论。用法: ld 链接"""
    url = _pick(event, url, r"https://linux\.do/t/[^\s]+")
    if not url:
        yield event.plain_result("未找到 linux.do 链接")
        return
    try:
        data = await render_linuxdo(url)
    except Exception as e:
        logger.warning(f"linuxdo render failed: {e}")
        yield event.plain_result(f"生成失败: {e}")
        return
    yield event.chain_result([png_component(data)])


async def v2ex(event: AstrMessageEvent, url: str):
    """V2EX 帖子截图，附带评论。用法: v2ex 链接"""
    url = _pick(event, url, r"https?://(?:www\.|cn\.)?v2ex\.com/t/\d+")
    if not url:
        yield event.plain_result("未找到 V2EX 链接")
        return
    try:
        data = await render_v2ex(url)
    except Exception as e:
        logger.warning(f"v2ex render failed: {e}")
        yield event.plain_result(f"生成失败: {e}")
        return
    yield event.chain_result([png_component(data)])
