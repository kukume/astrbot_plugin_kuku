"""生成并发送媒体，向聊天模型只返回执行状态。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.ai.images import ImageService
from ..services.ai.videos import VideoService
from ..utils.config import get_config
from ..utils.messages import extract_images, send_video_or_file

_image_lock = asyncio.Lock()
_video_lock = asyncio.Lock()


async def generate_image(event: AstrMessageEvent, prompt: str) -> str:
    prompt = prompt.strip()
    if not prompt:
        return "未生成图片：缺少绘画描述，请向用户询问具体需求。"
    if not get_config("openai_api_key"):
        return "未生成图片：尚未配置插件的 openai_api_key，请通知管理员配置。"
    images = extract_images(event)
    if len(images) > 1:
        return "未生成图片：当前只支持一张参考图，请用户只附带一张图片。"
    if _image_lock.locked():
        return "未生成图片：已有图片任务正在处理，请稍后再试，不要自动重试。"
    async with _image_lock:
        try:
            await event.send(event.plain_result("正在生成图片，请稍候…"))
            reference = None
            if images:
                reference = base64.b64decode(await images[0].convert_to_base64(), validate=True)
                if not reference:
                    return "未生成图片：参考图为空，请用户重新发送图片。"
            image = await ImageService.image(prompt, reference)
            await event.send(event.chain_result([Comp.Image.fromBase64(image)]))
        except Exception:
            logger.exception("AI 图片生成或发送失败")
            return "图片生成或发送失败，请通知用户检查模型配置或联系管理员查看日志。不要自动重试。"
    return "图片已生成并发送到当前会话。无需再次发送，也不要再次调用工具生成相同图片。"


async def generate_video(event: AstrMessageEvent, prompt: str) -> str:
    prompt = prompt.strip()
    if not prompt:
        return "未生成视频：缺少视频描述，请向用户询问具体需求。"
    if not get_config("openai_api_key"):
        return "未生成视频：尚未配置插件的 openai_api_key，请通知管理员配置。"
    if _video_lock.locked():
        return "未生成视频：已有视频任务正在处理，请稍后再试，不要自动重试。"
    async with _video_lock:
        output = None
        try:
            await event.send(event.plain_result("正在生成视频，可能需要几分钟，请稍候…"))
            output = await VideoService.video(prompt)
            if isinstance(output, Path):
                await send_video_or_file(event, output)
            else:
                await event.send(event.chain_result([Comp.Video.fromURL(output)]))
        except Exception:
            logger.exception("AI 视频生成或发送失败")
            return "视频生成或发送失败，请通知用户检查模型配置或联系管理员查看日志。不要自动重试。"
        finally:
            if isinstance(output, Path):
                output.unlink(missing_ok=True)
    return "视频已生成并发送到当前会话。无需再次发送，也不要再次调用工具生成相同视频。"
