from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..utils.function_utils import run_ffmpeg, segments_download
from ..utils.http_client import DEFAULT_UA, curl_session, http_client
from ..utils.login_utils import (
    QrcodeExpireException,
    QrcodeNotScannedException,
    QrcodeScannedException,
    render_set_cookie,
)


@dataclass
class BiliBiliVideo:
    title: str
    desc: str
    pic: str
    owner_name: str
    owner_mid: str
    owner_face: str
    file: Path


MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]


_BV_RE = re.compile(r"BV[A-Za-z0-9]{10}")
_WBI_STRIP = str.maketrans("", "", "!'()*")
# 未登录试看最高 1080P；112/120/127 需要登录或大会员
_UNLOGIN_QN = 80
_AVC_CODECID = 7


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _bili_headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.bilibili.com",
        "Referer": referer,
    }


def _json_or_error(resp, what: str) -> dict:
    if resp.status_code != 200:
        raise RuntimeError(f"{what}失败：{resp.status_code}")
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError(f"{what}失败：返回异常")
    if int(payload.get("code") or 0) != 0:
        raise RuntimeError(payload.get("message") or f"{what}失败：{payload.get('code')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"{what}失败：未获取到内容")
    return data


def _stream_url(item: dict) -> str:
    return str(item.get("baseUrl") or item.get("base_url") or "")


def _best_stream(items: list[dict], prefer_avc: bool = False) -> dict:
    def key(item: dict) -> tuple[int, int, int]:
        qn = int(item.get("id") or 0)
        avc = 1 if prefer_avc and int(item.get("codecid") or 0) == _AVC_CODECID else 0
        bw = int(item.get("bandwidth") or 0)
        return (qn, avc, bw)

    return max(items, key=key)


class Wbi:
    _img = ""
    _sub = ""
    _day = -1

    @classmethod
    def enc(cls, session, params: dict[str, object]) -> str:
        try:
            now_day = datetime.now(ZoneInfo("Asia/Shanghai")).day
        except Exception:
            # Windows 未安装 tzdata 时 ZoneInfo 会失败
            now_day = datetime.now().day
        if not cls._img or not cls._sub or now_day != cls._day:
            resp = session.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers=_bili_headers(),
                timeout=30,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"获取 Wbi 密钥失败：{resp.status_code}")
            payload = resp.json()
            wbi = ((payload or {}).get("data") or {}).get("wbi_img") or {}
            img_url = str(wbi.get("img_url") or "")
            sub_url = str(wbi.get("sub_url") or "")
            if not img_url or not sub_url:
                raise RuntimeError("获取 Wbi 密钥失败")
            cls._img = img_url.split("/")[-1].removesuffix(".png")
            cls._sub = sub_url.split("/")[-1].removesuffix(".png")
            cls._day = now_day
        raw = cls._img + cls._sub
        mixin = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        mutable = dict(params)
        mutable["wts"] = mutable.get("wts") or int(time.time())
        filtered = {
            str(k): str(v).translate(_WBI_STRIP)
            for k, v in sorted(mutable.items(), key=lambda x: str(x[0]))
        }
        query = urlencode(filtered)
        w_rid = _md5(query + mixin)
        return f"{query}&w_rid={w_rid}"


@dataclass
class _PlayInfo:
    title: str
    desc: str
    pic: str
    owner_name: str
    owner_mid: str
    owner_face: str
    bv_id: str
    html_url: str
    video_url: str | None
    audio_url: str | None


class BiliBiliLogic:
    _tmp = Path("tmp")
    _tmp.mkdir(parents=True, exist_ok=True)

    @classmethod
    def _resolve_bvid(cls, session, param: str) -> str:
        match = _BV_RE.search(param)
        if match:
            return match.group(0)
        short = re.search(r"https://b23\.tv/[a-zA-Z0-9]+", param)
        if not short:
            raise RuntimeError("not found bvId")
        resp = session.get(short.group(0), allow_redirects=True, timeout=30)
        found = _BV_RE.search(str(getattr(resp, "url", "") or ""))
        if found:
            return found.group(0)
        loc = resp.headers.get("Location") or ""
        found = _BV_RE.search(loc) or _BV_RE.search(resp.text or "")
        if found:
            return found.group(0)
        raise RuntimeError("not found bvId")

    @classmethod
    def _ensure_buvid(cls, session) -> str:
        try:
            data = _json_or_error(
                session.get(
                    "https://api.bilibili.com/x/frontend/finger/spi",
                    headers=_bili_headers(),
                    timeout=30,
                ),
                "获取 buvid",
            )
        except Exception:
            return ""
        buvid3 = str(data.get("b_3") or "")
        buvid4 = str(data.get("b_4") or "")
        if buvid3:
            session.cookies.set("buvid3", buvid3)
        if buvid4:
            session.cookies.set("buvid4", buvid4)
        return buvid3

    @classmethod
    def _play_info(cls, param: str) -> _PlayInfo:
        with curl_session() as session:
            bv_id = cls._resolve_bvid(session, param)
            html_url = f"https://www.bilibili.com/video/{bv_id}/"
            headers = _bili_headers(html_url)
            buvid3 = cls._ensure_buvid(session)

            view = _json_or_error(
                session.get(
                    f"https://api.bilibili.com/x/web-interface/wbi/view?{Wbi.enc(session, {'bvid': bv_id})}",
                    headers=headers,
                    timeout=30,
                ),
                "获取视频信息",
            )
            aid = view["aid"]
            bv_id = str(view.get("bvid") or bv_id)
            cid = view["cid"]
            owner = view.get("owner") or {}
            html_url = f"https://www.bilibili.com/video/{bv_id}/"
            match_path = cls._tmp / f"{bv_id}output.mp4"
            meta = _PlayInfo(
                title=str(view.get("title") or ""),
                desc=str(view.get("desc") or ""),
                pic=str(view.get("pic") or ""),
                owner_name=str(owner.get("name") or ""),
                owner_mid=str(owner.get("mid") or ""),
                owner_face=str(owner.get("face") or ""),
                bv_id=bv_id,
                html_url=html_url,
                video_url=None,
                audio_url=None,
            )
            if match_path.exists():
                return meta

            t = int(time.time())
            play = _json_or_error(
                session.get(
                    "https://api.bilibili.com/x/player/wbi/playurl?"
                    + Wbi.enc(
                        session,
                        {
                            "avid": aid,
                            "bvid": bv_id,
                            "cid": cid,
                            "qn": _UNLOGIN_QN,
                            "fnver": 0,
                            "fnval": 4048,
                            "fourk": 1,
                            "gaia_source": "",
                            "from_client": "BROWSER",
                            "is_main_page": "true",
                            "need_fragment": "false",
                            "isGaiaAvoided": "false",
                            "session": _md5(f"{buvid3}{t}"),
                            "try_look": 1,
                            "web_location": 1315873,
                            "wts": t,
                        },
                    ),
                    headers=headers,
                    timeout=30,
                ),
                "获取播放地址",
            )
            dash = play.get("dash") or {}
            videos = dash.get("video") or []
            audios = dash.get("audio") or []
            if not videos or not audios:
                raise RuntimeError("未获取到播放地址")
            video_url = _stream_url(_best_stream(videos, prefer_avc=True))
            audio_url = _stream_url(_best_stream(audios))
            if not video_url or not audio_url:
                raise RuntimeError("未获取到播放地址")
            meta.video_url = video_url
            meta.audio_url = audio_url
            return meta

    @classmethod
    async def video_by_bv_id(cls, param: str) -> BiliBiliVideo:
        info = await asyncio.to_thread(cls._play_info, param)
        output_path = cls._tmp / f"{info.bv_id}output.mp4"
        if output_path.exists():
            return BiliBiliVideo(
                info.title, info.desc, info.pic, info.owner_name, info.owner_mid, info.owner_face, output_path
            )
        if not info.video_url or not info.audio_url:
            raise RuntimeError("未获取到播放地址")

        dl_headers = {"Referer": info.html_url, "User-Agent": DEFAULT_UA}
        video_file = cls._tmp / f"{info.bv_id}.mp4"
        await segments_download(video_file, info.video_url, headers=dl_headers)
        audio_file = cls._tmp / f"{info.bv_id}.m4a"
        audio_resp = await http_client.get(
            info.audio_url,
            headers=dl_headers,
            follow_redirects=True,
        )
        audio_resp.raise_for_status()
        audio_file.write_bytes(audio_resp.content)

        if output_path.exists():
            output_path.unlink()
        try:
            await run_ffmpeg(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(video_file.resolve()),
                    "-i",
                    str(audio_file.resolve()),
                    "-c:v",
                    "copy",
                    "-c:a",
                    "copy",
                    str(output_path.resolve()),
                ]
            )
        finally:
            video_file.unlink(missing_ok=True)
            audio_file.unlink(missing_ok=True)
        return BiliBiliVideo(
            info.title, info.desc, info.pic, info.owner_name, info.owner_mid, info.owner_face, output_path
        )

    @classmethod
    async def login_by_qr1(cls) -> BiliBiliQrcode:
        data = (
            await http_client.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/generate?source=main-fe-header"
            )
        ).json()["data"]
        return BiliBiliQrcode(url=data["url"], key=data["qrcode_key"])

    @classmethod
    async def login_by_qr2(cls, qrcode: BiliBiliQrcode) -> BiliBiliLogin:
        response = await http_client.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
            f"?qrcode_key={qrcode.key}&source=main-fe-header"
        )
        data = response.json()["data"]
        code = int(data["code"])
        if code == 86101:
            raise QrcodeNotScannedException()
        if code == 86090:
            raise QrcodeScannedException()
        if code == 86038:
            raise QrcodeExpireException("哔哩哔哩二维码已超时")
        if code != 0:
            raise RuntimeError(data.get("message") or "哔哩哔哩登录失败")
        first_cookie = render_set_cookie(response)
        url = data["url"]
        token_match = re.search(r"bili_jct=([^&\\]+)", url)
        token = token_match.group(1) if token_match else ""
        sso_json = (
            await http_client.get(
                f"https://passport.bilibili.com/x/passport-login/web/sso/list?biliCSRF={token}",
                headers={"Cookie": first_cookie},
            )
        ).json()
        cookie = ""
        for inner_url in sso_json.get("data", {}).get("sso") or []:
            inner = await http_client.post(
                inner_url,
                data={},
                headers={
                    "Referer": "https://www.bilibili.com/",
                    "Origin": "https://www.bilibili.com",
                },
            )
            cookie = render_set_cookie(inner)
        userid_match = re.search(r"DedeUserID=([^;]+);", cookie)
        userid = userid_match.group(1).strip() if userid_match else ""
        finger = (await http_client.get("https://api.bilibili.com/x/frontend/finger/spi")).json()["data"]
        finger_cookie = f"buvid3={finger['b_3']}; buvid4={finger['b_4']}; "
        return BiliBiliLogin(cookie=cookie + finger_cookie, userid=userid, token=token)


@dataclass
class BiliBiliQrcode:
    url: str
    key: str


@dataclass
class BiliBiliLogin:
    cookie: str
    userid: str
    token: str
