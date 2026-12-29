# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- pytest plugin: override the new session-scoped `aiointercept_options` fixture to pass constructor options (such as `mock_external_urls=True`) to the shared server, and the fixtures now fail with a clear message when pytest-asyncio 0.24 or newer is missing.
- `passthrough_ssl` parameter: pass an `ssl.SSLContext` to control TLS verification (private CA, client certificate) for unmatched requests the mock proxies upstream with `passthrough_unmatched=True` (unmatched paths on a mocked host, or any host once a regex pattern is registered).
- `shutdown_timeout` parameter (default `0.5`): seconds that handlers still running when the mock stops get to finish before being cancelled. `stop()` takes at most about twice this value.
- `server_ssl` parameter: pass an `ssl.SSLContext` to serve the mock test server over real TLS (`server_url` becomes `https://...`). Only supported with `mock_external_urls=False`.
- Document that aiohttp retries idempotent requests (GET, HEAD, OPTIONS, TRACE, PUT, DELETE) once after a disconnect, which affects call counts for unmatched GETs and `exception=True` followed by a success, with workarounds in the migration guide.

### Changed

- With `mock_external_urls=True`, an exact URL registered on an IP address (`http://10.0.0.5/api`) is now served by the mock instead of being silently ignored and sent to the real network. Only the registered address and port are intercepted; other ports stay reachable, and regex patterns still never match a request to an IP address.
- With `mock_external_urls=True`, the `ServerDisconnectedError` raised for an unmatched request now names the request (`Server disconnected: aiointercept has no handler for GET http://...`) and carries the diagnosis (closest registration, exhausted `repeat` or registered patterns) as a [PEP 678](https://peps.python.org/pep-0678/) note, instead of only logging it. The exception type and the number of attempts are unchanged.
- Passthrough responses (`passthrough_unmatched=True`) are now streamed to the client as the upstream sends them instead of being buffered in full, so server-sent events, long polling and large downloads work; an upstream failure after the headers were relayed surfaces as `ClientPayloadError`.
- When an exact URL and a regex pattern (or several patterns) match the same request, the first registered response is now served first, as in aioresponses. Previously exact URLs always won, so a catch-all `repeat=True` pattern registered before a specific URL now shadows it: register the specific URL first.
- A second `repeat=True` registration for the same URL or pattern and method now raises `ValueError` instead of silently replacing the first.
- Reading `server_url`, `server_host` or `server_port` before the mock is started now raises a `RuntimeError` with a clear message instead of an `AttributeError`.
- The undocumented `handlers` and `patterns_handler` attributes now always map to a list of responses: a `repeat=True` registration is stored as a one-item list instead of a bare response object.

### Fixed

- Regex patterns now match only the scheme the client requested: `^http://example\.com/` no longer answers `https://example.com/` (or the reverse), the same as exact URLs and aioresponses. A test that relied on the mismatch now gets an unmatched request; correct the scheme or use `https?://`.
- Mocked requests no longer fail with HTTP 500 under `python -X dev` (or `PYTHONASYNCIODEBUG=1`) when warnings are errors: `captured_body`, `kwargs` and `canonical_url` are now kept in the request's own storage instead of custom attributes, which aiohttp warns about in dev mode.
- `assert_called_with`, `assert_any_call` and other URL comparisons now treat an explicit default port (`http://host:80/...`, `https://host:443/...`) as the same URL as one without it. Request matching is unchanged. Ported from [aioresponses#302](https://github.com/pnuckowski/aioresponses/pull/302). Thanks to [@baimocn](https://github.com/baimocn).
- Registering, clearing or consuming handlers from different threads (for example `add()` on the test thread while the mock server is matching a request) no longer races, which could make a request fail with HTTP 500 or silently drop a registration.
- `stop()` (and leaving the context manager) no longer blocks for about two minutes when a response is still streaming; handlers still running get half a second to finish before being cancelled (configurable with `shutdown_timeout`).
- `stop()` (or leaving `async with`) right after `start()` no longer hangs the process forever when the server thread has not started its event loop yet.
- Repeated request and response headers are no longer folded into one on aiohttp 4 (aiohttp master): `strict_headers` checks in `assert_called_with` see each repeated header, and passthrough proxying keeps repeated headers such as `Set-Cookie` separate.
- Passthrough hosts keep passing through when a regex handler is registered.
- `passthrough` accepts hosts without ports (matching every port on that host); entries containing ports, URLs, and invalid entries, or `passthrough` without `mock_external_urls=True`, now raise `ValueError`.
- Callbacks that return `None` now serve the registered response, async callable objects are awaited as async callbacks, and other invalid return values fail with a clear error.
- `start()` (and `async with`) on an already running mock now raises `RuntimeError` instead of leaking a server thread and leaving the patches installed.
- `MIGRATING.md` now describes the current `call_count` support, the `assert_called_with()` deprecation warning, callback exception handling, and host-based `passthrough` matching.
- An https request to a host with no registered handler under `mock_external_urls=True` now fails with a connection error, is recorded and is diagnosed, instead of raising an SSL error with nothing recorded.
- A percent-encoded slash (`%2F`) in a URL path is no longer decoded when matching, so `/a%2Fb` and `/a/b` are different resources and callbacks and recorded requests keep the `%2F`.
- `assert_called_with(..., strict_headers=True)` now ignores the internal scheme header on HTTPS requests.
- `content_type` (and `CallbackResult(content_type=...)`) now accepts values with parameters such as `text/html; charset=utf-8` instead of answering HTTP 500.
- With `passthrough_unmatched=True`, an unmatched request aimed at the mock server itself (e.g. `m.server_url`) no longer loops back into the mock and hangs the client; it fails with `ClientConnectionError` like any other unmatched request.
- The original request scheme is tracked per connection instead of per host: HTTPS requests on kept-alive connections are no longer proxied upstream as cleartext HTTP with `passthrough_unmatched=True`, `http://` and `https://` handlers on the same host (including http to https redirects) both work, and HTTPS on non-default ports survives `clear()` on kept-alive connections.
- A `repeat=True` registration made after finite responses for the same URL or pattern no longer discards them; they are served first, then the repeating response.
- Passthrough upstream failures surface as `ClientConnectionError` on the client instead of an HTTP 500.
- Responses proxied with `passthrough_unmatched=True` keep the upstream `Content-Length` when the body is not compressed, instead of always arriving chunked without it. Proxied `HEAD` responses keep both `Content-Length` and `Content-Encoding`.
- The passthrough proxy preserves repeated request and response headers (e.g. multiple `Set-Cookie`).
- A request whose upload is aborted by the client no longer leaves an empty entry in `m.requests`.

## [1.0.0] - 2026-10-12

### Added

- Document and test using non-aiohttp clients (`requests`, sync and async `httpx`) against `m.server_url` with `mock_external_urls=False`.

### Removed

- Dropped support for Python 3.10; the minimum supported version is now Python 3.11. The CI matrix, the packaging metadata (`requires-python`, trove classifiers) and the `ruff` / `mypy` target versions all move to 3.11.

### Changed

- Assertion failures from `assert_called_with()` / `assert_called_once_with()` now put only the one-line `expected ... got ...` summary in the exception message and attach the detailed `difflib.ndiff` as a [PEP 678](https://peps.python.org/pep-0678/) note (`exc.__notes__`). Tracebacks and pytest still render the full diff underneath the summary, but `str(exc)` is now a single readable line. Code matching on the diff text via `str(exc)` should read `exc.__notes__` instead.
- The body/header comparisons in `assert_called_with()` now raise `AssertionError` explicitly instead of using bare `assert` statements, so they keep working under `python -O`.
- `__aenter__` is annotated with `typing.Self`, so `async with` on a subclass of `aiointercept` now infers the subclass rather than the base class.

## [0.1.12] - 2026-09-28

- Guard optional pytest-asyncio fixtures [#123](https://github.com/Polandia94/aiointercept/pull/123). Thanks to [@tamird](https://github.com/tamird). 

## [0.1.11] - 2026-09-25

### Fixed

- Normalize trailing dots for exact URL matches [#120](https://github.com/Polandia94/aiointercept/pull/120). Thanks to [@tamird](https://github.com/tamird). 

## [0.1.10] - 2026-09-01

### Fixed

- Allow request bodies larger than 1MiB [#114](https://github.com/Polandia94/aiointercept/issues/114). Thanks to [@tamird](https://github.com/tamird). 

## [0.1.9] - 2026-07-08

### Fixed

- Fix regression in 0.1.8: with a regex pattern registered, requests to bare IP addresses (e.g. `http://127.0.0.1:PORT/`) were wrongly redirected to the mock server and raised `ServerDisconnectedError` [#96](https://github.com/Polandia94/aiointercept/issues/96).

## [0.1.8] - 2026-06-28

### Added

- `m.ordered_requests` — flat list of `(key, AiointerceptRequest)` tuples in arrival order, giving cross-URL request ordering that `m.requests` (grouped by key) does not provide.
- `m.call_count` — integer property; total requests intercepted across all URLs (`len(m.ordered_requests)`).
- `MockResponse` — object returned by `m.add()` / `m.get()` / `m.post()` etc. Its `call_count` attribute increments each time that specific registration is matched and served, enabling per-handler assertions: `rsp = m.get(url); ...; assert rsp.call_count == 2`.
- `m.last_request` — property returning the most recently intercepted `AiointerceptRequest`, or `None` if no requests have been made.
- Streaming response bodies: `body=` now accepts an `AsyncIterable[bytes]` (e.g. an async generator). aiohttp wraps it in an `AsyncIterablePayload` and streams the chunks with chunked transfer encoding, so the client receives each piece as it is written — useful for mocking server-sent events / OpenAI-style streaming endpoints. The iterator is drained once: with `repeat` only the first response carries the body and later ones come back empty, so register a fresh iterator per expected request. Related to [aioresponses#274](https://github.com/pnuckowski/aioresponses/issues/274).

### Fixed

- `start()` now clears `m.requests` and `m.ordered_requests` at the beginning of each session. Previously, reusing the same instance across multiple invocations (decorator mode or manual `start()`/`stop()` cycles) accumulated requests from prior runs, causing `assert_called_once()` and `assert_not_called()` to report stale counts. Recorded requests remain accessible after `stop()` for post-context-manager inspection.
- `passthrough_unmatched` proxying no longer truncates compressed upstream responses: the upstream `Content-Length` (the compressed size) was relayed alongside the already-decompressed body.
- Proxied redirects are now relayed untouched (`allow_redirects=False` upstream), so the client's own redirect handling (`allow_redirects`, `response.history`) behaves as it would against the real network. Previously the proxy followed redirects itself and the client saw only the final response.
- The internal proxy session no longer accumulates cookies across proxied requests (it now uses a `DummyCookieJar`); cookie state belongs to each test's own client.
- Custom resolvers passed to `TCPConnector(resolver=...)` are now intercepted too. Resolution is funneled through a single `TCPConnector._resolve_host` patch instead of patching `ThreadedResolver.resolve` / `AsyncResolver.resolve`, which only covered those two classes.
- Calling `add()` before the server is started now raises `RuntimeError` (was `AssertionError`, which disappears under `python -O`); a URL without a host raises `ValueError`.
- `start()` now fails with a clear `RuntimeError` instead of blocking the caller's event loop forever if the server thread wedges during startup.

### Improved

- Sequential requests to a mocked host are faster: pooled keep-alive connections that already point at the mock server are reused instead of forcing a fresh TCP connection per request (connections pointing elsewhere are still discarded).
- Mock startup is faster: the passthrough proxy session is created lazily on first use instead of eagerly on every `start()`.
- `mock_external_urls=True` now installs 3 class-level patches instead of 5 (`TCPConnector._resolve_host` / `_get_ssl_context` / `_get`), and passthrough hosts keep normal DNS caching (the per-lookup cache clearing is gone — interception happens before the cache).

## [0.1.7] - 2026-06-12

### Fixed

- Allow mock.ANY on JSON, data and headers on asserts.
- Callbacks were receiving the compiled regex instead of the real URL; now every callback receives a yarl `URL`.
- Callbacks with a `Content-Type` header were raising an exception (the header collided with the default content type); now fixed.
- With `mock_external_urls=True`, a request to a mocked host is now intercepted even when the client already holds a live keep-alive connection to the real server. A class-level `TCPConnector._get` patch refuses to reuse a pooled connection for intercepted hosts, forcing a fresh (redirected) connection; passthrough hosts still reuse their connections.
- A failed `start()` (e.g. when bypass-session creation raises) now rolls back its class-level patches instead of leaking the patch refcount onto subsequent mocks.

### Improved

- DNS-cache invalidation no longer tracks `TCPConnector` instances at all. Instead of patching `TCPConnector.__init__` at import time and clearing every live connector's cache on `start()`, a class-level `_resolve_host` patch (installed only when `mock_external_urls=True`) drops the relevant cache entry per lookup. No monkey-patching happens unless `mock_external_urls=True`.
- Improved error messages

### Added

- `AiointerceptRequest.kwargs` now includes `data` for non-JSON request bodies. Thanks to [@eth2353](https://github.com/eth2353).

## [0.1.6] - 2026-06-09

### Added

- Public docs on https://aiointercept.readthedocs.io

### Improved

- The per-`start()` DNS-cache purge now tracks live `TCPConnector` instances in a `weakref.WeakSet` instead of scanning the whole heap via `gc.get_objects()`, so its cost no longer grows with the process heap size. Especially impactful for large applications and test suites. Thanks to [@agroebe](https://github.com/agroebe).

## [0.1.5] - 2026-06-02

### Added

- Public `async start()` / `async stop()` lifecycle methods. `__aenter__` / `__aexit__` now delegate to them, so the mock can be driven from setup/teardown hooks (e.g. `unittest.IsolatedAsyncioTestCase`).
- Unmatched requests now log a diagnostic `WARNING` on `aiointercept.core` explaining why nothing matched: an exhausted finite `repeat`, an `ndiff` against the closest registered `METHOD URL`, or the registered patterns.

## [0.1.4] - 2026-05-23

### Added

- Auto-discovered pytest plugin with `aiointercept_server` (session-scoped) and `aiointercept_mock` (function-scoped, calls `clear()` between tests and re-pins `_caller_loop` so async callbacks dispatch on the test's loop). Requires `pytest-asyncio`.
- `benchmarks/bench_compare.py` — standalone script comparing `aiointercept` (dns on/off) against `aioresponses` across nine scenarios. Run via `uv sync --group benchmarks && uv run python benchmarks/bench_compare.py`.

### Fixed

- `clear()` followed by re-registering an HTTPS handler no longer breaks requests that reuse an existing keep-alive connection. `add()` now records the host in `_https_hosts` eagerly when the registered URL is `https://`, so the dispatcher keeps the correct scheme even when aiohttp skips the SSL hook on reused connections.

## [0.1.3] - 2026-05-17

### Fixed

- The intercept `TestServer` no longer runs on the caller's event loop. It now starts on a dedicated daemon thread with its own loop, so callers that block their own loop between `__aenter__` and `__aexit__` (e.g. Starlette/FastAPI `TestClient`, which holds the loop during a synchronous `client.get(...)` call) can no longer deadlock the mock server. Plain mocks (`m.get(url, status=...)`) under `TestClient` now work by construction.
- During the DNS-cache purge in `_clear_existing_connector_caches`, the `isinstance(obj, aiohttp.TCPConnector)` check is now performed inside `contextlib.suppress(Exception)`, so a stray object whose `__class__` lookup raises during `gc.get_objects()` iteration no longer aborts the purge for the remaining connectors.

### Changed

- Async user callbacks registered via `callback=` are now executed on the caller's event loop (the loop active when `__aenter__` was called), even though the server runs on its own loop. This preserves prior semantics: `asyncio.Event`, `asyncio.Queue`, `asyncio.Lock`, and other loop-bound primitives shared between the test and the callback continue to work. Sync callbacks are unaffected and continue to run on the server loop.
- Package metadata modernized: `license` is now an SPDX expression (`"MIT"`) and the deprecated `License :: OSI Approved :: MIT License` trove classifier was removed.

### Internal

- Expanded the `ruff` lint rule set (`UP`, `B`, `C4`, `SIM`, `N`, `RUF`, `PT`, `TCH`, `ASYNC`, `PERF`, `RET`, `ARG`) with `line-length = 120` and `target-version = "py310"`, and reformatted `aiointercept/core.py` accordingly: PEP 585 `type[X]` over `typing.Type[X]`, string-form `cast("X", ...)` annotations, `contextlib.suppress` instead of `try/except/pass`, and consolidated imports. No behaviour change.
- Bumped the `mypy` dev dependency to `>=2.0.0,<2.1.0`.

### Known limitations

- The narrow combination of an **async callback** *and* a caller loop that is fully blocked (e.g. an async `callback=` inside a Starlette `TestClient` request) still deadlocks: the callback is scheduled onto the caller's loop, which cannot run it while it is blocked. Plain mocks under `TestClient` are unaffected.

## [0.1.2] - 2026-05-12

### Added

- `AiointerceptRequest` is now exported from the top-level `aiointercept` package so users can type-annotate recorded requests without reaching into `aiointercept.core`.

### Fixed

- `clear()` now also resets the internal `_https_hosts` set, so a host previously seen with HTTPS traffic is no longer incorrectly treated as HTTPS after `clear()` is called.
- `exception=` (any truthy value) now correctly registers the target host in `_host_list` before returning, ensuring DNS is redirected to the mock server by design rather than by the fallback path.
- `passthrough_unmatched=True` now proxies unmatched paths for URL-registered hosts (not just pattern-registered ones). Previously, a registered host with an unknown path would close the connection even when `passthrough_unmatched=True`.
- `_host_list` is now a `set` instead of a `list`, preventing duplicate host entries when the same URL is registered multiple times.
- Passing `passthrough_unmatched=True` without `mock_external_urls=True` now raises `ValueError` at construction time instead of being silently ignored.

### Changed

- `mock_external_urls` now defaults to `False`, making it an optional parameter. Callers that omit it get the recommended no-DNS-patching mode.
- Renamed `AiointerceptRequest._captured_body` → `AiointerceptRequest.captured_body` (now public). 

### Internal

- Renamed `AiointercepRequest` → `AiointerceptRequest` (added missing `t`).
- Renamed `AiointerceptRequstKwargs` → `AiointerceptRequestKwargs` (fixed `Requst` → `Request`).
- Replaced the `Exception`-class-as-sentinel pattern with a named `_CloseConnection` sentinel for the "close transport" handler marker.
- Added comments on the 502 fallback responses in `_dispatch` clarifying they only surface if `transport.close()` does not take effect.

## [0.1.1] - 2026-05-04

Initial public release.

### Added

- Real `aiohttp.web` test server — requests travel through an actual HTTP stack instead of being short-circuited in memory.
- Two interception modes controlled by the `mock_external_urls` constructor argument:
  - `False` — server starts on localhost; point your client at `m.server_url` directly. No global state patched.
  - `True` — patches `ThreadedResolver`/`AsyncResolver` at the class level so any `aiohttp` request is redirected, regardless of hostname.
- HTTPS interception (`mock_external_urls=True`): patches `TCPConnector._get_ssl_context` to strip TLS for intercepted hosts and reconstructs the original `https://` URL server-side via an injected `X-Aiointercept-Orig-Scheme` header.
- `aioresponses`-compatible registration API: `m.get/post/put/patch/delete/head/options`, `m.add`, `CallbackResult`.
- Regex pattern matching via compiled `re.Pattern` URLs.
- Sync and async callback support; callbacks receive `url`, `headers`, `query`, and `json`.
- `repeat=True` (unlimited) and `repeat=N` (finite) response queuing; multiple `add()` calls for the same URL queue responses in order.
- `passthrough` — list of hosts to bypass the mock and hit the real network.
- `passthrough_unmatched=True` — forward unregistered requests to the real server instead of raising `ClientConnectionError`.
- `m.requests` — dict keyed by `(METHOD, yarl.URL)` recording every intercepted request, with parsed `headers`, `query`, and `json` in `request.kwargs`.
- `m.clear()` — reset registered handlers and recorded requests without tearing down the server.
- `m.server_url` — base URL of the local test server (available inside the `async with` block).
- Assertion helpers: `assert_called`, `assert_not_called`, `assert_called_once`, `assert_any_call`, `assert_called_with`, `assert_called_once_with`.
- SSL context caching to avoid redundant per-host lookups.
- Decorator usage with optional `param=` to name the injected mock argument.

### Known limitations

- **Bare IP addresses** (`http://1.2.3.4/path`) are not intercepted when `mock_external_urls=True` because DNS patching has no effect on numeric addresses.
- **`exception=`** only closes the connection, surfacing a `ClientConnectionError` on the client. Raising arbitrary exception types is not supported.
- **`timeout=` passthrough** is not supported.
- **`CallbackResult(response_class=)`** is silently ignored.
- request `**kwargs` contains only `headers`, `query`, and `json` — not the full `aiohttp` request kwargs set.
