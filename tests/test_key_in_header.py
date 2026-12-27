"""The API key travels in `Authorization: Bearer`, and in the query only when that header is taken or cannot carry it."""
import asyncio
import json
import threading
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from scrapfly import AsyncScrapflyClient, ScrapeConfig, ScrapflyClient

from tests.test_clients import envelope

pytestmark = pytest.mark.unit

KEY = 'scp-test-key'
# base64 of user:secret and of :secret
USER, NO_USER = 'Basic dXNlcjpzZWNyZXQ=', 'Basic OnNlY3JldA=='
GATEWAY = 'Bearer gateway-token'


class Api(BaseHTTPRequestHandler):
    """Records the key and the Authorization of each request; /account redirects to `server.moved` when it is set."""

    def do_GET(self):
        split = urlsplit(self.path)
        self.server.seen.append((split.path, parse_qs(split.query), self.headers.get_all('Authorization')))
        moved = self.server.moved if split.path == '/account' else None
        self.send_response(302 if moved else 200)

        if moved:
            self.send_header('Location', moved)

        self.send_header('Content-Type', 'application/json')
        body = json.dumps(envelope('text') if split.path == '/scrape' else {}).encode()
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def api():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Api)
    server.seen, server.moved = [], None
    threading.Thread(target=server.serve_forever, daemon=True).start()

    yield server

    server.shutdown()
    server.server_close()


def account(kind: str, key: str, host: str):
    """account() of a client that opens a connection per call, of an open one, or of the async one."""
    if kind == 'async':
        return asyncio.run(AsyncScrapflyClient(key=key, host=host).account())

    client = ScrapflyClient(key=key, host=host)

    if kind == 'open':
        client.open()

    try:
        return client.account()
    finally:
        client.close()


@pytest.mark.parametrize('kind', ['sync', 'open', 'async'])
@pytest.mark.parametrize('user, key, query, authorization', [
    pytest.param('', KEY, {}, [f'Bearer {KEY}'], id='header'),
    pytest.param('user:secret@', KEY, {'key': [KEY]}, [USER], id='host user'),
    pytest.param(':secret@', KEY, {'key': [KEY]}, [NO_USER], id='host password'),
    pytest.param('', KEY + '\n', {'key': [KEY + '\n']}, None, id='line feed'),
    pytest.param('', 'clé', {'key': ['clé']}, None, id='not ascii'),
    pytest.param('', None, {}, None, id='no key'),
    pytest.param('', KEY + ' ', {}, [f'Bearer {KEY}'], id='trailing space'),
    pytest.param('', ' ', {'key': [' ']}, None, id='blank'),
    pytest.param('', KEY.encode(), {'key': [KEY]}, None, id='bytes'),
])
def test_key(api, kind, user, key, query, authorization):
    account(kind, key, f'http://{user}127.0.0.1:{api.server_port}')

    assert api.seen == [('/account', query, authorization)]


@pytest.mark.parametrize('kind, query, authorization', [
    ('sync', {'key': [KEY]}, [USER]),
    ('open', {'key': [KEY]}, [USER]),
    ('async', {}, [f'Bearer {KEY}']),
])
def test_netrc_user(api, kind, query, authorization, tmp_path):
    """requests signs in the user of netrc; httpx does not read it."""
    (tmp_path / 'netrc').write_text('machine 127.0.0.1 login user password secret\n')

    account(kind, KEY, f'http://127.0.0.1:{api.server_port}')

    assert api.seen == [('/account', query, authorization)]


@pytest.mark.parametrize('kind', ['sync', 'open'])
@pytest.mark.parametrize('host, authorization', [
    pytest.param('127.0.0.1', [f'Bearer {KEY}'], id='same host'),
    pytest.param('localhost', None, id='other host'),
])
def test_redirect(api, kind, host, authorization):
    api.moved = f'http://{host}:{api.server_port}/moved'

    account(kind, KEY, f'http://127.0.0.1:{api.server_port}')

    assert api.seen[1:] == [('/moved', {}, authorization)]


class SignIn(requests.adapters.HTTPAdapter):
    """An adapter of the caller's own that signs in to a gateway."""

    def send(self, request, **kwargs):
        request.headers['Authorization'] = GATEWAY

        return super().send(request, **kwargs)


class GatewaySession(requests.Session):
    """A session of the caller's own class that signs in to a gateway."""

    def send(self, request, **kwargs):
        request.headers['Authorization'] = GATEWAY

        return super().send(request, **kwargs)


class Sender:
    """An object that is no session and only has request()."""

    def request(self, **kwargs):
        return requests.request(**kwargs)


def set_auth(client):
    client.http_session.auth = ('user', 'secret')


def set_header(client):
    client.http_session.headers['Authorization'] = GATEWAY


def replace_headers(client):
    client.http_session.headers = {'Authorization': GATEWAY}


def mount_sign_in(client):
    client.http_session.mount('http://', SignIn())


def mount_retries(client):
    client.http_session.mount('http://', requests.adapters.HTTPAdapter(max_retries=3))


def give_gateway_session(client):
    client.http_session = GatewaySession()


def give_session(client):
    client.http_session = requests.Session()


def give_sender(client):
    client.http_session = Sender()


CHANGES = [
    pytest.param(set_auth, [USER], id='auth'),
    pytest.param(set_header, [GATEWAY], id='header'),
    pytest.param(replace_headers, [GATEWAY], id='headers replaced'),
    pytest.param(mount_sign_in, [GATEWAY], id='adapter'),
]
GIVEN = [
    pytest.param(give_gateway_session, [GATEWAY], id='session class'),
    pytest.param(give_session, None, id='session'),
    pytest.param(give_sender, None, id='no session'),
]


@pytest.mark.parametrize('change, authorization', CHANGES)
def test_session_changed(api, change, authorization):
    """A session that signs in by itself keeps its Authorization, after close() too, and the key stays in the query."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')

    with client:
        change(client)
        client.account()
        client.http('GET', client.host + '/account')

    client.account()

    with client:
        client.account()

    assert api.seen == [('/account', {'key': [KEY]}, authorization)] * 4


@pytest.mark.parametrize('give, authorization', GIVEN)
def test_session_given(api, give, authorization):
    """The key stays in the query of a session the caller made."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')
    give(client)

    client.account()

    assert api.seen == [('/account', {'key': [KEY]}, authorization)]


def test_adapter_of_requests(api):
    """An adapter of requests' own class signs in to nothing: the key goes in the header."""
    with ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}') as client:
        mount_retries(client)
        client.account()

    assert api.seen == [('/account', {}, [f'Bearer {KEY}'])]


@pytest.mark.parametrize('user, browser_user, query, authorization', [
    pytest.param('user:secret@', '', {}, [f'Bearer {KEY}'], id='user on host'),
    pytest.param('', 'user:secret@', {'key': [KEY]}, [USER], id='user on browser host'),
])
def test_two_hosts(api, user, browser_user, query, authorization):
    """The host of each request says where its key goes, on an open client too."""
    host = f'127.0.0.1:{api.server_port}'

    with ScrapflyClient(key=KEY, host=f'http://{user}{host}', cloud_browser_host=f'http://{browser_user}{host}') as client:
        client.cloud_browser_sessions()

    assert [seen[1:] for seen in api.seen] == [(query, authorization)]


def test_open_session(api):
    """A request of the caller's own through the open client's session has the key in the query."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')

    with client:
        client.http('GET', client.host + '/account')

    assert api.seen == [('/account', {'key': [KEY]}, None)]


def test_client_reopened(api):
    """The key stays in the header of a client used, closed and opened again."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')

    with client:
        client.account()

    client.account()

    with client:
        client.account()

    assert api.seen == [('/account', {}, [f'Bearer {KEY}'])] * 3


@pytest.mark.parametrize('opened', [False, True], ids=['sync', 'open'])
def test_https_redirect(monkeypatch, opened):
    """The header stays when an http host sends the request to its own https address."""
    seen = []

    def send(adapter, request, **kwargs):
        url = urlsplit(request.url)
        seen.append((url.scheme, request.headers.get('Authorization')))
        response = requests.Response()
        response.request, response.url, response.raw, response._content = request, request.url, BytesIO(), b'{}'
        response.status_code = 308 if url.scheme == 'http' else 200

        if url.scheme == 'http':
            response.headers['Location'] = url._replace(scheme='https').geturl()

        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    client = ScrapflyClient(key=KEY, host='http://api.web-scraping.dev')

    if opened:
        client.open()

    client.account()
    client.close()

    assert seen == [('http', f'Bearer {KEY}'), ('https', f'Bearer {KEY}')]


def test_scrape_authorization(api):
    """The Authorization of the scraped page travels in the query, beside the key's header."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')

    client.scrape(ScrapeConfig(url='https://web-scraping.dev/product/1', headers={'authorization': 'Bearer page-token'}))

    path, query, authorization = api.seen[0]
    assert (path, query['headers[authorization]'], authorization) == ('/scrape', ['Bearer page-token'], [f'Bearer {KEY}'])
    assert 'key' not in query


@pytest.mark.parametrize('opened', [False, True], ids=['sync', 'open'])
def test_config_key(api, opened):
    """The key of a config goes before the client's."""
    client = ScrapflyClient(key=KEY, host=f'http://127.0.0.1:{api.server_port}')
    config = ScrapeConfig(url='https://web-scraping.dev/product/1')
    config.key = 'scp-test-config'

    if opened:
        client.open()

    client.scrape(config)
    client.close()

    assert 'key' not in api.seen[0][1]
    assert api.seen[0][2] == ['Bearer scp-test-config']
