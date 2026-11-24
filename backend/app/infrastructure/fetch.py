from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from typing import Any
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener, getproxies
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from .. import constants
from .. import config as config_store
from . import provider


def is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code in {408, 425, 429, 500, 502, 503, 504}
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            return False
        return isinstance(reason, (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException))
    return isinstance(exc, (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException))

def _host_allowed(url_or_host: str, allowed_hosts: set[str], extra_hosts: set[str] | None = None) -> bool:
    target = (url_or_host or "").strip()
    if not target:
        return False
    parsed = urlparse(target if "//" in target else f"//{target}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    for item in (extra_hosts or set()):
        if host == (item or "").lower().rstrip("."):
            return True
    for raw in allowed_hosts:
        allowed = (raw or "").lower().rstrip(".")
        if not allowed:
            continue
        if host == allowed or host.endswith("." + allowed):
            return True
        # 同站兄弟子域（如来源 www.example.org，图片在 static.example.org）
        if allowed.count(".") >= 2 and host.count(".") >= 2 and host.split(".")[-2:] == allowed.split(".")[-2:]:
            return True
    return False

def _uses_system_proxy() -> bool:
    proxies = getproxies()
    return bool(proxies.get("http") or proxies.get("https") or proxies.get("all"))

def _fetch_timed_out(exc: URLError) -> bool:
    reason = exc.reason
    return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()

def _source_destination(url: str, allowed_hosts: set[str], extra_hosts: set[str] | None = None, *,
                        public_only: bool = False, resolve: bool = True) -> tuple[str, tuple[str, ...]]:
    """Check the request scope and resolve a source before opening its connection."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("只允许 HTTP(S) 公共网页")
    host = parsed.hostname.lower().rstrip(".")
    port = 443 if parsed.scheme == "https" else 80
    if public_only:
        if parsed.username is not None or parsed.password is not None or "\\" in url:
            raise ValueError("公开采集链接不能包含用户信息或反斜杠")
        if parsed.port not in {None, port}:
            raise ValueError("公开采集只允许标准 HTTP(S) 端口")
        in_scope = host in allowed_hosts or host in (extra_hosts or set())
    else:
        in_scope = _host_allowed(url, allowed_hosts, extra_hosts)
    if not in_scope:
        raise ValueError("链接跳转至所选来源域名之外，已阻止")
    if not resolve:
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None and not literal.is_global and (public_only or not config_store._collector_options()["allow_private_hosts"]):
            raise ValueError("来源解析到非公网地址，已阻止访问")
        return host, ()
    try:
        addresses = tuple(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, parsed.port or port, type=socket.SOCK_STREAM)))
    except OSError as exc:
        raise ValueError(f"无法解析来源主机：{exc}") from exc
    if public_only or not config_store._collector_options()["allow_private_hosts"]:
        # A public site can also resolve to a non-routable address, such as 2001::1.
        # Connect only to the public addresses. Block the host when none remain.
        addresses = tuple(address for address in addresses if ipaddress.ip_address(address).is_global)
        if not addresses:
            raise ValueError("来源解析到非公网地址，已阻止访问")
    return host, addresses

def _safe_public_host(url: str, allowed_hosts: set[str], extra_hosts: set[str] | None = None, *,
                      public_only: bool = False) -> str:
    return _source_destination(url, allowed_hosts, extra_hosts, public_only=public_only)[0]

def _source_opener(redirect_handler, context, addresses: tuple[str, ...] = ()):
    if not addresses:
        return build_opener(redirect_handler, HTTPSHandler(context=context))

    def pinned_connection(connection_type):
        def make_connection(host, **kwargs):
            connection = connection_type(host, **kwargs)

            def connect_to_address(destination, timeout, source_address):
                # Keep the original hostname for Host and TLS verification. DNS cannot
                # substitute a different address between validation and the connection.
                last_error = None
                deadline = time.monotonic() + timeout
                for address in addresses:
                    try:
                        return socket.create_connection((address, destination[1]),
                                                        max(0.01, deadline - time.monotonic()), source_address)
                    except OSError as exc:
                        last_error = exc
                raise last_error or OSError("未找到可用公网地址")

            connection._create_connection = connect_to_address
            return connection
        return make_connection

    class PinnedHTTP(HTTPHandler):
        def http_open(self, request):
            return self.do_open(pinned_connection(http.client.HTTPConnection), request)

    class PinnedHTTPS(HTTPSHandler):
        def https_open(self, request):
            return self.do_open(pinned_connection(http.client.HTTPSConnection), request, context=context)

    return build_opener(ProxyHandler({}), redirect_handler, PinnedHTTP(), PinnedHTTPS(context=context))

def _bounded_fetch(url: str, hosts: set[str], limit: int = 3_000_000, extra_hosts: set[str] | None = None,
                   credentials: dict[str, Any] | None = None, policy: str | None = None, *,
                   public_only: bool = False, before_redirect=None, verify_tls: bool = True) -> tuple[bytes, str, str]:
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    # Never send source credentials over an unauthenticated TLS connection.
    if verify_tls or credentials:
        context = provider._verified_tls_context()
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    via_proxy = _uses_system_proxy()
    ordinary_opener = _source_opener(NoRedirect(), context)
    policy = policy or config_store._collector_policy()
    current = url
    redirects = 0
    retried_timeout = False
    retried_rate_limit = False
    while redirects < 4:
        host, addresses = _source_destination(
            current, hosts, extra_hosts, public_only=public_only, resolve=not via_proxy)
        opener = ordinary_opener if via_proxy or not public_only else _source_opener(NoRedirect(), context, addresses)
        headers = {
            "User-Agent": constants.BROWSER_USER_AGENT,
            "Accept": "text/html,application/json,application/xml,image/*,application/pdf;q=0.8,*/*;q=0.2",
        }
        if credentials:
            for key, value in (credentials.get("headers") or {}).items():
                if isinstance(key, str) and isinstance(value, str) and key.lower() not in {"host", "content-length"}:
                    headers[key] = value
            if credentials.get("cookies"):
                headers["Cookie"] = str(credentials["cookies"])
        request = Request(current, headers=headers)
        try:
            response = opener.open(request, timeout=constants.FETCH_TIMEOUT)
        except HTTPError as exc:
            if exc.code in {301,302,303,307,308}:
                location=exc.headers.get("Location")
                if not location: raise ValueError("来源返回无效重定向") from exc
                current=urljoin(current,location)
                _source_destination(current, hosts, extra_hosts, public_only=public_only, resolve=not via_proxy)
                if before_redirect:
                    before_redirect(current)
                redirects += 1
                continue
            if exc.code == 429 and not retried_rate_limit:
                retried_rate_limit = True
                time.sleep(1.5)
                continue
            if exc.code in {401, 403, 429}:
                if policy == "strict":
                    raise ValueError(f"来源要求授权或限流（HTTP {exc.code}），已停止") from exc
                raise ValueError(f"来源拒绝访问（HTTP {exc.code}）；未提供有效凭据，记录为硬失败") from exc
            raise
        except URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise ValueError(f"来源 {host} 的 HTTPS 证书验证失败；请检查网站证书链或网络代理的根证书配置") from exc
            if _fetch_timed_out(exc) and not retried_timeout:
                retried_timeout = True
                continue
            raise
        with response:
            final = response.geturl()
            _source_destination(final, hosts, extra_hosts, public_only=public_only, resolve=not via_proxy)
            content_type = response.headers.get_content_type()
            payload = response.read(limit + 1)
            if len(payload) > limit: raise ValueError(f"来源响应超过大小上限（{limit:,} 字节）")
            return payload, content_type, final
    raise ValueError("来源重定向过多")
