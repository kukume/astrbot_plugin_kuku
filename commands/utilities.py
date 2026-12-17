from __future__ import annotations

import math
import re
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..services.bilibili import BilibiliService
from ..services.epic import EpicService
from ..services.utilities import Rate, UtilityService
from ..utils.http_client import http_client
from ..utils.messages import send_video_lock, send_video_or_file


async def st(event: AstrMessageEvent):
    """随机涩图"""
    response = await http_client.get("https://api.lolicon.app/setu/v2", follow_redirects=True)
    response.raise_for_status()
    data = response.json()
    if not data.get("data"):
        yield event.plain_result("暂时没有可用图片，请稍后再试")
        return
    url = data["data"][0]["urls"]["original"]
    yield event.image_result(url)


async def bv(event: AstrMessageEvent, param: str):
    """根据 BV 号/链接发送 B 站视频。用法: bv BV1xx / bv https://..."""
    param = (param or "").strip()
    if not param:
        yield event.plain_result("请提供 BV 号或链接")
        return
    if send_video_lock.locked():
        yield event.plain_result("当前视频下载任务较多，正在排队中…")
    async with send_video_lock:
        yield event.plain_result("发送视频中，请稍候…")
        video = await BilibiliService.video_by_bv_id(param)
        yield event.chain_result(
            [
                Comp.Image.fromURL(video.pic),
                Comp.Plain(f"{video.title}\n{video.desc}"),
            ]
        )
        await send_video_or_file(event, video.file, video.file.name)


async def dy(event: AstrMessageEvent, link: str):
    """抖音视频下载。用法: dy https://v.douyin.com/xxx"""
    # 分享文案里链接通常不在第一个词，优先从整条消息里找。
    param = (getattr(event, "message_str", "") or "").strip() or (link or "").strip()
    if not param:
        yield event.plain_result("请提供抖音链接")
        return
    if send_video_lock.locked():
        yield event.plain_result("当前视频下载任务较多，正在排队中…")
    async with send_video_lock:
        yield event.plain_result("发送视频中，请稍等...")
        file_path: Path | None = None
        try:
            file_path = await UtilityService.dy(param)
            await send_video_or_file(event, file_path, file_path.name)
        except Exception as exc:
            yield event.plain_result(f"抖音视频获取失败：{exc}")
        finally:
            if file_path and file_path.exists():
                file_path.unlink(missing_ok=True)


async def epic(event: AstrMessageEvent):
    """Epic 免费游戏"""
    games = await EpicService.epic()
    if not games:
        yield event.plain_result("当前没有可领取的免费游戏")
        return
    for game in games:
        yield event.chain_result(
            [
                Comp.Image.fromURL(game.image_url),
                Comp.Plain(game.text()),
            ]
        )


_RATE_USAGE = "用法: rate 20USD to CNY [v|m]（v=Visa，m=Mastercard，默认 Visa）"
_RATE_PROVIDERS = {
    "v": ("visa", "Visa"),
    "m": ("mastercard", "Mastercard"),
}


def _parse_rate_args(
    amount: str, to: str, currency: str, provider: str
) -> tuple[str, str, float, str] | str:
    """解析 `20USD to CNY [v|m]`；不合法时返回提示文案。"""
    if to.lower() != "to":
        return _RATE_USAGE
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?|\.[0-9]+)([A-Za-z]{3})", amount)
    if not m or not re.fullmatch(r"[A-Za-z]{3}", currency):
        return _RATE_USAGE
    key = (provider or "v").strip().lower()
    if key not in _RATE_PROVIDERS:
        return _RATE_USAGE
    amt = float(m.group(1))
    if not math.isfinite(amt) or amt <= 0:
        return "金额必须是大于 0 的有限数字"
    return m.group(2).upper(), currency.upper(), amt, key


def _format_rate(result: Rate) -> str:
    return (
        f"1{result.trans_curr} = {result.conversion_rate}{result.crdhld_bill_curr}\n\n"
        f"{result.trans_amt}{result.trans_curr} = {result.crdhld_bill_amt}{result.crdhld_bill_curr}"
    )


async def rate(event: AstrMessageEvent, amount: str, to: str, currency: str, provider: str = "v"):
    """Visa / Mastercard 汇率。用法: rate 20USD to CNY [v|m]"""
    parsed = _parse_rate_args(amount, to, currency, provider)
    if isinstance(parsed, str):
        yield event.plain_result(parsed)
        return
    from_curr, to_curr, amt, key = parsed
    label, display = _RATE_PROVIDERS[key]
    fetch = UtilityService.rate_visa if key == "v" else UtilityService.rate_mastercard
    try:
        result = await fetch(from_curr, to_curr, amt)
    except Exception as exc:
        logger.warning(f"{label} rate failed: {exc}")
        yield event.plain_result(f"{display} 汇率查询失败：{exc}")
        return
    yield event.plain_result(_format_rate(result))


async def my(event: AstrMessageEvent):
    """摸鱼日历"""
    url = await UtilityService.fishing()
    yield event.image_result(url)


async def world(event: AstrMessageEvent):
    """每日早报图片"""
    url = await UtilityService.watch_world()
    yield event.image_result(url)


async def bin_cmd(event: AstrMessageEvent, bin_code: str):
    """银行卡 BIN 查询。用法: bin 622202"""
    result = await UtilityService.bin(bin_code)
    text = (
        f"🔢卡头：{result.number}\n"
        f"💳品牌：{result.scheme}\n"
        f"🔖类型：{result.type}\n"
        f"💹等级：{result.level}\n\n"
        f"🗺地区：{result.region}\n"
        f"💸货币：{result.currency}\n"
        f"🏦银行：{result.bank}"
    )
    yield event.plain_result(text)


async def bgp(event: AstrMessageEvent, keyword: str):
    """BGP 路径图查询。用法: bgp AS15169"""
    file_path = await UtilityService.bgp(keyword)
    try:
        yield event.image_result(str(file_path.resolve()))
    finally:
        file_path.unlink(missing_ok=True)


async def icp(event: AstrMessageEvent, keyword: str):
    """ICP 备案查询。用法: icp qq.com / 备案 粤B2-20090059"""
    if not keyword:
        yield event.plain_result("请提供域名、备案号或主办单位名称")
        return
    records = await UtilityService.icp(keyword)
    blocks = []
    for i, item in enumerate(records, 1):
        lines = [
            f"{i}." if len(records) > 1 else None,
            f"主办单位：{item.unit_name}" if item.unit_name else None,
            f"单位性质：{item.nature_name}" if item.nature_name else None,
            f"网站名称：{item.service_name}" if item.service_name else None,
            f"域名：{item.domain}" if item.domain else None,
            f"网站首页：{item.home_url}" if item.home_url else None,
            f"备案号：{item.main_licence}" if item.main_licence else None,
            f"网站备案号：{item.service_licence}" if item.service_licence else None,
            f"审核日期：{item.update_record_time}" if item.update_record_time else None,
            f"前置审批：{item.content_type_name}" if item.content_type_name else None,
        ]
        blocks.append("\n".join(line for line in lines if line))
    prefix = f"共找到 {len(records)} 条备案信息\n\n" if len(records) > 1 else ""
    yield event.plain_result(prefix + "\n\n".join(blocks))


async def whois(event: AstrMessageEvent, domain: str):
    """Whois 查询。用法: whois example.com / whoisf example.com"""
    plain = getattr(event, "message_str", "") or ""
    full = bool(re.match(r"^/?whoisf(?:\s|$)", plain.strip(), re.I))
    result = await UtilityService.whois(domain, full=full)
    if isinstance(result, str):
        yield event.plain_result(result)
        return
    text = (
        f"域名：{result.domain_name}\n"
        f"注册人：{result.registrant}\n"
        f"注册邮箱：{result.registrant_email}\n"
        f"注册机构：{result.registrar}\n"
        f"状态：{result.status}\n"
        f"NS：{result.nameserver}\n"
        f"创建日期：{result.creation_date}\n"
        f"过期日期：{result.expiry_date}"
    )
    yield event.plain_result(text)
