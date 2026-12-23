import json
from unittest.mock import patch

import pytest

from agent_scraper.server import ScrapeError, _extract, _validate_public_url, crawl_site


def test_extract_returns_text_title_and_absolute_links():
    result = _extract(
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
    with pytest.raises(ScrapeError):
        _validate_public_url(url)


def test_crawl_rejects_invalid_page_limit():
    with pytest.raises(ScrapeError, match="max_pages"):
        crawl_site("https://example.com", max_pages=21)
