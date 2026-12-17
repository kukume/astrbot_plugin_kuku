from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .s3 import S3Utils

send_video_lock = asyncio.Semaphore(2)


def extract_images(event: AstrMessageEvent) -> list[Comp.Image]:
    return [m for m in event.get_messages() if isinstance(m, Comp.Image)]


def find_json_segment(event: AstrMessageEvent) -> dict[str, Any] | None:
    def parse(raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                return None
        if not isinstance(raw, dict):
            return None
        # OneBot 原始消息段会在 data 内再包装一层 JSON。
        if set(raw) == {"data"}:
            return parse(raw["data"])
        return raw

    for m in event.get_messages():
        type_name = m.__class__.__name__.lower()
        raw = getattr(m, "data", None) or getattr(m, "content", None)
        if type_name == "json" or str(getattr(m, "type", "")) == "json":
            payload = parse(raw)
            if payload is not None:
                return payload
    try:
        message_obj = event.message_obj
        raw_message = getattr(message_obj, "raw_message", None)
        if isinstance(raw_message, dict):
            raw_message = raw_message.get("message")
        if isinstance(raw_message, list):
            for seg in raw_message:
                if isinstance(seg, dict) and seg.get("type") == "json":
                    payload = parse(seg.get("data"))
                    if payload is not None:
                        return payload
    except Exception as e:
        logger.debug(f"find_json_segment fallback failed: {e}")
    return None


def png_component(data: bytes) -> Comp.Image:
    return Comp.Image.fromBase64(base64.b64encode(data).decode())


async def send_video_or_file(event: AstrMessageEvent, file_path: Path, filename: str | None = None):
    """小文件发视频，大文件走群文件。优先 S3 预签名 URL。"""
    filename = filename or file_path.name
    size = file_path.stat().st_size
    key = f"tmp/{filename}"
    url = None
    try:
        await asyncio.to_thread(S3Utils.put_object, key, file_path)
        url = await asyncio.to_thread(S3Utils.presigned_url, key)
    except Exception as e:
        logger.warning(f"S3 upload failed, fallback local file: {e}")

    if size > 50 * 1024 * 1024:
        if not hasattr(event, "bot"):
            raise RuntimeError("大文件上传需要 OneBot v11 平台")
        group_id = event.get_group_id()
        if not group_id:
            raise RuntimeError("大文件仅支持群聊上传")
        if url:
            try:
                downloaded = await event.bot.api.call_action("download_file", url=url)
                remote_path = downloaded.get("file") or downloaded.get("data", {}).get("file")
                await event.bot.api.call_action(
                    "upload_group_file",
                    group_id=int(group_id),
                    file=remote_path,
                    name=filename,
                )
                return
            except Exception as e:
                logger.warning(f"upload_group_file via url failed: {e}")
        await event.bot.api.call_action(
            "upload_group_file",
            group_id=int(group_id),
            file=str(file_path.resolve()),
            name=filename,
        )
        return

    if url:
        await event.send(event.chain_result([Comp.Video.fromURL(url)]))
    else:
        await event.send(event.chain_result([Comp.Video.fromFileSystem(str(file_path.resolve()))]))


def extract_url(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(0) if match else None


_SLASH_CMD_RE = re.compile(r"^/(?:\S+|$)")


def is_slash_command_message(event: Any, req: Any = None) -> bool:
    """判断原始消息是否为 /xxx 形式的指令，兼容 AstrBot 剥离 wake_prefix 后的事件结构。"""
    candidates: list[str] = []
    message_obj = getattr(event, "message_obj", None)
    raw_msg_str = getattr(message_obj, "message_str", None)
    if isinstance(raw_msg_str, str) and raw_msg_str.strip():
        candidates.append(raw_msg_str.strip())

    plain_cls = getattr(Comp, "Plain", None)
    get_messages = getattr(event, "get_messages", None)
    if callable(get_messages):
        try:
            for seg in get_messages() or ():
                if (plain_cls is not None and isinstance(seg, plain_cls)) or (
                    seg.__class__.__name__.lower() == "plain"
                ):
                    text = getattr(seg, "text", None)
                    if isinstance(text, str) and text.strip():
                        candidates.append(text.strip())
                        break
        except Exception:
            pass

    msg_str = getattr(event, "message_str", None)
    if isinstance(msg_str, str) and msg_str.strip():
        candidates.append(msg_str.strip())

    prompt = getattr(req, "prompt", None)
    if isinstance(prompt, str) and prompt.strip():
        candidates.append(prompt.strip())

    return any(_SLASH_CMD_RE.match(text) for text in candidates)
