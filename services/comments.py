"""各平台评论的统一数据模型与文本格式化。"""

from __future__ import annotations

from ..rendering.models import Comment as Comment


def _prefix(comment: Comment) -> str:
    name = comment.author or "匿名"
    if comment.is_author:
        name += "（作者）"
    if comment.reply_to:
        name += f" 回复 @{comment.reply_to}"
    if comment.floor:
        name += f" #{comment.floor}"
    return name


def _suffix(comment: Comment) -> str:
    parts = [p for p in (comment.location, comment.created_time) if p]
    if comment.like_count:
        parts.append(f"赞 {comment.like_count}")
    return "  ·  ".join(parts)


def format_comment(comment: Comment, *, indent: int = 0) -> str:
    head = _prefix(comment)
    suffix = _suffix(comment)
    if suffix:
        head = f"{head}  ·  {suffix}"
    pad = "    " * indent
    text = (comment.text or "").strip() or "（无内容）"
    lines = [f"{pad}{head}"]
    if indent:
        lines.append(f"{pad}↳ {text}")
    else:
        lines.append(f"{pad}{text}")
    return "\n".join(lines)


def format_comments(comments: list[Comment], *, limit: int = 10) -> str:
    """把评论整理成便于阅读的文本；每条评论最多带两条楼中楼。"""
    if not comments:
        return "暂无评论"
    chunks: list[str] = []
    for comment in comments[:limit]:
        block = [format_comment(comment)]
        for child in comment.children[:2]:
            block.append(format_comment(child, indent=1))
        chunks.append("\n".join(block))
    return "\n\n".join(chunks)
