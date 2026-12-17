"""异步调用媒体处理进程。"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

logger = logging.getLogger(__name__)


async def run_ffmpeg(args: list[str]) -> None:
    """调用 ffmpeg（AstrBot 环境一般自带）。传参数列表，避免 Windows 走 cmd /C 把路径转义坏。"""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await proc.communicate()
    except BaseException:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        # 排空管道并回收进程，取消下载/热重载后不留下后台 ffmpeg。
        await proc.communicate()
        raise
    if stdout:
        logger.info(stdout.decode(errors="ignore"))
    if stderr:
        log = logger.error if proc.returncode else logger.debug
        log(stderr.decode(errors="ignore"))
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed with code {proc.returncode}")
