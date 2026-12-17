"""数美（Shumei）设备指纹，用于换取小黑盒的 `x_xhh_tokenid`。

小黑盒接口在 hkey 签名之外还会校验设备指纹，缺失时返回 `show_captcha`。
这里按网页端流程构造一次上报，拿回 deviceId 后作为 cookie 复用。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import time
import uuid
from typing import Any

import httpx
from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.algorithms import AES
from cryptography.hazmat.primitives.ciphers.base import Cipher
from cryptography.hazmat.primitives.ciphers.modes import CBC, ECB

_DEVICE_INFO_URL = "https://fp-it.portal101.cn/deviceprofile/v4"
_ORGANIZATION = "0yD85BjYvGFAvHaSQ1mc"
_APP_ID = "heybox_website"
_PUBLIC_KEY = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCXj9exmI4nQjmT52iwr+yf7hAQ06bfSZHTAH"
    "UfRBYiagCf/whhd8es0R79wBigpiHLd28TKA8b8mGR8OiiI1hV+qfynCWihvp3mdj8MiiH6SU3"
    "lhro2hkfYzImZB0RmWr2zE4Xt1+A6Oyp6bf+W7JSxYUXHw3nNv7Td4jw4jEFKQIDAQAB"
)

# 字段名混淆 + 逐字段 DES 加密规则
_DES_RULE: dict[str, dict[str, Any]] = {
    "appId": {"cipher": "DES", "is_encrypt": 1, "key": "uy7mzc4h", "obfuscated_name": "xx"},
    "box": {"is_encrypt": 0, "obfuscated_name": "jf"},
    "canvas": {"cipher": "DES", "is_encrypt": 1, "key": "snrn887t", "obfuscated_name": "yk"},
    "clientSize": {"cipher": "DES", "is_encrypt": 1, "key": "cpmjjgsu", "obfuscated_name": "zx"},
    "organization": {"cipher": "DES", "is_encrypt": 1, "key": "78moqjfc", "obfuscated_name": "dp"},
    "os": {"cipher": "DES", "is_encrypt": 1, "key": "je6vk6t4", "obfuscated_name": "pj"},
    "platform": {"cipher": "DES", "is_encrypt": 1, "key": "pakxhcd2", "obfuscated_name": "gm"},
    "plugins": {"cipher": "DES", "is_encrypt": 1, "key": "v51m3pzl", "obfuscated_name": "kq"},
    "pmf": {"cipher": "DES", "is_encrypt": 1, "key": "2mdeslu3", "obfuscated_name": "vw"},
    "protocol": {"is_encrypt": 0, "obfuscated_name": "protocol"},
    "referer": {"cipher": "DES", "is_encrypt": 1, "key": "y7bmrjlc", "obfuscated_name": "ab"},
    "res": {"cipher": "DES", "is_encrypt": 1, "key": "whxqm2a7", "obfuscated_name": "hf"},
    "rtype": {"cipher": "DES", "is_encrypt": 1, "key": "x8o2h2bl", "obfuscated_name": "lo"},
    "sdkver": {"cipher": "DES", "is_encrypt": 1, "key": "9q3dcxp2", "obfuscated_name": "sc"},
    "status": {"cipher": "DES", "is_encrypt": 1, "key": "2jbrxxw4", "obfuscated_name": "an"},
    "subVersion": {"cipher": "DES", "is_encrypt": 1, "key": "eo3i2puh", "obfuscated_name": "ns"},
    "svm": {"cipher": "DES", "is_encrypt": 1, "key": "fzj3kaeh", "obfuscated_name": "qr"},
    "time": {"cipher": "DES", "is_encrypt": 1, "key": "q2t3odsk", "obfuscated_name": "nb"},
    "timezone": {"cipher": "DES", "is_encrypt": 1, "key": "1uv05lj5", "obfuscated_name": "as"},
    "tn": {"cipher": "DES", "is_encrypt": 1, "key": "x9nzj1bp", "obfuscated_name": "py"},
    "trees": {"cipher": "DES", "is_encrypt": 1, "key": "acfs0xo4", "obfuscated_name": "pi"},
    "ua": {"cipher": "DES", "is_encrypt": 1, "key": "k92crp1t", "obfuscated_name": "bj"},
    "url": {"cipher": "DES", "is_encrypt": 1, "key": "y95hjkoo", "obfuscated_name": "cf"},
    "version": {"is_encrypt": 0, "obfuscated_name": "version"},
    "vpw": {"cipher": "DES", "is_encrypt": 1, "key": "r9924ab5", "obfuscated_name": "ca"},
}

_BROWSER_ENV: dict[str, Any] = {
    "plugins": (
        "MicrosoftEdgePDFPluginPortableDocumentFormatinternal-pdf-viewer1,Micros"
        "oftEdgePDFViewermhjfbmdgcfjbbpaeojofohoefgiehjai1"
    ),
    "ua": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0"
    ),
    "canvas": "259ffe69",
    "timezone": -480,
    "platform": "Win32",
    "url": "https://www.skland.com/",
    "referer": "",
    "res": "1920_1080_24_1.25",
    "clientSize": "0_0_1080_1920_1920_1080_1920_1080",
    "status": "0011",
}


def _des_encrypt(value: Any, key: str) -> str:
    cipher = Cipher(TripleDES(key.encode("utf-8") * 3), ECB())
    data = str(value).encode("utf-8")
    data += b"\x00" * 8
    return base64.b64encode(cipher.encryptor().update(data)).decode("utf-8")


def _obfuscate(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in payload.items():
        rule = _DES_RULE.get(name)
        if not rule:
            result[name] = value
            continue
        if rule["is_encrypt"] == 1:
            value = _des_encrypt(value, str(rule["key"]))
        result[rule["obfuscated_name"]] = value
    return result


def _aes_encrypt(value: bytes, key: bytes) -> str:
    iv = b"0102030405060708"
    cipher = Cipher(AES(key), CBC(iv))
    value += b"\x00"
    while len(value) % 16 != 0:
        value += b"\x00"
    return cipher.encryptor().update(value).hex()


def _gzip_b64(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(gzip.compress(raw, 2, mtime=0))


def _tn(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for name in sorted(payload):
        value = payload[name]
        if isinstance(value, (int, float)):
            value = str(value * 10000)
        elif isinstance(value, dict):
            value = _tn(value)
        parts.append(value)
    return "".join(parts)


def _smid() -> str:
    now = time.localtime()
    stamp = (
        f"{now.tm_year}{now.tm_mon:02d}{now.tm_mday:02d}"
        f"{now.tm_hour:02d}{now.tm_min:02d}{now.tm_sec:02d}"
    )
    value = stamp + hashlib.md5(str(uuid.uuid4()).encode()).hexdigest() + "00"
    checksum = hashlib.md5(("smsk_web_" + value).encode()).hexdigest()[:14]
    return value + checksum + "0"


def _build_payload() -> tuple[dict[str, Any], str]:
    uid = str(uuid.uuid4()).encode("utf-8")
    private_id = hashlib.md5(uid).hexdigest()[:16]
    public_key = serialization.load_der_public_key(base64.b64decode(_PUBLIC_KEY))
    ep = base64.b64encode(public_key.encrypt(uid, padding.PKCS1v15())).decode("utf-8")

    browser = dict(_BROWSER_ENV)
    now_ms = int(time.time() * 1000)
    browser.update(
        {"vpw": str(uuid.uuid4()), "svm": now_ms, "trees": str(uuid.uuid4()), "pmf": now_ms}
    )
    target: dict[str, Any] = {
        **browser,
        "protocol": 102,
        "organization": _ORGANIZATION,
        "appId": _APP_ID,
        "os": "web",
        "version": "3.0.0",
        "sdkver": "3.0.0",
        "box": "",
        "rtype": "all",
        "smid": _smid(),
        "subVersion": "1.0.0",
        "time": 0,
    }
    target["tn"] = hashlib.md5(_tn(target).encode()).hexdigest()
    body = {
        "appId": _APP_ID,
        "compress": 2,
        "data": _aes_encrypt(_gzip_b64(_obfuscate(target)), private_id.encode("utf-8")),
        "encode": 5,
        "ep": ep,
        "organization": _ORGANIZATION,
        "os": "web",
    }
    return body, private_id


def fetch_device_id(client: httpx.Client | None = None) -> str:
    """同步获取 deviceId；返回带 `B` 前缀的 `x_xhh_tokenid` 值。"""
    body, _ = _build_payload()
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        resp = client.post(_DEVICE_INFO_URL, json=body)
        resp.raise_for_status()
        data = resp.json()
    finally:
        if own:
            client.close()
    if data.get("code") != 1100:
        raise RuntimeError(f"数美设备指纹获取失败: {data.get('code')}")
    return "B" + str(data["detail"]["deviceId"])
