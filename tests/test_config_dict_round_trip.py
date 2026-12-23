"""A config restored with `from_dict(config.to_dict())` sends the same request."""
import pytest

from scrapfly import ExtractionConfig, ScrapeConfig, ScreenshotConfig
from scrapfly.screenshot_config import VisionDeficiency

KEY = '__API_KEY__'
URL = 'https://web-scraping.dev/products'


@pytest.mark.parametrize('config', [
    pytest.param(ScrapeConfig(url=URL, geolocation='48.856614,2.3522219'), id='geolocation'),
    pytest.param(ScrapeConfig(url=URL, proxified_response=True), id='proxified_response'),
    pytest.param(ScrapeConfig(url=URL, render_js=True, rendering_stage='domcontentloaded'), id='rendering_stage'),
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
