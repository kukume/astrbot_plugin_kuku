"""票根卡片渲染器：精修版暖纸/暗夜双主题，支持平台配色、中英混排等宽与楼中楼子卡片。"""

from __future__ import annotations

import colorsys
import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps


@dataclass
class Author:
    name: str
    handle: Optional[str] = None  # 不带 @
    avatar: Optional[Image.Image] = None  # 已加载好的头像（优先）
    verified: bool = False


@dataclass
class Comment:
    author: Author
    content: str
    created_at: datetime | None
    likes: int = 0
    reply_to: Optional[str] = None  # 回复给谁（handle 或昵称）
    replies: list["Comment"] = field(default_factory=list)
    date_label: str = ""
    note: str = ""
    is_author: bool = False


@dataclass
class ContentBlock:
    kind: str
    text: str = ""
    label: str = ""
    image: Image.Image | None = None


@dataclass
class Post:
    content: str
    author: Author
    created_at: datetime | None
    title: Optional[str] = None
    comments: list[Comment] = field(default_factory=list)
    source: str = "Forum"  # 平台名，显示在左上角
    platform: str = ""  # 平台标识，用于匹配专属点缀色
    post_id: Optional[str] = None
    url: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)  # {"喜欢": 1200, "转发": 34, ...}
    comment_total: int | None = None
    blocks: list[ContentBlock] = field(default_factory=list)
    category: str = ""
    date_label: str = ""
    comment_status: str = ""


# ════════════════════════════════════════════════════════════════════════
#  主题与平台点缀色
# ════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Theme:
    bg_top: str
    bg_bottom: str
    card: str
    card_border: str
    surface: str
    code_bg: str
    code_header: str
    code_ink: str
    code_muted: str
    ink: str
    ink_soft: str
    ink_faint: str
    footer_ink: str
    footer_muted: str
    accent: str
    rule: str
    shadow: tuple[int, int, int, int]
    grain: float = 0.03
    dark: bool = False


THEMES: dict[str, Theme] = {
    "paper": Theme(
        bg_top="#EAE2D5",
        bg_bottom="#DCD0BD",
        card="#FCF9F4",
        card_border="#E5DCCE",
        surface="#F4EFE6",
        code_bg="#1E242D",
        code_header="#272F3B",
        code_ink="#E6ECF4",
        code_muted="#8E9AAE",
        ink="#1F1B16",
        ink_soft="#5E574E",
        ink_faint="#8F8679",
        footer_ink="#4D4439",
        footer_muted="#6E6457",
        accent="#C84A2D",
        rule="#E6DDD0",
        shadow=(55, 38, 20, 58),
        grain=0.035,
        dark=False,
    ),
    "midnight": Theme(
        bg_top="#0B0F16",
        bg_bottom="#171F2E",
        card="#151B26",
        card_border="#242E40",
        surface="#1B2332",
        code_bg="#0D1118",
        code_header="#141B25",
        code_ink="#E2E8F0",
        code_muted="#7E8CA1",
        ink="#EEF2F7",
        ink_soft="#9EA9BA",
        ink_faint="#6E7A8E",
        footer_ink="#A8B3C5",
        footer_muted="#7C889C",
        accent="#F0B44C",
        rule="#242E3F",
        shadow=(0, 0, 0, 150),
        grain=0.028,
        dark=True,
    ),
}

PLATFORM_ACCENTS: dict[str, dict[str, str]] = {
    "paper": {
        "linuxdo": "#B86826",
        "nodeseek": "#25725A",
        "v2ex": "#3B5C78",
        "xhs": "#C93F59",
        "heybox": "#62519E",
        "x": "#242B35",
    },
    "midnight": {
        "linuxdo": "#F0B44C",
        "nodeseek": "#4DC49B",
        "v2ex": "#72A9DC",
        "xhs": "#F26B83",
        "heybox": "#A494EE",
        "x": "#D9E1EC",
    },
}


# ════════════════════════════════════════════════════════════════════════
#  字体与中英混排测量 / 绘制
# ════════════════════════════════════════════════════════════════════════


class Fonts:
    def __init__(self, scale, font_loader, mono_loader):
        self.scale = scale
        self.font_loader = font_loader
        self.mono_loader = mono_loader
        self._cache = {}

    def get(self, kind, size):
        key = (kind, size)
        if key not in self._cache:
            pixels = max(1, round(size * self.scale))
            if kind == "mono":
                font = self.mono_loader(pixels)
            else:
                font = self.font_loader(pixels, bold=kind in {"sans_bold", "serif_bold"})
            self._cache[key] = font
        return self._cache[key]


RICH_RE = re.compile(
    r"(https?://\S+"
    r"|[#＃][^\s#＃,，。.!！?？:：;；、()（）\[\]【】\"“”']+"
    r"|@[A-Za-z0-9_]+)"
)
UNIT_RE = re.compile(r"[A-Za-z0-9_\-./:%?=&+'’]+[ \t]*|[ \t]+|.", re.S)
NO_LINE_START = set("，。、；：！？）】」』》〉…,.;:!?)]}%’”")
EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\U00002700-\U000027bf\U0001f900-\U0001f9ff\ufe0f\u200d]"
)
_CODE_TOKENS = re.compile(r"[A-Za-z0-9_]+|[ \t]+|.")


def _is_mono_char(ch: str) -> bool:
    code = ord(ch)
    return 0x20 <= code <= 0x7E


def _split_mono_runs(text: str) -> list[tuple[str, bool]]:
    """把文本拆成 (片段, 是否可用纯 ASCII 等宽字体)，避免中文出现豆腐块。"""
    if not text:
        return []
    runs: list[tuple[str, bool]] = []
    cur = [text[0]]
    cur_mono = _is_mono_char(text[0])
    for ch in text[1:]:
        is_mono = _is_mono_char(ch)
        if is_mono == cur_mono:
            cur.append(ch)
        else:
            runs.append(("".join(cur), cur_mono))
            cur = [ch]
            cur_mono = is_mono
    runs.append(("".join(cur), cur_mono))
    return runs


def measure_mixed(text: str, mono_font, fallback_font) -> float:
    total = 0.0
    for seg, is_mono in _split_mono_runs(text):
        font = mono_font if is_mono else fallback_font
        total += font.getlength(seg)
    return total


def ellipsize_mixed(text: str, mono_font, fallback_font, max_w: float) -> str:
    text = " ".join(text.split())
    if max_w <= 0:
        return ""
    if measure_mixed(text, mono_font, fallback_font) <= max_w:
        return text
    ellipsis_w = fallback_font.getlength("…")
    while text and measure_mixed(text, mono_font, fallback_font) + ellipsis_w > max_w:
        text = text[:-1]
    return text + "…" if text else ""


def draw_mixed(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    mono_font,
    fallback_font,
    fill,
    anchor: str = "lm",
) -> float:
    if not text:
        return 0.0
    x, y = xy
    total_w = measure_mixed(text, mono_font, fallback_font)
    if anchor.startswith("r"):
        x -= total_w
    elif anchor.startswith("m"):
        x -= total_w / 2
    v_anchor = anchor[1] if len(anchor) > 1 else "m"
    seg_anchor = "l" + v_anchor
    cursor = x
    for seg, is_mono in _split_mono_runs(text):
        font = mono_font if is_mono else fallback_font
        draw.text((cursor, y), seg, font=font, fill=fill, anchor=seg_anchor)
        cursor += font.getlength(seg)
    return total_w


def wrap_code_mixed(text: str, mono_font, fallback_font, max_w: float) -> list[str]:
    """保留缩进并按中英混排真实宽度折行，确保不溢出且中文不乱码。"""
    if max_w <= 0:
        raise ValueError("文字区域宽度必须大于 0")
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4).split("\n"):
        current = ""
        for token in _CODE_TOKENS.findall(paragraph):
            if measure_mixed(current + token, mono_font, fallback_font) <= max_w:
                current += token
                continue
            if current:
                lines.append(current)
                current = ""
            for ch in token:
                if current and measure_mixed(current + ch, mono_font, fallback_font) > max_w:
                    lines.append(current)
                    current = ""
                current += ch
        lines.append(current)
    return lines


def _shorten_url(u: str) -> str:
    s = re.sub(r"^https?://(www\.)?", "", u)
    return s if len(s) <= 32 else s[:31] + "…"


def tokenize(text: str) -> list[tuple[str, str]]:
    """返回 [(片段, 类型)]，类型 ∈ text / tag / mention / url"""
    out = []
    for i, part in enumerate(RICH_RE.split(text)):
        if not part:
            continue
        if i % 2 == 0:
            out.append((part, "text"))
        elif part.startswith("http"):
            out.append((_shorten_url(part), "url"))
        elif part[0] in "#＃":
            out.append((part, "tag"))
        else:
            out.append((part, "mention"))
    return out


def wrap_rich(
    text: str, font: ImageFont.FreeTypeFont, max_w: float, strip_emoji: bool = True
) -> list[list[tuple[str, str]]]:
    """把文本切成多行，每行是 [(run, kind)]；空列表代表空行。"""
    if strip_emoji:
        text = EMOJI_RE.sub("", text)
    lines: list[list[tuple[str, str]]] = []
    for para in text.replace("\r\n", "\n").split("\n"):
        if not para.strip():
            lines.append([])
            continue
        units = []
        for seg, kind in tokenize(para):
            for m in UNIT_RE.finditer(seg):
                units.append((m.group(0), kind))
        cur, cur_w = [], 0.0
        for u, kind in units:
            w = font.getlength(u)
            if cur and cur_w + w > max_w:
                if u.isspace():
                    continue
                if u[0] in NO_LINE_START:  # 标点悬挂，不放到行首
                    cur.append((u, kind))
                    cur_w += w
                    continue
                lines.append(cur)
                cur, cur_w = [], 0.0
            if w > max_w:  # 超长单词：逐字拆
                for ch in u:
                    cw = font.getlength(ch)
                    if cur and cur_w + cw > max_w:
                        lines.append(cur)
                        cur, cur_w = [], 0.0
                    cur.append((ch, kind))
                    cur_w += cw
                continue
            if not cur and u.isspace():
                continue
            cur.append((u, kind))
            cur_w += w
        if cur:
            lines.append(cur)
    # 去掉首尾空行，合并同类型片段
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    merged = []
    for line in lines:
        runs: list[tuple[str, str]] = []
        for t, k in line:
            if runs and runs[-1][1] == k:
                runs[-1] = (runs[-1][0] + t, k)
            else:
                runs.append((t, k))
        if runs:
            runs[-1] = (runs[-1][0].rstrip(), runs[-1][1])
        merged.append(runs)
    return merged


def ellipsize(text: str, font, max_w: float) -> str:
    text = " ".join(text.split())
    if max_w <= 0:
        return ""
    if font.getlength(text) <= max_w:
        return text
    while text and font.getlength(text + "…") > max_w:
        text = text[:-1]
    return text + "…" if text else ""


# ════════════════════════════════════════════════════════════════════════
#  小工具：时间、数字、颜色、圆角蒙版与头像
# ════════════════════════════════════════════════════════════════════════


def rel_time(t: datetime, now: datetime) -> str:
    sec = (now - t).total_seconds()
    if sec < 60:
        return "刚刚"
    if sec < 3600:
        return f"{int(sec // 60)} 分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)} 小时前"
    if sec < 86400 * 7:
        return f"{int(sec // 86400)} 天前"
    return t.strftime("%m月%d日")


def abs_time(t: datetime) -> str:
    return t.strftime("%Y.%m.%d %H:%M")


def fmt_num(n: int) -> str:
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}".rstrip("0").rstrip(".") + "亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f}".rstrip("0").rstrip(".") + "万"
    return f"{n:,}"


def hex_rgb(h: str, a: int = 255) -> tuple[int, int, int, int]:
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)


def mix_hex(base: str, tint: str, ratio: float) -> str:
    br, bg, bb, _ = hex_rgb(base)
    tr, tg, tb, _ = hex_rgb(tint)
    r = round(br + (tr - br) * ratio)
    g = round(bg + (tg - bg) * ratio)
    b = round(bb + (tb - bb) * ratio)
    return f"#{r:02X}{g:02X}{b:02X}"


def _seed(s: str) -> int:
    return int(hashlib.md5(s.encode("utf-8")).hexdigest(), 16)


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    """只对四个圆角做 4x 超采样，兼顾抗锯齿丝滑度与性能。"""
    w, h = size
    r = max(0, min(radius, w // 2, h // 2))
    mask = Image.new("L", (w, h), 255)
    if r == 0:
        return mask
    ss = 4
    circle = Image.new("L", (r * 2 * ss, r * 2 * ss), 0)
    ImageDraw.Draw(circle).ellipse((0, 0, r * 2 * ss - 1, r * 2 * ss - 1), fill=255)
    circle = circle.resize((r * 2, r * 2), Image.Resampling.LANCZOS)
    mask.paste(circle.crop((0, 0, r, r)), (0, 0))
    mask.paste(circle.crop((r, 0, r * 2, r)), (w - r, 0))
    mask.paste(circle.crop((0, r, r, r * 2)), (0, h - r))
    mask.paste(circle.crop((r, r, r * 2, r * 2)), (w - r, h - r))
    return mask


def make_avatar(author: Author, size: int, fonts: Fonts) -> Image.Image:
    """有图用图（圆形裁剪并处理透明底），没有就按名字哈希生成柔和渐变首字母头像。"""
    img = author.avatar
    if img is not None:
        raw = ImageOps.exif_transpose(img).convert("RGBA")
        side = min(raw.size)
        raw = raw.crop(
            (
                (raw.width - side) // 2,
                (raw.height - side) // 2,
                (raw.width + side) // 2,
                (raw.height + side) // 2,
            )
        )
        raw = raw.resize((size, size), Image.Resampling.LANCZOS)
        paper = Image.new("RGBA", (size, size), (255, 255, 255, 255))
        paper.alpha_composite(raw)
        img = paper
    else:
        h = (_seed(author.name) % 360) / 360
        c1 = tuple(int(v * 255) for v in colorsys.hls_to_rgb(h, 0.56, 0.52))
        c2 = tuple(int(v * 255) for v in colorsys.hls_to_rgb((h + 0.08) % 1, 0.42, 0.58))
        grad = Image.linear_gradient("L").rotate(45, expand=True).resize((size, size))
        img = Image.composite(
            Image.new("RGBA", (size, size), c2 + (255,)),
            Image.new("RGBA", (size, size), c1 + (255,)),
            grad,
        )
        initial = (author.name.strip() or "?")[0].upper()
        f = fonts.get("sans_bold", size * 0.44 / fonts.scale)
        ImageDraw.Draw(img).text(
            (size / 2, size / 2), initial, font=f, fill=(255, 255, 255, 244), anchor="mm"
        )
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    img.putalpha(mask.resize((size, size), Image.Resampling.LANCZOS))
    return img


class PostCardRenderer:
    """
    两遍渲染：第一遍 dry-run 只计算高度和打孔分割线位置；第二遍真正绘制。
    所有布局常量都是「逻辑像素」，最终乘以 scale 输出。
    """

    def __init__(
        self,
        theme: str | Theme = "paper",
        width: int = 860,
        scale: int = 2,
        max_comments: int = 6,
        tz: timezone = timezone(timedelta(hours=8)),
        now: Optional[datetime] = None,
        *,
        font_loader,
        mono_loader,
    ):
        self._theme_name = (
            theme if isinstance(theme, str) else ("midnight" if theme.dark else "paper")
        )
        self._base_theme = THEMES[theme] if isinstance(theme, str) else theme
        self.t = self._base_theme
        self.W = width
        self.S = scale
        self.max_comments = max_comments
        self.tz = tz
        self.now = now
        self.fonts = Fonts(scale, font_loader, mono_loader)

        # 版式常量（逻辑 px）
        self.M = 40  # 画布外边距
        self.P = 50  # 卡片内边距
        self.NOTCH = 15  # 票根打孔半径

    def _resolve_theme(self, post: Post) -> Theme:
        platform_key = (post.platform or "").strip().lower()
        palette = PLATFORM_ACCENTS.get(self._theme_name, {})
        accent = palette.get(platform_key)
        if accent:
            return replace(self._base_theme, accent=accent)
        return self._base_theme

    # ───────────────────────── public ─────────────────────────
    def render(self, post: Post) -> Image.Image:
        self.t = self._resolve_theme(post)
        now = (self.now or datetime.now(self.tz)).astimezone(self.tz)
        geom = self._compose(post, now, None)  # pass 1: 量尺寸
        S = self.S
        W, H = self.W * S, int(round(geom["height"] * S))

        img = self._background(W, H)
        self._card(img, geom)
        self._compose(post, now, img)  # pass 2: 绘制内容（保持文字锐利无噪点污染）
        return img.convert("RGB")

    # ───────────────────────── layers ─────────────────────────
    def _background(self, W: int, H: int) -> Image.Image:
        top, bot = hex_rgb(self.t.bg_top), hex_rgb(self.t.bg_bottom)
        grad = Image.linear_gradient("L").resize((W, H))
        bg = Image.composite(Image.new("RGBA", (W, H), bot), Image.new("RGBA", (W, H), top), grad)
        # 仅在卡片外背景叠加极轻柔的无缝平铺微纹理，兼顾纸感与小体积 PNG
        if self.t.grain > 0:
            tile_size = 96
            noise = Image.effect_noise((tile_size, tile_size), 28).convert("L")
            noise = noise.filter(ImageFilter.GaussianBlur(0.6))
            alpha_val = max(1, int(255 * self.t.grain))
            tile = Image.merge(
                "RGBA", (noise, noise, noise, Image.new("L", (tile_size, tile_size), alpha_val))
            )
            layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            for ty in range(0, H, tile_size):
                for tx in range(0, W, tile_size):
                    layer.paste(tile, (tx, ty))
            bg.alpha_composite(layer)
        return bg

    def _card_mask(self, size: tuple[int, int], geom: dict) -> Image.Image:
        """2x 超采样票根轮廓与打孔蒙版，让圆角与半圆缺口边缘丝滑抗锯齿。"""
        S = self.S
        ss = 2
        w, h = size
        x0, y0 = round(self.M * S * ss), round(geom["card_top"] * S * ss)
        x1, y1 = round((self.W - self.M) * S * ss), round(geom["card_bottom"] * S * ss)
        mask = Image.new("L", (w * ss, h * ss), 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle((x0, y0, x1, y1), radius=24 * S * ss, fill=255)
        if geom.get("notch_y"):
            r = round(self.NOTCH * S * ss)
            ny = round(geom["notch_y"] * S * ss)
            md.ellipse((x0 - r, ny - r, x0 + r, ny + r), fill=0)
            md.ellipse((x1 - r, ny - r, x1 + r, ny + r), fill=0)
        return mask.resize(size, Image.Resampling.LANCZOS)

    def _card(self, img: Image.Image, geom: dict) -> None:
        S = self.S
        mask = self._card_mask(img.size, geom)
        # 柔和双层投影：大范围环境影 + 贴边接触影，卡片更有立体厚卡纸感
        ambient = mask.filter(ImageFilter.GaussianBlur(20 * S))
        ambient = Image.eval(ambient, lambda v: int(v * self.t.shadow[3] / 255))
        shadow_layer = Image.new("RGBA", img.size, self.t.shadow[:3] + (0,))
        shadow_layer.putalpha(ambient)
        img.alpha_composite(shadow_layer, (0, 9 * S))

        contact = mask.filter(ImageFilter.GaussianBlur(4 * S))
        contact_alpha = min(255, int(self.t.shadow[3] * 0.45))
        contact = Image.eval(contact, lambda v: int(v * contact_alpha / 255))
        contact_layer = Image.new("RGBA", img.size, self.t.shadow[:3] + (0,))
        contact_layer.putalpha(contact)
        img.alpha_composite(contact_layer, (0, 2 * S))

        # 卡片本体 + 顶部 4px 平台色细色带（裁在卡片圆角内）+ 极细外轮廓描边
        card = Image.new("RGBA", img.size, hex_rgb(self.t.card))
        cd = ImageDraw.Draw(card)
        x0, y0 = round(self.M * S), round(geom["card_top"] * S)
        x1, y1 = round((self.W - self.M) * S), round(geom["card_bottom"] * S)
        # 1px 卡纸外沿描边
        cd.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=24 * S,
            outline=hex_rgb(self.t.card_border),
            width=max(1, S),
        )
        # 顶部细色带：直接强化平台视觉归属
        cd.rectangle((x0, y0, x1, y0 + round(3.5 * S)), fill=hex_rgb(self.t.accent))
        card.putalpha(mask)
        img.alpha_composite(card)

    # ───────────────────────── compose ─────────────────────────
    def _compose(self, post: Post, now: datetime, img: Optional[Image.Image]) -> dict:
        S, t, F = self.S, self.t, self.fonts
        d = ImageDraw.Draw(img) if img is not None else None
        X0 = self.M + self.P
        X1 = self.W - self.M - self.P
        CW = X1 - X0
        geom: dict = {}

        def P(v: float) -> float:
            return v * S

        def PI(v: float) -> int:
            return max(1, round(v * S))

        y: float = self.M
        geom["card_top"] = y
        y += self.P - 4

        # ── 顶栏：左侧平台胶囊 + 分区，右侧票号（彻底解决中文等宽方框）
        pill_font = F.get("sans_bold", 12.5)
        cat_font = F.get("sans", 13)
        mono_top = F.get("mono", 12)
        label = ellipsize(post.source.upper(), pill_font, P(CW * 0.45))
        pw = pill_font.getlength(label) / S + 22
        serial = f"#{post.post_id[-10:]}" if post.post_id else "POST"
        serial_w = mono_top.getlength(serial) / S if serial else 0.0
        if d:
            d.rounded_rectangle(
                (P(X0), P(y), P(X0 + pw), P(y + 26)),
                radius=P(13),
                fill=hex_rgb(t.accent),
            )
            d.text(
                (P(X0 + pw / 2), P(y + 13)),
                label,
                font=pill_font,
                fill=hex_rgb(t.card),
                anchor="mm",
            )
            category = (post.category or "").strip()
            for prefix in (
                post.source,
                "linux.do",
                "LINUX DO",
                "小黑盒",
                "V2EX",
                "NodeSeek",
                "小红书",
            ):
                if prefix and category.lower().startswith(prefix.lower()):
                    category = category[len(prefix) :].strip(" ·/—-")
                    break
            if category:
                cat_max = max(0.0, CW - pw - serial_w - 36)
                cat_text = ellipsize(category, cat_font, P(cat_max))
                if cat_text:
                    d.text(
                        (P(X0 + pw + 12), P(y + 13)),
                        "·  " + cat_text,
                        font=cat_font,
                        fill=hex_rgb(t.ink_soft),
                        anchor="lm",
                    )
            if serial:
                d.text(
                    (P(X1), P(y + 13)),
                    serial,
                    font=mono_top,
                    fill=hex_rgb(t.ink_faint),
                    anchor="rm",
                )
        y += 26 + 26

        # ── 标题（支持孤字均衡折行）
        if post.title:
            tf = F.get("serif_bold", 31)
            lh = 31 * 1.42
            tlines = wrap_rich(post.title, tf, P(CW - 6))
            shrink = 0.94
            while len(tlines) > 1 and sum(len(r[0]) for r in tlines[-1]) <= 3 and shrink > 0.62:
                tlines = wrap_rich(post.title, tf, P(CW - 6) * shrink)
                shrink -= 0.06
            for line in tlines:
                if d:
                    self._draw_runs(d, line, P(X0), P(y + lh / 2), tf, t.ink, t.ink)
                y += lh
            y += 20

        # ── 作者行（带精致双环头像与清晰右侧日期）
        av = 50
        if img is not None:
            avatar_img = make_avatar(post.author, PI(av), F)
            rd = ImageDraw.Draw(img)
            # 外圈柔和点缀环，与头像之间留出 2.5px 卡片色呼吸环
            gap = 3.0
            rd.ellipse(
                (P(X0 - gap), P(y - gap), P(X0 + av + gap), P(y + av + gap)),
                outline=hex_rgb(mix_hex(t.card, t.accent, 0.55)),
                width=PI(1.6),
            )
            img.alpha_composite(avatar_img, (PI(X0), PI(y)))
        nx = X0 + av + 16
        name_font = F.get("sans_bold", 18)
        sub_font = F.get("sans", 13.5)
        date_mono = F.get("mono", 13.5)
        time_mono = F.get("mono", 11.5)
        if d:
            date = post.created_at.astimezone(self.tz) if post.created_at else None
            right_reserve = 128 if date else 0
            name = ellipsize(post.author.name, name_font, P(CW - av - 36 - right_reserve))
            d.text((P(nx), P(y + 15)), name, font=name_font, fill=hex_rgb(t.ink), anchor="lm")
            if post.author.verified:
                self._badge(d, nx + name_font.getlength(name) / S + 13, y + 15, r=8)
            handle = f"@{post.author.handle.lstrip('@')}" if post.author.handle else ""
            when = rel_time(date, now) if date else post.date_label
            sub = " · ".join(filter(None, (handle, when)))
            if sub:
                d.text(
                    (P(nx), P(y + 37)),
                    ellipsize(sub, sub_font, P(CW - av - 36 - right_reserve)),
                    font=sub_font,
                    fill=hex_rgb(t.ink_soft),
                    anchor="lm",
                )
            if date:
                d.text(
                    (P(X1), P(y + 15)),
                    date.strftime("%Y.%m.%d"),
                    font=date_mono,
                    fill=hex_rgb(t.ink_soft),
                    anchor="rm",
                )
                d.text(
                    (P(X1), P(y + 37)),
                    date.strftime("%H:%M ") + _tz_label(date),
                    font=time_mono,
                    fill=hex_rgb(t.ink_faint),
                    anchor="rm",
                )
        y += av + 22

        # ── 头部与正文分割线
        if d:
            d.line((P(X0), P(y), P(X1), P(y)), fill=hex_rgb(t.rule), width=PI(1.2))
        y += 26

        # ── 正文块
        y = self._body(img, d, post, X0, X1, y)

        # ── 话题标签胶囊
        if post.tags:
            tg = F.get("sans", 13.5)
            tx = X0
            row_h = 30
            y += 8
            for raw_tag in post.tags:
                tag_word = raw_tag.lstrip("#＃").strip()
                if not tag_word:
                    continue
                hash_w = tg.getlength("#") / S
                word_w = tg.getlength(tag_word) / S
                w = hash_w + word_w + 24
                if tx > X0 and tx + w > X1:
                    tx = X0
                    y += row_h + 9
                if d:
                    d.rounded_rectangle(
                        (P(tx), P(y), P(tx + w), P(y + row_h)),
                        radius=P(15),
                        fill=hex_rgb(t.surface),
                        outline=hex_rgb(t.rule),
                        width=PI(1),
                    )
                    start_x = tx + 11.5
                    d.text(
                        (P(start_x), P(y + row_h / 2)),
                        "#",
                        font=tg,
                        fill=hex_rgb(t.accent),
                        anchor="lm",
                    )
                    d.text(
                        (P(start_x + hash_w + 1), P(y + row_h / 2)),
                        tag_word,
                        font=tg,
                        fill=hex_rgb(t.ink_soft),
                        anchor="lm",
                    )
                tx += w + 8
            y += row_h + 12

        # ── 数据条（票根风格指标栏）
        if post.stats:
            y += 14
            items = list(post.stats.items())[:4]
            cell = CW / len(items)
            nf, lf = F.get("serif_bold", 25), F.get("sans", 12)
            if d:
                d.line((P(X0), P(y), P(X1), P(y)), fill=hex_rgb(t.rule), width=PI(1.2))
            for i, (k, v) in enumerate(items):
                cx = X0 + cell * i
                if d:
                    if i:
                        d.line(
                            (P(cx), P(y + 18), P(cx), P(y + 66)),
                            fill=hex_rgb(t.rule),
                            width=PI(1.2),
                        )
                    pad = 2 if i == 0 else 20
                    d.text(
                        (P(cx + pad), P(y + 34)),
                        fmt_num(int(v)),
                        font=nf,
                        fill=hex_rgb(t.ink),
                        anchor="lm",
                    )
                    d.text(
                        (P(cx + pad), P(y + 60)),
                        k,
                        font=lf,
                        fill=hex_rgb(t.ink_faint),
                        anchor="lm",
                    )
            y += 78

        y += self.P - 14

        # ── 评论区（票根打孔虚线 + 精致子卡片楼中楼）
        comments = post.comments[: self.max_comments]
        if comments or post.comment_status:
            geom["notch_y"] = y
            if d:
                x_dash = self.M + self.NOTCH + 14
                x_end = self.W - self.M - self.NOTCH - 14
                dash_color = hex_rgb(mix_hex(t.card, t.ink_faint, 0.55))
                while x_dash < x_end:
                    d.line(
                        (P(x_dash), P(y), P(min(x_dash + 6.5, x_end)), P(y)),
                        fill=dash_color,
                        width=PI(1.5),
                    )
                    x_dash += 13
            y += self.P - 12

            total = post.comment_total
            hf = F.get("sans_bold", 16)
            count_font = F.get("sans_bold", 12)
            count_label = fmt_num(total) if total is not None else f"{len(comments)}"
            accent_soft = mix_hex(t.card, t.accent, 0.14 if not t.dark else 0.22)
            if d:
                d.rounded_rectangle(
                    (P(X0), P(y + 3), P(X0 + 4), P(y + 21)),
                    radius=P(2),
                    fill=hex_rgb(t.accent),
                )
                d.text((P(X0 + 13), P(y + 12)), "评论", font=hf, fill=hex_rgb(t.ink), anchor="lm")
                badge_x = X0 + 13 + hf.getlength("评论") / S + 10
                badge_w = max(26.0, count_font.getlength(count_label) / S + 16)
                d.rounded_rectangle(
                    (P(badge_x), P(y + 1), P(badge_x + badge_w), P(y + 23)),
                    radius=P(11),
                    fill=hex_rgb(accent_soft),
                )
                d.text(
                    (P(badge_x + badge_w / 2), P(y + 12)),
                    count_label,
                    font=count_font,
                    fill=hex_rgb(t.accent),
                    anchor="mm",
                )
            y += 24 + 26

            if not comments:
                message_font = F.get("sans", 15)
                for line in wrap_rich(post.comment_status, message_font, P(CW)):
                    if d:
                        self._draw_runs(
                            d, line, P(X0), P(y + 12), message_font, t.ink_soft, t.ink_soft
                        )
                    y += 25

            shown = 0
            for idx, c in enumerate(comments):
                replies = c.replies[:2]
                shown += 1 + len(replies)
                y = self._comment_thread(
                    img, d, c, replies, X0, X1, y, now, is_last=(idx == len(comments) - 1)
                )

            if total is not None and total > shown and comments:
                if d:
                    more_text = f"其余 {fmt_num(total - shown)} 条评论见原帖"
                    d.text(
                        (P(X0 + 50), P(y + 4)),
                        more_text,
                        font=F.get("sans", 13.5),
                        fill=hex_rgb(t.accent),
                        anchor="lm",
                    )
                y += 26
            y += self.P - 18

        geom["card_bottom"] = y

        # ── 卡片下方：条形码 + 高对比度元信息
        y += 24
        self._footer(d, post, y, now)
        y += 38 + self.M - 10
        geom["height"] = y
        return geom

    # ───────────────────────── comments ─────────────────────────
    def _draw_author_pill(self, d, x: float, cy: float) -> float:
        S, t, F = self.S, self.t, self.fonts
        pill_font = F.get("sans_bold", 11)
        label = "作者"
        pw = pill_font.getlength(label) / S + 12
        ph = 18
        bg = mix_hex(t.card, t.accent, 0.14 if not t.dark else 0.22)
        if d:
            d.rounded_rectangle(
                (x * S, (cy - ph / 2) * S, (x + pw) * S, (cy + ph / 2) * S),
                radius=9 * S,
                fill=hex_rgb(bg),
            )
            d.text(
                ((x + pw / 2) * S, cy * S),
                label,
                font=pill_font,
                fill=hex_rgb(t.accent),
                anchor="mm",
            )
        return pw

    def _draw_comment_meta(self, d, tx: float, y: float, max_x: float, c: Comment) -> float:
        """把楼层/地区与点赞合并为紧凑单行元数据栏。"""
        S, t, F = self.S, self.t, self.fonts
        meta_font = F.get("sans", 12)
        mono_font = F.get("mono", 11.5)
        has_note = bool(c.note)
        has_likes = bool(c.likes)
        if not has_note and not has_likes:
            return y
        cy = y + 9
        if d:
            cursor = tx
            if has_note:
                reserve = 70 if has_likes else 0
                note_text = ellipsize(c.note, meta_font, (max_x - tx - reserve) * S)
                d.text(
                    (cursor * S, cy * S),
                    note_text,
                    font=meta_font,
                    fill=hex_rgb(t.ink_faint),
                    anchor="lm",
                )
                cursor += meta_font.getlength(note_text) / S
            if has_likes:
                if has_note:
                    d.text(
                        ((cursor + 8) * S, cy * S),
                        "·",
                        font=meta_font,
                        fill=hex_rgb(t.ink_faint),
                        anchor="lm",
                    )
                    cursor += 20
                self._heart(d, cursor + 5.0, cy - 0.5, 4.8, t.ink_faint)
                d.text(
                    ((cursor + 15) * S, cy * S),
                    fmt_num(c.likes),
                    font=mono_font,
                    fill=hex_rgb(t.ink_faint),
                    anchor="lm",
                )
        return y + 22

    def _comment_thread(
        self,
        img: Optional[Image.Image],
        d: Optional[ImageDraw.ImageDraw],
        c: Comment,
        replies: list[Comment],
        X0: float,
        X1: float,
        y: float,
        now: datetime,
        *,
        is_last: bool,
    ) -> float:
        S, t, F = self.S, self.t, self.fonts

        def P(v: float) -> float:
            return v * S

        def PI(v: float) -> int:
            return max(1, round(v * S))

        # ── 主评论
        av = 36
        tx = X0 + av + 14
        cf = F.get("sans", 16.5)
        lh = 16.5 * 1.62
        content = c.content
        if c.reply_to:
            target = c.reply_to if c.reply_to.startswith("#") else f"@{c.reply_to.lstrip('@')}"
            content = f"回复 {target} · {content}"
        lines = wrap_rich(content, cf, P(X1 - tx))

        if img is not None:
            img.alpha_composite(make_avatar(c.author, PI(av), F), (PI(X0), PI(y)))
        if d:
            nf = F.get("sans_bold", 14.5)
            ct = c.created_at.astimezone(self.tz) if c.created_at else None
            stamp = f"{rel_time(ct, now)} · {ct:%m-%d %H:%M}" if ct else c.date_label
            mf = F.get("sans", 12)
            stamp_w = min(170.0, mf.getlength(stamp) / S) if stamp else 0.0
            author_pill_w = 42.0 if c.is_author else 0.0
            name_max = max(60.0, X1 - tx - stamp_w - author_pill_w - 22)
            name = ellipsize(c.author.name, nf, P(name_max))
            d.text((P(tx), P(y + 10)), name, font=nf, fill=hex_rgb(t.ink), anchor="lm")
            hx = tx + nf.getlength(name) / S + 8
            if c.author.verified:
                self._badge(d, hx + 6, y + 10, r=6.5)
                hx += 17
            if c.is_author:
                hx += self._draw_author_pill(d, hx, y + 10) + 8
            if c.author.handle:
                handle_max = X1 - hx - stamp_w - 14
                if handle_max > 36:
                    d.text(
                        (P(hx), P(y + 10)),
                        ellipsize("@" + c.author.handle, F.get("sans", 12.5), P(handle_max)),
                        font=F.get("sans", 12.5),
                        fill=hex_rgb(t.ink_faint),
                        anchor="lm",
                    )
            if stamp:
                d.text(
                    (P(X1), P(y + 10)),
                    ellipsize(stamp, mf, P(170)),
                    font=mf,
                    fill=hex_rgb(t.ink_faint),
                    anchor="rm",
                )
        y += 24
        for line in lines:
            if line and d:
                self._draw_runs(d, line, P(tx), P(y + lh / 2), cf, t.ink, t.accent)
            y += lh if line else lh * 0.5
        y += 3
        y = self._draw_comment_meta(d, tx, y, X1, c)

        # ── 楼中楼回复（收纳进柔和圆角子卡片，视觉层级清晰）
        if replies:
            y += 6
            box_x0 = tx
            box_x1 = X1
            pad_x = 16.0
            pad_y = 14.0
            sub_av = 26
            sub_cf = F.get("sans", 15)
            sub_lh = 15 * 1.6
            sub_tx = box_x0 + pad_x + sub_av + 11
            sub_max_x = box_x1 - pad_x

            # 先测量所有子回复高度，一次性画好柔和背景容器
            measured_replies: list[tuple[Comment, list[list[tuple[str, str]]], float]] = []
            box_inner_h = pad_y
            for r_idx, r in enumerate(replies):
                r_content = r.content
                if r.reply_to:
                    r_target = (
                        r.reply_to if r.reply_to.startswith("#") else f"@{r.reply_to.lstrip('@')}"
                    )
                    r_content = f"回复 {r_target} · {r_content}"
                r_lines = wrap_rich(r_content, sub_cf, P(sub_max_x - sub_tx))
                r_h = 22.0
                for line in r_lines:
                    r_h += sub_lh if line else sub_lh * 0.5
                if r.note or r.likes:
                    r_h += 24.0
                else:
                    r_h += 4.0
                measured_replies.append((r, r_lines, r_h))
                box_inner_h += r_h
                if r_idx + 1 < len(replies):
                    box_inner_h += 18.0
            box_inner_h += pad_y - 4.0

            if d:
                d.rounded_rectangle(
                    (P(box_x0), P(y), P(box_x1), P(y + box_inner_h)),
                    radius=P(10),
                    fill=hex_rgb(t.surface),
                    outline=hex_rgb(t.rule),
                    width=PI(1),
                )
                # 左侧极柔和的引导色条
                bar_color = mix_hex(t.surface, t.accent, 0.45)
                d.rounded_rectangle(
                    (P(box_x0 + 1), P(y + 12), P(box_x0 + 4), P(y + box_inner_h - 12)),
                    radius=P(1.5),
                    fill=hex_rgb(bar_color),
                )

            ry = y + pad_y
            for r_idx, (r, r_lines, _r_h) in enumerate(measured_replies):
                if img is not None:
                    img.alpha_composite(
                        make_avatar(r.author, PI(sub_av), F), (PI(box_x0 + pad_x), PI(ry))
                    )
                if d:
                    r_nf = F.get("sans_bold", 13.5)
                    r_ct = r.created_at.astimezone(self.tz) if r.created_at else None
                    r_stamp = (
                        f"{rel_time(r_ct, now)} · {r_ct:%m-%d %H:%M}" if r_ct else r.date_label
                    )
                    r_mf = F.get("sans", 11.5)
                    r_stamp_w = min(155.0, r_mf.getlength(r_stamp) / S) if r_stamp else 0.0
                    r_pill_w = 42.0 if r.is_author else 0.0
                    r_name_max = max(50.0, sub_max_x - sub_tx - r_stamp_w - r_pill_w - 16)
                    r_name = ellipsize(r.author.name, r_nf, P(r_name_max))
                    d.text(
                        (P(sub_tx), P(ry + 9)), r_name, font=r_nf, fill=hex_rgb(t.ink), anchor="lm"
                    )
                    r_hx = sub_tx + r_nf.getlength(r_name) / S + 7
                    if r.is_author:
                        r_hx += self._draw_author_pill(d, r_hx, ry + 9) + 6
                    if r_stamp:
                        d.text(
                            (P(sub_max_x), P(ry + 9)),
                            ellipsize(r_stamp, r_mf, P(155)),
                            font=r_mf,
                            fill=hex_rgb(t.ink_faint),
                            anchor="rm",
                        )
                ry += 22.0
                for line in r_lines:
                    if line and d:
                        self._draw_runs(
                            d, line, P(sub_tx), P(ry + sub_lh / 2), sub_cf, t.ink, t.accent
                        )
                    ry += sub_lh if line else sub_lh * 0.5
                if r.note or r.likes:
                    ry += 2.0
                    ry = self._draw_comment_meta(d, sub_tx, ry, sub_max_x, r)
                else:
                    ry += 4.0
                if r_idx + 1 < len(measured_replies):
                    if d:
                        d.line(
                            (P(sub_tx), P(ry + 8), P(sub_max_x), P(ry + 8)),
                            fill=hex_rgb(t.rule),
                            width=PI(1),
                        )
                    ry += 18.0

            y += box_inner_h + 6

        # ── 主评论间极淡分隔线
        if not is_last:
            y += 14
            if d:
                d.line((P(tx), P(y), P(X1), P(y)), fill=hex_rgb(t.rule), width=PI(1))
            y += 18
        else:
            y += 10
        return y

    # ───────────────────────── body blocks ─────────────────────────
    def _body(
        self,
        img: Optional[Image.Image],
        draw: Optional[ImageDraw.ImageDraw],
        post: Post,
        x0: float,
        x1: float,
        y: float,
    ) -> float:
        S = self.S
        t = self.t
        cw = x1 - x0
        width = cw * S
        blocks = post.blocks or [ContentBlock("text", text=post.content)]
        total_images = sum(1 for b in blocks if b.kind == "image")
        image_idx = 0

        for idx, block in enumerate(blocks):
            if block.kind == "image":
                image_idx += 1
                y += 4
                if block.image is None:
                    ph_h = 72
                    if draw:
                        draw.rounded_rectangle(
                            (x0 * S, y * S, x1 * S, (y + ph_h) * S),
                            radius=10 * S,
                            fill=hex_rgb(t.surface),
                            outline=hex_rgb(t.rule),
                            width=max(1, S),
                        )
                        draw.text(
                            ((x0 + cw / 2) * S, (y + ph_h / 2) * S),
                            "配图暂时无法加载",
                            font=self.fonts.get("sans", 14),
                            fill=hex_rgb(t.ink_soft),
                            anchor="mm",
                        )
                    y += ph_h + 18
                else:
                    im = block.image
                    im_w_log = im.width / S
                    im_h_log = im.height / S
                    if img is not None:
                        left = round((x0 + x1) * S / 2 - im.width / 2)
                        top = round(y * S)
                        radius = round(10 * S)
                        mask = _rounded_mask(im.size, radius)
                        clipped = im.convert("RGBA")
                        clipped.putalpha(mask)
                        img.alpha_composite(clipped, (left, top))
                        # 1px 细腻圆角描边，防止白底截图融进纸面
                        if draw:
                            draw.rounded_rectangle(
                                (left, top, left + im.width - 1, top + im.height - 1),
                                radius=radius,
                                outline=hex_rgb(t.rule),
                                width=max(1, S),
                            )
                            # 多图时在右上角展示克制的半透明页码胶囊
                            if total_images >= 2 and im_w_log >= 120 and im_h_log >= 60:
                                badge_text = f"{image_idx:02d} / {total_images:02d}"
                                bf = self.fonts.get("mono", 11)
                                bw = bf.getlength(badge_text) + 16 * S
                                bh = 22 * S
                                bx1 = left + im.width - 12 * S
                                by0 = top + 12 * S
                                overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                                od = ImageDraw.Draw(overlay)
                                od.rounded_rectangle(
                                    (bx1 - bw, by0, bx1, by0 + bh),
                                    radius=11 * S,
                                    fill=(18, 22, 28, 175),
                                )
                                od.text(
                                    (bx1 - bw / 2, by0 + bh / 2),
                                    badge_text,
                                    font=bf,
                                    fill=(255, 255, 255, 235),
                                    anchor="mm",
                                )
                                img.alpha_composite(overlay)
                    y += im_h_log + 20
                continue

            if block.kind == "divider":
                y += 8
                if draw:
                    draw.line(
                        (x0 * S, (y + 6) * S, x1 * S, (y + 6) * S),
                        fill=hex_rgb(t.rule),
                        width=max(1, S),
                    )
                y += 22
                continue

            if block.kind == "heading":
                if idx > 0:
                    y += 14  # 上宽下窄：小标题远离上文、贴近下文
                hf = self.fonts.get("sans_bold", 21.5)
                lh = 21.5 * 1.45
                hlines = wrap_rich(block.text, hf, width - 16 * S)
                if draw and hlines:
                    draw.rounded_rectangle(
                        (x0 * S, (y + 5) * S, (x0 + 4) * S, (y + lh - 5) * S),
                        radius=2 * S,
                        fill=hex_rgb(t.accent),
                    )
                for line in hlines:
                    if line and draw:
                        self._draw_runs(
                            draw, line, (x0 + 13) * S, (y + lh / 2) * S, hf, t.ink, t.accent
                        )
                    y += lh if line else lh * 0.5
                y += 8
                continue

            if block.kind == "quote":
                y += 6
                start = y
                pad_x = 20.0
                pad_y = 16.0
                qf = self.fonts.get("sans", 18)
                qlh = 18 * 1.62
                author_label = (block.label or "").strip()
                q_lines = wrap_rich(block.text, qf, (cw - pad_x - 16) * S)
                text_y = start + pad_y + (26 if author_label else 0)
                body_h = sum(qlh if line else qlh * 0.5 for line in q_lines)
                end = text_y + body_h + pad_y - 2
                if draw:
                    draw.rounded_rectangle(
                        (x0 * S, start * S, x1 * S, end * S),
                        radius=10 * S,
                        fill=hex_rgb(t.surface),
                        outline=hex_rgb(t.rule),
                        width=max(1, S),
                    )
                    draw.rounded_rectangle(
                        ((x0 + 1) * S, (start + 13) * S, (x0 + 4.5) * S, (end - 13) * S),
                        radius=2 * S,
                        fill=hex_rgb(t.accent),
                    )
                    if author_label:
                        lf = self.fonts.get("sans_bold", 13)
                        draw.text(
                            ((x0 + pad_x) * S, (start + pad_y + 7) * S),
                            ellipsize(author_label, lf, (cw - pad_x - 16) * S),
                            font=lf,
                            fill=hex_rgb(t.accent),
                            anchor="lm",
                        )
                    cy = text_y
                    for line in q_lines:
                        if line:
                            self._draw_runs(
                                draw,
                                line,
                                (x0 + pad_x) * S,
                                (cy + qlh / 2) * S,
                                qf,
                                t.ink_soft,
                                t.accent,
                            )
                        cy += qlh if line else qlh * 0.5
                y = end + 16
                continue

            if block.kind == "code":
                y += 6
                start = y
                header_h = 34.0
                pad_x = 18.0
                pad_y = 14.0
                mono_font = self.fonts.get("mono", 14.5)
                cjk_fallback = self.fonts.get("sans", 14.5)
                code_lh = 14.5 * 1.62
                code_lines = wrap_code_mixed(
                    block.text, mono_font, cjk_fallback, (cw - 2 * pad_x) * S
                )
                end = start + header_h + pad_y + len(code_lines) * code_lh + pad_y
                if draw:
                    # 整个深色代码块背景
                    draw.rounded_rectangle(
                        (x0 * S, start * S, x1 * S, end * S),
                        radius=11 * S,
                        fill=hex_rgb(t.code_bg),
                    )
                    # 顶部终端标题栏（顶部圆角 + 底部直角）
                    draw.rounded_rectangle(
                        (x0 * S, start * S, x1 * S, (start + header_h) * S),
                        radius=11 * S,
                        fill=hex_rgb(t.code_header),
                    )
                    draw.rectangle(
                        (x0 * S, (start + header_h - 11) * S, x1 * S, (start + header_h) * S),
                        fill=hex_rgb(t.code_header),
                    )
                    # 外圈统一 1px 描边（后画，避免被顶栏盖掉顶部边缘）
                    draw.rounded_rectangle(
                        (x0 * S, start * S, x1 * S, end * S),
                        radius=11 * S,
                        outline=hex_rgb(t.code_header if not t.dark else t.rule),
                        width=max(1, S),
                    )
                    # 三颗低饱和编辑器窗口小圆点
                    dot_y = start + header_h / 2
                    for d_i, dot_col in enumerate(("#D96B66", "#DFB35C", "#79B87A")):
                        dx = x0 + 18 + d_i * 15
                        r = 4.2
                        draw.ellipse(
                            ((dx - r) * S, (dot_y - r) * S, (dx + r) * S, (dot_y + r) * S),
                            fill=hex_rgb(dot_col, 210),
                        )
                    # 右侧语言标签（支持中英混排）
                    lang_label = (block.label or "CODE").upper()
                    lf_mono = self.fonts.get("mono", 11.5)
                    lf_sans = self.fonts.get("sans", 11.5)
                    lang_label = ellipsize_mixed(lang_label, lf_mono, lf_sans, (cw - 110) * S)
                    draw_mixed(
                        draw,
                        ((x1 - 16) * S, dot_y * S),
                        lang_label,
                        lf_mono,
                        lf_sans,
                        hex_rgb(t.code_muted),
                        anchor="rm",
                    )
                    # 代码正文（中英混排等宽，注释绝不乱码）
                    cy = start + header_h + pad_y
                    for line in code_lines:
                        if line:
                            draw_mixed(
                                draw,
                                ((x0 + pad_x) * S, (cy + code_lh / 2) * S),
                                line,
                                mono_font,
                                cjk_fallback,
                                hex_rgb(t.code_ink),
                                anchor="lm",
                            )
                        cy += code_lh
                y = end + 16
                continue

            # 默认正文 text 块
            pf = self.fonts.get("sans", 19)
            plh = 19 * 1.66
            label = (block.label or "").strip()
            if label:
                if draw:
                    lf = self.fonts.get("sans_bold", 12.5)
                    draw.text(
                        (x0 * S, (y + 8) * S),
                        ellipsize(label, lf, width),
                        font=lf,
                        fill=hex_rgb(t.accent),
                        anchor="lm",
                    )
                y += 24
            lines = wrap_rich(block.text, pf, width)
            for line in lines:
                if line and draw:
                    self._draw_runs(draw, line, x0 * S, (y + plh / 2) * S, pf, t.ink, t.accent)
                y += plh if line else plh * 0.55
            y += 14

        return y + 4

    def _draw_runs(self, d, runs, x, cy, font, color, hl_color):
        for text, kind in runs:
            col = color if kind == "text" else hl_color
            d.text((x, cy), text, font=font, fill=hex_rgb(col), anchor="lm")
            x += font.getlength(text)

    def _badge(self, d, cx, cy, r=9):
        S = self.S
        d.ellipse(
            (S * (cx - r), S * (cy - r), S * (cx + r), S * (cy + r)), fill=hex_rgb(self.t.accent)
        )
        pts = [
            (cx - r * 0.45, cy + r * 0.02),
            (cx - r * 0.1, cy + r * 0.38),
            (cx + r * 0.5, cy - r * 0.35),
        ]
        d.line(
            [(S * a, S * b) for a, b in pts],
            fill=hex_rgb(self.t.card),
            width=max(1, int(S * max(1.5, r * 0.22))),
            joint="curve",
        )

    def _heart(self, d, cx, cy, r, color):
        S = self.S
        col = hex_rgb(color)
        d.ellipse((S * (cx - r), S * (cy - r * 0.9), S * cx, S * (cy + r * 0.1)), fill=col)
        d.ellipse((S * cx, S * (cy - r * 0.9), S * (cx + r), S * (cy + r * 0.1)), fill=col)
        d.polygon(
            [
                (S * (cx - r * 0.98), S * (cy - r * 0.25)),
                (S * (cx + r * 0.98), S * (cy - r * 0.25)),
                (S * cx, S * (cy + r)),
            ],
            fill=col,
        )

    def _footer(self, d, post: Post, y: float, now: datetime) -> None:
        if not d:
            return
        S, t, F = self.S, self.t, self.fonts
        x = self.M + 6
        seed = _seed(post.post_id or post.url or post.title or post.content)
        bx = float(x)
        bar_col = hex_rgb(t.footer_ink)
        for i in range(44):
            w = 1 + (seed >> (i * 2)) % 3
            if (seed >> (i + 7)) & 1 or i % 5 == 0:
                d.rectangle(
                    (S * bx, S * y, S * (bx + w * 0.88), S * (y + 30)),
                    fill=bar_col,
                )
            bx += w + 1.2
        mono = F.get("mono", 11)
        sans = F.get("sans", 11)
        info = f"SRC {post.source.upper()}"
        if post.post_id:
            info += f"  ·  ID {post.post_id}"
        footer_width = S * (self.W - self.M - bx - 18)
        draw_mixed(
            d,
            (S * (bx + 14), S * (y + 8)),
            ellipsize_mixed(info, mono, sans, footer_width),
            mono,
            sans,
            hex_rgb(t.footer_ink),
            anchor="lm",
        )
        tail = post.url and _shorten_url(post.url) or "post-card"
        stamp = f"RENDERED {abs_time(now)}  ·  {tail}"
        draw_mixed(
            d,
            (S * (bx + 14), S * (y + 23)),
            ellipsize_mixed(stamp, mono, sans, footer_width),
            mono,
            sans,
            hex_rgb(t.footer_muted),
            anchor="lm",
        )


def _tz_label(t: datetime) -> str:
    off = t.utcoffset() or timedelta()
    h = int(off.total_seconds() // 3600)
    return f"UTC{h:+d}"
