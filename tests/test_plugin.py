"""离线回归测试；只替换 AstrBot 接口，不访问外部服务。"""

import asyncio
import base64
import importlib
import importlib.util
import inspect
import json
import logging
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import docstring_parser
import httpx

ROOT = Path(__file__).resolve().parents[1]
DATA = tempfile.TemporaryDirectory()


def load_plugin():
    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    def decorator(kind, value, **kwargs):
        def decorate(fn):
            fn.registration = (kind, value, kwargs)
            return fn

        return decorate

    class Star:
        def __init__(self, context):
            self.context = context

    filters = types.SimpleNamespace(
        command=lambda name, **kw: decorator("command", name, **kw),
        llm_tool=lambda name: decorator("tool", name),
        event_message_type=lambda kind: decorator("event", kind),
        on_llm_request=lambda: decorator("hook", "on_llm_request"),
        EventMessageType=types.SimpleNamespace(GROUP_MESSAGE="group"),
    )
    event_cls = type("AstrMessageEvent", (), {})
    modules = {
        "astrbot": module("astrbot"),
        "astrbot.api": module("astrbot.api", AstrBotConfig=dict, logger=logging.getLogger("test")),
        "astrbot.api.event": module(
            "astrbot.api.event", AstrMessageEvent=event_cls, filter=filters
        ),
        "astrbot.api.message_components": module("astrbot.api.message_components"),
        "astrbot.api.star": module(
            "astrbot.api.star", Context=object, Star=Star, register=lambda *args: lambda cls: cls
        ),
        "astrbot.core": module("astrbot.core"),
        "astrbot.core.utils": module("astrbot.core.utils"),
        "astrbot.core.utils.astrbot_path": module(
            "astrbot.core.utils.astrbot_path", get_astrbot_data_path=lambda: DATA.name
        ),
        "astrbot.core.utils.session_waiter": module(
            "astrbot.core.utils.session_waiter",
            SessionController=object,
            session_waiter=lambda **kwargs: lambda fn: fn,
        ),
    }
    spec = importlib.util.spec_from_file_location(
        "_kuku_test", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    missing = object()
    originals = {name: sys.modules.get(name, missing) for name in modules}
    sys.modules.update(modules)

    def restore_modules():
        # 仅恢复 AstrBot 替身，保留 Pillow 等库在测试期间注册的解码器。
        for name, original in originals.items():
            if original is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original

    unittest.addModuleCleanup(restore_modules)
    unittest.addModuleCleanup(DATA.cleanup)
    return importlib.import_module("_kuku_test.main")


main = load_plugin()
config = importlib.import_module("_kuku_test.utils.config")
http = importlib.import_module("_kuku_test.utils.http_client")
downloads = importlib.import_module("_kuku_test.utils.downloads")
helpers = importlib.import_module("_kuku_test.utils.messages")


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        config.set_config(None)
        await http.http_client.aclose()

    async def test_heybox_command_and_auto_listener_only_parse_once_in_either_order(self):
        url = "https://www.xiaoheihe.cn/app/bbs/link/123"
        plugin = main.Main(object(), {})
        activated = [types.SimpleNamespace(handler_module_path=main.__name__, handler_name="xhh")]
        for command in ("/xhh", "/heybox", "xhh", "heybox", "!xhh"):
            for automatic_first in (False, True):
                event = types.SimpleNamespace(
                    message_str=f"{command} {url}",
                    chain_result=lambda chain: chain,
                    get_extra=lambda key: activated if key == "activated_handlers" else None,
                    stop_event=Mock(),
                )
                with (
                    patch.object(
                        main.heybox.HeyboxService,
                        "detail",
                        new_callable=AsyncMock,
                        return_value=object(),
                    ) as detail,
                    patch.object(
                        main.heybox,
                        "_build_heybox_forward",
                        new_callable=AsyncMock,
                        return_value="forward",
                    ),
                    patch.object(
                        main.heybox, "render_heybox", new_callable=AsyncMock, return_value=b"png"
                    ) as render,
                    patch.object(main.heybox, "png_component", return_value="card"),
                ):
                    auto = plugin.check_heybox_card(event)
                    explicit = plugin.xhh(event, url)
                    handlers = [auto, explicit] if automatic_first else [explicit, auto]
                    result = []
                    for handler in handlers:
                        result.extend([item async for item in handler])
                self.assertEqual(result, [["forward"], ["card"]])
                detail.assert_awaited_once_with(url)
                render.assert_awaited_once()
                event.stop_event.assert_called_once()

    async def test_heybox_auto_listener_skips_explicit_aliases_without_metadata(self):
        url = "https://www.xiaoheihe.cn/app/bbs/link/123"
        for command in ("/xhh", "/heybox", "xhh", "heybox"):
            event = types.SimpleNamespace(message_str=f"{command} {url}")
            with patch.object(
                main.heybox.HeyboxService, "detail", new_callable=AsyncMock
            ) as detail:
                self.assertEqual([item async for item in main.heybox.check_heybox_card(event)], [])
            detail.assert_not_awaited()

    async def test_heybox_plain_link_still_automatically_parses(self):
        url = "https://www.xiaoheihe.cn/app/bbs/link/123"
        event = types.SimpleNamespace(
            message_str=url, chain_result=lambda chain: chain, stop_event=Mock()
        )
        with (
            patch.object(main.heybox, "find_json_segment", return_value=None),
            patch.object(
                main.heybox.HeyboxService, "detail", new_callable=AsyncMock, return_value=object()
            ) as detail,
            patch.object(
                main.heybox,
                "_build_heybox_forward",
                new_callable=AsyncMock,
                return_value="forward",
            ),
            patch.object(main.heybox, "render_heybox", new_callable=AsyncMock, return_value=b"png"),
            patch.object(main.heybox, "png_component", return_value="card"),
        ):
            self.assertEqual(
                [item async for item in main.heybox.check_heybox_card(event)],
                [["forward"], ["card"]],
            )
        detail.assert_awaited_once_with(url)
        event.stop_event.assert_called_once()

    def test_heybox_command_guard_does_not_match_other_plugins_or_similar_words(self):
        handler = types.SimpleNamespace(handler_module_path="other_plugin.main", handler_name="xhh")
        event = types.SimpleNamespace(
            message_str="xhh123 https://www.xiaoheihe.cn/app/bbs/link/123",
            get_extra=lambda key: [handler],
        )
        self.assertFalse(main.heybox._is_explicit_command(event))

    async def test_ffmpeg_cancellation_kills_and_reaps_process(self):
        processes = importlib.import_module("_kuku_test.utils.processes")
        proc = types.SimpleNamespace(
            returncode=None,
            kill=Mock(),
            communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]),
        )
        with patch.object(
            processes.asyncio, "create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            with self.assertRaises(asyncio.CancelledError):
                await processes.run_ffmpeg(["ffmpeg", "-version"])
        proc.kill.assert_called_once()
        self.assertEqual(proc.communicate.await_count, 2)

    async def test_successful_ffmpeg_stderr_is_not_logged_as_error(self):
        processes = importlib.import_module("_kuku_test.utils.processes")
        proc = types.SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(b"", b"ffmpeg progress"))
        )
        with (
            patch.object(
                processes.asyncio,
                "create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
            self.assertNoLogs(processes.logger, level="ERROR"),
        ):
            await processes.run_ffmpeg(["ffmpeg", "-version"])

    async def test_image_sdk_uses_configured_proxy_and_owns_its_client(self):
        images = importlib.import_module("_kuku_test.services.ai.images")
        config.set_config(
            {"openai_api_key": "test", "socks_proxy_host": "127.0.0.1", "socks_proxy_port": 1080}
        )
        shared = http.http_client._get_client()
        clients = []

        def build(*args, **kwargs):
            client = http.create_async_client(*args, **kwargs)
            clients.append(client)
            return client

        with patch.object(images, "create_async_client", side_effect=build) as factory:
            sdk = images.ImageService._client()
            await sdk.close()
        factory.assert_called_once_with(
            "socks5h://127.0.0.1:1080", timeout=600.0, follow_redirects=True
        )
        self.assertTrue(clients[0].is_closed)
        self.assertFalse(shared.is_closed)

    async def test_card_image_downloads_are_bounded_and_keep_order(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        active = peak = 0

        async def fetch(url, referer=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return url

        urls = [str(i) for i in range(30)]
        with patch.object(cards, "fetch_image", fetch):
            self.assertEqual(await cards.fetch_images(urls), urls)
        self.assertLessEqual(peak, 6)

    async def test_only_visible_comment_avatars_are_downloaded(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        parents = [
            cards.Comment(
                avatar_url=f"parent-{i}",
                children=[cards.Comment(avatar_url=f"child-{i}-{j}") for j in range(5)],
            )
            for i in range(12)
        ]
        page = cards.CardPage("xhs", "https://example.com", "1", comments=parents)

        async def images(urls, referer=None):
            return [None for _ in urls]

        with patch.object(cards, "fetch_images", side_effect=images) as fetch:
            await cards._comment_avatars(page)
        urls = fetch.call_args.args[0]
        self.assertEqual(len(urls), 30)
        self.assertNotIn("parent-10", urls)
        self.assertNotIn("child-0-2", urls)

    async def test_generic_mini_app_does_not_stop_specialized_parsers(self):
        for url in (
            "https://www.xiaoheihe.cn/app/bbs/link/123",
            "https://www.xiaohongshu.com/explore/123",
        ):
            event = types.SimpleNamespace(stop_event=Mock(), plain_result=lambda text: text)
            with patch.object(
                main.mini_app,
                "find_json_segment",
                return_value={"meta": {"detail_1": {"qqdocurl": url}}},
            ):
                self.assertEqual(
                    [result async for result in main.mini_app.check_mini_app(event)], []
                )
            event.stop_event.assert_not_called()

    async def test_xhs_card_accepts_detail_1_links(self):
        url = "https://www.xiaohongshu.com/explore/123"
        event = types.SimpleNamespace(chain_result=lambda chain: chain, stop_event=Mock())
        with (
            patch.object(
                main.xhs,
                "find_json_segment",
                return_value={"meta": {"detail_1": {"qqdocurl": url}}},
            ),
            patch.object(
                main.xhs.XhsService, "detail", new_callable=AsyncMock, return_value=object()
            ) as detail,
            patch.object(main.xhs, "_build_xhs_forward", return_value="forward"),
            patch.object(main.xhs, "render_xhs", new_callable=AsyncMock, return_value=b"png"),
            patch.object(main.xhs, "png_component", return_value="image"),
        ):
            self.assertEqual(
                [result async for result in main.xhs.check_xhs_card(event)],
                [["forward"], ["image"]],
            )
        detail.assert_awaited_once_with(url)
        event.stop_event.assert_called_once()

    async def test_last_video_poll_can_complete_successfully(self):
        config.set_config({"openai_api_key": "test"})
        videos = importlib.import_module("_kuku_test.services.ai.videos")

        def response(payload):
            return httpx.Response(
                200, json=payload, request=httpx.Request("GET", "https://example.com")
            )

        pending = response({"status": "pending"})
        done = response({"status": "done", "video": {"url": "https://example.com/video.mp4"}})
        post = AsyncMock(return_value=response({"request_id": "123"}))
        get = AsyncMock(side_effect=[pending] * 119 + [done])
        with (
            patch.object(videos, "http_client", types.SimpleNamespace(post=post, get=get)),
            patch.object(videos.asyncio, "sleep", new_callable=AsyncMock),
        ):
            self.assertEqual(
                await videos.VideoService.video("a cat"), "https://example.com/video.mp4"
            )
        self.assertEqual(get.await_count, 120)
        post.assert_awaited_once()

    async def test_card_resources_are_prepared_before_threaded_rendering(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        page = cards.CardPage(
            "xhs",
            "https://example.com/post",
            "123",
            avatar_url="avatar",
            items=[{"type": "image", "src": "photo"}],
        )
        loop_thread = threading.get_ident()
        observed = []

        def draw(data, images, avatar, **kwargs):
            observed.append((threading.get_ident(), data, images, avatar))
            return b"png"

        with (
            patch.object(cards, "ensure_fonts", new_callable=AsyncMock) as ensure,
            patch.object(
                cards, "fetch_images", new_callable=AsyncMock, return_value=["photo-data"]
            ) as photos,
            patch.object(cards, "fetch_image", new_callable=AsyncMock, return_value="avatar-data"),
            patch.object(cards, "render_card", draw),
        ):
            self.assertEqual(await cards.render_xhs_image(page), b"png")
        ensure.assert_awaited_once()
        photos.assert_awaited_once_with(["photo"], referer=page.source_url)
        self.assertNotEqual(observed[0][0], loop_thread)
        self.assertEqual(observed[0][1:], (page, ["photo-data"], "avatar-data"))

    async def test_xhs_card_downloads_share_images_with_site_referer(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        xhs = importlib.import_module("_kuku_test.services.xhs")
        url = "https://xhslink.cn/o/example"
        photo = "https://sns-webpic-qc.xhscdn.com/example.webp"
        detail = xhs.XhsDetail.from_dict({"id": "123", "download_urls": [photo]})
        with (
            patch.object(xhs.XhsService, "comments", new_callable=AsyncMock, return_value=[]),
            patch.object(cards, "ensure_fonts", new_callable=AsyncMock),
            patch.object(
                cards, "fetch_images", new_callable=AsyncMock, return_value=["photo-data"]
            ) as photos,
            patch.object(cards, "render_card", return_value=b"png") as draw,
        ):
            self.assertEqual(await cards.render_xhs(url, detail), b"png")
        photos.assert_awaited_once_with([photo], referer="https://www.xiaohongshu.com/")
        self.assertEqual(draw.call_args.args[0].source_url, url)
        self.assertEqual(draw.call_args.args[1], ["photo-data"])

    async def test_comment_fetch_failure_keeps_the_post(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        page = cards.CardPage("v2ex", "https://example.com/post", "123")
        with self.assertLogs(level="WARNING"):
            await cards._attach_comments(page, AsyncMock(side_effect=RuntimeError("unavailable")))
        # 卡片上要说明失败原因，而不是只写"无法加载"
        self.assertEqual(page.comment_status, "评论暂时无法加载：unavailable")
        self.assertEqual(page.comments, [])

    async def test_nodeseek_comments_reuse_post_response(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        comment = cards.Comment(author="Alice", text="Reply")
        page = cards.CardPage("nodeseek", "https://www.nodeseek.com/post-123-1", "123")
        with (
            patch.object(
                cards, "fetch_bytes", new_callable=AsyncMock, return_value=(b"html", "text/html")
            ) as fetch,
            patch.object(cards, "parse_nodeseek_html", return_value=page),
            patch.object(cards, "parse_nodeseek_comments", return_value=[comment]),
            patch.object(
                cards, "render_nodeseek_image", new_callable=AsyncMock, return_value=b"png"
            ) as draw,
        ):
            self.assertEqual(await cards.render_nodeseek(page.source_url), b"png")
        fetch.assert_awaited_once()
        draw.assert_awaited_once_with(page)
        self.assertEqual(page.comments, [comment])

    async def test_social_renderers_include_comments(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        for name, service, adapter, renderer in (
            ("xhs", main.xhs.XhsService, "card_from_xhs", "render_xhs_image"),
            ("heybox", main.heybox.HeyboxService, "card_from_heybox", "render_linuxdo_image"),
        ):
            page = cards.CardPage(name, "https://example.com/post", "123")
            comment = cards.Comment(author="Alice", text="Reply")
            detail = object()
            with (
                patch.object(cards, adapter, return_value=page),
                patch.object(cards, renderer, new_callable=AsyncMock, return_value=b"png"),
                patch.object(
                    service, "comments", new_callable=AsyncMock, return_value=[comment]
                ) as fetch,
            ):
                self.assertEqual(
                    await getattr(cards, "render_" + name)(page.source_url, detail), b"png"
                )
            self.assertEqual(page.comments, [comment])
            if name == "xhs":
                fetch.assert_awaited_once_with(page.source_url, detail, limit=10)
            else:
                fetch.assert_awaited_once_with(page.source_url, limit=10)

    async def test_rendering_font_instances_are_isolated_between_threads(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        current = cards.load_font(32)
        worker = await asyncio.to_thread(cards.load_font, 32)
        self.assertIsNot(current, worker)
        self.assertIs(cards.load_font(32), current)

    def test_downloaded_image_keeps_transparency_for_renderer(self):
        import io

        from PIL import Image

        cards = importlib.import_module("_kuku_test.services.posts")
        raw = io.BytesIO()
        Image.new("RGBA", (16, 16), (255, 0, 0, 0)).save(raw, format="PNG")
        image = cards.decode_image_bytes("https://example.com/image.png", raw.getvalue())
        self.assertEqual(image.getpixel((0, 0)), (255, 0, 0, 0))

    async def test_all_commands_delegate_with_typed_signatures(self):
        expected = {
            "xhh",
            "st",
            "bv",
            "dy",
            "epic",
            "rate",
            "my",
            "world",
            "bin",
            "bgp",
            "icp",
            "whois",
            "xhs",
            "ygo",
            "ns",
            "ld",
            "v2ex",
            "x",
        }
        commands = set()
        events = 0
        plugin = main.Main(object(), {})
        for name, fn in vars(main.Main).items():
            if not hasattr(fn, "registration"):
                continue
            kind, value, _ = fn.registration
            if kind in ("tool", "hook"):
                continue
            if kind == "command":
                commands.add(value)
            else:
                events += 1
            signature = inspect.signature(fn, eval_str=True)
            args = list(signature.parameters.values())
            self.assertEqual([p.name for p in args[:2]], ["self", "event"])
            self.assertTrue(all(p.annotation is str for p in args[2:]))
            target_module = next(
                mod
                for mod in vars(main).values()
                if isinstance(mod, types.ModuleType) and hasattr(mod, name)
            )
            received = []

            async def fake(*values):
                received.extend(values)
                yield "result"

            event = object()
            arguments = [event, *("value" for _ in args[2:])]
            with patch.object(target_module, name, fake):
                self.assertEqual([x async for x in fn(plugin, *arguments)], ["result"])
            self.assertEqual(received, arguments)
        self.assertEqual(commands, expected)
        self.assertEqual(events, 3)
        self.assertFalse(hasattr(main.Main, "login"))
        self.assertFalse(hasattr(main.Main, "image"))
        self.assertFalse(hasattr(main.Main, "video"))
        self.assertEqual(main.Main.xhh.registration[2]["alias"], {"heybox"})
        self.assertEqual(main.Main.icp.registration[2]["alias"], {"备案"})

    async def test_lifecycle_creates_data_and_closes_clients(self):
        plugin = main.Main(object(), {"rapid_key": "test"})
        await plugin.initialize()
        self.assertTrue((Path(DATA.name) / "plugin_data/astrbot_plugin_kuku/tmp").is_dir())
        client = http.http_client._get_client()
        direct = http.http_client.no_proxy
        await plugin.terminate()
        self.assertTrue(client.is_closed)
        self.assertTrue(direct.is_closed)
        self.assertIsNone(config.get_config("rapid_key"))

    async def test_proxy_rotation_and_reopen(self):
        client = http._HttpClient()
        first = client._get_client()
        config.set_config({"socks_proxy_host": "127.0.0.1", "socks_proxy_port": 1080})
        second = client._get_client()
        self.assertIsNot(first, second)
        await client.aclose()
        self.assertTrue(first.is_closed)
        self.assertTrue(second.is_closed)
        third = client._get_client()
        self.assertFalse(third.is_closed)
        await client.aclose()

    async def test_close_failure_still_closes_other_clients(self):
        client = http._HttpClient()
        bad = types.SimpleNamespace(
            is_closed=False, aclose=AsyncMock(side_effect=RuntimeError("close"))
        )
        good = types.SimpleNamespace(is_closed=False, aclose=AsyncMock())
        client._client, client._direct = bad, good
        with self.assertRaises(RuntimeError):
            await client.aclose()
        good.aclose.assert_awaited_once()

    def test_proxy_validation_and_ipv6(self):
        for port in (0, -1, 65536, "bad"):
            config.set_config({"socks_proxy_host": "localhost", "socks_proxy_port": port})
            self.assertIsNone(config.get_socks_proxy_url())
        config.set_config({"socks_proxy_host": "::1", "socks_proxy_port": 1080})
        self.assertEqual(config.get_socks_proxy_url(), "socks5h://[::1]:1080")

    def test_comment_parsers_keep_nested_replies(self):
        comments = importlib.import_module("_kuku_test.services.comments")
        cards = importlib.import_module("_kuku_test.services.posts")
        heybox = importlib.import_module("_kuku_test.services.heybox")
        xhs = importlib.import_module("_kuku_test.services.xhs")

        nodeseek = cards.parse_nodeseek_comments(
            """
            <div class="comment-container"><ul class="comments">
              <li class="content-item">
                <a class="author-name">alice</a>
                <span class="is-poster">楼主</span>
                <time title="2026-11-06 19:44:49"></time>
                <a class="floor-link">#1</a>
                <article class="post-content"><p>first</p></article>
              </li>
            </ul></div>
            """
        )
        self.assertEqual(len(nodeseek), 1)
        self.assertEqual(nodeseek[0].author, "alice")
        self.assertEqual(nodeseek[0].text, "first")
        self.assertTrue(nodeseek[0].is_author)
        self.assertEqual(nodeseek[0].floor, "1")

        linuxdo = cards.parse_linuxdo_comments(
            {
                "details": {"created_by": {"username": "owner"}},
                "post_stream": {
                    "posts": [
                        {"post_number": 1, "username": "owner", "cooked": "<p>topic</p>"},
                        {
                            "post_number": 2,
                            "username": "bob",
                            "name": "Bob",
                            "cooked": "<p>reply</p>",
                            "created_at": "2026-11-06T09:54:42.866Z",
                        },
                    ]
                },
            }
        )
        self.assertEqual([c.author for c in linuxdo], ["Bob"])
        self.assertEqual(linuxdo[0].created_time, "2026-11-06 17:54:42 +08:00")

        v2ex = cards.parse_v2ex_comments(
            [
                {
                    "member": {"username": "carol"},
                    "content_rendered": "<p>hi <b>there</b></p>",
                    "created": 1793871974,
                }
            ]
        )
        self.assertEqual(v2ex[0].author, "carol")
        self.assertIn("hi", v2ex[0].text)

        box = heybox.parse_heybox_comments(
            {
                "link": {"userid": "1"},
                "comments": [
                    {
                        "comment": [
                            {
                                "userid": 1,
                                "text": "root",
                                "floor_num": 3,
                                "up": 7,
                                "user": {"username": "dave"},
                            },
                            {
                                "userid": 2,
                                "text": "child",
                                "user": {"username": "erin"},
                                "replyuser": {"username": "dave"},
                            },
                        ]
                    }
                ],
            }
        )
        self.assertEqual(box[0].author, "dave")
        self.assertTrue(box[0].is_author)
        self.assertEqual(box[0].like_count, "7")
        self.assertEqual(len(box[0].children), 1)
        self.assertEqual(box[0].children[0].reply_to, "dave")

        red = xhs.parse_xhs_comments(
            {
                "data": {
                    "comments": [
                        {
                            "content": "note",
                            "create_time": 1793871974000,
                            "like_count": "10+",
                            "ip_location": "上海",
                            "user_info": {"nickname": "frank"},
                            "sub_comments": [
                                {
                                    "content": "answer",
                                    "user_info": {"nickname": "grace"},
                                    "target_comment": {"user_info": {"nickname": "frank"}},
                                }
                            ],
                        }
                    ]
                }
            }
        )
        self.assertEqual(red[0].author, "frank")
        self.assertEqual(red[0].children[0].reply_to, "frank")
        self.assertIn("frank", comments.format_comments(red))
        self.assertIn("↳ answer", comments.format_comments(red))

    def test_xhs_note_token_is_read_from_guest_page(self):
        xhs = importlib.import_module("_kuku_test.services.xhs")
        # 游客页面把 token 放在 note.xsecToken（驼峰），不是 xsec_token。
        state = {
            "note": {
                "noteDetailMap": {
                    "6ac1da2d0000000014031332": {
                        "note": {
                            "noteId": "6ac1da2d0000000014031332",
                            "title": "t",
                            "desc": "d",
                            "xsecToken": "ABpage-token=",
                            "user": {"userId": "u1", "nickname": "n1"},
                        }
                    }
                }
            }
        }
        note = xhs._note_from_state(state)
        self.assertEqual(note["xsec_token"], "ABpage-token=")
        detail = xhs._detail_from_note(note, "https://www.xiaohongshu.com/explore/x")
        self.assertEqual(detail.xsec_token, "ABpage-token=")
        self.assertEqual(
            xhs._token_from_url("https://www.xiaohongshu.com/explore/x?xsec_token=ABc%3D&x=1"),
            "ABc=",
        )

    def test_xhs_mobile_page_comments(self):
        xhs = importlib.import_module("_kuku_test.services.xhs")
        # 移动端分享页把评论内嵌在 __INITIAL_STATE__.noteData.data.commentData，
        # 字段是 camelCase，不需要调 comment/page 接口。
        html = (
            "<script>window.__INITIAL_STATE__="
            + json.dumps(
                {
                    "noteData": {
                        "data": {
                            "commentData": {
                                "commentCount": 21,
                                "commentCountL1": 11,
                                "cursor": "cur1",
                                "hasMore": True,
                                "comments": [
                                    {
                                        "id": "c1",
                                        "content": "没有呀，照常用啊",
                                        "time": 1793945005000,
                                        "likeCount": 3,
                                        "ipLocation": "山西",
                                        "user": {
                                            "nickname": "攻城狮",
                                            "image": "http://sns-avatar-qc.xhscdn.com/a.jpg",
                                        },
                                        "subComments": [
                                            {
                                                "content": "续费也跳吗？",
                                                "time": 1793945006000,
                                                "likeCount": 0,
                                                "ipLocation": "上海",
                                                "user": {"nickname": "小明"},
                                                "targetComment": {"id": "c1"},
                                            }
                                        ],
                                    }
                                ],
                            }
                        }
                    }
                },
                ensure_ascii=False,
            )
            + ";</script>"
        )
        data = xhs._mobile_comment_data(html)
        self.assertIsNotNone(data)
        parsed = xhs._parse_mobile_comments(data)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].author, "攻城狮")
        self.assertEqual(parsed[0].location, "山西")
        self.assertEqual(parsed[0].like_count, "3")
        self.assertTrue(parsed[0].avatar_url.startswith("https://"))
        self.assertEqual(len(parsed[0].children), 1)
        # likeCount 为 0 时不能丢成空串
        self.assertEqual(parsed[0].children[0].like_count, "0")
        self.assertEqual(parsed[0].children[0].text, "续费也跳吗？")

    def test_xhs_url_extracted_from_share_text(self):
        xhs = importlib.import_module("_kuku_test.services.xhs")
        # 用户常直接粘贴整段分享文案，链接后面紧跟中文/空格，
        # 不能整段当 URL 丢给 curl（会报 Bad hostname）。
        raw = (
            "claude要强制kyc了，从pro开始就需要kyc，这下有点麻... "
            "https://xhslink.cn/o/8mB55tq9ZnZ 复制文字→打开【小红书】→立即查看笔记详情。"
        )
        self.assertEqual(xhs.extract_xhs_url(raw), "https://xhslink.cn/o/8mB55tq9ZnZ")
        # 纯链接原样返回
        self.assertEqual(
            xhs.extract_xhs_url("  https://xhslink.cn/o/8mB55tq9ZnZ  "),
            "https://xhslink.cn/o/8mB55tq9ZnZ",
        )
        # 查询串里的 = % & 要保留
        explore = (
            "https://www.xiaohongshu.com/explore/6ac70af6000000000202a0f4"
            "?xsec_token=ABc%3D&xsec_source=pc_feed"
        )
        self.assertEqual(xhs.extract_xhs_url(f"看看 {explore} 很好"), explore)
        # 全角标点要截断
        self.assertEqual(
            xhs.extract_xhs_url("https://xhslink.com/a/abc123）。"),
            "https://xhslink.com/a/abc123",
        )
        # 没有小红书链接
        self.assertEqual(xhs.extract_xhs_url("没有链接的一段话"), "")
        self.assertEqual(xhs.extract_xhs_url("https://example.com/x"), "")

    def test_xhs_share_url_rewrite(self):
        xhs = importlib.import_module("_kuku_test.services.xhs")
        explore = (
            "https://www.xiaohongshu.com/explore/6ac70af6000000000202a0f4"
            "?xsec_token=ABP0AUdLbvogHQST3RLp_dBIfret2JeyvHNnHvjwPJH5o=&xsec_source=pc_feed"
        )
        share = xhs._as_share_url(explore, "6ac70af6000000000202a0f4")
        self.assertIn("/discovery/item/6ac70af6000000000202a0f4", share)
        self.assertIn("xsec_source=app_share", share)
        # token 里的 = 必须编码，否则会被当成参数分隔符截断
        self.assertIn("xsec_token=ABP0AUdLbvogHQST3RLp_dBIfret2JeyvHNnHvjwPJH5o%3D", share)
        # 没有 token 或没有 id 时不改写
        self.assertEqual(xhs._as_share_url("https://www.xiaohongshu.com/explore/x", "x"), "")

    def test_x_tweet_parser_reads_rsc_payload(self):
        x = importlib.import_module("_kuku_test.services.x")
        # x.com 把数据以 RSC 形式内嵌在 <script> 里，评论也在同一份 JSON
        tweet = {
            "__typename": "TimelineTweet",
            "tweet_results": {
                "rest_id": "111",
                "result": {
                    "__typename": "Tweet",
                    "rest_id": "111",
                    "core": {
                        "user_results": {
                            "result": {
                                "avatar": {"image_url": "https://pbs.twimg.com/a.jpg"},
                                "core": {"name": "比特HODL", "screen_name": "btcup99"},
                            }
                        }
                    },
                    "details": {
                        "full_text": "主推文内容",
                        "created_at_ms": 1794058294000,
                    },
                    "counts": {
                        "favorite_count": 95,
                        "reply_count": 18,
                        "retweet_count": 5,
                        "quote_count": 1,
                    },
                    "media_entities2": [
                        {"media_url_https": "https://pbs.twimg.com/m.png", "type": "photo"}
                    ],
                },
            },
        }
        reply = {
            "__typename": "TimelineTweet",
            "tweet_results": {
                "rest_id": "222",
                "result": {
                    "__typename": "Tweet",
                    "rest_id": "222",
                    "core": {
                        "user_results": {
                            "result": {
                                "avatar": {"image_url": "https://pbs.twimg.com/b.jpg"},
                                "core": {"name": "linn yugio", "screen_name": "89_linn28155"},
                            }
                        }
                    },
                    "details": {
                        "full_text": "虚拟卡是吧，代充是吧",
                        "created_at_ms": 1794058300000,
                    },
                    "counts": {"favorite_count": 5, "reply_count": 1, "retweet_count": 0},
                },
            },
        }

        # 模拟 RSC：TimelineTweet 与 result 同级出现，JSON 被转义后塞进 script
        def block(t):
            inner = json.dumps(t["tweet_results"]["result"], ensure_ascii=False)
            return (
                '{"__typename":"TimelineTweet","tweet_results":{"id":"VHdlZXRSZXN1bHRzOjExMQ==",'
                '"rest_id":"' + t["tweet_results"]["rest_id"] + '","result":' + inner + "}}"
            )

        payload = (block(tweet) + "," + block(reply)).replace('"', '\\"')
        html = f'<script>$R[39]={{"kind":1,key:"x{payload}"}};</script>'

        detail = x.parse_tweet_html(html, "111")
        self.assertEqual(detail.id, "111")
        self.assertEqual(detail.author, "比特HODL")
        self.assertEqual(detail.screen_name, "btcup99")
        self.assertEqual(detail.text, "主推文内容")
        self.assertEqual(detail.favorite_count, 95)
        self.assertEqual(detail.reply_count, 18)
        self.assertEqual(len(detail.images), 1)
        self.assertEqual(len(detail.replies), 1)
        self.assertEqual(detail.replies[0].author, "linn yugio")
        self.assertEqual(detail.replies[0].text, "虚拟卡是吧，代充是吧")
        self.assertEqual(detail.replies[0].like_count, "5")

    def test_x_url_extraction(self):
        x = importlib.import_module("_kuku_test.services.x")
        link = "https://x.com/btcup99/status/2118994048073789634"
        self.assertEqual(x.extract_tweet_url(f"看看这个 {link} 很好"), link)
        self.assertEqual(x.extract_tweet_url(f"{link}。"), link)
        self.assertEqual(
            x.extract_tweet_url("https://twitter.com/foo/status/123"),
            "https://twitter.com/foo/status/123",
        )
        self.assertEqual(x.extract_tweet_url("没有链接"), "")
        self.assertEqual(x.parse_tweet_id(link), "2118994048073789634")

    async def test_x_command_reads_url_from_full_message(self):
        x_cmd = importlib.import_module("_kuku_test.commands.x")
        share = "这个推文不错 https://x.com/btcup99/status/2118994048073789634 分享自X"
        event = types.SimpleNamespace(
            message_str=f"/x {share}",
            plain_result=lambda text: text,
            chain_result=lambda chain: chain,
            get_self_id=lambda: "10000",
        )
        with patch.object(
            x_cmd.XService, "detail", new_callable=AsyncMock, side_effect=RuntimeError("stop")
        ) as get_detail:
            results = [item async for item in x_cmd.x(event, "这个推文不错")]
        get_detail.assert_awaited_once_with("https://x.com/btcup99/status/2118994048073789634")
        self.assertTrue(any(isinstance(r, str) and "stop" in r for r in results))

    def test_comment_avatars_and_stylish_names(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        post_card = importlib.import_module("_kuku_test.rendering.post_card")
        from PIL import Image, ImageFont

        nodeseek = cards.parse_nodeseek_comments(
            """
            <div class="comment-container"><ul class="comments">
              <li class="content-item">
                <div class="avatar-wrapper"><img src="/avatar/60087.png"></div>
                <a class="author-name">alice</a>
                <time title="2026-11-06 19:44:49"></time>
                <a class="floor-link">#1</a>
                <article class="post-content"><p>hi</p></article>
              </li>
            </ul></div>
            """
        )
        self.assertEqual(nodeseek[0].avatar_url, "https://www.nodeseek.com/avatar/60087.png")

        linuxdo = cards.parse_linuxdo_comments(
            {
                "details": {"created_by": {"username": "owner"}},
                "post_stream": {
                    "posts": [
                        {"post_number": 1, "username": "owner", "cooked": "<p>t</p>"},
                        {
                            "post_number": 2,
                            "username": "chowhound",
                            "name": "𝐾𝑂𝑇𝐸𝐺𝐴𝑊𝐴 𝐶𝐻𝐼𝑆𝐴",
                            "cooked": "<p>reply</p>",
                            "avatar_template": "/user_avatar/linux.do/chowhound/{size}/1.png",
                        },
                    ]
                },
            }
        )
        # 花体名渲染成方框，退回 ASCII 用户名
        self.assertEqual(linuxdo[0].author, "chowhound")
        self.assertEqual(
            linuxdo[0].avatar_url,
            "https://linux.do/user_avatar/linux.do/chowhound/120/1.png",
        )

        fonts = post_card.Fonts(
            1,
            lambda size, bold=False: ImageFont.load_default(),
            lambda size: ImageFont.load_default(),
        )
        circle = post_card.make_avatar(
            post_card.Author("alice", avatar=Image.new("RGBA", (100, 100), (255, 0, 0, 255))),
            38,
            fonts,
        )
        self.assertEqual(circle.size, (38, 38))
        self.assertEqual(circle.getpixel((0, 0))[3], 0)  # 四角透明，圆形裁切生效

    def test_heybox_html_blocks_become_plain_text(self):
        heybox = importlib.import_module("_kuku_test.services.heybox")
        raw = json.dumps(
            [
                {
                    "type": "html",
                    "text": "<p>第一段</p><p>第二段</p><img src='https://cdn.max-c.com/a.png'>",
                },
                {"type": "img", "url": "https://cdn.max-c.com/b.png"},
            ]
        )
        text, images, videos = heybox._parse_text_blocks(raw)
        self.assertNotIn("<p>", text)
        self.assertIn("第一段", text)
        self.assertIn("第二段", text)
        self.assertEqual(videos, [])
        self.assertIn("https://cdn.max-c.com/a.png", images)
        self.assertIn("https://cdn.max-c.com/b.png", images)

    def test_heybox_signature_matches_web_client(self):
        heybox = importlib.import_module("_kuku_test.services.heybox")
        # 抓包得到的真实签名：hkey=IVXDY85 _time=1793965871 nonce=00BD...
        self.assertEqual(
            heybox._hkey(heybox._TREE_PATH, 1793965871, "00BD1789EB9018C337706ADB41F0CC6E"),
            "IVXDY85",
        )

    def test_json_segments_accept_objects_and_skip_arrays(self):
        json_type = type("Json", (), {})
        segment = json_type()
        segment.data = "[1, 2]"
        raw = {"message": [{"type": "json", "data": {"data": '{"meta": {"news": {}}}'}}]}
        event = types.SimpleNamespace(
            get_messages=lambda: [segment], message_obj=types.SimpleNamespace(raw_message=raw)
        )
        self.assertEqual(helpers.find_json_segment(event), {"meta": {"news": {}}})
        segment.data = {"data": '{"meta": {}}'}
        self.assertEqual(helpers.find_json_segment(event), {"meta": {}})

    async def check_download(self, responses, expected=None, error=False):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "video.mp4"
            get = AsyncMock(side_effect=responses)
            with patch.object(downloads, "http_client", types.SimpleNamespace(get=get)):
                if error:
                    with self.assertRaises(RuntimeError):
                        await downloads.segments_download(target, "https://example.com/video")
                    self.assertFalse(target.exists())
                else:
                    await downloads.segments_download(target, "https://example.com/video")
                    self.assertEqual(target.read_bytes(), expected)
            return get

    @staticmethod
    def response(status, content, content_range=None):
        headers = {"Content-Range": content_range} if content_range else {}
        return httpx.Response(
            status,
            content=content,
            headers=headers,
            request=httpx.Request("GET", "https://example.com"),
        )

    async def test_download_uses_returned_range(self):
        get = await self.check_download(
            [
                self.response(206, b"abc", "bytes 0-2/6"),
                self.response(206, b"def", "bytes 3-5/6"),
            ],
            b"abcdef",
        )
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["Range"], "bytes=3-4000002")

    async def test_download_full_response_replaces_partial_file(self):
        await self.check_download(
            [self.response(206, b"abc", "bytes 0-2/6"), self.response(200, b"abcdef")], b"abcdef"
        )

    async def test_download_rejects_invalid_range_and_cleans_up(self):
        for value in (None, "bytes 1-3/6", "bytes 0-3/6", "bytes 0-2/2"):
            await self.check_download([self.response(206, b"abc", value)], error=True)

    async def test_rate_rejects_malformed_amounts_without_network(self):
        event = types.SimpleNamespace(plain_result=lambda text: text)
        for amount in ("..USD", "1.2.3USD", "0USD", "9" * 400 + "USD"):
            with patch.object(
                main.utilities.UtilityService, "rate_visa", new_callable=AsyncMock
            ) as rate:
                results = [x async for x in main.utilities.rate(event, amount, "to", "CNY")]
                self.assertEqual(len(results), 1)
                rate.assert_not_called()

    async def test_visa_rate_uses_utc_date_and_retries_previous_day(self):
        """Visa 按 UTC 当天校验日期；本地时区偏东时 datetime.now() 会超前一天返回 400。"""
        service = main.utilities.UtilityService
        payload = {
            "fromCurrency": "USD",
            "toCurrency": "CNY",
            "fromAmount": "20",
            "fxRateWithAdditionalFee": "6.6",
            "toAmountWithAdditionalFee": "132",
        }

        class Response:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self._body = body

            def json(self):
                return self._body

        class Session:
            def __init__(self, responses):
                self.responses = list(responses)
                self.dates = []

            def get(self, url, params=None, timeout=None):
                self.dates.append(params["utcConvertedDate"])
                return self.responses.pop(0)

        utc_today = datetime.now(timezone.utc).date()
        expected = f"{utc_today.month:02d}/{utc_today.day:02d}/{utc_today.year}"
        session = Session([Response(200, {"originalValues": payload})])
        self.assertEqual(service._fetch_visa_rate(session, "USD", "CNY", 20), payload)
        self.assertEqual(session.dates, [expected])

        session = Session([Response(400, None), Response(200, {"originalValues": payload})])
        self.assertEqual(service._fetch_visa_rate(session, "USD", "CNY", 20), payload)
        yesterday = utc_today - timedelta(days=1)
        self.assertEqual(
            session.dates,
            [expected, f"{yesterday.month:02d}/{yesterday.day:02d}/{yesterday.year}"],
        )

        # 非日期错误不重试，直接失败。
        session = Session([Response(500, None)])
        with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
            service._fetch_visa_rate(session, "USD", "CNY", 20)
        self.assertEqual(len(session.dates), 1)

        # 金额过小时接口 200 但只有 {"status":"success"}。
        session = Session([Response(200, {"status": "success"})])
        with self.assertRaisesRegex(RuntimeError, "金额可能过小"):
            service._fetch_visa_rate(session, "USD", "CNY", 0.00001)

    async def test_visa_rate_amount_avoids_scientific_notation(self):
        service = main.utilities.UtilityService
        self.assertEqual(service._format_visa_amount(20), "20")
        self.assertEqual(service._format_visa_amount(20.5), "20.5")
        self.assertEqual(service._format_visa_amount(1e-7), "0.0000001")
        self.assertEqual(service._format_visa_amount(1e20), "100000000000000000000")

    async def test_rate_command_reports_failure_instead_of_raising(self):
        event = types.SimpleNamespace(plain_result=lambda text: text)
        with patch.object(
            main.utilities.UtilityService,
            "rate_visa",
            new_callable=AsyncMock,
            side_effect=RuntimeError("Visa 汇率接口 HTTP 500"),
        ):
            results = [x async for x in main.utilities.rate(event, "20USD", "to", "CNY")]
        self.assertEqual(results, ["Visa 汇率查询失败：Visa 汇率接口 HTTP 500"])

    async def test_mastercard_rate_uses_utc_date_and_retries_unpublished_day(self):
        """Mastercard 未来日期返回 401，当天汇率未发布时回退一天。"""
        service = main.utilities.UtilityService
        payload = {
            "conversionRate": "6.6736000",
            "crdhldBillAmt": "133.4720000",
            "crdhldBillCurr": "CNY",
            "fxDate": "2026-11-10",
            "transAmt": "20.00",
            "transCurr": "USD",
        }

        class Response:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self._body = body

            def json(self):
                return self._body

        class Session:
            def __init__(self, responses):
                self.responses = list(responses)
                self.params = []

            def get(self, url, params=None, timeout=None):
                self.params.append(dict(params))
                return self.responses.pop(0)

        utc_today = datetime.now(timezone.utc).date()
        session = Session([Response(200, {"data": payload})])
        self.assertEqual(service._fetch_mc_rate(session, "USD", "CNY", 20), payload)
        sent = session.params[0]
        self.assertEqual(sent["exchange_date"], utc_today.isoformat())
        self.assertEqual(sent["transaction_amount"], "20.00")
        self.assertEqual(sent["transaction_currency"], "USD")
        self.assertEqual(sent["cardholder_billing_currency"], "CNY")
        self.assertEqual(sent["bank_fee"], "0")

        session = Session([Response(401, None), Response(200, {"data": payload})])
        self.assertEqual(service._fetch_mc_rate(session, "USD", "CNY", 20), payload)
        yesterday = utc_today - timedelta(days=1)
        self.assertEqual(
            [p["exchange_date"] for p in session.params],
            [utc_today.isoformat(), yesterday.isoformat()],
        )

        # 其它错误直接失败，并带上接口的 errorMessage。
        session = Session(
            [Response(400, {"data": {"errorMessage": "Transaction Currency is invalid"}})]
        )
        with self.assertRaisesRegex(RuntimeError, "Transaction Currency is invalid"):
            service._fetch_mc_rate(session, "USD", "CNY", 20)
        self.assertEqual(len(session.params), 1)

    async def test_mastercard_amount_bounds_and_precision(self):
        service = main.utilities.UtilityService
        self.assertEqual(service._format_mc_amount(20), "20.00")
        self.assertEqual(service._format_mc_amount(20.126), "20.13")
        self.assertEqual(service._format_mc_amount(999999999.99), "999999999.99")
        for amount in (0, 0.001, 1e9):
            with self.assertRaises(RuntimeError):
                service._format_mc_amount(amount)

    async def test_rate_command_selects_provider_by_last_argument(self):
        event = types.SimpleNamespace(plain_result=lambda text: text)
        visa = main.utilities.Rate("USD", "6.675417604", "CNY", "20", "133.508352")
        mc = main.utilities.Rate("USD", "6.6736", "CNY", "20.00", "133.472")
        cases = [
            ((), "rate_visa", visa, "1USD = 6.675417604CNY\n\n20USD = 133.508352CNY"),
            (("v",), "rate_visa", visa, "1USD = 6.675417604CNY\n\n20USD = 133.508352CNY"),
            (("V",), "rate_visa", visa, "1USD = 6.675417604CNY\n\n20USD = 133.508352CNY"),
            (("m",), "rate_mastercard", mc, "1USD = 6.6736CNY\n\n20.00USD = 133.472CNY"),
            (("M",), "rate_mastercard", mc, "1USD = 6.6736CNY\n\n20.00USD = 133.472CNY"),
        ]
        for extra, method, result, expected in cases:
            with (
                patch.object(
                    main.utilities.UtilityService,
                    "rate_visa",
                    new_callable=AsyncMock,
                    return_value=visa,
                ) as visa_call,
                patch.object(
                    main.utilities.UtilityService,
                    "rate_mastercard",
                    new_callable=AsyncMock,
                    return_value=mc,
                ) as mc_call,
            ):
                results = [
                    x async for x in main.utilities.rate(event, "20USD", "to", "CNY", *extra)
                ]
            self.assertEqual(results, [expected], extra)
            called, other = (visa_call, mc_call) if method == "rate_visa" else (mc_call, visa_call)
            called.assert_awaited_once_with("USD", "CNY", 20.0)
            other.assert_not_called()

        # 未知 provider 不发起请求，直接给用法。
        with (
            patch.object(
                main.utilities.UtilityService, "rate_visa", new_callable=AsyncMock
            ) as visa_call,
            patch.object(
                main.utilities.UtilityService, "rate_mastercard", new_callable=AsyncMock
            ) as mc_call,
        ):
            results = [x async for x in main.utilities.rate(event, "20USD", "to", "CNY", "x")]
        self.assertEqual(len(results), 1)
        self.assertIn("用法", results[0])
        visa_call.assert_not_called()
        mc_call.assert_not_called()

    async def test_rate_command_reports_mastercard_failure(self):
        event = types.SimpleNamespace(plain_result=lambda text: text)
        with patch.object(
            main.utilities.UtilityService,
            "rate_mastercard",
            new_callable=AsyncMock,
            side_effect=RuntimeError("不支持的货币：ZZZ"),
        ):
            results = [x async for x in main.utilities.rate(event, "20USD", "to", "ZZZ", "m")]
        self.assertEqual(results, ["Mastercard 汇率查询失败：不支持的货币：ZZZ"])

    async def test_media_tools_register_prompt_schema_and_delegate(self):
        plugin = main.Main(object(), {})
        for name in ("generate_image", "generate_video"):
            fn = getattr(main.Main, name)
            self.assertEqual(fn.registration[:2], ("tool", f"kuku_{name}"))
            params = docstring_parser.parse(fn.__doc__).params
            self.assertEqual([(p.arg_name, p.type_name) for p in params], [("prompt", "string")])
            prompt = "a cat\non a roof"
            event = object()
            with patch.object(
                main.media, name, new_callable=AsyncMock, return_value="sent"
            ) as call:
                self.assertEqual(await fn(plugin, event, prompt), "sent")
                call.assert_awaited_once_with(event, prompt)

    @staticmethod
    def media_event(messages=()):
        return types.SimpleNamespace(
            message_str="请帮我画图",
            get_messages=lambda: list(messages),
            send=AsyncMock(),
            plain_result=lambda text: text,
            chain_result=lambda chain: chain,
        )

    async def test_image_tool_sends_image_and_preserves_model_prompt(self):
        config.set_config({"openai_api_key": "test"})
        event = self.media_event()
        with (
            patch.object(main.media, "extract_images", return_value=[]),
            patch.object(
                main.media.ImageService, "image", new_callable=AsyncMock, return_value="b64"
            ) as generate,
            patch.object(
                main.media.Comp,
                "Image",
                types.SimpleNamespace(fromBase64=lambda b: ("image", b)),
                create=True,
            ),
        ):
            result = await main.media.generate_image(event, "a cat\non a roof")
        generate.assert_awaited_once_with("a cat\non a roof", None)
        self.assertEqual(event.send.await_args_list[-1].args[0], [("image", "b64")])
        self.assertIn("已生成并发送", result)

    async def test_image_tool_converts_attached_reference(self):
        config.set_config({"openai_api_key": "test"})
        reference = types.SimpleNamespace(
            convert_to_base64=AsyncMock(return_value=base64.b64encode(b"reference").decode())
        )
        with (
            patch.object(main.media, "extract_images", return_value=[reference]),
            patch.object(
                main.media.ImageService, "image", new_callable=AsyncMock, return_value="b64"
            ) as generate,
            patch.object(
                main.media.Comp, "Image", types.SimpleNamespace(fromBase64=lambda b: b), create=True
            ),
        ):
            await main.media.generate_image(self.media_event(), "改成水彩画")
        generate.assert_awaited_once_with("改成水彩画", b"reference")

    async def test_media_tools_require_config_and_nonempty_prompt(self):
        for name in ("generate_image", "generate_video"):
            event = self.media_event()
            call = getattr(main.media, name)
            self.assertIn("缺少", await call(event, " "))
            self.assertIn("未配置", await call(event, "a cat"))
            event.send.assert_not_awaited()

    async def test_image_tool_rejects_multiple_references(self):
        config.set_config({"openai_api_key": "test"})
        event = self.media_event()
        with patch.object(main.media, "extract_images", return_value=[object(), object()]):
            self.assertIn("一张参考图", await main.media.generate_image(event, "a cat"))
        event.send.assert_not_awaited()

    async def test_image_failure_is_not_reported_as_success(self):
        config.set_config({"openai_api_key": "test"})
        with (
            patch.object(main.media, "extract_images", return_value=[]),
            patch.object(
                main.media.ImageService,
                "image",
                new_callable=AsyncMock,
                side_effect=RuntimeError("private-key"),
            ),
            self.assertLogs(level="ERROR"),
        ):
            result = await main.media.generate_image(self.media_event(), "a cat")
        self.assertIn("失败", result)
        self.assertNotIn("private-key", result)
        self.assertNotIn("已生成", result)

    async def test_busy_tools_do_not_queue_or_submit_tasks(self):
        config.set_config({"openai_api_key": "test"})
        for name, lock in (
            ("generate_image", main.media._image_lock),
            ("generate_video", main.media._video_lock),
        ):
            await lock.acquire()
            try:
                with patch.object(main.media, "extract_images", return_value=[]):
                    self.assertIn(
                        "正在处理", await getattr(main.media, name)(self.media_event(), "a cat")
                    )
            finally:
                lock.release()

    async def test_cancelled_image_releases_lock(self):
        config.set_config({"openai_api_key": "test"})
        with (
            patch.object(main.media, "extract_images", return_value=[]),
            patch.object(
                main.media.ImageService,
                "image",
                new_callable=AsyncMock,
                side_effect=asyncio.CancelledError,
            ),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.media.generate_image(self.media_event(), "a cat")
        self.assertFalse(main.media._image_lock.locked())

    async def test_video_file_is_sent_and_cleaned(self):
        config.set_config({"openai_api_key": "test"})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "video.mp4"
            for error in (None, RuntimeError("send failed"), asyncio.CancelledError()):
                output.write_bytes(b"video")
                with (
                    patch.object(
                        main.media.VideoService,
                        "video",
                        new_callable=AsyncMock,
                        return_value=output,
                    ),
                    patch.object(
                        main.media, "send_video_or_file", new_callable=AsyncMock, side_effect=error
                    ) as send,
                ):
                    event = self.media_event()
                    if isinstance(error, asyncio.CancelledError):
                        with self.assertRaises(asyncio.CancelledError):
                            await main.media.generate_video(event, "a cat running")
                    elif error:
                        with self.assertLogs(level="ERROR"):
                            self.assertIn(
                                "失败", await main.media.generate_video(event, "a cat running")
                            )
                    else:
                        self.assertIn(
                            "已生成并发送", await main.media.generate_video(event, "a cat running")
                        )
                    send.assert_awaited_once_with(event, output)
                self.assertFalse(output.exists())

    async def test_video_public_url_is_sent(self):
        config.set_config({"openai_api_key": "test"})
        with (
            patch.object(
                main.media.VideoService,
                "video",
                new_callable=AsyncMock,
                return_value="https://example.com/video.mp4",
            ),
            patch.object(
                main.media.Comp,
                "Video",
                types.SimpleNamespace(fromURL=lambda url: ("video", url)),
                create=True,
            ),
        ):
            event = self.media_event()
            self.assertIn("已生成并发送", await main.media.generate_video(event, "a cat"))
        self.assertEqual(
            event.send.await_args_list[-1].args[0], [("video", "https://example.com/video.mp4")]
        )

    async def test_completed_video_downloads_with_auth(self):
        config.set_config({"openai_api_key": "test", "openai_base_url": "https://example.com/v1"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")
        response = httpx.Response(
            200,
            json={"id": "123", "status": "completed"},
            request=httpx.Request("POST", "https://example.com"),
        )
        with (
            patch.object(
                grok, "http_client", types.SimpleNamespace(post=AsyncMock(return_value=response))
            ),
            patch.object(
                grok.VideoService,
                "_download_video",
                new_callable=AsyncMock,
                return_value=Path("video.mp4"),
            ) as download,
        ):
            self.assertEqual(await grok.VideoService.video("a cat"), Path("video.mp4"))
        download.assert_awaited_once_with("https://example.com/v1/videos/123/content", "test")

    async def test_video_polls_until_completed_without_resubmitting(self):
        config.set_config({"openai_api_key": "test"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")

        def response(payload):
            return httpx.Response(
                200, json=payload, request=httpx.Request("GET", "https://example.com")
            )

        post = AsyncMock(return_value=response({"id": "123", "status": "queued"}))
        get = AsyncMock(return_value=response({"id": "123", "status": "completed"}))
        with (
            patch.object(grok, "http_client", types.SimpleNamespace(post=post, get=get)),
            patch.object(grok.asyncio, "sleep", new_callable=AsyncMock),
            patch.object(
                grok.VideoService,
                "_download_video",
                new_callable=AsyncMock,
                return_value=Path("video.mp4"),
            ),
        ):
            await grok.VideoService.video("a cat")
        post.assert_awaited_once()
        get.assert_awaited_once()

    async def test_video_http_error_does_not_start_polling(self):
        config.set_config({"openai_api_key": "test"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")
        response = httpx.Response(401, request=httpx.Request("POST", "https://example.com"))
        get = AsyncMock()
        with patch.object(
            grok,
            "http_client",
            types.SimpleNamespace(post=AsyncMock(return_value=response), get=get),
        ):
            with self.assertRaises(httpx.HTTPStatusError):
                await grok.VideoService.video("a cat")
        get.assert_not_awaited()

    async def test_grok_request_id_polls_original_task_until_done(self):
        config.set_config({"openai_api_key": "test", "openai_base_url": "https://example.com/v1"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")

        def response(payload):
            return httpx.Response(
                200, json=payload, request=httpx.Request("GET", "https://example.com")
            )

        request_id = "78d1d561-4655-9c83-92b9-5b772d03cb0b"
        post = AsyncMock(return_value=response({"request_id": request_id}))
        get = AsyncMock(
            side_effect=[
                response({"status": "pending"}),
                response({"status": "done", "video": {"url": "https://example.com/result.mp4"}}),
            ]
        )
        with (
            patch.object(grok, "http_client", types.SimpleNamespace(post=post, get=get)),
            patch.object(grok.asyncio, "sleep", new_callable=AsyncMock),
        ):
            self.assertEqual(
                await grok.VideoService.video("a cat"), "https://example.com/result.mp4"
            )
        post.assert_awaited_once_with(
            "https://example.com/v1/videos",
            headers={"Authorization": "Bearer test"},
            json={"model": "grok-imagine-video", "prompt": "a cat"},
            follow_redirects=True,
        )
        self.assertEqual(get.await_count, 2)
        for call in get.await_args_list:
            self.assertEqual(call.args[0], f"https://example.com/v1/videos/{request_id}")

    async def test_native_xai_uses_generations_endpoint(self):
        config.set_config({"openai_api_key": "test", "openai_base_url": "https://api.x.ai/v1/"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")
        post = AsyncMock(
            return_value=httpx.Response(
                200,
                json={
                    "request_id": "123",
                    "status": "done",
                    "video": {"url": "https://example.com/video.mp4"},
                },
                request=httpx.Request("POST", "https://api.x.ai/v1/videos/generations"),
            )
        )
        with patch.object(grok, "http_client", types.SimpleNamespace(post=post)):
            self.assertEqual(
                await grok.VideoService.video("a cat"), "https://example.com/video.mp4"
            )
        self.assertEqual(post.await_args.args[0], "https://api.x.ai/v1/videos/generations")

    async def test_grok_expired_or_missing_result_does_not_download_content(self):
        config.set_config({"openai_api_key": "test"})
        grok = importlib.import_module("_kuku_test.services.ai.videos")
        for status in ("expired", "done", "completed"):
            response = httpx.Response(
                200,
                json={"request_id": "123", "status": status},
                request=httpx.Request("POST", "https://example.com"),
            )
            with (
                patch.object(
                    grok,
                    "http_client",
                    types.SimpleNamespace(post=AsyncMock(return_value=response)),
                ),
                patch.object(
                    grok.VideoService, "_download_video", new_callable=AsyncMock
                ) as download,
            ):
                with self.assertRaises(RuntimeError):
                    await grok.VideoService.video("a cat")
                download.assert_not_awaited()

    async def test_video_download_saves_stream_with_auth(self):
        grok = importlib.import_module("_kuku_test.services.ai.videos")
        response = self.response(200, b"video content")

        class Stream:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *args):
                pass

        from unittest.mock import Mock

        stream = Mock(return_value=Stream())
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(grok, "TMP_DIR", Path(directory)),
                patch.object(grok, "http_client", types.SimpleNamespace(stream=stream)),
            ):
                output = await grok.VideoService._download_video(
                    "https://example.com/video", "test"
                )
                self.assertEqual(output.read_bytes(), b"video content")
        stream.assert_called_once_with(
            "GET",
            "https://example.com/video",
            headers={"Authorization": "Bearer test"},
            follow_redirects=True,
        )

    async def test_video_download_cleans_partial_file_on_cancellation(self):
        grok = importlib.import_module("_kuku_test.services.ai.videos")

        class Response:
            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield b"partial"
                raise asyncio.CancelledError

        class Stream:
            async def __aenter__(self):
                return Response()

            async def __aexit__(self, *args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(grok, "TMP_DIR", Path(directory)),
                patch.object(
                    grok, "http_client", types.SimpleNamespace(stream=lambda *a, **kw: Stream())
                ),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await grok.VideoService._download_video("https://example.com/video", "test")
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_xhs_command_reads_url_from_full_message(self):
        xhs_cmd = importlib.import_module("_kuku_test.commands.xhs")
        share = (
            "claude要强制kyc了，从pro开始就需要kyc，这下有点麻... "
            "https://xhslink.cn/o/8mB55tq9ZnZ 复制文字→打开【小红书】→立即查看笔记详情。"
        )
        # AstrBot 按空格切参数，url 只会拿到第一个词
        event = types.SimpleNamespace(
            message_str=f"/xhs {share}",
            plain_result=lambda text: text,
            chain_result=lambda chain: chain,
            get_self_id=lambda: "10000",
        )
        # detail 抛错即可，只验证链接是否被正确提取并传进去
        with patch.object(
            xhs_cmd.XhsService, "detail", new_callable=AsyncMock, side_effect=RuntimeError("stop")
        ) as get_detail:
            with self.assertRaises(RuntimeError):
                [
                    x
                    async for x in xhs_cmd.xhs(
                        event, "claude要强制kyc了，从pro开始就需要kyc，这下有点麻..."
                    )
                ]
        get_detail.assert_awaited_once_with("https://xhslink.cn/o/8mB55tq9ZnZ")

    async def test_forum_commands_read_url_from_full_message(self):
        forums = importlib.import_module("_kuku_test.commands.forums")
        cases = [
            (forums.ns, "https://www.nodeseek.com/post-1034399-1", "render_nodeseek"),
            (forums.ld, "https://linux.do/t/topic/3132973/4", "render_linuxdo"),
            (forums.v2ex, "https://www.v2ex.com/t/123456", "render_v2ex"),
        ]
        for func, link, render_name in cases:
            event = types.SimpleNamespace(
                message_str=f"看看这个 {link} 很好",
                plain_result=lambda text: text,
                chain_result=lambda chain: chain,
            )
            with patch.object(
                forums, render_name, new_callable=AsyncMock, side_effect=RuntimeError("stop")
            ) as r:
                results = [x async for x in func(event, "看看这个")]
            # render 抛错时命令会 yield 一条「生成失败」文案，而不是「未找到」
            self.assertTrue(
                any(isinstance(x, str) and x.startswith("生成失败") for x in results),
                f"{render_name} 没从完整消息里取到链接",
            )
            r.assert_awaited_once_with(link)

    async def test_whois_full_returns_plain_text(self):
        event = types.SimpleNamespace(
            message_str="/whoisf example.com", plain_result=lambda text: text
        )
        with patch.object(
            main.utilities.UtilityService, "whois", new_callable=AsyncMock, return_value="raw"
        ) as whois:
            self.assertEqual([x async for x in main.utilities.whois(event, "example.com")], ["raw"])
            whois.assert_awaited_once_with("example.com", full=True)

    async def test_failed_merge_does_not_leave_cached_video(self):
        bili = importlib.import_module("_kuku_test.services.bilibili")
        info = bili._PlayInfo(
            "title", "desc", "pic", "owner", "mid", "face", "BVtest", "url", "v", "a"
        )
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)

            async def download(path, *args, **kwargs):
                path.write_bytes(b"video")

            async def merge(*args):
                (tmp / "BVtestoutput.mp4").write_bytes(b"partial")
                raise RuntimeError("merge failed")

            with (
                patch.object(bili.BilibiliService, "_tmp", tmp),
                patch.object(bili.BilibiliService, "_play_info", return_value=info),
                patch.object(bili, "segments_download", download),
                patch.object(bili, "run_ffmpeg", merge),
                patch.object(
                    bili,
                    "http_client",
                    types.SimpleNamespace(get=AsyncMock(return_value=self.response(200, b"audio"))),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "merge failed"):
                    await bili.BilibiliService.video_by_bv_id("BVtest")
            self.assertEqual(list(tmp.iterdir()), [])

    async def test_s3_upload_runs_outside_event_loop_thread(self):
        s3 = importlib.import_module("_kuku_test.utils.s3")
        loop_thread = threading.get_ident()
        threads = []
        response = types.SimpleNamespace(status_code=404)
        with (
            patch.object(s3.S3Utils, "presigned_url", return_value="url"),
            patch.object(
                s3.S3Utils,
                "put_object",
                side_effect=lambda *args: threads.append(threading.get_ident()),
            ),
            patch.object(
                s3, "http_client", types.SimpleNamespace(get=AsyncMock(return_value=response))
            ),
        ):
            self.assertEqual(await s3.S3Utils.presigned_url_with_upload("key", "path"), "url")
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], loop_thread)

    async def test_command_error_is_caught_and_stops_event_from_reaching_llm(self):
        plugin = main.Main(object(), {})
        event = types.SimpleNamespace(
            plain_result=lambda text: text,
            stop_event=Mock(),
        )

        async def boom(evt):
            raise RuntimeError("upstream 502")
            yield  # pragma: no cover

        with patch.object(main.utilities, "st", boom):
            results = [item async for item in plugin.st(event)]
        self.assertEqual(results, ["指令执行失败：upstream 502"])
        event.stop_event.assert_called_once()

    async def test_command_permissions_enforced_and_stops_event(self):
        plugin = main.Main(
            types.SimpleNamespace(
                get_config=lambda: {"platform_settings": {"unique_session": False}}
            ),
            {
                "command_permissions": {
                    "st": "admin",
                    "bv": "group_admin",
                    "dy": "shared_group_admin",
                }
            },
        )
        member_event = types.SimpleNamespace(
            is_admin=lambda: False,
            get_group_id=lambda: "10001",
            message_obj=types.SimpleNamespace(sender=types.SimpleNamespace(role="member")),
            plain_result=lambda text: text,
            stop_event=Mock(),
        )
        group_admin_event = types.SimpleNamespace(
            is_admin=lambda: False,
            get_group_id=lambda: "10001",
            message_obj=types.SimpleNamespace(sender=types.SimpleNamespace(role="admin")),
            plain_result=lambda text: text,
            stop_event=Mock(),
        )
        called = []

        async def ok_handler(evt, *args):
            called.append(args)
            yield "ok"

        with (
            patch.object(main.utilities, "st", ok_handler),
            patch.object(main.utilities, "bv", ok_handler),
            patch.object(main.utilities, "dy", ok_handler),
        ):
            self.assertEqual([x async for x in plugin.st(member_event)], ["你没有权限使用该指令"])
            self.assertEqual(
                [x async for x in plugin.bv(member_event, "BV1")], ["你没有权限使用该指令"]
            )
            self.assertEqual(
                [x async for x in plugin.dy(member_event, "url")], ["你没有权限使用该指令"]
            )
            self.assertEqual([x async for x in plugin.bv(group_admin_event, "BV1")], ["ok"])
            self.assertEqual([x async for x in plugin.dy(group_admin_event, "url")], ["ok"])
        self.assertEqual(member_event.stop_event.call_count, 3)
        self.assertEqual(group_admin_event.stop_event.call_count, 2)
        self.assertEqual(called, [("BV1",), ("url",)])

    def test_bilibili_video_cache_cleanup_removes_expired_and_excess_files(self):
        import os
        import time

        bili = importlib.import_module("_kuku_test.services.bilibili")
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            old_file = tmp / "BVoldoutput.mp4"
            old_file.write_bytes(b"old")
            expired = time.time() - 48 * 3600
            os.utime(old_file, (expired, expired))
            fresh = []
            for idx in range(4):
                p = tmp / f"BV{idx}output.mp4"
                p.write_bytes(b"x" * 10)
                os.utime(p, (time.time() - (4 - idx) * 10, time.time() - (4 - idx) * 10))
                fresh.append(p)
            with (
                patch.object(bili.BilibiliService, "_tmp", tmp),
                patch.object(bili.BilibiliService, "_VIDEO_CACHE_MAX_FILES", 2),
            ):
                bili.BilibiliService._cleanup_video_cache(keep=fresh[-1])
            self.assertFalse(old_file.exists())
            self.assertTrue(fresh[-1].exists())
            self.assertTrue(fresh[-2].exists())
            self.assertFalse(fresh[0].exists())
            self.assertFalse(fresh[1].exists())

    async def test_prefetched_images_reuse_bytes_without_redownloading(self):
        import io

        from PIL import Image

        cards = importlib.import_module("_kuku_test.services.posts")
        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "red").save(buf, format="PNG")
        raw = buf.getvalue()
        with patch.object(
            cards, "fetch_images", new_callable=AsyncMock, return_value=[None]
        ) as fetch:
            result = await cards._resolve_images(
                ["https://a.example/1.png", "https://a.example/2.png"],
                prefetched={"https://a.example/1.png": raw},
            )
        self.assertIsNotNone(result[0])
        self.assertIsNone(result[1])
        fetch.assert_awaited_once_with(["https://a.example/2.png"], referer=None)

    def test_platform_parsers_extract_stats_for_ticket_card(self):
        cards = importlib.import_module("_kuku_test.services.posts")
        xhs = importlib.import_module("_kuku_test.services.xhs")
        heybox = importlib.import_module("_kuku_test.services.heybox")

        ld_page = cards.parse_linuxdo_post(
            "https://linux.do/t/topic/99",
            {
                "title": "hello",
                "like_count": 42,
                "posts_count": 11,
                "views": 320,
                "post_stream": {"posts": [{"username": "u", "cooked": "<p>body</p>"}]},
            },
        )
        self.assertEqual(ld_page.stats, {"赞": 42, "回复": 10, "浏览": 320})
        self.assertEqual(ld_page.comment_total, 10)

        xhs_detail = xhs._detail_from_note(
            {
                "noteId": "n1",
                "title": "t",
                "desc": "d",
                "interactInfo": {
                    "likedCount": "1.2万",
                    "collectedCount": "345",
                    "commentCount": "56",
                },
            }
        )
        xhs_page = cards.card_from_xhs("https://www.xiaohongshu.com/explore/n1", xhs_detail)
        self.assertEqual(xhs_page.stats, {"点赞": 12000, "收藏": 345, "评论": 56})
        self.assertEqual(xhs_page.comment_total, 56)

        hb_detail = heybox.HeyboxDetail(
            id="h1",
            title="t",
            description="d",
            push_time="",
            username="u",
            userid="1",
            like_count=88,
            comment_count=12,
            view_count=900,
        )
        hb_page = cards.card_from_heybox("https://www.xiaoheihe.cn/app/bbs/link/h1", hb_detail)
        self.assertEqual(hb_page.stats, {"点赞": 88, "评论": 12, "浏览": 900})
        self.assertEqual(hb_page.comment_total, 12)

    async def test_unknown_slash_command_is_silently_ignored_before_llm(self):
        plugin = main.Main(object(), {})
        Plain = type("Plain", (), {"__init__": lambda self, text: setattr(self, "text", text)})
        At = type("At", (), {})

        # 1. AstrBot 剥离 wake_prefix 后 event.message_str 变成 "xxx"，但原始 message_obj.message_str 仍以 / 开头
        ev_stripped = types.SimpleNamespace(
            message_str="xxx",
            message_obj=types.SimpleNamespace(message_str="/xxx"),
            get_messages=lambda: [Plain("/xxx")],
            stop_event=Mock(),
        )
        await plugin.ignore_unknown_slash_command(ev_stripped, types.SimpleNamespace(prompt="xxx"))
        ev_stripped.stop_event.assert_called_once()

        # 2. @机器人 /quota
        ev_at_cmd = types.SimpleNamespace(
            message_str="quota",
            message_obj=types.SimpleNamespace(message_str=""),
            get_messages=lambda: [At(), Plain(" /quota")],
            stop_event=Mock(),
        )
        await plugin.ignore_unknown_slash_command(ev_at_cmd, types.SimpleNamespace(prompt="quota"))
        ev_at_cmd.stop_event.assert_called_once()

        # 3. 正常对话（私聊或 @机器人）不拦截
        ev_normal = types.SimpleNamespace(
            message_str="你好",
            message_obj=types.SimpleNamespace(message_str="你好"),
            get_messages=lambda: [At(), Plain(" 你好")],
            stop_event=Mock(),
        )
        await plugin.ignore_unknown_slash_command(ev_normal, types.SimpleNamespace(prompt="你好"))
        ev_normal.stop_event.assert_not_called()

        # 4. 后台关闭开关时不拦截
        plugin_off = main.Main(object(), {"ignore_unknown_slash_command": False})
        ev_disabled = types.SimpleNamespace(
            message_str="/xxx",
            message_obj=types.SimpleNamespace(message_str="/xxx"),
            get_messages=lambda: [Plain("/xxx")],
            stop_event=Mock(),
        )
        await plugin_off.ignore_unknown_slash_command(
            ev_disabled, types.SimpleNamespace(prompt="/xxx")
        )
        ev_disabled.stop_event.assert_not_called()


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        DATA.cleanup()
