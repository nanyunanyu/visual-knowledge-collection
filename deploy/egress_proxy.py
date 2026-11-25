#!/usr/bin/env python3
"""Forward HTTP / HTTPS CONNECT proxy enforcing public-IP egress for sandboxed scripts."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit

ALLOWED_PORTS = {80, 443}
BLOCKED_HOSTNAMES = {
    "localhost",
    "postgres",
    "redis",
    "api",
    "collector",
    "vision",
    "maintenance",
    "beat",
    "frontend",
    "script-sandbox",
    "egress-proxy",
}
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class ProxyBlockedError(ValueError):
    """Raised when an outbound request targets a blocked host, port, or non-public address."""


def _is_public_ip(address_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(address_text.split("%", 1)[0])
    except ValueError:
        return False
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def validate_and_resolve(
    host: str,
    port: int,
    *,
    allow_private: bool = False,
    resolver=socket.getaddrinfo,
) -> tuple[str, list[str]]:
    """Validate target host/port and return pinned addresses safe for connection."""
    cleaned = (host or "").strip().lower().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        raise ProxyBlockedError("Empty target host")
    if port not in ALLOWED_PORTS and not (allow_private and 1 <= port <= 65535):
        raise ProxyBlockedError(f"Port {port} is not allowed")
    if cleaned in BLOCKED_HOSTNAMES or cleaned.endswith((".localhost", ".local", ".internal")):
        raise ProxyBlockedError(f"Blocked internal hostname: {cleaned}")

    try:
        literal = ipaddress.ip_address(cleaned)
    except ValueError:
        if "." not in cleaned:
            raise ProxyBlockedError(f"Single-label hostname blocked: {cleaned}") from None
        literal = None

    if literal is not None:
        if not allow_private and not _is_public_ip(str(literal)):
            raise ProxyBlockedError(f"Blocked non-public IP: {cleaned}")
        return cleaned, [str(literal)]

    try:
        rows = resolver(cleaned, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProxyBlockedError(f"DNS resolution failed for {cleaned}: {exc}") from exc

    addresses = list(dict.fromkeys(row[4][0] for row in rows if row and len(row) >= 5 and row[4]))
    if not allow_private:
        addresses = [addr for addr in addresses if _is_public_ip(addr)]
    if not addresses:
        raise ProxyBlockedError(f"Host resolved to no allowed public IP: {cleaned}")
    return cleaned, addresses


async def _open_pinned_connection(host: str, port: int, *, allow_private: bool = False, timeout: float = 15.0):
    loop = asyncio.get_running_loop()
    _, addresses = await loop.run_in_executor(
        None, lambda: validate_and_resolve(host, port, allow_private=allow_private)
    )
    last_error: Exception | None = None
    for addr in addresses:
        try:
            return await asyncio.wait_for(asyncio.open_connection(addr, port), timeout=timeout)
        except OSError as exc:
            last_error = exc
    raise ProxyBlockedError(f"Connection failed for {host}:{port}: {last_error}")


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def _send_error(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    body = message.encode("utf-8", errors="replace")
    header = (
        f"HTTP/1.1 {status} {message}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(header + body)
    await writer.drain()


def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
    text = authority.strip()
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            raise ProxyBlockedError("Malformed IPv6 host")
        host = text[1:end]
        rest = text[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") else default_port
        return host, port
    if ":" in text:
        host, port_text = text.rsplit(":", 1)
        return host, int(port_text)
    return text, default_port


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, allow_private: bool = False) -> None:
    remote_reader = remote_writer = None
    try:
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
        writer.close()
        return

    try:
        lines = raw_head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) != 3:
            await _send_error(writer, 400, "Bad Request")
            return
        method, target, version = parts
        headers: list[tuple[str, str]] = []
        content_length = 0
        for line in lines[1:]:
            if not line:
                continue
            if ":" not in line:
                continue
            name, value = line.split(":", 1)
            key = name.strip().lower()
            if key == "content-length":
                content_length = max(0, int(value.strip()))
            if key not in HOP_BY_HOP_HEADERS:
                headers.append((name.strip(), value.strip()))

        if method.upper() == "CONNECT":
            host, port = _parse_host_port(target, 443)
            remote_reader, remote_writer = await _open_pinned_connection(host, port, allow_private=allow_private)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_relay(reader, remote_writer), _relay(remote_reader, writer))
            return

        parsed = urlsplit(target)
        if parsed.scheme not in {"http"} or not parsed.hostname:
            await _send_error(writer, 400, "Only http URLs or CONNECT supported")
            return
        port = parsed.port or 80
        host = parsed.hostname
        remote_reader, remote_writer = await _open_pinned_connection(host, port, allow_private=allow_private)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        out_headers = [f"{method} {path} {version}"]
        has_host = any(k.lower() == "host" for k, _ in headers)
        if not has_host:
            out_headers.append(f"Host: {parsed.netloc}")
        for name, value in headers:
            out_headers.append(f"{name}: {value}")
        out_headers.append("Connection: close")
        remote_writer.write(("\r\n".join(out_headers) + "\r\n\r\n").encode("latin-1"))
        if content_length:
            body = await asyncio.wait_for(reader.readexactly(min(content_length, 10_000_000)), timeout=30.0)
            remote_writer.write(body)
        await remote_writer.drain()
        await _relay(remote_reader, writer)
    except ProxyBlockedError as exc:
        await _send_error(writer, 403, str(exc))
    except Exception:
        try:
            await _send_error(writer, 502, "Upstream proxy error")
        except OSError:
            pass
    finally:
        for stream in (writer, remote_writer):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


async def serve(host: str = "0.0.0.0", port: int = 3128, *, allow_private: bool = False) -> None:
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, allow_private=allow_private),
        host,
        port,
        limit=1024 * 1024,
    )
    async with server:
        await server.serve_forever()


def main() -> None:
    host = os.getenv("PROXY_HOST", "0.0.0.0")
    port = int(os.getenv("PROXY_PORT", "3128"))
    allow_private = os.getenv("ALLOW_PRIVATE_HOSTS", "0").strip().lower() in {"1", "true", "yes", "on"}
    asyncio.run(serve(host, port, allow_private=allow_private))


if __name__ == "__main__":
    main()
