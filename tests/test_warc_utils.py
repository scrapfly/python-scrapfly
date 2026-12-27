import gzip
from io import BytesIO

import pytest

from scrapfly import WarcParser

pytestmark = pytest.mark.unit


def _response_record(url: bytes, http_response: bytes) -> bytes:
    return (
        b'WARC/1.1\r\n'
        b'WARC-Type: response\r\n'
        b'WARC-Target-URI: ' + url + b'\r\n'
        b'Content-Type: application/http; msgtype=response\r\n'
        b'Content-Length: ' + str(len(http_response)).encode() + b'\r\n'
        b'\r\n' + http_response + b'\r\n\r\n'
    )


RECORDS = [
    _response_record(
        b'https://web-scraping.dev/',
        b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n<p>one</p>',
    ),
    _response_record(
        b'https://web-scraping.dev/missing',
        b'HTTP/2 404\r\ncontent-type: text/html\r\n\r\n<p>two</p>',
    ),
]
WARC = b''.join(RECORDS)
# .warc.gz files usually compress each record as its own gzip member.
WARC_GZ = b''.join(gzip.compress(record) for record in RECORDS)


@pytest.mark.parametrize(
    'warc_data',
    [WARC, WARC_GZ, BytesIO(WARC), BytesIO(WARC_GZ)],
    ids=['bytes', 'gzip-bytes', 'file', 'gzip-file'],
)
def test_get_pages_from_bytes_and_file_objects(warc_data):
    pages = WarcParser(warc_data).get_pages()
    assert [(page['url'], page['status_code'], page['content']) for page in pages] == [
        ('https://web-scraping.dev/', 200, b'<p>one</p>'),
        ('https://web-scraping.dev/missing', 404, b'<p>two</p>'),
    ]
