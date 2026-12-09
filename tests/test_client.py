import httpx
import pytest

from app.cin7.client import Cin7AuthError, Cin7Client, Cin7Error, Cin7RateLimited, RateLimiter
from app.config import Settings


class NoLimit:
    def acquire(self):
        pass


def make_client(handler, page_size=2):
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.cin7.com/api/v1/")
    settings = Settings(cin7_page_size=page_size)
    return Cin7Client(settings, http=http, limiter=NoLimit(), sleep=lambda s: None)


def test_rate_limiter_enforces_per_second_and_per_minute():
    t = [0.0]
    limiter = RateLimiter([(1.0, 3), (60.0, 5)], clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    stamps = []
    for _ in range(7):
        limiter.acquire()
        stamps.append(t[0])
    assert stamps[:3] == [0.0, 0.0, 0.0]
    assert stamps[3] == pytest.approx(1.0)  # 4th waits for the 1s window
    assert stamps[5] == pytest.approx(60.0)  # 6th waits for the 60s window


def test_paginate_walks_pages_and_sends_filters():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        page = int(request.url.params["page"])
        data = {1: [{"id": 1}, {"id": 2}], 2: [{"id": 3}]}.get(page, [])
        return httpx.Response(200, json=data)

    client = make_client(handler)
    pages = list(client.paginate("Products", where="modifiedDate>'2026-01-01T00:00:00Z'", order="id"))
    assert pages == [[{"id": 1}, {"id": 2}], [{"id": 3}]]
    assert seen[0] == {"page": "1", "rows": "2", "where": "modifiedDate>'2026-01-01T00:00:00Z'", "order": "id"}
    assert client.calls == 2  # stopped on the short page, no extra empty call


def test_retries_on_429_and_5xx():
    responses = iter([httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(503), httpx.Response(200, json=[])])
    client = make_client(lambda r: next(responses))
    assert client.get("Products") == []
    assert client.calls == 3


def test_auth_error_fails_fast():
    client = make_client(lambda r: httpx.Response(401))
    with pytest.raises(Cin7AuthError):
        client.get("Products")
    assert client.calls == 1


def test_gives_up_after_max_retries():
    client = make_client(lambda r: httpx.Response(500))
    with pytest.raises(Cin7Error):
        client.get("Products")


def test_long_retry_after_fails_fast_instead_of_sleeping():
    slept = []
    http = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "56908"})),
        base_url="https://api.cin7.com/api/v1/",
    )
    client = Cin7Client(Settings(), http=http, limiter=NoLimit(), sleep=slept.append)
    with pytest.raises(Cin7RateLimited) as exc:
        client.get("Products")
    assert exc.value.retry_after_seconds == 56908
    assert slept == [] and client.calls == 1
