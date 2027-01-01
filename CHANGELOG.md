# Changelog

## 3.0.0 (2027-01-01)

### Breaking changes

- **`scrape()`, `screenshot()`, `extract()` and `crawl_search()` are sent again only when the connection cannot be
  made.** They were sent up to 5 times when the connection dropped before the answer too, so one call could be charged
  twice. The dropped connection is now raised at once: `requests.ConnectionError` from `ScrapflyClient`,
  `httpx.TransportError` from `AsyncScrapflyClient`. `ScrapflyMiddleware` follows the same rule for a Scrapy request.
  To do: catch these errors, and send the call again where a second one does no harm.
- **`ScrapflyClient` returns the redirect of a scraped page instead of following it**, as `AsyncScrapflyClient` does.
  Both follow one redirect of a scrape: the one of a `host` given in `http://` to the same address in `https://`, with the
  method, the headers and the body of the scrape.
  To do: read the `Location` and scrape it where you need the page it names, and give `host` the final URL.
- **`Crawl.read` and `Crawl.read_iter` raise the error of a refused or failed request** for the contents, or for the list
  of URLs, in every format: in any format but `html`, `read` returned `None`, as for a URL that is not in the crawl, and
  `read_iter` yielded nothing. `None` now means that the crawl has no such page, or no content for it in this format. In
  any format but `html`, a WARC artifact that cannot be read still raises nothing: the status is 200, without headers.
  To do: catch `ScrapflyError` and `requests.RequestException` where you read an empty result as a failure.
- **`get_crawl_contents` returns the content in `format` alone**, `html` by default: it returned every format of the
  crawl.
  To do: pass the format you read, or call `get_crawl_contents_batch` with several `formats`.
- **`Crawl.read_iter` in `html` gives each page of the crawl once**, in its newest version, under the URL the crawl
  requested. A page behind a redirect came as an empty page, then under the URL it ended on, and a page that a refresh
  changed came once per version. The site's `robots.txt` is left out.
  To do: match the URL you crawled in the pattern, and read `robots.txt` with `crawl.read`.
- **`Crawl.read` and `Crawl.read_iter` give the page a requested URL redirects to**: its content in `html`, which was
  empty, and in every format its status, headers, duration, log ID and country, which were those of the redirect.
  To do: to find the redirects, compare `url` and `requested_url` of `crawl.warc().iter_responses()`.
- **`Crawl.read` gives the newest version of a page that a refresh changed**: it gave the first one in `html`, and its
  status and headers in the other formats.
  To do: read the versions in `crawl.warc().iter_responses()` where you need an older one.

### Added

- `WarcRecord` has `requested_url`, the URL the crawl requested, where `url` is the one that answered, and
  `is_empty_redirect`.
- `WarcParser.iter_pages` gives the pages of a crawl, and `WarcParser.find_page` one of them: `crawl.warc().parser`.

### Fixed

- A `HEAD` scrape of a page that redirects returns the page's 3xx in `status_code`: it raised `TypeError` in
  `AsyncScrapflyClient`.
- A `HEAD` scrape has its log in `result['uuid']` and `scrape_result['log_url']`, the status `QUEUED` until it runs when
  it has a webhook, and `success` is true for a page that redirects.
- A `HEAD` scrape answered an error without an error code raises `ApiHttpServerError` or `ApiHttpClientError`: it raised
  `TypeError`.

## 2.4.3 (2026-12-31)

### Fixed

- `upstream_result_into_response` sets a cookie's expiry from its `Max-Age`, which takes precedence over `Expires`, and
  no longer raises on a number of hundreds of digits in either.

## 2.4.2 (2026-12-27)

### Fixed

- `HarArchive` reads the entries of a standard HAR, held in `log.entries`: `Crawl.har()` gave an archive without entries.
- `WarcParser` reads a gzipped file object, and the status code of an `HTTP/2` status line.
- `ScrapeConfig` logs a warning and leaves `screenshot_flags` out of the request when `screenshots` is not set: the API
  ignores the flags without a screenshot.

## 2.4.1 (2026-12-27)

### Fixed

- Iterations of one WARC can be interleaved in a thread: a `Crawl.read` in a loop over `Crawl.read_iter`, in `html`,
  made the loop repeat pages without end, or stop before the last one.

## 2.4.0 (2026-12-27)

### Added

- `get_crawl_contents` takes `limit` and `offset`, on both clients.
- `WarcRecord` has `duration`, `log_id` and `country`, the scrape's metadata in the WARC record.

### Changed

- `Crawl.read` and `Crawl.read_iter`, in any format but `html`, log a warning when a failed request leaves them without
  content.

### Fixed

- `Crawl.read`, in any format but `html`, finds every page of the crawl: it returned `None` for a page after the tenth.
- `Crawl.read_iter`, in any format but `html`, goes on to the last page of the crawl: it stopped after the first ten. An
  error after the first list of URLs and the first contents of its matches is raised.
- `Crawl.read_batch` keeps the URL of a page as the crawl has it: a URL with a part such as `=?utf-8?q?x?=` was altered.

## 2.3.0 (2026-12-27)

### Added

- `ExtractionApiResponse.job_uuid`: the job of an extraction with a webhook, whose data goes to the webhook. It is `None`
  for any other extraction.
- `get_crawl_contents_batch(uuid, urls, formats)`: the contents of up to 100 URLs of a crawl in one call, on both clients.

### Changed

- The API key is sent in the header `Authorization: Bearer`, no longer in the URL of a request. It stays in the URL of the
  Cloud Browser's WebSocket (`cloud_browser`), in every request to a host that has a user name, in its URL or, except for
  `AsyncScrapflyClient`, in `.netrc`, in every request with a key no header can carry, in the requests you send through
  `http` or `http_session`, and in every request of a client whose `http_session` you replaced or gave an `auth`, an
  `Authorization` header or an adapter of another class. A redirect to another host or port no longer carries the header:
  give the client the final `host` and `cloud_browser_host`. A subclass that sends the requests itself gets the key in
  their `headers`, no longer in their `params`.

### Fixed

- `data`, `content_type` and `extraction_success` of an extraction with a webhook are `None`, `None` and `False`: they
  raised `KeyError`.
- `extract` raises `ExtractionAPIError` for a 201 that names no job.
- `start_crawl`, `get_crawl_status`, `get_crawl_contents`, `crawl_search`, `crawl_refresh_now`, `crawl_refresh_settings` and
  `crawl_refresh_history` read the API's answer in msgpack too: on a `ScrapflyClient` opened with `with` or `open()`, with
  msgpack installed (the `speedups` extra), they raised a JSON decode error although the API had answered, `start_crawl`
  after the crawl had started and `crawl_search` after the search had run. The errors of every crawl call keep the API's
  message and code there.
- `Crawl.read_batch` sends its request as the other reads of a crawl do: through the client's `http_session`, with its
  `User-Agent`, `connect_timeout` and a read timeout of 160 seconds, and again on a network error, up to 5 times in all.
  The message of a refused request ends with the API's own message and code.
- `Crawl.read_batch` reads a text content whose answer names no charset as UTF-8: every character outside ASCII was replaced
  by `\ufffd`.
- `Crawl.read_batch` reads a large answer in less memory.

## 2.2.2 (2026-12-24)

### Fixed

- `to_dict()` and `from_dict()` keep `rendering_stage`, `geolocation` and `proxified_response` of a `ScrapeConfig`, and
  `timeout` of an `ExtractionConfig`: they were dropped, and the restored config sent a different request.
- `ScreenshotConfig.from_dict()` restores `vision_deficiency` as a `VisionDeficiency`: it kept the string, and the
  screenshot raised `AttributeError`.
- `ScrapeConfig(extraction_ephemeral_template=...)` sends the same template each time the config is used: the first
  request replaced the template with its JSON text, and the next one encoded that text again.
- `ScrapeConfig.from_dict()` sends each cookie once: `cookies` were added again to the `cookie` header that already held
  them, one more copy at each export. A dict saved by an earlier version is restored with its cookies once.
- `ScrapeConfig.to_dict()` returns `cookies` and `headers` as plain dicts, which `json.dumps()` accepts. A name is looked
  up in them with the case it was given in, where the `CaseInsensitiveDict` of earlier versions took any case.
- `ScrapeConfig.from_dict()` accepts a dict without `screenshots`: with `render_js` the request raised `AttributeError`.
- A dict without `retry` retries again after `ScrapeConfig.from_dict()`, set `retry=False` to keep it off: `from_dict()`
  turned retries off, where the constructor leaves them on.
- `ExtractionConfig.to_dict()` no longer changes the config: it replaced a compressed `body` with its text, which the next
  request sent as compressed.
- `ExtractionConfig` with `document_compression_format` keeps its document through `to_dict()` and `from_dict()`: a deflate
  one was compressed twice, or raised `zlib.error` with a zlib header. The dict holds the text of the document in every
  format, also of one the SDK compressed, and the compressed bytes when the document is not UTF-8 text. A text given
  with a zlib header is restored without it.

## 2.2.0 (2026-12-09)

### Added

- `BrowserConfig(basic_auth=True)` sends the Cloud Browser API key in an `Authorization: Basic` header instead of the
  `api_key` query parameter: `cloud_browser_headers(config)` returns the header, and `cloud_browser(config)` a URL
  without the key.
- `cloud_browser_session(session_id)`: one running Cloud Browser session of the key's project and environment, with its
  `run_id`.
- `cloud_browser_run_stop(run_id)`: terminates a Cloud Browser run by its run id. It is sent once.

### Fixed

- `start_crawl()` and `Crawl.crawl()` send the crawl create once: a retry after a dropped connection could start a
  second crawl of the same seed.
- `cancel_crawl()` and `Crawl.cancel()` send `POST /crawl/{uuid}/cancel`: the `DELETE /crawl/{uuid}` they sent is
  not a route of the API, which answered 404 and left the crawl running.
- The Cloud Browser calls percent-encode each session, run, extension, vault and vault item id as one segment of the
  URL path: an id holding `/`, `?` or `#` reached another route, or moved the rest of the path into the query or the
  fragment.
- The Crawler API calls, and `Crawl.read_batch`, percent-encode the crawl's uuid as one segment of the URL path: a uuid
  holding `/`, `?` or `#` reached another route, or moved the rest of the path into the query or the fragment.
- The Cloud Browser, Crawler API and schedule calls, and `Crawl.read_batch`, raise `ValueError` for an id or uuid that
  is empty, `.` or `..`, before any request: requests and httpx resolved it as a dot segment, and the call reached
  another route.

## 2.1.0 (2026-12-04)

### Added

- `cloud_browser_run_info(run_id)`: a Cloud Browser run's state, its time and bandwidth, and the API credits it costs,
  the cost so far while it runs.
- The `axtree` format, a compact outline of the page's accessibility tree: `Format.AXTREE` for a scrape (its options
  `no_links`, `no_images` and `only_content` apply), `'axtree'` in a crawler's `content_formats`, and in
  `get_crawl_contents()` and `Crawl.read()`.

### Fixed

- A crawl's multipart contents are keyed by the format the API names for each part (`X-Scrapfly-Content-Format`): a
  `clean_html` part was returned as `html`, and two formats of one MIME type overwrote each other. A lone `text/plain`
  part is `axtree` when `axtree` is the only format asked.

## 2.0.0 (2026-11-30)

### Breaking changes

- `scrape()`, `start_crawl()` and `crawl_search()` are sent once when the read times out, as `screenshot()` and
  `extract()` are since 1.0.0: the timeout is raised at once, `requests.ReadTimeout` from `ScrapflyClient` (a
  `requests.ConnectionError` when the body stopped arriving) and `httpx.ReadTimeout` from `AsyncScrapflyClient`.
  1.0.0 sent them up to 5 times. A connection that cannot be made or drops is still sent again.
  `ScrapflyMiddleware` no longer retries a read timeout of `AsyncScrapflyClient`.
  To do: keep `web_scraping_api_read_timeout` above the scrape's `timeout`, or retry a `ReadTimeout` yourself if
  you need to.
- `SentryReporter` needs sentry-sdk 2.0 or newer, which the new `sentry` extra installs: on sentry-sdk 1.x it raises
  `ImportError` when it is created.
  To do: `pip install "scrapfly-sdk[sentry]"`, or raise your sentry-sdk pin to 2.0 or newer.
- The lowest versions allowed are ones the SDK runs on: `urllib3>=1.26.11` (1.26.0 to 1.26.4 do not import on
  Python 3.12, and sentry-sdk 2.0 needs 1.26.11), `decorator>=4.2.1` (4.2.0 was never released), `msgpack>=1.0.0` in
  the `speedups` and `webhook-server` extras, `flask>=2.3.3` in `webhook-server` (older Flask does not run on
  Werkzeug 3).
  To do: if you pin one of them lower, raise the pin.
- `python-dateutil` is no longer a dependency. A cookie's `Expires` date is read as browsers read it (RFC 6265): a
  date in another format, such as ISO 8601, leaves the cookie without an expiry.
  To do: if your code imports `dateutil`, install `python-dateutil` yourself.

### Added

- Python 3.15 support.
- `BrowserConfig(share_cdp=True)` joins an existing named session in a new tab.

### Fixed

- `SentryReporter` works with sentry-sdk 3: it raised `ImportError: cannot import name 'push_scope'`, and the scrape
  error never reached Sentry. It reports through `new_scope()`, so on sentry-sdk 2 it no longer warns that
  `push_scope` is deprecated.
- The source distribution no longer ships the tests.
- The error of a failed HEAD scrape is retryable when `X-Scrapfly-Reject-Retryable` is `true`, as it was for `yes`
  only.

## 1.0.0 (2026-11-15)

### Breaking changes

- Python 3.12 or newer is required. pip keeps Python 3.11 and older on 0.12.0.
  To do: upgrade Python, or pin `scrapfly-sdk<1`.
- `httpx>=0.27` is a dependency and `backoff` no longer is.
  To do: if you pin `httpx` below 0.27, raise the pin. If your code imports `backoff`, install it yourself.
- The `speedups` and `webhook-server` extras install `brotli>=1.2.0` on CPython and `brotlicffi>=1.2.0.0`
  elsewhere, in place of the archived `brotlipy`. pip does not remove `brotlipy` on upgrade, and it takes the
  `brotli` import name. Brotli webhooks still decode with it, without the per-call output cap, and with a
  `UserWarning` that says to uninstall it.
  To do: `pip uninstall brotlipy`, then `pip install -U "scrapfly-sdk[speedups]"`.
- `speedups` installs `backports.zstd` below Python 3.14 in place of `zstandard`. When neither `compression.zstd`
  nor `backports.zstd` imports, the SDK uses `zstandard` to compress zstd extraction documents and to decode zstd
  webhooks.
  To do: nothing. `pip install -U "scrapfly-sdk[speedups]"` installs the backport.
- Webhook bodies decode strictly: one gzip member, one zstd frame, no bytes after the compressed stream, no
  truncated stream. Such a body raises `ValueError`, and `create_server` answers it with a 400.
  To do: nothing for webhooks Scrapfly sends. A body you compress yourself must be one complete stream.
- `create_server` decodes 2 bodies at a time (`max_concurrent_decodes=2`). A delivery that waits more than 30 s
  for its turn is answered 503, and Scrapfly sends it again.
  To do: pass `max_concurrent_decodes=N` to decode more bodies at once.
- `screenshot()` and `extract()` are sent once when the read times out. 0.12 sent them up to 5 times, and every
  call the API ran was billed. A dropped connection is still retried. `scrape()` is unchanged.
  To do: retry a `ReadTimeout` yourself if you need to.
- An error answer of the Screenshot or Extraction API that carries no API error body (a `502` text page, a `404`
  HTML page) raises `ApiHttpServerError` for a 5xx, and `ScreenshotAPIError` or `ExtractionAPIError` for a 4xx.
  All three are `ScrapflyError`s. 0.12 returned the page as the screenshot `image` or the extraction `data`,
  with `screenshot_success` true. With `no_raise=True` the response is returned with `screenshot_success` or
  `extraction_success` false and `error` set. A screenshot with `raise_on_upstream_error=False` raises too,
  since the answer is not the website's.
  To do: catch `ScrapflyError` around `screenshot()` and `extract()`, or pass `no_raise=True` and check the
  success flag.
- `extraction_prompt` reaches the model as written (see Fixed). A prompt extraction can now return a different
  result.
  To do: remove any workaround that encoded or decoded the prompt.
- Scrapy integration:
  - `ScrapflyMiddleware.process_exception` is a coroutine.
    To do: in a subclass, override it with `async def` and `await super().process_exception(...)`.
  - `ScrapflyMiddleware` is built by `from_crawler(crawler)` and its `__init__` takes `crawler`.
    To do: a subclass `__init__` takes `crawler=None` and calls `super().__init__(crawler)`.
  - On Scrapy 2.13+, `ScrapflyRefererMiddleware` overrides `get_processed_request` in place of
    `process_spider_output`. It has no `request_scheduled` on Scrapy 2.19+, where Scrapy dropped it.
    To do: a subclass overrides the same method.
  - When an asyncio loop drives Scrapy (`AsyncioSelectorReactor`, Scrapy's default since 2.13, or no reactor
    with `TWISTED_REACTOR_ENABLED = False` on Scrapy 2.15+), Scrapfly requests go through
    `AsyncScrapflyClient`, one connection pool per crawl. Other reactors keep Twisted's HTTP client.
    To do: nothing. Tested on every Scrapy release from 2.11 to 2.20 in every reactor mode each one supports.
  - `SCRAPFLY_DISTRIBUTED_MODE` is no longer read.
    To do: remove the setting.
  - The `scrapy` extra requires Scrapy 2.11.1 or newer. Scrapy 2.11 and 2.12 need `Twisted<24.7`.
    To do: upgrade Scrapy.

### Changed

- The default read timeouts are longer: `screenshot_api_read_timeout` 130 s (was 60 s) and
  `extraction_api_read_timeout` 165 s (was 35 s), each longer than the longest timeout its API accepts.
  To keep the old values, pass them to `ScrapflyClient`.
- `ScrapeConfig(session_sticky_proxy=None)` is the default (was `True`). Unset, the SDK sends no
  `session_sticky_proxy` and the API keeps the proxy sticky when `session` is set, as before. A scrape without a
  session no longer logs that the parameter is ignored.
- `proxy_pool` of the Web Scraping API and the crawler accepts `public_datacenter_pool` (the default),
  `public_residential_pool` and `public_tor_pool` (`ScrapeConfig.PUBLIC_DATACENTER_POOL`, ...).
  `ScrapeConfig.BASIC`, `ScrapeConfig.UNBLOCKER`, `ScrapeConfig.UNBLOCKER_ULTRA` and `ScrapeConfig.AUTO` name
  pools the API does not accept yet: a request naming one fails with `ERR::PROXY::POOL_NOT_FOUND`.
- `BrowserConfig(unblock=..., unblock_timeout=...)` emits a `DeprecationWarning`: the Cloud Browser does not read
  them. Use `ScrapflyClient.cloud_browser_unblock(url)` and connect to the `ws_url` it returns.

### Added

- `AsyncScrapflyClient`: every method of `ScrapflyClient` as a coroutine over httpx, `scrape_batch` and
  `crawl_prompt` as async iterators, a native `concurrent_scrape`. Both clients run the same operations
  (`scrapfly/api.py`): a call written once works in both. `ScrapflyClient.async_scrape`, `async_screenshot`,
  `async_extraction` and `concurrent_scrape` work as before.
- Cloud Browser vault linked services: `cloud_browser_vault_service_link`, `cloud_browser_vault_service_update`,
  `cloud_browser_vault_service_unlink`, `cloud_browser_vault_service_sync` and `cloud_browser_vault_service_test`,
  with the `LinkedService` enum (`LinkedService.ONE_PASSWORD`; a plain string is accepted too).
- Cloud Browser downloads: `CloudBrowserDownloads` and `AsyncCloudBrowserDownloads` list, wait for, read and save
  the files a session downloaded, a chunk at a time with `BrowserConfig(downloads_stream=True)`
  (`BrowserDownload`, `BrowserDownloadError`).
- `ScreenshotConfig(proxy_pool=...)`, sent as `proxy_pool`. The Screenshot API picks its pool itself and ignores
  it.
- `crawl_extract(crawl_ids, prompt, schema)` and `Crawl.extract(prompt, schema)`: `POST /crawl/extract`, an
  object shaped by a JSON Schema, built from the content of one or more crawls (`CrawlerExtractResponse`).
- `create_server(max_concurrent_decodes=2)`: bodies decoded at once, so unauthenticated requests cannot
  stack `max_body_size` allocations.
- `webhook_from_payload(max_body_size=...)`.
- The `scrapfly` package on PyPI, an alias of `scrapfly-sdk`: `pip install scrapfly` installs the SDK.

### Fixed

- `extraction_prompt` is sent as written. 0.12 URL-encoded it before the HTTP client encoded it again, so the
  model read `What%27s+the+price%3F` in place of `What's the price?`, on the Web Scraping API and the
  Extraction API.
- `scrape_batch` sends each config's `method` and `body`: a POST config ran as a GET with no body.
- `ScrapflySpider.retry(request, reason)` without a `delay` crawls the request again: it built a callback that
  never ran, so the retry was never scheduled.
- A large object (`format` `clob` or `blob`) whose body is JSON no longer raises `AttributeError: 'dict' object has
  no attribute 'decode'`, or a `TypeError` for a blob: the API body handler parsed it as an envelope. A large object
  is the scraped page itself, so only its compression is undone. Large objects are first resolved in 0.8.18; 0.8.17
  and earlier return the large-object URL string unresolved, with no warning.
- A large object the API answers with an error status raises its `ScrapflyError`, or an `HTTPError` when the answer
  carries no API error, instead of being returned as the page.
- Brotli webhooks decode with Google's `brotli`, and bodies past about 480 KB are no longer cut short.
- Every webhook encoding is bounded per decoder call. A few KB of brotli or zstd could allocate gigabytes
  before the size limit applied, and crafted deflate or gzip bodies cost seconds of CPU, all before the
  signature is checked.
- The client no longer decodes a second time a body urllib3 already decompressed.
- `scrape_batch` reads a batch-level error answered in msgpack: its message was lost.
- A connection error no longer prints the API key: requests put the request URL, `key` included, in its message
  and in the urllib3 errors chained to it, and an `HTTPError` from an error status printed it too. The key now
  reads `key=REDACTED`.
- An API error raised from an error status no longer chains the `HTTPError` it came from, whose URL carries the API
  key: a traceback, `logger.exception` or Sentry printed the key. The chained error reads `key=REDACTED`.
- `ScrapflySpider` crawls again on Scrapy 2.16 and later: it now defines `start()`, which Scrapy reads in place
  of `start_requests()` (Scrapy 2.19 no longer calls `start_requests()` at all).
- The Scrapy integration emits no deprecation warning from Scrapy 2.11 to 2.20: the middlewares no longer
  require the `spider` argument, the download handler is a coroutine on Scrapy 2.14+, retries are coroutines.
- `ScrapflySpider` crawls on Scrapy 2.20: the download handler no longer writes Scrapy's private handler tables,
  whose shape 2.20 changed. Every request failed with `NotSupported: Unsupported URL scheme 'https'`.
- A crawl reaching a second URL scheme (an `http://` page after `https://` ones, or a plain Scrapy `Request`) no
  longer fails with `NotSupported: Unsupported URL scheme 'http'`: building the download handler of the first
  scheme removed the `http` and `https` entries from the crawler's own `DOWNLOAD_HANDLERS`.
- Documentation: the README and the docstrings name the proxy pools the API accepts, and the README and the
  Unblocker example scrape `web-scraping.dev`. The README shows how 0.12 code runs scrapes as coroutines (`async_scrape`,
  `concurrent_scrape`). `list_schedules` and its variants list the schedules of the API key's project and
  environment. The crawler example reads `status.state.urls_visited` and `status.state.urls_extracted`.
