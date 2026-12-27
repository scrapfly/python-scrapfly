import base64
import hashlib
import hmac
import importlib
import re
import logging
import shutil
import sys
import time
import warnings
import zlib

from base64 import b64decode
from contextlib import suppress
from datetime import datetime
from functools import cached_property, partial

from http.cookiejar import Cookie
from http.cookies import SimpleCookie
from io import BytesIO
from json import JSONDecoder, loads

from requests import Request, Response, HTTPError
from typing import List, Dict, Literal, Optional, Iterable, Iterator, Union, TextIO, Tuple, Callable, Any

import urllib3
from requests.structures import CaseInsensitiveDict

from .cookie_utils import parse_cookie_expires, parse_cookie_max_age
from .scrape_config import ScrapeConfig
from .screenshot_config import ScreenshotConfig
from .extraction_config import ExtractionConfig
from .errors import ErrorFactory, ScreenshotAPIError, ExtractionAPIError, EncoderError, ApiHttpClientError, \
    ApiHttpServerError, UpstreamHttpError, HttpError, \
    ExtraUsageForbidden, WebhookSignatureMissMatch, ContentError, api_error_args
from .frozen_dict import FrozenDict
from .transport import without_key

logger = logging.getLogger(__name__)

_DATE_FORMAT = '%Y-%m-%d %H:%M:%S'


def _date_parser(value):
    if isinstance(value, Dict):
        over = value.items()
    else:
        over = enumerate(value)

    for k, v in over:
        if isinstance(v, str):
            if len(v) <= 26:
                try:
                    value[k] = datetime.strptime(v, _DATE_FORMAT)
                except ValueError:
                    value[k] = v
            else:
                value[k] = v
        elif isinstance(v, (Dict, list)):
            value[k] = _date_parser(v)
        else:
            value[k] = v

    return value


# The signature covers the decompressed bytes, so decompression runs before the
# request is authenticated and needs its own ceiling.
MAX_DECOMPRESSED_SIZE = 256 * 1024 * 1024

# Streaming chunk size, so the ceiling is reached before a bomb fully expands.
_DECOMPRESS_CHUNK = 256 * 1024


class WebhookBodyTooLarge(ValueError):
    """Raised when a body inflates past the allowed size."""


def _bounded(chunks: Iterable[bytes], limit: int) -> bytes:
    out = bytearray()

    for chunk in chunks:
        out += chunk

        if len(out) > limit:
            raise WebhookBodyTooLarge('decompressed body exceeds %d bytes' % limit)

    return bytes(out)


def _zlib_chunks(content: bytes, wbits: int) -> Iterator[bytes]:
    decoder = zlib.decompressobj(wbits)

    # Sliced: unconsumed_tail copies the input left on every call.
    for at in range(0, len(content), _DECOMPRESS_CHUNK):
        if decoder.eof:
            raise ValueError('trailing data after the compressed stream')

        data = content[at:at + _DECOMPRESS_CHUNK]

        while data:
            yield decoder.decompress(data, _DECOMPRESS_CHUNK)
            data = decoder.unconsumed_tail

    yield decoder.flush()

    if not decoder.eof or decoder.unused_data:
        raise ValueError('truncated compressed stream or trailing data after it')


def _brotli_decoder():
    """A brotlicffi or brotli Decompressor, the first that caps its output if any does."""
    decoders = []

    # A brotlipy left behind by an upgrade shadows Google's brotli.
    for name in ('brotlicffi', 'brotli'):
        with suppress(ImportError):
            decoders.append(importlib.import_module(name).Decompressor())

    if not decoders:
        raise ImportError('decoding brotli needs brotli (CPython) or brotlicffi: pip install "scrapfly-sdk[speedups]"')

    return next((decoder for decoder in decoders if hasattr(decoder, 'can_accept_more_data')), decoders[0])


def _brotli_chunks(decoder, content: bytes) -> Iterator[bytes]:
    # Google's brotli holds output past the last input: drained once a call returns nothing.
    for at in range(0, len(content), _DECOMPRESS_CHUNK):
        if decoder.is_finished():
            raise ValueError('trailing data after the brotli stream')

        data = content[at:at + _DECOMPRESS_CHUNK]

        while True:
            out = decoder.process(data, output_buffer_limit=_DECOMPRESS_CHUNK)
            data = b''

            if not out:
                break

            yield out

    # brotlicffi 1.2.0.x keeps trailing bytes without raising.
    if not decoder.is_finished() or not decoder.can_accept_more_data():
        raise ValueError('truncated brotli stream or trailing data after it')


def _zstd_chunks(decoder, content: bytes) -> Iterator[bytes]:
    for at in range(0, len(content), _DECOMPRESS_CHUNK):
        if decoder.eof:
            raise ValueError('trailing data after the zstd frame')

        data = content[at:at + _DECOMPRESS_CHUNK]

        while True:
            yield decoder.decompress(data, max_length=_DECOMPRESS_CHUNK)
            data = b''

            if decoder.eof or decoder.needs_input:
                break

    if not decoder.eof or decoder.unused_data:
        raise ValueError('truncated zstd frame or trailing data after it')


_ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'


def _zstd_module():
    """compression.zstd on Python 3.14, backports.zstd below it, None when neither imports."""
    try:
        if sys.version_info >= (3, 14):
            from compression import zstd
        else:
            from backports import zstd
    except ImportError:
        return None

    return zstd


def _zstandard_frame_size(zstandard, content: bytes) -> int:
    """The size of the zstd frame `content` starts with, read from its frame and block headers."""
    if not content.startswith(_ZSTD_MAGIC):
        raise ValueError('not a zstd frame')

    try:
        parameters = zstandard.get_frame_parameters(content)
        at = zstandard.frame_header_size(content)
    except zstandard.ZstdError as error:
        raise ValueError('truncated zstd frame header') from error

    while True:
        if at + 3 > len(content):
            raise ValueError('truncated zstd frame')

        header = int.from_bytes(content[at:at + 3], 'little')
        last_block = header & 1
        block_type = (header >> 1) & 3
        block_size = header >> 3

        if block_type == 3:
            raise ValueError('reserved zstd block type')

        # An RLE block holds the one byte it repeats.
        if block_type == 1:
            block_size = 1

        at += 3 + block_size

        if at > len(content):
            raise ValueError('truncated zstd frame')

        if last_block:
            break

    if parameters.has_checksum:
        at += 4

    if at > len(content):
        raise ValueError('truncated zstd frame')

    return at


def _zstandard_chunks(content: bytes) -> Iterator[bytes]:
    """The one zstd frame of `content` decoded by zstandard, at most _DECOMPRESS_CHUNK bytes at a time."""
    try:
        import zstandard
    except ImportError:
        raise ImportError('decoding zstd needs Python 3.14, backports.zstd or zstandard: '
                          'pip install "scrapfly-sdk[speedups]"') from None

    if _zstandard_frame_size(zstandard, content) != len(content):
        raise ValueError('trailing data after the zstd frame')

    yield from zstandard.ZstdDecompressor().read_to_iter(content, read_size=_DECOMPRESS_CHUNK, write_size=_DECOMPRESS_CHUNK)


def decompress(content: bytes, content_encoding: Optional[str], limit: int = MAX_DECOMPRESSED_SIZE) -> bytes:
    """
    Reverse the Content-Encoding applied to a webhook body.

    Every branch stops as soon as `limit` is passed.
    """
    encoding = (content_encoding or '').lower()

    if encoding in ('', 'none', 'identity') or not content:
        return content

    # One member, as Scrapfly sends: GzipFile parses member headers in Python, slowly.
    if encoding in ('gzip', 'gz'):
        return _bounded(_zlib_chunks(content, 16 + zlib.MAX_WBITS), limit)

    if encoding == 'deflate':
        return _bounded(_zlib_chunks(content, zlib.MAX_WBITS), limit)

    if encoding in ('brotli', 'br'):
        decoder = _brotli_decoder()

        # brotlipy and brotli < 1.2 cannot cap one call: decode as before, with a warning.
        if not hasattr(decoder, 'can_accept_more_data'):
            warnings.warn('%s cannot cap its output, so a brotli body is not bounded until it is decoded: '
                          'pip uninstall brotlipy, then install brotli>=1.2.0 or brotlicffi>=1.2.0.0'
                          % type(decoder).__module__)
            step = decoder.process if hasattr(decoder, 'process') else decoder.decompress

            return _bounded((step(content[at:at + _DECOMPRESS_CHUNK]) for at in range(0, len(content), _DECOMPRESS_CHUNK)), limit)

        return _bounded(_brotli_chunks(decoder, content), limit)

    if encoding == 'zstd':
        zstd = _zstd_module()

        # zstandard when neither standard module imports: its block headers checked first, then read in capped chunks.
        if zstd is None:
            return _bounded(_zstandard_chunks(content), limit)

        return _bounded(_zstd_chunks(zstd.ZstdDecompressor(), content), limit)

    raise ValueError('unsupported webhook content encoding: %s' % content_encoding)


class ResponseBodyHandler:

    SUPPORTED_COMPRESSION = ['gzip', 'deflate']
    SUPPORTED_CONTENT_TYPES = ['application/msgpack', 'application/json']

    class JSONDateTimeDecoder(JSONDecoder):
        def __init__(self, *args, **kargs):
            JSONDecoder.__init__(self, *args, object_hook=_date_parser, **kargs)

    # brotli under perform at same gzip level and upper level destroy the cpu so
    # the trade off do not worth it for most of usage
    def __init__(self, use_brotli: bool = False, signing_secrets: Optional[Union[str, Tuple[str, ...]]] = None):
        if use_brotli is True and 'br' not in self.SUPPORTED_COMPRESSION:
            try:
                try:
                    import brotlicffi as brotli
                    self.SUPPORTED_COMPRESSION.insert(0, 'br')
                except ImportError:
                    import brotli
                    self.SUPPORTED_COMPRESSION.insert(0, 'br')
            except ImportError:
                pass

        try:
            from urllib3.response import HAS_ZSTD
            if HAS_ZSTD and 'zstd' not in self.SUPPORTED_COMPRESSION:
                self.SUPPORTED_COMPRESSION.append('zstd')
        except ImportError:
            pass

        self.content_encoding: str = ', '.join(self.SUPPORTED_COMPRESSION)
        self._signing_secret: Optional[Tuple[str]] = None

        if signing_secrets is not None:
            # A bare str is iterable: without this it yields one HMAC key per character.
            if isinstance(signing_secrets, (str, bytes)):
                signing_secrets = (signing_secrets,)

            _secrets = set()

            for signing_secret in signing_secrets:
                if not isinstance(signing_secret, str) or not signing_secret:
                    raise ValueError('signing_secrets must be non-empty strings, as shown in the webhook dashboard')

                _secrets.add(signing_secret.encode('utf-8'))

            if not _secrets:
                raise ValueError('signing_secrets was empty; omit it entirely to build a handler that does not verify')

            self._signing_secret = tuple(_secrets)

        try:  # automatically use msgpack if available https://msgpack.org/
            import msgpack
            self.accept = 'application/msgpack;charset=utf-8'
            self.content_type = 'application/msgpack;charset=utf-8'
            self.content_loader = partial(msgpack.loads, object_hook=_date_parser, strict_map_key=False)
        except ImportError:
            self.accept = 'application/json;charset=utf-8'
            self.content_type = 'application/json;charset=utf-8'
            self.content_loader = partial(loads, cls=self.JSONDateTimeDecoder)

    def support(self, headers: Dict) -> bool:
        if 'content-type' not in headers:
            return False

        for content_type in self.SUPPORTED_CONTENT_TYPES:
            if headers['content-type'].find(content_type) != -1:
                return True

        return False

    def verify(self, message: bytes, signature: Optional[str]) -> bool:
        if self._signing_secret is None:
            raise ValueError('no signing secret configured; pass signing_secrets to ResponseBodyHandler')

        # An absent header is a failed verification, not a programming error.
        if not signature:
            return False

        # The digest is sent as upper hex; the -Lowercase header carries the same value.
        received = signature.strip().upper().encode('utf-8')

        for signing_secret in self._signing_secret:
            computed = hmac.new(signing_secret, message, hashlib.sha256).hexdigest().upper().encode('ascii')

            if hmac.compare_digest(computed, received):
                return True

        return False

    def read(
        self,
        content: bytes,
        content_encoding: str,
        content_type: str,
        signature: Optional[str],
        max_decompressed_size: int = MAX_DECOMPRESSED_SIZE,
        signature_message: Optional[bytes] = None,
    ) -> Dict:
        # Signing happens before Content-Encoding is applied, so the body is inflated
        # before it can be verified. Bound the output: this runs pre-authentication.
        content = decompress(content, content_encoding, max_decompressed_size)

        # Gate on the secret being configured, never on the header being supplied:
        # an absent signature is a forgery, not an exemption.
        if self._signing_secret is not None:
            if not self.verify(content if signature_message is None else signature_message, signature):
                raise WebhookSignatureMissMatch()

        content_type = content_type or ''

        if content_type.startswith('application/json'):
            content = loads(content, cls=self.JSONDateTimeDecoder)
        elif content_type.startswith('application/msgpack'):
            import msgpack
            content = msgpack.loads(content, object_hook=_date_parser, strict_map_key=False)

        return content

    @staticmethod
    def payload(response: Response) -> Any:
        """The data of a JSON or msgpack answer, its dates left as text."""
        if 'application/msgpack' in response.headers.get('content-type', ''):
            import msgpack

            return msgpack.loads(response.content, strict_map_key=False)

        return response.json()

    def __call__(self, content: bytes, content_type: str) -> Union[str, Dict]:
        content_loader = None

        if content_type.find('application/json') != -1:
            content_loader = partial(loads, cls=self.JSONDateTimeDecoder)
        elif content_type.find('application/msgpack') != -1:
            import msgpack
            content_loader = partial(msgpack.loads, object_hook=_date_parser, strict_map_key=False)

        if content_loader is None:
            raise Exception('Unsupported content type')

        try:
            return content_loader(content)
        except Exception as e:
            try:
                raise EncoderError(content=content.decode('utf-8')) from e
            except UnicodeError:
                raise EncoderError(content=base64.b64encode(content).decode('utf-8')) from e


class ApiResponse:
    def __init__(self, request: Request, response: Response):
        self.request = request
        self.response = response

    def decompress(self) -> bytes:
        """The body, with a Content-Encoding the HTTP client left in place undone."""
        content = self.response.content
        content_encoding = self.response.headers.get('content-encoding', '').lower()

        # urllib3 inflated these already: a second pass corrupts some bodies.
        if content_encoding in urllib3.response.HTTPResponse.CONTENT_DECODERS:
            return content

        try:
            return decompress(content, content_encoding, MAX_DECOMPRESSED_SIZE)
        except WebhookBodyTooLarge:
            raise
        except Exception:
            # The client advertises only what it decodes: a body that does not decode was decoded already.
            return content

    @property
    def headers(self) -> CaseInsensitiveDict:
        return self.response.headers

    @property
    def status_code(self) -> int:
        """
            This is the status code of our API, not the upstream website
        """
        return self.response.status_code

    @property
    def remaining_quota(self) -> Optional[int]:
        remaining_scrape = self.response.headers.get('X-Scrapfly-Remaining-Api-Credit')

        if remaining_scrape:
            remaining_scrape = int(remaining_scrape)

        return remaining_scrape

    @property
    def cost(self) -> Optional[int]:
        cost = self.response.headers.get('X-Scrapfly-Api-Cost')

        if cost:
            cost = int(cost)

        return cost

    @property
    def duration_ms(self) -> Optional[float]:
        duration = self.response.headers.get('X-Scrapfly-Response-Time')

        if duration:
            duration = float(duration)

        return duration

    @property
    def error_message(self):
        # Every envelope field is optional on the wire - a 401 carries neither
        # `code` nor `links` - and this renders the text of an already-raised
        # error, so it must not be the thing that raises.
        payload = self.error if self.error is not None else self.result
        reason = payload.get('message') or payload.get('reason') or ''
        code = payload.get('code') if self.error is not None else None

        if code:
            message = "<-- %s | %s - %s." % (self.response.status_code, code, reason)
        else:
            message = "<-- %s | %s." % (self.response.status_code, reason)

        links = payload.get('links')

        if links:
            if isinstance(links, dict):
                message += " Checkout the related doc: %s" % list(links.values())[0]
            elif isinstance(links, list):
                message += " Checkout the related doc: %s" % ", ".join(links)

        return message

    def prevent_extra_usage(self):
        if self.remaining_quota == 0:
            raise ExtraUsageForbidden(
                message='All Pre Paid Quota Used',
                code='ERR::ACCOUNT::PREVENT_EXTRA_USAGE',
                http_status_code=429,
                is_retryable=False
            )

    def raise_for_result(
        self, raise_on_upstream_error: bool, error_class: Union[ApiHttpClientError, ScreenshotAPIError, ExtractionAPIError]
    ):
        try:
            self.response.raise_for_status()
        except HTTPError as e:
            if 'error_id' in self.result:
                # The envelope carries the code, the retryable flag and the doc
                # link the caller switches on; it is the only place they exist,
                # so it is decoded rather than restated with constants.
                args = api_error_args(self.result, http_status_code=e.response.status_code)
                args.update(request=e.request, response=e.response, api_response=self)

                if e.response.status_code >= 500:
                    raise ApiHttpServerError(**args) from without_key(e)

                # respect raise_on_upstream_error with screenshot and extraction only
                if error_class in (ScreenshotAPIError, ExtractionAPIError) and not raise_on_upstream_error:
                    return

                raise error_class(**args) from without_key(e)


def error_without_envelope(response: Response) -> FrozenDict:
    """What an error answer with no API envelope (a proxy's 502 page) says, in the envelope's fields."""
    message = response.reason or 'HTTP %d' % response.status_code

    if response.headers.get('content-type', '').startswith('text/'):
        text = response.text.strip()

        if text:
            message = text[:200]

    return FrozenDict({'http_code': response.status_code, 'reason': response.reason or '', 'message': message})


def raise_for_an_error_without_envelope(api_response: ApiResponse, error_class) -> None:
    """Raise the typed error of an error answer that carries no API envelope; one with an envelope is the base class's."""
    if 'error_id' in api_response.result:
        return

    try:
        api_response.response.raise_for_status()
    except HTTPError as error:
        args = api_error_args(api_response.result, http_status_code=error.response.status_code)
        args.update(request=error.request, response=error.response, api_response=api_response)

        if error.response.status_code >= 500:
            raise ApiHttpServerError(**args) from without_key(error)

        raise error_class(**args) from without_key(error)


class LargeObjectApiResponse(ApiResponse):
    """The clob or blob a scrape result points to: the scraped page itself, never an API envelope."""

    def __init__(self, request: Request, response: Response, format: Literal['clob', 'blob'], body_handler: 'ResponseBodyHandler'):
        super().__init__(request, response)
        self.format = format
        self.error = None
        # Only an error answer is an API envelope.
        self.result = {}

        if not response.ok and body_handler.support(headers=response.headers):
            with suppress(EncoderError):
                self.result = body_handler(content=response.content, content_type=response.headers['content-type'])

    def raise_for_result(self, raise_on_upstream_error: bool = True, error_class=ApiHttpClientError):
        super().raise_for_result(raise_on_upstream_error=raise_on_upstream_error, error_class=error_class)
        # An error answer without an envelope (a proxy's 502 page) is not the page either.
        self.response.raise_for_status()

    @property
    def content(self) -> Union[str, BytesIO]:
        content = self.decompress()

        return content.decode('utf-8') if self.format == 'clob' else BytesIO(content)

    @property
    def content_format(self) -> Literal['text', 'binary']:
        return 'text' if self.format == 'clob' else 'binary'


class ScrapeApiResponse(ApiResponse):
    scrape_config:ScrapeConfig
    large_object_handler:Callable

    def __init__(self, request: Request, response: Response, scrape_config: ScrapeConfig, api_result: Optional[Dict] = None, large_object_handler:Optional[Callable]=None):
        super().__init__(request, response)
        self.scrape_config = scrape_config
        self.large_object_handler = large_object_handler

        if self.scrape_config.method == 'HEAD':
            uuid = self.response.headers.get('X-Scrapfly-Log', '')
            # A scrape with a webhook, whose answer names no log, has not run yet.
            queued = bool(self.scrape_config.webhook) and self.response.status_code == 200 and not uuid
            api_result = {
                'uuid': uuid,
                'result': {
                    'request_headers': {},
                    'status': 'QUEUED' if queued else 'DONE',
                    'success': not queued and 200 <= self.response.status_code < 400,
                    'log_url': self.response.headers.get('X-Scrapfly-Log-Url', ''),
                    'response_headers': self.response.headers,
                    'status_code': 0 if queued else self.response.status_code,
                    'reason': self.response.reason,
                    'format': 'text',
                    'content': ''
                },
                'context': {},
                'config': self.scrape_config.__dict__
            }

            if 'X-Scrapfly-Reject-Code' in self.response.headers:
                retryable = self.response.headers.get('X-Scrapfly-Reject-Retryable', '').strip().lower()
                api_result['result']['error'] = {
                    'code': self.response.headers['X-Scrapfly-Reject-Code'],
                    'http_code': int(self.response.headers['X-Scrapfly-Reject-Http-Code']),
                    'message': self.response.headers['X-Scrapfly-Reject-Description'],
                    'error_id': self.response.headers['X-Scrapfly-Reject-ID'],
                    'retryable': retryable in ('true', 'yes'),
                    'doc_url': '',
                    'links': {}
                }

                if 'X-Scrapfly-Reject-Doc' in self.response.headers:
                    api_result['result']['error']['doc_url'] = self.response.headers['X-Scrapfly-Reject-Doc']
                    api_result['result']['error']['links']['Related Docs'] = self.response.headers['X-Scrapfly-Reject-Doc']

        if isinstance(api_result, str):
            raise HttpError(
                request=request,
                response=response,
                message='Bad gateway',
                code=502,
                http_status_code=502,
                is_retryable=True
            )

        self.result = self.handle_api_result(api_result=api_result)

    @property
    def scrape_result(self) -> Optional[Dict]:
        return self.result.get('result', None)

    @property
    def config(self) -> Optional[Dict]:
        if self.scrape_result is None:
            return None

        return self.result['config']

    @property
    def context(self) -> Optional[Dict]:
        if self.scrape_result is None:
            return None

        return self.result['context']

    @property
    def content(self) -> str:
        if self.scrape_result is None:
            return ''

        return self.scrape_result['content']

    @property
    def success(self) -> bool:
        """
            Success means Scrapfly api reply correctly to the call, but the scrape can be unsuccessful if the upstream reply with error status code
        """
        # The API answers a HEAD scrape with the page's own status, a redirect included.
        return 200 <= self.response.status_code < (400 if self.scrape_config.method == 'HEAD' else 300)

    @property
    def scrape_success(self) -> bool:
        scrape_result = self.scrape_result

        if not scrape_result:
            return False

        return self.scrape_result['success']

    @property
    def error(self) -> Optional[Dict]:
        if self.scrape_result is None:
            return None

        if self.scrape_success is False:
            return self.scrape_result.get('error')

    @property
    def upstream_status_code(self) -> Optional[int]:
        if self.scrape_result is None:
            return None

        if 'status_code' in self.scrape_result:
            return self.scrape_result['status_code']

        return None

    @cached_property
    def soup(self) -> 'BeautifulSoup':
        if self.scrape_result['format'] != 'text':
            raise ContentError("Unable to cast into beautiful soup, the format of data is binary - must be text content")

        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(self.content, "lxml")
            return soup
        except ImportError as e:
            logger.error('You must install scrapfly[parser] to enable this feature')

    @cached_property
    def selector(self) -> 'Selector':
        if self.scrape_result['format'] != 'text':
            raise ContentError("Unable to cast into beautiful soup, the format of data is binary - must be text content")

        try:
            from parsel import Selector
            return Selector(text=self.content)
        except ImportError as e:
            logger.error('You must install parsel or scrapy package to enable this feature')
            raise e

    def handle_api_result(self, api_result: Dict) -> Optional[FrozenDict]:
        if self._is_api_error(api_result=api_result) is True:
            return FrozenDict(api_result)

        try:
            if isinstance(api_result['config']['headers'], list):
                api_result['config']['headers'] = {}
        except TypeError:
            logger.info(api_result)
            raise

        with suppress(KeyError):
            api_result['result']['request_headers'] = CaseInsensitiveDict(api_result['result']['request_headers'])
            api_result['result']['response_headers'] = CaseInsensitiveDict(api_result['result']['response_headers'])

        if self.large_object_handler is not None and api_result['result']['content']:
            content_format = api_result['result']['format']

            if content_format in ['clob', 'blob']:
                api_result['result']['content'], api_result['result']['format'] = self.large_object_handler(callback_url=api_result['result']['content'], format=content_format)
            elif content_format == 'binary':
                base64_payload = api_result['result']['content']

                if isinstance(base64_payload, bytes):
                    base64_payload = base64_payload.decode('utf-8')

                api_result['result']['content'] = BytesIO(b64decode(base64_payload))

        return FrozenDict(api_result)

    def _is_api_error(self, api_result: Dict) -> bool:
        if self.scrape_config.method == 'HEAD':
            if 'X-Reject-Reason' in self.response.headers:
                return True
            return False

        if api_result is None:
            return True

        return 'error_id' in api_result

    def upstream_result_into_response(self, _class=Response) -> Optional[Response]:
        if _class != Response:
            raise RuntimeError('only Response from requests package is supported at the moment')

        if self.result is None:
            return None

        if self.response.status_code != 200:
            return None

        response = Response()
        response.status_code = self.scrape_result['status_code']
        response.reason = self.scrape_result['reason']

        if self.scrape_result['content']:
            if isinstance(self.scrape_result['content'], BytesIO):
                response._content = self.scrape_result['content'].getvalue()
            elif isinstance(self.scrape_result['content'], bytes):
                response._content = self.scrape_result['content']
            elif isinstance(self.scrape_result['content'], str):
                response._content = self.scrape_result['content'].encode('utf-8')
        else:
            response._content = None

        response.headers.update(self.scrape_result['response_headers'])
        response.url = self.scrape_result['url']

        response.request = Request(
            method=self.config['method'],
            url=self.config['url'],
            headers=self.scrape_result['request_headers'],
            data=self.config['body'] if self.config['body'] else None
        )

        if 'set-cookie' in response.headers:
            for raw_cookie in response.headers['set-cookie']:
                for name, cookie in SimpleCookie(raw_cookie).items():
                    expires = cookie.get('expires')

                    if expires == '':
                        expires = None

                    if expires:
                        expires = parse_cookie_expires(expires)

                    max_age = parse_cookie_max_age(cookie.get('max-age', ''))

                    # Max-Age takes precedence over Expires (RFC 6265, section 5.3)
                    if max_age is not None:
                        expires = int(time.time()) + max_age

                    response.cookies.set_cookie(Cookie(
                        version=cookie.get('version') if cookie.get('version') else None,
                        name=name,
                        value=cookie.value,
                        path=cookie.get('path', ''),
                        expires=expires,
                        comment=cookie.get('comment'),
                        domain=cookie.get('domain', ''),
                        secure=cookie.get('secure'),
                        port=None,
                        port_specified=False,
                        domain_specified=cookie.get('domain') is not None and cookie.get('domain') != '',
                        domain_initial_dot=bool(cookie.get('domain').startswith('.')) if cookie.get('domain') is not None else False,
                        path_specified=cookie.get('path') != '' and cookie.get('path') is not None,
                        discard=False,
                        comment_url=None,
                        rest={
                            'httponly': cookie.get('httponly'),
                            'samesite': cookie.get('samesite'),
                            'max-age': cookie.get('max-age')
                        }
                    ))

        return response

    def sink(self, path: Optional[str] = None, name: Optional[str] = None, file: Optional[Union[TextIO, BytesIO]] = None, content: Optional[Union[str, bytes]] = None):
        file_content = content or self.scrape_result['content']
        file_path = None
        file_extension = None

        if name:
            name_parts = name.split('.')
            if len(name_parts) > 1:
                file_extension = name_parts[-1]

        if not file:
            if file_extension is None:
                try:
                    mime_type = self.scrape_result['response_headers']['content-type']
                except KeyError:
                    mime_type = 'application/octet-stream'

                if ';' in mime_type:
                    mime_type = mime_type.split(';')[0]

                file_extension = '.' + mime_type.split('/')[1]

            if not name:
                name = self.config['url'].split('/')[-1]

            if name.find(file_extension) == -1:
                name += file_extension

            file_path = path + '/' + name if path is not None else name

            if file_path == file_extension:
                url = re.sub(r'(https|http)?://', '', self.config['url']).replace('/', '-')

                if url[-1] == '-':
                    url = url[:-1]

                url += file_extension

                file_path = url

            file = open(file_path, 'wb')

        if isinstance(file_content, str):
            file_content = BytesIO(file_content.encode('utf-8'))
        elif isinstance(file_content, bytes):
            file_content = BytesIO(file_content)

        file_content.seek(0)
        with file as f:
            shutil.copyfileobj(file_content, f, length=131072)

        logger.info('file %s created' % file_path)

    def raise_for_result(self, raise_on_upstream_error=True, error_class=ApiHttpClientError):
        super().raise_for_result(raise_on_upstream_error=raise_on_upstream_error, error_class=error_class)
        if self.result['result']['status'] == 'DONE' and self.scrape_success is False:
            if self.error is None:
                # A HEAD answer that names no error code, a proxy's 502 for one.
                status = self.response.status_code
                args = api_error_args(error_without_envelope(self.response), http_status_code=status)
                args.update(request=self.request, response=self.response, api_response=self)

                raise (ApiHttpServerError if status >= 500 else error_class)(**args)

            error = ErrorFactory.create(api_response=self)
            if error:
                if isinstance(error, UpstreamHttpError):
                    if raise_on_upstream_error is True:
                        raise error
                else:
                    raise error


class ScreenshotApiResponse(ApiResponse):
    def __init__(self, request: Request, response: Response, screenshot_config: ScreenshotConfig, api_result: Optional[bytes] = None):
        super().__init__(request, response)
        self.screenshot_config = screenshot_config
        self.result = self.handle_api_result(api_result)

        # An error answer without an envelope is not an image.
        if not response.ok and 'error_id' not in self.result:
            self.result = error_without_envelope(response)

    @property
    def image(self) -> Optional[str]:
        binary = self.result.get('result', None)
        if binary is None:
            return ''

        return binary

    @property
    def metadata(self) -> Optional[Dict]:
        if not self.image:
            return {}

        content_type = self.response.headers.get('content-type')
        extension_name = content_type[content_type.find('/') + 1:].split(';')[0]

        return {
            'extension_name': extension_name,
            'upstream-status-code': self.response.headers.get('X-Scrapfly-Upstream-Http-Code'),
            'upstream-url': self.response.headers.get('X-Scrapfly-Upstream-Url')
        }

    @property
    def screenshot_success(self) -> bool:
        if not self.image:
            return False

        return True

    @property
    def error(self) -> Optional[Dict]:
        if self.image:
            return None

        if self.screenshot_success is False:
            return self.result

    def _is_api_error(self, api_result: Dict) -> bool:
        if api_result is None:
            return True

        return 'error_id' in api_result

    def handle_api_result(self, api_result: bytes) -> FrozenDict:
        if self._is_api_error(api_result=api_result) is True:
            return FrozenDict(api_result)

        return api_result

    def raise_for_result(self, raise_on_upstream_error=True, error_class=ScreenshotAPIError):
        super().raise_for_result(raise_on_upstream_error=raise_on_upstream_error, error_class=error_class)
        raise_for_an_error_without_envelope(self, error_class)


class ExtractionApiResponse(ApiResponse):
    def __init__(self, request: Request, response: Response, extraction_config: ExtractionConfig, api_result: Optional[bytes] = None):
        super().__init__(request, response)
        self.extraction_config = extraction_config
        self.result = self.handle_api_result(api_result)

        # An error answer without an envelope is not a result.
        if not response.ok and 'error_id' not in self.result:
            self.result = error_without_envelope(response)

        # Neither is a 201 that names no job.
        if response.status_code == 201 and not self.job_uuid:
            self.result = FrozenDict({
                'http_code': 201,
                'reason': response.reason or '',
                'message': 'The API answered 201 without a job_uuid',
            })

    @property
    def extraction_result(self) -> Optional[Dict]:
        extraction_result = self.result.get('result', None)
        if not extraction_result:  # handle empty extraction responses
            return {'data': None, 'content_type': None}
        else:
            return extraction_result

    @property
    def job_uuid(self) -> Optional[str]:
        """The job of an extraction with a webhook: the data is delivered to the webhook, and `data` is None."""
        answer = self.result.get('result')
        if self.status_code != 201 or not isinstance(answer, dict):
            return None

        return answer.get('job_uuid')

    @property
    def data(self) -> Optional[Union[Dict, List, str]]:  # depends on the LLM prompt
        if self.error is None:
            return None if self.status_code == 201 else self.extraction_result['data']

        return None

    @property
    def content_type(self) -> Optional[str]:
        if self.error is None:
            return None if self.status_code == 201 else self.extraction_result['content_type']

        return None

    @property
    def extraction_success(self) -> bool:
        return self.data is not None

    @property
    def error(self) -> Optional[Dict]:
        if 'result' in self.result:
            return None

        return self.result

    def _is_api_error(self, api_result: Dict) -> bool:
        if api_result is None:
            return True

        return 'error_id' in api_result

    def handle_api_result(self, api_result: bytes) -> FrozenDict:
        if self._is_api_error(api_result=api_result) is True:
            return FrozenDict(api_result)

        return FrozenDict({'result': api_result})

    def raise_for_result(self, raise_on_upstream_error=True, error_class=ExtractionAPIError):
        super().raise_for_result(raise_on_upstream_error=raise_on_upstream_error, error_class=error_class)
        raise_for_an_error_without_envelope(self, error_class)

        if self.status_code == 201 and not self.job_uuid:
            args = api_error_args(self.result, http_status_code=201)
            args.update(request=self.request, response=self.response, api_response=self)

            raise error_class(**args)
