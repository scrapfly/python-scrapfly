import gzip
import json

import pytest

from scrapfly.crawler.har_utils import HarArchive

pytestmark = pytest.mark.unit

ENTRY = {
    'startedDateTime': '2026-01-01T00:00:00.000Z',
    'time': 12.5,
    'request': {'method': 'GET', 'url': 'https://web-scraping.dev/', 'headers': []},
    'response': {
        'status': 200,
        'statusText': 'OK',
        'headers': [{'name': 'Content-Type', 'value': 'text/html'}],
        'content': {'size': 9, 'mimeType': 'text/html', 'text': '<p>hi</p>'},
    },
    'timings': {'wait': 10, 'receive': 2.5},
}
LOG = {'version': '1.2', 'creator': {'name': 'test', 'version': '1'}}

STANDARD_HAR = json.dumps({'log': {**LOG, 'entries': [ENTRY]}}).encode()
# Scrapfly streams the log with no entries, then one object per entry.
STREAMED_HAR = json.dumps({'log': {**LOG, 'entries': []}}).encode() + json.dumps(ENTRY).encode()


@pytest.mark.parametrize(
    'har_data',
    [STANDARD_HAR, gzip.compress(STANDARD_HAR), STREAMED_HAR],
    ids=['standard', 'standard-gzip', 'streamed'],
)
def test_entries_from_standard_and_streamed_har(har_data):
    har = HarArchive(har_data)
    assert len(har) == 1
    assert har.get_urls() == ['https://web-scraping.dev/']
    [entry] = har.get_entries()
    assert (entry.status_code, entry.content) == (200, b'<p>hi</p>')
    assert har.find_by_url('https://web-scraping.dev/').url == 'https://web-scraping.dev/'
