"""X / Twitter 推文解析（正文 + 评论）。

关键：x.com 的推文页把完整数据以 React Server Components 的形式内嵌在
HTML 的 ``<script>`` 里（``$R[39]={...}``），纯 HTTP 就能拿到，
不需要 cookie、不需要浏览器、不需要 GraphQL 签名。

未登录时服务端只给前 3 条评论（产品设计，不是反爬）。

数据结构::

    "TimelineTweet" → tweet_results.result
      ├─ core.user_results.result.core { name, screen_name }
      ├─ details { full_text, created_at_ms }
      ├─ counts { favorite_count, reply_count, retweet_count }
      └─ media_entities2[] { media_url_https, type }
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..utils.http_client import curl_session
from .comments import Comment

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
_TZ_BJ = timezone(timedelta(hours=8))

_X_URL_RE = re.compile(
    r"https?://(?:[A-Za-z0-9-]+\.)*(?:x|twitter|fixupx|fxtwitter)\.com"
    r"/[A-Za-z0-9_]+/status/\d+",
    re.IGNORECASE,
)
_TWEET_ID_RE = re.compile(r"/status/(\d+)")
# RSC payload 里每条推文的标记
_TWEET_MARKER = '"__typename":"TimelineTweet"'


def extract_tweet_url(text: str) -> str:
    """从整段分享文案里取出推文链接。"""
    match = _X_URL_RE.search(text or "")
    if not match:
        return ""
    return match.group(0).rstrip(".,;:!?)]}'\" ")


def is_tweet_url(url: str) -> bool:
    return bool(extract_tweet_url(url))


def parse_tweet_id(url: str) -> str:
    match = _TWEET_ID_RE.search(url or "")
    if not match:
        raise RuntimeError("无法从链接中提取推文 ID")
    return match.group(1)


@dataclass
class TweetDetail:
    id: str = ""
    author: str = ""
    screen_name: str = ""
    avatar: str = ""
    text: str = ""
    created_time: str = ""
    favorite_count: int = 0
    reply_count: int = 0
    retweet_count: int = 0
    quote_count: int = 0
    images: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    source_url: str = ""
    replies: list[Comment] = field(default_factory=list)


def _slice_object(text: str, start: int) -> str:
    """从 start 处的 '{' 开始，按大括号配对取出完整 JSON 对象。"""
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return ""


def _format_ms(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        ts = int(value) / 1000
    except (TypeError, ValueError):
        return str(value)
    try:
        return (
            datetime.fromtimestamp(ts, tz=timezone.utc)
            .astimezone(_TZ_BJ)
            .strftime("%Y-%m-%d %H:%M")
        )
    except (OSError, OverflowError, ValueError):
        return str(value)


def _https(url: str) -> str:
    return str(url or "").replace("http://", "https://")


def _media_of(result: dict[str, Any]) -> tuple[list[str], list[str]]:
    images: list[str] = []
    videos: list[str] = []
    for item in result.get("media_entities2") or []:
        if not isinstance(item, dict):
            continue
        url = _https(str(item.get("media_url_https") or ""))
        if not url:
            continue
        kind = str(item.get("type") or "photo")
        if kind in ("video", "animated_gif"):
            videos.append(url)
        else:
            images.append(url)
    return images, videos


def _user_of(result: dict[str, Any]) -> tuple[str, str, str]:
    user = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    core = user.get("core") or {}
    name = str(core.get("name") or "")
    screen = str(core.get("screen_name") or "")
    avatar = _https(str((user.get("avatar") or {}).get("image_url") or ""))
    return name, screen, avatar


def _counts_of(result: dict[str, Any]) -> dict[str, int]:
    counts = result.get("counts") or {}
    return {
        "favorite": int(counts.get("favorite_count") or 0),
        "reply": int(counts.get("reply_count") or 0),
        "retweet": int(counts.get("retweet_count") or 0),
        "quote": int(counts.get("quote_count") or 0),
    }


def _text_of(result: dict[str, Any]) -> str:
    details = result.get("details") or {}
    text = str(details.get("full_text") or "")
    if not text:
        # 兼容旧结构
        legacy = result.get("legacy") or {}
        text = str(legacy.get("full_text") or "")
    # RSC 里的换行是字面量 \n（两个字符），要还原成真实换行
    return text.replace("\\n", "\n")


def _created_of(result: dict[str, Any]) -> str:
    details = result.get("details") or {}
    value = details.get("created_at_ms")
    if value is None:
        legacy = result.get("legacy") or {}
        value = legacy.get("created_at")
        if isinstance(value, str):
            return value
    return _format_ms(value)


def _extract_results(html: str) -> list[dict[str, Any]]:
    """从页面 HTML 里提取所有 TimelineTweet 的 result 对象。"""
    # RSC payload 里的 JSON 是转义过的
    text = html.replace('\\"', '"')
    results: list[dict[str, Any]] = []
    cursor = 0
    while True:
        at = text.find(_TWEET_MARKER, cursor)
        if at < 0:
            break
        cursor = at + len(_TWEET_MARKER)
        window = text[at : at + 400]
        rm = re.search(r'"result":\s*\{', window)
        if not rm:
            continue
        start = at + rm.end() - 1
        raw = _slice_object(text, start)
        if not raw:
            continue
        try:
            results.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return results


def _fetch_html(url: str) -> str:
    with curl_session() as session:
        resp = session.get(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "identity",
            },
            allow_redirects=True,
            timeout=30,
        )
        resp.raise_for_status()
        return resp.text or ""


def parse_tweet_html(html: str, tweet_id: str = "") -> TweetDetail:
    """解析推文页，返回正文 + 评论。"""
    results = _extract_results(html)
    if not results:
        raise RuntimeError("未找到推文数据（可能已删除或受保护）")

    focal = next((r for r in results if str(r.get("rest_id")) == tweet_id), results[0])
    author, screen, avatar = _user_of(focal)
    counts = _counts_of(focal)
    images, videos = _media_of(focal)

    detail = TweetDetail(
        id=str(focal.get("rest_id") or tweet_id),
        author=author,
        screen_name=screen,
        avatar=avatar,
        text=_text_of(focal),
        created_time=_created_of(focal),
        favorite_count=counts["favorite"],
        reply_count=counts["reply"],
        retweet_count=counts["retweet"],
        quote_count=counts["quote"],
        images=images,
        videos=videos,
    )

    for result in results:
        rid = str(result.get("rest_id") or "")
        if rid == detail.id:
            continue
        r_author, r_screen, r_avatar = _user_of(result)
        r_counts = _counts_of(result)
        detail.replies.append(
            Comment(
                author=r_author or r_screen or "匿名",
                text=_text_of(result),
                created_time=_created_of(result),
                like_count=str(r_counts["favorite"]) if r_counts["favorite"] else "",
                avatar_url=r_avatar,
                children=[],
            )
        )

    return detail


class XService:
    @staticmethod
    async def detail(url: str) -> TweetDetail:
        import asyncio

        link = extract_tweet_url(url) or url
        tweet_id = parse_tweet_id(link)
        html = await asyncio.to_thread(_fetch_html, link)
        detail = parse_tweet_html(html, tweet_id)
        detail.source_url = link
        return detail

    @staticmethod
    async def comments(
        url: str, detail: TweetDetail | None = None, limit: int = 20
    ) -> list[Comment]:
        """未登录时服务端只内嵌前 3 条评论。"""
        if detail is None:
            detail = await XService.detail(url)
        return detail.replies[:limit]
