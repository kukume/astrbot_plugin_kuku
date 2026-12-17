"""带范围校验与失败清理的分片下载。"""

from __future__ import annotations

import re
from pathlib import Path

from .http_client import http_client


async def segments_download(
    file_path: str | Path,
    url: str,
    headers: dict[str, str] | None = None,
) -> Path:
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    start = 0
    chunk_size = 4_000_000
    try:
        with path.open("wb") as output:
            while True:
                end = start + chunk_size - 1
                response = await http_client.get(
                    url,
                    headers={**(headers or {}), "Range": f"bytes={start}-{end}"},
                    follow_redirects=True,
                )
                response.raise_for_status()
                if response.status_code == 200:
                    # 不支持 Range，返回的是整个文件，不能追加到之前的分片。
                    output.seek(0)
                    output.truncate()
                    output.write(response.content)
                    break
                if response.status_code != 206:
                    raise RuntimeError(f"下载返回异常状态码: {response.status_code}")
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", "")
                )
                if not match:
                    raise RuntimeError("下载响应缺少有效的 Content-Range")
                actual_start, actual_end, total = map(int, match.groups())
                if (
                    actual_start != start
                    or actual_end < start
                    or actual_end >= total
                    or len(response.content) != actual_end - actual_start + 1
                ):
                    raise RuntimeError("下载响应分片范围或长度不匹配")
                output.write(response.content)
                start = actual_end + 1
                if start == total:
                    break
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path
