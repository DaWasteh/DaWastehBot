"""Integrierte, gehärtete Internet-Recherche für PandaBot (in-process).

Portiert die Sicherheitsarchitektur aus ``llama-mcp/internet_recherche.py`` direkt
in den Bot – es muss kein separater MCP-Server gestartet werden und es existiert
KEINERLEI Dateisystem-Zugriff.

Sicherheitsarchitektur:
- Nur HTTP GET, kein Dateisystem-Zugriff, keine Downloads/Executables.
- Zero-TOCTOU Socket-Validierung (``_SafeSyncBackend``) gegen SSRF & DNS-Rebinding
  (blockiert RFC1918, Loopback, Link-Local/Cloud-Metadata, CGNAT, IPv6-Mapped,
  6to4/Teredo, POSIX inet_aton Hex/Oktal/Dezimal-Encodings, IDNA/Fullwidth-Bypasses).
- Stream-Safe IP-Schutz (Default ON): fragt ausschließlich feste Such-APIs ab
  (DuckDuckGo, Wikipedia, News, GitHub API, arXiv, GESTIS) mit ``follow_links=False``
  und öffnet NIEMALS beliebige Zuschauer-URLs aus dem Chat – deine private Heim-IP
  kann so nicht an fremde Webserver geleakt werden.
- Alle Titel und Snippets laufen durch ``security.sanitize_for_prompt()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import socket
import threading
import unicodedata
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from time import time
from urllib.parse import quote, unquote, urljoin, urlparse

import httpcore
import httpx
from bs4 import BeautifulSoup

try:
    from ddgs import DDGS
except ImportError:  # pragma: no cover - optional fallback
    DDGS = None  # type: ignore[assignment, misc]

from security import sanitize_for_prompt, sanitize_untrusted_text

LOGGER = logging.getLogger("pandabot.research")

# --------------------------------------------------------------------------- #
#  Sicherheitslimits & Blocklisten (identisch zu llama-mcp/internet_recherche)
# --------------------------------------------------------------------------- #

MAX_RESULT_LENGTH = 3000
MAX_SEARCH_RESULTS = 4
HTTP_TIMEOUT = 10
MAX_RESPONSE_SIZE = 500_000  # 500 KB
MAX_HTML_PARSE_SIZE = 200_000  # 200 KB
REQUESTS_PER_WINDOW = 25
WINDOW_SECONDS = 60
DNS_CACHE_SECONDS = 30
MAX_REDIRECTS = 3

ALLOWED_SCHEMAS = {"http", "https"}
ALLOWED_PORTS = {None, 80, 443}
ALLOWED_SOURCES = frozenset(
    {"duckduckgo", "wikipedia", "news", "github", "arxiv", "gesti", "weather"}
)

_PROTECTED_NETWORKS = [
    ip_network("10.0.0.0/8"),
    ip_network("172.16.0.0/12"),
    ip_network("192.168.0.0/16"),
    ip_network("127.0.0.0/8"),
    ip_network("169.254.0.0/16"),
    ip_network("0.0.0.0/8"),
    ip_network("100.64.0.0/10"),
    ip_network("192.0.2.0/24"),
    ip_network("198.18.0.0/15"),
    ip_network("198.51.100.0/24"),
    ip_network("203.0.113.0/24"),
    ip_network("::/128"),
    ip_network("::1/128"),
    ip_network("64:ff9b::/96"),
    ip_network("fc00::/7"),
    ip_network("fe80::/10"),
]

BLOCKED_DOMAINS = frozenset(
    {
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
        "pastebin.com",
        "gist.github.com",
        "gist.githubusercontent.com",
        "hastebin.com",
        "paste.ee",
        "0bin.net",
        "dpaste.com",
        "termbin.com",
        "0x0.st",
        "transfer.sh",
        "file.io",
        "temp.sh",
        "rentry.co",
        "rentry.org",
        "paste.rs",
        "ix.io",
        "sprunge.us",
        "dumpz.org",
        "paste.org.ru",
        "pastelink.net",
        "controlc.com",
        "paste.debian.net",
        "paste.centos.org",
        "raw.githubusercontent.com",
        "huggingface.co",
        "cdn.jsdelivr.net",
        "unpkg.com",
        "jsdelivr.net",
        "codepen.io",
    }
)

BLOCKED_DOMAIN_SUFFIXES = (
    ".internal",
    ".local",
    ".private",
    ".corp",
    ".home",
    ".lan",
    ".onion",
    ".i2p",
    ".localhost",
    ".test",
    ".example",
    ".invalid",
)

BLOCKED_EXTENSIONS = frozenset(
    {
        ".exe",
        ".dll",
        ".so",
        ".msi",
        ".bat",
        ".cmd",
        ".ps1",
        ".sh",
        ".bash",
        ".zsh",
        ".com",
        ".scr",
        ".pif",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".lnk",
        ".reg",
        ".inf",
        ".scf",
        ".cpl",
        ".sys",
        ".drv",
        ".ocx",
        ".jar",
        ".app",
        ".dmg",
        ".pkg",
        ".apk",
        ".deb",
        ".rpm",
        ".cab",
        ".iso",
        ".img",
        ".wasm",
        ".py",
        ".pl",
        ".rb",
        ".bin",
        ".elf",
        ".out",
    }
)

_LOCALHOST_HOSTNAMES = frozenset(
    {
        "localhost",
        "0.0.0.0",
        "127.0.0.1",
        "::1",
        "::",
        "ip6-localhost",
        "ip6-loopback",
    }
)

_IDNA_DOTS_TABLE = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_XML_DANGEROUS_DECL_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
RESEARCH_USER_AGENT = "DaWastehBot-Research/2.0 (+https://github.com/DaWasteh/DaWastehBot)"
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


# --------------------------------------------------------------------------- #
#  URL-, Hostname- & IP-Validierung
# --------------------------------------------------------------------------- #


def _normalize_hostname(raw_hostname: str) -> str | None:
    if not raw_hostname:
        return None
    host = (
        unicodedata.normalize("NFKC", raw_hostname).translate(_IDNA_DOTS_TABLE).lower().rstrip(".")
    )
    if not host:
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return None
    return host or None


def _is_ipv4_literal(hostname: str) -> bool:
    return re.match(r"^\d{1,3}(\.\d{1,3}){3}$", hostname) is not None


def _parse_ipv4_part(part: str) -> int | None:
    if not part:
        return None
    low = part.lower()
    try:
        if low.startswith("0x"):
            if len(low) <= 2 or not all(c in "0123456789abcdef" for c in low[2:]):
                return None
            return int(low, 16)
        if len(low) > 1 and low.startswith("0"):
            if not all(c in "01234567" for c in low):
                return None
            return int(low, 8)
        if not low.isdigit():
            return None
        return int(low, 10)
    except ValueError:
        return None


def _decode_ip_hostname(hostname: str) -> str | None:
    if not hostname or ":" in hostname:
        return None
    parts = hostname.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    if len(parts) == 4 and all(
        p.isdigit() and (len(p) == 1 or not p.startswith("0")) for p in parts
    ):
        return None

    nums: list[int] = []
    for p in parts:
        val = _parse_ipv4_part(p)
        if val is None:
            return None
        nums.append(val)

    if len(nums) == 1:
        n = nums[0]
        return str(IPv4Address(n)) if 0 <= n <= 0xFFFFFFFF else None
    if len(nums) == 2:
        a, b = nums
        return str(IPv4Address((a << 24) | b)) if 0 <= a <= 0xFF and 0 <= b <= 0xFFFFFF else None
    if len(nums) == 3:
        a, b, c = nums
        if 0 <= a <= 0xFF and 0 <= b <= 0xFF and 0 <= c <= 0xFFFF:
            return str(IPv4Address((a << 24) | (b << 16) | c))
        return None
    a, b, c, d = nums
    if all(0 <= x <= 0xFF for x in (a, b, c, d)):
        return f"{a}.{b}.{c}.{d}"
    return None


def _is_ipv6_literal(hostname: str) -> bool:
    return ":" in hostname


def _is_ip_literal(hostname: str) -> bool:
    return _is_ipv4_literal(hostname) or _is_ipv6_literal(hostname)


def is_private_ip(hostname: str) -> bool:
    """Prüft, ob hostname eine private/nicht-öffentliche IP-Adresse ist (fail-closed)."""
    if not hostname:
        return True
    cleaned = hostname.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        addr = ip_address(cleaned)
        if isinstance(addr, IPv6Address):
            if addr.ipv4_mapped is not None and is_private_ip(str(addr.ipv4_mapped)):
                return True
            if addr.sixtofour is not None and is_private_ip(str(addr.sixtofour)):
                return True
            if addr.teredo is not None and (
                is_private_ip(str(addr.teredo[0])) or is_private_ip(str(addr.teredo[1]))
            ):
                return True
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
            or not addr.is_global
        ):
            return True
        return any(addr in network for network in _PROTECTED_NETWORKS)
    except ValueError:
        return False


def _resolve_public_ips(hostname: str, port: int | None = None) -> list[str]:
    if not hostname:
        return []
    if _is_ip_literal(hostname):
        return [] if is_private_ip(hostname) else [hostname]
    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        if not addr_info:
            return []
        ips: list[str] = []
        for info in addr_info:
            ip_str = str(info[4][0])
            if "%" in ip_str:
                ip_str = ip_str.split("%", 1)[0]
            if is_private_ip(ip_str):
                LOGGER.warning("DNS-Auflösung zeigt auf private IP: %s -> %s", hostname, ip_str)
                return []
            if ip_str not in ips:
                ips.append(ip_str)
        return ips
    except (socket.gaierror, socket.herror, OSError) as exc:
        LOGGER.warning("DNS-Auflösung fehlgeschlagen für %s: %s", hostname, exc)
        return []


def resolve_and_verify(hostname: str) -> bool:
    return bool(_resolve_public_ips(hostname))


def _has_control_chars(value: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)


def is_safe_url(url: str) -> bool:
    """Prüft Schema, Port, Hostname, IP-Encodings, Blocklisten & Endungen."""
    try:
        if not url or _has_control_chars(url):
            return False
        parsed = urlparse(url)
        if parsed.scheme not in ALLOWED_SCHEMAS:
            return False
        if not parsed.hostname:
            return False
        if parsed.username or parsed.password or "@" in parsed.netloc or "\\" in parsed.netloc:
            return False
        try:
            port = parsed.port
        except ValueError:
            return False
        if port not in ALLOWED_PORTS:
            return False
        hostname = _normalize_hostname(parsed.hostname)
        if not hostname:
            return False
        if hostname in _LOCALHOST_HOSTNAMES:
            return False
        if _is_ip_literal(hostname) and is_private_ip(hostname):
            return False
        decoded = _decode_ip_hostname(hostname)
        if decoded is not None and is_private_ip(decoded):
            return False
        if "." not in hostname and not _is_ipv6_literal(hostname) and decoded is None:
            return False
        for blocked in BLOCKED_DOMAINS:
            if hostname == blocked or hostname.endswith("." + blocked):
                return False
        if hostname.endswith(BLOCKED_DOMAIN_SUFFIXES):
            return False
        path_lower = parsed.path.lower()
        return all(not path_lower.endswith(ext) for ext in BLOCKED_EXTENSIONS)
    except Exception:  # noqa: BLE001
        return False


def _hostname_matches(url: str, domain: str) -> bool:
    try:
        hostname = (urlparse(url).hostname or "").lower().rstrip(".")
        domain = domain.lower()
        return hostname == domain or hostname.endswith("." + domain)
    except Exception:  # noqa: BLE001
        return False


def safe_parse_xml(xml_text: str):
    """Parst XML mit Schutz gegen DOCTYPE/ENTITY (XXE / Billion Laughs)."""
    if not xml_text or _XML_DANGEROUS_DECL_RE.search(xml_text):
        return None
    from xml.etree import ElementTree

    try:
        return ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return None


def sanitize_html_to_text(html_content: str, max_length: int = MAX_RESULT_LENGTH) -> str:
    try:
        if len(html_content) > MAX_HTML_PARSE_SIZE:
            html_content = html_content[:MAX_HTML_PARSE_SIZE]
        soup = BeautifulSoup(html_content, "html.parser")
        for tag in soup.find_all(
            [
                "script",
                "style",
                "noscript",
                "iframe",
                "object",
                "embed",
                "form",
                "input",
                "textarea",
                "button",
                "link",
                "meta",
                "base",
                "svg",
            ]
        ):
            tag.decompose()
        for tag in soup.find_all(True):
            tag.attrs = {}
        text = soup.get_text(separator="\n", strip=True)
        text = re.sub(r"\n{3,}", "\n\n", text)
        if len(text) > max_length:
            text = text[:max_length] + "\n... [gekürzt]"
        return text
    except Exception as exc:  # noqa: BLE001
        return f"[HTML-Parse-Fehler: {exc}]"


# --------------------------------------------------------------------------- #
#  Rate-Limiter & Zero-TOCTOU SafeHttpClient
# --------------------------------------------------------------------------- #


class RateLimiter:
    def __init__(
        self,
        max_requests: int = REQUESTS_PER_WINDOW,
        window_seconds: int = WINDOW_SECONDS,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time()
        with self._lock:
            while self.requests and self.requests[0] < now - self.window_seconds:
                self.requests.popleft()
            if len(self.requests) >= self.max_requests:
                return False
            self.requests.append(now)
            return True

    def remaining(self) -> int:
        now = time()
        with self._lock:
            while self.requests and self.requests[0] < now - self.window_seconds:
                self.requests.popleft()
            return max(0, self.max_requests - len(self.requests))

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()


_GLOBAL_RATE_LIMITER = RateLimiter()


class _SafeSyncBackend(httpcore.SyncBackend):
    """Zero-TOCTOU Socket-Backend: DNS auflösen, IP prüfen, direkt zur validierten IP verbinden."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        ips = _resolve_public_ips(host, port)
        if not ips:
            raise httpcore.ConnectError(
                f"Verbindung zu privater/ungültiger Adresse blockiert: {host}"
            )
        last_err: Exception | None = None
        for ip_str in ips:
            try:
                return super().connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_err = exc
        raise last_err or httpcore.ConnectError(f"Verbindung fehlgeschlagen: {host}")


class SafeHttpClient:
    """Sicherer HTTP-GET-Client mit Limits und Zero-TOCTOU DNS-Rebinding-Schutz."""

    _REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

    def __init__(self, timeout: int = HTTP_TIMEOUT) -> None:
        self.timeout = timeout
        limits = httpx.Limits(max_connections=5, max_keepalive_connections=2)
        transport = httpx.HTTPTransport(limits=limits)
        transport._pool._network_backend = _SafeSyncBackend()  # type: ignore[attr-defined]
        self.session = httpx.Client(
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": RESEARCH_USER_AGENT},
            transport=transport,
        )
        self._verified_hosts: dict[str, float] = {}
        self._dns_lock = threading.Lock()

    def _verify_host_fresh(self, hostname: str) -> bool:
        with self._dns_lock:
            now = time()
            cached = self._verified_hosts.get(hostname)
            if cached is not None and (now - cached) < DNS_CACHE_SECONDS:
                return True
            if not resolve_and_verify(hostname):
                return False
            self._verified_hosts[hostname] = now
            return True

    @staticmethod
    def _get_peer_ip(response: httpx.Response) -> str | None:
        try:
            stream = response.extensions.get("network_stream")
            if stream is None:
                return None
            addr = stream.get_extra_info("server_addr")
            if addr:
                ip_str = str(addr[0])
                if "%" in ip_str:
                    ip_str = ip_str.split("%", 1)[0]
                return ip_str
        except Exception:  # noqa: BLE001
            return None
        return None

    @staticmethod
    def _read_capped(response: httpx.Response, max_size: int) -> bytes | None:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes(chunk_size=65536):
            total += len(chunk)
            if total > max_size:
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    def _check_response(self, response: httpx.Response, max_size: int) -> bool:
        response_host = response.url.host
        if response_host and _is_ip_literal(response_host) and is_private_ip(response_host):
            return False
        if len(response.content) > max_size:
            return False
        content_type = response.headers.get("content-type", "").lower()
        if not any(t in content_type for t in ("text/html", "text/plain", "xml", "json")):
            return False
        disposition = response.headers.get("content-disposition", "").lower()
        if "attachment" in disposition:
            matches: list[str] = []
            for m in re.finditer(r'filename\*?\s*=\s*(?:"([^"]+)"|([^;]+))', disposition):
                raw_name = (m.group(1) or m.group(2) or "").strip()
                if "''" in raw_name:
                    raw_name = raw_name.split("''", 1)[1]
                matches.append(unquote(raw_name).strip().strip("\"'"))
            candidates = matches or [disposition]
            for candidate in candidates:
                if any(candidate.endswith(ext) for ext in BLOCKED_EXTENSIONS):
                    return False
        return True

    def _safe_get(
        self,
        url: str,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        max_size: int = MAX_RESPONSE_SIZE,
    ) -> httpx.Response | None:
        req_headers = dict(headers) if headers else None
        for _hop in range(MAX_REDIRECTS + 1):
            if not is_safe_url(url):
                return None
            parsed_cur = urlparse(url)
            hostname = _normalize_hostname(parsed_cur.hostname or "") or ""
            if not hostname or not self._verify_host_fresh(hostname):
                return None
            try:
                with self.session.stream("GET", url, params=params, headers=req_headers) as resp:
                    peer_ip = self._get_peer_ip(resp)
                    if peer_ip and is_private_ip(peer_ip):
                        return None
                    if resp.status_code in self._REDIRECT_CODES:
                        location = resp.headers.get("location", "")
                        if not location:
                            return None
                        next_url = urljoin(url, location)
                        parsed_next = urlparse(next_url)
                        if req_headers and (
                            parsed_next.scheme != parsed_cur.scheme
                            or (parsed_next.hostname or "").lower()
                            != (parsed_cur.hostname or "").lower()
                            or parsed_next.port != parsed_cur.port
                        ):
                            req_headers = {
                                k: v
                                for k, v in req_headers.items()
                                if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                            }
                        url = next_url
                        params = None
                        continue
                    if not (200 <= resp.status_code < 300):
                        return None
                    content_length = resp.headers.get("content-length", "")
                    if content_length.isdigit() and int(content_length) > max_size:
                        return None
                    body = self._read_capped(resp, max_size)
                    if body is None:
                        return None
                    resp._content = body
                if not self._check_response(resp, max_size):
                    return None
                return resp
            except Exception:  # noqa: BLE001
                return None
        return None

    def fetch(
        self,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        max_size: int = MAX_RESPONSE_SIZE,
    ) -> str | None:
        resp = self._safe_get(url, params=params, headers=headers, max_size=max_size)
        return str(resp.text) if resp is not None else None

    def fetch_json(
        self,
        url: str,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        max_size: int = MAX_RESPONSE_SIZE,
    ) -> object | None:
        resp = self._safe_get(url, params=params, headers=headers, max_size=max_size)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def close(self) -> None:
        self.session.close()


# --------------------------------------------------------------------------- #
#  Suchmaschinen (alle nur über feste APIs, keine fremden Chat-Links!)
# --------------------------------------------------------------------------- #


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    source: str


class DuckDuckGoSearcher:
    def search(self, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchResult]:
        if DDGS is None:
            return []
        try:
            results: list[SearchResult] = []
            ddgs = DDGS()
            for r in ddgs.text(query, max_results=max_results):
                url = str(r.get("href", ""))
                if url and is_safe_url(url):
                    results.append(
                        SearchResult(
                            title=str(r.get("title", "")),
                            url=url,
                            snippet=str(r.get("body", "")),
                            source="duckduckgo",
                        )
                    )
            return results
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("DuckDuckGo-Fehler: %s", exc)
            return []


class NewsSearcher:
    def search(self, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchResult]:
        if DDGS is None:
            return []
        try:
            results: list[SearchResult] = []
            ddgs = DDGS()
            for r in ddgs.news(query, max_results=max_results):
                url = str(r.get("url", ""))
                if url and is_safe_url(url):
                    results.append(
                        SearchResult(
                            title=str(r.get("title", "")),
                            url=url,
                            snippet=str(r.get("body", "")),
                            source="news",
                        )
                    )
            return results
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("News-Suche-Fehler: %s", exc)
            return []


class WikipediaSearcher:
    WIKI_API_URL = "https://{lang}.wikipedia.org/w/api.php"

    def __init__(self, http_client: SafeHttpClient) -> None:
        self.client = http_client

    def search(
        self, query: str, max_results: int = MAX_SEARCH_RESULTS, language: str | None = None
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        langs = [language] if language in ("de", "en") else ["de", "en"]
        for lang in langs:
            if len(results) >= max_results:
                break
            data = self.client.fetch_json(
                self.WIKI_API_URL.format(lang=lang),
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": min(max_results - len(results), 4),
                    "format": "json",
                    "srprop": "snippet|title",
                },
            )
            if not isinstance(data, dict):
                continue
            for term in data.get("query", {}).get("search", []):
                title = str(term.get("title", ""))
                snippet = re.sub(r"<[^>]+>", "", str(term.get("snippet", "")))
                snippet = re.sub(r"\s+", " ", html.unescape(snippet)).strip()
                slug = quote(title.replace(" ", "_"), safe="()_:")
                results.append(
                    SearchResult(
                        title=title,
                        url=f"https://{lang}.wikipedia.org/wiki/{slug}",
                        snippet=snippet,
                        source=f"wikipedia({lang})",
                    )
                )
                if len(results) >= max_results:
                    break
        return results[:max_results]


class GitHubSearcher:
    GITHUB_API = "https://api.github.com/search/repositories"

    def __init__(self, http_client: SafeHttpClient) -> None:
        self.client = http_client

    def search(self, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchResult]:
        data = self.client.fetch_json(
            self.GITHUB_API,
            params={"q": query, "per_page": min(max_results, 5)},
            headers={"Accept": "application/vnd.github+json"},
        )
        if not isinstance(data, dict):
            return []
        results: list[SearchResult] = []
        for item in (data.get("items") or [])[:max_results]:
            url = str(item.get("html_url", ""))
            if url and is_safe_url(url):
                title = str(item.get("full_name", ""))
                stars = item.get("stargazers_count", 0)
                desc = str(item.get("description") or "")
                results.append(
                    SearchResult(
                        title=title,
                        url=url,
                        snippet=f"{desc} [★ {stars}]".strip(),
                        source="github",
                    )
                )
        return results


class ArXivSearcher:
    ARXIV_API = "https://export.arxiv.org/api/query"

    def __init__(self, http_client: SafeHttpClient) -> None:
        self.client = http_client

    def search(self, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchResult]:
        xml_text = self.client.fetch(
            self.ARXIV_API,
            params={
                "search_query": f"all:{query}",
                "start": 0,
                "max_results": min(max_results, 5),
            },
        )
        if not xml_text:
            return []
        root = safe_parse_xml(xml_text)
        if root is None:
            return []
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        results: list[SearchResult] = []
        for entry in root.findall(".//atom:entry", ns)[:max_results]:
            title = (entry.findtext("atom:title", "", ns) or "").strip().replace("\n", " ")
            summary = re.sub(
                r"\s+", " ", html.unescape((entry.findtext("atom:summary", "", ns) or "").strip())
            )
            entry_id = (entry.findtext("atom:id", "", ns) or "").strip()
            if entry_id and is_safe_url(entry_id):
                results.append(
                    SearchResult(title=title, url=entry_id, snippet=summary[:350], source="arxiv")
                )
        return results


class GESTISearcher:
    GESTIS_API_URL = "https://gestis-api.dguv.de/api/search/{lang}"
    GESTIS_WEB_URL = "https://gestis.dguv.de/data"
    _CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")

    def __init__(self, http_client: SafeHttpClient) -> None:
        self.client = http_client

    def search(self, query: str, max_results: int = MAX_SEARCH_RESULTS) -> list[SearchResult]:
        q = query.strip()
        if not q:
            return []
        param_key = "cas_nr" if self._CAS_RE.match(q) else "stoffname"
        results: list[SearchResult] = []
        for lang in ("de", "en"):
            data = self.client.fetch_json(
                self.GESTIS_API_URL.format(lang=lang),
                params={param_key: q},
            )
            if not isinstance(data, list) or not data:
                continue
            for item in data[:max_results]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                zvg = str(item.get("zvg_nr") or "").strip()
                cas = str(item.get("cas_nr") or "").strip()
                if not zvg:
                    continue
                url = f"{self.GESTIS_WEB_URL}?name={quote(zvg, safe='')}&lang={lang}"
                if _hostname_matches(url, "gestis.dguv.de") and is_safe_url(url):
                    snippet = f"CAS: {cas} | ZVG: {zvg} | GESTIS (DGUV)" if cas else f"ZVG: {zvg}"
                    results.append(
                        SearchResult(
                            title=name or f"GESTIS {zvg}", url=url, snippet=snippet, source="gesti"
                        )
                    )
            if results:
                break
        return results[:max_results]


_WEATHER_QUERY_RE = re.compile(
    r"(?i)\b(?:wetter|wetterbericht|wettervorhersage|wetterlage|weather|forecast|"
    r"regnet\s+es|regnets|regnet's|schneit\s+es|schneits|schneit's|"
    r"wie\s*viel\s+grad|wie\s+warm|wie\s+kalt|unwetter|gewitter)\b"
)

_WEATHER_PREP_RE = re.compile(
    r"(?i)\b(?:in|für|fuer|for|near|bei|um|am)\s+([A-ZÄÖÜa-zäöüß][A-ZÄÖÜa-zäöüß\s\-]{1,42})"
)

_WEATHER_TRAILING_TIME_RE = re.compile(
    r"(?i)\b(?:am\s+wochenende|diese\s+woche|nächste\s+woche|naechste\s+woche|"
    r"heute|morgen|übermorgen|uebermorgen|gerade|grad|aktuell|jetzt|"
    r"abend|abends|mittag|mittags|nacht|nachts|früh|frueh|"
    r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|"
    r"tomorrow|today|tonight|bitte|mal|kurz|so|denn|draußen|draussen|oder|wird|wirds|ist)\b.*$"
)

_WEATHER_NON_PLACES = frozenset(
    {
        "mir",
        "dir",
        "uns",
        "euch",
        "ihnen",
        "hier",
        "da",
        "dort",
        "draußen",
        "draussen",
        "netz",
        "internet",
        "chat",
        "stream",
        "twitch",
        "wochenende",
        "abend",
        "abends",
        "morgen",
        "heute",
        "übermorgen",
        "uebermorgen",
        "nacht",
        "nachts",
        "sommer",
        "winter",
        "frühling",
        "herbst",
        "deutsch",
        "englisch",
        "allgemein",
        "woche",
        "tag",
        "tage",
        "zeit",
    }
)

_WEATHER_STRIP_WORDS_RE = re.compile(
    r"(?i)\b(?:wie|wies|wie's|wird|wirds|wird's|ist|ists|ist's|das|die|der|den|dem|"
    r"denn|so|es|und|oder|auch|noch|mal|kurz|bitte|eigentlich|sag|kannst|du|mir|uns|"
    r"wetter|wetterbericht|wettervorhersage|wetterlage|temperatur|temperaturen|"
    r"regen|regnet|regnets|regnet's|schnee|schneit|schneits|sonne|wind|grad|unwetter|gewitter|"
    r"weather|forecast|heute|morgen|übermorgen|uebermorgen|aktuell|gerade|jetzt|"
    r"draußen|draussen|am|im|in|für|fuer|bei|for|near|wochenende|diese|woche|"
    r"tomorrow|today|tonight|panda|pandabot)\b"
)

_WMO_DE: dict[int, str] = {
    0: "klar/sonnig",
    1: "überwiegend klar",
    2: "leicht bewölkt",
    3: "bedeckt",
    45: "Nebel",
    48: "Reifnebel",
    51: "leichter Nieselregen",
    53: "Nieselregen",
    55: "starker Nieselregen",
    56: "gefrierender Nieselregen",
    57: "starker gefrierender Nieselregen",
    61: "leichter Regen",
    63: "Regen",
    65: "starker Regen",
    66: "gefrierender Regen",
    67: "starker gefrierender Regen",
    71: "leichter Schneefall",
    73: "Schneefall",
    75: "starker Schneefall",
    77: "Schneegriesel",
    80: "leichte Regenschauer",
    81: "Regenschauer",
    82: "heftige Regenschauer",
    85: "Schneeschauer",
    86: "starke Schneeschauer",
    95: "Gewitter",
    96: "Gewitter mit leichtem Hagel",
    99: "Gewitter mit starkem Hagel",
}


def is_weather_query(text: str) -> bool:
    """Prüft, ob eine Such-/Chat-Anfrage nach Wetter oder Vorhersage fragt."""
    return bool(text and _WEATHER_QUERY_RE.search(text))


def _wmo_description(code: object) -> str:
    if isinstance(code, bool) or not isinstance(code, (int, float, str)):
        return "wechselhaft"
    try:
        key = int(code)
    except (TypeError, ValueError):
        return "wechselhaft"
    return _WMO_DE.get(key, "wechselhaft")


def extract_weather_location(query: str) -> str | None:
    """Extrahiert einen Ortsnamen aus DE/EN-Wetterfragen (gibt ``None`` zurück, wenn keiner genannt)."""
    cleaned = re.sub(r"[?!.,;:()\"'„“]+", " ", query or "").strip()
    if not cleaned:
        return None

    for m in _WEATHER_PREP_RE.finditer(cleaned):
        cand = _WEATHER_TRAILING_TIME_RE.sub("", m.group(1)).strip(" -")
        cand = re.sub(r"\s+", " ", cand).strip()
        if not cand or len(cand) < 2:
            continue
        words = [w for w in cand.split() if w]
        if not words or len(words) > 4:
            continue
        if all(w.lower() in _WEATHER_NON_PLACES for w in words):
            continue
        if words[0].lower() in _WEATHER_NON_PLACES:
            continue
        return cand[:45]

    stripped = _WEATHER_STRIP_WORDS_RE.sub(" ", cleaned)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -")
    if stripped and 2 <= len(stripped) <= 40:
        words = stripped.split()
        if (
            1 <= len(words) <= 3
            and all(re.fullmatch(r"[A-Za-zÄÖÜäöüß\-]{2,}", w) for w in words)
            and not all(w.lower() in _WEATHER_NON_PLACES for w in words)
        ):
            return stripped
    return None


class WeatherSearcher:
    """Stream-sichere Wettervorhersage über Open-Meteo (ohne API-Key & ohne IP-Standort-Leak)."""

    GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
    FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, http_client: SafeHttpClient) -> None:
        self.client = http_client

    def search(self, query: str, *, default_location: str = "München") -> list[SearchResult]:
        loc = extract_weather_location(query)
        used_default = False
        if loc is None:
            fallback = default_location.strip()
            if fallback:
                loc = fallback
                used_default = True
            else:
                return [
                    SearchResult(
                        title="Wettervorhersage: Ort fehlt",
                        url="https://open-meteo.com/",
                        snippet=(
                            "Kein Ort in der Frage genannt und kein Standard-Ort gesetzt – "
                            "frag den Zuschauer kurz locker, für welche Stadt er das Wetter wissen will."
                        ),
                        source="weather",
                    )
                ]

        geo = self.client.fetch_json(
            self.GEOCODING_URL,
            params={"name": loc, "count": 1, "language": "de", "format": "json"},
        )
        geo_items = geo.get("results") if isinstance(geo, dict) else None
        if not isinstance(geo_items, list) or not geo_items or not isinstance(geo_items[0], dict):
            return [
                SearchResult(
                    title=f"Wetter: Ort '{loc}' nicht gefunden",
                    url="https://open-meteo.com/",
                    snippet=(
                        f"Für '{loc}' wurde kein eindeutiger Ort gefunden – frag kurz nach "
                        "einer genaueren Stadtbezeichnung."
                    ),
                    source="weather",
                )
            ]

        place = geo_items[0]
        name = str(place.get("name") or loc).strip()
        admin1 = str(place.get("admin1") or "").strip()
        country = str(place.get("country") or "").strip()
        lat = place.get("latitude")
        lon = place.get("longitude")
        if lat is None or lon is None:
            return []

        place_parts = [p for p in (name, admin1 if admin1 != name else "", country) if p]
        place_label = ", ".join(place_parts[:3])

        fc = self.client.fetch_json(
            self.FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "auto",
                "forecast_days": 3,
            },
        )
        if not isinstance(fc, dict):
            return []

        results: list[SearchResult] = []
        raw_current = fc.get("current")
        current: dict[str, object] = raw_current if isinstance(raw_current, dict) else {}
        if current:
            temp = current.get("temperature_2m")
            app = current.get("apparent_temperature")
            wind = current.get("wind_speed_10m")
            precip = current.get("precipitation")
            desc = _wmo_description(current.get("weather_code"))
            default_note = (
                " (Standard-Ort, da kein Ort genannt wurde – Ort kurz erwähnen)"
                if used_default
                else ""
            )
            results.append(
                SearchResult(
                    title=f"Aktuelles Wetter: {place_label}",
                    url="https://open-meteo.com/",
                    snippet=(
                        f"Jetzt: {temp}°C (gefühlt {app}°C), {desc}, Wind {wind} km/h, "
                        f"Niederschlag {precip} mm.{default_note}"
                    ),
                    source="weather",
                )
            )

        raw_daily = fc.get("daily")
        daily: dict[str, object] = raw_daily if isinstance(raw_daily, dict) else {}
        raw_dates = daily.get("time")
        dates: list[object] = raw_dates if isinstance(raw_dates, list) else []
        raw_tmins = daily.get("temperature_2m_min")
        tmins: list[object] = raw_tmins if isinstance(raw_tmins, list) else []
        raw_tmaxs = daily.get("temperature_2m_max")
        tmaxs: list[object] = raw_tmaxs if isinstance(raw_tmaxs, list) else []
        raw_codes = daily.get("weather_code")
        codes: list[object] = raw_codes if isinstance(raw_codes, list) else []
        raw_probs = daily.get("precipitation_probability_max")
        probs: list[object] = raw_probs if isinstance(raw_probs, list) else []
        day_labels = ("Heute", "Morgen", "Übermorgen")
        forecast_bits: list[str] = []
        for idx in range(min(3, len(dates), len(tmins), len(tmaxs))):
            w_desc = _wmo_description(codes[idx] if idx < len(codes) else None)
            prob_txt = (
                f", Regen {probs[idx]}%" if idx < len(probs) and probs[idx] is not None else ""
            )
            forecast_bits.append(
                f"{day_labels[idx]} ({dates[idx]}): {tmins[idx]}..{tmaxs[idx]}°C, {w_desc}{prob_txt}"
            )
        if forecast_bits:
            results.append(
                SearchResult(
                    title=f"3-Tage-Wettervorhersage: {place_label}",
                    url="https://open-meteo.com/",
                    snippet=" | ".join(forecast_bits) + ".",
                    source="weather",
                )
            )
        return results


# --------------------------------------------------------------------------- #
#  Haupt-Engine & Bot-Integration (Stream-Safe IP Protection)
# --------------------------------------------------------------------------- #


@dataclass
class ResearchSettings:
    enabled: bool = True
    sources: list[str] = field(default_factory=lambda: ["duckduckgo", "wikipedia", "news"])
    stream_safe_ip_mode: bool = True
    max_results: int = 3
    timeout_s: float = 8.0


class SafeWebResearchEngine:
    """Thread-sichere in-process Web-Recherche ohne Dateisystem- oder URL-Leak-Risiko."""

    def __init__(self) -> None:
        self.http_client = SafeHttpClient()
        self.ddg = DuckDuckGoSearcher()
        self.wiki = WikipediaSearcher(self.http_client)
        self.news = NewsSearcher()
        self.github = GitHubSearcher(self.http_client)
        self.arxiv = ArXivSearcher(self.http_client)
        self.gesti = GESTISearcher(self.http_client)
        self.weather = WeatherSearcher(self.http_client)
        self.rate_limiter = _GLOBAL_RATE_LIMITER

    def search(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        max_results: int = 3,
        stream_safe_ip_mode: bool = True,
        default_weather_location: str = "München",
    ) -> dict[str, object]:
        """Führt eine sanitisierte Suche über feste, vertrauenswürdige Such-APIs aus.

        Im ``stream_safe_ip_mode`` (Default) werden URLs in der Query entfernt und
        es erfolgt niemals ein direktes Scraping fremder Webseiten.
        """
        clean_query = sanitize_untrusted_text(query, max_len=160)
        if stream_safe_ip_mode:
            clean_query = re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", clean_query).strip()
        if not clean_query:
            return {"success": False, "error": "Leere Suchanfrage", "results": []}

        if not self.rate_limiter.allow():
            return {"success": False, "error": "Recherche-Rate-Limit erreicht", "results": []}

        active_sources = [
            s.lower()
            for s in (sources or ["duckduckgo", "wikipedia"])
            if s.lower() in ALLOWED_SOURCES
        ]
        if not active_sources:
            active_sources = ["duckduckgo", "wikipedia"]
        if is_weather_query(clean_query):
            active_sources = ["weather"] + [
                s for s in active_sources if s not in ("weather", "duckduckgo")
            ]
        max_results = max(1, min(max_results, MAX_SEARCH_RESULTS))

        items: list[dict[str, str]] = []
        source_map = {
            "duckduckgo": lambda: self.ddg.search(clean_query, max_results),
            "wikipedia": lambda: self.wiki.search(clean_query, max_results),
            "news": lambda: self.news.search(clean_query, max_results),
            "github": lambda: self.github.search(clean_query, max_results),
            "arxiv": lambda: self.arxiv.search(clean_query, max_results),
            "gesti": lambda: self.gesti.search(clean_query, max_results),
            "weather": lambda: self.weather.search(
                clean_query, default_location=default_weather_location
            ),
        }
        for src in active_sources:
            fetcher = source_map.get(src)
            if not fetcher:
                continue
            for r in fetcher():
                items.append(
                    {
                        "title": sanitize_for_prompt(r.title, escape_html=False),
                        "snippet": sanitize_for_prompt(r.snippet, escape_html=False)[:320],
                        "source": r.source,
                    }
                )

        return {
            "success": True,
            "query": clean_query,
            "sources_used": active_sources,
            "results": items[: max_results * 2],
        }

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.http_client.close()


_LOCAL_STORAGE = threading.local()


def get_research_engine() -> SafeWebResearchEngine:
    eng: SafeWebResearchEngine | None = getattr(_LOCAL_STORAGE, "engine", None)
    if eng is None:
        eng = SafeWebResearchEngine()
        _LOCAL_STORAGE.engine = eng
    return eng


def format_research_for_prompt(payload: dict[str, object]) -> str:
    """Formatiert Suchergebnisse klar abgegrenzt als untrusted Datenblock."""
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return ""
    lines = ["<untrusted_web_results>"]
    for item in results[:5]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        snippet = str(item.get("snippet", "")).strip()
        source = str(item.get("source", "")).strip()
        if title or snippet:
            lines.append(f"- [{source}] {title}: {snippet}")
    lines.append("</untrusted_web_results>")
    return "\n".join(lines)


async def async_web_search(
    query: str,
    *,
    sources: list[str] | None = None,
    max_results: int = 3,
    stream_safe_ip_mode: bool = True,
    default_weather_location: str = "München",
    timeout_s: float = 8.0,
) -> tuple[str, dict[str, object]]:
    """Asynchroner Wrapper (blockiert den Bot-Event-Loop nie)."""

    def _run() -> dict[str, object]:
        return get_research_engine().search(
            query,
            sources=sources,
            max_results=max_results,
            stream_safe_ip_mode=stream_safe_ip_mode,
            default_weather_location=default_weather_location,
        )

    try:
        data = await asyncio.wait_for(asyncio.to_thread(_run), timeout=timeout_s)
    except TimeoutError:
        LOGGER.warning("Web-Recherche Timeout für Query: %s", query[:80])
        return "", {"success": False, "error": "Timeout", "results": []}
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Web-Recherche Fehler: %s", exc)
        return "", {"success": False, "error": str(exc), "results": []}
    return format_research_for_prompt(data), data


# --------------------------------------------------------------------------- #
#  Intent-Erkennung für Live-Recherche + LLM <research .../> Tag
# --------------------------------------------------------------------------- #

_EXPLICIT_SEARCH_PATTERNS = (
    re.compile(r"(?i)^\s*!suche\s+(.+)$"),
    re.compile(
        r"(?i)^\s*(?:suche|google|recherchier(?:e)?|schau\s+(?:mal\s+)?nach|look\s+up|search)\s+(?:mal\s+)?(?:im\s+(?:netz|internet)\s+)?(?:nach\s+)?(.+)$"
    ),
    re.compile(
        r"(?i)\b(?:google\s+mal|schau\s+mal\s+(?:im\s+netz\s+)?nach|recherchier\s+mal|look\s+up)\s+(.+)$"
    ),
)

_FRESH_FACT_HINTS = re.compile(
    r"(?i)\b(?:aktuell(?:e|en|er|es)?|neueste[nrs]?|news|nachrichten|release|releasedatum|patchnotes?|patch\s+notes|"
    r"wann\s+(?:kommt|erschien|erscheint|wurde)|wer\s+(?:hat|ist|gewann)|was\s+kostet|preis\s+von|"
    r"wetter\s+in|wikipedia|wiki|arXiv|cas[-\s]?nummer|gefahrstoff|aktuelle\s+version)\b"
)

_RESEARCH_TAG_RE = re.compile(
    r"""<\s*research\b[^>]*\bquery\s*=\s*(?:"([^"]{2,140})"|'([^']{2,140})')[^>]*/?\s*>""",
    re.IGNORECASE,
)


def should_auto_research(cleaned_trigger: str) -> tuple[bool, str, list[str] | None]:
    """Prüft, ob eine Chat-Anfrage automatisch live im Netz nachgeschlagen werden soll.

    Gibt ``(trigger_search, search_query, preferred_sources)`` zurück.
    """
    text = cleaned_trigger.strip()
    if len(text) < 4:
        return False, "", None

    lowered = text.lower()
    # Keine Websuche für reine Stream-/Smalltalk-/Zeichen-/Witz-Fragen
    if re.search(
        r"\b(witz|joke|geschichte|story|mal\s+mir|zeichne|was\s+geht|wie\s+geht)\b", lowered
    ):
        if not any(p.search(text) for p in _EXPLICIT_SEARCH_PATTERNS):
            return False, "", None

    if is_weather_query(text):
        q = re.sub(r"[?!]+$", "", text).strip()
        return True, q, ["weather"]

    preferred: list[str] | None = None
    if re.search(r"\b(news|nachrichten|aktuell)\b", lowered):
        preferred = ["news", "duckduckgo"]
    elif re.search(r"\b(wikipedia|wiki)\b", lowered):
        preferred = ["wikipedia"]
    elif re.search(r"\b(arxiv|paper|studie)\b", lowered):
        preferred = ["arxiv", "wikipedia"]
    elif re.search(r"\b(gestis|cas[-\s]?nummer|gefahrstoff)\b", lowered):
        preferred = ["gesti", "wikipedia"]
    elif re.search(r"\b(github\s+projekt|open\s+source\s+repo)\b", lowered):
        preferred = ["github", "duckduckgo"]

    for pat in _EXPLICIT_SEARCH_PATTERNS:
        m = pat.search(text)
        if m:
            q = re.sub(r"[?!.]+$", "", m.group(1)).strip()
            if len(q) >= 2:
                return True, q, preferred

    if _FRESH_FACT_HINTS.search(text) and ("?" in text or len(text.split()) >= 4):
        q = re.sub(r"[?!]+$", "", text).strip()
        return True, q, preferred

    return False, "", None


def extract_research_tag(llm_text: str) -> str | None:
    """Extrahiert eine optionale interne ``<research query="..."/>``-Anforderung vom LLM."""
    if not llm_text:
        return None
    m = _RESEARCH_TAG_RE.search(llm_text)
    if not m:
        return None
    query = (m.group(1) or m.group(2) or "").strip()
    return query or None


def strip_research_tags(llm_text: str) -> str:
    return _RESEARCH_TAG_RE.sub("", llm_text).strip()
