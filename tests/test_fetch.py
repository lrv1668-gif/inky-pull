import threading
from datetime import UTC, datetime

import httpx
import pytest
import respx
from conftest import gradient, png_bytes
from PIL import Image

import inkypull.fetch as fetch_module
from inkypull.fetch import FetchError, Poller, parse_retry_after

URL = "http://frame.example.com/frame.png"


def _png(**headers):
    return httpx.Response(
        200, content=png_bytes(gradient()), headers={"content-type": "image/png", **headers}
    )


@respx.mock
def test_fetch_sends_etag_and_treats_304_as_unchanged(client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"v1"'), httpx.Response(304)])
    poller = Poller(client)
    assert poller.fetch(URL) is not None
    assert poller.fetch(URL) is None
    assert route.calls[1].request.headers["if-none-match"] == '"v1"'


@respx.mock
def test_fetch_sends_last_modified(client):
    stamp = "Wed, 21 Oct 2026 07:28:00 GMT"
    route = respx.get(URL).mock(side_effect=[_png(**{"last-modified": stamp}), httpx.Response(304)])
    poller = Poller(client)
    poller.fetch(URL)
    poller.fetch(URL)
    assert route.calls[1].request.headers["if-modified-since"] == stamp


@respx.mock
def test_fetch_same_bytes_without_validators_is_unchanged(client):
    respx.get(URL).mock(side_effect=[_png(), _png()])
    poller = Poller(client)
    assert poller.fetch(URL) is not None
    assert poller.fetch(URL) is None


@respx.mock
def test_fetch_force_skips_validators_and_returns_image(client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"v1"'), _png(etag='"v1"')])
    poller = Poller(client)
    poller.fetch(URL)
    assert poller.fetch(URL, force=True) is not None
    assert "if-none-match" not in route.calls[1].request.headers


@respx.mock
def test_fetch_forget_downloads_in_full(client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"v1"'), _png(etag='"v1"')])
    poller = Poller(client)
    poller.fetch(URL)
    poller.forget(URL)
    assert poller.fetch(URL) is not None
    assert "if-none-match" not in route.calls[1].request.headers


@respx.mock
def test_fetch_rejects_html(client):
    respx.get(URL).mock(return_value=httpx.Response(200, html="<h1>hi</h1>"))
    with pytest.raises(FetchError, match="text/html, not an image"):
        Poller(client).fetch(URL)


@respx.mock
def test_fetch_rejects_corrupt_image(client):
    respx.get(URL).mock(
        return_value=httpx.Response(200, content=b"nope", headers={"content-type": "image/png"})
    )
    with pytest.raises(FetchError, match="can't read"):
        Poller(client).fetch(URL)


@respx.mock
def test_fetch_http_error_and_connection_error(client):
    respx.get(URL).mock(side_effect=[httpx.Response(503), httpx.ConnectError("refused")])
    poller = Poller(client)
    with pytest.raises(FetchError, match="HTTP 503"):
        poller.fetch(URL)
    with pytest.raises(FetchError, match="couldn't reach"):
        poller.fetch(URL)


@respx.mock
def test_fetch_sends_configured_headers(client):
    route = respx.get(URL).mock(return_value=_png())
    Poller(client, headers={"Authorization": "Bearer test"}).fetch(URL)
    assert route.calls[0].request.headers["authorization"] == "Bearer test"


@respx.mock
def test_export_restore_round_trips(client):
    respx.get(URL).mock(side_effect=[_png(etag='"v1"'), httpx.Response(304)])
    first = Poller(client)
    first.fetch(URL)
    second = Poller(client)
    second.restore(first.export())
    assert second.fetch(URL) is None


@respx.mock
def test_fetch_long_poll_sends_wait_only_when_conditional(client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"v1"'), httpx.Response(304)])
    poller = Poller(client)
    poller.fetch(URL, wait=90)
    poller.fetch(URL, wait=90)
    assert "wait" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["wait"] == "90"


@respx.mock
def test_fetch_long_poll_keeps_the_urls_own_query(client):
    url = URL + "?mode=daily"
    route = respx.get(url__startswith=URL).mock(
        side_effect=[_png(etag='"v1"'), httpx.Response(304)]
    )
    poller = Poller(client)
    poller.fetch(url, wait=90)
    poller.fetch(url, wait=90)
    params = route.calls[1].request.url.params
    assert params["mode"] == "daily" and params["wait"] == "90"


@respx.mock
def test_fetch_force_never_long_polls(client):
    route = respx.get(URL).mock(return_value=_png(etag='"v1"'))
    poller = Poller(client)
    poller.fetch(URL)
    poller.fetch(URL, force=True, wait=90)
    assert "wait" not in route.calls[1].request.url.params


@respx.mock
def test_fetch_records_retry_after(client):
    respx.get(URL).mock(
        side_effect=[_png(etag='"v1"', **{"retry-after": "630"}), httpx.ConnectError("down")]
    )
    poller = Poller(client)
    poller.fetch(URL)
    assert poller.retry_after == 630
    with pytest.raises(FetchError):
        poller.fetch(URL)
    assert poller.retry_after is None


def test_parse_retry_after_seconds_and_dates():
    now = datetime(2026, 10, 21, 7, 28, tzinfo=UTC)
    assert parse_retry_after("120") == 120
    assert parse_retry_after("Wed, 21 Oct 2026 07:30:00 GMT", now) == 120
    assert parse_retry_after("Wed, 21 Oct 2026 07:00:00 GMT", now) == 0
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None


def test_parse_retry_after_rejects_junk():
    for value in ("²", "１２", "-5", "1.5", "   ", "Wed, 99 Foo 2026 07:30:00 GMT"):
        assert parse_retry_after(value) is None, value


@respx.mock
def test_fetch_survives_a_bad_retry_after_on_304(client):
    bad = httpx.Response(304, headers=[(b"retry-after", "²".encode())])
    respx.get(URL).mock(side_effect=[_png(etag='"v1"'), bad])
    poller = Poller(client)
    poller.fetch(URL)
    assert poller.fetch(URL) is None
    assert poller.retry_after is None


@respx.mock
def test_fetch_records_retry_after_on_an_error_status(client):
    respx.get(URL).mock(return_value=httpx.Response(503, headers={"retry-after": "120"}))
    poller = Poller(client)
    with pytest.raises(FetchError, match="HTTP 503"):
        poller.fetch(URL)
    assert poller.retry_after == 120


@respx.mock
def test_fetch_ignores_a_non_ascii_etag(client):
    first = httpx.Response(
        200,
        content=png_bytes(gradient()),
        headers=[(b"content-type", b"image/png"), (b"etag", '"é"'.encode())],
    )
    route = respx.get(URL).mock(side_effect=[first, _png()])
    poller = Poller(client)
    poller.fetch(URL)
    assert poller.fetch(URL) is None
    assert "if-none-match" not in route.calls[1].request.headers


@respx.mock
def test_fetch_wraps_any_pillow_error(client, monkeypatch):
    # DecompressionBombError isn't an OSError
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    respx.get(URL).mock(return_value=_png())
    with pytest.raises(FetchError, match=f"{URL} returned an image Pillow can't read"):
        Poller(client).fetch(URL)


@pytest.mark.parametrize("length", ["5000", "9" * 5000])  # too long for int() to parse
@respx.mock
def test_fetch_rejects_a_large_content_length_before_reading(client, length):
    respx.get(URL).mock(
        return_value=httpx.Response(
            200, content=b"tiny", headers={"content-type": "image/png", "content-length": length}
        )
    )
    with pytest.raises(FetchError, match="larger than 1000 bytes"):
        Poller(client, max_bytes=1000).fetch(URL)


@respx.mock
def test_fetch_stops_reading_a_large_chunked_body(client):
    chunks = iter([b"x" * 1024] * 10)
    respx.get(URL).mock(
        return_value=httpx.Response(200, content=chunks, headers={"content-type": "image/png"})
    )
    with pytest.raises(FetchError, match="larger than 4096 bytes"):
        Poller(client, max_bytes=4096).fetch(URL)
    assert next(chunks, None) is not None  # stopped early instead of draining the body


@respx.mock
def test_fetch_accepts_a_body_at_the_limit(client):
    body = png_bytes(gradient())
    respx.get(URL).mock(
        return_value=httpx.Response(
            200, content=iter([body]), headers={"content-type": "image/png"}
        )
    )
    assert Poller(client, max_bytes=len(body)).fetch(URL) is not None


@respx.mock
def test_export_is_not_blocked_by_a_fetch_in_flight(client):
    entered, release = threading.Event(), threading.Event()

    def held(request):
        entered.set()
        release.wait(5)
        return _png(etag='"v1"')

    respx.get(URL).mock(side_effect=held)
    poller = Poller(client)
    poller.restore({"http://other.example.com/": {"etag": '"a"'}})
    worker = threading.Thread(target=poller.fetch, args=(URL,))
    worker.start()
    result = {}
    try:
        assert entered.wait(5)
        exporter = threading.Thread(target=lambda: result.update(poller.export()))
        exporter.start()
        exporter.join(2)
        assert not exporter.is_alive(), "export waited for the HTTP request"
    finally:
        release.set()
        worker.join(5)
    assert set(result) == {"http://other.example.com/"}
    assert set(poller.export()) == {"http://other.example.com/", URL}


@respx.mock
def test_export_while_another_thread_fetches_a_new_url(client, monkeypatch):
    # A fetch on another thread adds a URL while export is walking the validators
    respx.get(URL).mock(return_value=_png(etag='"v1"'))
    poller = Poller(client)
    poller.restore({f"http://other.example.com/{i}": {"etag": '"a"'} for i in range(3)})
    real_asdict, fetches = fetch_module.asdict, []

    def asdict_during_a_fetch(v):
        if not fetches:
            fetches.append(threading.Thread(target=poller.fetch, args=(URL,)))
            fetches[0].start()
            fetches[0].join(0.5)
        return real_asdict(v)

    monkeypatch.setattr(fetch_module, "asdict", asdict_during_a_fetch)
    snapshot = poller.export()
    fetches[0].join(5)
    assert len(snapshot) == 3
    assert URL in poller.export()
