from __future__ import annotations

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.posts import render_xhs
from ..services.xhs import (
    XhsDetail,
    XhsService,
    extract_xhs_url,
    is_xhs_video_url,
)
from ..utils.messages import find_json_segment, png_component


def _build_xhs_forward(event: AstrMessageEvent, detail: XhsDetail) -> Comp.Nodes:
    text = (
        f"标题：{detail.title}\n描述：{detail.description}\n"
        f"最后更新时间：{detail.update_time}\n作者：{detail.username}"
    )
    uin = event.get_self_id()
    name = "小红书"
    videos = list(detail.video_urls) or [u for u in detail.download_urls if is_xhs_video_url(u)]
    images = [u for u in detail.download_urls if u not in videos and not is_xhs_video_url(u)]
    nodes = [Comp.Node(uin=uin, name=name, content=[Comp.Plain(text)])]
    for video in videos:
        nodes.append(Comp.Node(uin=uin, name=name, content=[Comp.Video.fromURL(video)]))
    for image in images:
        nodes.append(Comp.Node(uin=uin, name=name, content=[Comp.Image.fromURL(image)]))
    return Comp.Nodes(nodes)


async def xhs(event: AstrMessageEvent, url: str):
    """小红书解析，附带评论。用法: xhs https://..."""
    # AstrBot 按空格把参数切给 url，分享文案会被截断成第一个词；
    # 优先从完整消息里提取链接。
    url = extract_xhs_url(getattr(event, "message_str", "") or "") or extract_xhs_url(url)
    if not url:
        yield event.plain_result("请提供小红书链接")
        return
    detail = await XhsService.detail(url)
    yield event.chain_result([_build_xhs_forward(event, detail)])
    try:
        pic = await render_xhs(url, detail)
        yield event.chain_result([png_component(pic)])
    except Exception as e:
        logger.warning(f"xhs render failed: {e}")


async def check_xhs_card(event: AstrMessageEvent):
    """自动识别小红书卡片"""
    json_node = find_json_segment(event)
    if not json_node:
        return
    try:
        meta = json_node.get("meta") or {}
        url = (meta.get("news") or {}).get("jumpUrl") or (meta.get("detail_1") or {}).get(
            "qqdocurl"
        )
        if not url:
            return
        url = extract_xhs_url(url)
        if not url:
            return
        detail = await XhsService.detail(url)
        yield event.chain_result([_build_xhs_forward(event, detail)])
        pic = await render_xhs(url, detail)
        yield event.chain_result([png_component(pic)])
        event.stop_event()
    except Exception as e:
        logger.warning(f"check xhs card failed: {e}")
