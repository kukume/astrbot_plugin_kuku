"""平台内容解析、图片资源准备和 SVG 解码；排版委托给 rendering。"""

from __future__ import annotations

import asyncio
import html as htmlmod
import inspect
import io
import json
import logging
import re
import threading
import unicodedata
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from PIL import Image, ImageDraw, ImageFont

from ..rendering.models import CardPage
from ..rendering.ticket import render_card
from ..utils.config import get_config
from ..utils.http_client import curl_session
from ..utils.paths import CACHE_DIR
from .comments import Comment

logger = logging.getLogger("astrbot_plugin_kuku.card_image")

_FONT_LOCAL = threading.local()
_FONT_LOCK = threading.Lock()
_FONTS_DIR = CACHE_DIR / "fonts"
_SC_FONT = _FONTS_DIR / "NotoSansSC-VF.ttf"
_MONO_FONT = _FONTS_DIR / "NotoSansMono-Regular.ttf"
_BAR_FONT = _FONTS_DIR / "xyBarMono.woff"
_FONT_SOURCES: list[tuple[Path, list[str]]] = [
    (
        _SC_FONT,
        [
            "https://github.com/notofonts/noto-cjk/raw/main/Sans/Variable/TTF/Subset/NotoSansSC-VF.ttf",
            "https://cdn.jsdelivr.net/gh/notofonts/noto-cjk@main/Sans/Variable/TTF/Subset/NotoSansSC-VF.ttf",
        ],
    ),
    (
        _MONO_FONT,
        [
            "https://github.com/notofonts/noto-fonts/raw/main/hinted/ttf/NotoSansMono/NotoSansMono-Regular.ttf",
            "https://cdn.jsdelivr.net/gh/notofonts/noto-fonts@main/hinted/ttf/NotoSansMono/NotoSansMono-Regular.ttf",
        ],
    ),
    (
        _BAR_FONT,
        ["https://res.check.place/fonts/xyBarMono.woff"],
    ),
]
# xyBarMono：ASCII + 框线/勾叉 + 盲文块（Check.Place 进度条）
_XYBAR_CP = (
    set(range(0x20, 0x7F))
    | {
        0x00B0,
        0x00B1,
        0x00B7,
        0x00D7,
        0x00F7,
        0x2103,
        0x2550,
        0x2551,
        0x255A,
        0x2560,
        0x2714,
        0x2718,
    }
    | set(range(0x2800, 0x2900))
)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def format_created_time(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    tz_bj = timezone(timedelta(hours=8))
    if value.isdigit() and len(value) >= 10:
        try:
            ts = int(value[:10])
            return (
                datetime.fromtimestamp(ts, tz=timezone.utc)
                .astimezone(tz_bj)
                .strftime("%Y-%m-%d %H:%M:%S +08:00")
            )
        except Exception:
            return value
    m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", value)
    if m:
        try:
            dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            return dt.astimezone(tz_bj).strftime("%Y-%m-%d %H:%M:%S +08:00")
        except Exception:
            return f"{m.group(1)} {m.group(2)} +08:00"
    return value


def _font_ok(path: Path) -> bool:
    if not path.exists():
        return False
    # xyBarMono 只有约 10KB
    return path.stat().st_size > (5_000 if path == _BAR_FONT else 10_000)


def _download_font(path: Path, urls: list[str]) -> None:
    if _font_ok(path):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    last_err: Exception | None = None
    for url in urls:
        try:
            logger.info(f"下载字体 {path.name}: {url}")
            headers = {"User-Agent": _UA}
            if "check.place" in url.lower():
                headers["Referer"] = "https://report.check.place/"
            data, _ = _sync_get(url, headers, timeout=180)
            if len(data) < 10_000:
                raise RuntimeError(f"文件过小: {len(data)} bytes")
            tmp.write_bytes(data)
            tmp.replace(path)
            logger.info(f"字体已保存 {path} ({path.stat().st_size} bytes)")
            return
        except Exception as e:
            last_err = e
            logger.warning(f"字体下载失败 {url}: {e}")
    raise RuntimeError(f"无法下载字体 {path.name}: {last_err}")


def ensure_fonts_sync() -> None:
    with _FONT_LOCK:
        for path, urls in _FONT_SOURCES:
            if _font_ok(path):
                continue
            try:
                _download_font(path, urls)
            except Exception as e:
                logger.warning(f"字体 {path.name} 不可用: {e}")


async def ensure_fonts() -> None:
    await asyncio.to_thread(ensure_fonts_sync)


def _with_weight(font: ImageFont.FreeTypeFont, *, bold: bool) -> ImageFont.FreeTypeFont:
    try:
        font.set_variation_by_axes([700 if bold else 400])
    except Exception:
        pass
    return font


def _font_cache() -> dict:
    # FreeType 字体实例按线程隔离，避免并发绘图共享同一个字体对象。
    if not hasattr(_FONT_LOCAL, "fonts"):
        _FONT_LOCAL.fonts = {}
    return _FONT_LOCAL.fonts


def _fallback_font(size: int, *, bold: bool = False):
    paths = (
        "C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    )
    for path in paths:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow 10.0 没有 size 参数。
        return ImageFont.load_default()


def load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont:
    cache = _font_cache()
    key = ("b" if bold else "r", size)
    cached = cache.get(key)
    if cached:
        return cached
    if _font_ok(_SC_FONT):
        font = _with_weight(ImageFont.truetype(str(_SC_FONT), size), bold=bold)
    else:
        font = _fallback_font(size, bold=bold)
    cache[key] = font
    return font


def load_mono_font(size: int) -> ImageFont.FreeTypeFont:
    cache = _font_cache()
    key = ("m", size)
    cached = cache.get(key)
    if cached:
        return cached
    path = _MONO_FONT if _font_ok(_MONO_FONT) else _SC_FONT
    if _font_ok(path):
        font = ImageFont.truetype(str(path), size)
    else:
        font = _fallback_font(size)
    cache[key] = font
    return font


def load_bar_font(size: int) -> ImageFont.FreeTypeFont | None:
    cache = _font_cache()
    key = ("xy", size)
    cached = cache.get(key)
    if cached:
        return cached
    if not _font_ok(_BAR_FONT):
        return None
    font = ImageFont.truetype(str(_BAR_FONT), size)
    cache[key] = font
    return font


# 字体（微软雅黑 / Noto Sans SC）没有彩色 emoji 字形，渲染出来是 .notdef 方框。
# 这些码位统一剔除，避免卡片上出现豆腐块。
_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),  # 各类 emoji 与符号
    (0x2600, 0x27BF),  # 杂项符号、装饰符号
    (0x2B00, 0x2BFF),  # 箭头与符号
    (0xFE00, 0xFE0F),  # 变体选择符
    (0x1F1E6, 0x1F1FF),  # 区域指示符（国旗）
    (0xE0020, 0xE007F),  # 标签字符
)


def strip_unsupported(text: str, font=None) -> str:
    """去掉字体渲染不出来的 emoji，避免出现方框。"""
    if not text:
        return ""
    out = []
    for ch in text:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES):
            continue
        out.append(ch)
    # 清理 emoji 被删后留下的多余空格
    return " ".join("".join(out).split()) if "\n" not in text else "".join(out)


def _sync_get(url: str, headers: dict[str, str], timeout: int = 30) -> tuple[bytes, str]:
    with curl_session() as session:
        resp = session.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        ctype = ""
        try:
            ctype = resp.headers.get("content-type") or ""
        except Exception:
            pass
        return resp.content, ctype


async def fetch_bytes(url: str, referer: str | None = None) -> tuple[bytes, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    if referer:
        headers["Referer"] = referer
    return await asyncio.to_thread(_sync_get, url, headers)


def _is_svg(url: str, data: bytes, content_type: str) -> bool:
    if url.lower().endswith(".svg") or url.startswith("data:image/svg+xml"):
        return True
    if "svg" in (content_type or "").lower():
        return True
    return data.lstrip().startswith(b"<svg")


def _looks_like_terminal_svg(svg: str) -> bool:
    head = svg[:2000]
    return bool(
        re.search(r'\b(width|height|x|y)="[\d.]+ch"', head) or "report.check.place" in head.lower()
    )


def rasterize_terminal_svg(svg: bytes) -> Image.Image:
    """Check.Place 一类 ch/em 终端报告：用 xyBarMono + 中文字体按字符网格画。"""
    text = svg.decode("utf-8", "replace")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    scale = 3
    font_px = 14 * scale
    ch_px = font_px / 2  # xyBarMono: UPM 240, 字宽 120, ch = 0.5em
    em_px = float(font_px)

    def unit_to_px(value: str) -> float:
        m = re.match(r"^(-?[\d.]+)(ch|em|px|%)?$", (value or "").strip())
        if not m:
            return 0.0
        n = float(m.group(1))
        unit = (m.group(2) or "px").lower()
        if unit == "ch":
            return n * ch_px
        if unit == "em":
            return n * em_px
        if unit == "%":
            return 0.0
        return n * scale

    wm = re.search(r'\bwidth="([^"]+)"', text)
    hm = re.search(r'\bheight="([^"]+)"', text)
    width = int(round(unit_to_px(wm.group(1)))) if wm else int(82 * ch_px)
    height = int(round(unit_to_px(hm.group(1)))) if hm else int(49 * em_px)
    style_m = re.search(r"<style>([\s\S]*?)</style>", text, re.I)
    classes: dict[str, dict[str, str]] = {}
    if style_m:
        for m in re.finditer(r"\.([A-Za-z0-9_-]+)\s*\{([^}]*)\}", style_m.group(1)):
            props: dict[str, str] = {}
            for pm in re.finditer(
                r"(fill|stroke|font-weight|font-style|text-decoration)\s*:\s*([^;]+)",
                m.group(2),
            ):
                props[pm.group(1)] = pm.group(2).strip().strip('"')
            classes[m.group(1)] = props

    bg = "#000000"
    bm = re.search(r'rect[^>]*width="100%"[^>]*style="fill:\s*([^"]+)"', text)
    if bm:
        bg = bm.group(1).strip()

    img = Image.new("RGB", (max(width, 1), max(height, 1)), bg)
    d = ImageDraw.Draw(img)
    font_bar = load_bar_font(font_px)
    font_ascii = font_bar or load_mono_font(font_px)
    font_cjk = load_font(font_px)
    font_cjk_bold = load_font(font_px, bold=True)

    for m in re.finditer(r"<rect\b([^>]*)/?>", text, re.I):
        attrs = m.group(1)
        if 'width="100%"' in attrs:
            continue

        def attr(name: str, default: str = "0") -> str:
            am = re.search(rf'\b{name}="([^"]+)"', attrs)
            return am.group(1) if am else default

        x = unit_to_px(attr("x"))
        y = unit_to_px(attr("y"))
        w = unit_to_px(attr("width"))
        h = unit_to_px(attr("height"))
        fill = None
        for c in attr("class", "").split():
            if "fill" in classes.get(c, {}):
                fill = classes[c]["fill"]
        if fill:
            d.rectangle([x, y, x + w, y + h], fill=fill)

    tspan_re = re.compile(r"<tspan([^>]*)>([\s\S]*?)</tspan>", re.I)
    for tm in re.finditer(r"<text\b([^>]*)>([\s\S]*?)</text>", text, re.I):
        tattrs, inner = tm.group(1), tm.group(2)
        xm = re.search(r'\bx="([^"]+)"', tattrs)
        ym = re.search(r'\by="([^"]+)"', tattrs)
        x0 = unit_to_px(xm.group(1) if xm else "0")
        y0 = unit_to_px(ym.group(1) if ym else "0")
        cursor = 0.0
        parts = tspan_re.findall(inner) or [("", inner)]
        for sattrs, stext in parts:
            stext = htmlmod.unescape(re.sub(r"<[^>]+>", "", stext)).replace("\r", "")
            cls = ""
            cm = re.search(r'\bclass="([^"]+)"', sattrs)
            if cm:
                cls = cm.group(1)
            fill = "#bbbbbb"
            underline = False
            bold = False
            for c in cls.split():
                props = classes.get(c, {})
                if "fill" in props:
                    fill = props["fill"]
                if "underline" in props.get("text-decoration", ""):
                    underline = True
                if props.get("font-weight", "").lower() in ("bold", "700"):
                    bold = True
                if c == "bold":
                    bold = True
                if c == "underline":
                    underline = True
            for ch in stext:
                if ch in "\n\x00":
                    continue
                if ch == "\x08":
                    cursor = max(0.0, cursor - ch_px)
                    continue
                if ch == "\t":
                    cursor += 8 * ch_px
                    continue
                wide = unicodedata.east_asian_width(ch) in ("F", "W")
                cells = 2 if wide else 1
                if (not wide) and ord(ch) in _XYBAR_CP:
                    font = font_ascii
                else:
                    font = font_cjk_bold if bold else font_cjk
                kw: dict = {"font": font, "fill": fill, "anchor": "lm"}
                if bold and font is font_ascii:
                    kw["stroke_width"] = max(1, scale // 2)
                    kw["stroke_fill"] = fill
                d.text((x0 + cursor, y0), ch, **kw)
                if underline:
                    tw = cells * ch_px
                    d.line(
                        (x0 + cursor, y0 + em_px * 0.35, x0 + cursor + tw, y0 + em_px * 0.35),
                        fill=fill,
                        width=max(1, scale),
                    )
                cursor += cells * ch_px

    out = img
    out._terminal_svg = True  # type: ignore[attr-defined]
    return out


def _flatten_svg_gradients(svg: str) -> str:
    """PyMuPDF 常画不出 linearGradient，改成纯色以免头像底变黑。"""
    for m in re.finditer(r'<linearGradient[^>]*id="([^"]+)"[\s\S]*?</linearGradient>', svg, re.I):
        stops = re.findall(r'stop-color="([^"]+)"', m.group(0), re.I)
        if not stops:
            continue
        svg = svg.replace(f"url(#{m.group(1)})", stops[len(stops) // 2])
    return svg


def _rasterize_plain_svg(raw: bytes) -> Image.Image | None:
    try:
        import cairosvg

        png = cairosvg.svg2png(bytestring=raw)
        return Image.open(io.BytesIO(png)).convert("RGBA")
    except Exception:
        pass
    try:
        import pymupdf

        svg = _flatten_svg_gradients(raw.decode("utf-8", "replace"))
        doc = pymupdf.open(stream=svg.encode("utf-8"), filetype="svg")
        try:
            pix = doc[0].get_pixmap(dpi=144, alpha=True)
            img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGBA")
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1])
            return bg
        finally:
            doc.close()
    except Exception:
        return None


def decode_image_bytes(url: str, data: bytes, content_type: str = "") -> Image.Image | None:
    try:
        if _is_svg(url, data, content_type):
            raw = data
            if url.startswith("data:image/svg+xml"):
                import base64
                from urllib.parse import unquote

                payload = url.split(",", 1)[-1]
                if ";base64" in url[:64]:
                    raw = base64.b64decode(payload)
                else:
                    raw = unquote(payload).encode("utf-8", "ignore")
            text = raw.decode("utf-8", "replace")
            host = (urlparse(url).netloc or "").lower()
            if "check.place" in host or _looks_like_terminal_svg(text):
                return rasterize_terminal_svg(raw)
            img = _rasterize_plain_svg(raw)
            if img:
                return img
            if _looks_like_terminal_svg(text):
                return rasterize_terminal_svg(raw)
            return None
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None


async def fetch_image(url: str, referer: str | None = None) -> Image.Image | None:
    if not url:
        return None
    try:
        data, ctype = await fetch_bytes(url, referer=referer)
        return decode_image_bytes(url, data, ctype)
    except Exception:
        return None


async def fetch_images(urls: list[str], referer: str | None = None) -> list[Image.Image | None]:
    if not urls:
        return []
    semaphore = asyncio.Semaphore(6)

    async def fetch(url):
        async with semaphore:
            return await fetch_image(url, referer=referer)

    return list(await asyncio.gather(*(fetch(url) for url in urls)))


async def _comment_avatars(data: CardPage) -> dict[str, Image.Image | None]:
    """按评论作者缓存头像，避免同一人多楼层重复下载。"""
    referer = data.avatar_referer or data.source_url
    wanted: dict[str, str] = {}
    for parent in data.comments[:10]:
        for comment in (parent, *parent.children[:2]):
            url = (comment.avatar_url or "").strip()
            if url and url not in wanted:
                wanted[url] = url
    if not wanted:
        return {}
    fetched = await fetch_images(list(wanted), referer=referer)
    result: dict[str, Image.Image | None] = {}
    for url, image in zip(wanted, fetched):
        result[url] = image
    return result


def _attach_comment_avatars(data: CardPage, avatars: dict[str, Image.Image | None]) -> None:
    if not avatars:
        return
    for parent in data.comments[:10]:
        for comment in (parent, *parent.children[:2]):
            image = avatars.get((comment.avatar_url or "").strip())
            if image is not None:
                comment.avatar = image


def _card_int(key: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(get_config(key, default))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lower, min(value, upper))


async def _resolve_images(
    urls: list[str],
    *,
    referer: str | None = None,
    prefetched: dict[str, bytes] | None = None,
) -> list[Image.Image | None]:
    if not urls:
        return []
    if not prefetched:
        return await fetch_images(urls, referer=referer)
    decoded: dict[int, Image.Image | None] = {}
    missing_indices: list[int] = []
    missing_urls: list[str] = []
    for idx, url in enumerate(urls):
        raw = prefetched.get(url)
        if raw:
            decoded[idx] = decode_image_bytes(url, raw)
        else:
            missing_indices.append(idx)
            missing_urls.append(url)
    if missing_urls:
        fetched = await fetch_images(missing_urls, referer=referer)
        for idx, image in zip(missing_indices, fetched):
            decoded[idx] = image
    return [decoded.get(i) for i in range(len(urls))]


async def _render_page(
    data: CardPage, *, prefetched_images: dict[str, bytes] | None = None
) -> bytes:
    """异步准备资源，在线程中完成测量与绘制，避免占用消息事件循环。"""
    await ensure_fonts()
    referer = data.avatar_referer or data.source_url
    urls = [str(item.get("src") or "") for item in data.items if item.get("type") == "image"]
    images, avatar, comment_avatars = await asyncio.gather(
        _resolve_images(
            urls,
            referer=data.image_referer or data.source_url,
            prefetched=prefetched_images,
        ),
        fetch_image(data.avatar_url, referer=referer),
        _comment_avatars(data),
    )
    _attach_comment_avatars(data, comment_avatars)
    theme = get_config("post_card_theme", "paper")
    return await asyncio.to_thread(
        render_card,
        data,
        images,
        avatar,
        font_loader=load_font,
        mono_loader=load_mono_font,
        theme=theme if theme in ("paper", "midnight") else "paper",
        width=_card_int("post_card_width", 860, 640, 1200),
        scale=_card_int("post_card_scale", 2, 1, 2),
        max_comments=_card_int("post_card_max_comments", 10, 1, 10),
    )


async def render_nodeseek_image(data: CardPage) -> bytes:
    return await _render_page(data)


async def render_linuxdo_image(data: CardPage) -> bytes:
    return await _render_page(data)


async def render_xhs_image(data: CardPage) -> bytes:
    return await _render_page(data)


def _ns_norm(tag_or_text) -> str:
    if tag_or_text is None:
        return ""
    if hasattr(tag_or_text, "get_text"):
        return " ".join(tag_or_text.get_text(" ", strip=True).split())
    return " ".join(str(tag_or_text).split())


def _ns_abs(base: str, src: str) -> str:
    return urllib.parse.urljoin(base, src)


def _is_ansi_pre(node: Tag) -> bool:
    if node.name not in ("pre", "code"):
        return False
    code = node if node.name == "code" else node.find("code")
    cls = " ".join((code.get("class") if code else node.get("class")) or []).lower()
    if "ansi" in cls:
        return True
    text = node.get_text()
    return "[1m" in text or "[36m" in text or "\x1b[" in text


def _checkplace_svgs(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"https://Report\.Check\.Place/[^\s\"'<>\\]+?\.svg", text or "", re.I):
        src = m.group(0).rstrip(").,，。]")
        if src not in seen:
            seen.add(src)
            found.append(src)
    return found


def _add_img(items: list[dict], seen: set[str], src: str) -> None:
    if not src or src in seen:
        return
    seen.add(src)
    items.append({"type": "image", "src": src})


def _append_nodeseek_block(node: Tag, base: str, items: list[dict], seen_img: set[str]) -> None:
    """Tab/details 内容：有图用图；ANSI 终端块改用 Check.Place SVG，不再画乱码。"""
    html = str(node)
    for img in node.find_all("img"):
        src = img.get("src") or ""
        if src:
            _add_img(items, seen_img, _ns_abs(base, src))
    for src in _checkplace_svgs(html):
        _add_img(items, seen_img, src)
    if node.find("img") or _checkplace_svgs(html):
        return
    for child in node.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "p":
            _parse_nodeseek_paragraph(child, base, items)
        elif child.name == "ul":
            lines = ["• " + _ns_norm(li) for li in child.select("li") if _ns_norm(li)]
            if lines:
                items.append({"type": "text", "text": "\n".join(lines)})
        elif child.name == "pre":
            if _is_ansi_pre(child):
                continue
            txt = "\n".join(
                line.rstrip()
                for line in child.get_text("\n", strip=True).splitlines()
                if line.strip()
            )
            if txt:
                items.append({"type": "text", "text": txt[:4000]})


def _is_svg_href(href: str) -> bool:
    h = (href or "").lower()
    return h.endswith(".svg") or "report.check.place" in h


def _collect_svg_links(node: Tag, base: str, seen: set[str], items: list[dict]) -> None:
    for a in node.find_all("a"):
        href = a.get("href") or ""
        if not _is_svg_href(href):
            continue
        src = _ns_abs(base, href)
        if src in seen:
            continue
        seen.add(src)
        items.append({"type": "image", "src": src})


def _parse_nodeseek_paragraph(child: Tag, base: str, items: list[dict]) -> None:
    text_buf: list[str] = []

    def flush() -> None:
        txt = " ".join("".join(text_buf).split()).strip()
        text_buf.clear()
        if txt:
            items.append({"type": "text", "text": txt})

    for node in child.children:
        if isinstance(node, Tag):
            if node.name == "img":
                flush()
                src = node.get("src") or ""
                if src:
                    items.append({"type": "image", "src": _ns_abs(base, src)})
            elif node.name == "br":
                text_buf.append("\n")
            else:
                text_buf.append(node.get_text(" ", strip=False))
        else:
            text_buf.append(str(node))
    flush()


def parse_nodeseek_html(url: str, body: str) -> CardPage:
    soup = BeautifulSoup(body, "html.parser")
    h1 = soup.select_one("h1")
    title = _ns_norm(h1)
    category = ""
    for a in soup.select('a[href^="/categories/"]'):
        txt = _ns_norm(a)
        if txt:
            category = txt
            break
    created_time = ""
    time_el = soup.select_one("time")
    if time_el:
        created_time = (
            time_el.get("title") or time_el.get("datetime") or _ns_norm(time_el)
        ).strip()
    author_name = ""
    for a in soup.select('a[href^="/space/"]'):
        txt = _ns_norm(a)
        if txt:
            author_name = txt
            break
    avatar_url = ""
    img = soup.select_one('img[src*="/avatar/"]')
    if img and img.get("src"):
        avatar_url = _ns_abs("https://www.nodeseek.com", img.get("src"))

    items: list[dict] = []
    seen_img: set[str] = set()
    article = soup.select_one("article.post-content")
    if article:
        for child in article.children:
            if not isinstance(child, Tag):
                continue
            if child.name == "h4":
                txt = _ns_norm(child)
                if txt:
                    items.append({"type": "text", "text": txt})
            elif child.name == "p":
                _parse_nodeseek_paragraph(child, url, items)
            elif child.name == "blockquote":
                txt = _ns_norm(child)
                if txt:
                    items.append({"type": "text", "text": "「" + txt + "」"})
            elif child.name == "ul":
                lines = ["• " + _ns_norm(li) for li in child.select("li") if _ns_norm(li)]
                if lines:
                    items.append({"type": "text", "text": "\n".join(lines)})
            elif child.name == "details":
                summary = child.select_one("summary")
                if summary:
                    txt = _ns_norm(summary)
                    if txt:
                        items.append({"type": "text", "text": "【" + txt + "】"})
                _append_nodeseek_block(child, url, items, seen_img)
            elif child.name == "div" and "nsk-magic-tabs" in (child.get("class") or []):
                tab_title = None
                for inner in child.children:
                    if not isinstance(inner, Tag):
                        continue
                    classes = inner.get("class") or []
                    if "nsk-magic-tab-title" in classes:
                        tab_title = _ns_norm(inner)
                    elif "nsk-magic-tab-body" in classes:
                        if tab_title:
                            items.append({"type": "text", "text": f"【{tab_title}】"})
                        _append_nodeseek_block(inner, url, items, seen_img)
                        tab_title = None
            _collect_svg_links(child, url, seen_img, items)
        for it in items:
            if it.get("type") == "image" and it.get("src"):
                seen_img.add(it["src"])
        _collect_svg_links(article, url, seen_img, items)

    m = re.search(r"/post-(\d+)", url)
    post_id = m.group(1) if m else str(int(datetime.now().timestamp()))
    return CardPage(
        platform="nodeseek",
        source_url=url,
        answer_id=post_id,
        page_title=title,
        question_title=title,
        question_description=category,
        author_name=author_name,
        author_nickname=author_name,
        avatar_url=avatar_url,
        avatar_referer=url,
        created_time=created_time,
        items=items,
    )


def parse_linuxdo_topic_id(url: str) -> str:
    path = (urlparse(url).path or "").rstrip("/")
    for pat in (r"/t/topic/(\d+)", r"/t/[^/]+/(\d+)", r"/t/(\d+)", r"/topic/(\d+)"):
        m = re.search(pat, path)
        if m:
            return m.group(1)
    raise ValueError("URL里没有找到 linux.do topic id")


def _ld_abs(src: str) -> str:
    if not src:
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return "https://linux.do" + src
    return src


def _ld_norm(s: str) -> str:
    s = (s or "").replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    return s.strip()


# Discord 花体/字母符号：字体缺字时全是豆腐块，改用 ASCII 用户名。
_STYLISH_RANGES = (
    (0x1D400, 0x1D7FF),  # Mathematical Alphanumeric Symbols
    (0x1F100, 0x1F1FF),  # Enclosed Alphanumeric Supplement
    (0xFF21, 0xFF5A),  # Fullwidth Latin
)


def _ld_display_name(name: str | None, username: str) -> str:
    """显示名可能是花体字符，渲染成方框时退回 ASCII 用户名。"""
    name = (name or "").strip()
    if not name:
        return username
    for ch in name:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _STYLISH_RANGES):
            return username or name
    return name


def _ld_avatar(template: str) -> str:
    if not template:
        return ""
    return _ld_abs(template.replace("{size}", "120"))


def parse_linuxdo_post(url: str, payload: dict) -> CardPage:
    topic_id = parse_linuxdo_topic_id(url)
    posts = (payload.get("post_stream") or {}).get("posts") or []
    if not posts:
        raise ValueError("linux.do 帖子没有首楼数据")
    post = posts[0]
    soup = BeautifulSoup(post.get("cooked") or "", "html.parser")
    root = soup.body or soup
    items: list[dict] = []

    def flush_text(buf: list[str]) -> None:
        txt = _ld_norm("".join(buf))
        if txt:
            items.append({"type": "text", "text": txt})

    def walk(node, buf: list[str]) -> None:
        if isinstance(node, NavigableString):
            buf.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        cls = set(node.get("class", []))
        if node.name == "br":
            buf.append("\n")
            return
        if node.name == "pre":
            flush_text(buf)
            buf.clear()
            code = node.get_text("\n", strip=False).strip("\n")
            if code.strip():
                items.append({"type": "code", "text": code})
            return
        if node.name == "img":
            flush_text(buf)
            buf.clear()
            src = _ld_abs(node.get("src") or node.get("data-src") or "")
            if src:
                items.append({"type": "image", "src": src, "alt": node.get("alt") or ""})
            return
        if node.name == "a" and "lightbox" in cls:
            flush_text(buf)
            buf.clear()
            href = _ld_abs(node.get("href") or "")
            if href:
                items.append({"type": "image", "src": href, "alt": node.get("title") or ""})
            return
        if node.name == "aside" and "quote" in cls:
            flush_text(buf)
            buf.clear()
            title_el = node.select_one(".title")
            quote_author = _ld_norm(title_el.get_text(" ", strip=True)) if title_el else ""
            q = node.find("blockquote")
            qtxt = _ld_norm(q.get_text("\n", strip=True)) if q else ""
            avatar = node.find("img", class_="avatar")
            avatar_src = _ld_abs(avatar.get("src") or "") if avatar else ""
            items.append(
                {"type": "quote", "author": quote_author, "text": qtxt, "avatar": avatar_src}
            )
            return
        for child in node.children:
            walk(child, buf)

    for child in root.children:
        if isinstance(child, NavigableString):
            t = _ld_norm(str(child))
            if t:
                items.append({"type": "text", "text": t})
            continue
        if not isinstance(child, Tag):
            continue
        if child.name in ("ul", "ol"):
            lines = []
            for li in child.find_all("li", recursive=False):
                txt = _ld_norm(li.get_text(" ", strip=True))
                if txt:
                    lines.append("• " + txt)
            if lines:
                items.append({"type": "text", "text": "\n".join(lines)})
        elif child.name == "pre":
            code = child.get_text("\n", strip=False).strip("\n")
            if code.strip():
                items.append({"type": "code", "text": code})
        elif child.name == "hr":
            items.append({"type": "divider"})
        else:
            buf: list[str] = []
            walk(child, buf)
            flush_text(buf)

    clean: list[dict] = []
    for it in items:
        if it.get("type") == "text" and not (it.get("text") or "").strip():
            continue
        if clean and it == clean[-1]:
            continue
        clean.append(it)

    avatar_template = post.get("avatar_template") or ""
    avatar_url = (
        ("https://linux.do" + avatar_template.replace("{size}", "240")) if avatar_template else ""
    )
    replies = max(0, int(payload.get("posts_count") or 0) - 1)
    stats = {
        label: count
        for label, count in (
            ("赞", int(payload.get("like_count") or 0)),
            ("回复", replies),
            ("浏览", int(payload.get("views") or 0)),
        )
        if count > 0
    }
    return CardPage(
        platform="linuxdo",
        source_url=url,
        answer_id=topic_id,
        page_title=payload.get("title") or "",
        question_title=payload.get("title") or "",
        author_name=post.get("display_username") or post.get("username") or "",
        author_nickname=post.get("username") or "",
        avatar_url=avatar_url,
        created_time=format_created_time(post.get("created_at") or ""),
        items=clean,
        stats=stats,
        comment_total=replies or None,
    )


def card_from_xhs(url: str, detail) -> CardPage:
    from .xhs import is_xhs_video_url

    items: list[dict] = []
    if getattr(detail, "description", ""):
        items.append({"type": "text", "label": "内容", "text": detail.description})
    if getattr(detail, "tags", ""):
        items.append({"type": "text", "label": "标签", "text": detail.tags})
    if getattr(detail, "update_time", "") and detail.update_time != getattr(
        detail, "push_time", ""
    ):
        items.append({"type": "text", "label": "最后更新时间", "text": detail.update_time})
    videos = set(getattr(detail, "video_urls", None) or [])
    for src in getattr(detail, "download_urls", None) or []:
        if src and src not in videos and not is_xhs_video_url(str(src)):
            items.append({"type": "image", "src": str(src)})
    answer_id = str(getattr(detail, "id", "") or int(datetime.now().timestamp()))
    title = getattr(detail, "title", "") or ""
    author = getattr(detail, "username", "") or ""
    # The image CDN rejects the xhslink share URL as a Referer.
    referer = "https://www.xiaohongshu.com/"
    comment_count = int(getattr(detail, "comment_count", 0) or 0)
    stats = {
        label: count
        for label, count in (
            ("点赞", int(getattr(detail, "liked_count", 0) or 0)),
            ("收藏", int(getattr(detail, "collected_count", 0) or 0)),
            ("评论", comment_count),
        )
        if count > 0
    }
    return CardPage(
        platform="xhs",
        source_url=url,
        answer_id=answer_id,
        page_title=title,
        question_title=title,
        author_name=author,
        author_nickname=author,
        avatar_url=getattr(detail, "avatar", "") or "",
        avatar_referer=referer,
        image_referer=referer,
        created_time=getattr(detail, "push_time", "") or "",
        items=items,
        stats=stats,
        comment_total=comment_count or None,
    )


_V2EX_ALERT_RE = re.compile(r"^\[!(WARNING|IMPORTANT|NOTE|TIP|CAUTION)\]\s*", re.I)
_V2EX_TOPIC_RE = re.compile(r"/t/(\d+)")
_V2EX_BLOCK_TAGS = {
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "pre",
    "blockquote",
    "ul",
    "ol",
    "hr",
    "div",
}


def parse_v2ex_topic_id(url: str) -> str:
    path = (urlparse(url).path or "").rstrip("/")
    m = _V2EX_TOPIC_RE.search(path)
    if not m:
        raise ValueError("URL里没有找到 V2EX topic id")
    return m.group(1)


def _v2ex_abs(src: str) -> str:
    if not src:
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return "https://www.v2ex.com" + src
    return src


def _v2ex_avatar(member: dict) -> str:
    for key in ("avatar_xxlarge", "avatar_xlarge", "avatar_large", "avatar_normal"):
        url = _v2ex_abs((member.get(key) or "").strip())
        if url:
            if "gravatar" in url:
                url = re.sub(r"([?&]s=)\d+", r"\g<1>240", url)
            return url
    return ""


def parse_v2ex_content(html: str) -> list[dict]:
    soup = BeautifulSoup(html or "", "html.parser")
    container = soup.find("div", class_="markdown_body") or soup.body or soup
    items: list[dict] = []

    def add_text(text: str) -> None:
        txt = _ld_norm(text)
        if txt:
            items.append({"type": "text", "text": txt})

    def handle_block(node: Tag) -> None:
        name = node.name
        if name == "hr":
            items.append({"type": "divider"})
            return
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            txt = _ld_norm(node.get_text(" ", strip=True))
            if txt:
                items.append({"type": "heading", "text": txt})
            return
        if name == "pre":
            code = node.get_text("\n", strip=False).strip("\n")
            if code.strip():
                items.append({"type": "code", "text": code})
            return
        if name == "blockquote":
            txt = _ld_norm(node.get_text("\n", strip=True))
            txt = _V2EX_ALERT_RE.sub("", txt)
            if txt:
                items.append({"type": "quote", "author": "", "text": txt})
            return
        if name in ("ul", "ol"):
            lines = []
            for li in node.find_all("li", recursive=False):
                txt = _ld_norm(li.get_text(" ", strip=True))
                if txt:
                    lines.append("• " + txt)
            if lines:
                items.append({"type": "text", "text": "\n".join(lines)})
            return
        buf: list[str] = []

        def flush() -> None:
            add_text("".join(buf))
            buf.clear()

        def walk(n) -> None:
            if isinstance(n, NavigableString):
                buf.append(str(n))
                return
            if not isinstance(n, Tag):
                return
            if n.name == "br":
                buf.append("\n")
                return
            if n.name == "img":
                flush()
                src = _v2ex_abs(n.get("src") or n.get("data-src") or "")
                if src:
                    items.append({"type": "image", "src": src, "alt": n.get("alt") or ""})
                return
            if n.name in ("pre", "blockquote", "ul", "ol", "hr"):
                flush()
                handle_block(n)
                return
            for child in n.children:
                walk(child)

        walk(node)
        flush()

    children = list(container.children)
    has_block = any(isinstance(c, Tag) and c.name in _V2EX_BLOCK_TAGS for c in children)
    if not has_block:
        handle_block(container)
    else:
        for child in children:
            if isinstance(child, NavigableString):
                add_text(str(child))
            elif isinstance(child, Tag):
                handle_block(child)

    clean: list[dict] = []
    for it in items:
        if it.get("type") == "text" and not (it.get("text") or "").strip():
            continue
        if clean and it == clean[-1]:
            continue
        clean.append(it)
    return clean


def parse_v2ex_topic(url: str, payload: dict) -> CardPage:
    topic_id = str(payload.get("id") or parse_v2ex_topic_id(url))
    member = payload.get("member") or {}
    node = payload.get("node") or {}
    title = (payload.get("title") or "").strip()
    node_title = (node.get("title") or node.get("name") or "").strip()
    username = (member.get("username") or "").strip()
    html = payload.get("content_rendered") or ""
    if not html and payload.get("content"):
        html = htmlmod.escape(str(payload.get("content"))).replace("\n", "<br />")
    replies = int(payload.get("replies") or 0)
    stats = {"回复": replies} if replies > 0 else {}
    return CardPage(
        platform="v2ex",
        source_url=payload.get("url") or url,
        answer_id=topic_id,
        page_title=title,
        question_title=title,
        question_description=node_title,
        author_name=username,
        author_nickname=username,
        avatar_url=_v2ex_avatar(member),
        avatar_referer="https://www.v2ex.com/",
        created_time=format_created_time(str(payload.get("created") or "")),
        badge=f"V2EX · {node_title}" if node_title else "V2EX · 主帖",
        items=parse_v2ex_content(html),
        stats=stats,
        comment_total=replies or None,
    )


def parse_v2ex_html(url: str, body: str) -> CardPage:
    soup = BeautifulSoup(body, "html.parser")
    header = soup.select_one(".header") or soup
    title = _ns_norm(header.select_one("h1") or soup.select_one("h1"))
    author_name = ""
    for a in header.select('a[href^="/member/"]'):
        txt = _ns_norm(a)
        if txt:
            author_name = txt
            break
    avatar_url = ""
    img = header.select_one("img.avatar")
    if img and img.get("src"):
        avatar_url = _v2ex_abs(img.get("src"))
        if "gravatar" in avatar_url:
            avatar_url = re.sub(r"([?&]s=)\d+", r"\g<1>240", avatar_url)
    node_title = ""
    for a in header.select('a[href^="/go/"]'):
        txt = _ns_norm(a)
        if txt:
            node_title = txt
            break
    created_time = ""
    time_el = header.select_one("span[title]")
    if time_el:
        created_time = (time_el.get("title") or "").strip()
    content = soup.select_one(".topic_content")
    html = str(content) if content else ""
    topic_id = parse_v2ex_topic_id(url)
    return CardPage(
        platform="v2ex",
        source_url=url,
        answer_id=topic_id,
        page_title=title,
        question_title=title,
        question_description=node_title,
        author_name=author_name,
        author_nickname=author_name,
        avatar_url=avatar_url,
        avatar_referer="https://www.v2ex.com/",
        created_time=created_time,
        badge=f"V2EX · {node_title}" if node_title else "V2EX · 主帖",
        items=parse_v2ex_content(html),
    )


async def render_v2ex_image(data: CardPage) -> bytes:
    return await render_linuxdo_image(data)


async def _attach_comments(page: CardPage, loader) -> None:
    """复用正文响应或异步获取评论；评论失败不影响正文图片。"""
    try:
        comments = loader()
        if inspect.isawaitable(comments):
            comments = await comments
        page.comments = comments[:10]
        page.comment_status = "" if page.comments else "暂无评论"
    except Exception as error:
        logger.warning(f"{page.platform} comments failed: {error}")
        page.comments = []
        page.comment_status = f"评论暂时无法加载：{error}"


async def render_nodeseek(url: str) -> bytes:
    data, _ = await fetch_bytes(url, referer="https://www.nodeseek.com/")
    body = data.decode("utf-8", "ignore")
    page = parse_nodeseek_html(url, body)
    await _attach_comments(page, lambda: parse_nodeseek_comments(body))
    return await render_nodeseek_image(page)


async def render_linuxdo(url: str) -> bytes:
    topic_id = parse_linuxdo_topic_id(url)
    raw, _ = await fetch_bytes(
        f"https://linux.do/t/topic/{topic_id}.json", referer="https://linux.do/"
    )
    payload = json.loads(raw.decode("utf-8", "ignore"))
    page = parse_linuxdo_post(url, payload)
    await _attach_comments(page, lambda: parse_linuxdo_comments(payload, limit=10))
    return await render_linuxdo_image(page)


async def render_v2ex(url: str) -> bytes:
    topic_id = parse_v2ex_topic_id(url)
    try:
        raw, _ = await fetch_bytes(
            f"https://www.v2ex.com/api/topics/show.json?id={topic_id}",
            referer="https://www.v2ex.com/",
        )
        payload = json.loads(raw.decode("utf-8", "ignore"))
        if isinstance(payload, list):
            if not payload:
                raise ValueError("V2EX 帖子不存在")
            payload = payload[0]
        if not isinstance(payload, dict) or not payload.get("id"):
            raise ValueError("V2EX API 返回异常")
        page = parse_v2ex_topic(url, payload)
    except Exception as e:
        logger.warning(f"v2ex api failed, fallback html: {e}")
        raw, _ = await fetch_bytes(
            f"https://www.v2ex.com/t/{topic_id}", referer="https://www.v2ex.com/"
        )
        page = parse_v2ex_html(url, raw.decode("utf-8", "ignore"))
    await _attach_comments(page, lambda: fetch_v2ex_comments(url, limit=10))
    return await render_v2ex_image(page)


async def render_xhs(url: str, detail=None) -> bytes:
    from .xhs import XhsService

    if detail is None:
        detail = await XhsService.detail(url)
    page = card_from_xhs(url, detail)
    await _attach_comments(page, lambda: XhsService.comments(url, detail, limit=10))
    return await render_xhs_image(page)


def card_from_x(url: str, detail) -> CardPage:
    items: list[dict] = []
    if getattr(detail, "text", ""):
        items.append({"type": "text", "text": strip_unsupported(detail.text, load_font(32))})
    for src in getattr(detail, "images", None) or []:
        if src:
            items.append({"type": "image", "src": str(src)})
    author = getattr(detail, "author", "") or ""
    screen = getattr(detail, "screen_name", "") or ""
    created = getattr(detail, "created_time", "") or ""
    counts = (
        ("赞", getattr(detail, "favorite_count", 0)),
        ("转发", getattr(detail, "retweet_count", 0)),
        ("评论", getattr(detail, "reply_count", 0)),
        ("引用", getattr(detail, "quote_count", 0)),
    )
    stats = {label: count for label, count in counts if count}
    return CardPage(
        platform="x",
        source_url=url,
        answer_id=str(getattr(detail, "id", "") or ""),
        author_name=author,
        author_nickname=screen,
        avatar_url=getattr(detail, "avatar", "") or "",
        avatar_referer="https://x.com/",
        created_time=created,
        badge="X",
        items=items,
        stats=stats,
        comment_total=getattr(detail, "reply_count", None),
    )


async def render_x(url: str, detail=None) -> bytes:
    from .x import XService

    if detail is None:
        detail = await XService.detail(url)
    page = card_from_x(url, detail)
    await _attach_comments(page, lambda: XService.comments(url, detail, limit=10))
    return await render_linuxdo_image(page)


def card_from_heybox(url: str, detail) -> CardPage:
    items: list[dict] = []
    if getattr(detail, "description", ""):
        items.append({"type": "text", "text": detail.description})
    if getattr(detail, "tags", ""):
        items.append({"type": "text", "label": "标签", "text": str(detail.tags)})
    for src in getattr(detail, "images", None) or []:
        if src:
            items.append({"type": "image", "src": str(src)})
    topic = getattr(detail, "topic", "") or ""
    author = getattr(detail, "username", "") or ""
    title = getattr(detail, "title", "") or ""
    created = getattr(detail, "push_time", "") or ""
    ip_location = getattr(detail, "ip_location", "") or ""
    if ip_location:
        created = f"{created} · {ip_location}".strip(" ·")
    comment_count = int(getattr(detail, "comment_count", 0) or 0)
    stats = {
        label: count
        for label, count in (
            ("点赞", int(getattr(detail, "like_count", 0) or 0)),
            ("评论", comment_count),
            ("浏览", int(getattr(detail, "view_count", 0) or 0)),
        )
        if count > 0
    }
    return CardPage(
        platform="heybox",
        source_url=url,
        answer_id=str(getattr(detail, "id", "") or int(datetime.now().timestamp())),
        page_title=title,
        question_title=title,
        author_name=author,
        author_nickname=author,
        avatar_url=getattr(detail, "avatar", "") or "",
        avatar_referer="https://www.xiaoheihe.cn/",
        created_time=created,
        badge=f"小黑盒 · {topic}" if topic else "小黑盒",
        items=items,
        stats=stats,
        comment_total=comment_count or None,
    )


async def render_heybox(
    url: str,
    detail=None,
    *,
    prefetched_images: dict[str, bytes] | None = None,
) -> bytes:
    from .heybox import HeyboxService

    if detail is None:
        detail = await HeyboxService.detail(url)
    page = card_from_heybox(url, detail)
    await _attach_comments(page, lambda: HeyboxService.comments(url, limit=10))
    if prefetched_images:
        return await _render_page(page, prefetched_images=prefetched_images)
    return await render_linuxdo_image(page)


_NS_COMMENT_ITEMS = 20


def parse_nodeseek_comments(body: str) -> list[Comment]:
    """首页自带前 20 条评论，其余需要登录后才能翻页。"""
    soup = BeautifulSoup(body, "html.parser")
    container = soup.select_one(".comment-container")
    if not container:
        return []
    comments: list[Comment] = []
    for li in container.select("li.content-item"):
        author_el = li.select_one(".author-name")
        time_el = li.select_one("time")
        floor_el = li.select_one(".floor-link")
        avatar_el = li.select_one(".avatar-wrapper img") or li.select_one("img.avatar")
        content = li.select_one("article.post-content") or li
        text = _ns_norm(content)
        if not text:
            continue
        created = (time_el.get("title") or _ns_norm(time_el)).strip() if time_el else ""
        comments.append(
            Comment(
                author=_ns_norm(author_el),
                text=text,
                created_time=created,
                is_author=li.select_one(".is-poster") is not None,
                floor=_ns_norm(floor_el).lstrip("#"),
                avatar_url=_ns_abs("https://www.nodeseek.com", avatar_el.get("src") or "")
                if avatar_el
                else "",
            )
        )
    return comments


async def fetch_nodeseek_comments(url: str, limit: int = _NS_COMMENT_ITEMS) -> list[Comment]:
    data, _ = await fetch_bytes(url, referer="https://www.nodeseek.com/")
    return parse_nodeseek_comments(data.decode("utf-8", "ignore"))[:limit]


def parse_linuxdo_comments(payload: dict, limit: int = 20) -> list[Comment]:
    """topic.json 的 post_stream 里除首楼外都是回复。"""
    posts = (payload.get("post_stream") or {}).get("posts") or []
    topic_owner = ((payload.get("details") or {}).get("created_by") or {}).get("username") or ""
    comments: list[Comment] = []
    for post in posts:
        if int(post.get("post_number") or 0) <= 1:
            continue
        soup = BeautifulSoup(post.get("cooked") or "", "html.parser")
        text = _ld_norm(soup.get_text("\n", strip=True))
        if not text:
            continue
        username = post.get("username") or ""
        reply_to = ""
        if post.get("reply_to_post_number"):
            reply_to = str(post.get("reply_to_post_number"))
        comments.append(
            Comment(
                author=_ld_display_name(post.get("name"), username),
                text=text,
                created_time=format_created_time(post.get("created_at") or ""),
                is_author=bool(topic_owner) and username == topic_owner,
                reply_to=reply_to,
                floor=str(post.get("post_number") or ""),
                avatar_url=_ld_avatar(post.get("avatar_template") or ""),
            )
        )
        if len(comments) >= limit:
            break
    return comments


async def fetch_linuxdo_comments(url: str, limit: int = 20) -> list[Comment]:
    topic_id = parse_linuxdo_topic_id(url)
    raw, _ = await fetch_bytes(
        f"https://linux.do/t/topic/{topic_id}.json", referer="https://linux.do/"
    )
    payload = json.loads(raw.decode("utf-8", "ignore"))
    return parse_linuxdo_comments(payload, limit=limit)


def parse_v2ex_comments(payload: list, limit: int = 20) -> list[Comment]:
    comments: list[Comment] = []
    for reply in payload or []:
        if not isinstance(reply, dict):
            continue
        member = reply.get("member") or {}
        html = reply.get("content_rendered") or ""
        text = _ld_norm(BeautifulSoup(html, "html.parser").get_text("\n", strip=True))
        if not text:
            continue
        comments.append(
            Comment(
                author=member.get("username") or "",
                text=text,
                created_time=format_created_time(str(reply.get("created") or "")),
                avatar_url=_v2ex_avatar(member),
            )
        )
        if len(comments) >= limit:
            break
    return comments


async def fetch_v2ex_comments(url: str, limit: int = 20) -> list[Comment]:
    topic_id = parse_v2ex_topic_id(url)
    raw, _ = await fetch_bytes(
        f"https://www.v2ex.com/api/replies/show.json?topic_id={topic_id}",
        referer="https://www.v2ex.com/",
    )
    payload = json.loads(raw.decode("utf-8", "ignore"))
    if not isinstance(payload, list):
        raise RuntimeError("V2EX 评论接口返回异常")
    return parse_v2ex_comments(payload, limit=limit)
