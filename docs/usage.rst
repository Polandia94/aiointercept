Usage
=====

Interception modes
------------------

``mock_external_urls=False`` (default)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The server starts on localhost but DNS is **not** patched. Point your client
directly at ``m.server_url``. This is the safest mode — no global state is
modified.

.. code-block:: python

    async with aiointercept() as m:
        m.get(f"{m.server_url}/api/users", payload=[{"id": 1}])

        async with aiohttp.ClientSession() as session:
            resp = await session.get(f"{m.server_url}/api/users")
            assert resp.status == 200

Use ``m.server_url`` as a ``base_url`` to keep your code clean:

.. code-block:: python

    async with aiointercept() as m:
        m.get(f"{m.server_url}/api/users", payload=[{"id": 1}])

        async with aiohttp.ClientSession(base_url=m.server_url) as session:
            resp = await session.get("/api/users")

Using other HTTP clients
^^^^^^^^^^^^^^^^^^^^^^^^

In this mode the mock is a plain HTTP server, so any client can talk to
``m.server_url`` — not just aiohttp. Registered responses, callbacks, recorded
requests, and assertions all work the same way:

.. code-block:: python

    import httpx
    import requests

    async with aiointercept() as m:
        url = f"{m.server_url}/users"
        m.post(url, status=201, payload={"id": 1}, repeat=True)

        # requests
        resp = requests.post(url, json={"name": "alice"})
        assert resp.json() == {"id": 1}

        # httpx, sync
        with httpx.Client() as client:
            resp = client.post(url, json={"name": "alice"})

        # httpx, async
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json={"name": "alice"})

        m.assert_called_with(url, method="POST", json={"name": "alice"})

The server runs on its own thread and event loop, so blocking clients like
``requests`` or ``httpx.Client`` can be called directly from an async test when
using static responses or synchronous callbacks. Async callbacks run on the
test's event loop; with those, offload the blocking client call (for example,
with ``asyncio.to_thread``) to avoid deadlocking.

.. note::

    aiointercept is built primarily for aiohttp: its API mirrors
    ``aioresponses``, and only ``mock_external_urls=False`` works with other
    clients. ``mock_external_urls=True`` intercepts by patching aiohttp's
    ``TCPConnector``, so requests made with httpx or requests to real hostnames
    are **not** intercepted. Other clients are supported as a convenience — if
    your project uses only httpx or requests,
    `respx <https://lundberg.github.io/respx/>`_ or
    `responses <https://github.com/getsentry/responses>`_ are likely a better
    fit.

``mock_external_urls=True``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Patches aiohttp's ``TCPConnector`` at the **process level** (host resolution,
TLS context selection and pooled-connection reuse) and its client protocol (to
describe unmatched requests) so every aiohttp request is
redirected to the mock server — even those made by third-party libraries you
cannot modify.

.. code-block:: python

    async with aiointercept(mock_external_urls=True) as m:
        m.get("https://api.stripe.com/v1/charges", payload={"data": []})

        # Code under test calls the real Stripe URL internally
        result = await billing_service.list_charges()
        assert result == []

A request that matches no registration fails with
``aiohttp.ServerDisconnectedError``. In this mode the error names the request, and
an exception note shows the closest registration. With
``mock_external_urls=False`` the client gets aiohttp's plain
``Server disconnected``; the same diagnosis is logged as a warning on the
``aiointercept.core`` logger in both modes.

.. warning::

    The patches affect the whole process for the duration of the block.
    Requests to a bare IP address are only intercepted when an exact URL is
    registered on that address and port; regex patterns never match them.

.. warning::

    Mocked ``https://`` hosts do not use TLS. The client talks plain HTTP to
    the local mock server, and the original ``https://`` scheme is restored on
    the recorded request and on the URL passed to callbacks. Certificate
    validation, ``ssl=`` options, fingerprint pinning and client certificates
    are therefore not exercised for mocked hosts.

    With ``passthrough_unmatched=True``, an unmatched request to a host the mock
    handles is re-sent upstream by the mock. The mock handles a host when it has
    at least one mocked URL, or when any regex pattern is registered. The
    client's own ``ssl=`` options do not apply to that upstream connection: it
    uses default certificate verification, or the ``passthrough_ssl`` context if
    one is given. Hosts the mock does not handle connect directly with the
    client's own TLS settings.


Serving over HTTPS (real TLS)
-----------------------------

Pass an :class:`ssl.SSLContext` as ``server_ssl`` to make the mock server speak
real TLS. :attr:`~aiointercept.aiointercept.server_url` then starts with
``https://``. The certificate must be trusted by the client. `trustme
<https://trustme.readthedocs.io>`_ makes this easy; install it yourself
(``pip install trustme``), it is not a dependency of aiointercept.

.. code-block:: python

    import ssl

    import aiohttp
    import trustme

    from aiointercept import aiointercept

    ca = trustme.CA()
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    # The mock listens on 127.0.0.1, so the certificate must be issued for it.
    ca.issue_cert("127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)

    async with aiointercept(server_ssl=server_ctx) as m:
        m.get(f"{m.server_url}/users", payload=[{"id": 1}])
        async with aiohttp.ClientSession() as session:
            resp = await session.get(f"{m.server_url}/users", ssl=client_ctx)

Instead of passing ``ssl=client_ctx`` on every request you can create the
session with ``aiohttp.TCPConnector(ssl=client_ctx)``.

.. note::
    ``server_ssl`` is only supported with ``mock_external_urls=False``;
    combining it with ``mock_external_urls=True`` raises :class:`ValueError`.
    With interception enabled, HTTPS requests to intercepted hosts are still
    served by stripping TLS.

Stopping with requests still in flight
--------------------------------------

When the mock stops (leaving ``async with`` or calling ``stop()``), handlers
that are still running get ``shutdown_timeout`` seconds (default ``0.5``) to
finish. Then they are cancelled and aiohttp waits the same time again, so
stopping takes at most about twice ``shutdown_timeout``. A handler is still
running when the client keeps its connection open, for example with an
endless or unread streaming response, or while it waits on a slow callback.
A client whose response is cut off this way gets a ``ClientConnectionError``.

Raise ``shutdown_timeout`` if your code still has requests in flight when the
mock stops and you need them to complete. The value is passed as is to
aiohttp's ``AppRunner``:

.. code-block:: python

    async with aiointercept(shutdown_timeout=5) as m:
        ...

Async callbacks run on the test's event loop, so they run to the end even when
their handler is cancelled; only the response to the client is lost.

Registering mock responses
--------------------------

``add(url, method, ...)``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    m.add(
        url,                    # str | yarl.URL | re.Pattern
        method="GET",           # HTTP method (case-insensitive)
        status=200,
        body=b"",               # raw response body (str is UTF-8 encoded;
                                # an AsyncIterable[bytes] streams chunked)
        json=None,              # serialized to JSON, overrides body
        payload=None,           # alias for json
        headers=None,           # extra response headers
        content_type=None,      # overrides Content-Type
        repeat=False,           # True = infinite; int N = exactly N times
        callback=None,          # callable or coroutine -> CallbackResult
        reason=None,            # HTTP reason phrase
        exception=None,         # truthy -> close connection (ClientConnectionError)
    )

HTTP method shortcuts
~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    m.get(url, **kwargs)
    m.post(url, **kwargs)
    m.put(url, **kwargs)
    m.patch(url, **kwargs)
    m.delete(url, **kwargs)
    m.head(url, **kwargs)
    m.options(url, **kwargs)

All shortcuts forward their keyword arguments to
:meth:`~aiointercept.aiointercept.add`.

Regex patterns
~~~~~~~~~~~~~~~

Pass a compiled :class:`re.Pattern` to match a family of URLs:

.. code-block:: python

    import re

    pattern = re.compile(r"^https://api\.example\.com/users/\d+$")
    m.get(pattern, payload={"id": 1, "name": "Alice"})

    # Matches https://api.example.com/users/1, /users/42, etc.

The scheme is part of the match: ``^http://`` does not match an ``https://``
request. Use ``https?://`` to accept both.

.. note::

   Patterns are matched against the URL without a default port: aiohttp never puts
   ``:80`` or ``:443`` in the ``Host`` header, so a pattern containing them never
   matches. Write ``https://api.example.com/...``, not ``https://api.example.com:443/...``.

Repeat and response queuing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    # Respond to every request (indefinite):
    m.get(url, repeat=True, payload={"ok": True})

    # Respond exactly 3 times, then raise ClientConnectionError:
    m.get(url, repeat=3, status=200)

    # Queue different responses by calling add() multiple times:
    m.post(url, status=201, payload={"created": True})
    m.post(url, status=409, payload={"error": "conflict"})
    # First POST -> 201, second POST -> 409, third POST -> ClientConnectionError

A request uses up its response when it matches, before any callback runs, even if the callback then fails.

.. note::

   aiohttp retries idempotent methods (GET, HEAD, OPTIONS, TRACE, PUT, DELETE) once
   after a disconnect. An ``exception=True`` registration followed by a success needs
   ``repeat=2`` to make the first call raise, and an unmatched GET is recorded twice.
   See the migration guide (``MIGRATING.md``, "Automatic retries of idempotent
   requests") for details and workarounds.

When several registrations match a request, whether exact URLs or regex patterns,
they are served in registration order. A ``repeat=True`` registration is never used
up, so register specific URLs before a catch-all pattern:

.. code-block:: python

    m.get("https://api.example.com/users/1", payload={"id": 1}, repeat=True)
    m.get(re.compile(r"^https://api\.example\.com/"), status=404, repeat=True)


Streaming response bodies
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Pass an ``AsyncIterable[bytes]`` (e.g. an async generator) as ``body`` to stream
the response chunk by chunk. aiohttp wraps it in an ``AsyncIterablePayload`` and
sends the chunks with chunked transfer encoding, so the client receives each
piece as it is written — handy for mocking server-sent events or
OpenAI-style streaming endpoints.

.. code-block:: python

    async def event_stream():
        yield b'data: {"delta": "Hello"}\n\n'
        yield b'data: {"delta": " world"}\n\n'
        yield b"data: [DONE]\n\n"

    async with aiointercept(mock_external_urls=True) as m:
        # body defaults to Content-Type: application/json — set content_type
        # explicitly so the mock matches what a real SSE endpoint returns.
        m.get(
            "https://api.openai.com/v1/stream",
            body=event_stream(),
            content_type="text/event-stream",
        )

        async with aiohttp.ClientSession() as session:
            resp = await session.get("https://api.openai.com/v1/stream")
            async for chunk in resp.content.iter_any():
                handle(chunk)   # each yielded piece arrives as it is written

.. note::

   The async iterator is drained once. Combined with ``repeat`` only the first
   response carries the body and later ones come back empty, so register a fresh
   iterator per expected request instead.


Callbacks
---------

Use a callback when the response depends on the request:

.. code-block:: python

    from aiointercept import aiointercept, CallbackResult

    def echo_callback(url, *, headers, query, json, **kwargs):
        return CallbackResult(status=200, payload={"echo": json})

    async def test_echo():
        async with aiointercept() as m:
            m.post(f"{m.server_url}/echo", callback=echo_callback)
            ...

Async callbacks are also supported:

.. code-block:: python

    async def async_callback(url, **kwargs):
        await asyncio.sleep(10)
        return CallbackResult(body=b"async response")

    async def test_slow():
        async with aiointercept() as m:
            m.get(f"{m.server_url}/slow", callback=async_callback)
            ...

A callback returns a :class:`~aiointercept.CallbackResult`:

.. list-table::
   :header-rows: 1
   :widths: 18 22 14 46

   * - Field
     - Type
     - Default
     - Description
   * - ``status``
     - ``int``
     - ``200``
     - Response status code
   * - ``body``
     - ``str | bytes``
     - ``""``
     - Raw response body
   * - ``payload``
     - ``Any``
     - ``None``
     - Response body serialized to JSON (overrides ``body``)
   * - ``headers``
     - ``dict[str, str] | None``
     - ``None``
     - Extra response headers
   * - ``content_type``
     - ``str``
     - ``"application/json"``
     - ``Content-Type`` header
   * - ``reason``
     - ``str | None``
     - ``None``
     - HTTP reason phrase


Passthrough
-----------

Let specific hosts or all unmatched requests reach the real network. Only
available with ``mock_external_urls=True``.

.. code-block:: python

    # Specific hosts bypass the mock:
    async with aiointercept(
        mock_external_urls=True,
        passthrough=["real-api.example.com"],
    ) as m:
        m.get("https://mocked.example.com/data", payload={"mocked": True})
        # Requests to real-api.example.com go to the real server. Entries are
        # hosts, so every port and path on that host passes through.

    # All unmatched requests go to the real server:
    async with aiointercept(
        mock_external_urls=True,
        passthrough_unmatched=True,
    ) as m:
        m.get("https://mocked.example.com/data", payload={"mocked": True})
        # Any other URL is proxied to the real network.

.. warning::

   Passthrough requests reach the real network with their original headers —
   including any ``Authorization`` or ``Cookie`` values. With
   ``passthrough_unmatched=True``, a typo'd URL in a test can silently send
   real credentials to a real server instead of failing.


Inspecting requests
-------------------

All intercepted requests are stored in ``m.requests``, keyed by
``(METHOD, normalized_url)``:

.. code-block:: python

    from yarl import URL

    key = ("POST", URL("https://api.example.com/orders"))
    req = m.requests[key][-1]   # most recent request to this URL

    req.captured_body            # raw bytes body
    req.kwargs["json"]           # parsed JSON body (or None)
    req.kwargs["query"]          # dict[str, list[str]] - preserves duplicate keys
    req.kwargs["headers"]        # raw request headers (multidict)

URLs are normalized: fragments are stripped and query parameters are sorted.

For cross-URL ordering, ``m.ordered_requests`` is a flat list of
``(key, request)`` tuples in the order they arrived:

.. code-block:: python

    # Iterate all requests in arrival order:
    for (method, url), req in m.ordered_requests:
        print(method, url, req.kwargs["json"])

    # Quick helpers built on top of ordered_requests:
    m.call_count    # int — total requests across all URLs
    m.last_request  # AiointerceptRequest | None — the most recent request

Per-handler call counts
-----------------------

Every registration call (``m.add``, ``m.get``, ``m.post``, etc.) returns a
:class:`~aiointercept.MockResponse` whose ``call_count`` attribute increments
each time that specific mock is matched:

.. code-block:: python

    rsp = m.get("https://api.example.com/items", payload=[])
    rsp2 = m.post("https://api.example.com/items", status=201)

    await session.get("https://api.example.com/items")
    await session.get("https://api.example.com/items")
    await session.post("https://api.example.com/items", json={"name": "foo"})

    assert rsp.call_count == 2
    assert rsp2.call_count == 1

With ``repeat=N``, all N slots share the same :class:`~aiointercept.MockResponse`
object, so ``call_count`` correctly accumulates across every matching request
regardless of how many slots remain.


Constructor parameters
----------------------

.. list-table::
   :header-rows: 1
   :widths: 22 18 12 48

   * - Parameter
     - Type
     - Default
     - Description
   * - ``mock_external_urls``
     - ``bool``
     - ``False``
     - When ``True``, patches the DNS resolver so external URLs are
       intercepted. When ``False``, only requests to ``m.server_url`` are
       intercepted.
   * - ``passthrough``
     - ``list[str] | None``
     - ``None``
     - Hosts whose requests bypass the mock and reach the real network. Entries
       must be hosts (including bracketed IPv6), without ports or URLs. Every
       port and path on that host passes through; invalid entries raise
       ``ValueError``. Requires ``mock_external_urls=True``.
   * - ``passthrough_unmatched``
     - ``bool``
     - ``False``
     - Proxy all unmatched requests to the real network. Requires
       ``mock_external_urls=True``.
   * - ``passthrough_ssl``
     - ``ssl.SSLContext | None``
     - ``None``
     - Client-side TLS context the mock uses when it proxies an unmatched
       request upstream (for a private CA or client certificate): unmatched
       paths on a host with at least one mocked URL, or any host once a regex
       pattern is registered. Default is normal certificate verification. Does
       not apply to hosts the mock never handles, such as hosts in
       ``passthrough``, which connect directly with the client's own TLS
       settings. Requires ``passthrough_unmatched=True``.
   * - ``param``
     - ``str | None``
     - ``None``
     - Kwarg name under which the mock is injected when used as a decorator.
