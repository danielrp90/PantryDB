"""Fetch a user-supplied recipe page without reaching private networks, then parse it."""

import asyncio
import codecs
import ipaddress
import json
import re
import socket
import zlib
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup
from bs4.dammit import EncodingDetector
from fastapi.concurrency import run_in_threadpool
from recipe_scrapers import scrape_html

MAX_URL_LENGTH = 2048
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
TOTAL_TIMEOUT = 15.0
PARSE_TIMEOUT = 10.0
PARSE_WORKERS = 4
# A thread cannot be stopped, so parsing has its own pool and a slot is only freed when its thread finishes.
_parse_pool = ThreadPoolExecutor(max_workers=PARSE_WORKERS, thread_name_prefix="recipe-parse")
_parse_slots = BoundedSemaphore(PARSE_WORKERS)
# Python also ships codecs such as punycode that are far too slow for untrusted input.
_WEB_CODECS = frozenset({
    "ascii", "utf-8", "utf-16", "utf-16-le", "utf-16-be",
    *(f"iso8859-{part}" for part in range(1, 17) if part != 12),
    *(f"cp{page}" for page in range(1250, 1259)),
    "cp874", "cp932", "cp949", "koi8-r", "koi8-u",
    "big5", "euc_jp", "euc_kr", "gb2312", "gbk", "gb18030", "shift_jis",
})
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PantryDB/1.0; recipe import)",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Encoding": "gzip",
}
_HTML_COMMENT = re.compile(rb"<!--(?:>|->|.*?(?:-->|\Z))", re.DOTALL)
_CHARSET_SNIFF_BYTES = 64 * 1024
# Tags end at the next angle bracket, which keeps the sniffer's own regexes linear.
_CHARSET_TAGS = re.compile(rb"\A\s*<\?xml[^<>]*>|<meta\b[^<>]*>", re.IGNORECASE)
_XML_DECLARATION = re.compile(r"\A\ufeff?\s*<\?xml[^<>]*>")
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


class UnsafeURL(Exception):
    """The URL is malformed or does not point at a public web server."""


class FetchFailed(Exception):
    """The page could not be downloaded."""


class NoRecipe(Exception):
    """The page has no readable recipe."""


class ParserBusy(Exception):
    """Every parsing slot is taken."""


class ParseTimeout(Exception):
    """The page took too long to read."""


def get_import_transport() -> httpx.AsyncBaseTransport | None:
    return None


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour or ip.teredo or any(ip in network for network in _NAT64):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def _parse_url(url: str) -> httpx.URL:
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURL
    try:
        parsed = httpx.URL(url).copy_with(fragment=None)
        # httpx drops default ports, so any remaining port is a non-web one.
        web = parsed.scheme in {"http", "https"} and parsed.host and "%" not in parsed.host
        if not web or parsed.userinfo or parsed.port is not None:
            raise UnsafeURL
    except (httpx.InvalidURL, ValueError):
        raise UnsafeURL from None
    return parsed


async def _resolve(url: httpx.URL) -> list[str]:
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            url.raw_host.decode("ascii"), 443 if url.scheme == "https" else 80, type=socket.SOCK_STREAM,
        )
    except (OSError, UnicodeError):
        raise FetchFailed from None
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not addresses or not all(_is_public(address) for address in addresses):
        raise UnsafeURL
    return addresses


async def _read_page(response: httpx.Response) -> str:
    content_type = response.headers.get("content-type", "text/html").split(";")[0].strip().lower()
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if content_type not in {"text/html", "application/xhtml+xml"} or encoding not in {"identity", "gzip", "x-gzip"}:
        raise FetchFailed
    decompressor = None if encoding == "identity" else zlib.decompressobj(16 + zlib.MAX_WBITS)
    body = bytearray()
    received = 0
    async for chunk in response.aiter_raw(65536):
        received += len(chunk)
        if received > MAX_PAGE_BYTES:
            raise FetchFailed
        if decompressor:
            chunk = decompressor.decompress(chunk, MAX_PAGE_BYTES + 1 - len(body))
        body += chunk
        if len(body) > MAX_PAGE_BYTES:
            raise FetchFailed
    return await run_in_threadpool(_decode, bytes(body), response.charset_encoding)


def _decode(body: bytes, charset: str | None) -> str:
    if not charset:
        prefix = _HTML_COMMENT.sub(b"", body[:_CHARSET_SNIFF_BYTES])
        tags = b"".join(_CHARSET_TAGS.findall(prefix))
        charset = EncodingDetector.find_declared_encoding(tags, is_html=True, search_entire_document=True) or "utf-8"
        # A declaration readable as ASCII cannot really be UTF-16 or UTF-32.
        if charset.lower().startswith(("utf-16", "utf-32")):
            charset = "utf-8"
    try:
        codec = codecs.lookup(charset).name
    except (LookupError, ValueError):
        codec = "utf-8"
    return body.decode(codec if codec in _WEB_CODECS else "utf-8", errors="replace")


async def _fetch(url: httpx.URL, transport: httpx.AsyncBaseTransport | None) -> tuple[str, str]:
    for _ in range(MAX_REDIRECTS + 1):
        addresses = await _resolve(url)
        for index, address in enumerate(addresses):
            # Connect to the address that was just checked, so DNS cannot change it underneath us.
            # A client per attempt keeps TLS connections and cookies from being shared between hosts.
            try:
                async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=_TIMEOUT) as client:
                    request = client.build_request(
                        "GET", url.copy_with(host=address),
                        headers={**_HEADERS, "Host": url.netloc.decode("ascii")},
                        extensions={"sni_hostname": url.raw_host.decode("ascii")},
                    )
                    response = await client.send(request, stream=True, follow_redirects=False)
                    try:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise FetchFailed
                            url = _parse_url(str(url.join(location)))
                            break
                        if response.status_code != 200:
                            raise FetchFailed
                        return str(url), await _read_page(response)
                    finally:
                        await response.aclose()
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
    raise FetchFailed


async def fetch_page(url: str, transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, str]:
    """Return the final URL and HTML, validating the address of every redirect hop."""
    try:
        return await asyncio.wait_for(_fetch(_parse_url(url), transport), TOTAL_TIMEOUT)
    except (TimeoutError, asyncio.TimeoutError, httpx.HTTPError, httpx.InvalidURL, zlib.error):
        raise FetchFailed from None


def _optional(read):
    try:
        return read()
    except Exception:
        return None


def _is_schema_org_vocabulary(context) -> bool:
    for entry in context if isinstance(context, list) else [context]:
        vocabulary = entry.get("@vocab") if isinstance(entry, dict) else None
        if not isinstance(vocabulary, str):
            continue
        try:
            host = urlsplit(vocabulary).hostname
        except ValueError:
            continue
        if host in {"schema.org", "www.schema.org"}:
            return True
    return False


def _expand_vocabulary(html: str) -> str:
    """Spell a JSON-LD `@vocab` context as the plain string that recipe-scrapers recognizes."""
    if "@vocab" not in html:
        return html
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.get_text(), strict=False)
        except ValueError:
            continue
        items = [
            item for item in (data if isinstance(data, list) else [data])
            if isinstance(item, dict) and _is_schema_org_vocabulary(item.get("@context"))
        ]
        if items:
            for item in items:
                item["@context"] = "https://schema.org"
            script.string = json.dumps(data).replace("</", "<\\/")
            changed = True
    return str(soup) if changed else html


def parse_recipe(html: str, url: str) -> tuple[str, list[str], str | None, list[str] | None]:
    """Return the title, ingredient lines, servings and instruction steps of the page's recipe."""
    # recipe-scrapers cannot read a decoded XHTML page that still declares its encoding.
    html = _XML_DECLARATION.sub("", html)
    try:
        scraper = scrape_html(_expand_vocabulary(html), url, supported_only=False)
        ingredients = [line.strip() for line in scraper.ingredients() if line.strip()]
    except Exception:  # recipe-scrapers raises many unrelated types on unexpected markup.
        raise NoRecipe from None
    if not ingredients:
        raise NoRecipe
    title = _optional(lambda: " ".join(scraper.title().split())) or ""
    servings = _optional(lambda: " ".join(scraper.yields().split())) or None
    steps = _optional(lambda: [step.strip() for step in scraper.instructions_list() if step.strip()]) or None
    return title, ingredients, servings, steps


async def parse_in_pool(parse, *args):
    """Run CPU-bound parsing with bounded concurrency, giving up on it after PARSE_TIMEOUT."""
    if not _parse_slots.acquire(blocking=False):
        raise ParserBusy
    try:
        job = _parse_pool.submit(parse, *args)
    except BaseException:
        _parse_slots.release()
        raise
    job.add_done_callback(lambda _: _parse_slots.release())
    try:
        return await asyncio.wait_for(asyncio.wrap_future(job), PARSE_TIMEOUT)
    except (TimeoutError, asyncio.TimeoutError):
        raise ParseTimeout from None
