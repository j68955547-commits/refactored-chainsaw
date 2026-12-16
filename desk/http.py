"""Small HTTPS client. Only the public hosts the desk is allowed to read."""

from __future__ import annotations

import json
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from desk.errors import TransportError

USER_AGENT = "solana-trading-desk/0.1 (read-only)"
_MAX_BYTES = 2_000_000


def _check_url(url: str, allowed_hosts: frozenset[str]) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise TransportError("https required")
    if parsed.username or parsed.password:
        raise TransportError("refusing credentials in url")
    if parsed.hostname not in allowed_hosts:
        raise TransportError("host is not a public read-only source")


def get_json(url: str, *, allowed_hosts: frozenset[str], timeout: float = 10.0) -> object:
    _check_url(url, allowed_hosts)
    request = Request(
        url,
        headers={"accept": "application/json", "user-agent": USER_AGENT},
        method="GET",
    )
    return _read(request, allowed_hosts, timeout)


def post_json(
    url: str,
    payload: dict[str, object],
    *,
    allowed_hosts: frozenset[str],
    timeout: float = 10.0,
) -> object:
    method = str(payload.get("method", ""))
    if method not in {"getTransaction", "getAccountInfo"}:
        raise TransportError("rpc method refused")
    _check_url(url, allowed_hosts)
    body = json.dumps(payload).encode()
    request = Request(
        url,
        data=body,
        headers={
            "accept": "application/json",
            "content-type": "application/json",
            "user-agent": USER_AGENT,
        },
        method="POST",
    )
    return _read(request, allowed_hosts, timeout)


def _read(request: Request, allowed_hosts: frozenset[str], timeout: float) -> object:
    try:
        with urlopen(request, timeout=timeout) as response:
            final = urlparse(response.geturl())
            if final.hostname not in allowed_hosts:
                raise TransportError("redirect host refused")
            raw = response.read(_MAX_BYTES + 1)
    except TransportError:
        raise
    except HTTPError as exc:
        raise TransportError(f"http {exc.code}") from exc
    except URLError as exc:
        raise TransportError("connection failed") from exc
    except TimeoutError as exc:
        raise TransportError("timeout") from exc
    except OSError as exc:
        raise TransportError("connection failed") from exc
    if len(raw) > _MAX_BYTES:
        raise TransportError("response too large")
    try:
        return json.loads(raw.decode("utf-8"), parse_float=Decimal)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise TransportError("invalid json") from exc
