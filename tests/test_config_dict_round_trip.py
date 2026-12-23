"""A config restored with `from_dict(config.to_dict())` sends the same request."""
import pytest

from scrapfly import ExtractionConfig, ScrapeConfig, ScreenshotConfig
from scrapfly.screenshot_config import VisionDeficiency

KEY = '__API_KEY__'
URL = 'https://web-scraping.dev/products'


@pytest.mark.parametrize('options', [
    {'geolocation': '48.856614,2.3522219'},
    {'proxified_response': True},
    {'render_js': True, 'rendering_stage': 'domcontentloaded'},
])
def test_scrape_config(options):
    config = ScrapeConfig(url=URL, **options)

    assert ScrapeConfig.from_dict(config.to_dict()).to_api_params(KEY) == config.to_api_params(KEY)


def test_screenshot_config_vision_deficiency():
    config = ScreenshotConfig(url=URL, vision_deficiency=VisionDeficiency.DEUTERANOPIA)

    assert ScreenshotConfig.from_dict(config.to_dict()).to_api_params(KEY) == config.to_api_params(KEY)


def test_extraction_config_timeout():
    config = ExtractionConfig(body='<h3>a</h3>', content_type='text/html', extraction_prompt='title', timeout=60000)

    assert ExtractionConfig.from_dict(config.to_dict()).to_api_params(KEY) == config.to_api_params(KEY)
