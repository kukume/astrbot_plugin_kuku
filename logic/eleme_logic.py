from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from ..utils.config_holder import get_config
from ..utils.http_client import http_client

_TIMEOUT = httpx.Timeout(120.0, connect=20.0)


@dataclass
class ElemeSmsSession:
    """EdgeOne sms/send 返回的 session，登录时原样回传。"""

    session: dict[str, Any]


@dataclass
class ElemeLogin:
    cookie: str


class ElemeLogic:
    @classmethod
    def _base(cls) -> str:
        base = str(get_config("eleme_api_base") or "").strip().rstrip("/")
        if not base:
            raise RuntimeError("未配置 eleme_api_base，请在插件配置中填写 EdgeOne 服务地址")
        return base

    @classmethod
    async def _post(cls, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{cls._base()}{path}"
        try:
            resp = await http_client.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=_TIMEOUT,
            )
        except httpx.TimeoutException as e:
            raise RuntimeError("饿了么接口超时，请稍后重试") from e
        except httpx.HTTPError as e:
            raise RuntimeError(f"饿了么接口请求失败: {e}") from e

        try:
            node = resp.json()
        except Exception as e:
            raise RuntimeError(f"饿了么接口响应异常: HTTP {resp.status_code}") from e

        if not isinstance(node, dict):
            raise RuntimeError("饿了么接口响应格式错误")

        if not node.get("ok"):
            raise RuntimeError(str(node.get("error") or f"饿了么接口失败: HTTP {resp.status_code}"))

        return node

    @classmethod
    async def send_code(cls, phone: str, phone_code: str = "86") -> ElemeSmsSession:
        phone = phone.strip()
        if not phone.isdigit():
            raise RuntimeError("请输入正确的手机号")
        phone_code = (phone_code or "86").strip()
        node = await cls._post("/api/eleme/sms/send", {"phone": phone, "phoneCode": phone_code})
        session = node.get("session")
        if not isinstance(session, dict) or not session:
            raise RuntimeError("饿了么发送验证码成功但未返回 session")
        return ElemeSmsSession(session=session)

    @classmethod
    async def login_by_sms(cls, session: ElemeSmsSession, sms_code: str) -> ElemeLogin:
        sms_code = sms_code.strip()
        if not sms_code:
            raise RuntimeError("请输入验证码")
        if not isinstance(session.session, dict) or not session.session:
            raise RuntimeError("缺少 session")
        node = await cls._post(
            "/api/eleme/sms/login",
            {"session": session.session, "smsCode": sms_code},
        )
        cookie = str(node.get("cookie") or "").strip()
        if not cookie:
            raise RuntimeError("未获取到饿了么登录 cookie")
        return ElemeLogin(cookie=cookie)
