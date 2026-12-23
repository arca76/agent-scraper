# Agent Web Scraper

A Python MCP server that gives an AI agent two tools:

- `scrape_url`: fetch one page, extract readable text/title/links, and optionally render JavaScript-heavy pages.
- `crawl_site`: follow same-host links with a strict page limit.

Use it only on sites you are authorized to access and follow each site's terms and applicable laws. The server limits response size, redirects, links, crawl depth, concurrency, and returned text, and blocks non-public IP destinations based on cached DNS preflight checks.

## Install

Python 3.11+ is required.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

For JavaScript-rendered pages, install the browser extra and Chromium:

```bash
pip install -e '.[browser]'
playwright install chromium
```

Run the MCP server over standard input/output:

```bash
agent-web-scraper
```

## Configure an MCP client

For clients that accept a JSON `mcpServers` configuration, use an absolute path to this checkout:

```json
{
  "mcpServers": {
    "agent-web-scraper": {
      "command": "/absolute/path/to/agent-scraper/.venv/bin/agent-web-scraper"
    }
  }
}
```

Restart the client after saving its MCP configuration. The tools return JSON strings; `scrape_url` automatically uses Chromium when static HTML has little readable text. The Chromium process is reused while each page receives a fresh browser context. Set `render_js` to `false` to disable browser rendering.

`scrape_url` and `crawl_site` accept `max_chars` (default 20,000; maximum 100,000). For a crawl, it limits the total text across all returned pages. The crawl uses one asynchronous HTTP client and handles individual page errors without stopping the remaining pages.

DNS results are cached for five minutes and at most four pages are fetched at once. The cache reduces repeated lookups but does not by itself prevent DNS rebinding; peer-address verification or a pinned-IP transport is not yet implemented.

## Development

```bash
pip install -e '.[dev]'
pytest
```
