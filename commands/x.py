from __future__ import annotations

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.posts import render_x
from ..services.x import TweetDetail, XService, extract_tweet_url
from ..utils.messages import png_component


def _build_x_forward(event: AstrMessageEvent, detail: TweetDetail) -> Comp.Nodes:
    author = detail.author or "X"
    if detail.screen_name:
        author = f"{author} @{detail.screen_name}"
    lines = [f"作者：{author}"]
    if detail.created_time:
        lines.append(f"时间：{detail.created_time}")
    stats = []
    if detail.favorite_count:
        stats.append(f"赞 {detail.favorite_count}")
    if detail.retweet_count:
        stats.append(f"转发 {detail.retweet_count}")
    if detail.reply_count:
        stats.append(f"评论 {detail.reply_count}")
    if stats:
        lines.append(" · ".join(stats))
    if detail.text:
        lines.append(f"\n{detail.text}")
    uin = event.get_self_id()
    name = "X"
    nodes = [Comp.Node(uin=uin, name=name, content=[Comp.Plain("\n".join(lines))])]
    for video in detail.videos:
        nodes.append(Comp.Node(uin=uin, name=name, content=[Comp.Video.fromURL(video)]))
    for image in detail.images:
        nodes.append(Comp.Node(uin=uin, name=name, content=[Comp.Image.fromURL(image)]))
    return Comp.Nodes(nodes)


async def x(event: AstrMessageEvent, url: str):
    """X / Twitter 推文解析，附带评论。用法: x https://x.com/.../status/..."""
    # AstrBot 按空格把参数切给 url，分享文案会被截断；优先从完整消息里取。
    url = extract_tweet_url(getattr(event, "message_str", "") or "") or extract_tweet_url(url)
    if not url:
        yield event.plain_result("请提供推文链接")
        return
    try:
        detail = await XService.detail(url)
    except Exception as e:
        yield event.plain_result(f"推文解析失败：{e}")
        return
    yield event.chain_result([_build_x_forward(event, detail)])
    try:
        pic = await render_x(url, detail)
        yield event.chain_result([png_component(pic)])
    except Exception as e:
        logger.warning(f"x render failed: {e}")
