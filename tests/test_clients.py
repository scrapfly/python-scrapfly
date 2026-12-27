"""ScrapflyClient and AsyncScrapflyClient run the same operations: every scenario runs on both, against one fake API."""
import asyncio
import gzip
import inspect
import json
import re
import socket
import sys
import threading
import traceback
import tracemalloc
from io import BytesIO
from itertools import islice
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
import urllib3

from scrapfly import AsyncScrapflyClient, Crawl, CrawlerConfig, ExtractionConfig, ScrapeApiResponse, ScrapeConfig, ScreenshotConfig, ScrapflyClient, UpdateScheduleRequest
from scrapfly import api, api_response, async_client, client
from scrapfly.api import ScrapflyApi
from scrapfly.api_response import ApiResponse
from scrapfly.crawler.warc_utils import parse_warc
from scrapfly.errors import ApiHttpClientError, ApiHttpServerError, CrawlerPromptError, ExtractionAPIError, HttpError, ScrapflyCrawlerError, ScrapflyError, ScreenshotAPIError

pytestmark = pytest.mark.unit

KEY = 'scp-test-00000000000000000000000000000000'
HOST = 'https://api.scrapfly.test'
CLIENTS = ('sync', 'async')

# The fake API drops the connection when it answers this.
DROP = object()
# The connection to the fake API is refused when it answers this.
REFUSED = object()
# So is the connection to the proxy in front of it.
PROXY_REFUSED = object()
# No connection of the pool is free in time when it answers this.
POOL_TIMEOUT = object()
# The connection to the fake API is not made in time when it answers this.
CONNECT_TIMEOUT = object()
# The fake API takes the request and never answers when it answers this.
READ_TIMEOUT = object()
# The fake API sends the headers and stops in the body when it answers this.
BODY_READ_TIMEOUT = object()


@dataclass
class Seen:
    method: str
    path: str
    query: Dict[str, List[str]]
    body: bytes
    headers: Dict[str, str]
    url: str


Reply = Tuple[int, Dict[str, str], List[bytes]]


def json_reply(payload, status: int = 200) -> Reply:
    return status, {'content-type': 'application/json'}, [json.dumps(payload).encode()]


def envelope(content, format: str = 'text') -> dict:
    return {
        'config': {'url': 'https://web-scraping.dev/product/1', 'headers': {}},
        'context': {},
        'result': {
            'status': 'DONE', 'success': True, 'status_code': 200, 'reason': 'OK', 'error': None,
            'content': content, 'format': format, 'request_headers': {}, 'response_headers': {'content-type': 'text/html'},
            'duration': 0.1, 'log_url': 'https://scrapfly.io/dashboard/monitoring/log/01',
        },
    }


class _Chunks:
    """A raw body requests reads chunk by chunk, as the wire delivers it."""

    def __init__(self, chunks: List[bytes]):
        self._chunks = list(chunks)

    def read(self, size=None):
        return self._chunks.pop(0) if self._chunks else b''

    def close(self):
        self._chunks.clear()


def _seen(method: str, url: str, body, headers) -> Seen:
    split = urlsplit(url)
    body = body.encode() if isinstance(body, str) else (body or b'')

    return Seen(method, split.path, parse_qs(split.query), body, {k.lower(): v for k, v in headers.items()}, url)


def run(kind: str, server: Callable[[Seen], object], scenario, monkeypatch=None, host: str = HOST):
    """Run `scenario(client)` on a ScrapflyClient or an AsyncScrapflyClient wired to `server`; returns (result, requests seen)."""
    seen: List[Seen] = []

    if monkeypatch is not None:
        monkeypatch.setattr(client, 'retry_delay', lambda attempt: 0)
        monkeypatch.setattr(async_client, 'retry_delay', lambda attempt: 0)

    if kind == 'sync':
        scrapfly = ScrapflyClient(key=KEY, host=host)

        def handler(method, url, params=None, headers=None, data=None, json=None, files=None, **options):
            # The session's merge is what requests.request applies before sending.
            session = scrapfly.http_session or requests.Session()
            request = requests.Request(method=method, url=url, params=params, headers=headers, data=data, json=json, files=files)
            prepared = session.prepare_request(request)
            seen.append(_seen(prepared.method, prepared.url, prepared.body, prepared.headers))
            reply = server(seen[-1])

            if reply is DROP:
                raise requests.ConnectionError(urllib3.exceptions.ProtocolError('Connection aborted.'))

            if reply is REFUSED:
                raise requests.ConnectionError(urllib3.exceptions.MaxRetryError(None, url, urllib3.exceptions.NewConnectionError(None, 'refused')))

            if reply is PROXY_REFUSED:
                refused = urllib3.exceptions.ProxyError('Unable to connect to proxy', urllib3.exceptions.NewConnectionError(None, 'refused'))
                raise requests.exceptions.ProxyError(urllib3.exceptions.MaxRetryError(None, url, refused))

            if reply is CONNECT_TIMEOUT:
                raise requests.ConnectTimeout(urllib3.exceptions.MaxRetryError(None, url, urllib3.exceptions.ConnectTimeoutError(None, 'timed out')))

            if reply is READ_TIMEOUT:
                raise requests.ReadTimeout('timed out')

            if reply is BODY_READ_TIMEOUT:
                raise requests.ConnectionError(urllib3.exceptions.ReadTimeoutError(None, None, 'Read timed out.'))

            status, reply_headers, chunks = reply
            response = requests.Response()
            response.status_code = status
            response.headers.update(reply_headers)
            response.encoding = requests.utils.get_encoding_from_headers(response.headers)
            response.raw = _Chunks(chunks)
            response.url = prepared.url
            response.request = prepared

            return response

        scrapfly.__dict__['_http_handler'] = handler

        return asyncio.run(scenario(scrapfly)), seen

    async def handler(request: httpx.Request):
        seen.append(_seen(request.method, str(request.url), await request.aread(), request.headers))
        reply = server(seen[-1])

        if reply is DROP:
            raise httpx.RemoteProtocolError('dropped', request=request)

        if reply in (REFUSED, PROXY_REFUSED):
            raise httpx.ConnectError('refused', request=request)

        if reply is POOL_TIMEOUT:
            raise httpx.PoolTimeout('full', request=request)

        if reply is CONNECT_TIMEOUT:
            raise httpx.ConnectTimeout('timed out', request=request)

        if reply is READ_TIMEOUT:
            raise httpx.ReadTimeout('timed out', request=request)

        if reply is BODY_READ_TIMEOUT:
            async def a_body_that_stops():
                yield b'{"result": '
                raise httpx.ReadTimeout('timed out', request=request)

            return httpx.Response(200, headers={'content-type': 'application/json'}, content=a_body_that_stops())

        status, reply_headers, chunks = reply

        async def body():
            for chunk in chunks:
                yield chunk

        return httpx.Response(status, headers=reply_headers, content=body())

    class Client(AsyncScrapflyClient):
        def _new_http(self):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def main():
        async with Client(key=KEY, host=host) as scrapfly:
            return await scenario(scrapfly)

    return asyncio.run(main()), seen


async def resolve(value):
    return await value if inspect.isawaitable(value) else value


async def collect(stream) -> list:
    if hasattr(stream, '__aiter__'):
        return [item async for item in stream]

    return list(stream)


@pytest.mark.parametrize('kind', CLIENTS)
def test_scrape_reads_the_envelope(kind):
    def server(seen: Seen):
        return json_reply(envelope('<html>product</html>'))

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/product/1', render_js=True)))

    response, seen = run(kind, server, scenario)

    assert isinstance(response, ScrapeApiResponse)
    assert response.content == '<html>product</html>'
    assert (seen[0].method, seen[0].path) == ('GET', '/scrape')
    assert seen[0].query['url'] == ['https://web-scraping.dev/product/1']
    assert seen[0].query['render_js'] == ['true']
    assert 'key' not in seen[0].query
    assert seen[0].headers['authorization'] == f'Bearer {KEY}'


def test_both_clients_send_the_same_request():
    def server(seen: Seen):
        return json_reply(envelope('ok'))

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', method='POST', data={'q': 'é'}, asp=True, country='fr')))

    _, sync_seen = run('sync', server, scenario)
    _, async_seen = run('async', server, scenario)

    assert [(s.method, s.path, s.query, s.body) for s in sync_seen] == [(s.method, s.path, s.query, s.body) for s in async_seen]
    assert sync_seen[0].headers['content-type'] == async_seen[0].headers['content-type']


def test_the_screenshot_read_timeout_outlasts_the_longest_timeout_the_api_accepts():
    scrapfly = ScrapflyClient(key=KEY, host=HOST)

    timeout = scrapfly._screenshot_request(ScreenshotConfig(url='https://web-scraping.dev/product/1', timeout=120000))['timeout']

    assert timeout[1] > 120


def test_the_extraction_read_timeout_outlasts_the_longest_timeout_the_api_accepts():
    scrapfly = ScrapflyClient(key=KEY, host=HOST)

    timeout = scrapfly._extraction_request(ExtractionConfig(body='<h1>x</h1>', content_type='text/html', timeout=155))['timeout']

    assert timeout[1] > 155


@pytest.mark.parametrize('kind', CLIENTS)
def test_the_extraction_prompt_reaches_the_extraction_api_unchanged(kind):
    prompt = 'Quel est le prix en € ? réponds, merci.'

    def server(seen: Seen):
        return json_reply({'data': 'prix', 'content_type': 'application/json'})

    async def scenario(scrapfly):
        config = ExtractionConfig(body='<h1>x</h1>', content_type='text/html', extraction_prompt=prompt)
        return await resolve(scrapfly.extract(config))

    _, seen = run(kind, server, scenario)

    assert seen[0].query['extraction_prompt'] == [prompt]


def test_the_extraction_prompt_of_a_scrape_is_handed_over_unchanged():
    prompt = 'Quel est le prix en € ? réponds, merci.'
    config = ScrapeConfig(url='https://web-scraping.dev/product/1', extraction_prompt=prompt)

    params = config.to_api_params(key=KEY)

    assert params['extraction_prompt'] == prompt


@pytest.mark.parametrize('kind', CLIENTS)
def test_extraction_without_compression_sends_no_content_encoding(kind):
    def server(seen: Seen):
        return json_reply({'data': {'name': 'Box of Chocolate Candy'}, 'content_type': 'application/json'})

    async def scenario(scrapfly):
        config = ExtractionConfig(body='<h1>Box of Chocolate Candy</h1>', content_type='text/html', extraction_prompt='product name')
        return await resolve(scrapfly.extract(config))

    response, seen = run(kind, server, scenario)

    assert response.data == {'name': 'Box of Chocolate Candy'}
    assert (seen[0].method, seen[0].path) == ('POST', '/extraction')
    assert seen[0].body == b'<h1>Box of Chocolate Candy</h1>'
    assert 'content-encoding' not in seen[0].headers


@pytest.mark.parametrize('kind', CLIENTS)
def test_large_content_is_fetched_before_the_response_is_built(kind):
    def server(seen: Seen):
        if seen.path == '/scrape':
            return json_reply(envelope(HOST + '/scrape/clob/01', format='clob'))

        assert seen.path == '/scrape/clob/01' and seen.headers['authorization'] == f'Bearer {KEY}'

        return 200, {'content-type': 'text/plain'}, [b'large ', b'text']

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')))

    response, seen = run(kind, server, scenario)

    assert response.scrape_result['content'] == 'large text'
    assert response.scrape_result['format'] == 'text'
    assert [s.path for s in seen] == ['/scrape', '/scrape/clob/01']


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('format,content_type,body,expected', [
    ('clob', 'application/json', b'{"products": [{"id": 1}]}', '{"products": [{"id": 1}]}'),
    ('clob', 'text/html', b'<h1>large</h1>', '<h1>large</h1>'),
    ('blob', 'application/pdf', b'%PDF-\x00\xff', b'%PDF-\x00\xff'),
    ('blob', 'application/json', b'{"products": [{"id": 1}]}', b'{"products": [{"id": 1}]}'),
])
def test_large_object_is_returned_as_is(kind, format, content_type, body, expected):
    def server(seen: Seen):
        if seen.path == '/scrape':
            return json_reply(envelope(HOST + '/scrape/large/01', format=format))

        return 200, {'content-type': content_type}, [body]

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')))

    response, _ = run(kind, server, scenario)
    content = response.scrape_result['content']

    # The envelope around the large object is still the API result.
    assert response.config['url'] == 'https://web-scraping.dev/product/1'
    assert response.scrape_result['success'] is True

    if format == 'clob':
        assert isinstance(content, str) and content == expected
        assert response.scrape_result['format'] == 'text'
    else:
        assert isinstance(content, BytesIO) and content.read() == expected
        assert response.scrape_result['format'] == 'binary'


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('status,headers,body,error', [
    (404, {'content-type': 'application/json'}, json.dumps({'reason': 'Not Found', 'message': 'Large Object 01 not found', 'error_id': '01', 'http_code': 404}).encode(), ApiHttpClientError),
    (500, {'content-type': 'application/json'}, json.dumps({'reason': 'Internal Server Error', 'message': 'Internal Error', 'error_id': '01', 'http_code': 500}).encode(), ApiHttpServerError),
    (502, {'content-type': 'text/html'}, b'<h1>Bad Gateway</h1>', requests.HTTPError),
])
@pytest.mark.parametrize('format', ['clob', 'blob'])
def test_a_large_object_error_is_raised_not_returned_as_the_page(kind, status, headers, body, error, format):
    def server(seen: Seen):
        if seen.path == '/scrape':
            return json_reply(envelope(HOST + '/scrape/large_object/01', format=format))

        return status, headers, [body]

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')))

    with pytest.raises(error) as raised:
        run(kind, server, scenario)

    # A traceback prints the chained causes too, as Sentry and logger.exception do.
    assert KEY not in ''.join(traceback.format_exception(raised.value))


@pytest.mark.parametrize('content_encoding,body,expected', [
    ('gz', gzip.compress(b'large text'), b'large text'),
    # The HTTP client inflated it and left the header: the body is returned as it is.
    ('brotli', b'large text', b'large text'),
    # A .gz file served gzip: urllib3 inflated one layer, the file is the content.
    ('gzip', gzip.compress(b'large text'), gzip.compress(b'large text')),
    ('', b'large text', b'large text'),
])
def test_an_api_response_undoes_only_the_encoding_left_in_place(content_encoding, body, expected):
    response = requests.Response()
    response.status_code = 200
    response.headers['content-encoding'] = content_encoding
    response._content = body

    assert ApiResponse(request=response.request, response=response).decompress() == expected


def test_an_api_response_past_the_decompression_limit_raises(monkeypatch):
    monkeypatch.setattr(api_response, 'MAX_DECOMPRESSED_SIZE', 16)
    response = requests.Response()
    response.status_code = 200
    response.headers['content-encoding'] = 'gz'
    response._content = gzip.compress(b'x' * 1024)

    with pytest.raises(api_response.WebhookBodyTooLarge):
        ApiResponse(request=response.request, response=response).decompress()


@pytest.mark.parametrize('kind', CLIENTS)
def test_compressed_json_large_object_stays_text(kind):
    # `gz` is gzip that urllib3 does not inflate. The SDK must, and must not parse the JSON.
    page = b'{"products": [{"id": 1}]}'

    def server(seen: Seen):
        if seen.path == '/scrape':
            return json_reply(envelope(HOST + '/scrape/clob/02', format='clob'))

        return 200, {'content-type': 'application/json', 'content-encoding': 'gz'}, [gzip.compress(page)]

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')))

    response, _ = run(kind, server, scenario)

    assert response.scrape_result['content'] == page.decode()
    assert response.scrape_result['format'] == 'text'
    assert response.config['url'] == 'https://web-scraping.dev/product/1'
    assert response.scrape_result['success'] is True


@pytest.mark.parametrize('kind', CLIENTS)
def test_a_json_scrape_envelope_is_still_parsed(kind):
    """Sharing decompression with large objects must not skip parsing a real API envelope."""
    def server(seen: Seen):
        return json_reply(envelope('{"products": [{"id": 1}]}'))

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/products.json')))

    response, seen = run(kind, server, scenario)

    assert response.scrape_result['content'] == '{"products": [{"id": 1}]}'
    assert response.scrape_result['format'] == 'text'
    assert response.config['url'] == 'https://web-scraping.dev/product/1'
    assert len(seen) == 1


CAPTURE_AND_EXTRACTION = [
    pytest.param(lambda scrapfly: scrapfly.screenshot(ScreenshotConfig(url='https://web-scraping.dev/')), id='screenshot'),
    pytest.param(lambda scrapfly: scrapfly.extract(ExtractionConfig(body='<h1>x</h1>', content_type='text/html', extraction_prompt='title')), id='extraction'),
]

# The calls the API runs: one whose read times out is not sent again.
RUN_BY_THE_API = [
    pytest.param(lambda scrapfly: scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')), id='scrape'),
    *CAPTURE_AND_EXTRACTION,
    pytest.param(lambda scrapfly: scrapfly.crawl_search(crawl_ids=['0198aaaa'], query='product'), id='crawl-search'),
]

# The crawl creates: a seed URL, sent as JSON, and a URL list, sent as a multipart upload.
CRAWL_CREATES = [
    pytest.param(lambda scrapfly: scrapfly.start_crawl(CrawlerConfig(url='https://web-scraping.dev/')), id='start-crawl'),
    pytest.param(lambda scrapfly: scrapfly.start_crawl(CrawlerConfig(url_list=['https://web-scraping.dev/product/1'])), id='start-crawl-url-list'),
]

# The reads of a result: one whose read times out is sent again.
READS = [
    pytest.param(lambda scrapfly: scrapfly.get_crawl_status('0198aaaa'), id='crawl-status'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_urls('0198aaaa'), id='crawl-urls'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_contents('0198aaaa'), id='crawl-contents'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_contents_batch('0198aaaa', ['https://web-scraping.dev/product/1']), id='crawl-contents-batch'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_artifact('0198aaaa'), id='crawl-artifact'),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_history('0198aaaa'), id='crawl-refresh-history'),
]

CRAWL_STATE = {'urls_visited': 1, 'urls_extracted': 1, 'urls_to_crawl': 0, 'urls_failed': 0, 'urls_skipped': 0, 'api_credit_used': 1, 'duration': 2}

MULTIPART = {'content-type': 'multipart/related; boundary=b1'}
BATCH = (
    b'--b1\r\nContent-Type: text/html\r\nContent-Location: https://web-scraping.dev/product/1\r\n\r\n<h1>Product</h1>\r\n'
    b'--b1--\r\n'
)

# What the fake API answers on each path once it answers.
ANSWERS = {
    '/scrape': json_reply(envelope('ok')),
    '/screenshot': (200, {'content-type': 'image/jpeg'}, [b'image']),
    '/extraction': (200, {'content-type': 'image/jpeg'}, [b'image']),
    '/crawl': json_reply({'crawler_uuid': '0198aaaa', 'status': 'PENDING'}, status=201),
    '/crawl/search': json_reply({'query': 'product', 'mode': 'hybrid', 'limit': 10, 'completeness': 'exact', 'results': []}),
    '/crawl/0198aaaa/status': json_reply({'crawler_uuid': '0198aaaa', 'status': 'DONE', 'is_success': True, 'is_finished': True, 'state': CRAWL_STATE}),
    '/crawl/0198aaaa/urls': (200, {'content-type': 'text/plain'}, [b'https://web-scraping.dev/product/1\n']),
    '/crawl/0198aaaa/contents': json_reply({'contents': {'https://web-scraping.dev/product/1': '<h1>Product</h1>'}, 'links': {}}),
    '/crawl/0198aaaa/contents/batch': (200, MULTIPART, [BATCH]),
    '/crawl/0198aaaa/artifact': (200, {'content-type': 'application/gzip'}, [b'warc']),
    '/crawl/0198aaaa/refresh': json_reply({'refresh': {'enabled': True, 'last_run_at': '2026-12-24 10:00:00', 'status': 'SCHEDULED'}}),
    '/crawl/0198aaaa/refresh/history': json_reply({'enabled': True, 'interval_seconds': 86400, 'status': 'SCHEDULED', 'history': []}),
}


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call,sends', [
    *[pytest.param(*row.values, 1, id=row.id) for row in RUN_BY_THE_API],
    *[pytest.param(*row.values, 5, id=row.id) for row in READS],
])
@pytest.mark.parametrize('timeout', [READ_TIMEOUT, BODY_READ_TIMEOUT], ids=['waiting-for-the-headers', 'reading-the-body'])
def test_a_read_timeout_sends_a_call_again_only_when_it_reads_a_result(kind, call, sends, timeout, monkeypatch):
    requests_seen = []

    def server(seen: Seen):
        requests_seen.append(seen)

        return timeout

    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    with pytest.raises((requests.ReadTimeout, requests.ConnectionError, httpx.ReadTimeout)):
        run(kind, server, scenario, monkeypatch)

    assert len(requests_seen) == sends


@pytest.mark.parametrize('kind,call,failure', [
    pytest.param(kind, *row.values, failure, id=f'{kind}-{row.id}-{name}')
    for kinds, rows, failure, name in [
        (CLIENTS, [*RUN_BY_THE_API, *READS], REFUSED, 'refused'),
        (CLIENTS, [*RUN_BY_THE_API, *READS], PROXY_REFUSED, 'proxy-refused'),
        (CLIENTS, [*RUN_BY_THE_API, *READS], CONNECT_TIMEOUT, 'connect-timeout'),
        (CLIENTS, READS, DROP, 'dropped'),
        # requests waits for a connection of its pool without a limit.
        (['async'], [*RUN_BY_THE_API, *READS], POOL_TIMEOUT, 'pool-timeout'),
    ]
    for kind in kinds
    for row in rows
])
def test_a_connection_that_fails_is_sent_again(kind, call, failure, monkeypatch):
    failures = [failure, failure]

    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    def server(seen: Seen):
        if failures:
            return failures.pop()

        return ANSWERS[seen.path]

    _, seen = run(kind, server, scenario, monkeypatch)

    assert len(seen) == 3


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call', CAPTURE_AND_EXTRACTION)
def test_an_error_answer_without_an_envelope_is_raised(kind, call):
    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    with pytest.raises(ApiHttpServerError) as raised:
        run(kind, lambda seen: (502, {'content-type': 'text/plain'}, [b'Bad Gateway']), scenario)

    assert raised.value.http_status_code == 502 and 'Bad Gateway' in str(raised.value)
    assert KEY not in ''.join(traceback.format_exception(raised.value))


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call,error', [
    pytest.param(CAPTURE_AND_EXTRACTION[0].values[0], ScreenshotAPIError, id='screenshot'),
    pytest.param(CAPTURE_AND_EXTRACTION[1].values[0], ExtractionAPIError, id='extraction'),
])
def test_a_client_error_answer_without_an_envelope_raises_the_error_of_its_api(kind, call, error):
    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    with pytest.raises(error) as raised:
        run(kind, lambda seen: (404, {'content-type': 'text/html'}, [b'<h1>Not Found</h1>']), scenario)

    assert raised.value.http_status_code == 404


@pytest.mark.parametrize('kind', CLIENTS)
def test_a_screenshot_error_answer_without_an_envelope_is_returned_under_no_raise(kind):
    async def scenario(scrapfly):
        return await resolve(scrapfly.screenshot(ScreenshotConfig(url='https://web-scraping.dev/'), no_raise=True))

    response, _ = run(kind, lambda seen: (502, {'content-type': 'text/plain'}, [b'Bad Gateway']), scenario)

    assert response.screenshot_success is False and response.image == ''
    assert response.error['http_code'] == 502


@pytest.mark.parametrize('kind', CLIENTS)
def test_an_extraction_error_returned_under_no_raise_carries_its_envelope(kind):
    envelope_of_error = {'reason': 'Unprocessable', 'message': 'nothing to extract', 'error_id': '01', 'http_code': 422, 'code': 'ERR::EXTRACTION::NO_CONTENT', 'retryable': False}

    async def scenario(scrapfly):
        config = ExtractionConfig(body='<h1>x</h1>', content_type='text/html', extraction_prompt='title')

        return await resolve(scrapfly.extract(config, no_raise=True))

    response, _ = run(kind, lambda seen: json_reply(envelope_of_error, status=422), scenario)

    assert response.error['code'] == 'ERR::EXTRACTION::NO_CONTENT'
    assert response.data is None and response.extraction_success is False
    assert response.job_uuid is None


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('status, answer, job, data', [
    pytest.param(201, {'success': True, 'job_uuid': 'job-1', 'webhook_name': 'my-webhook'}, 'job-1', None, id='queued'),
    pytest.param(200, {'data': 'candy', 'content_type': 'text/plain'}, None, 'candy', id='extracted'),
    pytest.param(200, {'data': 'candy', 'content_type': 'text/plain', 'job_uuid': 'job-1'}, None, 'candy', id='extracted with a job'),
])
def test_extraction_job_uuid(kind, status, answer, job, data):
    async def scenario(scrapfly):
        return await resolve(scrapfly.extract(ExtractionConfig(body='<h1>x</h1>', content_type='text/html', webhook='my-webhook')))

    response, _ = run(kind, lambda seen: json_reply(answer, status=status), scenario)

    assert response.job_uuid == job
    assert response.extraction_result == answer
    assert response.data == data
    assert response.content_type == answer.get('content_type')
    assert response.extraction_success is (data is not None)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('reply', [
    pytest.param(json_reply({'success': True}, status=201), id='no job'),
    pytest.param(json_reply({'success': True, 'job_uuid': ''}, status=201), id='empty job'),
    pytest.param((201, {'content-type': 'text/plain'}, [b'Created']), id='text'),
])
@pytest.mark.parametrize('raise_on_upstream_error', [True, False])
def test_extraction_201_without_job(kind, reply, raise_on_upstream_error):
    async def scenario(scrapfly):
        config = ExtractionConfig(
            body='<h1>x</h1>', content_type='text/html', webhook='my-webhook', raise_on_upstream_error=raise_on_upstream_error
        )
        with pytest.raises(ExtractionAPIError) as raised:
            await resolve(scrapfly.extract(config))

        return raised.value, await resolve(scrapfly.extract(config, no_raise=True))

    (error, response), _ = run(kind, lambda seen: reply, scenario)

    assert error.http_status_code == 201
    assert 'without a job_uuid' in str(error)
    assert response.error['http_code'] == 201
    assert response.data is None
    assert response.extraction_success is False


@pytest.mark.parametrize('kind', CLIENTS)
def test_an_error_envelope_with_upstream_errors_allowed_is_returned(kind):
    envelope_of_error = {'reason': 'Unprocessable', 'message': 'no capture', 'error_id': '01', 'http_code': 422, 'code': 'ERR::SCREENSHOT::UNABLE_TO_TAKE_SCREENSHOT', 'retryable': False}

    async def scenario(scrapfly):
        return await resolve(scrapfly.screenshot(ScreenshotConfig(url='https://web-scraping.dev/', raise_on_upstream_error=False)))

    response, _ = run(kind, lambda seen: json_reply(envelope_of_error, status=422), scenario)

    assert response.screenshot_success is False


@pytest.mark.parametrize('kind', [*CLIENTS, 'open'])
@pytest.mark.parametrize('listens,sends', [(True, 1), (False, 5)], ids=['dropped', 'refused'])
def test_scrape_resend_over_a_socket(kind, listens, sends, monkeypatch):
    """The errors the HTTP libraries raise themselves: a connection that drops, and one that is refused."""
    waits = []
    monkeypatch.setattr(client, 'retry_delay', lambda attempt: waits.append(attempt) or 0)
    monkeypatch.setattr(async_client, 'retry_delay', lambda attempt: waits.append(attempt) or 0)
    accepted = []

    with socket.create_server(('127.0.0.1', 0)) as listener:
        host = f'http://127.0.0.1:{listener.getsockname()[1]}'

        def drop():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return

                accepted.append(connection.recv(65536))
                connection.close()

        if listens:
            threading.Thread(target=drop, daemon=True).start()
        else:
            listener.close()

        async def main():
            config = ScrapeConfig(url='https://web-scraping.dev/')

            if kind == 'sync':
                return ScrapflyClient(key=KEY, host=host).scrape(config)

            if kind == 'open':
                with ScrapflyClient(key=KEY, host=host) as scrapfly:
                    return scrapfly.scrape(config)

            async with AsyncScrapflyClient(key=KEY, host=host) as scrapfly:
                return await scrapfly.scrape(config)

        with pytest.raises((requests.ConnectionError, httpx.TransportError)):
            asyncio.run(main())

        if listens:
            listener.shutdown(socket.SHUT_RDWR)

    assert len(waits) + 1 == sends
    assert len(accepted) == (1 if listens else 0)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('config', [
    pytest.param({'method': 'HEAD'}, id='head'),
    pytest.param({'proxified_response': True}, id='proxified'),
])
def test_scrape_redirect_is_returned(kind, config):
    """The redirect of the scraped page is the answer: nothing asks for its address, which here refuses connections."""
    requested = []

    class Api(BaseHTTPRequestHandler):
        def answer(self):
            requested.append(self.command)
            self.send_response(302)
            self.send_header('Location', 'http://127.0.0.1:9/next')
            self.send_header('Content-Length', '0')
            self.end_headers()

        do_GET = do_HEAD = answer

        def log_message(self, *args):
            pass

    async def main():
        scrape_config = ScrapeConfig(url='https://web-scraping.dev/', **config)

        if kind == 'sync':
            return ScrapflyClient(key=KEY, host=host).scrape(scrape_config)

        async with AsyncScrapflyClient(key=KEY, host=host) as scrapfly:
            return await scrapfly.scrape(scrape_config)

    with ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        host = f'http://127.0.0.1:{server.server_port}'
        threading.Thread(target=server.serve_forever, daemon=True).start()

        result = asyncio.run(main())

        server.shutdown()

    assert (requested, result.status_code) == ([config.get('method', 'GET')], 302)


def https_address(url: str) -> str:
    """The https address an http host redirects `url` to: its own name, with no user and no port."""
    asked = urlsplit(url)

    return asked._replace(scheme='https', netloc=asked.hostname).geturl()


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('method, data', [('GET', None), ('POST', {'page': 1})], ids=['get', 'post'])
@pytest.mark.parametrize('status, host', [
    pytest.param(301, 'http://api.scrapfly.test', id='301'),
    pytest.param(308, 'http://api.scrapfly.test', id='308'),
    pytest.param(308, 'http://api.scrapfly.test:80', id='standard port'),
    pytest.param(308, 'http://user:pass@api.scrapfly.test', id='user'),
])
def test_scrape_https_upgrade(kind, method, data, status, host, monkeypatch):
    """A scrape goes once to the https address of its host, with its method, its headers and its body."""
    def server(seen: Seen):
        if seen.url.startswith('http://'):
            return status, {'location': https_address(seen.url)}, []

        return json_reply(envelope('page'))

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', method=method, data=data)))

    answer, (asked, upgraded) = run(kind, server, scenario, monkeypatch, host)

    assert answer.content == 'page'
    assert upgraded.url == asked.url.replace('http://', 'https://', 1).replace(':80/', '/', 1)
    assert replace(upgraded, url=asked.url) == asked


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('host, location', [
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://api', 'https://www', 1), id='other host'),
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://', 'https://', 1).replace('/scrape?', '/login?', 1), id='other path'),
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://', 'https://', 1) + '&page=2', id='other query'),
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://', 'https://', 1) + '#top', id='fragment'),
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://', 'https://user@', 1), id='user'),
    pytest.param('http://api.scrapfly.test', lambda url: url.replace('http://api.scrapfly.test', 'https://api.scrapfly.test:8443', 1), id='other port'),
    pytest.param('http://api.scrapfly.test:8080', https_address, id='from another port'),
    pytest.param('http://api.scrapfly.test', lambda url: url, id='same address'),
    pytest.param('https://api.scrapfly.test', lambda url: url.replace('https://', 'http://', 1), id='https to http'),
    pytest.param('http://api.scrapfly.test', lambda url: 'https://[api/scrape', id='malformed'),
])
def test_scrape_other_redirect(kind, host, location, monkeypatch):
    """Any other redirect is the answer of the scrape."""
    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', proxified_response=True)))

    answer, requests_seen = run(kind, lambda seen: (308, {'location': location(seen.url)}, []), scenario, monkeypatch, host)

    assert (answer.status_code, len(requests_seen)) == (308, 1)


@pytest.mark.parametrize('kind', CLIENTS)
def test_scrape_second_redirect(kind, monkeypatch):
    """The redirect of the https address is the answer of the scrape, back to http as well."""
    def server(seen: Seen):
        if seen.url.startswith('http://'):
            return 308, {'location': https_address(seen.url)}, []

        return 302, {'location': seen.url.replace('https://', 'http://', 1)}, []

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', proxified_response=True)))

    answer, requests_seen = run(kind, server, scenario, monkeypatch, 'http://api.scrapfly.test')

    assert (answer.status_code, len(requests_seen)) == (302, 2)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('failure, sends', [(REFUSED, 5), (DROP, 1)], ids=['refused', 'dropped'])
def test_scrape_https_upgrade_failure(kind, failure, sends, monkeypatch):
    """The request to the https address alone is sent again, and only when its connection is refused."""
    schemes = []

    def server(seen: Seen):
        schemes.append(urlsplit(seen.url).scheme)

        return (308, {'location': https_address(seen.url)}, []) if schemes[-1] == 'http' else failure

    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/')))

    with pytest.raises((requests.ConnectionError, httpx.TransportError)):
        run(kind, server, scenario, monkeypatch, 'http://api.scrapfly.test')

    assert schemes == ['http', *['https'] * sends]


@pytest.mark.parametrize('opened', [False, True], ids=['sync', 'open'])
@pytest.mark.parametrize('call, sends', [
    *[pytest.param(*row.values, 1, id=row.id) for row in RUN_BY_THE_API if row.id != 'scrape'],
    pytest.param(lambda scrapfly: scrapfly.get_crawl_status('0198aaaa'), 5, id='crawl-status'),
])
def test_redirect_to_a_refused_connection(call, sends, opened, monkeypatch):
    """A call the API runs was sent once its redirect is followed: it is not sent again. A read is."""
    monkeypatch.setattr(client, 'retry_delay', lambda attempt: 0)
    asked = []

    class Api(BaseHTTPRequestHandler):
        def answer(self):
            asked.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
            self.send_response(307)
            self.send_header('Location', refused)
            self.send_header('Content-Length', '0')
            self.end_headers()

        do_GET = do_POST = answer

        def log_message(self, *args):
            pass

    with socket.create_server(('127.0.0.1', 0)) as listener:
        refused = f'http://127.0.0.1:{listener.getsockname()[1]}/next'

    with ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        scrapfly = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{server.server_port}')

        if opened:
            scrapfly.open()

        with pytest.raises(requests.ConnectionError):
            call(scrapfly)

        scrapfly.close()
        server.shutdown()

    assert len(asked) == sends


def test_screenshot_redirect_is_followed():
    """A redirect of the API's own address leads to the image."""
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            moved = self.path.startswith('/screenshot')
            self.send_response(302 if moved else 200)
            self.send_header('Location', '/image')
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', '0' if moved else '5')
            self.end_headers()
            self.wfile.write(b'' if moved else b'image')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        scrapfly = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{server.server_port}')

        result = scrapfly.screenshot(ScreenshotConfig(url='https://web-scraping.dev/'))

        server.shutdown()

    assert result.image == b'image'


LOG = {'x-scrapfly-log': '01HEAD', 'x-scrapfly-log-url': 'https://web-scraping.dev/log'}


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('status, webhook, log, want', [
    pytest.param(200, None, LOG, ('DONE', True, 200), id='done'),
    pytest.param(200, None, {}, ('DONE', True, 200), id='no log'),
    pytest.param(302, None, LOG, ('DONE', True, 302), id='redirect'),
    pytest.param(200, 'my-webhook', {}, ('QUEUED', False, 0), id='webhook'),
    pytest.param(302, 'my-webhook', {}, ('DONE', True, 302), id='webhook redirect'),
    pytest.param(200, 'my-webhook', LOG, ('DONE', True, 200), id='webhook done'),
])
def test_scrape_head_result(kind, status, webhook, log, want, monkeypatch):
    """The result of a HEAD scrape comes from the headers of the answer."""
    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', method='HEAD', webhook=webhook)))

    answer, _ = run(kind, lambda request: (status, log, []), scenario, monkeypatch)

    result = answer.scrape_result
    assert (result['status'], result['success'], result['status_code']) == want
    assert (answer.result['uuid'], result['log_url']) == (log.get('x-scrapfly-log', ''), log.get('x-scrapfly-log-url', ''))
    assert answer.success


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('status, error_class', [(404, ApiHttpClientError), (502, ApiHttpServerError)])
def test_scrape_head_error_without_code(kind, status, error_class, monkeypatch):
    """A HEAD answer that names no error code raises the typed error of its status."""
    async def scenario(scrapfly):
        return await resolve(scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/', method='HEAD')))

    with pytest.raises(ScrapflyError) as raised:
        run(kind, lambda request: (status, {}, []), scenario, monkeypatch)

    assert (type(raised.value), raised.value.http_status_code) == (error_class, status)


UNSAFE_TO_REPEAT = [
    pytest.param(lambda scrapfly: scrapfly.cancel_crawl('7c7a7c3e'), id='crawl cancel'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_run_stop('run-1'), id='cloud browser run stop'),
    *CRAWL_CREATES,
    *RUN_BY_THE_API,
]


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call', UNSAFE_TO_REPEAT)
@pytest.mark.parametrize('reply', [
    pytest.param(DROP, id='dropped connection'),
    pytest.param((502, {'content-type': 'text/plain'}, [b'Bad Gateway']), id='bad gateway'),
])
def test_a_call_unsafe_to_repeat_is_sent_once(kind, call, reply, monkeypatch):
    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    seen = []

    def server(request: Seen):
        seen.append(request)

        return reply

    with pytest.raises((ScrapflyError, requests.RequestException, httpx.TransportError)):
        run(kind, server, scenario, monkeypatch)

    assert len(seen) == 1


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('config, content_type, parts', [
    pytest.param(
        CrawlerConfig(url='https://web-scraping.dev/', page_limit=5),
        'application/json',
        [b'"url": "https://web-scraping.dev/"', b'"page_limit": 5'],
        id='seed url',
    ),
    pytest.param(
        CrawlerConfig(url_list=['https://web-scraping.dev/product/1', 'https://web-scraping.dev/product/2'], page_limit=5),
        'multipart/form-data; boundary=',
        [
            b'name="config"; filename="config.json"', b'"page_limit": 5',
            b'name="urls"; filename="urls.txt"', b'https://web-scraping.dev/product/1\nhttps://web-scraping.dev/product/2',
        ],
        id='url list',
    ),
])
def test_a_crawl_create_sends_its_config_in_the_body_of_its_kind(kind, config, content_type, parts):
    async def scenario(scrapfly):
        return await resolve(scrapfly.start_crawl(config))

    started, seen = run(kind, lambda seen: ANSWERS['/crawl'], scenario)

    assert started.uuid == '0198aaaa'
    assert [(s.method, s.path) for s in seen] == [('POST', '/crawl')]
    assert seen[0].headers['content-type'].startswith(content_type)
    assert all(part in seen[0].body for part in parts), seen[0].body
    assert b'url_list' not in seen[0].body


SSE = (
    b'event: source\ndata: {"rank": 1}\n\n'
    b':keepalive\n\n'
    b'event: token\ndata: "Caf\xc3\xa9 "\n\n'
    b'event: token\ndata: "ouvert"\n\n'
    b'event: done\ndata: {"sources_used": [1]}\n\n'
)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('size', [len(SSE), 7, 1])
def test_prompt_events_arrive_whole_across_chunks(kind, size):
    """Chunks cut lines, frames and the UTF-8 of a token anywhere."""
    def server(seen: Seen):
        assert json.loads(seen.body)['generation'] == {'stream': True}

        return 200, {'content-type': 'text/event-stream'}, [SSE[at:at + size] for at in range(0, len(SSE), size)]

    async def scenario(scrapfly):
        return await collect(await resolve(scrapfly.crawl_prompt(['7c7a7c3e'], 'Is the café open?')))

    events, _ = run(kind, server, scenario)

    assert [event.event for event in events] == ['source', 'token', 'token', 'done']
    assert ''.join(event.data for event in events if event.is_token) == 'Café ouvert'


@pytest.mark.parametrize('kind', CLIENTS)
def test_prompt_error_frame_raises_after_the_events_before_it(kind):
    body = b'event: token\ndata: "half"\n\nevent: error\ndata: {"code": "ERR::CRAWLER::PROMPT_GENERATION_FAILED", "message": "quota"}\n\n'
    delivered = []

    async def scenario(scrapfly):
        stream = await resolve(scrapfly.crawl_prompt(['7c7a7c3e'], 'q'))

        if hasattr(stream, '__aiter__'):
            async for event in stream:
                delivered.append(event)
        else:
            for event in stream:
                delivered.append(event)

    with pytest.raises(CrawlerPromptError, match='quota'):
        run(kind, lambda seen: (200, {'content-type': 'text/event-stream'}, [body]), scenario)

    assert [event.data for event in delivered] == ['half']


def multipart(parts: List[Tuple[str, dict]], boundary: str = 'b0und') -> bytes:
    out = b''

    for correlation_id, payload in parts:
        body = json.dumps(payload).encode()
        out += (
            f'--{boundary}\r\ncontent-type: application/json\r\nx-scrapfly-correlation-id: {correlation_id}\r\n'
            f'content-length: {len(body)}\r\n\r\n'
        ).encode() + body + b'\r\n'

    return out + f'--{boundary}--\r\n'.encode()


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('size', [4096, 13, 1])
def test_batch_parts_are_decoded_as_they_arrive(kind, size):
    wire = multipart([('two', envelope('second')), ('one', envelope('first'))])

    def server(seen: Seen):
        assert [config['correlation_id'] for config in json.loads(seen.body)['configs']] == ['one', 'two']

        return 200, {'content-type': 'multipart/mixed; boundary=b0und'}, [wire[at:at + size] for at in range(0, len(wire), size)]

    async def scenario(scrapfly):
        configs = [ScrapeConfig(url='https://web-scraping.dev/1', correlation_id='one'), ScrapeConfig(url='https://web-scraping.dev/2', correlation_id='two')]

        return await collect(scrapfly.scrape_batch(configs))

    results, seen = run(kind, server, scenario)

    assert [(correlation_id, result.content) for correlation_id, result in results] == [('two', 'second'), ('one', 'first')]
    assert seen[0].path == '/scrape/batch'


@pytest.mark.parametrize('kind', CLIENTS)
def test_batch_reads_the_enqueue_ack_of_a_webhook(kind):
    scrape = envelope('')
    scrape['result'].update({'status': 'QUEUED', 'success': None, 'status_code': None})
    wire = multipart([('hook', {'correlation_id': 'hook', 'webhook_name': 'my-webhook', 'job_uuid': '01', 'enqueued': True, 'result': scrape})])

    def server(seen: Seen):
        return 200, {'content-type': 'multipart/mixed; boundary=b0und'}, [wire]

    async def scenario(scrapfly):
        return await collect(scrapfly.scrape_batch([ScrapeConfig(url='https://web-scraping.dev/1', correlation_id='hook', webhook='my-webhook')]))

    results, _ = run(kind, server, scenario)

    assert results[0][0] == 'hook'
    assert results[0][1].scrape_result['status'] == 'QUEUED'


@pytest.mark.parametrize('kind', CLIENTS)
def test_batch_sends_each_configs_method_and_body(kind):
    wire = multipart([('post', envelope('posted')), ('get', envelope('got'))])

    async def scenario(scrapfly):
        configs = [
            ScrapeConfig(url='https://web-scraping.dev/api', method='POST', body='{"q": 1}', headers={'content-type': 'application/json'}, correlation_id='post'),
            ScrapeConfig(url='https://web-scraping.dev/page', correlation_id='get'),
        ]

        return await collect(scrapfly.scrape_batch(configs))

    _, seen = run(kind, lambda seen: (200, {'content-type': 'multipart/mixed; boundary=b0und'}, [wire]), scenario)

    post, get = json.loads(seen[0].body)['configs']
    assert (post['method'], post['body']) == ('POST', '{"q": 1}')
    assert get['method'] == 'GET'
    assert 'body' not in get


def packed(reply: Reply, seen: Seen, always: bool) -> Reply:
    """The JSON reply in msgpack, for a request that accepts it or `always`."""
    status, headers, chunks = reply

    if not always and 'application/msgpack' not in seen.headers.get('accept', ''):
        return reply

    msgpack = pytest.importorskip('msgpack')

    return status, {'content-type': 'application/msgpack; charset=utf-8'}, [msgpack.packb(json.loads(b''.join(chunks)))]


BATCH_REFUSAL = json_reply({'code': 'ERR::SCRAPE::BATCH_CONFIG', 'message': 'configs[1] has no url', 'retryable': True}, status=422)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('server, code, message, retryable', [
    pytest.param(lambda seen: BATCH_REFUSAL, 'ERR::SCRAPE::BATCH_CONFIG', 'configs[1] has no url', True, id='json'),
    pytest.param(lambda seen: packed(BATCH_REFUSAL, seen, always=True), 'ERR::SCRAPE::BATCH_CONFIG', 'configs[1] has no url', True, id='msgpack'),
    pytest.param(lambda seen: (502, {'content-type': 'text/html'}, [b'bad gateway']), 'ERR::API::INTERNAL_ERROR', 'bad gateway', False, id='text'),
])
def test_batch_error_format(kind, server, code, message, retryable):
    """The refusal of a whole batch keeps its code and message in each format, and its text in any other."""
    async def scenario(scrapfly):
        return await collect(scrapfly.scrape_batch([ScrapeConfig(url='https://web-scraping.dev/', correlation_id='one')]))

    with pytest.raises(HttpError) as raised:
        run(kind, server, scenario)

    assert (raised.value.code, raised.value.message, raised.value.is_retryable) == (code, message, retryable)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('answer', ['negotiated', 'negotiated without msgpack', 'json', 'msgpack'])
@pytest.mark.parametrize('call, read, value', [
    pytest.param(lambda scrapfly: scrapfly.start_crawl(CrawlerConfig(url='https://web-scraping.dev/')), lambda started: started.uuid, '0198aaaa', id='start'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_status('0198aaaa'), lambda status: status.status, 'DONE', id='status'),
    pytest.param(
        lambda scrapfly: scrapfly.get_crawl_contents('0198aaaa'), lambda contents: contents['contents'],
        {'https://web-scraping.dev/product/1': '<h1>Product</h1>'}, id='contents',
    ),
    pytest.param(lambda scrapfly: scrapfly.crawl_search(crawl_ids=['0198aaaa'], query='product'), lambda found: found.mode, 'hybrid', id='search'),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_now('0198aaaa'), lambda refresh: refresh.last_run_at, '2026-12-24 10:00:00', id='refresh now'),
    pytest.param(
        lambda scrapfly: scrapfly.crawl_refresh_settings('0198aaaa', enabled=True), lambda refresh: refresh.last_run_at, '2026-12-24 10:00:00',
        id='refresh settings',
    ),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_history('0198aaaa'), lambda history: history, [], id='refresh history'),
])
def test_crawl_answer_format(kind, answer, call, read, value, monkeypatch):
    """An opened client reads a crawl's answer in the format it comes in."""
    if answer == 'negotiated without msgpack':
        monkeypatch.setitem(sys.modules, 'msgpack', None)

    def server(seen: Seen):
        reply = ANSWERS[seen.path]

        return reply if answer == 'json' else packed(reply, seen, always=answer == 'msgpack')

    async def scenario(scrapfly):
        await resolve(scrapfly.open())

        return read(await resolve(call(scrapfly)))

    result, _ = run(kind, server, scenario)

    assert result == value


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call, error, code, message', [
    pytest.param(
        lambda scrapfly: scrapfly.cancel_crawl('0198aaaa'), HttpError, 'ERR::CRAWLER::NOT_FOUND', 'Crawler API error (404): not found', id='cancel',
    ),
    pytest.param(
        lambda scrapfly: scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS), ScrapflyCrawlerError, 'BATCH_REQUEST_FAILED',
        'Batch content request failed: 404: not found (ERR::CRAWLER::NOT_FOUND)', id='contents batch',
    ),
])
def test_crawl_error_format(kind, call, error, code, message):
    """An error in msgpack keeps the API's message and code."""
    refusal = json_reply({'message': 'not found', 'code': 'ERR::CRAWLER::NOT_FOUND'}, status=404)

    async def scenario(scrapfly):
        await resolve(scrapfly.open())

        return await resolve(call(scrapfly))

    with pytest.raises(error, match=re.escape(message)) as raised:
        run(kind, lambda seen: packed(refusal, seen, always=True), scenario)

    assert raised.value.code == code


@pytest.mark.parametrize('kind', CLIENTS)
def test_batch_validation_sends_nothing(kind):
    async def scenario(scrapfly):
        return await collect(scrapfly.scrape_batch([ScrapeConfig(url='https://web-scraping.dev/')]))

    with pytest.raises(ScrapflyError, match='correlation_id'):
        run(kind, lambda seen: pytest.fail('nothing must be sent'), scenario)


@pytest.mark.parametrize('kind', CLIENTS)
def test_playback_is_polled_until_ready(kind):
    replies = iter([{'status': 'uploading', 'retry_after_ms': 1}, {'status': 'uploading', 'retry_after_ms': 1}, {'status': 'ready', 'video_url': 'v'}])

    async def scenario(scrapfly):
        return await resolve(scrapfly.cloud_browser_wait_for_playback('run-1', timeout=10))

    playback, seen = run(kind, lambda seen: json_reply(next(replies)), scenario)

    assert playback['status'] == 'ready'
    assert [s.path for s in seen] == ['/run/run-1/playback'] * 3


CLOUD_BROWSER_CALLS = [
    pytest.param(
        'cloud_browser_run_info', 'run-1', 'GET', '/run/run-1/info',
        {'run_id': 'run-1', 'state': 'finished', 'runtime_ms': 31000, 'api_credits': 12},
        id='run info',
    ),
    pytest.param(
        'cloud_browser_session', 'checkout-flow', 'GET', '/session/checkout-flow',
        {'session_id': 'checkout-flow', 'run_id': 'run-1', 'stop_url': '/run/run-1/stop'},
        id='session',
    ),
    pytest.param(
        'cloud_browser_run_stop', 'run-1', 'POST', '/run/run-1/stop',
        {'success': True, 'run_id': 'run-1', 'session_id': 'checkout-flow', 'message': 'Session terminated successfully'},
        id='run stop',
    ),
]


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('msgpack', [False, True], ids=['json', 'msgpack'])
@pytest.mark.parametrize('call, ident, method, path, answer', CLOUD_BROWSER_CALLS)
def test_a_cloud_browser_call_sends_its_method_to_the_path_of_its_id(kind, call, ident, method, path, answer, msgpack):
    async def scenario(scrapfly):
        return await resolve(getattr(scrapfly, call)(ident))

    got, seen = run(kind, lambda seen: packed(json_reply(answer), seen, always=True) if msgpack else json_reply(answer), scenario)

    assert got == answer
    assert [(s.method, s.path, s.query, s.headers['authorization']) for s in seen] == [(method, path, {}, f'Bearer {KEY}')]


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call, ident', [pytest.param(*row.values[:2], id=row.id) for row in CLOUD_BROWSER_CALLS])
def test_a_cloud_browser_call_of_an_unknown_id_raises_its_404(kind, call, ident):
    async def scenario(scrapfly):
        return await resolve(getattr(scrapfly, call)(ident))

    with pytest.raises(requests.HTTPError) as raised:
        run(kind, lambda seen: json_reply({'error': 'Session not found or already stopped'}, status=404), scenario)

    assert raised.value.response.status_code == 404


# An id holding '/', '?' and a space, and the one path segment each id must become.
ODD_ID = 'a/b?c d'
ODD_ID_ESCAPED = 'a%2Fb%3Fc%20d'

# Every Cloud Browser call that puts an id into its path, each id the odd one.
CLOUD_BROWSER_ID_PATHS = [
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_session_stop(ODD_ID), 'POST', '/session/' + ODD_ID_ESCAPED + '/stop', id='session stop'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_session(ODD_ID), 'GET', '/session/' + ODD_ID_ESCAPED, id='session'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_playback(ODD_ID), 'GET', '/run/' + ODD_ID_ESCAPED + '/playback', id='run playback'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_run_info(ODD_ID), 'GET', '/run/' + ODD_ID_ESCAPED + '/info', id='run info'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_run_stop(ODD_ID), 'POST', '/run/' + ODD_ID_ESCAPED + '/stop', id='run stop'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_video(ODD_ID), 'GET', '/run/' + ODD_ID_ESCAPED + '/video', id='run video'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_extension_get(ODD_ID), 'GET', '/extension/' + ODD_ID_ESCAPED, id='extension get'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_extension_delete(ODD_ID), 'DELETE', '/extension/' + ODD_ID_ESCAPED, id='extension delete'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_get(ODD_ID), 'GET', '/vault/' + ODD_ID_ESCAPED, id='vault get'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_update(ODD_ID, name='vault'), 'PATCH', '/vault/' + ODD_ID_ESCAPED, id='vault update'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_delete(ODD_ID), 'DELETE', '/vault/' + ODD_ID_ESCAPED, id='vault delete'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_rotate(ODD_ID, 'vault-key'), 'POST', '/vault/' + ODD_ID_ESCAPED + '/rotate', id='vault rotate'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_item_list(ODD_ID), 'GET', '/vault/' + ODD_ID_ESCAPED + '/item', id='vault item list'),
    pytest.param(
        lambda scrapfly: scrapfly.cloud_browser_vault_item_create(ODD_ID, 'vault-key', 'password', 'login', 'https://web-scraping.dev', {'password': 'secret'}),
        'POST', '/vault/' + ODD_ID_ESCAPED + '/item', id='vault item create',
    ),
    pytest.param(
        lambda scrapfly: scrapfly.cloud_browser_vault_item_update(ODD_ID, ODD_ID, label='login'),
        'PATCH', '/vault/' + ODD_ID_ESCAPED + '/item/' + ODD_ID_ESCAPED, id='vault item update',
    ),
    pytest.param(
        lambda scrapfly: scrapfly.cloud_browser_vault_item_delete(ODD_ID, ODD_ID),
        'DELETE', '/vault/' + ODD_ID_ESCAPED + '/item/' + ODD_ID_ESCAPED, id='vault item delete',
    ),
    pytest.param(
        lambda scrapfly: scrapfly.cloud_browser_vault_service_link(ODD_ID, 'vault-key', 'token', {'vault_name': 'vault'}),
        'POST', '/vault/' + ODD_ID_ESCAPED + '/service', id='vault service link',
    ),
    pytest.param(
        lambda scrapfly: scrapfly.cloud_browser_vault_service_update(ODD_ID, linked_service_data={'vault_name': 'vault'}),
        'PATCH', '/vault/' + ODD_ID_ESCAPED + '/service', id='vault service update',
    ),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_service_unlink(ODD_ID), 'DELETE', '/vault/' + ODD_ID_ESCAPED + '/service', id='vault service unlink'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_service_sync(ODD_ID, 'vault-key'), 'POST', '/vault/' + ODD_ID_ESCAPED + '/service/sync', id='vault service sync'),
    pytest.param(lambda scrapfly: scrapfly.cloud_browser_vault_service_test(ODD_ID, 'vault-key'), 'POST', '/vault/' + ODD_ID_ESCAPED + '/service/test', id='vault service test'),
]


# Every Crawler API call that puts a crawl's uuid into its path, the uuid the odd id.
CRAWL_UUID_PATHS = [
    pytest.param(lambda scrapfly: scrapfly.get_crawl_status(ODD_ID), 'GET', '/crawl/' + ODD_ID_ESCAPED + '/status', id='crawl status'),
    pytest.param(lambda scrapfly: scrapfly.cancel_crawl(ODD_ID), 'POST', '/crawl/' + ODD_ID_ESCAPED + '/cancel', id='crawl cancel'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_artifact(ODD_ID), 'GET', '/crawl/' + ODD_ID_ESCAPED + '/artifact', id='crawl artifact'),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_contents(ODD_ID), 'GET', '/crawl/' + ODD_ID_ESCAPED + '/contents', id='crawl contents'),
    pytest.param(
        lambda scrapfly: scrapfly.get_crawl_contents_batch(ODD_ID, ['https://web-scraping.dev/']),
        'POST', '/crawl/' + ODD_ID_ESCAPED + '/contents/batch', id='crawl contents batch',
    ),
    pytest.param(lambda scrapfly: scrapfly.get_crawl_urls(ODD_ID), 'GET', '/crawl/' + ODD_ID_ESCAPED + '/urls', id='crawl urls'),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_now(ODD_ID), 'POST', '/crawl/' + ODD_ID_ESCAPED + '/refresh', id='crawl refresh now'),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_settings(ODD_ID, enabled=True), 'PATCH', '/crawl/' + ODD_ID_ESCAPED + '/refresh', id='crawl refresh settings'),
    pytest.param(lambda scrapfly: scrapfly.crawl_refresh_history(ODD_ID), 'GET', '/crawl/' + ODD_ID_ESCAPED + '/refresh/history', id='crawl refresh history'),
]


# Every schedule call that puts a schedule's id into its path, the id the odd one.
SCHEDULE_ID_PATHS = [
    pytest.param(lambda scrapfly: scrapfly.get_schedule(ODD_ID), 'GET', '/schedules/' + ODD_ID_ESCAPED, id='schedule get'),
    pytest.param(lambda scrapfly: scrapfly.update_schedule(ODD_ID, UpdateScheduleRequest(notes='nightly')), 'PATCH', '/schedules/' + ODD_ID_ESCAPED, id='schedule update'),
    pytest.param(lambda scrapfly: scrapfly.cancel_schedule(ODD_ID), 'DELETE', '/schedules/' + ODD_ID_ESCAPED, id='schedule cancel'),
    pytest.param(lambda scrapfly: scrapfly.pause_schedule(ODD_ID), 'POST', '/schedules/' + ODD_ID_ESCAPED + '/pause', id='schedule pause'),
    pytest.param(lambda scrapfly: scrapfly.resume_schedule(ODD_ID), 'POST', '/schedules/' + ODD_ID_ESCAPED + '/resume', id='schedule resume'),
    pytest.param(lambda scrapfly: scrapfly.execute_schedule(ODD_ID), 'POST', '/schedules/' + ODD_ID_ESCAPED + '/execute', id='schedule execute'),
]


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('call, method, path', CLOUD_BROWSER_ID_PATHS + CRAWL_UUID_PATHS + SCHEDULE_ID_PATHS)
def test_a_call_sends_each_id_as_one_escaped_path_segment(kind, call, method, path, monkeypatch):
    # The fake drops every connection: the test reads the requests, a call sent again included.
    seen = []

    def server(request: Seen):
        seen.append(request)

        return DROP

    async def scenario(scrapfly):
        return await resolve(call(scrapfly))

    with pytest.raises((requests.ConnectionError, httpx.TransportError)):
        run(kind, server, scenario, monkeypatch)

    assert {(s.method, s.path) for s in seen} == {(method, path)}


PRODUCTS = ['https://web-scraping.dev/product/1', 'https://web-scraping.dev/product/2?name=é']


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('formats, query', [
    pytest.param(None, 'html', id='default'),
    pytest.param(['markdown', 'text'], 'markdown,text', id='two formats'),
])
def test_crawl_contents_batch(kind, formats, query):
    async def scenario(scrapfly):
        return await resolve(scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS, formats))

    contents, [seen] = run(kind, lambda seen: ANSWERS[seen.path], scenario)

    assert contents == {'https://web-scraping.dev/product/1': {'html': '<h1>Product</h1>'}}
    assert (seen.method, seen.query, seen.body) == ('POST', {'formats': [query]}, '\n'.join(PRODUCTS).encode())
    assert seen.headers['content-type'] == 'text/plain'
    assert seen.headers['user-agent'].startswith('ScrapflySDK/')
    assert seen.headers['authorization'] == f'Bearer {KEY}'


@pytest.mark.parametrize('size', [
    pytest.param(1, id='every byte apart'),
    pytest.param(7, id='delimiter cut'),
    pytest.param(1000, id='one slice'),
])
def test_crawl_contents_batch_slices(size, monkeypatch):
    """A batch is read the same whatever the slices its parts and their delimiters are cut into."""
    monkeypatch.setattr(api, 'BATCH_SLICE_BYTES', size)
    body = (
        '--b1\r\nContent-Type: text/html\r\nContent-Location: https://web-scraping.dev/product/1\r\n\r\n<h1>Café</h1>\r\n\r\n--b\r\r\n'
        '--b1\r\nContent-Type: text/markdown\r\nContent-Location: https://web-scraping.dev/product/2\r\n\r\n# Thé\n\r\n'
        '--b1--'
    )

    async def scenario(scrapfly):
        return scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS, ['html', 'markdown'])

    contents, _ = run('sync', lambda seen: (200, MULTIPART, [body.encode()]), scenario)

    assert contents == {
        'https://web-scraping.dev/product/1': {'html': '<h1>Café</h1>\r\n\r\n--b\r'},
        'https://web-scraping.dev/product/2': {'markdown': '# Thé\n'},
    }


def test_crawl_contents_batch_memory():
    """Reading a batch takes less than three times the size of its answer."""
    html = '<li>Box of Chocolate Candy</li>' * 32 + '\n'
    body = ''

    for product in range(10):
        body += f'--b1\r\nContent-Type: text/html\r\nContent-Location: https://web-scraping.dev/product/{product}\r\n\r\n{html * 300}\r\n'

    response = requests.Response()
    response.headers.update(MULTIPART)
    response._content = f'{body}--b1--\r\n'.encode()
    tracemalloc.start()

    try:
        contents = ScrapflyApi._batch_contents(response, ['html'])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert contents == {f'https://web-scraping.dev/product/{product}': {'html': html * 300} for product in range(10)}
    assert peak < 3 * len(response.content)


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('reply, code, status, message', [
    pytest.param(
        json_reply({'message': 'not found', 'code': 'ERR::CRAWLER::NOT_FOUND'}, status=404),
        'BATCH_REQUEST_FAILED', 404, 'Batch content request failed: 404: not found (ERR::CRAWLER::NOT_FOUND)', id='status',
    ),
    pytest.param(
        (502, {'content-type': 'text/html'}, [b'bad gateway']),
        'BATCH_REQUEST_FAILED', 502, 'Batch content request failed: 502: bad gateway (ERR::CRAWLER::UNKNOWN)', id='status without JSON',
    ),
    pytest.param(json_reply({}), 'INVALID_RESPONSE', 500, 'Unexpected content type: application/json', id='content type'),
    pytest.param((200, {'content-type': 'multipart/related'}, [BATCH]), 'INVALID_RESPONSE', 500, 'No boundary found in multipart response', id='no boundary'),
])
def test_crawl_contents_batch_errors(kind, reply, code, status, message):
    async def scenario(scrapfly):
        return await resolve(scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS))

    with pytest.raises(ScrapflyCrawlerError, match=re.escape(message)) as raised:
        run(kind, lambda seen: reply, scenario)

    assert (raised.value.code, raised.value.http_status_code) == (code, status)


@pytest.mark.parametrize('kind', CLIENTS)
def test_crawl_contents_batch_limits(kind):
    """No URL and more than 100 URLs send no request."""
    async def scenario(scrapfly):
        with pytest.raises(ValueError, match='Maximum 100 URLs'):
            await resolve(scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS[:1] * 101))

        return await resolve(scrapfly.get_crawl_contents_batch('0198aaaa', []))

    contents, seen = run(kind, lambda seen: ANSWERS[seen.path], scenario)

    assert (contents, seen) == ({}, [])


@pytest.mark.parametrize('kind, in_loop', [('sync', True), ('async', False)])
def test_crawl_contents_batch_thread(kind, in_loop, monkeypatch):
    """The async client reads the answer of a batch in a thread of its own."""
    threads = []
    monkeypatch.setattr(ScrapflyApi, '_batch_contents', staticmethod(lambda response, formats: threads.append(threading.get_ident())))

    async def scenario(scrapfly):
        await resolve(scrapfly.get_crawl_contents_batch('0198aaaa', PRODUCTS))

        return threading.get_ident()

    loop, _ = run(kind, lambda seen: ANSWERS[seen.path], scenario)

    assert [thread == loop for thread in threads] == [in_loop]


def test_read_batch_session(monkeypatch):
    """Crawl.read_batch goes through the client's session, within its timeouts, and its errors print no key."""
    sent = []

    class Session:
        def request(self, method, url, params, timeout, **options):
            sent.append((method, url, params['key'], timeout))

            raise requests.ConnectionError(f'dropped: {url}?key={params["key"]}')

    monkeypatch.setattr(client, 'retry_delay', lambda attempt: 0)
    scrapfly = ScrapflyClient(key=KEY, host=HOST, connect_timeout=7)
    scrapfly.http_session = Session()
    crawl = Crawl(scrapfly, CrawlerConfig(url='https://web-scraping.dev/'))
    crawl._uuid = '0198aaaa'

    with pytest.raises(requests.ConnectionError) as raised:
        crawl.read_batch(PRODUCTS)

    assert sent == [('POST', f'{HOST}/crawl/0198aaaa/contents/batch', KEY, (7, 160))] * 5
    assert KEY not in ''.join(traceback.format_exception(raised.value))


class CrawlServer:
    """The API of a crawl that visited URLS, the ones of WITHOUT_CONTENT kept in no format; ERRORS answers the nth request of a path in its place."""

    def __init__(self, urls: List[str], without_content=(), errors=None, warc: Optional[bytes] = None):
        self.urls = urls
        self.warc = warc
        self.without_content = set(without_content)
        self.errors = errors or {}
        self.batches: List[List[str]] = []
        self.paths: List[str] = []

    def __call__(self, seen: Seen):
        name = seen.path.removeprefix('/crawl/0198aaaa/')
        self.paths.append(name)
        error = self.errors.get((name, self.paths.count(name)))

        if error is not None:
            return error

        if name == 'urls':
            assert seen.query['status'] == ['visited']
            size = int(seen.query['per_page'][0])
            start = (int(seen.query['page'][0]) - 1) * size

            return 200, {'content-type': 'text/plain; charset=utf-8'}, ['\n'.join(self.urls[start:start + size]).encode()]

        if name == 'contents/batch':
            assert seen.query['formats'] == ['markdown']
            asked = seen.body.decode().split('\n')
            self.batches.append(asked)
            body = ''

            # The answer keeps the order of the crawl, whatever the order asked
            for url in dict.fromkeys(self.urls):
                if url in asked and url not in self.without_content:
                    body += f'--b1\r\nContent-Type: text/markdown\r\nContent-Location: {url}\r\nX-Scrapfly-Content-Format: markdown\r\n\r\n# {url}\r\n'

            return 200, MULTIPART, [f'{body}--b1--\r\n'.encode()]

        assert name == 'artifact'

        if self.warc is not None:
            return 200, {'content-type': 'application/gzip'}, [self.warc]

        return json_reply({'message': 'No artifacts found'}, status=404)


def product_urls(count: int) -> List[str]:
    return [f'https://web-scraping.dev/product/{number}' for number in range(1, count + 1)]


def read_crawl(server, read, monkeypatch):
    """What READ gives of a started crawl whose API is SERVER."""
    async def scenario(scrapfly):
        crawl = Crawl(scrapfly, CrawlerConfig(url='https://web-scraping.dev/'))
        crawl._uuid = '0198aaaa'

        return read(crawl)

    return run('sync', server, scenario, monkeypatch)[0]


def read_iter_urls(crawl) -> List[str]:
    """The URLs that read_iter gives for the products, each with its own content."""
    urls = []

    for page in crawl.read_iter('*/product/*', format='markdown'):
        assert page.content == f'# {page.url}'
        urls.append(page.url)

    return urls


# A URL with a part that a mail header would decode.
ENCODED_WORD = 'https://web-scraping.dev/product/3?name=?utf-8?q?x?='

UNAUTHORIZED = json_reply({'code': 'ERR::API::UNAUTHORIZED', 'message': 'Invalid API key'}, status=401)


@pytest.mark.parametrize('url, content', [
    pytest.param(product_urls(25)[10], '# https://web-scraping.dev/product/11', id='eleventh page'),
    pytest.param('https://web-scraping.dev/product/2?name=é', '# https://web-scraping.dev/product/2?name=é', id='not ascii'),
    pytest.param(ENCODED_WORD, f'# {ENCODED_WORD}', id='encoded word'),
    pytest.param('https://web-scraping.dev/missing', None, id='not in the crawl'),
    pytest.param(product_urls(25)[2], None, id='format not kept'),
])
def test_crawl_read(url, content, monkeypatch):
    """Crawl.read asks for its one URL, wherever it is in the crawl."""
    server = CrawlServer([*product_urls(25), PRODUCTS[1], ENCODED_WORD], without_content=[product_urls(25)[2]])

    page = read_crawl(server, lambda crawl: crawl.read(url, format='markdown'), monkeypatch)

    assert server.batches == [[url]]
    assert (page and page.content) == content


@pytest.mark.parametrize('urls, without_content, batches, lists', [
    pytest.param([], [], [], 1, id='empty crawl'),
    pytest.param(['https://web-scraping.dev/', 'https://web-scraping.dev/products'], [], [], 1, id='no match'),
    pytest.param(['https://web-scraping.dev/', *product_urls(25)], [], [25], 1, id='one batch'),
    pytest.param(product_urls(100), [], [50, 50], 1, id='full batches'),
    pytest.param([*product_urls(3), PRODUCTS[1], ENCODED_WORD], [], [5], 1, id='not ascii, encoded word'),
    pytest.param([*product_urls(3), 'https://web-scraping.dev/product/4?name=' + 'chocolate-' * 300], [], [4], 1, id='long URL'),
    pytest.param([*product_urls(3), *product_urls(3)], [], [3], 1, id='listed twice'),
    pytest.param([*product_urls(1000), *product_urls(3)], [], [50] * 20, 2, id='listed twice, two lists'),
    pytest.param(product_urls(100), product_urls(3), [50, 50], 1, id='short batch'),
    pytest.param(product_urls(120), product_urls(100)[50:], [50, 50, 20], 1, id='empty batch'),
    pytest.param(product_urls(3), product_urls(3), [3], 1, id='no content'),
    pytest.param(product_urls(1000), [], [50] * 20, 2, id='full list'),
    pytest.param(product_urls(1010), [], [50] * 20 + [10], 2, id='two lists'),
    pytest.param([f'https://web-scraping.dev/page/{number}' for number in range(1000)] + product_urls(2), [], [2], 2, id='first list without a match'),
])
def test_crawl_read_iter(urls, without_content, batches, lists, monkeypatch):
    """Crawl.read_iter gives every matching page that has content, once, in the order of the crawl."""
    server = CrawlServer(urls, without_content)

    read = read_crawl(server, read_iter_urls, monkeypatch)

    assert read == [url for url in dict.fromkeys(urls) if '/product/' in url and url not in without_content]
    assert [len(batch) for batch in server.batches] == batches
    assert server.paths.count('urls') == lists
    assert server.paths.count('artifact') == (1 if read else 0)


def warc_record(url: str, status: str = '200 OK', content: str = '<h1>Product</h1>', requested_url: Optional[str] = None, kind: str = 'response', duration: str = '1.5') -> str:
    """A record of a crawl's WARC, for a request of REQUESTED_URL that URL answered."""
    answer = f'HTTP/1.1 {status}\r\nX-Page: {url}\r\n\r\n{content}'
    requested = f'WARC-Refers-To-Target-URI: {requested_url}\r\n' if requested_url else ''

    return (
        f'WARC/1.0\r\nWARC-Type: {kind}\r\nWARC-Target-URI: {url}\r\n{requested}WARC-Scrape-Duration: {duration}\r\nWARC-Scrape-Log-Id: 01\r\n'
        f'WARC-Scrape-Country: us\r\nContent-Type: application/http; msgtype=response\r\nContent-Length: {len(answer)}\r\n\r\n{answer}\r\n\r\n'
    )


def warc(records: List[str]) -> bytes:
    return gzip.compress(''.join(records).encode())


@pytest.mark.parametrize('read', [
    pytest.param(lambda crawl: [crawl.read(product_urls(2)[1], format='markdown')], id='read'),
    pytest.param(lambda crawl: list(crawl.read_iter('*/product/2', format='markdown')), id='read-iter'),
])
def test_crawl_read_metadata(read, monkeypatch):
    """A page keeps the status, the headers and the scrape of its record in the WARC artifact, a later record unreadable or not."""
    first, second, third = product_urls(3)
    records = [warc_record(first, duration='0.5'), warc_record(second, '404 Not Found'), warc_record(third, duration='unknown')]
    server = CrawlServer(product_urls(2), warc=warc(records))

    [page] = read_crawl(server, read, monkeypatch)

    assert (page.status_code, page.duration, page.log_id, page.country) == (404, 1.5, '01', 'us')
    assert page.headers['X-Page'] == second


SITE = 'https://web-scraping.dev'

# The records of a refreshed crawl with redirects, in the order a crawl writes them: the last hop first, then the page.
REDIRECTS = warc([
    warc_record(f'{SITE}/robots.txt', '200 OK', 'User-agent: *', f'{SITE}/robots.txt'),
    warc_record(f'{SITE}/', '200 OK', 'home', f'{SITE}/'),
    warc_record(f'{SITE}/choices', '200 OK', 'old choices', f'{SITE}/choices'),
    warc_record(f'{SITE}/empty', '200 OK', 'not empty yet', f'{SITE}/empty'),
    warc_record(f'{SITE}/credentials', '307 Temporary Redirect', '', f'{SITE}/credentials'),
    warc_record(f'{SITE}/blocked', '200 OK', 'blocked', f'{SITE}/credentials'),
    warc_record(f'{SITE}/blocked', '200 OK', 'blocked itself', f'{SITE}/blocked'),
    warc_record(f'{SITE}/credentials?persist', '307 Temporary Redirect', '', f'{SITE}/credentials?persist'),
    warc_record(f'{SITE}/blocked', '200 OK', 'blocked again', f'{SITE}/credentials?persist'),
    warc_record(f'{SITE}/credentials', '307 Temporary Redirect', '', f'{SITE}/credentials'),
    warc_record(f'{SITE}/', '200 OK', 'new home', f'{SITE}/'),
    warc_record(f'{SITE}/hop', '302 Found', '', f'{SITE}/chain'),
    warc_record(f'{SITE}/chain', '301 Moved Permanently', '', f'{SITE}/chain'),
    warc_record(f'{SITE}/end', '200 OK', 'end of the chain', f'{SITE}/chain'),
    warc_record(f'{SITE}/end', '200 OK', 'same end', f'{SITE}/again'),
    warc_record(f'{SITE}/hop', '302 Found', '', f'{SITE}/file'),
    warc_record(f'{SITE}/file', '301 Moved Permanently', '', f'{SITE}/file'),
    warc_record(f'{SITE}/hop', '301 Moved Permanently', '', f'{SITE}/other'),
    warc_record(f'{SITE}/login', '200 OK', 'login', f'{SITE}/account'),
    warc_record(f'{SITE}/login', '302 Found', '', f'{SITE}/admin'),
    warc_record(f'{SITE}/dashboard', '200 OK', 'dashboard', f'{SITE}/admin'),
    warc_record(f'{SITE}/choices', '300 Multiple Choices', 'choices', f'{SITE}/choices'),
    warc_record(f'{SITE}/empty', '404 Not Found', '', f'{SITE}/empty'),
    warc_record(f'{SITE}/product/1', '200 OK', 'no requested URL'),
])

REDIRECTED_PAGES = [
    ('/credentials', 200, 'blocked'),
    ('/blocked', 200, 'blocked itself'),
    ('/credentials?persist', 200, 'blocked again'),
    ('/', 200, 'new home'),
    ('/chain', 200, 'end of the chain'),
    ('/again', 200, 'same end'),
    ('/file', 301, ''),
    ('/other', 301, ''),
    ('/account', 200, 'login'),
    ('/admin', 200, 'dashboard'),
    ('/choices', 300, 'choices'),
    ('/empty', 404, ''),
    ('/product/1', 200, 'no requested URL'),
]


def test_crawl_read_iter_html(monkeypatch):
    """Each page of the crawl comes once, under the URL asked for, and one whose end has no record as its redirect."""
    pages = read_crawl(CrawlServer([], warc=REDIRECTS), lambda crawl: list(crawl.read_iter('*')), monkeypatch)

    assert [(page.url.removeprefix(SITE), page.status_code, page.content) for page in pages] == REDIRECTED_PAGES


def test_crawl_read_iter_html_pattern(monkeypatch):
    """The pattern is matched on the URL asked for."""
    pages = read_crawl(CrawlServer([], warc=REDIRECTS), lambda crawl: list(crawl.read_iter('*/credentials*')), monkeypatch)

    assert [page.content for page in pages] == ['blocked', 'blocked again']


@pytest.mark.parametrize('path, status, content', [
    *REDIRECTED_PAGES,
    pytest.param('/end', 200, 'same end', id='end of two redirects'),
    pytest.param('/login', 200, 'login', id='page, then hop'),
    pytest.param('/hop', 301, '', id='hop'),
    pytest.param('/robots.txt', 200, 'User-agent: *', id='robots.txt'),
])
def test_crawl_read_html(path, status, content, monkeypatch):
    """A URL is read as the one asked for, else as the one that answered."""
    page = read_crawl(CrawlServer([], warc=REDIRECTS), lambda crawl: crawl.read(SITE + path), monkeypatch)

    assert (page.url, page.status_code, page.content) == (SITE + path, status, content)


def test_crawl_read_html_missing(monkeypatch):
    """A URL the crawl neither asked for nor ended on is None."""
    assert read_crawl(CrawlServer([], warc=REDIRECTS), lambda crawl: crawl.read(f'{SITE}/missing'), monkeypatch) is None


@pytest.mark.parametrize('read', [
    pytest.param(lambda crawl: [crawl.read(product_urls(1)[0], format='markdown')], id='read'),
    pytest.param(lambda crawl: list(crawl.read_iter('*', format='markdown')), id='read-iter'),
])
def test_crawl_read_metadata_unreadable(read, monkeypatch):
    """A WARC with a record that cannot be parsed leaves the content without its metadata."""
    [url] = product_urls(1)
    broken = warc_record(url, '404 Not Found').replace('Content-Length: ', 'Content-Length: x')
    server = CrawlServer([url], warc=warc([warc_record(url, '404 Not Found'), broken]))

    [page] = read_crawl(server, read, monkeypatch)

    assert (page.content, page.status_code, page.headers, page.duration) == (f'# {url}', 200, {}, None)


@pytest.mark.parametrize('read', [
    pytest.param(lambda crawl: [crawl.read(f'{SITE}/credentials', format='markdown')], id='read'),
    pytest.param(lambda crawl: list(crawl.read_iter('*/credentials', format='markdown')), id='read-iter'),
])
def test_crawl_read_metadata_redirect(read, monkeypatch):
    """A page behind a redirect has the status and the headers of the page, in the other formats too."""
    [page] = read_crawl(CrawlServer([f'{SITE}/credentials'], warc=REDIRECTS), read, monkeypatch)

    assert (page.status_code, page.headers['X-Page']) == (200, f'{SITE}/blocked')


@pytest.mark.parametrize('format, inner_format', [
    pytest.param('html', 'html', id='html'),
    pytest.param('html', 'markdown', id='markdown in html'),
    pytest.param('markdown', 'markdown', id='markdown'),
])
@pytest.mark.parametrize('url', [
    pytest.param(product_urls(5)[0], id='first page'),
    pytest.param(product_urls(5)[4], id='last page'),
    pytest.param('https://web-scraping.dev/missing', id='not in the crawl'),
])
def test_crawl_read_in_iteration(url, format, inner_format, monkeypatch):
    """A page read in a loop over the pages leaves the loop as it is."""
    server = CrawlServer(product_urls(5), warc=warc([warc_record(url) for url in product_urls(5)]))

    def iterate(crawl):
        urls = []

        for page in islice(crawl.read_iter('*', format=format), 20):
            crawl.read(url, format=inner_format)
            urls.append(page.url)

        return urls

    assert read_crawl(server, iterate, monkeypatch) == product_urls(5)


@pytest.mark.parametrize('source', [
    pytest.param(lambda data: data, id='bytes'),
    pytest.param(lambda data: gzip.GzipFile(fileobj=BytesIO(data)), id='gzip file'),
])
def test_warc_iterations(source):
    """Iterations of one WARC side by side, and one after another left halfway, each give every record."""
    first, second, third = product_urls(3)
    parser = parse_warc(source(warc([
        warc_record(first), warc_record(first, kind='revisit'), warc_record(second, kind='request'), warc_record(second), warc_record(third),
    ])))

    pairs = []
    for left, right in zip(islice(parser.iter_responses(), 20), islice(parser.iter_responses(), 20)):
        pairs.append((left.url, right.url))

    half = islice(parser.iter_records(), 20)
    next(half)
    next(half)
    whole = [(record.record_type, record.url) for record in islice(parser.iter_records(), 20)]

    assert pairs == [(first, first), (second, second), (third, third)]
    assert whole == [('response', first), ('request', second), ('response', second), ('response', third)]
    assert [record.url for record in half] == [second, third]


def test_crawl_read_iter_lazy(monkeypatch):
    """No page is asked for before the caller reaches it."""
    server = CrawlServer(product_urls(1010))

    def read(crawl):
        pages = crawl.read_iter('*/product/*', format='markdown')
        assert server.paths == []

        for _ in range(50):
            next(pages)

        assert server.paths == ['urls', 'contents/batch', 'artifact']
        next(pages)

    read_crawl(server, read, monkeypatch)

    assert server.paths == ['urls', 'contents/batch', 'artifact', 'contents/batch']


@pytest.mark.parametrize('read, failed', [
    pytest.param(lambda crawl: crawl.read(product_urls(1)[0]), 'artifact', id='read html'),
    pytest.param(lambda crawl: crawl.read(product_urls(1)[0], format='markdown'), 'contents/batch', id='read'),
    pytest.param(lambda crawl: list(crawl.read_iter('*')), 'artifact', id='read-iter html'),
    pytest.param(read_iter_urls, 'urls', id='read-iter list'),
    pytest.param(read_iter_urls, 'contents/batch', id='read-iter contents'),
])
@pytest.mark.parametrize('error, status, message', [
    pytest.param(UNAUTHORIZED, 401, 'Invalid API key', id='unauthorized'),
    pytest.param(json_reply({'error': 'Crawl not found'}, status=404), 404, 'Crawl not found', id='unknown crawl'),
    pytest.param(json_reply({'message': 'Too many requests'}, status=429), 429, 'Too many requests', id='rate limit'),
    pytest.param(json_reply({'message': 'Unavailable'}, status=503), 503, 'Unavailable', id='unavailable'),
])
def test_crawl_read_refused(read, failed, error, status, message, monkeypatch):
    """A refused read raises the API's error, never an empty result."""
    server = CrawlServer(product_urls(1), errors={(failed, attempt): error for attempt in range(1, 6)})

    with pytest.raises(ScrapflyError) as raised:
        read_crawl(server, read, monkeypatch)

    assert raised.value.http_status_code == status
    assert message in raised.value.message


@pytest.mark.parametrize('read', [
    pytest.param(lambda crawl: crawl.read(product_urls(1)[0], format='markdown'), id='read'),
    pytest.param(read_iter_urls, id='read-iter'),
])
def test_crawl_read_dropped(read, monkeypatch):
    """A read whose connection drops raises its error."""
    with pytest.raises(requests.ConnectionError):
        read_crawl(lambda seen: DROP, read, monkeypatch)


@pytest.mark.parametrize('urls, failed, given', [
    pytest.param(product_urls(60), ('contents/batch', 2), 50, id='second batch'),
    pytest.param(product_urls(1010), ('urls', 2), 1000, id='second list'),
])
def test_crawl_read_iter_later_error(urls, failed, given, monkeypatch):
    """An error after the first page of the crawl is raised."""
    read = []

    def iterate(crawl):
        for page in crawl.read_iter('*/product/*', format='markdown'):
            read.append(page.url)

    with pytest.raises(ScrapflyError) as raised:
        read_crawl(CrawlServer(urls, errors={failed: UNAUTHORIZED}), iterate, monkeypatch)

    assert raised.value.http_status_code == 401
    assert len(read) == given


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('page, query', [
    pytest.param({}, {'formats': ['html']}, id='default'),
    pytest.param({'format': 'markdown'}, {'formats': ['markdown']}, id='markdown'),
    pytest.param({'limit': 50, 'offset': 0}, {'formats': ['html'], 'limit': ['50'], 'offset': ['0']}, id='first page'),
    pytest.param({'limit': 50, 'offset': 100}, {'formats': ['html'], 'limit': ['50'], 'offset': ['100']}, id='third page'),
])
def test_crawl_contents_page(kind, page, query):
    async def scenario(scrapfly):
        return await resolve(scrapfly.get_crawl_contents('0198aaaa', **page))

    _, [seen] = run(kind, lambda seen: ANSWERS[seen.path], scenario)

    assert seen.query == query


# One call of each kind of id that goes into a path, and every schedule call, the id given.
ID_CALLS = [
    pytest.param(lambda scrapfly, ident: scrapfly.cloud_browser_session_stop(ident), id='session'),
    pytest.param(lambda scrapfly, ident: scrapfly.cloud_browser_run_stop(ident), id='run'),
    pytest.param(lambda scrapfly, ident: scrapfly.cloud_browser_extension_delete(ident), id='extension'),
    pytest.param(lambda scrapfly, ident: scrapfly.cloud_browser_vault_delete(ident), id='vault'),
    pytest.param(lambda scrapfly, ident: scrapfly.cloud_browser_vault_item_delete('vault-1', ident), id='vault item'),
    pytest.param(lambda scrapfly, ident: scrapfly.cancel_crawl(ident), id='crawl'),
    pytest.param(lambda scrapfly, ident: scrapfly.get_schedule(ident), id='schedule get'),
    pytest.param(lambda scrapfly, ident: scrapfly.update_schedule(ident, UpdateScheduleRequest(notes='nightly')), id='schedule update'),
    pytest.param(lambda scrapfly, ident: scrapfly.cancel_schedule(ident), id='schedule cancel'),
    pytest.param(lambda scrapfly, ident: scrapfly.pause_schedule(ident), id='schedule pause'),
    pytest.param(lambda scrapfly, ident: scrapfly.resume_schedule(ident), id='schedule resume'),
    pytest.param(lambda scrapfly, ident: scrapfly.execute_schedule(ident), id='schedule execute'),
]


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('ident', [pytest.param('', id='empty'), pytest.param('.', id='dot'), pytest.param('..', id='dot dot')])
@pytest.mark.parametrize('call', ID_CALLS)
def test_a_call_refuses_an_id_that_is_no_path_segment(kind, call, ident):
    async def scenario(scrapfly):
        return await resolve(call(scrapfly, ident))

    with pytest.raises(ValueError):
        run(kind, lambda seen: pytest.fail('nothing must be sent'), scenario)


@pytest.mark.parametrize('kind', CLIENTS)
def test_extension_upload_is_sent_as_multipart(kind, tmp_path):
    extension = tmp_path / 'ext.zip'
    extension.write_bytes(b'PK\x03\x04zip')

    async def scenario(scrapfly):
        return await resolve(scrapfly.cloud_browser_extension_upload(str(extension)))

    result, seen = run(kind, lambda seen: json_reply({'extension': {'id': 'e1'}}), scenario)

    assert result == {'extension': {'id': 'e1'}}
    assert seen[0].headers['content-type'].startswith('multipart/form-data; boundary=')
    assert b'filename="ext.zip"' in seen[0].body and b'PK\x03\x04zip' in seen[0].body


def test_async_operations_are_coroutines_with_the_sync_docstring():
    scrapfly = AsyncScrapflyClient(key=KEY)

    assert inspect.iscoroutinefunction(scrapfly.scrape)
    assert inspect.isasyncgenfunction(scrapfly.scrape_batch)
    assert scrapfly.scrape.__doc__ == ScrapflyClient(key=KEY).scrape.__doc__
    assert not inspect.iscoroutinefunction(ScrapflyClient(key=KEY).scrape)


def test_async_concurrent_scrape_yields_results_and_errors(monkeypatch):
    def server(seen: Seen):
        return REFUSED if seen.query['url'] == ['https://web-scraping.dev/down'] else json_reply(envelope(seen.query['url'][0]))

    async def scenario(scrapfly):
        configs = [ScrapeConfig(url=f'https://web-scraping.dev/{path}') for path in ('a', 'down', 'b')]

        return [result async for result in scrapfly.concurrent_scrape(configs, concurrency=2)]

    results, _ = run('async', server, scenario, monkeypatch)

    assert sorted(result.content for result in results if isinstance(result, ScrapeApiResponse)) == ['https://web-scraping.dev/a', 'https://web-scraping.dev/b']
    assert [type(result) for result in results if not isinstance(result, ScrapeApiResponse)] == [httpx.ConnectError]


def test_async_client_opened_once_reuses_one_connection_pool():
    opened = []

    class Client(AsyncScrapflyClient):
        def _new_http(self):
            opened.append(1)

            return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=envelope('ok'))))

    async def main():
        async with Client(key=KEY, host=HOST) as scrapfly:
            for _ in range(3):
                await scrapfly.scrape(ScrapeConfig(url='https://web-scraping.dev/'))

        await Client(key=KEY, host=HOST).scrape(ScrapeConfig(url='https://web-scraping.dev/'))

    asyncio.run(main())

    assert len(opened) == 2


EXTRACT = {
    'prompt': 'Every plan with its monthly price',
    'data': {'plans': [{'name': 'Pro', 'monthly_price_usd': 30}]},
    'sources': [{'id': 1, 'crawler_uuid': '7c7a7c3e', 'url': 'https://web-scraping.dev/pricing', 'title': 'Pricing', 'score': 0.8}],
    'sources_used': [],
    'sources_dropped': 0,
    'truncated': False,
    'search': {'completeness': 'exact', 'crawls_requested': 2, 'crawls_searched': 1, 'crawls_pruned_exact': 0,
               'skipped': [{'crawler_uuid': '9f1b', 'reason': 'search_not_enabled'}]},
}

SCHEMA = {'type': 'object', 'properties': {'plans': {'type': 'array'}}, 'required': ['plans']}


@pytest.mark.parametrize('kind', CLIENTS)
def test_extract_sends_the_schema_and_reads_the_data(kind):
    async def scenario(scrapfly):
        return await resolve(scrapfly.crawl_extract(['7c7a7c3e', '9f1b'], 'Every plan with its monthly price', SCHEMA, search={'limit': 20}))

    result, seen = run(kind, lambda seen: json_reply(EXTRACT), scenario)

    assert (seen[0].method, seen[0].path) == ('POST', '/crawl/extract')
    assert json.loads(seen[0].body) == {'prompt': 'Every plan with its monthly price', 'crawl_ids': ['7c7a7c3e', '9f1b'], 'schema': SCHEMA, 'search': {'limit': 20}}
    assert result.data == {'plans': [{'name': 'Pro', 'monthly_price_usd': 30}]}
    assert [source.url for source in result.sources] == ['https://web-scraping.dev/pricing']
    assert result.is_exact
    assert (result.crawls_requested, result.crawls_searched, result.crawls_pruned_exact) == (2, 1, 0)
    assert [(skip.crawler_uuid, skip.reason) for skip in result.skipped] == [('9f1b', 'search_not_enabled')]


@pytest.mark.parametrize('kind', CLIENTS)
def test_extract_error_is_typed(kind):
    from scrapfly import CrawlerExtractError

    async def scenario(scrapfly):
        return await resolve(scrapfly.crawl_extract(['7c7a7c3e'], 'plans', SCHEMA))

    error = {'code': 'ERR::CRAWLER::CONFIG_ERROR', 'message': 'A non-empty schema must be given'}

    with pytest.raises(CrawlerExtractError, match='schema') as raised:
        run(kind, lambda seen: json_reply(error, status=400), scenario)

    assert raised.value.code == 'ERR::CRAWLER::CONFIG_ERROR'


@pytest.mark.parametrize('kind', CLIENTS)
def test_extract_engine_failure_keeps_its_message(kind):
    from scrapfly import CrawlerExtractError

    async def scenario(scrapfly):
        return await resolve(scrapfly.crawl_extract(['7c7a7c3e'], 'plans', SCHEMA))

    # The engine relays its own failures with the message under `error`.
    error = {'error': 'the model returned no text', 'code': 'ERR::CRAWLER::PROMPT_GENERATION_FAILED'}

    with pytest.raises(CrawlerExtractError, match='the model returned no text') as raised:
        run(kind, lambda seen: json_reply(error, status=500), scenario)

    assert raised.value.code == 'ERR::CRAWLER::PROMPT_GENERATION_FAILED'


@pytest.mark.parametrize('kind', CLIENTS)
@pytest.mark.parametrize('crawl_ids, prompt, schema', [
    ([], 'plans', SCHEMA), (['7c7a7c3e'], '', SCHEMA), (['7c7a7c3e'], 'plans', {}), (['7c7a7c3e'], 'plans', ['type']),
])
def test_extract_validation_sends_nothing(kind, crawl_ids, prompt, schema):
    async def scenario(scrapfly):
        return await resolve(scrapfly.crawl_extract(crawl_ids, prompt, schema))

    with pytest.raises(ValueError):
        run(kind, lambda seen: pytest.fail('nothing must be sent'), scenario)


@pytest.mark.parametrize('kind', CLIENTS)
def test_prompt_without_stream_returns_one_object(kind):
    answer = {'prompt': 'q', 'answer': 'It sells chocolate.', 'sources': [], 'sources_used': [], 'sources_dropped': 0,
              'truncated': False, 'search': {'completeness': 'exact', 'skipped': []}, 'api_credit': 5}

    async def scenario(scrapfly):
        return await resolve(scrapfly.crawl_prompt(['7c7a7c3e'], 'q', stream=False))

    result, seen = run(kind, lambda seen: json_reply(answer), scenario)

    assert json.loads(seen[0].body)['generation'] == {'stream': False}
    assert seen[0].headers['accept'] == 'application/json'
    assert result == answer


@pytest.mark.parametrize('kind', CLIENTS)
def test_a_connection_error_does_not_print_the_key(kind):
    import traceback

    key = 'scp-live-0123456789abcdef'

    async def main():
        if kind == 'sync':
            return ScrapflyClient(key=key, host='http://user:secret@127.0.0.1:1').account()

        async with AsyncScrapflyClient(key=key, host='http://user:secret@127.0.0.1:1') as scrapfly:
            return await scrapfly.account()

    with pytest.raises((requests.ConnectionError, httpx.ConnectError)) as raised:
        asyncio.run(main())

    assert '0123456789abcdef' not in ''.join(traceback.format_exception(raised.value))
    if kind == 'sync':
        assert 'key=REDACTED' in str(raised.value)


@pytest.mark.parametrize('kind', CLIENTS)
def test_an_http_error_does_not_print_the_key(kind):
    import traceback

    async def scenario(scrapfly):
        scrapfly.host = 'https://user:secret@api.scrapfly.test'

        return await resolve(scrapfly.account())

    with pytest.raises(requests.HTTPError) as raised:
        run(kind, lambda seen: json_reply({'message': 'throttled'}, status=429), scenario)

    assert KEY not in ''.join(traceback.format_exception(raised.value))
    assert 'key=REDACTED' in str(raised.value)
