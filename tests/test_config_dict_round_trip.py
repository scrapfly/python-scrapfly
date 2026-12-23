"""A config restored with `from_dict(config.to_dict())` sends the same request."""
import contextlib
import gzip
import json
import random
import zlib

import pytest

from scrapfly import ExtractionConfig, ScrapeConfig, ScrapflyClient, ScreenshotConfig
from scrapfly.extraction_config import CompressionFormat, _zstd
from scrapfly.screenshot_config import VisionDeficiency
from tests import configs_2_2_1

KEY = '__API_KEY__'
URL = 'https://web-scraping.dev/products'
DOCUMENT = '<h3>\u00e9</h3>'
BINARY = b'%PDF-1.7 \xff\xfe\x00'
# 'A' in a raw deflate stream that starts as a zlib header does.
STORED_DEFLATE = b'\x78\x01\x00\xfe\xffA\x03\x00'


def _has_zstd():
    try:
        _zstd()
    except ImportError:
        return False

    return True


def _extraction_config(body, compression_format):
    return ExtractionConfig(body=body, content_type='text/html', extraction_prompt='title', document_compression_format=compression_format)


def _sent_document(config):
    """The document and content-encoding an extraction request sends, the document as its receiver decodes it."""
    request = ScrapflyClient(key=KEY)._extraction_request(config)
    body, encoding = request['data'], request['headers']['content-encoding']

    if encoding == 'gzip':
        body = gzip.decompress(body)
    elif encoding == 'zstd':
        body = _zstd().decompress(body)
    elif encoding == 'deflate':
        with contextlib.suppress(zlib.error):
            return zlib.decompress(body), encoding

        body = zlib.decompress(body, -zlib.MAX_WBITS)

    return body, encoding


@pytest.mark.parametrize('config', [
    pytest.param(ScrapeConfig(url=URL, geolocation='48.856614,2.3522219'), id='geolocation'),
    pytest.param(ScrapeConfig(url=URL, proxified_response=True), id='proxified_response'),
    pytest.param(ScrapeConfig(url=URL, render_js=True, rendering_stage='domcontentloaded'), id='rendering_stage'),
    pytest.param(ScrapeConfig(url=URL, cookies={'a': 'b', 'c': 'd'}), id='cookies'),
    pytest.param(ScrapeConfig(url=URL, headers={'Cookie': 'x=y;z=1'}, cookies={'a': 'b'}), id='cookies_beside_header'),
    pytest.param(ScrapeConfig(url=URL, headers={'Cookie': 'x=y; a=c;'}, cookies={'a': 'b;c'}), id='cookie_same_name'),
    pytest.param(ScrapeConfig(url=URL, headers={'Cookie': 'a=b; x=y'}, cookies={'a': 'b'}), id='cookie_in_header'),
    pytest.param(ScrapeConfig(url=URL, headers={'X-Test': '1'}), id='headers'),
    pytest.param(ScrapeConfig(url=URL, render_js=True, screenshots={'main': 'fullpage'}), id='screenshots'),
    pytest.param(ScreenshotConfig(url=URL, vision_deficiency=VisionDeficiency.DEUTERANOPIA), id='vision_deficiency'),
    pytest.param(
        ExtractionConfig(body='<h3>a</h3>', content_type='text/html', extraction_prompt='title', timeout=60000),
        id='extraction_timeout',
    ),
])
def test_round_trip(config):
    assert type(config).from_dict(config.to_dict()).to_api_params(KEY) == config.to_api_params(KEY)


def test_dict_without_new_options():
    """A dict exported before these options were kept restores the same request."""
    config = ScrapeConfig(url=URL, render_js=True)
    exported = config.to_dict()
    for option in ('rendering_stage', 'geolocation', 'proxified_response'):
        del exported[option]

    assert ScrapeConfig.from_dict(exported).to_api_params(KEY) == config.to_api_params(KEY)


@pytest.mark.parametrize('saved, cookie', [
    pytest.param(configs_2_2_1.COOKIES, 'a=b; c=d', id='cookies'),
    pytest.param(configs_2_2_1.COOKIES_BESIDE_HEADER, 'x=y;a=b', id='cookies_beside_header'),
    pytest.param(configs_2_2_1.COOKIES_RESTORED_TWICE, 'a=b; c=d', id='cookies_restored_twice'),
])
def test_saved_cookies(saved, cookie):
    """A dict saved by 2.2.1 sends each of its cookies once and keeps them on the config."""
    config = ScrapeConfig.from_dict(saved)

    assert config.to_api_params(KEY)['headers[cookie]'] == cookie
    assert config.cookies == saved['cookies']


@pytest.mark.parametrize('cookie, cookies, sent', [
    pytest.param('a=b', {'a': 'b'}, 'a=b', id='pair_in_both'),
    pytest.param('', {'a': 'b'}, 'a=b', id='empty'),
    pytest.param(';a=b', {'a': 'b'}, 'a=b', id='empty_beside_cookies'),
    pytest.param('c=d; a=b', {'a': 'b', 'c': 'd'}, 'a=b; c=d', id='other_order'),
    pytest.param('a=2; a=1', {'a': '1', 'x': 'y'}, 'a=2; a=1;a=1; x=y', id='part_of_the_cookies'),
])
def test_cookie_header(cookie, cookies, sent):
    """A header that ends with all the cookies holds them already, any other gets them."""
    config = ScrapeConfig.from_dict({'url': URL, 'headers': {'Cookie': cookie}, 'cookies': cookies})

    assert config.to_api_params(KEY)['headers[cookie]'] == sent


@pytest.mark.parametrize('config', [
    pytest.param(ScrapeConfig(url=URL, headers={'X-Test': '1'}, cookies={'a': 'b'}), id='scrape'),
    pytest.param(_extraction_config(DOCUMENT, CompressionFormat.DEFLATE), id='extraction'),
])
def test_json(config):
    """An exported dict goes through JSON."""
    exported = config.to_dict()

    assert json.loads(json.dumps(exported)) == exported


@pytest.mark.parametrize('partial, config', [
    pytest.param({'url': URL}, ScrapeConfig(url=URL), id='url'),
    pytest.param({'url': URL, 'retry': True, 'render_js': True}, ScrapeConfig(url=URL, render_js=True), id='render_js'),
    pytest.param(configs_2_2_1.PARTIAL, ScrapeConfig(url=URL, render_js=True, retry=False), id='saved'),
])
def test_partial_dict(partial, config):
    """A dict with few options takes the constructor's default for the others."""
    assert ScrapeConfig.from_dict(partial).to_api_params(KEY) == config.to_api_params(KEY)


def test_screenshots():
    """A dict restores the screenshots it holds, and none without them."""
    config = ScrapeConfig.from_dict({'url': URL, 'render_js': True, 'screenshots': {'main': 'fullpage'}})

    assert config.to_api_params(KEY)['screenshots[main]'] == 'fullpage'
    assert ScrapeConfig.from_dict({'url': URL}).screenshots is None


@pytest.mark.parametrize('body, compression_format, is_text', [
    pytest.param(DOCUMENT, None, True, id='text'),
    pytest.param(BINARY, None, False, id='binary'),
    pytest.param(DOCUMENT, CompressionFormat.GZIP, True, id='text_gzip'),
    pytest.param(DOCUMENT, CompressionFormat.ZSTD, True, id='text_zstd', marks=pytest.mark.skipif(not _has_zstd(), reason='no zstd module')),
    pytest.param(DOCUMENT, CompressionFormat.DEFLATE, True, id='text_deflate'),
    pytest.param(BINARY, CompressionFormat.GZIP, False, id='binary_gzip'),
    pytest.param(BINARY, CompressionFormat.DEFLATE, False, id='binary_deflate'),
    pytest.param(gzip.compress(DOCUMENT.encode()), None, True, id='compressed_gzip'),
    pytest.param(gzip.compress(BINARY), None, False, id='compressed_binary_gzip'),
    pytest.param(zlib.compress(DOCUMENT.encode()), CompressionFormat.DEFLATE, True, id='compressed_zlib'),
    pytest.param(STORED_DEFLATE, CompressionFormat.DEFLATE, True, id='compressed_raw_deflate'),
])
def test_extraction_document(body, compression_format, is_text):
    """An export holds the text of the document and leaves the config as it is, and the restored config sends the same document."""
    config = _extraction_config(body, compression_format)
    state = (config.body, config.is_document_compressed, config.document_compression_format)
    sent, encoding = _sent_document(config)

    exported = config.to_dict()

    assert (config.body, config.is_document_compressed, config.document_compression_format) == state
    assert exported['body'] == (sent.decode() if is_text and encoding else config.body)
    assert exported['is_document_compressed'] is (False if is_text and encoding else config.is_document_compressed)
    assert _sent_document(ExtractionConfig.from_dict(exported)) == (sent, encoding)


def test_saved_deflate():
    """A deflate document saved by 2.2.1 is sent as it was saved."""
    config = ExtractionConfig.from_dict(configs_2_2_1.DEFLATE)

    assert config.body == configs_2_2_1.DEFLATE['body']
    assert _sent_document(config) == (b'<h3>a</h3>', 'deflate')


@pytest.mark.parametrize('body, is_document_compressed', [
    pytest.param(BINARY, False, id='not_deflate'),
    pytest.param(b'\x03', False, id='truncated'),
    pytest.param(b'\x03\x00tail', False, id='longer'),
    pytest.param(b'\x03\x00' + b'\0' * 100_000, False, id='longer_than_a_step'),
    pytest.param(b'\x03\x00', None, id='no_flag'),
])
def test_deflate_document(body, is_document_compressed):
    """A document that is not an exported deflate stream is compressed."""
    options = {'body': body, 'content_type': 'text/html', 'document_compression_format': 'deflate', 'is_document_compressed': is_document_compressed}

    assert _sent_document(ExtractionConfig.from_dict(options)) == (body, 'deflate')


def test_large_deflate():
    """A saved deflate document larger than one step of the check is sent as it was saved."""
    config = _extraction_config(random.Random(1).randbytes(200_000), CompressionFormat.DEFLATE)

    assert ExtractionConfig.from_dict(config.to_dict()).body == config.body
