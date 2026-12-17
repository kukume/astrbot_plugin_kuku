"""将插件已有的帖子数据交给票根渲染器。"""

from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from PIL import Image, ImageOps

from .models import PLATFORM_NAMES, CardPage
from .post_card import Author, Comment, ContentBlock, Post, PostCardRenderer

_POST_TZ = timezone(timedelta(hours=8))
_TAG_SPLIT_RE = re.compile(r"[\s,，;；/]+")


def _fit_image(image: Image.Image, target_width: int) -> Image.Image:
    """保持比例缩放配图：中大图轻微放大以对齐内容列宽，小表情包保持原尺寸。"""
    terminal = getattr(image, "_terminal_svg", False)
    image = ImageOps.exif_transpose(image)
    max_height = 2400 if terminal else 1440
    max_upscale = 1.25 if image.width >= target_width * 0.55 else 1.0
    scale = min(target_width / image.width, max_height / image.height, max_upscale)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    rgba = image.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
    paper = Image.new("RGB", size, "white")
    paper.paste(rgba, mask=rgba.getchannel("A"))
    return paper


def _date(value: str) -> tuple[datetime | None, str]:
    value = value.strip()
    if not value:
        return None, ""
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None, value
    if date.tzinfo is None:
        date = date.replace(tzinfo=_POST_TZ)
    return date, ""


def _parse_tags(raw: str) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for part in _TAG_SPLIT_RE.split(raw.strip()):
        tag = part.lstrip("#＃").strip()
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def _comment(data) -> Comment:
    date, date_label = _date(data.created_time)
    author = data.author or "匿名"
    target = str(data.reply_to).lstrip("@")
    if target.isdigit():
        target = "#" + target
    footer = " · ".join(
        part
        for part in (f"#{str(data.floor).lstrip('#')}" if data.floor else "", data.location)
        if part
    )
    try:
        likes = int(data.like_count or 0)
    except (TypeError, ValueError):
        likes = 0
        if data.like_count:
            footer = " · ".join(filter(None, (footer, f"赞 {data.like_count}")))
    return Comment(
        author=Author(author, avatar=data.avatar),
        content=data.text or "（无内容）",
        created_at=date,
        date_label=date_label,
        likes=likes,
        reply_to=target or None,
        note=footer,
        is_author=bool(data.is_author),
        replies=[_comment(reply) for reply in data.children],
    )


def render_card(
    page: CardPage,
    images,
    avatar,
    *,
    font_loader,
    mono_loader,
    theme: str = "paper",
    width: int = 860,
    scale: int = 2,
    max_comments: int = 10,
) -> bytes:
    renderer = PostCardRenderer(
        theme=theme,
        width=width,
        scale=scale,
        max_comments=max_comments,
        font_loader=font_loader,
        mono_loader=mono_loader,
    )
    image_iter = iter(images)
    blocks: list[ContentBlock] = []
    tags: list[str] = []
    seen_tags: set[str] = set()
    for item in page.items:
        kind = item.get("type")
        body = str(item.get("text") or "")
        label = str(item.get("label") or item.get("language") or item.get("author") or "")
        if label in {"正文", "内容"}:
            label = ""
        if kind == "text" and label in {"标签", "话题"}:
            for tag in _parse_tags(body):
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    tags.append(tag)
            continue
        if kind == "image":
            image = next(image_iter, None)
            if image is not None:
                image = _fit_image(image, (width - 2 * (renderer.M + renderer.P)) * scale)
            blocks.append(ContentBlock(kind, image=image))
        elif kind == "divider" or (kind in {"text", "heading", "quote", "code"} and body.strip()):
            blocks.append(ContentBlock(kind, text=body, label=label))
    if not blocks:
        blocks.append(ContentBlock("text", text="原帖暂无可展示内容。"))

    date, date_label = _date(page.created_time)
    handle = page.author_nickname if page.author_nickname != page.author_name else ""
    source_name = PLATFORM_NAMES.get(page.platform, page.platform.upper() or "论坛")
    post = Post(
        content="",
        author=Author(page.author_name or "匿名作者", handle=handle or None, avatar=avatar),
        created_at=date,
        date_label=date_label,
        title=page.question_title or page.page_title or None,
        source=source_name,
        platform=page.platform or "",
        post_id=page.answer_id,
        url=page.source_url,
        tags=tags,
        blocks=blocks,
        category=page.question_description or page.badge,
        stats=page.stats,
        comment_total=page.comment_total,
        comments=[_comment(comment) for comment in page.comments[:max_comments]],
        comment_status=page.comment_status,
    )
    output = io.BytesIO()
    renderer.render(post).save(output, format="PNG", optimize=True, compress_level=6)
    return output.getvalue()
