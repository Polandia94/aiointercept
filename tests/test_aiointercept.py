"""Tests for aiointercept.core targeting ~100% coverage."""

import asyncio
import base64
import concurrent.futures
import functools
import logging
import re
import socket
import ssl
import threading
import time
from io import BytesIO
from random import uniform
from typing import Any
from unittest import mock

import aiohttp
import pytest
from aiohttp import ClientSession, web
from aiohttp.abc import AbstractResolver
from aiohttp.client_exceptions import ClientConnectionError
from aiohttp.client_proto import ResponseHandler
from aiohttp.connector import TCPConnector
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict
from yarl import URL

from aiointercept import CallbackResult, MockResponse, aiointercept
from tests.conftest import GZIP_PAYLOAD, network_retry


def upstream_base(server: TestServer) -> str:
    """Base URL of the local upstream using ``localhost`` so requests go
    through real DNS resolution (and its cache), like an external host."""
    return f"http://localhost:{server.port}"


# ---------------------------------------------------------------------------
# Basic mock_external_urls=True (DNS patched) vs False (direct to server)
# ---------------------------------------------------------------------------


async def test_mock_external_urls_true_basic():
    """DNS is patched so requests to example.com are intercepted and served by the mock."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/hello", status=200, body=b"hi")
        resp = await session.get("http://example.com/hello")
        assert resp.status == 200
        assert await resp.read() == b"hi"


async def test_mock_external_urls_false_uses_server_host_port():
    """Without DNS patching we connect directly to server_host:server_port."""
    async with aiointercept() as m:
        m.add(f"{m.server_url}/api", method="GET", status=201, body=b"direct")
        url = f"http://{m.server_host}:{m.server_port}/api"
        async with ClientSession() as session:
            resp = await session.get(url)
        assert resp.status == 201
        assert await resp.read() == b"direct"


async def test_requests_outside_manager():
    """check requests outside the context manager works"""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/hello", status=200, body=b"hi")
        await session.get("http://example.com/hello")

    m.assert_called_once_with("http://example.com/hello", method="GET")


async def test_explicit_start_stop():
    """start()/stop() drive the lifecycle without the context manager."""
    m = aiointercept()
    await m.start()
    try:
        assert m.server is not None
        m.get(f"{m.server_url}/ping", status=200, body=b"pong")
        async with ClientSession() as session:
            resp = await session.get(f"{m.server_url}/ping")
            assert resp.status == 200
            assert await resp.read() == b"pong"
        m.assert_called_once_with(f"{m.server_url}/ping", method="GET")
    finally:
        await m.stop()

    # stop() tears the server down and clears registered handlers.
    assert m.server is None
    assert m.handlers == {}


def _mock_server_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == "aiointercept-server"}


async def _enter_again(m, how):
    if how == "start":
        await m.start()
    else:
        async with m:
            pass  # pragma: no cover


@pytest.mark.parametrize("mock_external_urls", [False, True])
@pytest.mark.parametrize("second_entry", ["start", "aenter"])
async def test_start_while_running_raises(mock_external_urls, second_entry):
    """A second start()/__aenter__ on a running mock raises and leaks nothing."""
    originals = (TCPConnector._resolve_host, TCPConnector._get_ssl_context, TCPConnector._get)
    threads_before = _mock_server_threads()
    m = aiointercept(mock_external_urls=mock_external_urls)
    await m.start()
    try:
        with pytest.raises(RuntimeError, match="already"):
            await _enter_again(m, second_entry)
        # The running mock is untouched and keeps serving.
        m.get(f"{m.server_url}/ping", status=200, body=b"pong")
        async with ClientSession() as session:
            resp = await session.get(f"{m.server_url}/ping")
            assert await resp.read() == b"pong"
    finally:
        await m.stop()
        await m.stop()  # clean up even if a second start leaked state

    assert _mock_server_threads() - threads_before == set()
    assert (TCPConnector._resolve_host, TCPConnector._get_ssl_context, TCPConnector._get) == originals


def _patches_installed() -> bool:
    """True if any of the class-level connector patches is currently active."""
    from aiointercept import core as ai_core

    return (
        TCPConnector._resolve_host is ai_core._shared_resolve_host  # pyright: ignore[reportPrivateUsage]
        or TCPConnector._get_ssl_context is ai_core._shared_ssl_context  # pyright: ignore[reportPrivateUsage]
        or TCPConnector._get is ai_core._shared_get  # pyright: ignore[reportPrivateUsage]
    )


async def test_patches_removed_when_the_only_instance_stops():
    """Unlike comparing against a value captured at test start (which is
    vacuous if an earlier test leaked the patches), this checks the patches
    really are gone after the last instance stops."""
    assert not _patches_installed()
    async with aiointercept(mock_external_urls=True):
        assert _patches_installed()
    assert not _patches_installed()


@pytest.mark.parametrize("stop_first", ["first", "second"])
async def test_overlapping_instances_share_patches_until_the_last_stops(stop_first):
    """Patches stay installed while any instance is running and are removed
    only when the last one stops, whichever order they stop in."""
    first = aiointercept(mock_external_urls=True)
    second = aiointercept(mock_external_urls=True)
    await first.start()
    await second.start()
    try:
        assert _patches_installed()
        early, late = (first, second) if stop_first == "first" else (second, first)
        await early.stop()
        assert _patches_installed()
        late.get("http://still-mocked.test/ping", status=200, body=b"pong")
        async with ClientSession() as session:
            resp = await session.get("http://still-mocked.test/ping")
            assert await resp.read() == b"pong"
        await late.stop()
        assert not _patches_installed()
    finally:
        await first.stop()
        await second.stop()
    assert not _patches_installed()


# ---------------------------------------------------------------------------
# URL type variants: str, URL, Pattern
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url_input",
    [
        "http://api.test/items",
        URL("http://api.test/items"),
    ],
)
async def test_add_string_and_url_object(url_input: str | URL):
    """Both plain strings and yarl URL objects are accepted as mock targets."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(url_input, method="GET", status=200, body=b"ok")
        resp = await session.get("http://api.test/items")
        assert resp.status == 200


@pytest.mark.parametrize(
    ("registered_host", "request_host"),
    [
        ("api.test.", "api.test."),
        ("api.test.", "api.test"),
        ("api.test", "api.test."),
    ],
)
async def test_trailing_dot_hosts_match_exact_https_urls(registered_host: str, request_host: str) -> None:
    """Trailing dots must not change exact-match host routing or request lookup."""
    registered_url = f"https://{registered_host}/items"
    request_url = f"https://{request_host}/items"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as outer:
        outer.get(registered_url, body=b"outer")
        async with aiointercept(mock_external_urls=True) as inner:
            inner.get("https://other.test/items", body=b"inner")
            response = await session.get(request_url)
            assert response.status == 200
            assert await response.read() == b"outer"
        outer.assert_called_once_with(registered_url)


async def test_add_pattern():
    """A compiled regex pattern matches any URL that satisfies the expression."""
    pattern = re.compile(r"^http://api\.test/items/\d+$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, body=b"item")
        resp = await session.get("http://api.test/items/42")
        assert resp.status == 200
        assert await resp.read() == b"item"


async def test_pattern_no_match_raises():
    """A URL that does not satisfy the registered pattern raises ClientConnectionError."""
    pattern = re.compile(r"^http://api\.test/items/\d+$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://api.test/items/abc")


# ---------------------------------------------------------------------------
# HTTP method shortcuts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "shortcut"),
    [
        ("GET", "get"),
        ("POST", "post"),
        ("PUT", "put"),
        ("PATCH", "patch"),
        ("DELETE", "delete"),
        ("OPTIONS", "options"),
    ],
)
async def test_method_shortcuts(method, shortcut):
    """Each HTTP verb has a convenience shortcut method on the mock object."""
    url = "http://shortcuts.test/path"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        getattr(m, shortcut)(url, status=200)
        resp = await session.request(method, url)
        assert resp.status == 200


# ---------------------------------------------------------------------------
# Response body variants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_body"),
    [
        ({"body": b"bytes"}, b"bytes"),
        ({"body": "string"}, b"string"),
        ({"json": {"a": 1}}, b'{"a": 1}'),
        ({"payload": {"x": 2}}, b'{"x": 2}'),
    ],
)
async def test_response_body_variants(kwargs, expected_body):
    """body (bytes or str), json, and payload are all serialised to the expected bytes."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://body.test/", **kwargs)
        resp = await session.get("http://body.test/")
        assert await resp.read() == expected_body


# ---------------------------------------------------------------------------
# repeat parameter
# ---------------------------------------------------------------------------


async def test_repeat_true_infinite():
    """repeat=True keeps the handler registered indefinitely for any number of calls."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/", status=200, repeat=True)
        for _ in range(5):
            resp = await session.get("http://repeat.test/")
            assert resp.status == 200


async def test_repeat_true_after_finite_serves_finite_first():
    """A repeat=True registered after a finite one is served only once the finite one is consumed."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/retry", status=500)
        m.get("http://repeat.test/retry", status=200, repeat=True)
        statuses = [(await session.get("http://repeat.test/retry")).status for _ in range(3)]
    assert statuses == [500, 200, 200]


async def test_repeat_true_after_two_finite_serves_them_in_order():
    """Several finite responses queued before repeat=True are served in order, then the repeating one."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/retry", status=500)
        m.get("http://repeat.test/retry", status=503)
        m.get("http://repeat.test/retry", status=200, repeat=True)
        statuses = [(await session.get("http://repeat.test/retry")).status for _ in range(4)]
    assert statuses == [500, 503, 200, 200]


async def test_repeat_true_after_finite_then_finite_raises():
    """Nothing can be queued behind a repeating tail: it would never be reached."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/retry", status=500)
        m.get("http://repeat.test/retry", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.get("http://repeat.test/retry", status=201)


async def test_second_repeat_true_raises():
    """A second repeat=True for the same URL and method raises instead of replacing the first."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/retry", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.get("http://repeat.test/retry", status=201, repeat=True)


async def test_repeat_false_once():
    """repeat=False (default) consumes the handler after a single call; subsequent calls raise."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/once", status=200, repeat=False)
        resp = await session.get("http://repeat.test/once")
        assert resp.status == 200
        with pytest.raises(ClientConnectionError):
            await session.get("http://repeat.test/once")


@pytest.mark.parametrize("n", [2, 3])
async def test_repeat_integer(n):
    """repeat=N allows exactly N calls before the handler is exhausted."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/n", status=200, repeat=n)
        for _ in range(n):
            resp = await session.get("http://repeat.test/n")
            assert resp.status == 200
        with pytest.raises(ClientConnectionError):
            await session.get("http://repeat.test/n")


async def test_repeat_zero():
    """repeat=0 is treated identically to repeat=False (respond exactly once)."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://repeat.test/once", status=200, repeat=0)
        resp = await session.get("http://repeat.test/once")
        assert resp.status == 200
        with pytest.raises(ClientConnectionError):
            await session.get("http://repeat.test/once")


async def test_consumed_handler_diagnosis(caplog):
    """Re-requesting an exhausted finite-repeat handler reports it was already consumed."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post("http://repeat.test/once", status=200, repeat=1)
        await session.post("http://repeat.test/once")
        with caplog.at_level(logging.WARNING), pytest.raises(ClientConnectionError):
            await session.post("http://repeat.test/once")
    assert caplog.messages == [
        "aiointercept: no handler for POST http://repeat.test/once — "
        "all registered handlers for this method+url have already been consumed "
        "(finite repeat exhausted)"
    ]


# ---------------------------------------------------------------------------
# Pattern repeat
# ---------------------------------------------------------------------------


async def test_pattern_repeat_true():
    """A pattern handler with repeat=True serves every matching URL without expiring."""
    pattern = re.compile(r"^http://pat\.test/.*$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        for i in range(3):
            resp = await session.get(f"http://pat.test/path{i}")
            assert resp.status == 200


async def test_pattern_repeat_integer():
    """A pattern handler with repeat=2 is consumed after exactly two matching requests."""
    pattern = re.compile(r"^http://pat\.test/path$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, repeat=2)
        resp = await session.get("http://pat.test/path")
        assert resp.status == 200
        resp = await session.get("http://pat.test/path")
        assert resp.status == 200


async def test_pattern_repeat_true_after_finite_serves_finite_first():
    """A pattern registered with repeat=True after finite ones becomes the tail of the queue."""
    pattern = re.compile(r"^http://pat\.test/.*$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=500)
        m.add(pattern, method="GET", status=503)
        m.add(pattern, method="GET", status=200, repeat=True)
        statuses = [(await session.get(f"http://pat.test/path{i}")).status for i in range(4)]
    assert statuses == [500, 503, 200, 200]


async def test_pattern_repeat_true_after_finite_then_finite_raises():
    """Nothing can be queued behind a repeating pattern tail."""
    pattern = re.compile(r"^http://pat\.test/.*$")
    async with aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=500)
        m.add(pattern, method="GET", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.add(pattern, method="GET", status=201)


async def test_pattern_second_repeat_true_raises():
    """A second repeat=True for the same pattern and method raises instead of replacing the first."""
    pattern = re.compile(r"^http://pat\.test/.*$")
    async with aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.add(pattern, method="GET", status=201, repeat=True)


async def test_pattern_repeat_error_mixing_repeat_true_and_list():
    """if you add a repeat int after repeat True, repeat int should raise"""
    pattern = re.compile(r"^http://mix\.test/.*$")
    async with aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.add(pattern, method="GET", status=201, repeat=1)


async def test_url_repeat_error_mixing_repeat_true_and_list():
    """Adding a finite repeat after an infinite repeat=True on the same URL raises ValueError."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://mix.test/path", status=200, repeat=True)
        with pytest.raises(ValueError, match="repeat=True, cannot add more handlers"):
            m.get("http://mix.test/path", status=201, repeat=1)


_ORDER_URL = "http://order.test/p"
_ORDER_PATTERN = re.compile(r"^http://order\.test/")
_ORDER_WIDER_PATTERN = re.compile(r"^http://order\.")


@pytest.mark.parametrize(
    ("registrations", "expected"),
    [
        pytest.param([(_ORDER_PATTERN, 1), (_ORDER_URL, 1)], [0, 1], id="pattern-then-url"),
        pytest.param([(_ORDER_URL, 1), (_ORDER_PATTERN, 1)], [0, 1], id="url-then-pattern"),
        pytest.param([(_ORDER_URL, 1), (_ORDER_PATTERN, 1), (_ORDER_URL, 1)], [0, 1, 2], id="pattern-between-same-url"),
        pytest.param(
            [(_ORDER_PATTERN, 1), (_ORDER_WIDER_PATTERN, 1), (_ORDER_PATTERN, 1)],
            [0, 1, 2],
            id="pattern-between-same-pattern",
        ),
        pytest.param([(_ORDER_PATTERN, 2), (_ORDER_URL, True)], [0, 0, 1, 1], id="finite-pattern-then-repeat-url"),
        pytest.param([(_ORDER_PATTERN, True), (_ORDER_URL, 1)], [0, 0, 0], id="repeat-pattern-shadows-later-url"),
        pytest.param([(_ORDER_URL, True), (_ORDER_PATTERN, 1)], [0, 0, 0], id="repeat-url-shadows-later-pattern"),
        pytest.param(
            [(_ORDER_URL, 1), (_ORDER_PATTERN, 1), (_ORDER_URL, True)], [0, 1, 2, 2], id="repeat-tail-keeps-its-place"
        ),
    ],
)
async def test_first_registered_match_wins(registrations, expected):
    """Exact URLs and patterns matching the same request are served in registration order."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        for index, (url, repeat) in enumerate(registrations):
            m.get(url, body=str(index), repeat=repeat)
        served = [int(await (await session.get(_ORDER_URL)).text()) for _ in expected]
    assert served == expected


class _AddDuringIteration(dict):
    """Pattern registry that runs ``on_iterate`` once, right after the first item is yielded.

    This forces another thread's ``add()`` to land while ``_dispatch`` is
    iterating the registry, instead of hoping a thread switch happens there.
    """

    def __init__(self, source, on_iterate):
        super().__init__(source)
        self._on_iterate = on_iterate

    def items(self):
        iterator = iter(super().items())
        yield next(iterator)
        on_iterate, self._on_iterate = self._on_iterate, lambda: None
        on_iterate()
        yield from iterator


async def test_pattern_add_from_another_thread_during_dispatch():
    """An add() from another thread while _dispatch scans the patterns neither breaks the request nor gets lost."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(re.compile(r"^http://other\.test/.*$"), status=418)
        m.post(re.compile(r"^http://pat\.test/.*$"), status=200)
        late_pattern = re.compile(r"^http://late\.test/.*$")
        adder = threading.Thread(target=lambda: m.post(late_pattern, status=201))

        def add_from_other_thread():
            adder.start()
            # Without synchronisation the add lands at once, mid-iteration. With
            # it, the add waits for the lookup to finish, so do not wait forever.
            adder.join(timeout=0.5)

        m.patterns_handler = _AddDuringIteration(m.patterns_handler, add_from_other_thread)
        resp = await session.post("http://pat.test/path")
        assert resp.status == 200
        adder.join()
        resp = await session.post("http://late.test/path")
        assert resp.status == 201


async def test_sync_callback_can_register_handlers():
    """A sync callback runs on the server thread and may call add() without deadlocking."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:

        def cb(url, **kwargs):
            m.post("http://cbadd.test/next", status=201)
            return CallbackResult(status=200)

        m.post("http://cbadd.test/first", callback=cb)
        resp = await session.post("http://cbadd.test/first")
        assert resp.status == 200
        resp = await session.post("http://cbadd.test/next")
        assert resp.status == 201


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------


async def test_sync_callback():
    """A synchronous callback function is invoked and its CallbackResult is returned."""

    def cb(url, **kwargs):
        return CallbackResult(status=202, body=b"cb-sync")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/", callback=cb)
        resp = await session.get("http://cb.test/")
        assert resp.status == 202
        assert await resp.read() == b"cb-sync"


async def test_async_callback():
    """An async callback coroutine is awaited and its CallbackResult is returned."""

    async def cb(url, **kwargs):
        return CallbackResult(status=203, body=b"cb-async")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/async", callback=cb)
        resp = await session.get("http://cb.test/async")
        assert resp.status == 203


async def test_async_callable_object_callback_runs_on_test_loop():
    """An object with ``async def __call__`` is awaited on the caller's loop."""
    test_loop = asyncio.get_running_loop()
    seen: list[asyncio.AbstractEventLoop] = []

    class AsyncCallable:
        async def __call__(self, url, **kwargs):
            seen.append(asyncio.get_running_loop())
            return CallbackResult(status=200, body=b"cb-object")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/obj", callback=AsyncCallable())
        resp = await session.get("http://cb.test/obj")
        assert resp.status == 200
        assert await resp.read() == b"cb-object"
    assert seen == [test_loop]


async def test_partial_of_async_callback():
    """``functools.partial`` around an async function is awaited."""

    async def cb(prefix, url, **kwargs):
        return CallbackResult(status=200, body=prefix + b"-partial")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/partial", callback=functools.partial(cb, b"x"))
        resp = await session.get("http://cb.test/partial")
        assert resp.status == 200
        assert await resp.read() == b"x-partial"


@pytest.mark.parametrize("is_async", [False, True])
async def test_callback_returning_none_serves_registered_response(is_async):
    """A callback returning None falls back to the registered response (like aioresponses)."""
    calls = []

    def sync_cb(url, **kwargs):
        calls.append(url)

    async def async_cb(url, **kwargs):
        calls.append(url)

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(
            "http://cb.test/none",
            status=201,
            payload={"ok": True},
            headers={"X-Test": "1"},
            reason="Made",
            callback=async_cb if is_async else sync_cb,
        )
        resp = await session.get("http://cb.test/none")
        assert resp.status == 201
        assert resp.reason == "Made"
        assert resp.headers["X-Test"] == "1"
        assert await resp.json() == {"ok": True}
    assert len(calls) == 1


async def test_callback_returning_invalid_value_fails_clearly(caplog):
    """A callback returning something other than CallbackResult/None gives a clear error."""

    def bad_callback(url, **kwargs):
        return "nope"

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/bad", callback=bad_callback)
        resp = await session.get("http://cb.test/bad")
        assert resp.status == 500
    assert "bad_callback" in caplog.text
    assert "must return a CallbackResult" in caplog.text


async def test_callback_with_payload():
    """A callback that returns a payload dict is JSON-serialised in the response body."""

    def cb(url, **kwargs):
        return CallbackResult(status=200, payload={"key": "val"})

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cb.test/payload", callback=cb)
        resp = await session.get("http://cb.test/payload")
        data = await resp.json()
        assert data == {"key": "val"}


# ---------------------------------------------------------------------------
# Passthrough (mock_external_urls=True with specific hosts allowed through)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("passthrough_host", "request_host"),
    [
        ("localhost", "localhost"),
        ("localhost.", "localhost"),
        ("localhost", "localhost."),
    ],
)
async def test_passthrough_host_is_allowed(real_upstream: TestServer, passthrough_host: str, request_host: str) -> None:
    """Passthrough host resolves normally and reaches the (local) real server."""
    upstream_url = URL(f"{upstream_base(real_upstream)}/status/200")
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=[passthrough_host]) as m,
    ):
        m.get("http://example.com/", status=200)
        mocked = await session.get("http://example.com/")
        assert mocked.status == 200
        real = await session.get(upstream_url.with_host(request_host))
        assert real.status == 200
        assert await real.text() == "upstream"


async def test_passthrough_host_with_unrelated_regex(real_upstream: TestServer) -> None:
    """A registered regex must not claim a passthrough host."""
    upstream_url = f"{upstream_base(real_upstream)}/status/200"
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]) as m,
    ):
        m.get(re.compile(r"^http://other\.test/.*$"), status=204)
        real = await session.get(upstream_url)
        assert real.status == 200
        assert await real.text() == "upstream"
        mocked = await session.get("http://other.test/x")
        assert mocked.status == 204


async def test_passthrough_host_beats_matching_regex(real_upstream: TestServer) -> None:
    """Passthrough beats a regex that would match the passthrough host's URL."""
    upstream_url = f"{upstream_base(real_upstream)}/status/200"
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]) as m,
    ):
        m.get(re.compile(r"^http://localhost:.*$"), status=204)
        real = await session.get(upstream_url)
        assert real.status == 200
        assert await real.text() == "upstream"


async def test_exact_url_on_passthrough_host_is_mocked(real_upstream: TestServer) -> None:
    """An exact-URL registration still beats passthrough for that host."""
    base = upstream_base(real_upstream)
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]) as m,
    ):
        m.get(f"{base}/status/200", status=204)
        resp = await session.get(f"{base}/status/200")
        assert resp.status == 204


# ---------------------------------------------------------------------------
# Stale DNS cache: a connector that resolved a host for real before the mock
# started must not reuse that resolution once mocking is active.
# ---------------------------------------------------------------------------


async def test_real_request_then_mock_same_host_ignores_stale_dns(real_upstream: TestServer):
    """A real request leaves a live keep-alive connection (and DNS cache entry)
    for the host; once the mock is active, a request to the same host is served
    by the mock, not reused against the real server."""
    url = f"{upstream_base(real_upstream)}/status/200"
    async with ClientSession() as session:
        # Real request: resolves localhost, caches its address, and leaves a
        # keep-alive connection to the real server in the pool.
        real = await session.get(url)
        assert real.status == 200

        async with aiointercept(mock_external_urls=True) as m:
            m.get(url, status=418)
            mocked = await session.get(url)
            assert mocked.status == 418
            m.assert_called_once()


async def test_registered_host_missing_path_raises():
    """Registered host with an unregistered path raises ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/registered", status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/not-registered")


# ---------------------------------------------------------------------------
# passthrough_unmatched
# ---------------------------------------------------------------------------


async def test_passthrough_unmatched_allows_real_requests(real_upstream: TestServer):
    """Requests without a registered handler pass through to the network."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get("http://example.com/mocked", status=200, body=b"mocked")
        mocked = await session.get("http://example.com/mocked")
        assert mocked.status == 200
        real = await session.get(f"{upstream_base(real_upstream)}/status/201")
        assert real.status == 201


async def test_passthrough_unmatched_false_raises_for_unknown():
    """With passthrough_unmatched=False, any unregistered host raises ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=False) as m:
        m.get("http://example.com/", status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://unregistered.test/foo")


async def test_passthrough_unmatched_with_pattern_proxies_unmatched(real_upstream: TestServer):
    """
    With a pattern registered, DNS redirects ALL hosts to the test server.
    Unmatched requests fall into _dispatch's passthrough branch, whose bypass
    connector uses the original (unpatched) resolution instead of looping back
    to the test server.
    """
    pattern = re.compile(r"^http://pat\.test/specific$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        # Matched: mock response
        resp_mocked = await session.get("http://pat.test/specific")
        assert resp_mocked.status == 200
        # Unmatched: proxied via real DNS to the actual server
        resp_real = await session.get(f"{upstream_base(real_upstream)}/status/201")
        assert resp_real.status == 201


@pytest.mark.parametrize("use_hostname", [False, True], ids=["server_url", "localhost"])
async def test_passthrough_unmatched_does_not_proxy_into_mock_itself(use_hostname: bool, caplog):
    """An unmatched request aimed at the mock server itself must not be proxied
    back into the mock (which recursed until the connection limit and hung).
    It is handled like any other unmatched request: one dispatch, a warning,
    and a prompt ClientConnectionError. POST avoids aiohttp's idempotent retry."""
    timeout = aiohttp.ClientTimeout(total=5)
    async with (
        ClientSession(timeout=timeout) as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m,
    ):
        base = f"http://localhost:{m.server_port}" if use_hostname else m.server_url
        with caplog.at_level(logging.WARNING, logger="aiointercept"), pytest.raises(ClientConnectionError):
            await session.post(f"{base}/typo")
        assert m.call_count == 1
        assert "targeted the mock server itself" in caplog.text


async def test_passthrough_upstream_failure_surfaces_connection_error(caplog):
    """An upstream transport failure while proxying must reach the client as a
    ClientConnectionError (as without the mock), not as an HTTP 500."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    caplog.set_level("WARNING")
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(re.compile(r"^http://never\.test/$"))
        with pytest.raises(ClientConnectionError):
            await session.post(f"http://localhost:{closed_port}/x")
        assert m.call_count == 1
    messages = [r.message for r in caplog.records if r.name == "aiointercept.core"]
    assert len(messages) == 1
    assert "POST" in messages[0]
    assert f"http://localhost:{closed_port}/x" in messages[0]
    assert not [r for r in caplog.records if r.name == "aiohttp.server"]


async def test_pattern_does_not_intercept_bare_ip(real_upstream: TestServer):
    """Regression (#96): DNS patching must not intercept requests to bare IP
    addresses. With a regex pattern registered, a request to a bare IP that no
    pattern matches must reach the real server instead of being redirected to
    the mock (which raised ServerDisconnectedError in 0.1.8)."""
    pattern = re.compile(r"^http://api\.example\.com/endpoint/?(?:\?.*)?$")
    bare_ip_url = f"http://{real_upstream.host}:{real_upstream.port}/status/200"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, payload={"ok": True})
        resp = await session.get(bare_ip_url)
        assert resp.status == 200
        assert await resp.text() == "upstream"


async def test_registered_ip_is_mocked_only_while_registered(real_upstream: TestServer):
    """An exact URL on an IP address is served by the mock, even when a connection to the
    real server is already pooled; clear() and leaving the mock give the address back."""
    url = f"http://{real_upstream.host}:{real_upstream.port}/status/200"
    async with ClientSession() as session:
        assert await (await session.get(url)).text() == "upstream"
        async with aiointercept(mock_external_urls=True) as m:
            m.get(url, body="mocked")
            assert await (await session.get(url)).text() == "mocked"
            m.assert_called_once_with(url)
            with pytest.raises(ClientConnectionError):
                await session.get(f"http://{real_upstream.host}:{real_upstream.port}/status/201")
            m.clear()
            assert await (await session.get(url)).text() == "upstream"
            m.get(url, body="mocked again")
            assert await (await session.get(url)).text() == "mocked again"
        assert await (await session.get(url)).text() == "upstream"


@pytest.mark.parametrize(
    ("registered", "requested"),
    [
        ("https://127.0.0.1:9/x", "https://127.0.0.1:9/x"),
        ("http://127.0.0.1:80/x", "http://127.0.0.1/x"),
        ("https://127.0.0.1/x", "https://127.0.0.1:443/x"),
        ("http://[::1]:9/x", "http://[::1]:9/x"),
        ("http://[0:0:0:0:0:0:0:1]:9/x", "http://[::1]:9/x"),
    ],
)
async def test_registered_ip_url_forms(registered: str, requested: str):
    """https, default ports and IPv6 work for IP addresses as they do for host names."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(registered, body="mocked")
        assert await (await session.get(requested)).text() == "mocked"
        m.assert_called_once_with(registered)


@pytest.mark.parametrize("with_pattern", [False, True])
async def test_registered_ip_does_not_claim_other_ports(real_upstream: TestServer, with_pattern: bool):
    """Mocking one port of an IP address leaves servers on its other ports reachable."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(f"http://{real_upstream.host}:9/status/200", body="mocked")
        if with_pattern:
            m.get(re.compile(r"^http://.*$"), body="pattern")
        resp = await session.get(f"http://{real_upstream.host}:{real_upstream.port}/status/200")
        assert await resp.text() == "upstream"


async def test_registered_ip_passthrough_unmatched(real_upstream: TestServer):
    """With passthrough_unmatched=True, other paths of a mocked IP address reach the real server."""
    base = f"http://{real_upstream.host}:{real_upstream.port}"
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(f"{base}/status/200", body="mocked")
        assert await (await session.get(f"{base}/status/200")).text() == "mocked"
        resp = await session.get(f"{base}/status/201")
        assert (resp.status, await resp.text()) == (201, "upstream")


async def test_registered_ip_nested_mocks():
    """The outer mock still answers for an IP address the inner one does not mock."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as outer:
        outer.get("http://127.0.0.1:9/x", body="outer")
        async with aiointercept(mock_external_urls=True) as inner:
            inner.get("http://127.0.0.1:10/x", body="inner")
            assert await (await session.get("http://127.0.0.1:9/x")).text() == "outer"
            assert await (await session.get("http://127.0.0.1:10/x")).text() == "inner"


# ---------------------------------------------------------------------------
# Failure scenarios
# ---------------------------------------------------------------------------


async def test_no_handler_returns_connection_error():
    """A request to a path with no registered handler raises ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as _m:
        _m.get("http://example.com/", status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/missing")


@pytest.mark.parametrize("use_regex", [False, True])
async def test_unmatched_https_unregistered_host_is_recorded_and_diagnosed(caplog, use_regex):
    """An https request to a host with no handler fails as a connection error (not a TLS
    error), is recorded under its https URL, and is diagnosed."""
    caplog.set_level("WARNING", logger="aiointercept.core")
    url = "https://other.example.org/x"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        if use_regex:
            m.get(re.compile(r"^https://api\.example\.com/.*$"))
        else:
            m.get("https://api.example.com/a")
        with pytest.raises(ClientConnectionError) as exc_info:
            await session.get(url)
        assert not isinstance(exc_info.value, aiohttp.ClientSSLError)
        assert ("GET", URL(url)) in m.requests
        with pytest.raises(AssertionError):
            m.assert_not_called()
    assert any("no handler" in r.message or "no matching handler" in r.message for r in caplog.records)


async def test_exception_parameter_causes_connection_error():
    """exception= registers a handler that closes the connection, raising ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/err", exception=Exception("boom"), status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/err")


async def test_method_mismatch_raises():
    """A POST to a GET-only handler raises ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/meth", status=200)
        with pytest.raises(ClientConnectionError):
            await session.post("http://example.com/meth")


async def test_unmatched_logs_method_mismatch_hint(caplog):
    """When only the method differs, the warning names the registered method."""
    caplog.set_level("WARNING", logger="aiointercept.core")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/meth", status=200)
        with pytest.raises(ClientConnectionError):
            await session.post("http://example.com/meth")
    messages = {r.message for r in caplog.records if r.name == "aiointercept.core"}
    assert len(messages) == 1, messages
    assert messages.pop() == (
        "aiointercept: no matching handler — closest registered (diff):\n"
        "- POST http://example.com/meth\n"
        "? ^^^\n"
        "+ GET http://example.com/meth\n"
        "? ^^"
    )


async def test_unmatched_logs_closest_url_hint(caplog):
    """When only the path differs, the warning names the closest registered URL."""
    caplog.set_level("WARNING", logger="aiointercept.core")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/users", status=200)
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/userss")
    messages = {r.message for r in caplog.records if r.name == "aiointercept.core"}
    assert len(messages) == 1, messages
    (actual,) = messages
    assert actual == (
        "aiointercept: no matching handler — closest registered (diff):\n"
        "- GET http://example.com/userss\n"
        "?                             -\n"
        "+ GET http://example.com/users"
    )


@pytest.mark.parametrize(("method", "attempts"), [("POST", 1), ("GET", 2)])
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_unmatched_client_error_names_request(scheme: str, method: str, attempts: int):
    """The client's ServerDisconnectedError names the unmatched request and carries the
    diagnosis as a note. aiohttp's retry of idempotent methods is unaffected."""
    url = f"{scheme}://example.com/userss"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(f"{scheme}://example.com/users", method=method)
        with pytest.raises(aiohttp.ServerDisconnectedError) as exc_info:
            await session.request(method, url)
        assert m.call_count == attempts
    assert str(exc_info.value) == f"Server disconnected: aiointercept has no handler for {method} {url}"
    assert exc_info.value.message == str(exc_info.value)
    (note,) = exc_info.value.__notes__
    assert "closest registered" in note
    assert f"+ {method} {scheme}://example.com/users" in note


async def test_unmatched_client_error_on_kept_alive_connection_reports_exhausted_repeat():
    """The diagnosis also reaches a request sent on a reused connection."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post("http://example.com/once")
        await (await session.post("http://example.com/once")).read()
        with pytest.raises(
            aiohttp.ServerDisconnectedError, match=r"no handler for POST http://example\.com/once"
        ) as exc:
            await session.post("http://example.com/once")
    assert "finite repeat exhausted" in exc.value.__notes__[0]


async def test_unmatched_client_error_websocket():
    """A websocket handshake that matches nothing gets the same descriptive error."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True):
        with pytest.raises(aiohttp.ServerDisconnectedError, match=r"no handler for GET http://example\.com/ws"):
            await session.ws_connect("ws://example.com/ws")


async def test_unmatched_client_error_nested_and_concurrent():
    """Each error describes its own request, whichever nested instance received it."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as outer:
        outer.get("http://outer.test/known")

        async def message(url: str) -> str:
            with pytest.raises(aiohttp.ServerDisconnectedError) as exc_info:
                await session.post(url)
            return str(exc_info.value)

        async with aiointercept(mock_external_urls=True) as inner:
            inner.get("http://inner.test/known")
            urls = [f"http://{host}.test/{i}" for i in range(10) for host in ("outer", "inner")]
            messages = await asyncio.gather(*(message(url) for url in urls))
            assert (outer.call_count, inner.call_count) == (10, 10)
        assert [m.rsplit(" ", 1)[1] for m in messages] == urls
        assert (await message("http://outer.test/after")).endswith("POST http://outer.test/after")


@pytest.mark.parametrize("scenario", ["exception_handler", "upstream_failure"])
async def test_deliberate_disconnect_keeps_plain_client_error(scenario: str):
    """Only unmatched requests are described: other dropped connections keep aiohttp's error."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=scenario == "upstream_failure") as m,
    ):
        m.post(f"http://localhost:{closed_port}/boom", exception=True)
        path = "boom" if scenario == "exception_handler" else "other"
        with pytest.raises(aiohttp.ServerDisconnectedError) as exc_info:
            await session.post(f"http://localhost:{closed_port}/{path}")
    assert str(exc_info.value) == "Server disconnected"
    assert not hasattr(exc_info.value, "__notes__")


async def test_server_url_mode_does_not_patch_client_errors():
    """mock_external_urls=False touches no global state, so the client error stays aiohttp's own;
    with mock_external_urls=True the patch is gone after the last instance stops."""
    original = ResponseHandler.connection_lost
    async with ClientSession() as session, aiointercept() as m:
        assert ResponseHandler.connection_lost is original
        with pytest.raises(aiohttp.ServerDisconnectedError) as exc_info:
            await session.post(f"{m.server_url}/missing")
    assert str(exc_info.value) == "Server disconnected"
    async with aiointercept(mock_external_urls=True):
        async with aiointercept(mock_external_urls=True):
            pass
        assert ResponseHandler.connection_lost is not original
    assert ResponseHandler.connection_lost is original


async def test_add_without_server_raises():
    """Calling add() before entering the context manager (no server) raises RuntimeError."""
    m = aiointercept(mock_external_urls=True)
    with pytest.raises(RuntimeError, match="Server not started"):
        m.add("http://example.com/", method="GET", status=200)


@pytest.mark.parametrize("attr", ["server_url", "server_host", "server_port"])
async def test_server_attrs_before_start_raise_runtime_error(attr):
    """Reading server_url/server_host/server_port before start() raises a clear RuntimeError."""
    m = aiointercept()
    with pytest.raises(RuntimeError, match="Server not started"):
        getattr(m, attr)


async def test_server_attrs_after_start_and_stop():
    """The server attributes are set while running and keep their last values after stop()."""
    async with aiointercept() as m:
        host, port, url = m.server_host, m.server_port, m.server_url
        assert isinstance(host, str)
        assert isinstance(port, int)
        assert url == f"http://{host}:{port}"
    assert (m.server_host, m.server_port, m.server_url) == (host, port, url)


async def test_add_url_without_host_raises():
    """A URL with no extractable host raises ValueError."""
    async with aiointercept() as m:
        with pytest.raises(ValueError, match="Cannot extract host"):
            m.add("/relative/path", status=200)


# ---------------------------------------------------------------------------
# Assert helpers
# ---------------------------------------------------------------------------


async def test_assert_called_and_not_called():
    """assert_called() and assert_not_called() reflect whether any request was made."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/assert", status=200)
        m.assert_not_called()
        await session.get("http://example.com/assert")
        m.assert_called()
        with pytest.raises(AssertionError):
            m.assert_not_called()


async def test_assert_called_once():
    """assert_called_once() passes after exactly one request and fails after a second."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/once", status=200, repeat=True)
        await session.get("http://example.com/once")
        m.assert_called_once()
        await session.get("http://example.com/once")
        with pytest.raises(AssertionError):
            m.assert_called_once()


async def test_assert_called_never_raises():
    """assert_called() raises AssertionError when no requests have been made."""
    async with aiointercept(mock_external_urls=True) as m:
        with pytest.raises(AssertionError):
            m.assert_called()


async def test_assert_any_call():
    """assert_any_call() passes for a URL that was requested and fails for one that was not."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/any", status=200)
        await session.get("http://example.com/any")
        m.assert_any_call("http://example.com/any")
        with pytest.raises(AssertionError):
            m.assert_any_call("http://example.com/other")


async def test_assert_called_with_json():
    """assert_called_with() matches the JSON body sent in the request."""
    url = "http://example.com/json"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, json={"x": 1})
        m.assert_called_with(url, method="POST", json={"x": 1})
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, method="POST", json={"x": 2})
    assert str(exc_info.value) == "JSON body mismatch: expected {'x': 2}, got {'x': 1}"
    assert exc_info.value.__notes__ == ["- {'x': 2}\n?       ^\n+ {'x': 1}\n?       ^"]


async def test_assert_called_with_data_bytes():
    """assert_called_with() matches raw bytes sent as the request body."""
    url = "http://example.com/data"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data=b"rawbytes")
        m.assert_called_with(url, method="POST", data=b"rawbytes")
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, method="POST", data=b"otherbytes")
    assert str(exc_info.value) == "Body mismatch: expected otherbytes, got rawbytes"
    assert exc_info.value.__notes__ == ["- otherbytes\n+ rawbytes"]


async def test_assert_called_with_huge_body_diff_is_bounded():
    """A mismatch between very large bodies stays fast and the message bounded.

    A raw body is a single very long line, which would otherwise push
    ``difflib.ndiff`` into quadratic blow-up; the diff body must be clipped.
    """
    url = "http://example.com/huge"
    sent = ("a" * 5000).encode()
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data=sent)
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, method="POST", data=("b" * 5000).encode())
    summary = str(exc_info.value)
    (note,) = exc_info.value.__notes__
    # Summary line is capped, and the per-line clip marker keeps the note short.
    assert summary.startswith("Body mismatch: expected ")
    assert "…(line truncated)" in note
    assert len(summary) + len(note) < 2000


async def test_assert_called_with_data_string():
    """assert_called_with() matches a plain string sent as the request body."""
    url = "http://example.com/strdata"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data="hello")
        m.assert_called_with(url, method="POST", data="hello")


async def test_assert_called_with_data_dict():
    """assert_called_with() matches a form-encoded dict sent as the request body."""
    url = "http://example.com/formdata"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data={"field": "value"})
        m.assert_called_with(url, method="POST", data={"field": "value"})
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, method="POST", data={"field": "other"})
    assert str(exc_info.value) == (
        "Form-encoded body mismatch: expected {'field': ['other']}, got {'field': ['value']}"
    )
    assert exc_info.value.__notes__ == [
        "- {'field': ['other']}\n?             ^^^ -\n+ {'field': ['value']}\n?             ^^^^"
    ]


async def test_assert_called_with_headers():
    """assert_called_with() matches specific request headers and fails on wrong values."""
    url = "http://example.com/headers"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url, headers={"X-Custom": "yes"})
        m.assert_called_with(url, headers={"X-Custom": "yes"})
        with pytest.raises(AssertionError):
            m.assert_called_with(url, headers={"X-Custom": "no"})


async def test_assert_called_once_with():
    """assert_called_once_with() passes when the URL was called exactly once."""
    url = "http://example.com/oncewith"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)
        m.assert_called_once_with(url)


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete", "head", "options"])
async def test_method_shortcuts_forward_kwargs(method):
    """Every method shortcut forwards status, body and headers to add()."""
    url = "http://example.com/shortcut"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        getattr(m, method)(url, status=418, body="teapot", headers={"X-Reply": "yes"})
        async with session.request(method.upper(), url) as resp:
            body = await resp.read()
    assert resp.status == 418
    assert resp.headers["X-Reply"] == "yes"
    assert body == (b"" if method == "head" else b"teapot")


async def test_assert_called_with_params_match_and_merge():
    """assert_called_with() merges params into the URL query before lookup."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(re.compile(r"http://example\.com/p.*"), status=200)
        await session.get("http://example.com/p?a=1&b=2")
        m.assert_called_with("http://example.com/p", params={"a": "1", "b": "2"})
        m.assert_called_with("http://example.com/p?a=1", params={"b": "2"})


async def test_assert_called_with_params_mismatch():
    """assert_called_with() fails when params do not match the query actually sent."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(re.compile(r"http://example\.com/p.*"), status=200)
        await session.get("http://example.com/p?a=1")
        with pytest.raises(AssertionError):
            m.assert_called_with("http://example.com/p", params={"a": "2"})


async def test_assert_called_once_with_forwards_arguments():
    """assert_called_once_with() forwards params, json and headers, and fails on mismatches."""
    url = "http://example.com/once?a=1"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(re.compile(r"http://example\.com/once.*"), status=200)
        await session.post(url, json={"x": 1}, headers={"X-Custom": "yes"})
        base = "http://example.com/once"
        m.assert_called_once_with(base, "POST", params={"a": "1"}, json={"x": 1}, headers={"X-Custom": "yes"})
        with pytest.raises(AssertionError):
            m.assert_called_once_with(base, "POST", params={"a": "2"}, json={"x": 1})
        with pytest.raises(AssertionError, match="JSON body mismatch"):
            m.assert_called_once_with(base, "POST", params={"a": "1"}, json={"x": 2})
        with pytest.raises(AssertionError, match="X-Custom"):
            m.assert_called_once_with(base, "POST", params={"a": "1"}, headers={"X-Custom": "no"})
        with pytest.raises(AssertionError, match="Headers mismatch"):
            m.assert_called_once_with(base, "POST", params={"a": "1"}, headers={"X-Custom": "yes"}, strict_headers=True)


async def test_assert_called_once_with_forwards_data_and_kwargs():
    """assert_called_once_with() forwards data and extra kwargs to assert_called_with()."""
    url = "http://example.com/oncedata"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data=b"raw")
        m.assert_called_once_with(url, "POST", data=b"raw")
        with pytest.raises(AssertionError, match="Body mismatch"):
            m.assert_called_once_with(url, "POST", data=b"other")
        with pytest.warns(DeprecationWarning, match="Passing extra parameters to assert_called_with"):
            m.assert_called_once_with(url, "POST", unknown=1)


async def test_assert_called_with_wrong_url():
    """assert_called_with() raises AssertionError when the URL does not match what was called."""
    url = "http://example.com/x"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with("http://example.com/y")
    assert str(exc_info.value) == (
        "No calls to GET http://example.com/y\nDid you mean one of:\n  - GET http://example.com/x"
    )


async def test_assert_called_with_headers_any():
    """assert_called_with() matches specific request headers and fails on wrong values."""
    url = "http://example.com/headers"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url, headers={"X-Custom": "yes"})
        m.assert_called_with(url, headers=mock.ANY, data=mock.ANY)
        m.assert_called_with(url, headers=mock.ANY, json=mock.ANY)


async def test_no_calls_message_when_nothing_recorded():
    """assert_any_call with no recorded requests reports that explicitly."""
    async with aiointercept(mock_external_urls=True) as m:
        with pytest.raises(AssertionError) as exc_info:
            m.assert_any_call("http://example.com/missing")
    assert str(exc_info.value) == ("No calls to GET http://example.com/missing\nNo requests were recorded.")


async def test_no_calls_message_suggests_recorded_calls():
    """The message suggests recorded calls even when none is a close match."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/alpha", status=200)
        await session.get("http://example.com/alpha")
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with("http://totally-different.test/zzzzzzzz")
    assert str(exc_info.value) == (
        "No calls to GET http://totally-different.test/zzzzzzzz\nDid you mean one of:\n  - GET http://example.com/alpha"
    )


# ---------------------------------------------------------------------------
# clear()
# ---------------------------------------------------------------------------


async def test_clear_resets_state():
    """clear() empties all recorded requests and registered handlers."""
    url = "http://example.com/clear"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)
        m.assert_called()
        m.clear()
        m.assert_not_called()
        assert len(m.handlers) == 0


async def test_clear_allows_reregistering():
    """After clear(), new handlers can be registered and matched independently."""
    url = "http://example.com/clear-reuse"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        resp = await session.get(url)
        assert resp.status == 200

        m.clear()

        m.get(url, status=201)
        resp = await session.get(url)
        assert resp.status == 201
        m.assert_called_once()


# ---------------------------------------------------------------------------
# Decorator usage
# ---------------------------------------------------------------------------


async def test_decorator_usage():
    """aiointercept can be used as a decorator; the mock is injected as the first argument."""
    url = "http://example.com/dec"
    session = ClientSession()

    @aiointercept(mock_external_urls=True)
    async def inner(m):
        m.get(url, status=200)
        resp = await session.get(url)
        assert resp.status == 200

    await inner()
    await session.close()


async def test_decorator_with_param():
    """The param= option renames the injected mock argument in the decorated function."""
    url = "http://example.com/param"
    session = ClientSession()

    @aiointercept(mock_external_urls=True, param="mock")
    async def inner(mock):
        mock.get(url, status=204)
        resp = await session.get(url)
        assert resp.status == 204

    await inner()
    await session.close()


# ---------------------------------------------------------------------------
# kwargs deprecation warning
# ---------------------------------------------------------------------------


async def test_extra_kwargs_deprecation_warning():
    """Unknown keyword arguments trigger a DeprecationWarning at construction time."""
    with pytest.warns(DeprecationWarning, match="Passing extra parameters to aiointercept"):
        m = aiointercept(mock_external_urls=True, unknown_param="foo")
    async with m:
        pass


# ---------------------------------------------------------------------------
# Multiple queued responses
# ---------------------------------------------------------------------------


async def test_multiple_queued_responses():
    """Multiple add() calls for the same URL queue responses returned in FIFO order."""
    url = "http://example.com/queue"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        m.get(url, status=201)
        m.get(url, status=202)
        statuses = [(await session.get(url)).status for _ in range(3)]
        assert statuses == [200, 201, 202]


# ---------------------------------------------------------------------------
# requests dict is populated
# ---------------------------------------------------------------------------


async def test_requests_dict_populated():
    """Every intercepted request is recorded in m.requests keyed by (method, URL)."""
    url = "http://example.com/req"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200, repeat=True)
        await session.get(url)
        await session.get(url)
        key = ("GET", URL(url))
        assert key in m.requests
        assert len(m.requests[key]) == 2


async def test_aborted_upload_is_not_recorded():
    """A client that disconnects mid-body leaves no empty entry behind in m.requests."""
    async with aiointercept() as m:
        sock = socket.create_connection((m.server_host, m.server_port), timeout=2)
        try:
            head = f"POST /upload HTTP/1.1\r\nHost: {m.server_host}:{m.server_port}\r\nContent-Length: 1000\r\n\r\n"
            sock.sendall(head.encode() + b"abc")
        finally:
            sock.close()
        # The server runs on its own thread: poll briefly for it to notice the disconnect.
        for _ in range(20):
            if m.requests:
                break
            await asyncio.sleep(0.05)
        assert m.requests == {}
        assert m.ordered_requests == []
        m.assert_not_called()


# ---------------------------------------------------------------------------
# HEAD method
# ---------------------------------------------------------------------------


async def test_head_method():
    """The head() shortcut registers a handler for HTTP HEAD requests."""
    url = "http://example.com/head"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.head(url, status=200)
        resp = await session.head(url)
        assert resp.status == 200


# ---------------------------------------------------------------------------
# Params in URL
# ---------------------------------------------------------------------------


async def test_url_with_query_params():
    """Query string parameters in the registered URL are matched correctly."""
    url = "http://queryparams.test/search?q=test&page=1"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        resp = await session.get(url)
        assert resp.status == 200
        m.assert_called_with(url)


async def test_encoded_slash_in_path_is_not_conflated_with_slash():
    """A registered %2F path segment is kept intact and does not match a real slash."""
    seen: list[str] = []

    def cb(url, **kwargs):
        seen.append(str(url))
        return CallbackResult(status=200, body=b"ok")

    encoded = "http://example.com/projects/group%2Fproj"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(encoded, callback=cb, repeat=True)
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/projects/group/proj")
        assert seen == []
        resp = await session.get(URL(encoded, encoded=True))
        assert resp.status == 200
        assert seen == [encoded]
        m.assert_called_with(encoded)


# ---------------------------------------------------------------------------
# assert_any_call with params kwarg
# ---------------------------------------------------------------------------


async def test_assert_any_call_with_params():
    """assert_any_call() accepts a params dict and matches it against the query string."""
    url = "http://anycallparams.test/items"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url + "?key=val", status=200)
        await session.get(url, params={"key": "val"})
        m.assert_any_call(url, params={"key": "val"})


async def test_url_with_different_query_param():
    """Registering ?page=1 (repeat=True) must not serve a request to ?page=2."""
    url = "http://queryparams.test/search?q=test&page=1"
    diff_url = "http://queryparams.test/search?q=test&page=2"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200, repeat=True)
        resp = await session.get(url)
        assert resp.status == 200
        m.assert_called_with(url)
        with pytest.raises(ClientConnectionError):
            await session.get(diff_url)


# ---------------------------------------------------------------------------
# passthrough entries are validated and reduced to their host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "host"),
    [
        ("real.example.com", "real.example.com"),
        ("real.example.com.", "real.example.com"),
        ("[::1]", "::1"),
    ],
)
def test_passthrough_entry_reduced_to_host(entry: str, host: str) -> None:
    m = aiointercept(mock_external_urls=True, passthrough=[entry])
    assert m._passthrough_hosts == [host]


@pytest.mark.parametrize(
    "entry",
    [
        "not-a-valid-url:::",
        "",
        ".",
        "http://",
        "https://example.com",
        "https://example.com/path",
        "http://[::1]:8080/x",
        "example.com/path",
        "example.com:8080/path",
        "example.com/",
        "example.com?query",
        "example.com#fragment",
        "user@example.com",
        "example.com:80",
        "example.com:8080",
        "[::1]:80",
        "[::1]:8080",
        "example.com:",
        "example.com:abc",
        "example.com:65536",
        "example.com\\path",
        "example .com",
    ],
)
def test_passthrough_unparseable_entry_raises(entry: str) -> None:
    with pytest.raises(ValueError, match="passthrough") as exc:
        aiointercept(mock_external_urls=True, passthrough=[entry])
    assert repr(entry) in str(exc.value)


def test_passthrough_requires_mock_external_urls() -> None:
    with pytest.raises(ValueError, match="mock_external_urls"):
        aiointercept(passthrough=["example.com"])


async def test_passthrough_host_allows_all_ports_and_paths(real_upstream: TestServer) -> None:
    """A host entry allows requests on different ports and paths."""

    async def other_handler(request: web.Request) -> web.Response:
        return web.Response(text="other")

    app = web.Application()
    app.router.add_get("/other", other_handler)
    async with (
        TestServer(app) as second_upstream,
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]),
    ):
        assert real_upstream.port != second_upstream.port
        real = await session.get(f"{upstream_base(real_upstream)}/status/200")
        assert await real.text() == "upstream"
        other = await session.get(f"{upstream_base(second_upstream)}/other")
        assert await other.text() == "other"


# ---------------------------------------------------------------------------
# Custom resolvers are intercepted too (resolution is funneled through
# TCPConnector._resolve_host, not the resolver classes)
# ---------------------------------------------------------------------------


async def test_custom_resolver_intercepted():
    """A user-supplied resolver must not bypass interception: for a mocked
    host, resolution short-circuits before the resolver is ever consulted."""

    class ExplodingResolver(AbstractResolver):
        async def resolve(self, host, port=0, family=socket.AF_INET):
            raise AssertionError("custom resolver must not be consulted for mocked hosts")

        async def close(self):
            pass

    connector = aiohttp.TCPConnector(resolver=ExplodingResolver())
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://custom-resolver.test/", status=200, body=b"ok")
        async with ClientSession(connector=connector) as session:
            resp = await session.get("http://custom-resolver.test/")
            assert resp.status == 200
            assert await resp.read() == b"ok"


# ---------------------------------------------------------------------------
# Decorator on a class method
# ---------------------------------------------------------------------------


async def test_decorator_on_class_method():
    """aiointercept decorator works correctly when applied to an instance method."""
    url = "http://classmethod.test/endpoint"
    session = ClientSession()

    class MyTest:
        @aiointercept(mock_external_urls=True)
        async def run(self, m):
            m.get(url, status=200)
            resp = await session.get(url)
            assert resp.status == 200

    await MyTest().run()
    await session.close()


# ---------------------------------------------------------------------------
# Extending an existing list of pattern handlers
# ---------------------------------------------------------------------------


async def test_pattern_handler_list_extended():
    """Adding a second pattern handler to an existing list accumulates them."""
    pattern = re.compile(r"^http://extpat\.test/p$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200, repeat=1)
        m.add(pattern, method="GET", status=201, repeat=1)
        r1 = await session.get("http://extpat.test/p")
        r2 = await session.get("http://extpat.test/p")
        assert r1.status == 200
        assert r2.status == 201


# ---------------------------------------------------------------------------
# Redirect following
# ---------------------------------------------------------------------------


async def test_redirect_followed():
    """A 307 response with a Location header causes aiohttp to follow the redirect."""
    base = "http://redirect.test"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(f"{base}/start", status=307, headers={"Location": f"{base}/end"})
        m.get(f"{base}/end", status=200, body=b"final")
        resp = await session.get(f"{base}/start", allow_redirects=True)
        assert resp.status == 200
        assert await resp.read() == b"final"
        assert len(resp.history) == 1


async def test_redirect_http_to_https_same_host():
    """An http:// -> https:// redirect on one host serves the 301 first: the
    plain-HTTP request must not be treated as HTTPS just because the host also
    has an https:// handler."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        first = m.get("http://example.com/", status=301, headers={"Location": "https://example.com/"})
        second = m.get("https://example.com/", body=b"secure")
        resp = await session.get("http://example.com/")
        assert resp.status == 200
        assert await resp.read() == b"secure"
        assert len(resp.history) == 1
        assert first.call_count == 1
        assert second.call_count == 1
        assert ("GET", URL("http://example.com/")) in m.requests
        assert ("GET", URL("https://example.com/")) in m.requests


async def test_redirect_missing_mock_raises():
    """A redirect whose Location is not mocked raises ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(
            "http://redirect.test/only",
            status=307,
            headers={"Location": "http://redirect.test/missing"},
        )
        with pytest.raises(ClientConnectionError):
            await session.get("http://redirect.test/only", allow_redirects=True)


# ---------------------------------------------------------------------------
# raise_for_status variants
# ---------------------------------------------------------------------------


async def test_raise_for_status_on_response():
    """Calling raise_for_status() on a 4xx response raises ClientResponseError."""
    from aiohttp.client_exceptions import ClientResponseError

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/bad", status=400)
        resp = await session.get("http://example.com/bad")
        with pytest.raises(ClientResponseError):
            resp.raise_for_status()


async def test_raise_for_status_session_level():
    """A session with raise_for_status=True automatically raises on 4xx."""
    from aiohttp.client_exceptions import ClientResponseError

    async with ClientSession(raise_for_status=True) as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/err", status=500)
        with pytest.raises(ClientResponseError):
            await session.get("http://example.com/err")


# ---------------------------------------------------------------------------
# HTTPS scenarios
# ---------------------------------------------------------------------------


async def test_mock_https_url():
    """An https:// URL can be registered and mocked; no real TLS is used."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.patch("https://secure.test/data", status=200, body=b"secret")
        resp = await session.patch("https://secure.test/data")
        assert resp.status == 200
        assert await resp.read() == b"secret"
        m.patch("https://secure.test/data", status=200, body=b"secret")
        resp = await session.patch("https://secure.test/data")
        assert resp.status == 200
        assert await resp.read() == b"secret"


@pytest.mark.network
@network_retry
async def test_passthrough_https_explicit():
    """A passthrough host reaches the real server with TLS."""
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["httpbingo.org"]) as m,
    ):
        m.get("http://example.com/", status=200)
        mocked = await session.get("http://example.com/")
        assert mocked.status == 200
        real = await session.get("https://httpbingo.org/status/201")
        assert real.status == 201


@pytest.mark.network
@network_retry
async def test_passthrough_unmatched_https_no_patterns():
    """With passthrough_unmatched=True and no patterns, HTTPS goes via real DNS directly."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get("http://example.com/mocked", status=200, body=b"mocked")
        mocked = await session.get("http://example.com/mocked")
        assert mocked.status == 200
        real = await session.get("https://httpbingo.org/status/200")
        assert real.status == 200


@pytest.mark.network
@network_retry
async def test_passthrough_unmatched_https_with_patterns():
    """With patterns active (all DNS redirected), HTTPS passthrough still works.

    _fake_ssl_context strips outer TLS and injects X-Aiointercept-Orig-Scheme so
    _dispatch can reconstruct the correct https:// URL for the bypass connector,
    which uses _BypassConnector (unpatched _get_ssl_context) for real TLS.
    """
    pattern = re.compile(r"^http://never\.matches/.*$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        resp = await session.get("https://httpbingo.org/status/200")
        assert resp.status == 200


async def test_passthrough_https_explicit_local(tls_upstream: tuple[TestServer, ssl.SSLContext]) -> None:
    """A passthrough host connects directly with the client's own TLS settings."""
    server, client_ctx = tls_upstream
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]),
        session.get(f"https://localhost:{server.port}/hello", ssl=client_ctx) as resp,
    ):
        assert resp.status == 200
        assert await resp.text() == "secure upstream"


async def test_passthrough_unmatched_https_no_patterns_local(tls_upstream: tuple[TestServer, ssl.SSLContext]) -> None:
    """With passthrough_unmatched=True and no patterns, HTTPS connects directly."""
    server, client_ctx = tls_upstream
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get("http://example.com/mocked", status=200, body=b"mocked")
        assert (await session.get("http://example.com/mocked")).status == 200
        async with session.get(f"https://localhost:{server.port}/hello", ssl=client_ctx) as resp:
            assert resp.status == 200
            assert await resp.text() == "secure upstream"


async def test_passthrough_unmatched_https_with_patterns_local(
    tls_upstream: tuple[TestServer, ssl.SSLContext],
) -> None:
    """With a regex registered (all hosts routed to the mock), HTTPS is proxied over real TLS using passthrough_ssl."""
    server, client_ctx = tls_upstream
    pattern = re.compile(r"^http://never\.matches/.*$")
    async with (
        ClientSession() as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=True, passthrough_ssl=client_ctx) as m,
    ):
        m.add(pattern, method="GET", status=200, repeat=True)
        async with session.get(f"https://localhost:{server.port}/hello") as resp:
            assert resp.status == 200
            assert await resp.text() == "secure upstream"
        # a second request on the same kept-alive connection is proxied over HTTPS too
        async with session.get(f"https://localhost:{server.port}/hello") as resp:
            assert resp.status == 200
            assert await resp.text() == "secure upstream"


async def test_passthrough_unmatched_https_rejected_without_passthrough_ssl(
    tls_upstream: tuple[TestServer, ssl.SSLContext],
) -> None:
    """Without passthrough_ssl the proxy keeps default verification and rejects a private-CA upstream."""
    server, _ = tls_upstream
    pattern = re.compile(r"^http://never\.matches/.*$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.add(pattern, method="GET", status=200, repeat=True)
        with pytest.raises(aiohttp.ClientConnectionError):
            await session.get(f"https://localhost:{server.port}/hello")


@pytest.mark.parametrize("use_passthrough_ssl", [True, False])
async def test_passthrough_unmatched_https_unmatched_path_on_mocked_host(
    tls_upstream: tuple[TestServer, ssl.SSLContext], use_passthrough_ssl: bool
) -> None:
    """No regex needed: an exact mock on the host routes it to the mock, so an unmatched path
    on that host is proxied upstream, and passthrough_ssl decides whether the private CA is trusted."""
    server, client_ctx = tls_upstream
    async with (
        ClientSession() as session,
        aiointercept(
            mock_external_urls=True,
            passthrough_unmatched=True,
            passthrough_ssl=client_ctx if use_passthrough_ssl else None,
        ) as m,
    ):
        m.get(f"https://localhost:{server.port}/other", status=200, body=b"mocked")
        async with session.get(f"https://localhost:{server.port}/other") as resp:
            assert await resp.text() == "mocked"
        if use_passthrough_ssl:
            async with session.get(f"https://localhost:{server.port}/hello") as resp:
                assert resp.status == 200
                assert await resp.text() == "secure upstream"
        else:
            with pytest.raises(aiohttp.ClientConnectionError):
                await session.get(f"https://localhost:{server.port}/hello")


def test_passthrough_ssl_requires_passthrough_unmatched() -> None:
    ctx = ssl.create_default_context()
    with pytest.raises(ValueError, match="passthrough_unmatched"):
        aiointercept(passthrough_ssl=ctx)
    with pytest.raises(ValueError, match="passthrough_unmatched"):
        aiointercept(mock_external_urls=True, passthrough_ssl=ctx)


async def test_nested_mock_external_urls_instances():
    """Two nested mock_external_urls=True instances each intercept their own host,
    and the class-level patches are fully restored after both exit."""

    real_resolve_host = TCPConnector._resolve_host
    real_ssl_context = TCPConnector._get_ssl_context
    real_get = TCPConnector._get

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as outer:
        outer.get("http://outer.test/", status=200, body=b"outer", repeat=True)
        async with aiointercept(mock_external_urls=True) as inner:
            inner.get("http://inner.test/", status=200, body=b"inner")

            resp_outer = await session.get("http://outer.test/")
            assert resp_outer.status == 200
            assert await resp_outer.read() == b"outer"

            resp_inner = await session.get("http://inner.test/")
            assert resp_inner.status == 200
            assert await resp_inner.read() == b"inner"

        # After inner exits, outer still works
        resp_outer2 = await session.get("http://outer.test/")
        assert resp_outer2.status == 200

    # After both exit, class-level methods are fully restored
    assert TCPConnector._resolve_host is real_resolve_host
    assert TCPConnector._get_ssl_context is real_ssl_context
    assert TCPConnector._get is real_get


async def test_https_request_recorded_under_https_scheme():
    """When X-Aiointercept-Orig-Scheme: https is present, _dispatch must record the
    request under the https:// scheme so assert_called_with / m.requests lookups work."""
    async with aiointercept(mock_external_urls=False) as m:
        m.get("https://secure.test/data", status=200, body=b"secret")
        async with ClientSession() as session:
            # Simulate what _shared_ssl_context injects: connect directly to the
            # test server but carry the header that marks the original scheme.
            resp = await session.get(
                f"{m.server_url}/data",
                headers={"Host": "secure.test", "X-Aiointercept-Orig-Scheme": "https"},
            )
            assert resp.status == 200

        https_key = ("GET", URL("https://secure.test/data"))
        http_key = ("GET", URL("http://secure.test/data"))
        assert https_key in m.requests, "request must be recorded under https:// scheme"
        assert http_key not in m.requests, "should not appear under http:// when orig scheme is https"


async def test_http_and_https_handlers_on_same_host():
    """An http:// handler stays reachable when the same host also has an https:// handler."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/a", body=b"plain")
        m.get("https://example.com/b", body=b"secure")
        resp = await session.get("http://example.com/a")
        assert resp.status == 200
        assert await resp.read() == b"plain"
        resp = await session.get("https://example.com/b")
        assert resp.status == 200
        assert await resp.read() == b"secure"
        assert ("GET", URL("http://example.com/a")) in m.requests
        assert ("GET", URL("https://example.com/b")) in m.requests


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("order", [("http", "https"), ("https", "http")])
async def test_regex_scheme_selects_handler(scheme: str, order: tuple[str, str]) -> None:
    """With an http:// and an https:// pattern on one host, each request gets its own scheme's mock."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        for s in order:
            m.get(re.compile(rf"^{s}://example\.com/"), body=f"{s} mock")
        resp = await session.get(f"{scheme}://example.com/p")
        assert await resp.text() == f"{scheme} mock"


@pytest.mark.parametrize(("registered", "requested"), [("http", "https"), ("https", "http")])
async def test_regex_does_not_match_other_scheme(registered: str, requested: str) -> None:
    """A pattern for one scheme does not answer the other, same as an exact URL."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(re.compile(rf"^{registered}://example\.com/"), repeat=True)
        with pytest.raises(ClientConnectionError):
            await session.get(f"{requested}://example.com/p")


async def test_https_regex_matches_on_keepalive_nondefault_port() -> None:
    """An https:// pattern also matches later requests on a kept-alive connection,
    which do not carry the scheme header."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(re.compile(r"^https://example\.com:8443/"), body=b"secure", repeat=True)
        for path in ("one", "two"):
            resp = await session.post(f"https://example.com:8443/{path}")
            assert await resp.read() == b"secure"
        assert m.last_request is not None
        assert "X-Aiointercept-Orig-Scheme" not in m.last_request.headers


async def test_consecutive_https_requests_on_keepalive_recorded_as_https():
    """Every request on a kept-alive HTTPS connection is recorded under https://,
    not only the first one (which is the only one carrying the scheme header)."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post("https://secure.test/one", body=b"1")
        m.post("https://secure.test/two", body=b"2")
        resp = await session.post("https://secure.test/one")
        assert await resp.read() == b"1"
        resp = await session.post("https://secure.test/two")
        assert await resp.read() == b"2"
        assert list(m.requests) == [
            ("POST", URL("https://secure.test/one")),
            ("POST", URL("https://secure.test/two")),
        ]


async def test_https_nondefault_port_keepalive_after_clear():
    """A kept-alive HTTPS connection to a non-default port keeps its scheme after
    clear() + re-add (POST, so aiohttp's idempotent retry cannot mask a failure)."""
    url = "https://example.com:8443/a"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, body=b"1")
        resp = await session.post(url)
        assert await resp.read() == b"1"
        m.clear()
        m.post(url, body=b"2")
        resp = await session.post(url)
        assert resp.status == 200
        assert await resp.read() == b"2"
        assert list(m.requests) == [("POST", URL(url))]


async def test_https_passthrough_on_keepalive_not_downgraded_to_http():
    """An unmatched HTTPS request on a kept-alive connection must be proxied
    upstream over https://, never downgraded to cleartext http://.

    The upstream here speaks plain HTTP only, so a correct proxy fails to reach
    it (the client sees an error) and the upstream records no request."""
    received: list[tuple[str, str]] = []

    async def record(request: web.Request) -> web.Response:
        received.append((request.method, request.path))
        return web.Response(text="cleartext")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", record)
    upstream = TestServer(app)
    await upstream.start_server()
    try:
        base = f"https://localhost:{upstream.port}"
        async with (
            ClientSession() as session,
            aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m,
        ):
            m.get(f"{base}/mocked", body=b"mocked")
            resp = await session.get(f"{base}/mocked")  # new connection: scheme header injected
            assert await resp.read() == b"mocked"
            # Same session and host: the kept-alive connection is reused, no header.
            try:
                resp = await session.get(f"{base}/status/200")
            except ClientConnectionError:
                pass
            else:
                assert resp.status != 200
            assert ("GET", URL(f"{base}/status/200")) in m.requests
        assert received == [], f"upstream received a cleartext request: {received}"
    finally:
        await upstream.close()


async def test_duplicate_query_keys_preserved_in_callback():
    """Duplicate query params (?a=1&a=2) must both reach the callback, not be collapsed."""
    seen_query = {}

    def cb(url, **kwargs):
        seen_query.update(kwargs.get("query", {}))
        return CallbackResult(status=200)

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://qs.test/?a=1&a=2", callback=cb)
        await session.get("http://qs.test/?a=1&a=2")

    # dict(MultiDict) keeps only the last value — the bug makes this {"a": "2"}
    # The fix should preserve both values, e.g. as a list: {"a": ["1", "2"]}
    assert seen_query.get("a") == ["1", "2"], f"Expected both values for 'a', got: {seen_query.get('a')!r}"


async def test_concurrent_requests_no_race():
    """Many concurrent requests to distinct mocked URLs all resolve correctly."""

    async def random_sleep_cb(url, **kwargs):
        await asyncio.sleep(uniform(0.01, 0.1))
        return CallbackResult(body=b"ok")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        for i in range(10):
            m.get(f"http://race.test/id-{i}", callback=random_sleep_cb)
        responses = await asyncio.gather(*[session.get(f"http://race.test/id-{i}") for i in range(10)])
        for resp in responses:
            assert resp.status == 200


@pytest.mark.parametrize(
    "url", ["http://race.test/x", re.compile(r"^http://race\.test/x$")], ids=["exact-url", "pattern"]
)
@pytest.mark.parametrize(("repeat", "served"), [(False, 1), (2, 2)])
async def test_pending_callback_has_already_used_its_mock(
    url: str | re.Pattern[str], repeat: bool | int, served: int
) -> None:
    """A request uses up its mock before its callback runs, so a concurrent one gets the next mock."""
    release = asyncio.Event()

    async def pending(url: URL, **kwargs: Any) -> CallbackResult:
        await release.wait()
        return CallbackResult(body="callback")

    async with (
        ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session,
        aiointercept(mock_external_urls=True) as m,
    ):
        m.get(url, callback=pending, repeat=repeat)
        m.get(url, body="next")

        async def fetch() -> str:
            async with session.get("http://race.test/x") as resp:
                return await resp.text()

        tasks = [asyncio.create_task(fetch()) for _ in range(served + 1)]
        # Requests arrive in any order, but only the one served "next" can finish now.
        first = await next(asyncio.as_completed(tasks))
        release.set()
        bodies = await asyncio.gather(*tasks)

    assert first == "next"
    assert sorted(bodies) == ["callback"] * served + ["next"]


# ---------------------------------------------------------------------------
# strict_headers=True in assert_called_with
# ---------------------------------------------------------------------------


async def test_assert_called_with_strict_headers_pass():
    """strict_headers=True passes when the full header map matches exactly."""
    url = "http://example.com/strict"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url, headers={"X-Token": "abc"})
        actual = dict(m.requests[("GET", URL(url))][-1].headers)
        actual.pop("x-aiointercept-orig-scheme", None)
        m.assert_called_with(url, headers=actual, strict_headers=True)


async def test_assert_called_with_strict_headers_fail():
    """strict_headers=True raises AssertionError when the header map does not match."""
    url = "http://example.com/strictfail"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        # Suppress the version-dependent auto-added headers (User-Agent,
        # Accept-Encoding, ...) so the captured header map is deterministic.
        await session.get(
            url,
            headers={"X-Token": "abc"},
            skip_auto_headers=["User-Agent", "Accept", "Accept-Encoding"],
        )
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, headers={"X-Token": "wrong"}, strict_headers=True)
    assert str(exc_info.value) == (
        "Headers mismatch: expected {'X-Token': 'wrong'}, got {'Host': 'example.com', 'X-Token': 'abc'}"
    )
    assert exc_info.value.__notes__ == ["- {'X-Token': 'wrong'}\n+ {'Host': 'example.com', 'X-Token': 'abc'}"]


async def test_assert_called_with_strict_headers_https_pass():
    """strict_headers=True ignores the internal scheme header injected for HTTPS requests."""
    url = "https://example.com/strict"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url)
        await session.get(
            url,
            headers={"X-Token": "abc"},
            skip_auto_headers=["User-Agent", "Accept", "Accept-Encoding"],
        )
        m.assert_called_with(url, headers={"Host": "example.com", "X-Token": "abc"}, strict_headers=True)


async def test_assert_called_with_strict_headers_https_fail_hides_internal_header():
    """A failing strict comparison on HTTPS does not leak the internal scheme header."""
    url = "https://example.com/strictfail"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url)
        await session.get(
            url,
            headers={"X-Token": "abc"},
            skip_auto_headers=["User-Agent", "Accept", "Accept-Encoding"],
        )
        with pytest.raises(AssertionError) as exc_info:
            m.assert_called_with(url, headers={"X-Token": "wrong"}, strict_headers=True)
    assert "orig-scheme" not in str(exc_info.value).lower()
    assert not any("orig-scheme" in note.lower() for note in exc_info.value.__notes__)


async def test_assert_called_with_strict_headers_duplicate_values():
    url = "https://example.com/strict-duplicates"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url)
        await session.get(
            url,
            headers=CIMultiDict([("Cookie", "a=1"), ("Cookie", "b=2")]),
            skip_auto_headers=["User-Agent", "Accept", "Accept-Encoding"],
        )
        expected = CIMultiDict([("COOKIE", "a=1"), ("cookie", mock.ANY), ("host", "example.com")])
        m.assert_called_with(url, headers=expected, strict_headers=True)
        m.assert_called_with(url, headers=mock.ANY, strict_headers=True)

        for cookies in (
            [("Cookie", "a=1")],
            [("Cookie", "a=1"), ("Cookie", "wrong")],
            [("Cookie", "b=2"), ("Cookie", "a=1")],
        ):
            expected = CIMultiDict([("Host", "example.com"), *cookies])
            with pytest.raises(AssertionError) as exc_info:
                m.assert_called_with(url, headers=expected, strict_headers=True)
            details = str(exc_info.value) + " ".join(exc_info.value.__notes__)
            assert "a=1" in details
            assert "b=2" in details
            assert "orig-scheme" not in details.lower()


async def test_assert_called_with_strict_headers_duplicate_custom_header():
    url = "https://example.com/strict-dup-custom"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url)
        await session.get(
            url,
            headers=CIMultiDict([("X-Dup", "1"), ("X-Dup", "2")]),
            skip_auto_headers=["User-Agent", "Accept", "Accept-Encoding"],
        )
        expected = CIMultiDict([("x-dup", "1"), ("X-DUP", "2"), ("host", "example.com")])
        m.assert_called_with(url, headers=expected, strict_headers=True)

        for dups in ([("X-Dup", "1, 2")], [("X-Dup", "1")], [("X-Dup", "2")]):
            expected = CIMultiDict([("Host", "example.com"), *dups])
            with pytest.raises(AssertionError):
                m.assert_called_with(url, headers=expected, strict_headers=True)


# ---------------------------------------------------------------------------
# assert_called_with extra kwargs deprecation warning
# ---------------------------------------------------------------------------


async def test_assert_called_with_extra_kwargs_deprecation():
    """Passing unknown kwargs to assert_called_with emits a DeprecationWarning."""
    url = "http://example.com/acw-kwargs"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)
        with pytest.warns(DeprecationWarning, match="Passing extra parameters to assert_called_with"):
            m.assert_called_with(url, unknown_arg="ignored")


# ---------------------------------------------------------------------------
# data=dict with wrong Content-Type raises AssertionError
# ---------------------------------------------------------------------------


async def test_assert_called_with_data_dict_wrong_content_type():
    """assert_called_with(data=dict) raises when body was sent as JSON, not form-encoded."""
    url = "http://example.com/wrongct"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, json={"field": "value"})
        with pytest.raises(AssertionError, match="application/x-www-form-urlencoded"):
            m.assert_called_with(url, method="POST", data={"field": "value"})


# ---------------------------------------------------------------------------
# repeat < 0 raises ValueError
# ---------------------------------------------------------------------------


async def test_add_negative_repeat_raises():
    """A negative integer repeat value raises ValueError immediately."""
    async with aiointercept(mock_external_urls=True) as m:
        with pytest.raises(ValueError, match="repeat must be at least 1"):
            m.get("http://example.com/negrepeat", status=200, repeat=-1)


# ---------------------------------------------------------------------------
# content_type= explicit override
# ---------------------------------------------------------------------------


async def test_add_explicit_content_type():
    """content_type= overrides the default application/json Content-Type header."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://ct.test/", body=b"hello", content_type="text/plain")
        resp = await session.get("http://ct.test/")
        assert resp.content_type == "text/plain"


async def test_add_content_type_with_charset():
    """content_type= may carry parameters such as a charset."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://ct.test/", body="<html/>", content_type="text/html; charset=utf-8")
        async with session.get("http://ct.test/") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "text/html; charset=utf-8"
            assert await resp.text() == "<html/>"


async def test_add_content_type_with_non_utf8_charset():
    """A non-UTF-8 charset in content_type= is used by the client to decode the body."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://ct.test/", body="é".encode("latin-1"), content_type="text/plain; charset=latin-1")
        async with session.get("http://ct.test/") as resp:
            assert resp.status == 200
            assert await resp.text() == "é"


async def test_add_content_type_argument_wins_over_header():
    """When both content_type= and a Content-Type header are given, content_type= wins
    and the caller's headers dict is not mutated."""
    headers = {"content-type": "text/plain", "X-Extra": "1"}
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://ct.test/", body="x", headers=headers, content_type="text/html; charset=utf-8")
        async with session.get("http://ct.test/") as resp:
            assert resp.status == 200
            assert list(resp.headers.getall("Content-Type")) == ["text/html; charset=utf-8"]
            assert resp.headers["X-Extra"] == "1"
    assert headers == {"content-type": "text/plain", "X-Extra": "1"}


# ---------------------------------------------------------------------------
# reason= roundtrip
# ---------------------------------------------------------------------------


async def test_add_reason_phrase():
    """reason= is forwarded to the HTTP response reason phrase."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://reason.test/", status=200, reason="All Good")
        resp = await session.get("http://reason.test/")
        assert resp.reason == "All Good"


async def test_callback_result_reason():
    """CallbackResult.reason is forwarded to the HTTP response reason phrase."""

    def cb(url, **kwargs):
        return CallbackResult(status=200, reason="Callback Fine")

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://reason.test/cb", callback=cb)
        resp = await session.get("http://reason.test/cb")
        assert resp.reason == "Callback Fine"


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (404, None, "Not Found"),
        (500, None, "Internal Server Error"),
        (999, None, ""),
        (404, "", ""),
        (404, "Custom Not Found", "Custom Not Found"),
    ],
)
@pytest.mark.parametrize("use_callback", [True, False], ids=["callback", "static"])
async def test_default_reason_and_raise_for_status(status, reason, expected, use_callback):
    """Without reason=, the standard phrase is used and raise_for_status raises ClientResponseError.

    Regression guard for pnuckowski/aioresponses#303, where a callback without a
    reason produced resp.reason = None and raise_for_status hit an AssertionError.
    """
    url = "http://reason.test/default"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        if use_callback:
            m.get(url, callback=lambda u, **kw: CallbackResult(status=status, reason=reason), repeat=2)
        else:
            m.get(url, status=status, reason=reason, repeat=2)

        resp = await session.get(url)
        assert resp.reason == expected
        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            resp.raise_for_status()
        assert exc_info.value.status == status
        assert exc_info.value.message == expected

        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            await session.get(url, raise_for_status=True)
        assert exc_info.value.status == status
        assert exc_info.value.message == expected


# ---------------------------------------------------------------------------
# CallbackResult.headers non-None
# ---------------------------------------------------------------------------


async def test_callback_result_headers():
    """Non-None CallbackResult.headers are included in the response."""

    def cb(url, **kwargs):
        return CallbackResult(status=200, headers={"X-From-Callback": "yes"})

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cbheaders.test/", callback=cb)
        resp = await session.get("http://cbheaders.test/")
        assert resp.headers.get("X-From-Callback") == "yes"


async def test_regex_callback_receives_actual_url():
    """A callback registered with a regex pattern must receive the request URL,
    not the compiled re.Pattern it was registered with."""
    seen = {}

    def callback(url, **kwargs):
        seen["url"] = url
        return CallbackResult(payload={"ok": True})

    async with aiointercept(mock_external_urls=True) as m:
        m.get(re.compile(r"http://example\.test/api/.*"), callback=callback)
        async with aiohttp.ClientSession() as session, session.get("http://example.test/api/status") as resp:
            assert await resp.json() == {"ok": True}

    assert isinstance(seen["url"], URL)
    assert str(seen["url"]) == "http://example.test/api/status"


async def test_callback_result_content_type_header():
    """A CallbackResult carrying an explicit Content-Type header must not collide
    with the default content_type and trigger an internal server error."""

    def callback(url, **kwargs):
        return CallbackResult(
            body=b"hello",
            headers={"Content-Type": "application/octet-stream"},
        )

    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://example.test/file", callback=callback)
        async with aiohttp.ClientSession() as session, session.get("http://example.test/file") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("application/octet-stream")
            assert await resp.read() == b"hello"


async def test_callback_result_content_type_header_case_insensitive():
    """A lower-cased content-type header must also be detected so it does not
    collide with the default content_type."""

    def callback(url, **kwargs):
        return CallbackResult(
            body=b"hello",
            headers={"content-type": "application/octet-stream"},
        )

    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://example.test/file", callback=callback)
        async with aiohttp.ClientSession() as session, session.get("http://example.test/file") as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("application/octet-stream")
            assert await resp.read() == b"hello"


async def test_callback_result_content_type_with_charset():
    """CallbackResult(content_type=...) may carry a charset, for str and bytes bodies."""

    def callback(url, **kwargs):
        return CallbackResult(body="<html/>", content_type="text/html; charset=utf-8")

    def latin_callback(url, **kwargs):
        return CallbackResult(body="é".encode("latin-1"), content_type="text/plain; charset=latin-1")

    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://example.test/a", callback=callback)
        m.get("http://example.test/b", callback=latin_callback)
        async with aiohttp.ClientSession() as session:
            async with session.get("http://example.test/a") as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "text/html; charset=utf-8"
                assert await resp.text() == "<html/>"
            async with session.get("http://example.test/b") as resp:
                assert resp.status == 200
                assert await resp.text() == "é"


async def test_https_callback_receives_https_url():
    """Under mock_external_urls=True, a callback for an https:// URL must receive
    a URL carrying the https:// scheme — not the http:// the test server saw."""
    seen = {}

    def callback(url, **kwargs):
        seen["url"] = url
        return CallbackResult(payload={"ok": True})

    async with aiointercept(mock_external_urls=True) as m:
        m.get("https://secure.test/api/status", callback=callback)
        async with aiohttp.ClientSession() as session, session.get("https://secure.test/api/status") as resp:
            assert await resp.json() == {"ok": True}

    assert isinstance(seen["url"], URL)
    assert seen["url"].scheme == "https"
    assert str(seen["url"]) == "https://secure.test/api/status"


async def test_https_regex_callback_receives_https_url():
    """A regex callback matching an https:// URL must also receive the https:// scheme."""
    seen = {}

    def callback(url, **kwargs):
        seen["url"] = url
        return CallbackResult(payload={"ok": True})

    async with aiointercept(mock_external_urls=True) as m:
        m.get(re.compile(r"https://secure\.test/api/.*"), callback=callback)
        async with aiohttp.ClientSession() as session, session.get("https://secure.test/api/status") as resp:
            assert await resp.json() == {"ok": True}

    assert isinstance(seen["url"], URL)
    assert seen["url"].scheme == "https"
    assert str(seen["url"]) == "https://secure.test/api/status"


# ---------------------------------------------------------------------------
# exception=True (no log warning) vs exception=SomeInstance (with log warning)
# ---------------------------------------------------------------------------


async def test_exception_true_no_log_warning(caplog):
    """exception=True closes the connection without emitting a logger.warning."""
    import logging

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        with caplog.at_level(logging.WARNING, logger="aiointercept.core"):
            m.get("http://example.com/exc-true", exception=True)
        assert not caplog.records
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/exc-true")


async def test_exception_instance_logs_warning(caplog):
    """Passing an exception instance to exception= emits a logger.warning."""
    import logging

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        with caplog.at_level(logging.WARNING, logger="aiointercept.core"):
            m.get("http://example.com/exc-inst", exception=ValueError("boom"))
        assert caplog.records
        with pytest.raises(ClientConnectionError):
            await session.get("http://example.com/exc-inst")


# ---------------------------------------------------------------------------
# exception= registers host so DNS redirects correctly
# ---------------------------------------------------------------------------


async def test_exception_only_registration_raises_connection_error():
    """When exception= is the only registration for a host, requests raise ClientConnectionError."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.post("http://example.com/path", exception=True)
        with pytest.raises(ClientConnectionError):
            await session.post("http://example.com/path")


# ---------------------------------------------------------------------------
# clear() and the per-connection HTTPS scheme
# ---------------------------------------------------------------------------


async def test_clear_resets_https_hosts():
    """After clear(), a plain-HTTP request on a new connection to a host previously
    seen as HTTPS is no longer treated as HTTPS."""
    async with aiointercept(mock_external_urls=False) as m:
        m.get("https://secure.test/data", status=200, body=b"secret")
        async with ClientSession() as session:
            await session.get(
                f"{m.server_url}/data",
                headers={"Host": "secure.test", "X-Aiointercept-Orig-Scheme": "https"},
            )

        m.clear()

        m.get("http://secure.test/data", status=404, body=b"gone")
        async with ClientSession() as session:
            # Without the fix this resolves to https://secure.test/data (no handler) → 502.
            # With the fix it correctly resolves to http://secure.test/data → 404.
            resp = await session.get(
                f"{m.server_url}/data",
                headers={"Host": "secure.test"},
            )
            assert resp.status == 404
        assert list(m.requests) == [("GET", URL("http://secure.test/data"))]


async def test_clear_then_readd_https_works_over_keepalive():
    """Regression: after clear() and re-registering an HTTPS handler, a request
    that reuses the existing keep-alive connection used to fail with
    ServerDisconnectedError. aiohttp only invokes the SSL-context hook on fresh
    TCP connections, so keep-alive reuses skipped the
    X-Aiointercept-Orig-Scheme header injection, and clear() had wiped the
    host-level cache. The scheme is now remembered per connection, which
    clear() does not touch."""
    async with aiointercept(mock_external_urls=True) as m:
        m.post("https://secure.test/graphql", payload={"data": "first"}, repeat=True)
        async with ClientSession() as session:
            resp = await session.post("https://secure.test/graphql", json={"q": 1})
            assert await resp.json() == {"data": "first"}

            m.clear()
            m.post("https://secure.test/graphql", payload={"data": "second"})

            # Same session → reuses the keep-alive connection; the SSL hook does
            # not fire again. Without the fix this raises ServerDisconnectedError.
            resp = await session.post("https://secure.test/graphql", json={"q": 2})
            assert await resp.json() == {"data": "second"}


# ---------------------------------------------------------------------------
# passthrough_unmatched works with URL handlers (no patterns)
# ---------------------------------------------------------------------------


async def test_passthrough_unmatched_url_handler_unknown_path_proxied(real_upstream: TestServer):
    """With URL-based (non-pattern) handlers and passthrough_unmatched=True, an
    unregistered path on a registered host is proxied to the real server, not
    closed with ClientConnectionError."""
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(f"{base}/status/200", status=418)
        mocked = await session.get(f"{base}/status/200")
        assert mocked.status == 418
        # Same host, different path — should proxy to the real upstream, not close.
        real = await session.get(f"{base}/status/201")
        assert real.status == 201


# ---------------------------------------------------------------------------
# Caller-loop-blocked patterns (TestClient deadlock regression)
# ---------------------------------------------------------------------------


async def test_caller_loop_blocked_does_not_deadlock():
    """Regression: when the caller's event loop is blocked synchronously during
    a request — the pattern Starlette/FastAPI TestClient produces — the intercept
    server must still accept and serve the connection. The server runs on its
    own thread + loop, so this works by construction."""

    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://blocked.test/api", status=200, body=b"served")

        done = threading.Event()
        result: dict[str, object] = {}

        def _do_blocking_request() -> None:
            # A fresh event loop in a worker thread, used synchronously
            # (run_until_complete) — mirrors Starlette TestClient, which runs
            # the ASGI app in a worker thread with its own loop and blocks
            # the caller via a sync method.
            worker_loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(worker_loop)

                async def _request() -> None:
                    async with ClientSession() as session:
                        resp = await session.get("http://blocked.test/api")
                        result["status"] = resp.status
                        result["body"] = await resp.read()

                worker_loop.run_until_complete(_request())
            finally:
                worker_loop.close()
                done.set()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(_do_blocking_request)
            # Do not yield control back to the caller's loop until the worker
            # finishes — this is what TestClient effectively does by blocking
            # the caller via a sync method. If the intercept server were bound
            # to the caller's loop, this would deadlock.
            done.wait(timeout=10)
            fut.result(timeout=1)

        assert result == {"status": 200, "body": b"served"}


def test_passthrough_unmatched_without_mock_external_urls_raises():
    """passthrough_unmatched=True without mock_external_urls=True raises ValueError."""
    with pytest.raises(ValueError, match="mock_external_urls=True"):
        aiointercept(mock_external_urls=False, passthrough_unmatched=True)


async def test_assert_called_with_json_when_body_not_json():
    """assert_called_with(json=...) raises AssertionError when the actual body is not valid JSON."""
    url = "http://example.com/notjson"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, data=b"this is not json{")
        with pytest.raises(AssertionError, match="non-JSON body") as exc_info:
            m.assert_called_with(url, method="POST", json={"x": 1})
    assert str(exc_info.value) == "Expected JSON body, got non-JSON body: expected {'x': 1}, got this is not json{"
    assert exc_info.value.__notes__ == ["- {'x': 1}\n+ this is not json{"]


async def test_assert_called_with_json_on_bodyless_request_raises_assertion_error():
    """A bodyless GET records captured_body as None; assert_called_with(json=...)
    must surface a clean AssertionError, not an AttributeError on None.decode()."""
    url = "http://example.com/bodyless"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)
        with pytest.raises(AssertionError, match="non-JSON body"):
            m.assert_called_with(url, json={"x": 1})


async def test_async_callback_runs_on_server_loop_when_caller_loop_unset():
    """If _caller_loop is None, async callbacks execute directly on the server loop."""

    async def cb(url, **kwargs):
        return CallbackResult(status=205, body=b"server-loop")

    async with aiointercept(mock_external_urls=True) as m:
        m._caller_loop = None
        m.get("http://no-caller-loop.test/", callback=cb)
        async with ClientSession() as session:
            resp = await session.get("http://no-caller-loop.test/")
            assert resp.status == 205
            assert await resp.read() == b"server-loop"


@pytest.mark.parametrize("caller_loop", [True, False], ids=["caller-loop", "server-loop"])
async def test_async_callback_receives_url_and_kwargs(caller_loop):
    """Async callbacks get the canonical URL and request kwargs on both loop paths."""
    seen: list[tuple[Any, dict[str, Any]]] = []

    async def cb(url, **kwargs):
        seen.append((url, kwargs))
        return CallbackResult(status=200, body=b"ok")

    async with aiointercept(mock_external_urls=True) as m:
        if not caller_loop:
            m._caller_loop = None
        m.post("http://cb-args.test/path?b=2&a=1", callback=cb)
        async with ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            resp = await session.post("http://cb-args.test/path?b=2&a=1", json={"k": "v"}, headers={"X-Test": "yes"})
            assert resp.status == 200

    assert len(seen) == 1
    url, kwargs = seen[0]
    assert url == URL("http://cb-args.test/path?a=1&b=2")
    assert set(kwargs) == {"headers", "query", "json", "data"}
    assert kwargs["headers"]["X-Test"] == "yes"
    assert kwargs["query"] == {"a": ["1"], "b": ["2"]}
    assert kwargs["json"] == {"k": "v"}
    assert kwargs["data"] == b'{"k": "v"}'


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("request_kwargs", "expected_data", "expected_json"),
    [
        pytest.param({"json": {"a": 1}}, b'{"a": 1}', {"a": 1}, id="json"),
        pytest.param({"data": b"raw-bytes"}, b"raw-bytes", None, id="raw"),
        pytest.param({"data": {"f": "1"}}, b"f=1", None, id="form"),
    ],
)
async def test_callback_kwargs_data_is_request_body(is_async, request_kwargs, expected_data, expected_json):
    """kwargs["data"] holds the raw request body for sync and async callbacks."""
    seen: dict[str, Any] = {}

    def sync_cb(url, **kwargs):
        seen.update(kwargs)

    async def async_cb(url, **kwargs):
        seen.update(kwargs)

    async with aiointercept(mock_external_urls=True) as m:
        m.post("http://cb-data.test/", callback=async_cb if is_async else sync_cb)
        async with ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            resp = await session.post("http://cb-data.test/", **request_kwargs)
            assert resp.status == 200

    assert seen["data"] == expected_data
    assert seen["json"] == expected_json


async def test_shared_resolve_host_no_active_instances_uses_real_resolution():
    """With patches installed but no active instances, _shared_resolve_host
    falls through to the real implementation."""
    from aiointercept import core as ai_core

    async with aiointercept(mock_external_urls=True) as m:
        with ai_core._patch_lock:
            ai_core._active_instances.remove(m)
            ai_core._refresh_snapshot()
        connector = aiohttp.TCPConnector()
        try:
            results = await connector._resolve_host("localhost", 80)
            assert isinstance(results, list)
            assert len(results) >= 1
            assert results[0]["port"] == 80
        finally:
            await connector.close()
            with ai_core._patch_lock:
                ai_core._active_instances.append(m)
                ai_core._refresh_snapshot()


async def test_pending_tasks_cancelled_on_shutdown():
    """Tasks pending on the server loop when the context exits are cancelled and gathered."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://drain.test/", status=200)
        # Schedule a long-running task on the server loop that will still be pending
        # when the context manager calls loop.stop(). The shutdown finally-block must
        # cancel and gather it so the loop closes cleanly.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(60), m._server_loop)
        async with ClientSession() as session:
            resp = await session.get("http://drain.test/")
            assert resp.status == 200


async def test_server_thread_startup_failure_propagates():
    """A failure in TestServer.start_server is captured in the worker thread and re-raised."""
    from unittest.mock import patch

    from aiohttp.test_utils import TestServer

    async def boom(self, *args, **kwargs):
        raise RuntimeError("startup failed")

    with patch.object(TestServer, "start_server", boom):
        m = aiointercept(mock_external_urls=False)
        with pytest.raises(RuntimeError, match="startup failed"):
            await m.__aenter__()

    assert m._server_thread is None
    assert m._server_loop is None


async def test_stop_right_after_start_does_not_hang(monkeypatch):
    """stop() right after start() must not join a server thread that was never told to stop.

    The server thread is made slow to enter ``run_forever`` to force the race. The
    start/stop pair runs on a daemon thread joined with a timeout, so a regression
    fails the test instead of hanging the whole run.
    """
    real_new_event_loop = asyncio.new_event_loop

    def slow_new_event_loop():
        loop = real_new_event_loop()
        if threading.current_thread().name == "aiointercept-server":
            real_run_forever = loop.run_forever
            real_run_until_complete = loop.run_until_complete
            in_run_until_complete = False

            def slow_run_forever():
                # run_until_complete calls run_forever internally; only delay the
                # top-level call that serves requests, not the startup.
                if not in_run_until_complete:
                    time.sleep(0.5)
                real_run_forever()

            def tracked_run_until_complete(future):
                nonlocal in_run_until_complete
                in_run_until_complete = True
                try:
                    return real_run_until_complete(future)
                finally:
                    in_run_until_complete = False

            loop.run_forever = slow_run_forever
            loop.run_until_complete = tracked_run_until_complete
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", slow_new_event_loop)

    errors: list[BaseException] = []

    async def start_then_stop() -> None:
        async with aiointercept():
            pass

    def run() -> None:
        try:
            asyncio.run(start_then_stop())
        except BaseException as e:  # pragma: no cover - only on failure
            errors.append(e)

    helper = threading.Thread(target=run, name="start-stop-helper", daemon=True)
    helper.start()
    helper.join(timeout=10)

    assert not helper.is_alive(), "stop() hung after an immediate start()"
    assert not errors


async def test_aenter_failure_after_server_start_cleans_up():
    """If __aenter__ fails after the server starts, the server thread is stopped
    and the class-level patches are rolled back (no leaked state)."""
    from aiointercept import core as ai_core

    resolve_host_before = TCPConnector._resolve_host

    m = aiointercept(mock_external_urls=True)

    with (
        mock.patch.object(ai_core, "_install_patches", side_effect=RuntimeError("patch install failed")),
        pytest.raises(RuntimeError, match="patch install failed"),
    ):
        await m.__aenter__()

    # start() rolls its own patch state back on failure.
    assert m._server_thread is None
    assert m._server_loop is None
    assert m not in ai_core._active_instances
    assert TCPConnector._resolve_host is resolve_host_before


# ---------------------------------------------------------------------------
# Proxy fidelity: compressed bodies, redirects, and cookie isolation
# ---------------------------------------------------------------------------


async def test_passthrough_proxied_gzip_body_not_truncated(real_upstream: TestServer):
    """Regression: the proxy reads the upstream body decompressed, so it must
    not relay the upstream Content-Length (the *compressed* size) — aiohttp
    keeps an explicit Content-Length header as-is, truncating the response."""
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        # Claims the host so /gzip is routed to the mock server and proxied.
        m.get(f"{base}/never-called", status=200)
        resp = await session.get(f"{base}/gzip")
        assert resp.status == 200
        assert await resp.json() == GZIP_PAYLOAD


@pytest.mark.parametrize(("method", "path"), [("GET", "/status/200"), ("HEAD", "/status/200"), ("HEAD", "/gzip")])
async def test_passthrough_proxied_content_length_preserved(real_upstream: TestServer, method: str, path: str):
    """The upstream Content-Length reaches the client when the proxy does not
    decompress anything: an uncompressed body, or a HEAD response (no body)."""
    url = f"{upstream_base(real_upstream)}{path}"
    names = ("Content-Length", "Content-Encoding", "Transfer-Encoding")
    async with ClientSession() as session:
        direct = await session.request(method, url)
        direct_body = await direct.read()
        assert "Content-Length" in direct.headers
        async with aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
            m.get(f"{upstream_base(real_upstream)}/never-called", status=200)
            proxied = await session.request(method, url)
            assert {n: proxied.headers.get(n) for n in names} == {n: direct.headers.get(n) for n in names}
            assert await proxied.read() == direct_body


async def test_passthrough_proxied_redirect_followed_by_client(real_upstream: TestServer):
    """Regression: the proxy must relay 3xx responses untouched so the client's
    own redirect handling (allow_redirects, history) works as it would against
    the real network — instead of the proxy silently following them."""
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(f"{base}/never-called", status=200)
        resp = await session.get(f"{base}/redirect")
        assert resp.status == 200
        assert len(resp.history) == 1  # the client saw and followed the 302 itself


async def test_passthrough_proxied_redirect_not_followed_when_disabled(real_upstream: TestServer):
    """With allow_redirects=False on the client, a proxied 302 must reach the
    client as a 302, not as the followed-through final response."""
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(f"{base}/never-called", status=200)
        resp = await session.get(f"{base}/redirect", allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"].endswith("/status/200")


async def _start_chunked_upstream(
    release: asyncio.Event, *, abort: bool = False, content_length: int | None = None
) -> TestServer:
    """Upstream whose ``/stream`` sends a first chunk, then waits for *release*
    before finishing the body (or, with *abort*, dropping the connection).
    The body is chunked unless *content_length* is given."""

    async def stream(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.content_length = content_length
        await resp.prepare(request)
        await resp.write(b"first")
        await release.wait()
        if abort:
            assert request.transport is not None
            request.transport.close()
            return resp
        await resp.write(b"second")
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/stream", stream)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_passthrough_proxied_response_is_streamed():
    """A proxied response reaches the client chunk by chunk, as the upstream
    sends it, instead of only once the whole upstream body has been read."""
    release = asyncio.Event()
    upstream = await _start_chunked_upstream(release)
    try:
        async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
            m.get(re.compile(r"^http://never\.test/$"))
            try:
                resp = await asyncio.wait_for(session.get(f"{upstream_base(upstream)}/stream"), timeout=5)
                assert resp.status == 200
                assert await asyncio.wait_for(resp.content.readany(), timeout=5) == b"first"
                release.set()
                assert await asyncio.wait_for(resp.read(), timeout=5) == b"second"
            finally:
                release.set()
    finally:
        await upstream.close()


@pytest.mark.parametrize("content_length", [None, len(b"firstsecond")])
async def test_passthrough_proxied_upstream_failure_mid_stream_drops_client(caplog, content_length: int | None):
    """If the upstream dies after the headers were relayed, the client sees a
    broken body instead of a cleanly ended, silently truncated one."""
    release = asyncio.Event()
    upstream = await _start_chunked_upstream(release, abort=True, content_length=content_length)
    url = f"{upstream_base(upstream)}/stream"
    caplog.set_level("WARNING")
    try:
        async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
            m.get(re.compile(r"^http://never\.test/$"))
            try:
                resp = await asyncio.wait_for(session.get(url), timeout=5)
                assert resp.status == 200
                assert resp.content_length == content_length
                assert await asyncio.wait_for(resp.content.readany(), timeout=5) == b"first"
                release.set()
                with pytest.raises(aiohttp.ClientPayloadError):
                    await asyncio.wait_for(resp.read(), timeout=5)
            finally:
                release.set()
    finally:
        await upstream.close()
    messages = [r.message for r in caplog.records if r.name == "aiointercept.core"]
    assert len(messages) == 1
    assert url in messages[0]


async def test_passthrough_proxied_client_disconnect_mid_stream(caplog):
    """A client that goes away mid-stream does not wedge the proxy or log an
    upstream failure: the next proxied request is still served in full."""
    release = asyncio.Event()
    upstream = await _start_chunked_upstream(release)
    url = f"{upstream_base(upstream)}/stream"
    caplog.set_level("WARNING")
    try:
        async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
            m.get(re.compile(r"^http://never\.test/$"))
            try:
                resp = await asyncio.wait_for(session.get(url), timeout=5)
                assert await asyncio.wait_for(resp.content.readany(), timeout=5) == b"first"
                resp.close()
                release.set()
                again = await asyncio.wait_for(session.get(url), timeout=5)
                assert await asyncio.wait_for(again.read(), timeout=5) == b"firstsecond"
            finally:
                release.set()
    finally:
        await upstream.close()
    assert not [r for r in caplog.records if r.name == "aiointercept.core"]


@pytest.mark.parametrize(("method", "code"), [("HEAD", 200), ("GET", 204), ("GET", 304)])
async def test_passthrough_proxied_bodyless_response(real_upstream: TestServer, method: str, code: int):
    """HEAD, 204 and 304 responses are relayed without a body (and without
    chunked framing), and the connection stays usable afterwards."""
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(re.compile(r"^http://never\.test/$"))
        resp = await session.request(method, f"{base}/status/{code}")
        assert resp.status == code
        assert "Transfer-Encoding" not in resp.headers
        assert await resp.read() == b""
        follow = await session.get(f"{base}/status/200")
        assert await follow.text() == "upstream"


async def test_bypass_session_does_not_accumulate_cookies(real_upstream: TestServer):
    """The proxy must not replay cookies set by one upstream response onto
    later proxied requests — cookie state belongs to the test's own client."""
    base = upstream_base(real_upstream)
    async with aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(f"{base}/never-called", status=200)
        # A cookie-less client: any Cookie header reaching upstream could only
        # have been added by the bypass session.
        async with ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            first = await session.get(f"{base}/cookies")
            assert (await first.json())["cookie_header"] is None
            second = await session.get(f"{base}/cookies")
            assert (await second.json())["cookie_header"] is None


async def test_passthrough_proxied_repeated_response_headers_preserved(real_upstream: TestServer):
    """Regression: repeated upstream headers (Set-Cookie) must all reach the client."""
    base = upstream_base(real_upstream)
    async with (
        ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m,
    ):
        m.get(re.compile(r"^http://never\.test/$"))
        resp = await session.get(f"{base}/two-cookies")
        cookies = [v for k, v in resp.raw_headers if k.lower() == b"set-cookie"]
        assert cookies == [b"a=1; Path=/", b"b=2; Path=/", b"c=3; Expires=Wed, 21 Oct 2037 07:28:00 GMT; Path=/"]


@pytest.mark.parametrize("route", ["passthrough_unmatched", "passthrough_host"])
@pytest.mark.parametrize(
    ("kwargs", "expected_body", "expected_content_type"),
    [
        pytest.param({"data": b"\x00raw\xffbytes"}, b"\x00raw\xffbytes", "application/octet-stream", id="raw-bytes"),
        pytest.param({"data": {"a": "1"}}, b"a=1", "application/x-www-form-urlencoded", id="form"),
        pytest.param({"json": {"k": [1, 2]}}, b'{"k": [1, 2]}', "application/json", id="json"),
        pytest.param({}, b"", None, id="empty"),
    ],
)
async def test_passthrough_forwards_request_body(
    real_upstream: TestServer,
    route: str,
    kwargs: dict[str, Any],
    expected_body: bytes,
    expected_content_type: str | None,
):
    """The upstream must receive exactly the body (and Content-Type) the client sent.

    ``passthrough_unmatched`` goes through ``_dispatch``'s proxy request;
    ``passthrough=[host]`` resolves for real and connects directly, bypassing
    ``_dispatch``, but must deliver the same bytes.
    """
    base = upstream_base(real_upstream)
    if route == "passthrough_unmatched":
        m = aiointercept(mock_external_urls=True, passthrough_unmatched=True)
    else:
        m = aiointercept(mock_external_urls=True, passthrough=["localhost"])
    async with ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session, m:
        if route == "passthrough_unmatched":
            m.get(f"{base}/never-called", status=200)  # claims the host so requests are proxied
        resp = await session.post(f"{base}/echo-body", **kwargs)
        assert resp.status == 200
        echoed = await resp.json()
        assert base64.b64decode(echoed["body"]) == expected_body
        if expected_content_type is not None:  # an empty POST has no meaningful Content-Type
            assert echoed["content_type"] == expected_content_type


async def test_passthrough_proxied_repeated_request_headers_preserved(real_upstream: TestServer):
    """Regression: repeated client request headers must reach the upstream as separate lines.

    The upstream echoes the raw X-Dup lines, so a folded ``"1, 2"`` would fail.
    """
    base = upstream_base(real_upstream)
    async with ClientSession() as session, aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m:
        m.get(re.compile(r"^http://never\.test/$"))
        resp = await session.get(f"{base}/echo-dup", headers=CIMultiDict([("X-Dup", "1"), ("X-Dup", "2")]))
        assert await resp.json() == ["1", "2"]


async def test_passthrough_proxied_repeated_cookie_request_headers_preserved(real_upstream: TestServer):
    """Two Cookie request headers reach the upstream exactly as the client sends them without the mock.

    aiohttp's client sends repeated Cookie headers as separate lines (checked
    directly against the upstream first), so the proxy must not merge them.
    """
    url = f"{upstream_base(real_upstream)}/echo-cookie-lines"
    headers = CIMultiDict([("Cookie", "a=1"), ("Cookie", "b=2")])
    async with ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        direct = await (await session.get(url, headers=headers)).json()
    async with (
        ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m,
    ):
        m.get(re.compile(r"^http://never\.test/$"))
        proxied = await (await session.get(url, headers=headers)).json()
    assert direct == ["a=1", "b=2"]
    assert proxied == direct


async def test_passthrough_proxied_repeated_link_response_headers_preserved(real_upstream: TestServer):
    """Repeated non-cookie upstream headers (Link) reach the client as separate lines."""
    base = upstream_base(real_upstream)
    async with (
        ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
        aiointercept(mock_external_urls=True, passthrough_unmatched=True) as m,
    ):
        m.get(re.compile(r"^http://never\.test/$"))
        resp = await session.get(f"{base}/two-links")
        links = [v for k, v in resp.raw_headers if k.lower() == b"link"]
        assert links == [b'<https://a.test/>; rel="next"', b'<https://b.test/>; rel="prev"']


# ---------------------------------------------------------------------------
# ordered_requests
# ---------------------------------------------------------------------------


async def test_ordered_requests_populated_in_arrival_order():
    """ordered_requests is a flat list of (key, AiointerceptRequest) in arrival order."""
    url_a = "http://order.test/a"
    url_b = "http://order.test/b"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url_a, status=200, repeat=True)
        m.get(url_b, status=200, repeat=True)
        await session.get(url_a)
        await session.get(url_b)
        await session.get(url_a)

    assert len(m.ordered_requests) == 3
    (k0, _), (k1, _), (k2, _) = m.ordered_requests
    assert k0 == ("GET", URL(url_a))
    assert k1 == ("GET", URL(url_b))
    assert k2 == ("GET", URL(url_a))


async def test_ordered_requests_second_element_is_request():
    """Each ordered_requests entry's second element is the AiointerceptRequest object."""
    url = "http://order.test/req"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post(url, status=200)
        await session.post(url, json={"x": 1})

    (_, req) = m.ordered_requests[0]
    assert req.kwargs["json"] == {"x": 1}


async def test_ordered_requests_cleared_by_clear():
    """clear() empties ordered_requests."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://order.test/clear", status=200)
        await session.get("http://order.test/clear")
        assert len(m.ordered_requests) == 1
        m.clear()
        assert m.ordered_requests == []


async def test_ordered_requests_accessible_after_stop():
    """ordered_requests survives stop() so post-context assertions can read it."""
    url = "http://order.test/after-stop"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get(url, status=200)
        await session.get(url)

    assert len(m.ordered_requests) == 1
    assert m.ordered_requests[0][0] == ("GET", URL(url))


# ---------------------------------------------------------------------------
# call_count property (total)
# ---------------------------------------------------------------------------


async def test_call_count_zero_before_any_request():
    """call_count is 0 before any requests are made."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://cc.test/", status=200)
        assert m.call_count == 0


async def test_call_count_increments_per_request():
    """call_count increments by one for each intercepted request."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cc.test/", status=200, repeat=True)
        for expected in range(1, 4):
            await session.get("http://cc.test/")
            assert m.call_count == expected


async def test_call_count_sums_across_urls():
    """call_count counts requests to all URLs, not just one."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://cc.test/a", status=200)
        m.post("http://cc.test/b", status=201)
        await session.get("http://cc.test/a")
        await session.post("http://cc.test/b")
        assert m.call_count == 2


# ---------------------------------------------------------------------------
# last_request property
# ---------------------------------------------------------------------------


async def test_last_request_none_before_any_call():
    """last_request is None before any requests are made."""
    async with aiointercept(mock_external_urls=True) as m:
        m.get("http://lr.test/", status=200)
        assert m.last_request is None


async def test_last_request_is_most_recent_across_urls():
    """last_request always points to the most recently intercepted request."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://lr.test/a", status=200)
        m.get("http://lr.test/b", status=200)
        await session.get("http://lr.test/a")
        after_a = m.last_request
        await session.get("http://lr.test/b")
        after_b = m.last_request

    assert after_a is not None
    assert after_b is not None
    assert after_a is not after_b
    assert after_a is m.ordered_requests[-2][1]
    assert after_b is m.ordered_requests[-1][1]


async def test_last_request_is_none_after_clear():
    """last_request returns None after clear() empties ordered_requests."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://lr.test/clear", status=200)
        await session.get("http://lr.test/clear")
        assert m.last_request is not None
        m.clear()
        assert m.last_request is None


# ---------------------------------------------------------------------------
# MockResponse.call_count (per-handler)
# ---------------------------------------------------------------------------


async def test_mock_response_call_count_starts_at_zero():
    """MockResponse.call_count is 0 immediately after registration."""
    async with aiointercept(mock_external_urls=True) as m:
        rsp = m.get("http://mrc.test/", status=200)
        assert isinstance(rsp, MockResponse)
        assert rsp.call_count == 0


async def test_mock_response_call_count_increments_on_hit():
    """MockResponse.call_count increments each time the mock is matched."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        rsp = m.get("http://mrc.test/", status=200, repeat=True)
        await session.get("http://mrc.test/")
        assert rsp.call_count == 1
        await session.get("http://mrc.test/")
        assert rsp.call_count == 2


async def test_mock_response_call_count_finite_repeat():
    """With repeat=N, call_count accumulates across all N slots — they share the same object."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        rsp = m.get("http://mrc.test/finite", status=200, repeat=3)
        for i in range(1, 4):
            await session.get("http://mrc.test/finite")
            assert rsp.call_count == i


async def test_mock_response_call_count_independent_per_registration():
    """Two registrations for the same URL queue independently and track their own counts."""
    url = "http://mrc.test/queue"
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        rsp1 = m.get(url, status=200)
        rsp2 = m.get(url, status=201)
        await session.get(url)
        await session.get(url)
        assert rsp1.call_count == 1
        assert rsp2.call_count == 1


async def test_mock_response_call_count_pattern_handler():
    """MockResponse.call_count works when the handler is registered with a regex pattern."""
    pattern = re.compile(r"^http://mrc\.test/items/\d+$")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        rsp = m.add(pattern, method="GET", status=200, repeat=True)
        await session.get("http://mrc.test/items/1")
        await session.get("http://mrc.test/items/2")
        assert rsp.call_count == 2


async def test_mock_response_call_count_exception_handler():
    """MockResponse.call_count increments even when the handler closes the connection."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        rsp = m.get("http://mrc.test/err", exception=True)
        with pytest.raises(ClientConnectionError):
            await session.get("http://mrc.test/err")
        assert rsp.call_count == 1


async def test_mock_response_returned_from_all_shortcuts():
    """Every shorthand method returns a MockResponse instance."""
    async with aiointercept(mock_external_urls=True) as m:
        for shortcut in ("get", "post", "put", "patch", "delete", "head", "options"):
            rsp = getattr(m, shortcut)("http://shortcuts.test/", status=200)
            assert isinstance(rsp, MockResponse), f"{shortcut}() must return MockResponse"


# ---------------------------------------------------------------------------
# Decorator reuse: start() clears request state between invocations
# ---------------------------------------------------------------------------


async def test_decorator_reuse_resets_request_state():
    """Each decorator invocation starts with an empty request log; counts from
    prior runs do not bleed into the next invocation."""
    url = "http://reuse.test/"
    session = ClientSession()
    counts_per_run: list[int] = []

    @aiointercept(mock_external_urls=True)
    async def run(m):
        m.get(url, status=200)
        await session.get(url)
        counts_per_run.append(m.call_count)
        m.assert_called_once()

    await run()
    await run()
    await session.close()

    assert counts_per_run == [1, 1]


async def test_start_clears_requests_on_restart():
    """Manual start()/stop() cycles reset call_count and ordered_requests."""
    m = aiointercept()
    await m.start()
    try:
        m.get(f"{m.server_url}/ping", status=200, body=b"pong")
        async with ClientSession() as session:
            await session.get(f"{m.server_url}/ping")
        assert m.call_count == 1
        assert len(m.ordered_requests) == 1
    finally:
        await m.stop()

    await m.start()
    try:
        assert m.call_count == 0
        assert len(m.ordered_requests) == 0
    finally:
        await m.stop()


# ---------------------------------------------------------------------------
# Streaming response
# ---------------------------------------------------------------------------


async def test_streaming_response_body():
    """An async-generator ``body`` yields chunks; aiohttp wraps it in an
    AsyncIterablePayload and streams them with chunked transfer encoding via the
    StreamResponse machinery, so the client receives each piece as it is written."""
    chunks = [b"first-chunk", b"second-chunk", b"third-chunk"]

    async def body_gen():
        for chunk in chunks:
            yield chunk

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://stream.test/data", body=body_gen())
        resp = await session.get("http://stream.test/data")
        assert resp.headers.get("Transfer-Encoding") == "chunked"
        received = [chunk async for chunk in resp.content.iter_chunked(len(chunks[0]))]

    assert b"".join(received) == b"".join(chunks)


async def test_stop_is_bounded_while_response_is_in_flight():
    """``stop()`` must not wait for a still-open endless streaming response."""

    async def forever():
        while True:
            yield b"data: tick\n\n"
            await asyncio.sleep(0.05)

    session = ClientSession()
    m = aiointercept()
    await m.start()
    m.get(f"{m.server_url}/sse", body=forever(), content_type="text/event-stream")
    resp = await session.get(f"{m.server_url}/sse")
    await resp.content.readany()
    stop_task = asyncio.ensure_future(m.stop())
    done, _ = await asyncio.wait({stop_task}, timeout=10)
    # Dropping the connection lets a slow shutdown finish, so a failure here
    # cannot hang the rest of the suite.
    resp.close()
    await session.close()
    await stop_task
    assert done, "stop() did not return within 10 s while a response was still open"


async def _stop_while_slow_callback_runs(m: aiointercept) -> str:
    """Start a request whose callback takes 2 s, call ``stop()`` mid-flight and
    return the body the client received (or ``"error"`` if it got none)."""
    started = asyncio.Event()

    async def slow(url, **kwargs):
        started.set()
        await asyncio.sleep(2)
        return CallbackResult(body="ok")

    async def fetch() -> str:
        # POST: aiohttp would retry an idempotent GET after the disconnect.
        async with session.post(f"{m.server_url}/slow") as resp:
            return await resp.text()

    async with ClientSession() as session:
        await m.start()
        m.post(f"{m.server_url}/slow", callback=slow)
        request = asyncio.ensure_future(fetch())
        await started.wait()
        await m.stop()
        try:
            return await request
        except aiohttp.ClientError:
            return "error"


async def test_shutdown_timeout_default_cuts_off_slow_handler():
    assert await _stop_while_slow_callback_runs(aiointercept()) == "error"


async def test_shutdown_timeout_lets_slow_handler_finish():
    m = aiointercept(shutdown_timeout=5)
    assert await _stop_while_slow_callback_runs(m) == "ok"


# ---------------------------------------------------------------------------
# Streaming request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("chunked", [False, True], ids=["fixed-length", "chunked"])
async def test_large_request_body(chunked: bool) -> None:
    """Bodies larger than 1 MiB reach the handler and are captured in full."""
    parts = [b"a" * (512 * 1024), b"b" * (512 * 1024), b"c" * (512 * 1024)]

    async def body_gen():
        for part in parts:
            yield part

    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.post("http://stream.test/upload", status=200)
        resp = await session.post("http://stream.test/upload", data=body_gen() if chunked else BytesIO(b"".join(parts)))
        assert resp.status == 200

    assert m.last_request is not None
    assert m.last_request.captured_body == b"".join(parts)


@pytest.fixture
def tls_contexts() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    trustme = pytest.importorskip("trustme")
    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    return server_ctx, client_ctx


async def test_server_ssl_serves_https(tls_contexts: tuple[ssl.SSLContext, ssl.SSLContext]) -> None:
    server_ctx, client_ctx = tls_contexts
    async with aiointercept(server_ssl=server_ctx) as m:
        assert m.server_url.startswith("https://")
        url = f"{m.server_url}/x"
        m.get(url, payload={"ok": True})
        async with ClientSession() as session, session.get(url, ssl=client_ctx) as resp:
            assert resp.status == 200
            assert await resp.json() == {"ok": True}
        m.assert_called_with(url)
        assert any(str(req_url).startswith("https://") for _, req_url in m.requests)


async def test_server_ssl_untrusted_client_fails(tls_contexts: tuple[ssl.SSLContext, ssl.SSLContext]) -> None:
    server_ctx, _ = tls_contexts
    async with aiointercept(server_ssl=server_ctx) as m:
        url = f"{m.server_url}/x"
        m.get(url, payload={"ok": True})
        async with ClientSession() as session:
            with pytest.raises((aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError)):
                await session.get(url)


def test_server_ssl_with_mock_external_urls_raises() -> None:
    with pytest.raises(ValueError, match="mock_external_urls"):
        aiointercept(server_ssl=ssl.create_default_context(ssl.Purpose.CLIENT_AUTH), mock_external_urls=True)


async def test_server_url_default_is_http() -> None:
    async with aiointercept() as m:
        assert m.server_url.startswith("http://")


# ---------------------------------------------------------------------------
# aiohttp tracing under interception
# ---------------------------------------------------------------------------


def _recording_trace_config() -> tuple[aiohttp.TraceConfig, list[str]]:
    """A TraceConfig recording the name of every connector-level hook that fires."""
    events: list[str] = []
    tc = aiohttp.TraceConfig()

    def recorder(name: str) -> Any:
        async def hook(*_args: Any) -> None:
            events.append(name)

        return hook

    for name in (
        "on_request_start",
        "on_request_end",
        "on_connection_create_start",
        "on_connection_create_end",
        "on_connection_reuseconn",
        "on_dns_resolvehost_start",
        "on_dns_resolvehost_end",
        "on_dns_cache_hit",
        "on_dns_cache_miss",
    ):
        getattr(tc, name).append(recorder(name))
    return tc, events


@pytest.mark.parametrize("keepalive_url_kind", ["mocked", "passthrough"])
async def test_connection_reuse_trace_fires_under_interception(real_upstream: TestServer, keepalive_url_kind: str):
    """``traces`` reaches the original ``_get``: a keep-alive reuse is reported."""
    tc, events = _recording_trace_config()
    url = "http://example.com/" if keepalive_url_kind == "mocked" else f"{upstream_base(real_upstream)}/status/200"
    async with (
        ClientSession(trace_configs=[tc], timeout=aiohttp.ClientTimeout(total=5)) as session,
        aiointercept(mock_external_urls=True, passthrough=["localhost"]) as m,
    ):
        m.get("http://example.com/", status=200, repeat=True)
        for _ in range(2):
            async with session.get(url) as resp:
                assert resp.status == 200
                await resp.read()
    assert events.count("on_request_start") == 2
    assert events.count("on_request_end") == 2
    assert events.count("on_connection_create_start") == 1
    assert events.count("on_connection_reuseconn") == 1


@pytest.mark.parametrize("use_passthrough_unmatched", [False, True])
async def test_dns_traces_fire_for_real_resolved_host_only(real_upstream: TestServer, use_passthrough_unmatched: bool):
    """Resolution delegated to the real ``_resolve_host`` gets ``traces``; a mocked host skips DNS."""
    tc, events = _recording_trace_config()
    async with (
        ClientSession(trace_configs=[tc], timeout=aiohttp.ClientTimeout(total=5)) as session,
        aiointercept(
            mock_external_urls=True,
            passthrough=[] if use_passthrough_unmatched else ["localhost"],
            passthrough_unmatched=use_passthrough_unmatched,
        ) as m,
    ):
        m.get("http://example.com/", status=200)
        async with session.get("http://example.com/") as resp:
            assert resp.status == 200
        assert "on_dns_resolvehost_start" not in events
        assert "on_dns_resolvehost_end" not in events

        async with session.get(f"{upstream_base(real_upstream)}/status/200") as resp:
            assert resp.status == 200
    assert "on_dns_cache_miss" in events
    assert "on_dns_resolvehost_start" in events
    assert "on_dns_resolvehost_end" in events


@pytest.mark.parametrize("mock_external_urls", [False, True], ids=["server_url", "external_urls"])
@pytest.mark.parametrize("scenario", ["exception_handler", "no_handler", "upstream_failure"])
async def test_dropped_connection_sends_no_bytes_and_logs_502(scenario: str, mock_external_urls: bool, caplog):
    """The 502 built when the connection is dropped never reaches the client: it
    reads zero bytes. The status is only visible in the aiohttp.access log."""
    if scenario == "upstream_failure" and not mock_external_urls:
        pytest.skip("passthrough needs mock_external_urls=True")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    caplog.set_level(logging.INFO, logger="aiohttp.access")
    async with aiointercept(
        mock_external_urls=mock_external_urls, passthrough_unmatched=scenario == "upstream_failure"
    ) as m:
        m.get("http://boom.test/boom", exception=True)
        host, path = {
            "exception_handler": ("boom.test", "/boom"),
            "no_handler": ("boom.test", "/other"),
            "upstream_failure": (f"localhost:{closed_port}", "/x"),
        }[scenario]
        reader, writer = await asyncio.open_connection("127.0.0.1", m.server_port)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        for _ in range(100):
            if " 502 " in caplog.text:
                break
            await asyncio.sleep(0.02)
    assert f'"GET {path} HTTP/1.1" 502 ' in caplog.text


async def test_assert_called_with_explicit_default_port_registered():
    """Registered with ``:80``, requested without: assertions accept the registered URL."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com:80/api", status=201)
        resp = await session.get("http://example.com/api")
        assert resp.status == 201
        m.assert_called_with("http://example.com:80/api", "GET")
        m.assert_any_call("http://example.com:80/api", "GET")


async def test_assert_called_with_explicit_default_port_asserted():
    """Registered and requested without a port: assertions accept ``:80``."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://example.com/api", status=201)
        resp = await session.get("http://example.com/api")
        assert resp.status == 201
        m.assert_called_with("http://example.com:80/api", "GET")
        m.assert_any_call("http://example.com:80/api", "GET")


async def test_reregister_after_exhaustion_then_repeat_tail():
    """A consumed URL can be registered again, finite then repeat=True, in order."""
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.get("http://requeue.test/x", status=200)
        assert (await session.get("http://requeue.test/x")).status == 200
        m.get("http://requeue.test/x", status=201)
        m.get("http://requeue.test/x", status=202, repeat=True)
        statuses = [(await session.get("http://requeue.test/x")).status for _ in range(4)]
    assert statuses == [201, 202, 202, 202]


async def test_reregister_pattern_after_exhaustion_then_repeat_tail():
    """A fully consumed pattern can be registered again, finite then repeat=True, in order."""
    pattern = re.compile(r"http://requeue\.test/p/\d+")
    async with ClientSession() as session, aiointercept(mock_external_urls=True) as m:
        m.add(pattern, method="GET", status=200)
        assert (await session.get("http://requeue.test/p/1")).status == 200
        m.add(pattern, method="GET", status=201)
        m.add(pattern, method="GET", status=202, repeat=True)
        statuses = [(await session.get("http://requeue.test/p/1")).status for _ in range(4)]
    assert statuses == [201, 202, 202, 202]
