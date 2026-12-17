"""中英文混排：优先按词换行，代码保留缩进，长链接按字符折行。"""

import re

from PIL import Image, ImageDraw

_TOKENS = re.compile(r"[A-Za-z0-9_]+|[ \t]+|.")
_CLOSING = frozenset("，。！？；：、）》】」』…,.!?;:%)]}")


def wrap_lines(text: str, font, width: int, *, code: bool = False) -> tuple[str, ...]:
    if width <= 0:
        raise ValueError("文字区域宽度必须大于 0")
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4).split("\n"):
        current = ""
        for token in _TOKENS.findall(paragraph):
            if measure.textlength(current + token, font=font) <= width:
                current += token
                continue
            if current:
                lines.append(current if code else current.rstrip())
                current = ""
            if not code:
                token = token.lstrip()
            for char in token:
                if current and measure.textlength(current + char, font=font) > width:
                    lines.append(current)
                    current = ""
                current += char
        lines.append(current if code else current.rstrip())
    if not code:
        # 尽量避免中文标点出现在新行行首；转移前一行末字而不是挤出边界。
        for i in range(1, len(lines)):
            if lines[i] and lines[i][0] in _CLOSING and len(lines[i - 1]) > 1:
                moved = lines[i - 1][-1] + lines[i]
                if measure.textlength(moved, font=font) <= width:
                    lines[i - 1], lines[i] = lines[i - 1][:-1], moved
    return tuple(lines)


def ellipsize(text: str, font, width: int) -> str:
    text = " ".join(text.split())
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    if measure.textlength(text, font=font) <= width:
        return text
    while text and measure.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…" if text else ""
