from __future__ import annotations

import ipaddress
import json
import socket
from collections import deque
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("agent-web-scraper")

USER_AGENT = "AgentWebScraper/0.1 (+https://github.com/)"
MAX_RESPONSE_BYTES = 2_000_000
MAX_CRAWL_PAGES = 20
MAX_LINKS_PER_PAGE = 100
REQUEST_TIMEOUT = 15.0
MIN_TEXT_FOR_RENDER = 200


class ScrapeError(ValueError):
    """A URL or response cannot be safely scraped."""


def _validate_public_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ScrapeError("Only absolute http:// and https:// URLs are supported.")
    if parts.username is not None or parts.password is not None:
        raise ScrapeError("URLs containing credentials are not supported.")
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ScrapeError("The URL contains an invalid port.")

    host = parts.hostname.rstrip(".")
    try:
        addresses = {
            ipaddress.ip_address(item[4][0])
            for item in socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
        }
    except (OSError, ValueError) as exc:
        raise ScrapeError(f"Could not resolve the host: {host}") from exc

    if not addresses or any(not address.is_global for address in addresses):
        raise ScrapeError("Requests to private, local, or reserved network addresses are blocked.")

    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


def _request(url: str) -> tuple[str, int, str, str, bytes]:
    current = _validate_public_url(url)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}

    with httpx.Client(
        follow_redirects=False,
        timeout=REQUEST_TIMEOUT,
        trust_env=False,
        headers=headers,
    ) as client:
        for _ in range(6):
            current = _validate_public_url(current)
            with client.stream("GET", current) as response:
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
                for chunk in response.iter_bytes():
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


def _render_page(url: str) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ScrapeError(
            "The page appears JavaScript-rendered. Install the browser extra and Chromium "
            "(`pip install '.[browser]'` then `playwright install chromium`)."
        ) from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=USER_AGENT)

            def guard_request(route: Any) -> None:
                try:
                    _validate_public_url(route.request.url)
                except ScrapeError:
                    route.abort()
                    return
                route.continue_()

            page.route("**/*", guard_request)
            page.goto(url, wait_until="domcontentloaded", timeout=int(REQUEST_TIMEOUT * 1000))
            return page.content()
        finally:
            browser.close()


def _scrape(url: str, render_js: bool = True) -> dict[str, Any]:
    final_url, status_code, _, encoding, body = _request(url)
    page_data = _extract(body.decode(encoding, errors="replace"), final_url)
    if render_js and len(page_data["text"]) < MIN_TEXT_FOR_RENDER:
        rendered_html = _render_page(final_url)
        page_data = _extract(rendered_html, final_url)
        page_data["rendered"] = True
    else:
        page_data["rendered"] = False

    page_data["status_code"] = status_code
    page_data["fetched_at"] = datetime.now(timezone.utc).isoformat()
    return page_data


@mcp.tool()
def scrape_url(url: str, render_js: bool = True) -> str:
    """Fetch one public web page and return its title, readable text, and links.

    JavaScript rendering is attempted when the initial HTML contains little text.
    Only public HTTP(S) pages are supported; private and local network addresses are blocked.
    """
    return json.dumps(_scrape(url, render_js=render_js), ensure_ascii=False)


@mcp.tool()
def crawl_site(start_url: str, max_pages: int = 5) -> str:
    """Crawl a small number of same-host pages starting at a public URL.

    The crawl is capped at 20 pages and follows links only on the starting host.
    """
    if not 1 <= max_pages <= MAX_CRAWL_PAGES:
        raise ScrapeError(f"max_pages must be between 1 and {MAX_CRAWL_PAGES}.")

    start = _validate_public_url(start_url)
    start_host = urlsplit(start).hostname
    pending = deque([start])
    visited: set[str] = set()
    pages: list[dict[str, Any]] = []

    while pending and len(pages) < max_pages:
        url = pending.popleft()
        if url in visited:
            continue
        visited.add(url)
        page_data = _scrape(url)
        pages.append(page_data)

        for link in page_data["links"]:
            parts = urlsplit(link)
            if parts.scheme in {"http", "https"} and parts.hostname == start_host:
                normalized = _validate_public_url(link)
                if normalized not in visited and normalized not in pending:
                    pending.append(normalized)

    return json.dumps({"start_url": start, "pages": pages}, ensure_ascii=False)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
