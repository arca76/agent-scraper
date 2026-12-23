# Agent Web Scraper

A Python MCP server that gives an AI agent two tools:

- `scrape_url`: fetch one page, extract readable text/title/links, and optionally render JavaScript-heavy pages.
- `crawl_site`: follow same-host links with a strict page limit.

Use it only on sites you are authorized to access and follow each site's terms and applicable laws. The server limits response size, redirects, links, and crawl depth, and blocks non-public IP destinations.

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

Restart the client after saving its MCP configuration. The tools return JSON strings; `scrape_url` automatically uses Chromium when static HTML has little readable text. Set `render_js` to `false` to disable browser rendering.

## Development

```bash
pip install -e '.[dev]'
pytest
```
