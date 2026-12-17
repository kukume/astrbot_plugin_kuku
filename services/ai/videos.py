from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from ...utils.config import get_config
from ...utils.http_client import http_client
from ...utils.paths import TMP_DIR


class VideoService:
    @classmethod
    def _api_key(cls) -> str:
        key = get_config("openai_api_key")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        return key

    @classmethod
    def _base_url(cls) -> str:
        return (get_config("openai_base_url") or "https://api.openai.com/v1").rstrip("/")

    @classmethod
    def _model(cls) -> str:
        return get_config("openai_video_model") or "grok-imagine-video"

    @classmethod
    async def video(cls, prompt: str, model: str | None = None) -> str | Path:
        api_key = cls._api_key()
        base_url = cls._base_url()
        model = model or cls._model()
        # xAI 原生接口使用 /videos/generations；兼容网关仍沿用 /videos。
        create_path = (
            "/videos/generations" if urlsplit(base_url).hostname == "api.x.ai" else "/videos"
        )
        create_resp = await http_client.post(
            f"{base_url}{create_path}",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": model, "prompt": prompt},
            follow_redirects=True,
        )
        create_resp.raise_for_status()
        create_data = create_resp.json()
        video_id = create_data.get("id") or create_data.get("request_id")
        if not video_id:
            raise RuntimeError(f"video id not found: {create_data}")
        video = create_data
        for attempt in range(121):
            status = video.get("status")
            if status in ("done", "completed", "succeeded"):
                url = (video.get("video") or {}).get("url")
                if url:
                    return url
                if status == "done" or not create_data.get("id"):
                    raise RuntimeError(f"video url not found: {video}")
                # 内容接口通常需要鉴权，QQ 等消息平台无法携带 API Key 下载。
                return await cls._download_video(f"{base_url}/videos/{video_id}/content", api_key)
            if status in ("failed", "expired", "cancelled", "canceled"):
                raise RuntimeError(video.get("error") or f"video generation failed: {video}")
            if attempt == 120:
                break
            await asyncio.sleep(5)
            poll = await http_client.get(
                f"{base_url}/videos/{video_id}",
                headers={"Authorization": f"Bearer {api_key}"},
                follow_redirects=True,
            )
            poll.raise_for_status()
            video = poll.json()
        raise RuntimeError(f"video generation timeout: {video}")

    @staticmethod
    async def _download_video(url: str, api_key: str) -> Path:
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        output = TMP_DIR / f"ai_video_{uuid.uuid4().hex}.mp4"
        try:
            async with http_client.stream(
                "GET", url, headers={"Authorization": f"Bearer {api_key}"}, follow_redirects=True
            ) as response:
                response.raise_for_status()
                with output.open("wb") as file:
                    async for chunk in response.aiter_bytes():
                        file.write(chunk)
            if not output.stat().st_size:
                raise RuntimeError("视频内容为空")
            return output
        except BaseException:
            output.unlink(missing_ok=True)
            raise
