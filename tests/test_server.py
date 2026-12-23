import asyncio
import json
import socket
import sys
import types

import httpx
import pytest

import agent_scraper.server as server


def test_extract_returns_text_title_and_absolute_links():
    result = server._extract(
        "<html><head><title>Example</title></head><body>"
        "<script>ignored()</script><p>Hello world</p><a href='/next'>Next</a>"
        "</body></html>",
        "https://example.com/start",
    )

    assert result["title"] == "Example"
    assert result["text"] == "Example Hello world Next"
    assert result["links"] == ["https://example.com/next"]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://127.0.0.1/", "https://localhost/"])
def test_validate_rejects_non_public_targets(url):
    with pytest.raises(server.ScrapeError):
        asyncio.run(server._validate_public_url(url))


def test_validate_rejects_invalid_port():
    with pytest.raises(server.ScrapeError, match="invalid host or port"):
        asyncio.run(server._validate_public_url("https://example.com:bad/"))


def test_dns_lookup_is_cached(monkeypatch):
    server._dns_cache.clear()
    calls = []

    def fake_getaddrinfo(host, port, family, socktype):
        calls.append((host, port))
        return [(family, socktype, 0, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    async def validate_twice():
        await server._validate_public_url("https://cache-test.example/")
        await server._validate_public_url("https://cache-test.example/other")

    asyncio.run(validate_twice())
    assert calls == [("cache-test.example", 443)]


def test_async_locks_work_across_separate_event_loops(monkeypatch):
    server._dns_cache.clear()

    def fake_getaddrinfo(host, port, family, socktype):
        return [(family, socktype, 0, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    for _ in range(2):
        assert asyncio.run(
            server._validate_public_url("https://multi-loop.example/")
        ) == "https://multi-loop.example/"

    async def scrape(_client, url, max_chars=server.MAX_TEXT_CHARS):
        return {"url": url, "text": "ok", "links": []}

    monkeypatch.setattr(server, "_scrape", scrape)
    result = json.loads(
        asyncio.run(server.crawl_site("https://multi-loop.example/", max_pages=1))
    )
    assert result["pages"] == [
        {
            "url": "https://multi-loop.example/",
            "text": "ok",
            "links": [],
        }
    ]


def test_renderer_reuses_browser_but_creates_fresh_contexts(monkeypatch):
    class FakeRoute:
        def __init__(self):
            self.request = types.SimpleNamespace(url="https://cdn.example/")

        async def continue_(self):
            pass

        async def abort(self):
            pass

    class FakePage:
        async def route(self, _pattern, handler):
            self.guard = handler

        async def goto(self, _url, **_kwargs):
            await self.guard(FakeRoute())

        async def content(self):
            return "<html><body>rendered</body></html>"

    class FakeContext:
        async def new_page(self):
            return FakePage()

        async def close(self):
            self.closed = True

    class FakeBrowser:
        def __init__(self):
            self.contexts = []

        async def new_context(self, **_kwargs):
            context = FakeContext()
            self.contexts.append(context)
            return context

        async def close(self):
            self.closed = True

    browser = FakeBrowser()

    class FakeChromium:
        def __init__(self):
            self.launch_count = 0

        async def launch(self, **_kwargs):
            self.launch_count += 1
            return browser

    class FakePlaywright:
        def __init__(self):
            self.chromium = FakeChromium()

        async def stop(self):
            self.stopped = True

    playwright = FakePlaywright()
    chromium = playwright.chromium

    class FakeManager:
        async def start(self):
            return playwright

    api = types.ModuleType("playwright.async_api")
    api.Error = type("PlaywrightError", (Exception,), {})
    api.async_playwright = FakeManager
    package = types.ModuleType("playwright")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def validate(url):
        return url

    monkeypatch.setattr(server, "_validate_public_url", validate)
    renderer = server.Renderer()

    async def render_twice():
        first = await renderer.render("https://page.example/one")
        second = await renderer.render("https://page.example/two")
        await renderer.close()
        return first, second

    assert asyncio.run(render_twice()) == (
        "<html><body>rendered</body></html>",
        "<html><body>rendered</body></html>",
    )
    assert len(browser.contexts) == 2
    assert all(context.closed for context in browser.contexts)
    assert chromium.launch_count == 1
    assert browser.closed
    assert playwright.stopped


def test_renderer_restarts_browser_for_a_new_event_loop(monkeypatch):
    class FakeRoute:
        request = types.SimpleNamespace(url="https://cdn.example/")

        async def continue_(self):
            pass

        async def abort(self):
            pass

    class FakePage:
        async def route(self, _pattern, handler):
            self.guard = handler

        async def goto(self, _url, **_kwargs):
            await self.guard(FakeRoute())

        async def content(self):
            return "<html><body>rendered</body></html>"

    class FakeContext:
        async def new_page(self):
            return FakePage()

        async def close(self):
            pass

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return FakeContext()

        async def close(self):
            pass

    class FakeChromium:
        def __init__(self):
            self.launch_count = 0

        async def launch(self, **_kwargs):
            self.launch_count += 1
            return FakeBrowser()

    class FakePlaywright:
        def __init__(self, chromium):
            self.chromium = chromium

        async def stop(self):
            pass

    chromium = FakeChromium()

    class FakeManager:
        async def start(self):
            return FakePlaywright(chromium)

    api = types.ModuleType("playwright.async_api")
    api.Error = type("PlaywrightError", (Exception,), {})
    api.async_playwright = FakeManager
    package = types.ModuleType("playwright")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def validate(url):
        return url

    monkeypatch.setattr(server, "_validate_public_url", validate)

    renderer = server.Renderer()
    assert asyncio.run(renderer.render("https://page.example/one")) == (
        "<html><body>rendered</body></html>"
    )

    async def render_and_close():
        result = await renderer.render("https://page.example/two")
        await renderer.close()
        return result

    assert asyncio.run(render_and_close()) == "<html><body>rendered</body></html>"
    assert chromium.launch_count == 2


def test_request_follows_redirect_and_checks_each_destination(monkeypatch):
    checked = []

    async def validate(url):
        checked.append(url)
        if "127.0.0.1" in url:
            raise server.ScrapeError("private destination")
        return url

    monkeypatch.setattr(server, "_validate_public_url", validate)
    outgoing = []

    def handler(request):
        outgoing.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await server._request(client, "https://public.example/")

    with pytest.raises(server.ScrapeError, match="private destination"):
        asyncio.run(request())
    assert len(outgoing) == 1
    assert any("127.0.0.1" in url for url in checked)


@pytest.mark.parametrize(
    ("headers", "body", "message"),
    [
        ({"content-type": "text/plain"}, b"not html", "Expected an HTML page"),
        ({"content-type": "text/html"}, b"x" * (server.MAX_RESPONSE_BYTES + 1), "exceeds"),
    ],
)
def test_request_rejects_bad_content_type_and_oversized_body(monkeypatch, headers, body, message):
    async def validate(url):
        return url

    monkeypatch.setattr(server, "_validate_public_url", validate)

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, headers=headers, content=body)
            )
        ) as client:
            await server._request(client, "https://public.example/")

    with pytest.raises(server.ScrapeError, match=message):
        asyncio.run(request())


def test_crawl_continues_after_page_error_and_ignores_external_links(monkeypatch):
    async def validate(url):
        return url

    async def scrape(_client, url, max_chars=server.MAX_TEXT_CHARS):
        if url.endswith("/broken"):
            raise server.ScrapeError("page unavailable")
        links = {
            "https://crawl.example/": [
                "https://crawl.example/good",
                "https://crawl.example/broken",
                "https://outside.example/ignored",
            ],
            "https://crawl.example/good": ["https://crawl.example/last"],
        }.get(url, [])
        return {"url": url, "text": "content", "links": links}

    monkeypatch.setattr(server, "_validate_public_url", validate)
    monkeypatch.setattr(server, "_scrape", scrape)

    result = json.loads(asyncio.run(server.crawl_site("https://crawl.example/", max_pages=4)))
    assert [page["url"] for page in result["pages"]] == [
        "https://crawl.example/",
        "https://crawl.example/good",
        "https://crawl.example/broken",
        "https://crawl.example/last",
    ]
    assert result["pages"][2]["error"] == "page unavailable"
    assert all("outside.example" not in page["url"] for page in result["pages"])


def test_crawl_limits_concurrency_and_total_text(monkeypatch):
    async def validate(url):
        return url

    active = 0
    peak = 0

    async def scrape(_client, url, max_chars=server.MAX_TEXT_CHARS):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        if url.endswith("/"):
            links = [f"https://crawl.example/{index}" for index in range(4)]
            text = ""
        else:
            links = []
            text = "abcdefgh"
        return {"url": url, "text": text, "links": links}

    monkeypatch.setattr(server, "_validate_public_url", validate)
    monkeypatch.setattr(server, "_scrape", scrape)

    result = json.loads(
        asyncio.run(server.crawl_site("https://crawl.example/", max_pages=5, max_chars=5))
    )
    assert 1 < peak <= server.MAX_CONCURRENT_PAGES
    assert sum(len(page.get("text", "")) for page in result["pages"]) == 5
    assert result["truncated"] is True
    assert any(page.get("truncated") for page in result["pages"])


def test_crawl_reports_per_page_text_truncation(monkeypatch):
    async def validate(url):
        return url

    async def scrape(_client, url, max_chars=server.MAX_TEXT_CHARS):
        return {
            "url": url,
            "text": "x" * (server.MAX_TEXT_CHARS + 1),
            "links": [],
        }

    monkeypatch.setattr(server, "_validate_public_url", validate)
    monkeypatch.setattr(server, "_scrape", scrape)
    result = json.loads(
        asyncio.run(
            server.crawl_site(
                "https://crawl.example/",
                max_pages=1,
                max_chars=server.MAX_TEXT_CHARS,
            )
        )
    )
    assert result["truncated"] is True
    assert result["pages"][0]["truncated"] is True


def test_page_text_limit_marks_truncation():
    page = {"text": "too much content"}
    assert server._limit_page_text(page, 4)
    assert page == {"text": "too", "truncated": True}


def test_crawl_rejects_invalid_page_limit():
    with pytest.raises(server.ScrapeError, match="max_pages"):
        asyncio.run(server.crawl_site("https://example.com", max_pages=21))


def test_crawl_rejects_invalid_text_limit():
    with pytest.raises(server.ScrapeError, match="max_chars"):
        asyncio.run(server.crawl_site("https://example.com", max_chars=server.MAX_TEXT_CHARS + 1))
