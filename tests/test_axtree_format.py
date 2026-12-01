from unittest.mock import MagicMock, patch

from scrapfly import CrawlerConfig, ScrapeConfig
from scrapfly.crawler.crawl import Crawl
from scrapfly.scrape_config import Format, FormatOption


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


def test_crawl_read_batch_distinguishes_axtree_from_text():
    raw_body = (
        b"--b1\r\nContent-Type: text/plain\r\nContent-Location: https://web-scraping.dev/products\r\n"
        b"X-Scrapfly-Content-Format: axtree\r\n\r\nh1: Products\r\n"
        b"--b1\r\nContent-Type: text/plain\r\nContent-Location: https://web-scraping.dev/products\r\n"
        b"X-Scrapfly-Content-Format: text\r\n\r\nProducts\r\n"
        b"--b1--\r\n"
    )
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"Content-Type": "multipart/related; boundary=b1"}
    resp.content = raw_body

    client = MagicMock()
    client.host = "https://api.web-scraping.dev"
    client.key = "test-key"
    client.verify = True

    crawl = Crawl(client, CrawlerConfig(url="https://web-scraping.dev/products"))
    crawl._uuid = "crawl-1"

    with patch("requests.post", return_value=resp):
        parsed = crawl.read_batch(["https://web-scraping.dev/products"], formats=["axtree", "text"])
    assert parsed["https://web-scraping.dev/products"]["axtree"].strip() == "h1: Products"
    assert parsed["https://web-scraping.dev/products"]["text"].strip() == "Products"

    fallback_resp = MagicMock()
    fallback_resp.status_code = 200
    fallback_resp.headers = {"Content-Type": "multipart/related; boundary=b1"}
    fallback_resp.content = (
        b"--b1\r\nContent-Type: text/plain\r\nContent-Location: https://web-scraping.dev/products\r\n\r\n"
        b"h1: Products\r\n--b1--\r\n"
    )

    with patch("requests.post", return_value=fallback_resp):
        fallback = crawl.read_batch(["https://web-scraping.dev/products"], formats=["axtree"])
    assert fallback["https://web-scraping.dev/products"]["axtree"].strip() == "h1: Products"
    assert "text" not in fallback["https://web-scraping.dev/products"]
