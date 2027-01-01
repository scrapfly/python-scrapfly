import io
import tempfile

import pytest
from requests import Request, Response

from scrapfly import ScrapeApiResponse, ScrapeConfig, ScrapflyClient

pytestmark = pytest.mark.unit

TEXT = '<p>10 €</p>\n'


def scraped(url='https://web-scraping.dev/products', content=TEXT, content_type='text/html; charset=utf-8'):
    api_answer = Response()
    api_answer.status_code = 200

    return ScrapeApiResponse(Request('GET', 'https://api.scrapfly.io/scrape'), api_answer, ScrapeConfig(url), {
        'config': {'url': url, 'method': 'GET', 'body': None, 'headers': {}},
        'context': {},
        'result': {
            'status': 'DONE', 'success': True, 'status_code': 200, 'reason': 'OK', 'url': url,
            'format': 'text' if isinstance(content, str) else 'binary', 'content': content,
            'request_headers': {}, 'response_headers': {'content-type': content_type},
        },
    })


def sink_of_the_response(response, **options):
    return response.sink(**options)


def sink_of_the_client(response, **options):
    return ScrapflyClient(key='key').sink(response, **options)


@pytest.fixture(params=[sink_of_the_response, sink_of_the_client])
def sink(request):
    return request.param


def test_a_given_buffer_stays_open(sink):
    buffer = io.BytesIO()

    assert sink(scraped(), file=buffer) is None
    sink(scraped(content='second'), file=buffer)

    assert buffer.getvalue() == (TEXT + 'second').encode()


def test_a_given_text_file_gets_the_text(sink):
    text = io.StringIO()
    sink(scraped(), file=text)
    assert text.getvalue() == TEXT

    with tempfile.TemporaryFile('w+', encoding='iso8859-15', newline='') as file:
        sink(scraped(), file=file)
        file.seek(0)
        assert file.read() == TEXT


def test_a_given_file_is_written_when_sink_returns(sink, tmp_path):
    with open(tmp_path / 'page.html', 'wb') as file:
        sink(scraped(), file=file)

        assert (tmp_path / 'page.html').read_bytes() == TEXT.encode()
        assert not file.closed


@pytest.mark.parametrize('content', [b'\x89PNG', io.BytesIO(b'\x89PNG')], ids=['bytes', 'buffer'])
def test_binary_content(sink, content, tmp_path):
    buffer = io.BytesIO()
    sink(scraped(content=content), file=buffer)
    assert buffer.getvalue() == b'\x89PNG'

    path = sink(scraped(content=content, content_type='image/png'), path=str(tmp_path))
    assert path.endswith('/products.png')
    assert (tmp_path / 'products.png').read_bytes() == b'\x89PNG'


@pytest.mark.parametrize('url, name', [
    ('https://web-scraping.dev', 'web-scraping.dev.html'),
    ('https://web-scraping.dev/', 'web-scraping.dev.html'),
    ('https://web-scraping.dev/docs/', 'web-scraping.dev-docs.html'),
    ('https://web-scraping.dev/docs/intro', 'intro.html'),
    ('https://web-scraping.dev/docs/intro.html', 'intro.html'),
])
def test_the_file_is_named_after_the_url(sink, url, name, tmp_path, monkeypatch):
    path = sink(scraped(url), path=str(tmp_path))
    assert path == str(tmp_path) + '/' + name
    assert (tmp_path / name).read_bytes() == TEXT.encode()

    (tmp_path / name).unlink()
    monkeypatch.chdir(tmp_path)
    assert sink(scraped(url)) == name
    assert (tmp_path / name).read_bytes() == TEXT.encode()


def test_a_given_name_and_content(sink, tmp_path):
    assert sink(scraped(), path=str(tmp_path), name='page', content='other') == str(tmp_path) + '/page.html'
    assert (tmp_path / 'page.html').read_bytes() == b'other'

    sink(scraped(), path=str(tmp_path), name='shot.jpg', content=b'\xff\xd8')
    assert (tmp_path / 'shot.jpg').read_bytes() == b'\xff\xd8'
