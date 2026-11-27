import httpx
import pytest

from gobrrr.eod import EodAuthError, EodClient, EodError, RateLimiter

KEY = "SECRETKEY123"


def client_for(handler, **kwargs) -> EodClient:
    return EodClient(
        api_key=KEY,
        per_minute=1e9,
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
        **kwargs,
    )


def test_rate_limiter_spaces_calls_evenly():
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(per_minute=120, clock=lambda: now[0], sleep=sleep)
    for _ in range(4):
        limiter.wait()
    assert slept == pytest.approx([0.5, 0.5, 0.5])


def test_rate_limiter_does_not_bank_idle_time():
    now = [0.0]
    slept: list[float] = []
    limiter = RateLimiter(per_minute=60, clock=lambda: now[0], sleep=slept.append)
    limiter.wait()
    now[0] = 100.0  # a long idle gap must not allow a burst afterwards
    limiter.wait()
    limiter.wait()
    assert slept == pytest.approx([1.0])


def test_sends_key_and_params():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        seen["path"] = request.url.path
        return httpx.Response(200, json=[{"symbolCode": "A"}])

    rows = client_for(handler).quotes_for_day("NYSE", "2024-01-02")
    assert rows == [{"symbolCode": "A"}]
    assert seen == {"DateStamp": "2024-01-02", "apiKey": KEY, "path": "/Quote/List/NYSE"}


def test_retries_then_succeeds():
    statuses = iter([503, 429, 200])
    client = client_for(lambda r: httpx.Response(next(statuses), json=[1]))
    assert client.get("/x") == [1]
    assert client.calls == 3


def test_gives_up_after_retries():
    client = client_for(lambda r: httpx.Response(503), retries=2)
    with pytest.raises(EodError, match="gave up after 3 attempts .HTTP 503."):
        client.get("/x")


def test_unauthorized_is_not_retried():
    client = client_for(lambda r: httpx.Response(401))
    with pytest.raises(EodAuthError):
        client.get("/x")
    assert client.calls == 1


@pytest.mark.parametrize("response", [httpx.Response(404), httpx.Response(200, content=b"  ")])
def test_no_data_is_an_empty_list(response):
    assert client_for(lambda r: response).get("/x") == []


def test_non_json_body_is_an_error():
    with pytest.raises(EodError, match="not JSON"):
        client_for(lambda r: httpx.Response(200, content=b"<html>")).get("/x")


def test_key_never_appears_in_errors():
    def boom(request: httpx.Request) -> httpx.Response:
        # httpx puts the full URL, key included, in its own error messages.
        raise httpx.ConnectError(f"failed to reach {request.url}")

    failures = [
        (boom, {}),
        (lambda r: httpx.Response(503), {}),
        (lambda r: httpx.Response(401), {}),
        (lambda r: httpx.Response(418), {}),
        (lambda r: httpx.Response(200, content=b"<html>"), {}),
    ]
    for handler, kwargs in failures:
        with pytest.raises(EodError) as caught:
            client_for(handler, retries=1, **kwargs).get("/Quote/List/NYSE")
        error = caught.value
        assert KEY not in str(error)
        assert error.__cause__ is None
        assert error.__suppress_context__ or error.__context__ is None
