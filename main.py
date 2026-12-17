"""AstrBot 插件入口：注册指令、统一权限校验与错误拦截，并把请求交给各业务模块。"""

from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .commands import forums, heybox, mini_app, utilities, x, xhs, ygo
from .tools import media
from .utils.config import get_config, set_config
from .utils.http_client import http_client
from .utils.messages import is_slash_command_message
from .utils.paths import ensure_data_dirs
from .utils.permissions import has_command_permission


def _stop_event(event: AstrMessageEvent) -> None:
    """终止事件传播，确保指令执行后（含权限拒绝或异常报错）不会再交给 LLM。"""
    stop = getattr(event, "stop_event", None)
    if callable(stop):
        stop()


@register("astrbot_plugin_kuku", "kuku", "多平台内容解析与实用工具", "1.0.0")
class Main(Star):
    """配置和资源生命周期由入口管理，业务函数不依赖插件实例。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        set_config(dict(self.config))

    async def initialize(self) -> None:
        ensure_data_dirs()
        logger.info("astrbot_plugin_kuku 初始化完成")

    async def terminate(self) -> None:
        try:
            await http_client.aclose()
        finally:
            set_config(None)
        logger.info("astrbot_plugin_kuku 已卸载")

    async def _run_command(self, cmd_name: str, event: AstrMessageEvent, handler, *args):
        if not has_command_permission(event, cmd_name, self.context):
            yield event.plain_result("你没有权限使用该指令")
            _stop_event(event)
            return
        try:
            async for result in handler(event, *args):
                yield result
        except Exception as exc:
            logger.warning(f"command /{cmd_name} failed: {exc}")
            yield event.plain_result(f"指令执行失败：{exc}")
        finally:
            _stop_event(event)

    @filter.on_llm_request()
    async def ignore_unknown_slash_command(self, event: AstrMessageEvent, req: Any):
        """未命中任何指令但以 / 开头的消息直接静默拦截，不交给 LLM。"""
        if not get_config("ignore_unknown_slash_command", True):
            return
        if is_slash_command_message(event, req):
            _stop_event(event)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def check_mini_app(self, event: AstrMessageEvent):
        "检测小程序分享并吐槽 + 提取真实链接"
        async for result in mini_app.check_mini_app(event):
            yield result

    @filter.command("xhh", alias={"heybox"})
    async def xhh(self, event: AstrMessageEvent, url: str):
        "小黑盒帖子解析。用法: xhh https://www.xiaoheihe.cn/app/bbs/link/..."
        async for result in self._run_command("xhh", event, heybox.xhh, url):
            yield result

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def check_heybox_card(self, event: AstrMessageEvent):
        "自动识别小黑盒卡片或链接"
        async for result in heybox.check_heybox_card(event):
            yield result

    @filter.llm_tool(name="kuku_generate_image")
    async def generate_image(self, event: AstrMessageEvent, prompt: str) -> str:
        """当用户要求画图、生成图片或修改当前消息附带的图片时调用。

        当前消息附带一张图片时自动用作改图参考；不读取历史图片。
        仅讨论绘画方法、询问是否能画图时不要调用。工具会直接发送图片，
        成功后无需再次发送；失败时不要自动重试，向用户说明结果。

        Args:
            prompt(string): 根据用户需求整理的完整绘画或改图描述，保留主体、风格和细节。
        """
        return await media.generate_image(event, prompt)

    @filter.llm_tool(name="kuku_generate_video")
    async def generate_video(self, event: AstrMessageEvent, prompt: str) -> str:
        """当用户明确要求生成视频、动画或动态短片时调用，只支持文字生成视频。

        需要提供主体、场景和动作描述。仅查询、下载已有视频或询问生成方法时不要调用。
        工具会等待生成完成并直接发送视频；不要重复提交相同任务。
        失败时不要自动重试，向用户说明结果。

        Args:
            prompt(string): 根据用户需求整理的完整视频描述，包含场景、主体、动作和镜头要求。
        """
        return await media.generate_video(event, prompt)

    @filter.command("st")
    async def st(self, event: AstrMessageEvent):
        "随机涩图"
        async for result in self._run_command("st", event, utilities.st):
            yield result

    @filter.command("bv")
    async def bv(self, event: AstrMessageEvent, param: str):
        "根据 BV 号/链接发送 B 站视频。用法: bv BV1xx / bv https://..."
        async for result in self._run_command("bv", event, utilities.bv, param):
            yield result

    @filter.command("dy")
    async def dy(self, event: AstrMessageEvent, link: str):
        "抖音视频下载。用法: dy https://v.douyin.com/xxx"
        async for result in self._run_command("dy", event, utilities.dy, link):
            yield result

    @filter.command("epic")
    async def epic(self, event: AstrMessageEvent):
        "Epic 免费游戏"
        async for result in self._run_command("epic", event, utilities.epic):
            yield result

    @filter.command("rate")
    async def rate(
        self, event: AstrMessageEvent, amount: str, to: str, currency: str, provider: str = "v"
    ):
        "Visa / Mastercard 汇率。用法: rate 20USD to CNY [v|m]"
        async for result in self._run_command(
            "rate", event, utilities.rate, amount, to, currency, provider
        ):
            yield result

    @filter.command("my")
    async def my(self, event: AstrMessageEvent):
        "摸鱼日历"
        async for result in self._run_command("my", event, utilities.my):
            yield result

    @filter.command("world")
    async def world(self, event: AstrMessageEvent):
        "每日早报图片"
        async for result in self._run_command("world", event, utilities.world):
            yield result

    @filter.command("bin")
    async def bin_cmd(self, event: AstrMessageEvent, bin_code: str):
        "银行卡 BIN 查询。用法: bin 622202"
        async for result in self._run_command("bin", event, utilities.bin_cmd, bin_code):
            yield result

    @filter.command("bgp")
    async def bgp(self, event: AstrMessageEvent, keyword: str):
        "BGP 路径图查询。用法: bgp AS15169"
        async for result in self._run_command("bgp", event, utilities.bgp, keyword):
            yield result

    @filter.command("icp", alias={"备案"})
    async def icp(self, event: AstrMessageEvent, keyword: str):
        "ICP 备案查询。用法: icp qq.com / 备案 粤B2-20090059"
        async for result in self._run_command("icp", event, utilities.icp, keyword):
            yield result

    @filter.command("whois", alias={"whoisf"})
    async def whois(self, event: AstrMessageEvent, domain: str):
        "Whois 查询。用法: whois example.com / whoisf example.com"
        async for result in self._run_command("whois", event, utilities.whois, domain):
            yield result

    @filter.command("xhs")
    async def xhs(self, event: AstrMessageEvent, url: str):
        "小红书解析。用法: xhs https://..."
        async for result in self._run_command("xhs", event, xhs.xhs, url):
            yield result

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def check_xhs_card(self, event: AstrMessageEvent):
        "自动识别小红书卡片"
        async for result in xhs.check_xhs_card(event):
            yield result

    @filter.command("ygo")
    async def ygo(self, event: AstrMessageEvent, name: str):
        "游戏王查卡。用法: ygo 青眼白龙"
        async for result in self._run_command("ygo", event, ygo.ygo, name):
            yield result

    @filter.command("x", alias={"twitter"})
    async def x(self, event: AstrMessageEvent, url: str):
        "X / Twitter 推文解析。用法: x https://x.com/.../status/..."
        async for result in self._run_command("x", event, x.x, url):
            yield result

    @filter.command("ns")
    async def ns(self, event: AstrMessageEvent, url: str):
        "NodeSeek 帖子截图"
        async for result in self._run_command("ns", event, forums.ns, url):
            yield result

    @filter.command("ld")
    async def ld(self, event: AstrMessageEvent, url: str):
        "Linux.do 帖子截图"
        async for result in self._run_command("ld", event, forums.ld, url):
            yield result

    @filter.command("v2ex")
    async def v2ex(self, event: AstrMessageEvent, url: str):
        "V2EX 帖子截图"
        async for result in self._run_command("v2ex", event, forums.v2ex, url):
            yield result
