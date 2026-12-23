"""A config restored with `from_dict(config.to_dict())` sends the same request."""
import json

import pytest

from scrapfly import ExtractionConfig, ScrapeConfig, ScreenshotConfig
from scrapfly.screenshot_config import VisionDeficiency
from tests import configs_2_2_1

KEY = '__API_KEY__'
URL = 'https://web-scraping.dev/products'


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
