import pytest

from scrapfly import CrawlerConfig, ScrapeConfig
from scrapfly.crawler.crawl import Crawl
from scrapfly.scrape_config import Format, FormatOption

from tests.test_clients import run


def test_scrape_config_accepts_axtree_format_and_options():
    config = ScrapeConfig(
        url="https://web-scraping.dev/products",
        format=Format.AXTREE,
        format_options=[FormatOption.NO_LINKS, FormatOption.ONLY_CONTENT],
    )
    params = config.to_api_params(key="test-key")
    assert params["format"] == "axtree:no_links,only_content"


def test_crawler_config_accepts_axtree_content_format():
    config = CrawlerConfig(
        url="https://web-scraping.dev/products",
        content_formats=["axtree"],
    )
    params = config.to_api_params()
    assert params["content_formats"] == ["axtree"]


PRODUCTS = "https://web-scraping.dev/products"


@pytest.mark.parametrize("formats, parts, contents", [
    pytest.param(
        ["axtree", "text"], [("text/plain", "axtree", "h1: Products"), ("text/plain", "text", "Products")],
        {"axtree": "h1: Products", "text": "Products"}, id="format header",
    ),
    pytest.param(["axtree"], [("text/plain", None, "h1: Products")], {"axtree": "h1: Products"}, id="axtree alone"),
    pytest.param(["text"], [("text/plain", None, "Products")], {"text": "Products"}, id="text alone"),
    pytest.param(
        ["markdown", "json"], [("text/markdown", None, "# Products"), ("application/json", None, '{"id": 1}')],
        {"markdown": "# Products", "json": '{"id": 1}'}, id="content types",
    ),
])
def test_read_batch_formats(formats, parts, contents):
    # a part with no URL and one of no known format are left out
    body = "--b1\r\nContent-Type: text/html\r\n\r\n<h1>Products</h1>\r\n"
    body += f"--b1\r\nContent-Type: application/octet-stream\r\nContent-Location: {PRODUCTS}\r\n\r\nProducts\r\n"

    for content_type, name, text in parts:
        header = f"X-Scrapfly-Content-Format: {name}\r\n" if name else ""
        body += f"--b1\r\nContent-Type: {content_type}\r\nContent-Location: {PRODUCTS}\r\n{header}\r\n{text}\r\n"

    async def scenario(client):
        crawl = Crawl(client, CrawlerConfig(url=PRODUCTS))
        crawl._uuid = "crawl-1"

        return crawl.read_batch([PRODUCTS], formats=formats)

    reply = 200, {"content-type": "multipart/related; boundary=b1"}, [f"{body}--b1--\r\n".encode()]
    batch, _ = run("sync", lambda seen: reply, scenario)

    assert batch == {PRODUCTS: contents}


@pytest.mark.parametrize("content_type, encoding", [
    pytest.param("text/markdown", "utf-8", id="no charset"),
    pytest.param("text/markdown; charset=iso-8859-1", "iso-8859-1", id="charset"),
])
def test_read_batch_charset(content_type, encoding):
    body = f"--b1\r\nContent-Type: {content_type}\r\nContent-Location: {PRODUCTS}\r\n\r\nCafé\r\n--b1--\r\n"

    async def scenario(client):
        crawl = Crawl(client, CrawlerConfig(url=PRODUCTS))
        crawl._uuid = "crawl-1"

        return crawl.read_batch([PRODUCTS], formats=["markdown"])

    reply = 200, {"content-type": "multipart/related; boundary=b1"}, [body.encode(encoding)]
    batch, _ = run("sync", lambda seen: reply, scenario)

    assert batch == {PRODUCTS: {"markdown": "Café"}}
