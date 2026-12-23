from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit
from weakref import WeakKeyDictionary

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

USER_AGENT = "AgentWebScraper/0.1 (+https://github.com/)"
MAX_RESPONSE_BYTES = 2_000_000
MAX_CRAWL_PAGES = 20
MAX_LINKS_PER_PAGE = 100
MAX_CONCURRENT_PAGES = 4
REQUEST_TIMEOUT = 15.0
MIN_TEXT_FOR_RENDER = 200
DEFAULT_MAX_CHARS = 20_000
MAX_TEXT_CHARS = 100_000
DNS_CACHE_TTL = 300.0
MAX_DNS_CACHE_ENTRIES = 256

_dns_cache: dict[str, tuple[float, frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]]] = {}


class _LoopLocalAsyncLock:
    def __init__(self) -> None:
        self._locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
        self._guard = threading.Lock()

    def current(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._guard:
            lock = self._locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[loop] = lock
            return lock


_dns_cache_lock = _LoopLocalAsyncLock()


class ScrapeError(ValueError):
    """A URL or response cannot be safely scraped."""


async def _resolve_host(host: str, port: int) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    now = time.monotonic()
    async with _dns_cache_lock.current():
        cached = _dns_cache.get(host)
        if cached and now - cached[0] < DNS_CACHE_TTL:
            return cached[1]
        if cached:
            _dns_cache.pop(host, None)

    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            port,
            0,
            socket.SOCK_STREAM,
        )
        addresses = frozenset(ipaddress.ip_address(record[4][0]) for record in records)
    except (OSError, ValueError) as exc:
        raise ScrapeError(f"Could not resolve the host: {host}") from exc

    async with _dns_cache_lock.current():
        if len(_dns_cache) >= MAX_DNS_CACHE_ENTRIES:
            oldest = min(_dns_cache, key=lambda item: _dns_cache[item][0])
            _dns_cache.pop(oldest, None)
        _dns_cache[host] = (time.monotonic(), addresses)
    return addresses


async def _validate_public_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ScrapeError("The URL contains an invalid host or port.") from exc

    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ScrapeError("Only absolute http:// and https:// URLs are supported.")
    if parts.username is not None or parts.password is not None:
        raise ScrapeError("URLs containing credentials are not supported.")
    if port is not None and not 1 <= port <= 65535:
        raise ScrapeError("The URL contains an invalid port.")

    host = parts.hostname.rstrip(".").lower()
    try:
        addresses = frozenset({ipaddress.ip_address(host)})
    except ValueError:
        addresses = await _resolve_host(host, port or (443 if parts.scheme == "https" else 80))

    if not addresses or any(not address.is_global for address in addresses):
        raise ScrapeError("Requests to private, local, or reserved network addresses are blocked.")

    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


async def _request(client: httpx.AsyncClient, url: str) -> tuple[str, int, str, str, bytes]:
    current = await _validate_public_url(url)

    for _ in range(6):
        current = await _validate_public_url(current)
        async with client.stream("GET", current) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise ScrapeError("The server returned a redirect without a Location header.")
                current = urljoin(current, location)
                continue
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            if "html" not in content_type and "xhtml" not in content_type:
                raise ScrapeError(f"Expected an HTML page, got {content_type or 'unknown content type'}.")

            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ScrapeError("The response exceeds the 2 MB size limit.")
                body.extend(chunk)
            return current, response.status_code, content_type, response.encoding or "utf-8", bytes(body)

    raise ScrapeError("Too many redirects.")


def _extract(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "noscript", "svg", "template"]):
        element.decompose()

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    text = " ".join(soup.stripped_strings)
    links: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        candidate = urldefrag(urljoin(url, anchor["href"].strip()))[0]
        if candidate not in seen and len(links) < MAX_LINKS_PER_PAGE:
            seen.add(candidate)
            links.append(candidate)

    return {"url": url, "title": title, "text": text, "links": links}


def _limit_page_text(page: dict[str, Any], max_chars: int) -> bool:
    text = page.get("text", "")
    truncated = len(text) > max_chars
    if truncated:
        page["text"] = text[:max_chars].rstrip()
    page["truncated"] = truncated
    return truncated


class Renderer:
    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._browser_loop: asyncio.AbstractEventLoop | None = None
        self._lock = _LoopLocalAsyncLock()

    async def _get_browser(self) -> Any:
        loop = asyncio.get_running_loop()
        async with self._lock.current():
            if self._browser is not None and self._browser_loop is loop:
                return self._browser
            self._browser = None
            self._playwright = None
            self._browser_loop = None
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                raise ScrapeError(
                    "The page appears JavaScript-rendered. Install the browser extra and Chromium "
                    "(`pip install '.[browser]'` then `playwright install chromium`)."
                ) from exc

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._browser_loop = loop
            return self._browser

    async def render(self, url: str) -> str:
        try:
            from playwright.async_api import Error as PlaywrightError
        except ImportError as exc:
            raise ScrapeError(
                "The page appears JavaScript-rendered. Install the browser extra and Chromium "
                "(`pip install '.[browser]'` then `playwright install chromium`)."
            ) from exc

        try:
            browser = await self._get_browser()
            context = await browser.new_context(user_agent=USER_AGENT)
            try:
                page = await context.new_page()

                async def guard_request(route: Any) -> None:
                    try:
                        await _validate_public_url(route.request.url)
                    except ScrapeError:
                        await route.abort()
                        return
                    await route.continue_()

                await page.route("**/*", guard_request)
                await page.goto(url, wait_until="domcontentloaded", timeout=int(REQUEST_TIMEOUT * 1000))
                return await page.content()
            finally:
                await context.close()
        except PlaywrightError as exc:
            raise ScrapeError(f"JavaScript rendering failed: {exc}") from exc

    async def close(self) -> None:
        async with self._lock.current():
            if self._browser_loop is not None and self._browser_loop is not asyncio.get_running_loop():
                self._browser = None
                self._playwright = None
                self._browser_loop = None
                return
            browser, self._browser = self._browser, None
            playwright, self._playwright = self._playwright, None
            self._browser_loop = None
            try:
                if browser is not None:
                    await browser.close()
            finally:
                if playwright is not None:
                    await playwright.stop()


renderer = Renderer()


async def _scrape(
    client: httpx.AsyncClient,
    url: str,
    render_js: bool = True,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    final_url, status_code, _, encoding, body = await _request(client, url)
    page_data = _extract(body.decode(encoding, errors="replace"), final_url)
    if render_js and len(page_data["text"]) < MIN_TEXT_FOR_RENDER:
        page_data = _extract(await renderer.render(final_url), final_url)
        page_data["rendered"] = True
    else:
        page_data["rendered"] = False

    page_data["status_code"] = status_code
    page_data["fetched_at"] = datetime.now(timezone.utc).isoformat()
    _limit_page_text(page_data, max_chars)
    return page_data


async def _scrape_safe(
    client: httpx.AsyncClient,
    url: str,
    semaphore: asyncio.Semaphore,
    max_chars: int = MAX_TEXT_CHARS,
) -> dict[str, Any]:
    async with semaphore:
        try:
            return await _scrape(client, url, max_chars=max_chars)
        except (ScrapeError, httpx.HTTPError, asyncio.TimeoutError) as exc:
            return {"url": url, "error": str(exc)}


def _validate_max_chars(max_chars: int) -> None:
    if not 1 <= max_chars <= MAX_TEXT_CHARS:
        raise ScrapeError(f"max_chars must be between 1 and {MAX_TEXT_CHARS}.")


@asynccontextmanager
async def _lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
    try:
        yield {}
    finally:
        await renderer.close()


mcp = FastMCP("agent-web-scraper", lifespan=_lifespan)


@mcp.tool()
async def scrape_url(url: str, render_js: bool = True, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Fetch one public web page and return its title, readable text, and links.

    JavaScript rendering is attempted when the initial HTML contains little text.
    max_chars limits the returned text to 1-100,000 characters.
    """
    _validate_max_chars(max_chars)
    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=REQUEST_TIMEOUT,
        trust_env=False,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        return json.dumps(await _scrape(client, url, render_js, max_chars), ensure_ascii=False)


@mcp.tool()
async def crawl_site(
    start_url: str,
    max_pages: int = 5,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Crawl a small number of same-host pages starting at a public URL.

    The crawl is capped at 20 pages and follows links only on the starting host.
    max_chars limits the total text returned across all pages.
    """
    if not 1 <= max_pages <= MAX_CRAWL_PAGES:
        raise ScrapeError(f"max_pages must be between 1 and {MAX_CRAWL_PAGES}.")
    _validate_max_chars(max_chars)

    start = await _validate_public_url(start_url)
    start_host = urlsplit(start).hostname
    pending = deque([start])
    scheduled = {start}
    pages: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PAGES)
    remaining_chars = max_chars
    truncated = False

    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=REQUEST_TIMEOUT,
        trust_env=False,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        while pending and len(pages) < max_pages:
            batch = [
                pending.popleft()
                for _ in range(min(len(pending), MAX_CONCURRENT_PAGES, max_pages - len(pages)))
            ]
            results = await asyncio.gather(
                *(_scrape_safe(client, url, semaphore) for url in batch)
            )

            for page in results:
                if "text" in page:
                    truncated = truncated or page.get("truncated", False)
                    text = page["text"]
                    if len(text) > remaining_chars:
                        page["text"] = text[:remaining_chars].rstrip()
                        page["truncated"] = True
                        truncated = True
                    remaining_chars = max(0, remaining_chars - len(page["text"]))
                pages.append(page)

                if "error" in page:
                    continue
                for link in page["links"]:
                    try:
                        parts = urlsplit(link)
                    except ValueError:
                        continue
                    if parts.scheme not in {"http", "https"} or parts.hostname != start_host:
                        continue
                    candidate = urldefrag(link)[0]
                    if candidate not in scheduled:
                        scheduled.add(candidate)
                        pending.append(candidate)

            if remaining_chars == 0 and pending:
                truncated = True
                break

    return json.dumps(
        {"start_url": start, "pages": pages, "truncated": truncated},
        ensure_ascii=False,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
