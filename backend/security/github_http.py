# Copyright (c) 2026 Elink contributors
"""HTTPS transport for trusted GitHub release and build assets."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

if TYPE_CHECKING:
    from http.client import HTTPMessage, HTTPResponse
    from typing import IO
    from urllib.request import OpenerDirector

_RELEASE_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
})


def _allowed_url(url: str, hosts: frozenset[str]) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and port in {None, 443}
        and parts.hostname in hosts
    )


class _TrustedRedirects(HTTPRedirectHandler):
    def __init__(self, hosts: frozenset[str]) -> None:
        self._hosts = hosts

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        if not _allowed_url(newurl, self._hosts):
            fp.close()
            reason = "更新重定向来源无效"
            raise ValueError(reason)
        # urllib reopens the redirected request with the original timeout.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@cache
def _opener(hosts: frozenset[str]) -> OpenerDirector:
    return build_opener(_TrustedRedirects(hosts))


def open_github(
    url: str,
    *,
    hosts: frozenset[str] = _RELEASE_HOSTS,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> HTTPResponse:
    """Open only allowlisted GitHub HTTPS URLs, including redirects.

    Returns:
        The HTTPS response, to be closed by the caller.

    Raises:
        ValueError: If the initial URL or a redirect is not allowed.
        HTTPError: If the server rejects the request.

    """
    if not _allowed_url(url, hosts):
        reason = "更新下载来源无效"
        raise ValueError(reason)
    request = Request(url, headers=headers if headers is not None else {})
    try:
        # Only HTTPSHandler can serve the validated request and its redirects.
        response: HTTPResponse = _opener(hosts).open(request, timeout=timeout)
    except HTTPError as exc:
        exc.close()
        raise
    return response
