from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_lib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from PIL import Image

from ..utils.cache import CacheManager
from ..utils.config import get_config
from ..utils.downloads import segments_download
from ..utils.http_client import DEFAULT_UA, curl_session, http_client
from ..utils.paths import TMP_DIR
from ..utils.public_suffix import to_icp_domain
from ..utils.regex import extract

logger = logging.getLogger(__name__)


@dataclass
class Bin:
    number: str
    scheme: str
    type: str
    level: str
    region: str
    currency: str
    bank: str


@dataclass
class Rate:
    trans_curr: str
    conversion_rate: str
    crdhld_bill_curr: str
    trans_amt: str
    crdhld_bill_amt: str


@dataclass
class Whois:
    domain_name: str | None
    domain_id: str | None
    registrant: str | None
    registrant_email: str | None
    registrar: str | None
    status: str | None
    nameserver: str | None
    creation_date: str | None
    expiry_date: str | None


@dataclass
class IcpRecord:
    unit_name: str
    nature_name: str
    domain: str
    main_licence: str
    service_licence: str
    update_record_time: str
    content_type_name: str = ""
    home_url: str = ""
    service_name: str = ""


class UtilityService:
    _tmp = TMP_DIR
    _fish_cache = CacheManager.get_cache("fishing", ttl_seconds=3600)
    _currency_visa: dict[str, str] | None = None
    _VISA_PAGE = (
        "https://www.visa.com.hk/zh_HK/support/consumer/"
        "travel-support/exchange-rate-calculator.html"
    )
    _VISA_API = "https://www.visa.com.hk/cmsapi/fx/rates"
    _MC_CURRENCIES = (
        "https://www.mastercard.com/marketingservices/public/"
        "mccom-services/currency-conversions/currencies"
    )
    _MC_RATES = (
        "https://www.mastercard.com/marketingservices/public/"
        "mccom-services/currency-conversions/conversion-rates"
    )
    _mc_currencies: set[str] | None = None

    @classmethod
    async def fishing(cls) -> str:
        cached = cls._fish_cache.get_if_present("fishing")
        if cached:
            return cached
        url = (
            "https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum"
            "&__biz=MzAxOTYyMzczNA%3D%3D&album_id=3743225907507462153&count=10"
            "&begin_msgid&begin_itemidx&uin&key&pass_ticket&wxtoken&devicetype"
            "&clientversion&__biz=MzAxOTYyMzczNA%3D%3D&appmsg_token&x5=0&f=json"
        )
        resp = await http_client.get(url, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
        article_url = data["getalbum_resp"]["article_list"][0]["url"]
        article_resp = await http_client.get(article_url, follow_redirects=False)
        if article_resp.status_code in (301, 302, 307, 308):
            location = article_resp.headers["Location"]
            article_resp = await http_client.get(
                location,
                headers={
                    "Referer": article_url,
                    "User-Agent": DEFAULT_UA,
                },
                follow_redirects=True,
            )
        html = article_resp.text
        document = BeautifulSoup(html, "lxml")
        images = [img for img in document.find_all("img") if img.has_attr("data-src")]
        image_url = None
        for element in images:
            if element.get("data-w") == "540":
                image_url = element.get("data-src")
                break
        if not image_url:
            raise RuntimeError("not found fishing image")
        cls._fish_cache.put("fishing", image_url)
        return image_url

    @classmethod
    async def bin(cls, bin_code: str, key: str | None = None) -> Bin:
        api_key = key or get_config("rapid_key")
        if not api_key:
            raise RuntimeError("未配置 rapid_key")
        resp = await http_client.post(
            f"https://bin-ip-checker.p.rapidapi.com/?bin={bin_code}",
            json={"bin": bin_code},
            headers={
                "x-rapidapi-key": api_key,
                "x-rapidapi-host": "bin-ip-checker.p.rapidapi.com",
            },
            follow_redirects=True,
        )
        json_node = resp.json()
        if json_node.get("code") == 200:
            bin_node = json_node["BIN"]
            country_node = bin_node["country"]
            return Bin(
                number=bin_node["number"],
                scheme=bin_node["scheme"],
                type=bin_node["type"],
                level=bin_node["level"],
                region=country_node["name"],
                currency=country_node["currency"],
                bank=bin_node["issuer"]["name"],
            )
        raise RuntimeError(json_node.get("message") or "bin query failed")

    _DY_UA = (
        "Mozilla/5.0 (Linux; Android 16; Pixel 10) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/156.0.0.0 Mobile Safari/537.36"
    )
    _DY_HEADERS = {
        "User-Agent": _DY_UA,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8,"
            "application/signed-exchange;v=b3;q=0.7"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "sec-fetch-site": "none",
        "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1",
        "sec-fetch-dest": "document",
        "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
    }
    _dy_ttwid: str | None = None

    @classmethod
    async def _dy_ttwid_header(cls) -> str:
        """分享页不带 ttwid 时只返回骨架页，必须先注册一个 ttwid。"""
        if cls._dy_ttwid:
            return f"ttwid={cls._dy_ttwid}"
        resp = await http_client.post(
            "https://ttwid.bytedance.com/ttwid/union/register/",
            headers={"User-Agent": cls._DY_UA, "Content-Type": "application/json"},
            json={
                "region": "cn",
                "aid": 1768,
                "needFid": False,
                "service": "www.ixigua.com",
                "migrate_info": {"ticket": "", "source": "node"},
                "cbUrlProtocol": "https",
                "union": True,
            },
        )
        ttwid = resp.cookies.get("ttwid")
        if not ttwid:
            raise RuntimeError("获取抖音访问凭证失败")
        cls._dy_ttwid = ttwid
        return f"ttwid={ttwid}"

    @classmethod
    async def dy(cls, param: str) -> Path:
        match = re.search(r"https://v\.douyin\.com/[A-Za-z0-9_-]*/?", param)
        if not match:
            raise RuntimeError("未找到抖音链接")
        headers = {**cls._DY_HEADERS, "Cookie": await cls._dy_ttwid_header()}
        location_resp = await http_client.get(
            match.group(0), headers=headers, follow_redirects=False
        )
        html_url = location_resp.headers.get("Location")
        if not html_url:
            raise RuntimeError("获取抖音视频失败")
        if "/note/" in html_url:
            raise RuntimeError("发的链接是笔记，无法下载视频")
        html_resp = await http_client.get(html_url, headers=headers, follow_redirects=True)
        # 分享页把视频信息内联在 window._ROUTER_DATA 的 videoInfoRes 里。
        video_id = extract(html_resp.text, '"play_addr":{"uri":"', '"')
        if not video_id:
            raise RuntimeError("获取抖音视频失败")
        play_resp = await http_client.get(
            f"https://aweme.snssdk.com/aweme/v1/playwm/?video_id={video_id}&ratio=720p&line=0",
            headers={"User-Agent": cls._DY_UA},
            follow_redirects=False,
        )
        video_url = play_resp.headers.get("Location")
        if not video_url:
            raise RuntimeError("获取抖音视频失败")
        video_file = cls._tmp / f"{uuid.uuid4()}.mp4"
        await segments_download(video_file, video_url, headers={"User-Agent": cls._DY_UA})
        return video_file

    @classmethod
    def _load_currency_visa(cls, session: cf_requests.Session) -> dict[str, str]:
        if cls._currency_visa is not None:
            return cls._currency_visa
        resp = session.get(cls._VISA_PAGE, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Visa 货币列表获取失败：HTTP {resp.status_code}")
        raw = extract(resp.text, "<dm-calculator content='", "'></dm-calculator>")
        if not raw:
            raise RuntimeError("Visa 货币列表解析失败")
        data = json.loads(html_lib.unescape(raw))
        cls._currency_visa = {item["key"]: item["value"] for item in data["currencyList"]}
        return cls._currency_visa

    @staticmethod
    def _format_visa_amount(amt: float) -> str:
        """接口不接受科学计数法（1e+20 直接 500），也不接受前导空格。"""
        text = f"{amt:.10f}".rstrip("0").rstrip(".")
        return text or "0"

    @classmethod
    def _fetch_visa_rate(
        cls, session: cf_requests.Session, from_curr: str, to_curr: str, amt: float
    ) -> dict:
        """接口按 UTC 当天校验日期，晚于当天一律 400；本地时区偏东时会超前一天。"""
        amount = cls._format_visa_amount(amt)
        today = datetime.now(timezone.utc).date()
        error: Exception | None = None
        for offset in range(3):
            day = today - timedelta(days=offset)
            date = f"{day.month:02d}/{day.day:02d}/{day.year}"
            resp = session.get(
                cls._VISA_API,
                params={
                    "amount": amount,
                    "fee": 0,
                    "utcConvertedDate": date,
                    "exchangedate": date,
                    # 页面把 from/to 反过来传，汇率方向才是 1 from = x to。
                    "fromCurr": to_curr,
                    "toCurr": from_curr,
                },
                timeout=30,
            )
            if resp.status_code == 400:
                # 只有日期不合法会 400，退一天重试。
                error = RuntimeError("Visa 汇率接口拒绝该日期")
                logger.warning("[visa] %s %s->%s 400，回退一天重试", date, from_curr, to_curr)
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Visa 汇率接口 HTTP {resp.status_code}")
            try:
                data = resp.json().get("originalValues")
            except ValueError:
                data = None
            if not data:
                # 金额过小时接口返回 {"status":"success"} 但不给汇率。
                raise RuntimeError(f"Visa 未返回 {from_curr}->{to_curr} 的汇率，金额可能过小")
            return data
        assert error is not None
        raise error

    @classmethod
    def _rate_visa_sync(cls, from_curr: str, to_curr: str, amt: float) -> Rate:
        """对应 Kotlin rateVisa(from, to, amt)；curl_cffi 过 Cloudflare。"""
        from_curr = from_curr.upper()
        to_curr = to_curr.upper()
        if from_curr == to_curr:
            raise RuntimeError(f"源货币和目标货币相同：{from_curr}")
        with curl_session() as session:
            currency = cls._load_currency_visa(session)
            if from_curr not in currency:
                raise RuntimeError(f"不支持的货币：{from_curr}")
            if to_curr not in currency:
                raise RuntimeError(f"不支持的货币：{to_curr}")

            data = cls._fetch_visa_rate(session, from_curr, to_curr, amt)
            return Rate(
                trans_curr=data["fromCurrency"],
                conversion_rate=data["fxRateWithAdditionalFee"],
                crdhld_bill_curr=data["toCurrency"],
                trans_amt=data["fromAmount"],
                crdhld_bill_amt=data["toAmountWithAdditionalFee"],
            )

    @classmethod
    async def rate_visa(cls, from_curr: str, to_curr: str, amt: float) -> Rate:
        return await asyncio.to_thread(cls._rate_visa_sync, from_curr, to_curr, amt)

    @classmethod
    def _load_currency_mc(cls, session: cf_requests.Session) -> set[str]:
        if cls._mc_currencies is not None:
            return cls._mc_currencies
        resp = session.get(cls._MC_CURRENCIES, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Mastercard 货币列表获取失败：HTTP {resp.status_code}")
        try:
            items = resp.json()["data"]["currencies"]
            cls._mc_currencies = {item["alphaCd"] for item in items}
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("Mastercard 货币列表解析失败") from exc
        return cls._mc_currencies

    @staticmethod
    def _format_mc_amount(amt: float) -> str:
        """接口只接受 <9 位整数>.<2 位小数>，超出直接 400。"""
        text = f"{amt:.2f}"
        if float(text) <= 0:
            raise RuntimeError("Mastercard 单笔金额至少 0.01")
        if float(text) >= 1_000_000_000:
            raise RuntimeError("Mastercard 单笔金额不能超过 999999999.99")
        return text

    @staticmethod
    def _mc_error(resp: cf_requests.Response) -> str:
        try:
            message = resp.json()["data"]["errorMessage"]
        except (ValueError, KeyError, TypeError):
            message = None
        text = f"Mastercard 汇率接口 HTTP {resp.status_code}"
        return f"{text}：{message}" if message else text

    @classmethod
    def _fetch_mc_rate(
        cls, session: cf_requests.Session, from_curr: str, to_curr: str, amt: float
    ) -> dict:
        """exchange_date 同样按 UTC 校验，未来日期返回 401；当天汇率未发布时回退一天。"""
        amount = cls._format_mc_amount(amt)
        today = datetime.now(timezone.utc).date()
        error: Exception | None = None
        for offset in range(3):
            day = today - timedelta(days=offset)
            resp = session.get(
                cls._MC_RATES,
                params={
                    "exchange_date": day.isoformat(),
                    "bank_fee": "0",
                    "transaction_amount": amount,
                    "transaction_currency": from_curr,
                    "cardholder_billing_currency": to_curr,
                },
                timeout=30,
            )
            if resp.status_code == 200:
                try:
                    data = resp.json().get("data")
                except ValueError:
                    data = None
                if not data or not data.get("conversionRate"):
                    raise RuntimeError(f"Mastercard 未返回 {from_curr}->{to_curr} 的汇率")
                return data
            if resp.status_code == 401:
                # 该日期汇率尚未发布，退一天重试。
                error = RuntimeError("Mastercard 该日期汇率不可用")
                logger.warning("[mastercard] %s %s->%s 401，回退一天重试", day, from_curr, to_curr)
                continue
            raise RuntimeError(cls._mc_error(resp))
        assert error is not None
        raise error

    @classmethod
    def _rate_mc_sync(cls, from_curr: str, to_curr: str, amt: float) -> Rate:
        from_curr = from_curr.upper()
        to_curr = to_curr.upper()
        if from_curr == to_curr:
            raise RuntimeError(f"源货币和目标货币相同：{from_curr}")
        with curl_session() as session:
            currencies = cls._load_currency_mc(session)
            for code in (from_curr, to_curr):
                if code not in currencies:
                    raise RuntimeError(f"不支持的货币：{code}")
            data = cls._fetch_mc_rate(session, from_curr, to_curr, amt)
            return Rate(
                trans_curr=data["transCurr"],
                conversion_rate=data["conversionRate"],
                crdhld_bill_curr=data["crdhldBillCurr"],
                trans_amt=data["transAmt"],
                crdhld_bill_amt=data["crdhldBillAmt"],
            )

    @classmethod
    async def rate_mastercard(cls, from_curr: str, to_curr: str, amt: float) -> Rate:
        return await asyncio.to_thread(cls._rate_mc_sync, from_curr, to_curr, amt)

    @classmethod
    async def watch_world(cls) -> str:
        data = (
            await http_client.get("https://zaobao.wpush.cn/api/zaobao/today", follow_redirects=True)
        ).json()
        return data["data"]["image"]

    @classmethod
    async def bgp(cls, keyword: str) -> Path:
        response = await http_client.get(
            "https://bgp.tools/search", params={"q": keyword}, follow_redirects=True
        )
        response.raise_for_status()

        final_url = str(response.url)
        html = response.text
        if "prefix/" in final_url:
            key = final_url[len("https://bgp.tools") :].replace("/", "_")
            image_url = f"https://bgp.tools/pathimg/rt-{key}?{uuid.uuid4()}&loggedin"
        elif "prefix-selector" in final_url:
            soup = BeautifulSoup(html, "lxml")
            elements = soup.select(".smallonmobile.nowrap")
            lines = []
            for i in range(0, len(elements), 3):
                chunk = elements[i : i + 3]
                if len(chunk) >= 2:
                    lines.append(f"{chunk[0].get_text(strip=True)} {chunk[1].get_text(strip=True)}")
            raise RuntimeError(
                "该ip有多个前缀\n" + "\n".join(lines) + "\n你应该可直接搜索asn或者前缀"
            )
        elif "/as" in final_url:
            asn = final_url.rstrip("/").split("/")[-1]
            soup = BeautifulSoup(html, "lxml")
            option = soup.select_one("#netpolicydropdown option[selected]")
            if not option:
                raise RuntimeError("not found")
            down = option.get("value")
            image_url = f"https://bgp.tools/pathimg/{asn}-{down}?"
        else:
            raise RuntimeError("not found")

        svg_text = (await http_client.get(image_url, follow_redirects=True)).text.replace(
            "transparent", "none", 1
        )
        uid = str(uuid.uuid4())
        svg_path = cls._tmp / f"{uid}.svg"
        jpg_path = cls._tmp / f"{uid}.jpg"
        svg_path.write_text(svg_text, encoding="utf-8")
        try:
            from io import BytesIO

            import cairosvg
            from PIL import Image

            png_bytes = cairosvg.svg2png(bytestring=svg_text.encode("utf-8"))
            image = Image.open(BytesIO(png_bytes)).convert("RGB")
            image.save(jpg_path, "JPEG", quality=90)
        except Exception as e:
            raise RuntimeError(f"SVG 转 JPG 失败，请安装 cairosvg/cairo: {e}") from e
        finally:
            if svg_path.exists():
                svg_path.unlink(missing_ok=True)
        return jpg_path

    @classmethod
    async def whois(cls, domain: str, full: bool = False) -> Whois | str:
        json_node = (
            await http_client.get(
                "https://whois.233333.best/api/",
                params={"domain": domain},
                follow_redirects=True,
            )
        ).json()
        if json_node.get("code") != 0:
            raise RuntimeError(json_node.get("msg") or "whois failed")
        data = json_node["data"]["whoisData"]
        if full:
            return data
        mapping: dict[str, str] = {}
        for line in data.split("\n"):
            split = line.split(": ", 1)
            if len(split) != 2:
                continue
            key = split[0].strip()
            value = split[1].strip()
            if key in mapping:
                mapping[key] = f"{mapping[key]},{value}"
            else:
                mapping[key] = value
        return Whois(
            domain_name=mapping.get("Domain Name"),
            domain_id=mapping.get("Registry Domain ID"),
            registrant=mapping.get("Registrant") or mapping.get("Registrant Organization"),
            registrant_email=mapping.get("Registrant Contact Email")
            or mapping.get("Registrant Email"),
            registrar=mapping.get("Registrar") or mapping.get("Sponsoring Registrar"),
            status=mapping.get("Domain Status"),
            nameserver=mapping.get("Name Server"),
            creation_date=mapping.get("Creation Date") or mapping.get("Registration Time"),
            expiry_date=mapping.get("Registry Expiry Date") or mapping.get("Expiration Time"),
        )

    _ICP_API = "https://hlwicpfwc.miit.gov.cn/icpproject_query/api"
    _ICP_ORIGIN = "https://beian.miit.gov.cn"

    @staticmethod
    def _normalize_icp_keyword(keyword: str) -> str:
        text = (keyword or "").strip()
        if not text:
            raise RuntimeError("请输入域名、备案号或主办单位名称")
        # 按 Public Suffix List：最长后缀再加一级，一级以上全部丢弃。
        # 例如 www.qq.com -> qq.com；www.gov.cn 的后缀是 gov.cn，应保留 www.gov.cn。
        domain = to_icp_domain(text)
        return domain or text

    @staticmethod
    def _icp_slider_offset(big_b64: str, small_b64: str, height: int) -> int:
        """定位大图上均匀浅灰缺口的左边缘，对应滑块 value。"""
        big = Image.open(BytesIO(base64.b64decode(big_b64))).convert("RGB")
        small = Image.open(BytesIO(base64.b64decode(small_b64)))
        pw, ph = small.size
        bw, bh = big.size
        if pw <= 0 or ph <= 0 or bw <= pw or bh <= ph:
            raise RuntimeError("验证码图片尺寸异常")
        y = max(0, min(int(height or 0), bh - ph))
        pixels = big.load()
        best_x = 0
        best_score = float("inf")
        n = pw * ph
        for x in range(0, bw - pw + 1):
            rs = gs = bs = 0
            for dy in range(ph):
                for dx in range(pw):
                    r, g, b = pixels[x + dx, y + dy]
                    rs += r
                    gs += g
                    bs += b
            mr, mg, mb = rs / n, gs / n, bs / n
            var = 0.0
            gray_dev = 0.0
            for dy in range(ph):
                for dx in range(pw):
                    r, g, b = pixels[x + dx, y + dy]
                    var += (r - mr) ** 2 + (g - mg) ** 2 + (b - mb) ** 2
                    gray_dev += abs(r - g) + abs(g - b) + abs(r - b)
            score = var / n + 10.0 * (gray_dev / n)
            if score < best_score:
                best_score = score
                best_x = x
        return best_x

    @classmethod
    def _icp_sync(cls, keyword: str) -> list[IcpRecord]:
        keyword = cls._normalize_icp_keyword(keyword)
        origin = cls._ICP_ORIGIN
        api = cls._ICP_API
        common_headers = {
            "User-Agent": DEFAULT_UA,
            "Origin": origin,
            "Referer": f"{origin}/",
            "Accept": "application/json, text/plain, */*",
        }
        with curl_session() as session:
            session.headers.update(common_headers)
            ts = int(time.time() * 1000)
            auth_key = hashlib.md5(f"testtest{ts}".encode()).hexdigest()
            auth_resp = session.post(
                f"{api}/auth",
                data={"authKey": auth_key, "timeStamp": str(ts)},
                headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
                timeout=30,
            )
            auth_resp.raise_for_status()
            auth_json = auth_resp.json()
            if auth_json.get("code") != 200 or not (auth_json.get("params") or {}).get("bussiness"):
                raise RuntimeError(auth_json.get("msg") or "获取 ICP token 失败")
            token = auth_json["params"]["bussiness"]

            sign = ""
            image_uuid = ""
            last_err = "滑块验证失败"
            for _ in range(5):
                captcha_resp = session.post(
                    f"{api}/image/getCheckImagePoint",
                    json={"clientUid": f"point-{uuid.uuid4()}"},
                    headers={"token": token, "Content-Type": "application/json"},
                    timeout=30,
                )
                captcha_resp.raise_for_status()
                captcha_json = captcha_resp.json()
                params = captcha_json.get("params") or {}
                if captcha_json.get("code") != 200 or not params.get("uuid"):
                    last_err = captcha_json.get("msg") or "获取验证码失败"
                    continue
                image_uuid = params["uuid"]
                offset = cls._icp_slider_offset(
                    params["bigImage"],
                    params["smallImage"],
                    int(params.get("height") or 0),
                )
                check_resp = session.post(
                    f"{api}/image/checkImage",
                    json={"key": image_uuid, "value": str(offset)},
                    headers={"token": token, "Content-Type": "application/json"},
                    timeout=30,
                )
                check_resp.raise_for_status()
                check_json = check_resp.json()
                if check_json.get("success") and check_json.get("params"):
                    sign = check_json["params"]
                    break
                last_err = check_json.get("msg") or "滑块验证未通过"
            if not sign:
                raise RuntimeError(last_err)

            query_headers = {
                "token": token,
                "uuid": image_uuid,
                "sign": sign,
                "Content-Type": "application/json",
            }
            query_resp = session.post(
                f"{api}/icpAbbreviateInfo/queryByCondition",
                json={
                    "pageNum": "",
                    "pageSize": "",
                    "unitName": keyword,
                    "serviceType": 1,
                },
                headers=query_headers,
                timeout=30,
            )
            query_resp.raise_for_status()
            query_json = query_resp.json()
            if query_json.get("code") != 200:
                raise RuntimeError(query_json.get("msg") or "ICP 查询失败")
            items = ((query_json.get("params") or {}).get("list")) or []
            if not items:
                raise RuntimeError("未查询到备案信息")
            rci = query_resp.headers.get("rci") or query_resp.headers.get("Rci") or ""

            records: list[IcpRecord] = []
            for item in items[:10]:
                detail = item
                try:
                    detail_headers = dict(query_headers)
                    if rci:
                        detail_headers["rci"] = rci
                    detail_resp = session.post(
                        f"{api}/icpAbbreviateInfo/queryDetailByServiceIdAndDomainId",
                        json={
                            "mainId": item.get("mainId"),
                            "domainId": item.get("domainId"),
                            "serviceId": item.get("serviceId"),
                        },
                        headers=detail_headers,
                        timeout=30,
                    )
                    detail_resp.raise_for_status()
                    detail_json = detail_resp.json()
                    if detail_json.get("code") == 200 and detail_json.get("params"):
                        detail = {**item, **detail_json["params"]}
                except Exception:  # noqa: BLE001
                    detail = item
                update_time = str(detail.get("updateRecordTime") or "")
                if len(update_time) >= 10:
                    update_time = update_time[:10]
                records.append(
                    IcpRecord(
                        unit_name=str(detail.get("unitName") or ""),
                        nature_name=str(detail.get("natureName") or ""),
                        domain=str(detail.get("domain") or ""),
                        main_licence=str(detail.get("mainLicence") or ""),
                        service_licence=str(detail.get("serviceLicence") or ""),
                        update_record_time=update_time,
                        content_type_name=str(detail.get("contentTypeName") or ""),
                        home_url=str(detail.get("homeUrl") or ""),
                        service_name=str(detail.get("serviceName") or ""),
                    )
                )
            return records

    @classmethod
    async def icp(cls, keyword: str) -> list[IcpRecord]:
        return await asyncio.to_thread(cls._icp_sync, keyword)
