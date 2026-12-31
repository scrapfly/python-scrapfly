"""
API calls written once, run by ScrapflyClient (requests) and AsyncScrapflyClient (httpx).

An operation is a generator: it yields a Call, a Sleep or a Work and is sent back the
requests.Response, None after a Sleep, or what the Work returns, so building the request and reading the
response are shared, and only the clients' run loops do I/O.
"""
import functools
import inspect
import random
import re
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Concatenate, Generator, Generic, Iterable, Iterator,
    Optional, ParamSpec, Protocol, TypeVar, Union, get_args, get_origin, overload,
)
from urllib.parse import urlsplit

from requests import RequestException, Response
from requests.utils import get_netrc_auth

if TYPE_CHECKING:
    from .async_client import AsyncScrapflyClient
    from .client import ScrapflyClient

T = TypeVar('T')
R = TypeVar('R')
P = ParamSpec('P')


def authorized_options(url: str, options: dict[str, Any], *, netrc: bool = False) -> dict[str, Any]:
    """
    The options of a request with the key of their params in `Authorization: Bearer`, a header dropped on a redirect to
    another host. They are returned as they are, key in the params, when no header can carry the key and when the host
    has a user, who takes that header: in its URL or, with `netrc`, in the netrc file requests reads.
    """
    params = dict(options.get('params') or {})
    key = params.pop('key', None)

    if not isinstance(key, str) or not key.strip():
        return options

    if not key.isascii() or not key.isprintable():
        return options

    if '@' in urlsplit(url).netloc:
        return options

    if netrc and get_netrc_auth(url):
        return options

    headers = dict(options.get('headers') or {})
    headers['authorization'] = f'Bearer {key.strip()}'

    authorized = dict(options)
    authorized['params'] = params
    authorized['headers'] = headers

    return authorized


class Call:
    """One HTTP exchange, as the keyword arguments of requests.request."""

    def __init__(self, method: str, url: str, *, tries: int = 1, repeatable: bool = True, **options: Any):
        self.method = method
        self.url = url
        # How many times the request is sent, at most, when the network fails.
        self.tries = tries
        # False: the request is charged each time it runs, so it is sent again only when the connection never opened.
        self.repeatable = repeatable
        self.options = options

    def https_upgrade(self, response: Response) -> Optional['Call']:
        """
        The same call to the https address of its host, when `response` is the host's own redirect to it: the address
        asked in http, on the standard port, with https and nothing else changed. None for any other answer.
        """
        if not response.is_redirect:
            return None

        asked = urlsplit(response.url)

        try:
            to = urlsplit(response.headers['location'])
            standard = asked.port in (None, 80) and to.port in (None, 443)
        except ValueError:
            return None

        if not standard or (asked.scheme, to.scheme) != ('http', 'https') or '@' in to.netloc or to.fragment:
            return None

        if (to.hostname, to.path, to.query) != (asked.hostname, asked.path, asked.query):
            return None

        # The host answers without its user, which the second request needs too.
        own = urlsplit(self.url)
        netloc = own.netloc if own.port is None else own.netloc.rpartition(':')[0]
        url = own._replace(scheme='https', netloc=netloc).geturl()

        return Call(self.method, url, tries=self.tries, repeatable=self.repeatable, **self.options)

    @property
    def stream(self) -> bool:
        return bool(self.options.get('stream'))


@dataclass
class Sleep:
    seconds: float


class Work:
    """A computation long enough to hold an event loop: AsyncScrapflyClient runs it in a thread."""

    def __init__(self, function: Callable[..., Any], *args: Any):
        self.function = function
        self.args = args


type Steps[R] = Generator[Call | Sleep | Work, Any, R]


class StreamDecoder(Protocol[T]):
    """Push decoder of a streamed body: done once it read what it needed."""

    done: bool

    def feed(self, chunk: bytes) -> Iterable[T]: ...

    def close(self) -> Iterable[T]: ...


@dataclass
class Streamed(Generic[T]):
    """A response read as it arrives, each decoded item finished by an operation of its own."""

    response: Response
    decoder: StreamDecoder
    chunk_size: Optional[int] = None
    finish: Optional[Callable[[Any], Steps[T]]] = None


def signed(method: Callable, steps: Callable, stream: type) -> Callable:
    """Give the client method that runs `steps` its signature: Steps[R] returns R, a Streamed[T] in R reads as stream[T]."""
    signature = inspect.signature(steps)

    if get_args(signature.return_annotation):
        signature = signature.replace(return_annotation=_streams(get_args(signature.return_annotation)[0], stream))
        method.__annotations__ = {**steps.__annotations__, 'return': signature.return_annotation}

    method.__signature__ = signature

    return method


def _streams(annotation, stream: type):
    if get_origin(annotation) is Streamed:
        return stream[get_args(annotation)[0]]

    if get_origin(annotation) is Union:
        return Union[tuple(_streams(arg, stream) for arg in get_args(annotation))]

    return annotation


KEY_IN_URL = re.compile(r'(?<=[?&]key=)[^&\s\'")]+')


def without_key(error: BaseException) -> BaseException:
    """The error with the API key masked, or the error itself when it does not print one.

    requests puts the request URL in a connection error message, with its query, which has the key when no header does.
    """
    message = str(error)
    if not KEY_IN_URL.search(message):
        return error

    masked = KEY_IN_URL.sub('REDACTED', message)
    if isinstance(error, RequestException):
        return type(error)(masked, request=error.request, response=error.response)

    return type(error)(masked)


def retry_delay(attempt: int) -> float:
    """Exponential backoff with full jitter, attempt 0 first."""
    return random.uniform(0, 2 ** attempt)


def ready(value: T) -> Steps[T]:
    """An operation that needs no call."""
    return value
    yield


class operation(Generic[P, R]):
    """
    A method written once as Steps: a plain method of ScrapflyClient, a coroutine of AsyncScrapflyClient.

    ScrapflyApi.__init_subclass__ replaces it by the client's method; __get__ only types that method.
    """

    def __init__(self, steps: Callable[Concatenate[Any, P], Steps[R]]):
        self.steps = steps
        functools.update_wrapper(self, steps)

    @overload
    def __get__(self, client: None, owner: type) -> 'operation[P, R]': ...

    @overload
    def __get__(self, client: 'AsyncScrapflyClient', owner: type) -> Callable[P, Awaitable[R]]: ...

    @overload
    def __get__(self, client: 'ScrapflyClient', owner: type) -> Callable[P, R]: ...

    def __get__(self, client: Any, owner: type) -> Any:
        return self


class streaming(Generic[P, T]):
    """An operation whose result arrives as a stream: an iterator of ScrapflyClient, an async iterator of AsyncScrapflyClient."""

    def __init__(self, steps: Callable[Concatenate[Any, P], Steps[Streamed[T]]]):
        self.steps = steps
        functools.update_wrapper(self, steps)

    @overload
    def __get__(self, client: None, owner: type) -> 'streaming[P, T]': ...

    @overload
    def __get__(self, client: 'AsyncScrapflyClient', owner: type) -> Callable[P, AsyncIterator[T]]: ...

    @overload
    def __get__(self, client: 'ScrapflyClient', owner: type) -> Callable[P, Iterator[T]]: ...

    def __get__(self, client: Any, owner: type) -> Any:
        return self
