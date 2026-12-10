"""Forgejo's HTTP transport, shared by the harness and the task CLI."""
from __future__ import annotations

import datetime
import email.utils
import http.client
import json
import mimetypes
import os
import re
import select
import socket
import ssl
import sys
import time
import urllib.parse
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_DIR = Path("~/.config/forgejo")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
PAGE_SIZE = 50
MAX_PAGES = 200
TIMEOUT_SECONDS = 20.0
UPLOAD_BYTES_PER_SECOND = 4096
READ_ATTEMPTS = 3
USER_AGENT = f"Python-urllib/{sys.version_info.major}.{sys.version_info.minor}"


class ForgejoError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


class ConfigurationError(ForgejoError):
    pass


def read_first_line(path: Path, what: str) -> str:
    try:
        text = path.expanduser().read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigurationError(f"{what}: файла {path} нет") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigurationError(f"{what}: {path} не читается ({type(exc).__name__})") from None
    lines = text.strip().splitlines()
    if not lines or not lines[0].strip():
        raise ConfigurationError(f"{what}: {path} пуст")
    return lines[0].strip()


def read_optional_line(path: Path) -> str:
    return read_first_line(path, str(path.expanduser())) if path.expanduser().exists() else ""


def read_token(path: Path) -> str:
    token = read_first_line(path, "токен")
    if re.search(r"\s", token):
        raise ConfigurationError(f"токен: в {path} пробелы внутри токена")
    return token


def endpoint(raw: str) -> urllib.parse.SplitResult:
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
        port = parsed.port
        if (parsed.hostname and parsed.username is None and parsed.password is None
                and port != 0 and not parsed.query and not parsed.fragment
                and (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS))):
            return parsed
    except ValueError:
        pass
    raise ConfigurationError("адрес сервера: нужен https://<хост>[/путь] (http — только loopback)")


def socks_proxy(raw: str) -> tuple[str, int]:
    host, _, port = raw.strip().rpartition(":")
    host = host.strip("[]")
    if host and re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) < 65536:
        return host, int(port)
    raise ConfigurationError("SOCKS5: нужно <хост>:<порт>")


@dataclass(frozen=True)
class Route:
    proxy: tuple[str, int] | None = None
    direct_hosts: frozenset[str] = frozenset()
    ca_file: Path | None = None


def load_route(api: str, environment: Mapping[str, str] | None = None, *,
               ca_file: str | Path | None = None) -> Route:
    parsed = endpoint(api)
    environment = os.environ if environment is None else environment
    raw_hosts = environment.get("FORGEJO_DIRECT_HOSTS")
    if raw_hosts is None:
        raw_hosts = read_optional_line(CONFIG_DIR / "direct-hosts")
    direct_hosts = frozenset(host.strip().lower().strip("[]") for host in raw_hosts.split(",") if host.strip())
    raw_ca = ca_file or environment.get("FORGEJO_CA_FILE") or read_optional_line(CONFIG_DIR / "ca-file")
    ca_path = Path(raw_ca).expanduser() if raw_ca else None
    if ca_path is not None and (not ca_path.is_file() or not os.access(ca_path, os.R_OK)):
        raise ConfigurationError(f"Forgejo CA: {ca_path} не читается")
    proxy = None
    if parsed.hostname not in LOOPBACK_HOSTS | direct_hosts:
        proxy = socks_proxy(environment.get("FORGEJO_SOCKS") or read_first_line(CONFIG_DIR / "socks", "SOCKS5 (Tor)"))
    return Route(proxy, direct_hosts, ca_path)


class SocksError(OSError):
    pass


def receive(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise SocksError("SOCKS5: прокси закрыл соединение")
        data += chunk
    return data


def socks5_connect(sock: socket.socket, host: str, port: int) -> None:
    sock.sendall(b"\x05\x01\x00")
    if receive(sock, 2) != b"\x05\x00":
        raise SocksError("SOCKS5: прокси не принял подключение без пароля")
    name = host.encode("idna")
    if not 0 < len(name) < 256:
        raise SocksError("SOCKS5: имя хоста не помещается в запрос")
    sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
    version, reply, _, kind = receive(sock, 4)
    if version != 5 or reply != 0:
        raise SocksError(f"SOCKS5: прокси отказал в соединении (код {reply})")
    sizes = {1: 4, 4: 16}
    if kind == 3:
        size = receive(sock, 1)[0]
    elif kind in sizes:
        size = sizes[kind]
    else:
        raise SocksError(f"SOCKS5: неизвестный тип адреса {kind}")
    receive(sock, size + 2)


class SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, *, proxy: tuple[str, int], context: ssl.SSLContext, timeout: float):
        super().__init__(host, port, context=context, timeout=timeout)
        self.proxy = proxy
        self.tls = context

    def connect(self) -> None:
        sock = socket.create_connection(self.proxy, self.timeout)
        try:
            socks5_connect(sock, self.host, self.port)
            self.sock = self.tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def server_date(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def server_detail(raw: bytes) -> str:
    try:
        message = json.loads(raw).get("message")
    except (ValueError, AttributeError):
        return ""
    return message if isinstance(message, str) else ""


def transport_reason(exc: Exception, elapsed: float) -> str:
    if isinstance(exc, http.client.IncompleteRead):
        return f"{type(exc).__name__}: получено {len(exc.partial)} байт за {elapsed:.1f} с"
    if isinstance(exc, http.client.HTTPException):
        return type(exc).__name__
    return str(exc)


class Transport:
    def __init__(self, api: str, token: str, *, route: Route | None = None, ca_file: str | Path | None = None):
        self.base = api.strip().rstrip("/")
        self.token = token
        self._route = route
        self._ca_file = ca_file
        self.link: http.client.HTTPConnection | None = None
        self.server_time: datetime.datetime | None = None
        try:
            self._endpoint = endpoint(self.base)
        except ConfigurationError as exc:
            raise self.configuration_failure(exc.message) from None

    def configuration_failure(self, text: str) -> Exception:
        return ConfigurationError(text)

    def redact(self, text: str) -> str:
        return text.replace(self.token, "<токен>") if self.token else text

    def failure(self, text: str, status: int | None = None) -> Exception:
        return ForgejoError(self.redact(text), status)

    def connection(self) -> http.client.HTTPConnection:
        sock = self.link.sock if self.link is not None else None
        if sock is not None and ((isinstance(sock, ssl.SSLSocket) and sock.pending())
                                 or select.select([sock], [], [], 0)[0]):
            self.disconnect()
        if self.link is None:
            host, port = self._endpoint.hostname or "", self._endpoint.port
            try:
                route = self._route or load_route(self.base, ca_file=self._ca_file)
                if route.proxy is None and host not in LOOPBACK_HOSTS | route.direct_hosts:
                    raise ConfigurationError("SOCKS5: для хоста нет разрешения на прямое подключение")
            except ConfigurationError as exc:
                raise self.configuration_failure(exc.message) from None
            self._route = route
            if self._endpoint.scheme == "http":
                self.link = http.client.HTTPConnection(host, port or 80, timeout=TIMEOUT_SECONDS)
            else:
                context = ssl.create_default_context()
                if route.ca_file is not None:
                    context.load_verify_locations(cafile=str(route.ca_file))
                if route.proxy is not None:
                    self.link = SocksHTTPSConnection(host, port or 443, proxy=route.proxy, context=context,
                                                     timeout=TIMEOUT_SECONDS)
                else:
                    self.link = http.client.HTTPSConnection(host, port or 443, context=context, timeout=TIMEOUT_SECONDS)
        return self.link

    def disconnect(self) -> None:
        if self.link is not None:
            self.link.close()
            self.link = None

    def request(self, method: str, path: str, body: Any = None,
                query: dict[str, Any] | None = None, form: tuple[bytes, str] | None = None) -> Any:
        return self.exchange(method, path, body, query, form)[0]

    def exchange(self, method: str, path: str, body: Any = None, query: dict[str, Any] | None = None,
                 form: tuple[bytes, str] | None = None) -> tuple[Any, http.client.HTTPMessage]:
        url = urllib.parse.urlsplit(self.base + path + ("?" + urllib.parse.urlencode(query) if query else ""))
        target = url.path + ("?" + url.query if url.query else "")
        data, content_type = form if form is not None else \
            (None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json")
        headers = {"Authorization": f"token {self.token}", "Accept": "application/json", "User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = content_type
        attempts = READ_ATTEMPTS if method == "GET" else 1
        timeout = TIMEOUT_SECONDS + (len(data) / UPLOAD_BYTES_PER_SECOND if form is not None and data else 0)
        started = time.monotonic()
        for attempt in range(1, attempts + 1):
            try:
                link = self.connection()
                link.timeout = timeout
                if link.sock is not None:
                    link.sock.settimeout(timeout)
                link.request(method, target, body=data, headers=headers)
                with link.getresponse() as response:
                    raw = response.read()
            except (OSError, ValueError, http.client.HTTPException) as exc:
                self.disconnect()
                if attempt < attempts:
                    continue
                reason = transport_reason(exc, time.monotonic() - started)
                outcome = "сервер недоступен" if method == "GET" else "исход записи неизвестен"
                raise self.failure(f"{method} {path}: {outcome} ({reason}), попыток: {attempts}") from None
            self.server_time = server_date(response.headers.get("Date")) or self.server_time
            if not 200 <= response.status < 300:
                detail = server_detail(raw)
                raise self.failure(f"{method} {path}: HTTP {response.status}{': ' + detail if detail else ''}",
                                   response.status)
            if not raw:
                return None, response.headers
            try:
                return json.loads(raw), response.headers
            except ValueError:
                raise self.failure(f"{method} {path}: ответ не JSON") from None
        raise AssertionError("at least one attempt is required")

    def pages(self, path: str, query: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        previous: list[Any] | None = None
        expected_total = None
        for page in range(1, MAX_PAGES + 1):
            chunk, headers = self.exchange("GET", path, query={**(query or {}), "limit": PAGE_SIZE, "page": page})
            if not isinstance(chunk, list):
                raise self.failure(f"GET {path}: ожидался список")
            total = headers.get("X-Total-Count", "")
            if re.fullmatch(r"[0-9]+", total):
                expected_total = int(total)
            if not chunk:
                if expected_total is not None and len(items) < expected_total:
                    raise self.failure(f"GET {path}: неполный список ({len(items)} из {expected_total})")
                return items
            keys = [item.get("id", item.get("number")) if isinstance(item, dict) else item for item in chunk]
            if keys == previous:
                raise self.failure(f"GET {path}: страница {page} повторяет предыдущую — сервер не листает")
            previous = keys
            items.extend(chunk)
            total = headers.get("X-Total-Count", "")
            if re.fullmatch(r"[0-9]+", total) and len(items) >= int(total):
                return items
        raise self.failure(f"GET {path}: больше {MAX_PAGES} страниц")


def multipart(field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    quoted = filename.replace("\\", "\\\\").replace('"', '\\"')
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{quoted}\"\r\n"
            f"Content-Type: {media_type(filename)}\r\n\r\n").encode("utf-8")
    return head + data + f"\r\n--{boundary}--\r\n".encode("ascii"), f"multipart/form-data; boundary={boundary}"


def media_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"
