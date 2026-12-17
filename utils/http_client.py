from __future__ import annotations

import asyncio

import httpx

from .config import get_socks_proxy_url

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_UNSET = object()


def create_async_client(
    proxy: str | None = None, *, timeout: float = 60.0, follow_redirects: bool = False
) -> httpx.AsyncClient:
    """创建由调用方负责关闭的客户端，共用代理、UA 和直连规则。"""
    kwargs: dict = {
        "timeout": httpx.Timeout(timeout, connect=20.0),
        "follow_redirects": follow_redirects,
        "headers": {"User-Agent": DEFAULT_UA},
        "trust_env": False,
    }
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


class _HttpClient:
    """配置变更后按当前 SOCKS 代理重建，其它模块持有本对象引用仍然有效。"""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._direct: httpx.AsyncClient | None = None
        self._proxy: object = _UNSET
        self._retired: list[httpx.AsyncClient] = []

    def _get_client(self) -> httpx.AsyncClient:
        proxy = get_socks_proxy_url()
        if self._client is None or self._client.is_closed or proxy != self._proxy:
            client = create_async_client(proxy)
            if self._client is not None:
                # 旧客户端可能仍有请求，卸载时统一关闭。
                self._retired.append(self._client)
            self._proxy = proxy
            self._client = client
        return self._client

    @property
    def no_proxy(self) -> httpx.AsyncClient:
        """不走 SOCKS。本机服务用，避免 host.docker.internal 被代理解析。"""
        if self._direct is None or self._direct.is_closed:
            self._direct = create_async_client(None)
        return self._direct

    async def aclose(self) -> None:
        """释放连接池；热重载后仍可按需重新创建。"""
        clients = [*self._retired, self._client, self._direct]
        self._retired = []
        self._client = self._direct = None
        self._proxy = _UNSET
        results = await asyncio.gather(
            *(client.aclose() for client in clients if client is not None and not client.is_closed),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def __getattr__(self, name: str):
        return getattr(self._get_client(), name)


http_client = _HttpClient()


def curl_session(**kwargs):
    """curl_cffi Session；配置了 SOCKS 时代入 proxy。"""
    from curl_cffi import requests as cf_requests

    if "proxy" not in kwargs:
        proxy = get_socks_proxy_url()
        if proxy:
            kwargs["proxy"] = proxy
    kwargs.setdefault("impersonate", "chrome")
    return cf_requests.Session(**kwargs)
