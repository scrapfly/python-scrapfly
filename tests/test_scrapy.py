"""
ScrapflySpider crawls through a fake Scrapfly API in every way the installed Scrapy runs: its reactors, and no reactor.
ScrapflyMiddleware retries a request whose connection was never made or whose error is retryable, and no other.
"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

pytest.importorskip('scrapy')

from scrapy import Request, crawler  # noqa: E402
from twisted.internet.error import ConnectionRefusedError, DNSLookupError, TimeoutError  # noqa: E402
from twisted.web._newclient import ResponseNeverReceived  # noqa: E402

from scrapfly import ScrapeConfig, ScrapflyError  # noqa: E402
from scrapfly.scrapy import ScrapflyScrapyRequest  # noqa: E402
from scrapfly.scrapy.middleware import ScrapflyMiddleware  # noqa: E402

pytestmark = pytest.mark.unit

CRAWL = Path(__file__).with_name('scrapy_crawl.py')

# The default reactor, the asyncio one, and from Scrapy 2.14 no reactor at all.
MODES = ['default', 'asyncio'] + (['reactorless'] if hasattr(crawler, 'AsyncCrawlerProcess') else [])


@pytest.mark.parametrize('mode', MODES)
def test_spider_crawls_follows_and_retries(mode):
    run = subprocess.run([sys.executable, str(CRAWL), mode], capture_output=True, text=True, timeout=180)
    assert run.stdout.strip(), run.stderr[-3000:]
    result = json.loads(run.stdout.strip().splitlines()[-1])

    assert result['titles'] == ['page 1', 'page 2', 'page 3'], run.stderr[-3000:]
    # A plain Request reaches Scrapy's own http handler, not the Scrapfly one again.
    assert result['plain'] == ([] if mode == 'reactorless' else ['plain']), run.stderr[-3000:]
    assert result['finish_reason'] == 'finished'
    # Page 2 answers one retryable error first: retried once, both answers billed.
    assert result['retries'] == 1
    assert result['api_cost'] == 4
    assert [warning for warning in result['warnings'] if 'scrapfly' in warning.partition(': ')[2].lower() or '/scrapfly/' in warning.partition(': ')[0]] == []


class RetryingSpider:
    """Records each failure ScrapflyMiddleware hands to retry()."""

    def __init__(self):
        self.retried = []

    def retry(self, request, reason, delay=None):
        self.retried.append(reason)


def process_exception(request, exception):
    """What ScrapflyMiddleware retries for the request, and what it raises."""
    spider = RetryingSpider()

    try:
        asyncio.run(ScrapflyMiddleware().process_exception(request, exception, spider))
    except Exception as error:
        return spider.retried, error

    return spider.retried, None


@pytest.mark.parametrize('exception,retried', [
    pytest.param(httpx.ReadTimeout('timed out'), False, id='read-timeout'),
    pytest.param(httpx.ConnectError('refused'), True, id='connect-error'),
    pytest.param(httpx.ConnectTimeout('timed out'), True, id='connect-timeout'),
    pytest.param(httpx.RemoteProtocolError('closed'), False, id='dropped-connection'),
    pytest.param(httpx.ReadError('reset'), False, id='reset-connection'),
    pytest.param(httpx.PoolTimeout('full'), True, id='pool-timeout'),
    pytest.param(ConnectionRefusedError(), True, id='twisted-refused-connection'),
    pytest.param(TimeoutError(), True, id='twisted-connect-timeout'),
    pytest.param(DNSLookupError(), True, id='twisted-unknown-host'),
    pytest.param(ResponseNeverReceived([]), False, id='twisted-dropped-connection'),
    pytest.param(ScrapflyError(message='busy', code='ERR::SCRAPE::NETWORK_ERROR', http_status_code=503, is_retryable=True), True, id='retryable-api-error'),
])
def test_middleware_retry(exception, retried):
    request = ScrapflyScrapyRequest(scrape_config=ScrapeConfig(url='https://web-scraping.dev/product/1'))

    assert process_exception(request, exception) == (([exception], None) if retried else ([], exception))


def test_middleware_plain_request():
    """A plain Request raises its own error, even a refused connection."""
    refused = ConnectionRefusedError()

    assert process_exception(Request('https://web-scraping.dev/product/1'), refused) == ([], refused)
