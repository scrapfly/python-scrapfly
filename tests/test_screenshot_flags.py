from scrapfly import ScrapeConfig
from scrapfly.scrape_config import ScreenshotFlag


def test_screenshot_flags_are_sent_with_screenshots():
    params = ScrapeConfig(
        url='https://httpbin.dev/html',
        render_js=True,
        screenshots={'main': 'fullpage'},
        screenshot_flags=[ScreenshotFlag.LOAD_IMAGES, ScreenshotFlag.DARK_MODE],
    ).to_api_params(key='__API_KEY__')

    assert params['screenshots[main]'] == 'fullpage'
    assert params['screenshot_flags'] == 'load_images,dark_mode'


def test_screenshot_flags_are_dropped_without_screenshots(caplog):
    params = ScrapeConfig(
        url='https://httpbin.dev/html',
        render_js=True,
        screenshot_flags=[ScreenshotFlag.LOAD_IMAGES],
    ).to_api_params(key='__API_KEY__')

    assert 'screenshot_flags' not in params


def test_screenshot_flags_are_dropped_without_render_js():
    params = ScrapeConfig(
        url='https://httpbin.dev/html',
        screenshots={'main': 'fullpage'},
        screenshot_flags=[ScreenshotFlag.LOAD_IMAGES],
    ).to_api_params(key='__API_KEY__')

    assert 'screenshot_flags' not in params
    assert 'screenshots[main]' not in params
