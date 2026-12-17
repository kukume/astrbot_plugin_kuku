from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, unquote, urlparse

from ..utils.http_client import curl_session
from .comments import Comment

_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,image/apng,*/*;q=0.8"
)
# 移动端 UA 拿到的分享页会把评论内嵌进 __INITIAL_STATE__ 的 commentData，
# 不需要调 comment/page 接口，因此绕开了 x-s 签名与设备指纹风控。
_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-A556B) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Mobile Safari/537.36"
)
_XHS_HOST_MARKERS = (
    "xiaohongshu.com",
    "xhslink.com",
    "xhslink.cn",
)
# 分享文案里的链接后面常直接跟中文（如「…ZnZ 复制文字→打开小红书」），
# 按 URL 合法字符集截断，避免把中文和空格带进 hostname。
_XHS_URL_RE = re.compile(
    r"https?://(?:[A-Za-z0-9\-]+\.)*(?:xiaohongshu\.com|xhslink\.com|xhslink\.cn)"
    r"(?:/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*)?",
    re.IGNORECASE,
)


def extract_xhs_url(text: str) -> str:
    """从整段分享文案里取出小红书链接；没有链接时返回空串。"""
    match = _XHS_URL_RE.search(text or "")
    if not match:
        return ""
    return match.group(0).rstrip(".,;:!?)]}'\"")


_VIDEO_EXTS = (".mp4", ".m3u8", ".mov", ".webm")
_TZ_BJ = timezone(timedelta(hours=8))


def is_xhs_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if any(host == m or host.endswith("." + m) for m in _XHS_HOST_MARKERS):
        return True
    return bool(extract_xhs_url(url))


def is_xhs_video_url(url: str) -> bool:
    path = (url or "").split("?", 1)[0].rsplit("#", 1)[0].lower()
    return path.endswith(_VIDEO_EXTS)


def _format_ms(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return str(value)
    if ts > 10_000_000_000:
        ts //= 1000
    try:
        return (
            datetime.fromtimestamp(ts, tz=timezone.utc)
            .astimezone(_TZ_BJ)
            .strftime("%Y-%m-%d %H:%M:%S")
        )
    except (OSError, OverflowError, ValueError):
        return str(value)


def _https(url: str) -> str:
    if url.startswith("http://"):
        return "https://" + url[7:]
    return url


def _parse_count(value: Any) -> int:
    if isinstance(value, bool) or value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().replace(",", "").replace("+", "")
    if not text:
        return 0
    multiplier = 1
    if text.endswith(("万", "w", "W")):
        multiplier = 10_000
        text = text[:-1].strip()
    elif text.endswith("亿"):
        multiplier = 100_000_000
        text = text[:-1].strip()
    elif text.endswith(("k", "K")):
        multiplier = 1_000
        text = text[:-1].strip()
    try:
        return max(0, int(float(text) * multiplier))
    except ValueError:
        return 0


@dataclass
class XhsDetail:
    id: str
    title: str
    description: str
    push_time: str
    update_time: str
    username: str
    userid: str
    download_urls: list[str]
    tags: str = ""
    avatar: str = ""
    video_urls: list[str] = field(default_factory=list)
    xsec_token: str = ""
    source_url: str = ""
    liked_count: int = 0
    collected_count: int = 0
    comment_count: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "XhsDetail":
        download_urls = [str(u) for u in (data.get("下载地址") or data.get("download_urls") or [])]
        video_urls = [str(u) for u in (data.get("video_urls") or [])]
        if not video_urls:
            video_urls = [u for u in download_urls if is_xhs_video_url(u)]
        return cls(
            id=str(data.get("作品ID") or data.get("id") or ""),
            title=str(data.get("作品标题") or data.get("title") or ""),
            description=str(data.get("作品描述") or data.get("description") or ""),
            push_time=str(data.get("发布时间") or data.get("push_time") or ""),
            update_time=str(data.get("最后更新时间") or data.get("update_time") or ""),
            username=str(data.get("作者昵称") or data.get("username") or ""),
            userid=str(data.get("作者ID") or data.get("userid") or ""),
            download_urls=download_urls,
            tags=str(data.get("作品标签") or data.get("tags") or ""),
            avatar=str(data.get("avatar") or data.get("作者头像") or ""),
            video_urls=video_urls,
            xsec_token=str(data.get("xsec_token") or ""),
            source_url=str(data.get("source_url") or ""),
            liked_count=_parse_count(data.get("点赞数") or data.get("liked_count")),
            collected_count=_parse_count(data.get("收藏数") or data.get("collected_count")),
            comment_count=_parse_count(data.get("评论数") or data.get("comment_count")),
        )


def _parse_initial_state(html: str) -> dict[str, Any]:
    idx = html.find("__INITIAL_STATE__=")
    if idx < 0:
        raise RuntimeError("未获取到小红书数据")
    raw = html[idx:].split("=", 1)[1]
    end = raw.find("</script>")
    if end < 0:
        raise RuntimeError("未获取到小红书数据")
    raw = raw[:end].strip()
    if raw.endswith(";"):
        raw = raw[:-1]
    raw = re.sub(r"\bundefined\b", "null", raw)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError("小红书页面数据解析失败") from e
    if not isinstance(data, dict):
        raise RuntimeError("未获取到小红书数据")
    return data


def _note_token(note: dict[str, Any], wrap: dict[str, Any] | None = None) -> str:
    """游客页面的 token 在 note.xsecToken（驼峰），登录态有时在 xsec_token。"""
    for value in (
        note.get("xsecToken"),
        note.get("xsec_token"),
        (wrap or {}).get("xsecToken"),
        (wrap or {}).get("xsec_token"),
    ):
        if isinstance(value, str) and value:
            return value
    return ""


def _note_from_state(state: dict[str, Any]) -> dict[str, Any]:
    note_map = (state.get("note") or {}).get("noteDetailMap") or {}
    if isinstance(note_map, dict):
        for wrap in note_map.values():
            if isinstance(wrap, dict) and isinstance(wrap.get("note"), dict):
                note = dict(wrap["note"])
                token = _note_token(note, wrap)
                if token:
                    note["xsec_token"] = token
                return note
    items = ((state.get("feed") or {}).get("undertakeNote") or {}).get("items") or []
    if isinstance(items, list):
        for item in items:
            card = (item or {}).get("noteCard") if isinstance(item, dict) else None
            if isinstance(card, dict):
                card = dict(card)
                token = _note_token(card, item)
                if token:
                    card["xsec_token"] = token
                return card
    raise RuntimeError("未获取到数据")


def _first_url(*candidates: Any) -> str:
    for value in candidates:
        if isinstance(value, str) and value.startswith("http"):
            return _https(value)
        if isinstance(value, list):
            found = _first_url(*value)
            if found:
                return found
    return ""


def _pick_from_stream(stream: Any) -> str:
    if not isinstance(stream, dict):
        return ""
    for codec in ("h264", "h265", "h266", "av1"):
        items = stream.get(codec) or []
        if not isinstance(items, list) or not items:
            continue
        chosen = next(
            (it for it in items if isinstance(it, dict) and it.get("defaultStream")), None
        )
        if not isinstance(chosen, dict):
            chosen = next((it for it in items if isinstance(it, dict)), None)
        if not isinstance(chosen, dict):
            continue
        url = _first_url(
            chosen.get("masterUrl"),
            chosen.get("master_url"),
            chosen.get("backupUrls"),
            chosen.get("backup_urls"),
        )
        if url:
            return url
    return ""


def _pick_video_url(video: Any) -> str:
    if not isinstance(video, dict):
        return ""
    url = _pick_from_stream((video.get("media") or {}).get("stream"))
    if url:
        return url
    media_v2 = video.get("mediaV2")
    if isinstance(media_v2, str) and media_v2.strip():
        try:
            parsed = json.loads(media_v2)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            url = _pick_from_stream(parsed.get("stream"))
            if url:
                return url
            opaque = (parsed.get("video") or {}).get("opaque1") or {}
            url = _first_url(
                opaque.get("default_screencast_stream") if isinstance(opaque, dict) else ""
            )
            if url:
                return url
    return ""


def _detail_from_note(note: dict[str, Any], source_url: str = "") -> XhsDetail:
    user = note.get("user") or {}
    if not isinstance(user, dict):
        user = {}
    images: list[str] = []
    for im in note.get("imageList") or []:
        if not isinstance(im, dict):
            continue
        url = _first_url(im.get("urlDefault"), im.get("url"), im.get("urlPre"))
        if url:
            images.append(url)
    video_url = _pick_video_url(note.get("video"))
    video_urls = [video_url] if video_url else []
    download_urls = list(images)
    if video_url and video_url not in download_urls:
        download_urls.append(video_url)
    tags: list[str] = []
    for tag in note.get("tagList") or []:
        if isinstance(tag, dict):
            name = str(tag.get("name") or "").strip()
        else:
            name = str(tag).strip()
        if name:
            tags.append(name)
    interact = note.get("interactInfo") or note.get("interact_info") or {}
    if not isinstance(interact, dict):
        interact = {}
    return XhsDetail(
        id=str(note.get("noteId") or note.get("id") or ""),
        title=str(note.get("title") or note.get("displayTitle") or note.get("display_title") or ""),
        description=str(note.get("desc") or ""),
        push_time=_format_ms(note.get("time")),
        update_time=_format_ms(note.get("lastUpdateTime")),
        username=str(user.get("nickname") or user.get("nickName") or user.get("nick_name") or ""),
        userid=str(user.get("userId") or user.get("userid") or user.get("user_id") or ""),
        download_urls=download_urls,
        tags=" ".join(tags),
        avatar=_https(str(user.get("avatar") or "")),
        video_urls=video_urls,
        xsec_token=str(note.get("xsec_token") or ""),
        source_url=source_url,
        liked_count=_parse_count(interact.get("likedCount") or interact.get("liked_count")),
        collected_count=_parse_count(
            interact.get("collectedCount") or interact.get("collected_count")
        ),
        comment_count=_parse_count(interact.get("commentCount") or interact.get("comment_count")),
    )


def _fetch_html(url: str) -> str:
    with curl_session() as session:
        resp = session.get(
            url,
            headers={"Accept": _ACCEPT, "Accept-Language": "zh-CN,zh;q=0.9"},
            allow_redirects=True,
            timeout=30,
        )
        resp.raise_for_status()
        return resp.text or ""


def _fetch_mobile_html(url: str) -> str:
    """用移动端 UA 打开分享页，首屏数据里带 commentData。

    必须带完整的浏览器导航头（sec-fetch-* / sec-ch-ua-*），
    只改 User-Agent 会被重定向到 website-login/captcha。
    """
    with curl_session() as session:
        resp = session.get(
            url,
            headers={
                "Accept": _ACCEPT,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "User-Agent": _MOBILE_UA,
                "Upgrade-Insecure-Requests": "1",
                "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"',
                "sec-ch-ua-mobile": "?1",
                "sec-ch-ua-platform": '"Android"',
                "sec-fetch-site": "none",
                "sec-fetch-mode": "navigate",
                "sec-fetch-user": "?1",
                "sec-fetch-dest": "document",
            },
            allow_redirects=True,
            timeout=30,
        )
        resp.raise_for_status()
        return resp.text or ""


def _mobile_comment_data(html: str) -> dict[str, Any] | None:
    """移动端分享页把评论放在 __INITIAL_STATE__.noteData.data.commentData。"""
    try:
        state = _parse_initial_state(html)
    except RuntimeError:
        return None
    data = ((state.get("noteData") or {}).get("data") or {}).get("commentData")
    if isinstance(data, dict) and isinstance(data.get("comments"), list):
        return data
    # 兼容部分页面仍走 note.noteDetailMap 的情况
    note_map = (state.get("note") or {}).get("noteDetailMap") or {}
    if isinstance(note_map, dict):
        for wrap in note_map.values():
            if not isinstance(wrap, dict):
                continue
            data = wrap.get("comments")
            if isinstance(data, dict) and isinstance(data.get("comments"), list):
                return data
    return None


def _like_text(value: Any) -> str:
    """移动端 likeCount 是数字，0 也要显示出来，不能当成空值丢掉。"""
    if value is None or value == "":
        return ""
    return str(value)


def _parse_mobile_comments(data: dict[str, Any], limit: int = 20) -> list[Comment]:
    """移动端字段是 camelCase：subComments / likeCount / ipLocation / user.image。"""
    comments: list[Comment] = []
    for raw in data.get("comments") or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("content") or "").strip()
        if not text:
            continue
        user = raw.get("user") or {}
        children: list[Comment] = []
        for sub in raw.get("subComments") or []:
            if not isinstance(sub, dict):
                continue
            sub_text = str(sub.get("content") or "").strip()
            if not sub_text:
                continue
            sub_user = sub.get("user") or {}
            target = (sub.get("targetComment") or {}).get("user") or {}
            children.append(
                Comment(
                    author=str(sub_user.get("nickname") or ""),
                    text=sub_text,
                    created_time=_format_ms(sub.get("time")),
                    like_count=_like_text(sub.get("likeCount")),
                    location=str(sub.get("ipLocation") or ""),
                    reply_to=str(target.get("nickname") or ""),
                    avatar_url=_https(str(sub_user.get("image") or "")),
                )
            )
        comments.append(
            Comment(
                author=str(user.get("nickname") or ""),
                text=text,
                created_time=_format_ms(raw.get("time")),
                like_count=_like_text(raw.get("likeCount")),
                location=str(raw.get("ipLocation") or ""),
                avatar_url=_https(str(user.get("image") or "")),
                children=children,
            )
        )
        if len(comments) >= limit:
            break
    return comments


def parse_xhs_comments(payload: dict[str, Any], limit: int = 20) -> list[Comment]:
    """comment/page 的评论在 data.comments，楼中楼在 sub_comments。"""
    data = payload.get("data") or {}
    comments: list[Comment] = []
    for raw in data.get("comments") or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("content") or "").strip()
        if not text:
            continue
        user = raw.get("user_info") or {}
        children: list[Comment] = []
        for sub in raw.get("sub_comments") or []:
            if not isinstance(sub, dict):
                continue
            sub_text = str(sub.get("content") or "").strip()
            if not sub_text:
                continue
            sub_user = sub.get("user_info") or {}
            target = (sub.get("target_comment") or {}).get("user_info") or {}
            children.append(
                Comment(
                    author=str(sub_user.get("nickname") or ""),
                    text=sub_text,
                    created_time=_format_ms(sub.get("create_time")),
                    like_count=str(sub.get("like_count") or ""),
                    location=str(sub.get("ip_location") or ""),
                    reply_to=str(target.get("nickname") or ""),
                    avatar_url=_https(str(sub_user.get("image") or "")),
                )
            )
        comments.append(
            Comment(
                author=str(user.get("nickname") or ""),
                text=text,
                created_time=_format_ms(raw.get("create_time")),
                like_count=str(raw.get("like_count") or ""),
                location=str(raw.get("ip_location") or ""),
                avatar_url=_https(str(user.get("image") or "")),
                children=children,
            )
        )
        if len(comments) >= limit:
            break
    return comments


_XHS_COMMENT_API = "https://edith.xiaohongshu.com/api/sns/web/v2/comment/page"
_XHS_PAGE_TOKEN_RE = re.compile(r"[?&]xsec_token=([A-Za-z0-9_\-+/=%]+)")


def _xhs_comment_headers(referer: str) -> dict[str, str]:
    """浏览器实际用站点根作 Referer，并带 sec-fetch-* 预检头。"""
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": referer,
        "Origin": "https://www.xiaohongshu.com",
        "sec-fetch-site": "same-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }


def _fetch_xhs_comments(
    note_id: str,
    xsec_token: str,
    referer: str,
    cursor: str = "",
    top_comment_id: str = "",
) -> dict[str, Any]:
    """游客态也能拿到前 10 条评论；xsec_token 缺失时先按 note_id 直接试。"""
    params = {
        "note_id": note_id,
        "cursor": cursor,
        "top_comment_id": top_comment_id,
        "image_formats": "jpg,webp,avif",
    }
    if xsec_token:
        params["xsec_token"] = xsec_token
    with curl_session() as session:
        resp = session.get(
            _XHS_COMMENT_API,
            params=params,
            headers=_xhs_comment_headers(referer),
            allow_redirects=True,
            timeout=30,
        )
        if resp.status_code == 406:
            raise RuntimeError(
                "小红书评论接口拒绝访问（HTTP 406）：x-s 签名校验未通过。"
                "签名由浏览器 JS 生成，纯 HTTP 无法构造"
            )
        if resp.status_code == 461:
            raise RuntimeError(
                "小红书评论接口拒绝访问（HTTP 461）：签名与会话已通过，"
                "但设备指纹校验失败，需要真实浏览器环境"
            )
        if resp.status_code in (401, 403):
            raise RuntimeError(f"小红书评论接口拒绝访问（HTTP {resp.status_code}）")
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("小红书评论接口返回异常")
    if data.get("success") is False:
        raise RuntimeError(str(data.get("msg") or "小红书评论获取失败"))
    return data


def _token_from_url(url: str) -> str:
    m = _XHS_PAGE_TOKEN_RE.search(url or "")
    if not m:
        return ""
    return unquote(m.group(1))


def _as_share_url(url: str, note_id: str) -> str:
    """把 explore / item 链接统一成移动端能直出的 discovery/item 分享页。"""
    if not note_id:
        return ""
    token = _token_from_url(url)
    if not token:
        return ""
    return (
        f"https://www.xiaohongshu.com/discovery/item/{note_id}"
        f"?app_platform=ios&app_version=9.53.3&share_from_user_hidden=true"
        f"&xsec_source=app_share&type=normal&xsec_token={quote(token, safe='')}"
        f"&author_share=1&xhsshare=CopyLink"
    )


class XhsService:
    @staticmethod
    async def detail(url: str) -> XhsDetail:
        html = await asyncio.to_thread(_fetch_html, url)
        note = _note_from_state(_parse_initial_state(html))
        detail = _detail_from_note(note, url)
        if not detail.id and not detail.title and not detail.description:
            raise RuntimeError("未获取到数据")
        return detail

    @staticmethod
    async def comments(url: str, detail: XhsDetail | None = None, limit: int = 20) -> list[Comment]:
        """移动端分享页会把评论内嵌进首屏数据，优先走这条路绕开签名风控。"""
        if detail is None:
            detail = await XhsService.detail(url)
        if not detail.id:
            raise RuntimeError("未获取到小红书作品 ID")

        mobile = await _mobile_comments(url, limit)
        if mobile:
            return mobile
        # explore 路径在移动端 UA 下会被安全服务拦成 notFoundPage，
        # 换成 discovery/item 分享页再试一次。
        share_url = _as_share_url(detail.source_url or url, detail.id)
        if share_url and share_url != url:
            mobile = await _mobile_comments(share_url, limit)
            if mobile:
                return mobile

        token = detail.xsec_token or _token_from_url(detail.source_url or url)
        # 浏览器请求时 Referer 是站点根，不是笔记页。
        referer = "https://www.xiaohongshu.com/"
        comments: list[Comment] = []
        cursor = ""
        while len(comments) < limit:
            try:
                payload = await asyncio.to_thread(
                    _fetch_xhs_comments, detail.id, token, referer, cursor
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    "移动端分享页未返回评论（该笔记在移动端可能被风控隐藏），"
                    f"PC 接口兜底也失败：{exc}"
                ) from exc
            batch = parse_xhs_comments(payload, limit=limit - len(comments))
            comments.extend(batch)
            data = payload.get("data") or {}
            cursor = str(data.get("cursor") or "")
            if not batch or not data.get("has_more") or not cursor:
                break
        return comments[:limit]


async def _mobile_comments(url: str, limit: int) -> list[Comment]:
    """用移动端 UA 抓分享页，从首屏数据里取评论；失败时返回空列表交给后续兜底。"""
    try:
        html = await asyncio.to_thread(_fetch_mobile_html, url)
    except Exception:
        return []
    data = _mobile_comment_data(html)
    if not data:
        return []
    return _parse_mobile_comments(data, limit=limit)
