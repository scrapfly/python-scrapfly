"""The ephemeral extraction template a config sends on each request."""
import base64
import json

import pytest

from scrapfly import ExtractionConfig, ScrapeConfig

URL = 'https://web-scraping.dev/products'
TEMPLATE = {'selectors': [{'name': 'title', 'type': 'css', 'query': 'h3::text'}]}


def _sent_template(config):
    prefix, _, encoded = config.to_api_params(key='__API_KEY__')['extraction_template'].partition(':')
    assert prefix == 'ephemeral'
    return json.loads(base64.urlsafe_b64decode(encoded))


@pytest.mark.parametrize('config', [
    ScrapeConfig(url=URL, extraction_ephemeral_template=TEMPLATE),
    ExtractionConfig(body='<h3>a</h3>', content_type='text/html', extraction_ephemeral_template=TEMPLATE),
], ids=['scrape', 'extraction'])
def test_a_reused_config_sends_the_same_template(config):
    assert _sent_template(config) == TEMPLATE
    assert _sent_template(config) == TEMPLATE
    assert config.to_dict()['extraction_ephemeral_template'] == TEMPLATE
