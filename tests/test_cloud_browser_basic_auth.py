"""BrowserConfig(basic_auth=True) moves the API key from the WebSocket URL to an Authorization: Basic header."""
import base64
from urllib.parse import parse_qs, urlsplit

import pytest

from scrapfly import BrowserConfig, ScrapflyClient


def test_basic_auth_header():
    """With basic_auth, the key goes in an Authorization: Basic header and the URL carries none."""
    client = ScrapflyClient(key="scp-test-key")
    config = BrowserConfig(proxy_pool="datacenter", basic_auth=True)

    url = client.cloud_browser(config)
    headers = client.cloud_browser_headers(config)

    query = parse_qs(urlsplit(url).query)
    assert "api_key" not in query
    assert "key" not in query
    assert "basic_auth" not in query
    assert query["proxy_pool"] == ["datacenter"]
    assert headers == {"Authorization": "Basic " + base64.b64encode(b"scp-test-key:").decode("ascii")}


@pytest.mark.parametrize(
    "config",
    [None, BrowserConfig(), BrowserConfig(basic_auth=False)],
    ids=["none", "unset", "false"],
)
def test_basic_auth_off(config):
    """Without basic_auth, the key stays in the URL and no header is sent."""
    client = ScrapflyClient(key="scp-test-key")

    url = client.cloud_browser(config)
    headers = client.cloud_browser_headers(config)

    assert url == "wss://browser.scrapfly.io?api_key=scp-test-key"
    assert headers == {}


def test_basic_auth_round_trip():
    """basic_auth survives to_dict and from_dict."""
    config = BrowserConfig.from_dict(BrowserConfig(basic_auth=True).to_dict())

    assert config.websocket_headers("scp-test-key") == {"Authorization": "Basic c2NwLXRlc3Qta2V5Og=="}
    assert "api_key" not in parse_qs(urlsplit(config.websocket_url("scp-test-key")).query)
