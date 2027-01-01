import gzip
import json
import time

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


@pytest.mark.parametrize('separator', ['', '\n', ' \r\n\t'])
def test_streamed_entries_with_whitespace_between_them(separator):
    log = json.dumps({'log': {**LOG, 'entries': []}})
    entries = [{**ENTRY, 'time': number} for number in range(3)]

    har = HarArchive(separator.join(['', log, *map(json.dumps, entries), '']).encode())

    assert [entry.time for entry in har.iter_entries()] == [0, 1, 2]


def test_streamed_entries_end_at_the_first_one_cut_short():
    har = HarArchive(STREAMED_HAR + json.dumps(ENTRY).encode()[:-10])

    assert len(har) == 1


def test_a_large_streamed_har_is_read_in_linear_time():
    entry = json.dumps({**ENTRY, 'comment': 'x' * 1000}).encode()
    har_data = STREAMED_HAR + entry * 8000

    start = time.monotonic()
    har = HarArchive(har_data)

    # Well under a second, and more than ten when each entry copies the rest of the archive.
    assert time.monotonic() - start < 5
    assert len(har) == 8001
