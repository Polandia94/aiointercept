import typing

from multidict import MultiDict
from yarl import URL


def normalize_host(host: str) -> str:
    """Strip trailing dots as aiohttp does when building the Host header."""
    return host.rstrip(".")


def normalize_url(url: "URL | str") -> URL:
    """Normalize url to make comparisons."""
    url = URL(url)
    if url.fragment:
        url = url.with_fragment(None)
    # yarl prints but does not equate an explicit default port (":80" on http).
    if url.explicit_port is not None and url.is_default_port():
        url = url.with_port(None)
    sorted_query = sorted(url.query.items())
    # Normalize "http://host" and "http://host/" to the same key.
    if host := url.raw_host:
        if (normalized_host := normalize_host(host)) != host:
            url = url.with_host(normalized_host)
        url = url.with_path(url.raw_path or "/", encoded=True)
    return url.with_query(sorted_query)


def merge_params(url: URL | str, params: typing.Mapping[str, str] | None = None) -> URL:
    url = URL(url)
    if params:
        query_params = MultiDict(url.query)
        query_params.extend(url.with_query(params).query)
        return url.with_query(query_params)
    return url
