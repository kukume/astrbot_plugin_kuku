"""卡片排版的离线测试：检查内容长度、长行、图像比例、平台配色与缺失资源。"""

import io
import unittest

from PIL import Image, ImageDraw, ImageFont

from rendering.models import PLATFORM_NAMES, CardPage, Comment
from rendering.post_card import PLATFORM_ACCENTS, _split_mono_runs, wrap_code_mixed
from rendering.ticket import _fit_image, _parse_tags
from rendering.ticket import render_card as render_ticket
from rendering.typography import ellipsize, wrap_lines


def font(size, *, bold=False):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render(page, images=(), avatar=None, *, theme="paper", scale=1):
    data = render_ticket(
        page,
        list(images),
        avatar,
        font_loader=font,
        mono_loader=font,
        theme=theme,
        scale=scale,
    )
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


class RenderingTests(unittest.TestCase):
    def page(self, **kwargs):
        return CardPage("linuxdo", "https://linux.do/t/topic/123", "123", **kwargs)

    def test_short_posts_do_not_have_forced_long_canvas(self):
        image = render(
            self.page(question_title="Short post", items=[{"type": "text", "text": "Hello."}])
        )
        self.assertEqual(image.width, 860)
        self.assertLess(image.height, 800)
        self.assertEqual(image.format, "PNG")

    def test_content_height_grows_for_long_body_and_title(self):
        short = render(
            self.page(question_title="Title", items=[{"type": "text", "text": "Hello."}])
        )
        long = render(
            self.page(
                question_title="A long title " * 20,
                items=[{"type": "text", "text": "A paragraph.\n" * 60}],
            )
        )
        self.assertGreater(long.height, short.height + 1200)

    def test_mixed_content_and_missing_image_render_for_all_platforms(self):
        for platform in PLATFORM_NAMES:
            page = self.page(
                items=[
                    {"type": "heading", "text": "Heading"},
                    {"type": "quote", "author": "A\nlong name", "text": "Quote " * 20},
                    {"type": "code", "text": "    print('" + "long value " * 40 + "')"},
                    {"type": "image", "src": "https://example.com/" + "x" * 2000},
                    {"type": "divider"},
                    {"type": "text", "label": "标签", "text": "#reading #coding"},
                ]
            )
            page.platform = platform
            self.assertGreater(render(page).height, 500)

    def test_long_words_and_code_are_wrapped_without_losing_characters(self):
        face = font(25)
        text = "    " + "https://example.com/" + "a" * 180
        lines = wrap_lines(text, face, 240, code=True)
        self.assertEqual("".join(lines), text)
        measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        self.assertTrue(all(measure.textlength(line, font=face) <= 240 for line in lines))
        self.assertTrue(lines[0].startswith("    "))

    def test_english_words_and_blank_paragraphs_are_preserved(self):
        lines = wrap_lines("First paragraph.\n\nSecond paragraph.", font(25), 220)
        self.assertIn("", lines)
        self.assertEqual(
            " ".join(line for line in lines if line), "First paragraph. Second paragraph."
        )

    def test_inline_metadata_is_shortened_and_normalized(self):
        face = font(23)
        text = ellipsize("Name\n" + "verylong" * 100, face, 200)
        measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        self.assertNotIn("\n", text)
        self.assertLessEqual(measure.textlength(text, font=face), 200)
        self.assertTrue(text.endswith("…"))

    def test_image_fitting_preserves_aspect_ratio_and_transparency(self):
        original = Image.new("RGBA", (400, 800), (255, 0, 0, 0))
        fitted = _fit_image(original, 200)
        self.assertEqual(fitted.size, (200, 400))
        self.assertEqual(fitted.getpixel((100, 200)), (255, 255, 255))
        self.assertEqual(_fit_image(Image.new("RGB", (32, 32)), 1000).size, (32, 32))

    def test_comments_and_nested_replies_expand_the_image(self):
        page = self.page(question_title="Post", items=[{"type": "text", "text": "Body"}])
        plain_height = render(page).height
        page.comments = [
            Comment(
                author="Alice",
                text="A long comment " * 40,
                is_author=True,
                created_time="2026-11-06",
                like_count="42",
                location="Singapore",
                floor="2",
                children=[Comment(author="Bob", text="Reply " * 30, reply_to="Alice")],
            )
        ]
        self.assertGreater(render(page).height, plain_height + 200)

    def test_empty_and_unavailable_comment_sections_render(self):
        page = self.page(question_title="Post")
        plain_height = render(page).height
        for status in ("暂无评论", "评论暂时无法加载"):
            page.comment_status = status
            self.assertGreater(render(page).height, plain_height)

    def test_long_comment_error_wraps_inside_card_and_grows_canvas(self):
        status = "评论暂时无法加载：" + "service returned an error " * 80
        plain = render(self.page(comment_status="暂无评论"))
        image = render(self.page(comment_status=status))
        self.assertGreater(image.height, plain.height + 150)

    def test_reply_targets_and_long_metadata_are_bounded(self):
        comments = [
            Comment(author="Name\n" * 100, text="", reply_to="2", created_time="time " * 200)
        ]
        image = render(self.page(comments=comments))
        self.assertEqual(image.width, 860)


class TicketRenderingTests(unittest.TestCase):
    def test_mixed_mono_runs_separate_ascii_and_cjk(self):
        runs = _split_mono_runs("SRC 小红书 #123")
        self.assertEqual(runs, [("SRC ", True), ("小红书", False), (" #123", True)])

    def test_mixed_code_wrap_preserves_indentation_and_characters(self):
        face = font(18)
        text = "    # 中文注释 " + "a" * 60
        lines = wrap_code_mixed(text, face, face, 180)
        self.assertEqual("".join(lines), text)
        self.assertTrue(lines[0].startswith("    "))

    def test_tag_parser_deduplicates_and_strips_hashes(self):
        self.assertEqual(
            _parse_tags("#Pillow  ＃设计优化, #Pillow / AstrBot"),
            ["Pillow", "设计优化", "AstrBot"],
        )

    def test_ticket_renderer_supports_themes_platforms_and_nested_replies(self):
        img_a = Image.new("RGB", (600, 320), "#223344")
        img_b = Image.new("RGBA", (300, 200), (200, 100, 50, 128))
        page = CardPage(
            platform="xhs",
            source_url="https://www.xiaohongshu.com/explore/abc123",
            answer_id="abc123",
            question_title="小红书测试卡片",
            question_description="探店笔记",
            author_name="测试作者",
            author_nickname="tester",
            created_time="2026-12-01T14:30:00+08:00",
            stats={"点赞": 1200, "收藏": 340},
            comment_total=25,
            items=[
                {"type": "heading", "text": "小标题"},
                {"type": "quote", "author": "引用作者", "text": "一段引用文字"},
                {"type": "code", "language": "python", "text": "print('你好')\n    # 缩进注释"},
                {"type": "image", "src": "https://example.com/1.png"},
                {"type": "image", "src": "https://example.com/2.png"},
                {"type": "divider"},
                {"type": "text", "label": "标签", "text": "#测试 #卡片"},
            ],
            comments=[
                Comment(
                    author="Alice",
                    text="主评论",
                    created_time="2026-12-01T15:00:00+08:00",
                    like_count="12",
                    location="上海",
                    floor="2",
                    children=[
                        Comment(
                            author="测试作者",
                            text="作者回复",
                            is_author=True,
                            reply_to="Alice",
                            like_count="5",
                        )
                    ],
                )
            ],
        )
        for theme in ("paper", "midnight"):
            self.assertIn("xhs", PLATFORM_ACCENTS[theme])
            im = render(
                page,
                [img_a, img_b],
                Image.new("RGBA", (80, 80), (10, 20, 30, 200)),
                theme=theme,
                scale=1,
            )
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.width, 860)
            self.assertGreater(im.height, 800)


if __name__ == "__main__":
    unittest.main()
