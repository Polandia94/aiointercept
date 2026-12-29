import asyncio
import difflib
import inspect
import itertools
import json as json_module
import logging
import pprint
import socket
import threading
import typing
import warnings
import weakref
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import wraps
from re import Pattern
from typing import TYPE_CHECKING, Any, Self, TypedDict, cast
from unittest import mock
from urllib.parse import parse_qs, urlencode

import aiohttp
from aiohttp import ClientRequest, ClientResponse, hdrs, web
from aiohttp.abc import ResolveResult
from aiohttp.client_proto import ResponseHandler
from aiohttp.connector import SSLContext, TCPConnector
from aiohttp.helpers import is_ip_address
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict, MultiMapping
from yarl import URL

from .compat import merge_params, normalize_host, normalize_url

if TYPE_CHECKING:
    from types import TracebackType

# Bounds for the diff body. ``ndiff`` is O(n²) in time and memory, so we clip
# both the per-line width (a raw body is a single very long line) and the line
# count *before* diffing to keep failures fast and readable on large values.
_MAX_DIFF_LINE_LEN = 200
_MAX_DIFF_LINES = 60

# Default grace period (seconds) for handlers still running when ``stop()`` is called, e.g. an
# open streaming response. aiohttp applies it twice (wait, cancel, wait again), so ``stop()`` is
# bounded by about twice this value instead of the runner's 60 s default.
_DEFAULT_SHUTDOWN_TIMEOUT = 0.5


def _pformat(value: Any) -> list[str]:
    """Pretty-print *value* into a list of lines for diffing.

    ``bytes`` are decoded best-effort so the diff stays human-readable; other
    objects go through :func:`pprint.pformat` so nested dicts/lists align. Each
    line is clipped to :data:`_MAX_DIFF_LINE_LEN` so a huge single-line body
    can't push :func:`difflib.ndiff` into quadratic blow-up.
    """
    if isinstance(value, bytes):
        text = value.decode(errors="replace")
    elif isinstance(value, str):
        text = value
    else:
        text = pprint.pformat(value, width=88, sort_dicts=True)
    lines = text.splitlines() or [""]
    return [
        line if len(line) <= _MAX_DIFF_LINE_LEN else line[:_MAX_DIFF_LINE_LEN] + " …(line truncated)" for line in lines
    ]


def _oneline(value: Any, limit: int = 120) -> str:
    """Render *value* on a single line for the assertion's summary line."""
    text = " ".join("\n".join(_pformat(value)).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _mismatch(label: str, expected: Any, actual: Any) -> AssertionError:
    """Build the :class:`AssertionError` for a mismatch between *expected* and *actual*.

    The message is a compact ``expected ... got ...`` summary so it reads well in
    pytest's one-line failure list; the detailed :func:`difflib.ndiff` (``-``
    marks expected, ``+`` marks actual, ``?`` points at differing chars) rides
    along as a :pep:`678` note, so ``str(exc)`` stays a single readable line
    while tracebacks and pytest still render the detail underneath it.
    """
    summary = f"{label}: expected {_oneline(expected)}, got {_oneline(actual)}"
    expected_lines = _pformat(expected)
    actual_lines = _pformat(actual)
    clipped = max(len(expected_lines), len(actual_lines)) > _MAX_DIFF_LINES
    diff = difflib.ndiff(expected_lines[:_MAX_DIFF_LINES], actual_lines[:_MAX_DIFF_LINES])
    body = "\n".join(line.rstrip("\n") for line in diff)
    if not body:
        body = "(values render identically; check types)"
    if clipped:
        body += "\n... (diff truncated; values too large to show in full)"
    error = AssertionError(summary)
    error.add_note(body)
    return error


def _header_pairs(obj: Any) -> list[tuple[str, str]]:
    """Return every header as a ``(name, value)`` pair, repeated headers kept apart.

    On aiohttp 3, ``.headers`` is a ``MultiMapping`` that already keeps repeated
    headers separate. aiohttp 4 folds repeated headers into one comma-joined
    entry in ``.headers``, and ``raw_headers`` is the only public source that
    keeps them apart; it is decoded like aiohttp's own parser does (utf-8 with
    surrogateescape).
    """
    headers = obj.headers
    if isinstance(headers, MultiMapping):
        return list(headers.items())
    return [
        (
            k.decode("utf-8", "surrogateescape") if isinstance(k, bytes) else k,
            v.decode("utf-8", "surrogateescape") if isinstance(v, bytes) else v,
        )
        for k, v in obj.raw_headers
    ]


class AiointerceptRequestKwargs(TypedDict):
    headers: Mapping[str, str]
    query: Mapping[str, Sequence[str]]
    json: Any | None
    data: bytes | None


class AiointerceptRequest(web.Request):
    """A subclass of :class:`aiohttp.web.Request` captured by the mock server.

    Instances are the live request objects the test server received, augmented
    with the fields below so callbacks and assertions can inspect the body that
    was already consumed off the wire. They are stored in
    :attr:`aiointercept.requests` and passed to callbacks registered via
    :meth:`aiointercept.add`.

    Attributes:
        captured_body: The raw request body as bytes, read before dispatch, or
            ``None`` when the request carried no body (e.g. a plain GET).
        kwargs: A mapping with the parsed ``headers``, ``query`` (``dict`` of
            key → list of values), ``data`` (raw body or ``None`` if no body),
            and ``json`` (decoded body, or ``None``) — the keyword arguments
            a callback receives.
        canonical_url: The normalized request URL with the original scheme
            restored (e.g. ``https://`` even though the test server received the
            request over plain HTTP). This is the URL passed to callbacks and
            used as the :attr:`aiointercept.requests` key.
    """

    @classmethod
    def upgrade(
        cls,
        request: web.Request,
        captured_body: bytes | None,
        kwargs: "AiointerceptRequestKwargs",
        canonical_url: URL,
    ) -> Self:
        # The data lives in the request's own mapping, aiohttp's supported place for
        # per-request data: setting custom attributes warns in aiohttp's dev mode.
        # The class swap goes through object.__setattr__ for the same reason.
        request[_REQUEST_DATA_KEY] = _RequestData(captured_body, kwargs, canonical_url)
        object.__setattr__(request, "__class__", cls)
        return cast("Self", request)

    @property
    def captured_body(self) -> bytes | None:
        return cast("_RequestData", self[_REQUEST_DATA_KEY]).captured_body

    @property
    def kwargs(self) -> AiointerceptRequestKwargs:
        return cast("_RequestData", self[_REQUEST_DATA_KEY]).kwargs

    @property
    def canonical_url(self) -> URL:
        return cast("_RequestData", self[_REQUEST_DATA_KEY]).canonical_url


@dataclass(frozen=True, slots=True)
class _RequestData:
    captured_body: bytes | None
    kwargs: AiointerceptRequestKwargs
    canonical_url: URL


# aiohttp >= 3.14 warns (NotAppKeyWarning) on plain string keys; 3.13 has no RequestKey.
_REQUEST_DATA_KEY: Any = web.RequestKey("aiointercept", _RequestData) if hasattr(web, "RequestKey") else "aiointercept"


logger = logging.getLogger(__name__)

_PROXY_REQ_DROP = frozenset(("host", "transfer-encoding", "x-aiointercept-orig-scheme"))
_PROXY_RESP_DROP = frozenset(("transfer-encoding",))
# For an encoded body, content-length must be dropped along with content-encoding:
# the proxy reads the body decompressed, so the upstream value (compressed size)
# would truncate the relayed response — aiohttp keeps an explicit Content-Length
# header as-is.
_PROXY_ENCODED_RESP_DROP = _PROXY_RESP_DROP | {"content-encoding", "content-length"}


class _SelfProxyError(Exception):
    """Raised by the bypass connector when a passthrough target resolves to the
    mock server itself; proxying it would loop back into ``_dispatch``."""


# Module-level state for class-level patches shared across concurrent instances.
# Only the first entering instance installs the patches; the last exiting one removes them.
_patch_lock = threading.Lock()
_real_ssl_context: Any = None
_real_resolve_host: Any = None
_real_get: Any = None
_real_connection_lost: Any = None
_active_instances: "list[aiointercept]" = []
# Lock-free snapshot of _active_instances (innermost first), rebuilt on
# install/remove so the per-connection hot paths (_resolution_target,
# _shared_ssl_context) never take _patch_lock.
_active_snapshot: "tuple[aiointercept, ...]" = ()


def _refresh_snapshot() -> None:
    """Rebuild :data:`_active_snapshot`. Callers must hold ``_patch_lock``."""
    global _active_snapshot
    _active_snapshot = tuple(reversed(_active_instances))


def _make_resolve_result(host: str, inst: "aiointercept") -> "ResolveResult":
    return ResolveResult(
        hostname=host,
        host=inst.server_host,
        port=inst.server_port,
        family=socket.AF_INET,
        proto=0,
        flags=0,
    )


def _resolution_target(host: str, port: int | None) -> "aiointercept | None":
    """Return the mock instance whose server should serve ``host``, or ``None``
    if the host should be resolved for real (passthrough, or no active mock)."""
    host = normalize_host(host)
    instances = _active_snapshot

    # An IP address is only mocked by an exact URL on that address and port, never
    # by a pattern: tests commonly talk to real servers on 127.0.0.1 (see #96).
    if is_ip_address(host):
        return next((inst for inst in instances if (host, port) in inst._ip_list), None)

    for inst in instances:
        if host in inst._host_list or (inst._patterns_list and host not in inst._passthrough_hosts):
            return inst

    for inst in instances:
        if host in inst._passthrough_hosts or inst.passthrough_unmatched:
            return None

    # No instance claims this host and none allow passthrough — redirect to the
    # innermost instance's server so the client gets a clear connection error.
    return instances[0] if instances else None


async def _shared_resolve_host(
    connector_self: "TCPConnector",
    host: str,
    port: int,
    traces: Any = None,
) -> "list[ResolveResult]":
    # Single funnel for every connection's name resolution: intercepting here
    # covers ThreadedResolver, AsyncResolver, and any custom resolver, and it
    # sits *before* the connector's DNS cache — so a resolution cached before
    # the mock started can never leak a mocked host to the real network, while
    # passthrough hosts keep normal DNS caching.
    inst = _resolution_target(host, port)
    if inst is not None:
        return [_make_resolve_result(host, inst)]
    return cast("list[ResolveResult]", await _real_resolve_host(connector_self, host, port, traces))


async def _shared_get(connector_self: "TCPConnector", key: Any, traces: Any) -> Any:
    # A pooled keep-alive connection that does not point at the mock's server
    # bypasses DNS resolution entirely, so it would leak past the mock. For an
    # intercepted host, reuse a pooled connection only when it is already
    # connected to that mock's server; otherwise close it so aiohttp opens a
    # fresh connection, which then routes through patched resolution.
    inst = _resolution_target(key.host, key.port)
    if inst is None:
        return await _real_get(connector_self, key, traces)
    conn = await _real_get(connector_self, key, traces)
    if conn is None:
        return None
    transport = conn.transport
    peer = transport.get_extra_info("peername") if transport is not None else None
    if peer is not None and peer[0] == inst.server_host and peer[1] == inst.server_port:
        return conn
    conn.close()
    return None


def _shared_ssl_context(connector_self: "TCPConnector", req: "ClientRequest") -> "SSLContext | None":
    # TLS is stripped exactly when the host is routed to a mock server, so
    # this must agree with _shared_resolve_host (one source of truth).
    if (host := req.url.raw_host) is not None and _resolution_target(host, req.url.port) is not None:
        if req.url.scheme == "https":
            req.headers["X-Aiointercept-Orig-Scheme"] = "https"
        return None

    return cast("SSLContext | None", _real_ssl_context(connector_self, req))


def _shared_connection_lost(protocol_self: "ResponseHandler", exc: BaseException | None) -> None:
    # The mock drops unmatched requests without answering, so the client's error
    # says nothing about the cause. Complete aiohttp's own error in place, before
    # the task waiting on it runs: type, retries and handling stay aiohttp's.
    transport = protocol_self.transport
    _real_connection_lost(protocol_self, exc)
    error = protocol_self.exception()
    if transport is None or not isinstance(error, aiohttp.ServerDisconnectedError):
        return
    server_address = transport.get_extra_info("peername")
    for inst in _active_snapshot:
        if server_address == (inst.server_host, inst.server_port):
            unmatched = inst._unmatched_drops.pop(transport.get_extra_info("sockname"), None)
            if unmatched is not None:
                request_line, diagnosis = unmatched
                error.message = f"Server disconnected: aiointercept has no handler for {request_line}"
                error.args = (error.message,)
                error.add_note(diagnosis)
            return


def _install_patches(inst: "aiointercept") -> None:
    """Register ``inst`` and, on the first active instance, patch host
    resolution, SSL context, connection reuse, and connection loss at the class
    level."""
    global _real_ssl_context, _real_resolve_host, _real_get, _real_connection_lost
    with _patch_lock:
        first = not _active_instances
        _active_instances.append(inst)
        _refresh_snapshot()
        if first:
            _real_ssl_context = TCPConnector._get_ssl_context  # pyright: ignore[reportPrivateUsage]
            _real_resolve_host = TCPConnector._resolve_host  # pyright: ignore[reportPrivateUsage]
            _real_get = TCPConnector._get  # pyright: ignore[reportPrivateUsage]
            _real_connection_lost = ResponseHandler.connection_lost
            TCPConnector._get_ssl_context = _shared_ssl_context  # type: ignore[assignment]
            TCPConnector._resolve_host = _shared_resolve_host  # type: ignore[assignment]
            TCPConnector._get = _shared_get  # type: ignore[assignment]
            ResponseHandler.connection_lost = _shared_connection_lost  # type: ignore[assignment]


def _remove_patches(inst: "aiointercept") -> None:
    """Deregister ``inst`` and, once the last active instance is gone, restore
    the original host resolution, SSL context, connection reuse, and connection
    loss. Idempotent: a no-op if ``inst`` was never registered (e.g. ``start()``
    failed before patching)."""
    global _real_ssl_context, _real_resolve_host, _real_get
    with _patch_lock:
        if inst not in _active_instances:
            return
        _active_instances.remove(inst)
        _refresh_snapshot()
        if not _active_instances:
            TCPConnector._get_ssl_context = _real_ssl_context  # type: ignore[method-assign]
            TCPConnector._resolve_host = _real_resolve_host  # type: ignore[method-assign]
            TCPConnector._get = _real_get  # type: ignore[method-assign]
            # _real_connection_lost stays set: a client loop on another thread may
            # be inside _shared_connection_lost, and must still reach the original.
            ResponseHandler.connection_lost = _real_connection_lost  # type: ignore[method-assign]
            _real_ssl_context = None
            _real_resolve_host = None
            _real_get = None


class CallbackResult:
    """Result object returned by a callback.

    Args:
        method: HTTP method (default GET; not used by the server handler).
        status: HTTP response status code.
        body: Raw response body as str or bytes, or an ``AsyncIterable[bytes]``
            to stream the response chunked (see ``aiointercept.add``).
        content_type: ``Content-Type`` header value. Set to ``None`` when
            *headers* already carries a ``Content-Type`` entry, to avoid
            colliding with it.
        payload: Response body as a dict; serialized to JSON automatically.
        headers: Additional response headers.
        response_class: Ignored (present for aioresponses API compatibility).
        reason: HTTP reason phrase.
    """

    def __init__(
        self,
        method: str = hdrs.METH_GET,
        status: int = 200,
        body: str | bytes | AsyncIterable[bytes] = "",
        content_type: str = "application/json",
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        response_class: type[ClientResponse] | None = None,
        reason: str | None = None,
    ):
        self.method = method
        self.status = status
        self.body = body
        self.payload = payload
        # Drop the default content_type when the caller already supplied a
        # Content-Type header (case-insensitively), to avoid the ValueError
        # aiohttp.web.Response raises when both are set.
        has_content_type_header = headers is not None and any(k.lower() == "content-type" for k in headers)
        self.content_type: str | None = None if has_content_type_header else content_type
        self.headers = headers
        self.response_class = response_class
        self.reason = reason


class _CloseConnection:
    """Sentinel: handler should close the transport, surfacing ClientConnectionError on the client."""


_CLOSE_CONNECTION = _CloseConnection()


def _drop_connection(request: web.Request) -> web.Response:
    """Close the client connection so the client raises ``ClientConnectionError``.

    The returned response never reaches the client: the transport is already
    closed, so aiohttp's writes are discarded and the client sees no bytes at all.
    The 502 status is only visible in the server-side ``aiohttp.access`` log.
    """
    if request.transport:
        request.transport.close()
    return web.Response(status=502)


handler_type = Callable[[web.Request], Awaitable[web.StreamResponse]] | _CloseConnection


class MockResponse:
    """A registered mock handler returned by :meth:`~aiointercept.aiointercept.add`
    and the shorthand methods (:meth:`~aiointercept.aiointercept.get`,
    :meth:`~aiointercept.aiointercept.post`, etc.).

    Attributes:
        call_count: Number of times this mock has been matched and served.
    """

    def __init__(self, handler: handler_type) -> None:
        self._handler = handler
        self.call_count: int = 0
        # True for a repeat=True registration: served forever, never popped from a queue.
        self._repeat = False
        # Position among all registrations: the lowest matching one is served first.
        self._order = 0

    async def __call__(self, request: web.Request) -> web.StreamResponse:
        self.call_count += 1
        if self._handler is _CLOSE_CONNECTION:
            return _drop_connection(request)
        fn = cast("Callable[[web.Request], Awaitable[web.StreamResponse]]", self._handler)
        return await fn(request)


def _passthrough_host(entry: str) -> str:
    """Normalize a host-only passthrough entry."""
    host = ""
    host_only = ":" not in entry or (entry.startswith("[") and entry.endswith("]"))
    if host_only and not any(c in entry for c in "/?#@\\") and not any(c.isspace() for c in entry):
        with suppress(ValueError):
            host = normalize_host(URL(f"//{entry}").raw_host or "")
    if not host:
        raise ValueError(f"passthrough entry {entry!r} must be a host without a port")
    return host


class aiointercept:  # noqa: N801
    """Mock :mod:`aiohttp` requests by routing them through a real test server.

    Starts a real :class:`aiohttp.web.Application` on localhost and directs the
    client's requests to it. In the default mode you point the client at
    :attr:`server_url`; with ``mock_external_urls=True`` the DNS resolver is
    patched at the class level so any aiohttp request to a registered host is
    transparently intercepted. Register responses with :meth:`add` or the
    per-method shortcuts (:meth:`get`, :meth:`post`, ...), then inspect what was
    sent via :attr:`requests` and the ``assert_*`` helpers.

    Use it as an async context manager, as a decorator, or drive the lifecycle
    explicitly with :meth:`start` / :meth:`stop`::

        async with aiointercept() as m:
            m.get(f"{m.server_url}/users", payload=[{"id": 1}])
            async with aiohttp.ClientSession() as session:
                resp = await session.get(f"{m.server_url}/users")

    Attributes:
        server_url: Base URL of the running test server, e.g.
            ``"http://127.0.0.1:54321"``. Set once :meth:`start` has run.
        server_host: Host the test server is bound to.
        server_port: Port the test server is listening on.
        requests: Mapping of ``(METHOD, normalized URL)`` to the list of
            :class:`AiointerceptRequest` objects received, in arrival order.
    """

    def __init__(
        self,
        mock_external_urls: bool = False,
        passthrough: Sequence[str] | None = None,
        passthrough_unmatched: bool = False,
        param: str | None = None,
        server_ssl: "SSLContext | None" = None,
        passthrough_ssl: "SSLContext | None" = None,
        shutdown_timeout: float = _DEFAULT_SHUTDOWN_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        """Create a mock.

        Args:
            mock_external_urls: When ``True``, patch the DNS resolver at the
                process level so requests to any registered host are intercepted,
                even those made by third-party libraries. When ``False``
                (default), only requests sent to :attr:`server_url` are
                intercepted and no global state is modified.
            passthrough: Hosts whose requests bypass the mock and reach the real
                network. Entries must be hosts (``api.example.com`` or
                ``[::1]``), without ports or URLs. Every port and path on
                that host passes through.
                Invalid entries raise :class:`ValueError`. Requires
                ``mock_external_urls=True``.
            passthrough_unmatched: When ``True``, proxy every unmatched request
                to the real network instead of failing it. Requires
                ``mock_external_urls=True``.

                .. warning::
                    Proxied requests carry their original headers — including
                    any ``Authorization`` or ``Cookie`` values — so a typo'd
                    URL in a test can silently send real credentials to the
                    real network.
            param: Keyword-argument name under which the mock is injected when
                the instance is used as a decorator. Defaults to appending it as
                the last positional argument.
            server_ssl: Server-side :class:`ssl.SSLContext`. When given, the mock
                test server serves real TLS and :attr:`server_url` starts with
                ``https://``. Clients must trust the certificate. Only supported
                with ``mock_external_urls=False``.
            passthrough_ssl: Client-side :class:`ssl.SSLContext` used when the
                mock proxies an unmatched request to the real upstream (for a
                private CA or client certificate). That happens for unmatched
                paths on a host that has at least one mocked URL, and for every
                host once a regex pattern is registered. Defaults to normal
                certificate verification. It does not apply to hosts the mock
                never handles (hosts listed in ``passthrough``, or hosts with
                no mocks while no pattern is registered): those connect
                directly with the client's own TLS settings. Requires
                ``passthrough_unmatched=True``.
            shutdown_timeout: Seconds that handlers still running when
                :meth:`stop` is called (an open streaming response, a slow
                callback the client is still waiting on) get to finish. aiohttp
                then cancels them and waits the same time again, so
                :meth:`stop` takes at most about twice this value. Defaults to
                ``0.5``. Passed as is to aiohttp's ``AppRunner``.
        """
        if kwargs:
            warnings.warn(
                "Passing extra parameters to aiointercept via kwargs is deprecated "
                "and will be removed in a future release.",
                DeprecationWarning,
                stacklevel=2,
            )

        if passthrough_unmatched and not mock_external_urls:
            raise ValueError("passthrough_unmatched=True requires mock_external_urls=True")

        if passthrough_ssl is not None and not passthrough_unmatched:
            raise ValueError("passthrough_ssl requires passthrough_unmatched=True")

        if passthrough and not mock_external_urls:
            raise ValueError("passthrough requires mock_external_urls=True")

        if server_ssl is not None and mock_external_urls:
            raise ValueError(
                "server_ssl is only supported with mock_external_urls=False: "
                "with interception enabled, requests are redirected to the mock server as plaintext"
            )

        self._server_ssl = server_ssl
        self._passthrough_ssl = passthrough_ssl
        self._shutdown_timeout = shutdown_timeout
        self._passthrough_urls = passthrough or []
        self._passthrough_hosts: list[str] = []
        self._mock_external_urls = mock_external_urls

        if mock_external_urls:
            for p in self._passthrough_urls:
                self._passthrough_hosts.append(_passthrough_host(p))

        self.param = param
        self.passthrough_unmatched = passthrough_unmatched

        self._host_list: set[str] = set()
        # IP addresses are mocked per port, host names on every port.
        self._ip_list: set[tuple[str, int | None]] = set()
        # Server-side transports whose connection was opened for an https://
        # URL. aiohttp never pools http and https on the same connection, so a
        # per-connection tag tells every later keep-alive request its scheme.
        self._https_transports: weakref.WeakSet[asyncio.BaseTransport] = weakref.WeakSet()
        self._patterns_list: list[Pattern[str]] = []

        # handlers are (path, method) → queue of responses; a repeat=True response
        # is the last entry and is never popped. A consumed queue stays as [].
        self.handlers: dict[tuple[str, str], list[MockResponse]] = {}
        # patterns_handler are (pattern, method) → queue of responses, same rules
        # except that a consumed queue is deleted, so queues here are never empty.
        self.patterns_handler: dict[tuple[Pattern[str], str], list[MockResponse]] = {}
        # add()/clear()/stop() run on the caller's thread, _dispatch on the
        # server thread. Held only around registry reads and writes: never
        # across an await, nor while a handler or callback runs.
        self._handlers_lock = threading.Lock()
        self._registration_order = itertools.count()

        # Unmatched requests whose connection was just dropped, for the client side to
        # report: {client socket address: (request line, diagnosis)}.
        self._unmatched_drops: dict[Any, tuple[str, str]] = {}

        # recorded requests: {(METHOD, URL): [web.Request, ...]}
        self.requests: dict[tuple[str, URL], list[AiointerceptRequest]] = {}
        self.ordered_requests: list[tuple[tuple[str, URL], AiointerceptRequest]] = []

        self.server: TestServer | None = None
        self._server_host: str | None = None
        self._server_port: int | None = None
        self._bypass_session: aiohttp.ClientSession | None = None
        # The intercept server runs on its own daemon thread + event loop so
        # that callers whose loop gets blocked (e.g. Starlette TestClient
        # holding the loop during a sync request) cannot deadlock the server.
        self._server_thread: threading.Thread | None = None
        self._server_loop: asyncio.AbstractEventLoop | None = None
        # The loop the caller entered the context manager on. Async user
        # callbacks are scheduled back onto this loop so they observe the
        # same loop-bound primitives (asyncio.Event, asyncio.Queue, ...) as
        # the rest of the test.
        self._caller_loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    @property
    def server_host(self) -> str:
        """Host the test server is bound to. Raises ``RuntimeError`` before the first start."""
        if self._server_host is None:
            raise RuntimeError("Server not started — use `async with aiointercept() as m:` first.")
        return self._server_host

    @property
    def server_port(self) -> int:
        """Port the test server is listening on. Raises ``RuntimeError`` before the first start."""
        if self._server_port is None:
            raise RuntimeError("Server not started — use `async with aiointercept() as m:` first.")
        return self._server_port

    @property
    def server_url(self) -> str:
        """Base URL of the running test server. Raises ``RuntimeError`` before the first start."""
        scheme = "https" if self._server_ssl is not None else "http"
        return f"{scheme}://{self.server_host}:{self.server_port}"

    async def start(self) -> None:
        """Start the test server and install patches (if any).

        Called automatically by ``__aenter__``. Call it directly from a
        framework's setup hook (e.g. ``asyncSetUp``) when not using the context
        manager. After this returns, :attr:`server_url` is available. Pair every
        ``start()`` with a :meth:`stop`.
        """
        if self._server_thread is not None:
            raise RuntimeError("aiointercept is already started; call stop() before starting it again")
        self._caller_loop = asyncio.get_running_loop()
        self.requests.clear()
        self.ordered_requests.clear()
        await self._start_server_thread()
        assert self._server_loop is not None
        assert self.server is not None

        assert isinstance(self.server.host, str)
        assert isinstance(self.server.port, int)
        self._server_host = self.server.host
        self._server_port = self.server.port

        try:
            if self._mock_external_urls:
                _install_patches(self)
        except BaseException:
            _remove_patches(self)
            await self._stop_server_thread()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: "TracebackType | None",
    ) -> None:
        await self.stop()

    async def stop(self) -> None:
        """Stop the test server and remove any DNS/SSL patches.

        Called automatically by ``__aexit__``. When DNS patching is active, the
        patches are only fully removed once the last concurrently-running
        instance stops.
        """
        try:
            if self._mock_external_urls:
                _remove_patches(self)
        finally:
            await self._stop_server_thread()
            self._caller_loop = None
            with self._handlers_lock:
                self.handlers.clear()
                self.patterns_handler.clear()
            self._host_list.clear()
            self._ip_list.clear()
            self._patterns_list.clear()
            self._unmatched_drops.clear()

    async def _start_server_thread(self) -> None:
        ready = threading.Event()
        startup_error: list[BaseException] = []

        def _run_server_thread() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._server_loop = loop

            async def _start_server() -> None:
                # aiohttp's default 1 MiB cap rejects uploads before the mock handler
                # can respond, even if the real service would accept them.
                app = web.Application(client_max_size=0)
                app.router.add_route("*", "/{tail:.*}", self._dispatch)
                self.server = TestServer(app)
                await self.server.start_server(ssl=self._server_ssl, shutdown_timeout=self._shutdown_timeout)

            try:
                loop.run_until_complete(_start_server())
            except BaseException as e:
                startup_error.append(e)
                ready.set()
                loop.close()
                self._server_loop = None
                return

            # Signal readiness from inside the running loop, so start() cannot return
            # (and stop() cannot run) while loop.is_running() is still False.
            loop.call_soon(ready.set)
            try:
                loop.run_forever()
            finally:
                # Drain anything still scheduled before closing the loop.
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                finally:
                    loop.close()

        self._server_thread = threading.Thread(target=_run_server_thread, name="aiointercept-server", daemon=True)
        self._server_thread.start()
        # ready.wait runs on the caller's loop thread; the server thread sets
        # the event quickly so a brief blocking wait here is acceptable. The
        # timeout keeps a wedged server thread from blocking the caller's loop
        # forever.
        if not ready.wait(timeout=30):  # pragma: no cover - requires a wedged thread
            raise RuntimeError("aiointercept server thread failed to start within 30 seconds")
        if startup_error:
            self._server_thread.join()
            self._server_thread = None
            raise startup_error[0]

    async def _stop_server_thread(self) -> None:
        server_loop = self._server_loop
        # A closed loop (the server thread died) can take no more callbacks; just join.
        if server_loop is not None and not server_loop.is_closed():

            async def _teardown() -> None:
                if self._bypass_session is not None:
                    await self._bypass_session.close()
                    self._bypass_session = None
                if self.server is not None:
                    await self.server.close()
                    self.server = None

            try:
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(_teardown(), server_loop))
            finally:
                server_loop.call_soon_threadsafe(server_loop.stop)

        if self._server_thread is not None:
            self._server_thread.join()
            self._server_thread = None
        self._server_loop = None
        self._bypass_session = None
        self.server = None

    # Decorator support
    def __call__(self, f: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(f)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            async with self as m:
                if self.param:
                    kwargs[self.param] = m
                elif args and hasattr(args[0], f.__name__):
                    args = (args[0], m, *args[1:])
                else:
                    args = (*args, m)
                return await f(*args, **kwargs)

        return wrapper

    def _make_bypass_session(self) -> aiohttp.ClientSession:
        _orig_resolve_host = _real_resolve_host
        _orig_ssl_ctx = _real_ssl_context
        _orig_get = _real_get
        own_address = (self.server_host, self.server_port)

        class _BypassConnector(aiohttp.TCPConnector):
            """Connector wired to the saved originals so proxied requests
            resolve, pool, and encrypt against the real network."""

            async def _resolve_host(self, host: str, port: int, traces: Any = None) -> list[ResolveResult]:
                # The original short-circuits IP literals into a result too, so
                # this sees 127.0.0.1:{port} as well as any name resolving to it.
                results: list[ResolveResult] = await _orig_resolve_host(self, host, port, traces)
                if any((r["host"], r["port"]) == own_address for r in results):
                    raise _SelfProxyError
                return results

            def _get_ssl_context(self, req: ClientRequest) -> SSLContext | None:
                return _orig_ssl_ctx(self, req)  # type: ignore[no-any-return] # pyright: ignore[reportPrivateUsage]

            async def _get(self, key: Any, traces: Any) -> Any:
                return await _orig_get(self, key, traces)

        # DummyCookieJar: the proxy must not accumulate Set-Cookie state across
        # proxied requests — cookie handling belongs to each test's own client.
        return aiohttp.ClientSession(connector=_BypassConnector(), cookie_jar=aiohttp.DummyCookieJar())

    def _diagnose_unmatched(self, method: str, url_str: str) -> str:
        request_line = f"{method} {url_str}"
        if self.handlers.get((url_str, method)) == []:
            return (
                f"aiointercept: no handler for {request_line} — "
                "all registered handlers for this method+url have already been consumed "
                "(finite repeat exhausted)"
            )
        candidates = sorted({f"{m} {u}" for (u, m) in self.handlers})
        close = difflib.get_close_matches(request_line, candidates, n=1, cutoff=0.0) if candidates else []
        if close:
            diff = "\n".join(line.rstrip() for line in difflib.ndiff([request_line], [close[0]]))
            return f"aiointercept: no matching handler — closest registered (diff):\n{diff}"
        if self.patterns_handler:
            patterns = sorted({p.pattern for (p, _) in self.patterns_handler})
            return f"aiointercept: no handler for {request_line} — no exact handlers; registered patterns: {patterns}"
        return f"aiointercept: no handler for {request_line} — no handlers registered."

    async def _dispatch(self, request: web.Request) -> web.StreamResponse:
        client_address = request.transport.get_extra_info("peername") if request.transport is not None else None
        # A non-aiohttp client never collects its entry, and its port can be reused.
        self._unmatched_drops.pop(client_address, None)

        # The scheme header only rides on the first request of each new
        # connection (aiohttp calls the SSL-context hook on connect), so
        # remember it per connection for later keep-alive requests.
        orig_https = request.headers.get("X-Aiointercept-Orig-Scheme") == "https"
        if orig_https and request.transport is not None:
            self._https_transports.add(request.transport)
        # ``None in WeakSet`` is simply False, so a closed transport needs no guard.
        is_https = orig_https or request.transport in self._https_transports or request.secure
        scheme = "https" if is_https else "http"
        url = normalize_url(request.url).with_scheme(scheme)

        req_method = request.method.upper()
        key = (req_method, url)
        captured_body = None
        json = None
        if request.can_read_body:
            captured_body = await request.read()
            with suppress(Exception):
                json = json_module.loads(captured_body) if captured_body else None
        # this kwargs will be removed, should be deprecated in the future
        request_kwargs: AiointerceptRequestKwargs = {
            "headers": request.headers,
            # Use getall so duplicate keys (?a=1&a=2) aren't collapsed to one value.
            "query": {k: request.query.getall(k) for k in dict.fromkeys(request.query)},
            "json": json,
            "data": captured_body,
        }

        aiointercept_request = AiointerceptRequest.upgrade(request, captured_body, request_kwargs, url)
        # Read body eagerly before the handler runs, because aiohttp sets
        # PayloadAccessError on the stream once the response cycle completes.
        self.requests.setdefault(key, []).append(aiointercept_request)
        self.ordered_requests.append((key, aiointercept_request))
        url_str = str(url)
        original_host = request.headers.get("Host", request.url.host)
        with self._handlers_lock:
            # Every queue is in registration order, so comparing the head of each
            # matching queue finds the first registered match overall.
            queue = self.handlers.get((url_str, req_method))
            handler = queue[0] if queue else None
            matched_pattern: Pattern[str] | None = None
            original_url = f"{scheme}://{original_host}{request.path_qs}"
            for (pattern, method), pattern_queue in self.patterns_handler.items():
                head = pattern_queue[0]
                if method != req_method or (handler is not None and handler._order < head._order):
                    continue
                if pattern.match(original_url):
                    queue, handler, matched_pattern = pattern_queue, head, pattern
            if queue and not queue[0]._repeat:
                queue.pop(0)
                if matched_pattern is not None and not queue:
                    del self.patterns_handler[matched_pattern, req_method]

        if handler is None:
            warning_msg: str | None = None
            if self._mock_external_urls and self.passthrough_unmatched:
                real_url = f"{scheme}://{original_host}{request.path_qs}"
                session = self._bypass_session
                if session is None:
                    # Created lazily on first passthrough use. _dispatch runs on
                    # the server loop, which is the loop the session must bind
                    # to, and there is no await between check and assignment.
                    session = self._bypass_session = self._make_bypass_session()
                proxy_resp: web.StreamResponse | None = None
                try:
                    async with session.request(
                        method=request.method,
                        url=real_url,
                        headers=CIMultiDict(
                            (k, v) for k, v in _header_pairs(request) if k.lower() not in _PROXY_REQ_DROP
                        ),
                        data=captured_body or None,
                        # Relay redirects untouched so the *client's* redirect
                        # handling (allow_redirects, history) behaves as it would
                        # against the real network.
                        allow_redirects=False,
                        ssl=self._passthrough_ssl or True,
                    ) as real_resp:
                        # A HEAD response has no body to decompress or truncate.
                        encoded_body = request.method != hdrs.METH_HEAD and hdrs.CONTENT_ENCODING in real_resp.headers
                        resp_drop = _PROXY_ENCODED_RESP_DROP if encoded_body else _PROXY_RESP_DROP
                        # Stream the body through as it arrives, so slow or
                        # endless upstreams (SSE, long polling) reach the client.
                        proxy_resp = web.StreamResponse(
                            status=real_resp.status,
                            reason=real_resp.reason,
                            headers=CIMultiDict(
                                (k, v) for k, v in _header_pairs(real_resp) if k.lower() not in resp_drop
                            ),
                        )
                        await proxy_resp.prepare(request)
                        async for chunk in real_resp.content.iter_any():
                            await proxy_resp.write(chunk)
                        await proxy_resp.write_eof()
                        return proxy_resp
                except _SelfProxyError:
                    warning_msg = (
                        f"aiointercept: no handler for {req_method} {url} — "
                        "the request targeted the mock server itself and was not proxied"
                    )
                except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                    # Upstream transport failure: surface it as a connection
                    # error on the client, like the unmatched path does.
                    logger.warning("aiointercept: passthrough %s %s failed: %r", request.method, real_url, exc)
                    dropped = _drop_connection(request)
                    if proxy_resp is not None and proxy_resp.prepared:
                        # Headers already relayed: the closed connection makes
                        # the client see a truncated body, not a clean end.
                        return proxy_resp
                    return dropped
            if warning_msg is None:
                with self._handlers_lock:
                    warning_msg = self._diagnose_unmatched(req_method, str(url))
            logger.warning(warning_msg)
            if self._mock_external_urls:
                # Before closing: the client may notice the drop immediately.
                self._unmatched_drops[client_address] = (f"{req_method} {url}", warning_msg)
            # this should raise ClientConnectionError on the other side
            return _drop_connection(request)
        assert handler is not None
        return await handler(request)

    def add(
        self,
        url: URL | str | Pattern[str],
        method: str = hdrs.METH_GET,
        status: int = 200,
        body: str | bytes | AsyncIterable[bytes] = b"",
        json: Any = None,
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        repeat: bool | int = False,
        content_type: str | None = None,
        callback: Callable[..., CallbackResult | Awaitable[CallbackResult | None] | None] | None = None,
        reason: str | None = None,
        exception: Exception | bool | None = None,
    ) -> "MockResponse":
        """Register a mock handler for *url* and *method*.

        Args:
            url: Target URL as str, :class:`~yarl.URL`, or compiled
                :class:`re.Pattern`.
            method: HTTP method (case-insensitive, default ``GET``).
            status: Response status code.
            body: Raw response body (str is UTF-8 encoded; default empty bytes).
                An ``AsyncIterable[bytes]`` (e.g. an async generator) is passed
                straight through to :class:`aiohttp.web.Response`, which wraps it
                in an ``AsyncIterablePayload`` and streams the chunks with chunked
                transfer encoding — the client receives each piece as it is
                written. The iterator is drained once: with ``repeat`` only the
                first response carries the body and later ones come back empty,
                so register a fresh iterator per expected request.
            json: Response body as a JSON-serialisable object (overrides *body*).
            payload: Alias for *json*.
            headers: Additional response headers.
            repeat: ``True`` to respond indefinitely; integer N to respond N
                times; ``False`` or ``0`` to respond once (default).
            content_type: Override the ``Content-Type`` response header.
            callback: Callable ``(url, *, headers, query, json, data)`` returning
                a ``CallbackResult`` or ``None`` (sync or async). Accept ``**kwargs``
                to remain compatible with the full callback argument set. Takes
                precedence over *body* / *json* / *status*.
            reason: HTTP reason phrase.
            exception: Any truthy value registers a handler that closes the
                connection, causing :class:`~aiohttp.ClientConnectionError` on the
                client.  Passing a specific exception instance logs a warning;
                pass ``exception=True`` to suppress it.
        """
        if exception and exception is not True:
            logger.warning(
                "aiointercept only raise ClientConnectionError, pass exception=True instead of an specific exception"
            )
        method = method.upper()
        if isinstance(url, str):
            url = URL(url)

        if self.server is None:
            raise RuntimeError("Server not started — use `async with aiointercept() as m:` first.")

        if isinstance(url, Pattern):
            self._patterns_list.append(url)

        if isinstance(url, URL):
            if not (host := url.raw_host):
                raise ValueError(f"Cannot extract host from {url!r}")
            host = normalize_host(host)

            # Map this host → our test server
            if is_ip_address(host):
                self._ip_list.add((host, url.port))
            else:
                self._host_list.add(host)

        if json is not None:
            body = json_module.dumps(json).encode()
        elif payload is not None:
            body = json_module.dumps(payload).encode()
        elif isinstance(body, str):
            body = body.encode()

        resp_headers = dict(headers or {})
        if not content_type and not any(k.lower() == "content-type" for k in resp_headers):
            content_type = "application/json"

        async def handler(request: web.Request) -> web.Response:
            result: Any = None
            _headers: Mapping[str, str] | None
            if callable(callback):
                aiointercept_request = cast("AiointerceptRequest", request)
                cb_kwargs = aiointercept_request.kwargs
                # Use the canonical URL (normalized, original scheme restored)
                # rather than request.url, which is always http:// here because
                # the test server receives the request over plain HTTP.
                cb_url = aiointercept_request.canonical_url
                if inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(
                    getattr(callback, "__call__", None)  # noqa: B004
                ):
                    async_callback = cast("Callable[..., Coroutine[Any, Any, Any]]", callback)
                    # Async callbacks run on the caller's loop so that
                    # loop-bound primitives (asyncio.Event, asyncio.Queue,
                    # asyncio.Lock created by the test) keep working.
                    caller_loop = self._caller_loop
                    if (
                        caller_loop is not None
                        and not caller_loop.is_closed()
                        and caller_loop is not asyncio.get_running_loop()
                    ):
                        result = await asyncio.wrap_future(
                            asyncio.run_coroutine_threadsafe(async_callback(cb_url, **cb_kwargs), caller_loop)
                        )
                    else:
                        result = await async_callback(cb_url, **cb_kwargs)
                else:
                    result = callback(cb_url, **cb_kwargs)
                if result is not None and not isinstance(result, CallbackResult):
                    raise TypeError(
                        f"callback {callback!r} must return a CallbackResult (or None), got {type(result).__name__}"
                    )
            if result is not None:
                _status = result.status
                _body = result.body
                _headers = result.headers or {}
                if result.payload is not None:
                    _body = json_module.dumps(result.payload).encode()
                _content_type = result.content_type
                _reason = result.reason
            else:
                _status = status
                _body = body
                _headers = headers
                _content_type = content_type
                _reason = reason

            # ``_body`` may be bytes/str or an AsyncIterable[bytes]; in the
            # latter case web.Response wraps it in an AsyncIterablePayload and
            # streams it chunked, so we don't special-case streaming here.
            # Send content_type as a plain header: aiohttp's ``content_type=``
            # argument rejects parameters such as ``; charset=utf-8``. An explicit
            # content_type wins over a Content-Type header; copy, never mutate.
            response_headers = CIMultiDict(_headers or {})
            if _content_type:
                response_headers["Content-Type"] = _content_type
            return web.Response(
                status=_status,
                body=_body,
                headers=response_headers,
                reason=_reason,
            )

        raw: handler_type = handler if not exception else _CLOSE_CONNECTION
        mock_response = MockResponse(raw)
        if repeat is True:
            # Served forever. If finite responses are already queued it becomes
            # the tail of that queue; nothing can be queued behind it.
            mock_response._repeat = True
            handlers: list[MockResponse] = [mock_response]
        else:
            if repeat == 0:
                repeat = 1
            if repeat < 1:
                raise ValueError("repeat must be at least 1")
            handlers = [mock_response] * repeat
        if isinstance(url, Pattern):
            with self._handlers_lock:
                mock_response._order = next(self._registration_order)
                if (url, method) in self.patterns_handler:
                    list_pattern_handler = self.patterns_handler[(url, method)]
                    if not list_pattern_handler[-1]._repeat:
                        list_pattern_handler += handlers
                    else:
                        raise ValueError(
                            f"Existing handler for pattern {url} {method} has repeat=True, "
                            "cannot add more handlers to it."
                        )
                else:
                    self.patterns_handler[url, method] = handlers
            return mock_response
        handler_url = str(normalize_url(url))
        with self._handlers_lock:
            mock_response._order = next(self._registration_order)
            if (handler_url, method) in self.handlers:
                handlers_list = self.handlers[(handler_url, method)]
                if not (handlers_list and handlers_list[-1]._repeat):
                    handlers_list += handlers
                else:
                    raise ValueError(
                        f"Existing handler for {handler_url} {method} has repeat=True, cannot add more handlers to it."
                    )
            else:
                self.handlers[handler_url, method] = handlers
        return mock_response

    def get(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock GET handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_GET, **kwargs)

    def post(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock POST handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_POST, **kwargs)

    def put(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock PUT handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_PUT, **kwargs)

    def patch(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock PATCH handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_PATCH, **kwargs)

    def delete(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock DELETE handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_DELETE, **kwargs)

    def head(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock HEAD handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_HEAD, **kwargs)

    def options(self, url: "URL | str | Pattern[str]", **kwargs: Any) -> "MockResponse":
        """Register a mock OPTIONS handler. See :meth:`add` for all keyword arguments."""
        return self.add(url, method=hdrs.METH_OPTIONS, **kwargs)

    def clear(self) -> None:
        """Clear all recorded requests and registered handlers."""
        self.requests.clear()
        self.ordered_requests.clear()
        with self._handlers_lock:
            self.handlers.clear()
            self.patterns_handler.clear()
        self._host_list.clear()
        self._ip_list.clear()
        self._patterns_list.clear()

    def assert_called(self) -> None:
        """Assert that at least one request was made."""
        if not self.requests:
            raise AssertionError("Expected at least one call, got none.")

    def assert_not_called(self) -> None:
        """Assert that no requests were made."""
        if self.requests:
            raise AssertionError(f"Expected no calls, got {len(self.ordered_requests)}")

    def assert_called_once(self) -> None:
        """Assert that exactly one request was made across all URLs."""
        count = len(self.ordered_requests)
        if count != 1:
            raise AssertionError(f"Expected exactly 1 call, got {count}.")

    @property
    def call_count(self) -> int:
        """Total number of requests intercepted across all URLs."""
        return len(self.ordered_requests)

    @property
    def last_request(self) -> "AiointerceptRequest | None":
        """The most recently intercepted request, or ``None`` if no requests have been made."""
        if not self.ordered_requests:
            return None
        return self.ordered_requests[-1][1]

    def _no_calls_message(self, method: str, url: URL) -> str:
        """Build a 'No calls to ...' message, suggesting similar recorded calls."""
        msg = f"No calls to {method.upper()} {url}"
        recorded = [f"{m} {u}" for (m, u) in self.requests]
        if not recorded:
            return f"{msg}\nNo requests were recorded."
        target = f"{method.upper()} {url}"
        similar = difflib.get_close_matches(target, recorded, n=3, cutoff=0)
        heading = "Did you mean one of"
        listing = "\n".join(f"  - {s}" for s in similar)
        return f"{msg}\n{heading}:\n{listing}"

    def assert_any_call(
        self,
        url: URL | str,
        method: str = hdrs.METH_GET,
        params: Mapping[str, str] | None = None,
    ) -> None:
        """Assert that *url* was called at least once with the given *method*."""
        url = normalize_url(merge_params(url, params))
        key = (method.upper(), url)
        if key not in self.requests:
            raise AssertionError(self._no_calls_message(method, url))

    def assert_called_with(
        self,
        url: URL | str,
        method: str = hdrs.METH_GET,
        params: typing.Mapping[str, str] | None = None,
        data: str | bytes | typing.Mapping[str, Any] | None = None,
        json: Any = None,
        headers: typing.Mapping[str, str] | None = None,
        strict_headers: bool = False,
        **kwargs: Any,
    ) -> None:
        """Assert that the most recent call to *url* matched the given arguments.

        Args:
            url: Expected URL (str or :class:`~yarl.URL`).
            method: Expected HTTP method (default ``GET``).
            params: Query string params merged into *url* before lookup.
            data: Expected request body — bytes, str, or a dict (form-encoded via
                ``application/x-www-form-urlencoded``).
            json: Expected request body as a JSON-serialisable object.
            headers: Expected request headers.  By default only the headers listed
                here are checked; auto-added aiohttp headers are ignored.  Set
                *strict_headers* to compare the full header map.
            strict_headers: When ``True``, the complete set of actual request
                headers must match *headers* case-insensitively. Repeated values
                for each name must match in order; use a ``CIMultiDict`` to
                specify them. Use
                :data:`unittest.mock.ANY` as a value to accept any value for a
                specific key (e.g. ``Content-Length``).
            kwargs: Ignored (present for aioresponses API compatibility).
        """
        if kwargs:
            warnings.warn(
                "Passing extra parameters to assert_called_with via kwargs is "
                "deprecated and will be removed in a future release.",
                DeprecationWarning,
                stacklevel=2,
            )
        url = normalize_url(merge_params(url, params))
        key = (method.upper(), url)
        if key not in self.requests:
            raise AssertionError(self._no_calls_message(method, url))
        request: AiointerceptRequest = self.requests[key][-1]
        actual_body = request.captured_body or b""
        if json is not None and json is not mock.ANY:
            # aiohttp sends json= as JSON-encoded bytes with application/json
            actual_body_str = actual_body.decode(errors="replace")
            try:
                actual_json = json_module.loads(actual_body_str)
            except Exception as exc:
                raise _mismatch("Expected JSON body, got non-JSON body", json, actual_body) from exc
            if actual_json != json:
                raise _mismatch("JSON body mismatch", json, actual_json)
        elif data is not None and data is not mock.ANY:
            if not isinstance(data, (str, bytes)):
                actual_ct = request.headers.get("Content-Type", "")
                if actual_ct and "application/x-www-form-urlencoded" not in actual_ct:
                    raise AssertionError(
                        f"data=dict assertion requires Content-Type: "
                        f"application/x-www-form-urlencoded, got {actual_ct!r}. "
                        f"Use json= for JSON bodies."
                    )
                actual_qs = parse_qs(actual_body.decode(errors="replace"))
                expected_qs = parse_qs(urlencode(sorted(data.items())))
                if actual_qs != expected_qs:
                    raise _mismatch("Form-encoded body mismatch", expected_qs, actual_qs)
            else:
                expected_body = data.encode() if isinstance(data, str) else data
                if actual_body != expected_body:
                    raise _mismatch("Body mismatch", expected_body, actual_body)
        if strict_headers and headers is not mock.ANY:
            actual_headers = CIMultiDict(_header_pairs(request))
            actual_headers.popall("X-Aiointercept-Orig-Scheme", None)
            expected_headers = CIMultiDict(headers or {})
            actual_values = {k: actual_headers.getall(k) for k in {name.lower() for name in actual_headers}}
            expected_values = {k: expected_headers.getall(k) for k in {name.lower() for name in expected_headers}}
            if expected_values != actual_values:
                if len(actual_headers) != len(actual_values) or len(expected_headers) != len(expected_values):
                    raise _mismatch("Headers mismatch", list(expected_headers.items()), list(actual_headers.items()))
                raise _mismatch("Headers mismatch", dict(expected_headers), dict(actual_headers))
        elif headers and headers is not mock.ANY:
            actual_headers_proxy = request.headers
            for k, v in headers.items():
                if actual_headers_proxy.get(k) != v:
                    raise AssertionError(f"Header {k!r}: expected {v!r}, got {actual_headers_proxy.get(k)!r}")

    def assert_called_once_with(
        self,
        url: URL | str,
        method: str = hdrs.METH_GET,
        params: typing.Mapping[str, str] | None = None,
        data: str | bytes | typing.Mapping[str, Any] | None = None,
        json: Any = None,
        headers: typing.Mapping[str, str] | None = None,
        strict_headers: bool = False,
        **kwargs: Any,
    ) -> None:
        """Assert that exactly one request was made and it matched the given arguments."""
        self.assert_called_once()
        self.assert_called_with(url, method, params, data, json, headers, strict_headers, **kwargs)
