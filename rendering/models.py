"""平台解析器与卡片渲染器之间的数据契约。"""

from dataclasses import dataclass, field

PLATFORM_NAMES: dict[str, str] = {
    "nodeseek": "NodeSeek",
    "linuxdo": "LINUX DO",
    "v2ex": "V2EX",
    "xhs": "小红书",
    "heybox": "小黑盒",
    "x": "X",
}


@dataclass
class Comment:
    author: str = ""
    text: str = ""
    created_time: str = ""
    like_count: str = ""
    location: str = ""
    is_author: bool = False
    reply_to: str = ""
    floor: str = ""
    avatar_url: str = ""
    avatar: object = None
    children: list["Comment"] = field(default_factory=list)


@dataclass
class CardPage:
    platform: str
    source_url: str
    answer_id: str
    page_title: str = ""
    question_title: str = ""
    question_description: str = ""
    author_name: str = ""
    author_nickname: str = ""
    avatar_url: str = ""
    avatar_referer: str | None = None
    created_time: str = ""
    badge: str = ""
    items: list[dict] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)
    comment_status: str = ""
    stats: dict[str, int] = field(default_factory=dict)
    comment_total: int | None = None
    image_referer: str | None = None
