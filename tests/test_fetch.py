import gzip
import io
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import httpx
import pytest
import respx
from conftest import gradient, png_bytes
from PIL import Image, ImageFile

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
    assert params["mode"] == "daily"
    assert params["wait"] == "90"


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
    for value in ("²", "\uff11\uff12", "-5", "1.5", "   ", "Wed, 99 Foo 2026 07:30:00 GMT"):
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


@respx.mock
def test_retry_after_is_per_thread(client):
    respx.get(URL).mock(return_value=_png(**{"retry-after": "30"}))
    other = "http://other.example.com/frame.png"
    respx.get(other).mock(return_value=_png(**{"retry-after": "120"}))
    poller = Poller(client)
    poller.fetch(URL)
    button = threading.Thread(target=poller.fetch, args=(other,))
    button.start()
    button.join(5)
    assert poller.retry_after == 30


@respx.mock
def test_fetch_follows_a_redirect_like_httpx():
    moved = "http://cdn.example.com/frame.png"
    respx.get(URL).mock(return_value=httpx.Response(302, headers={"location": moved}))
    route = respx.get(moved).mock(return_value=_png())
    with httpx.Client() as client:
        poller = Poller(client, headers={"Authorization": "Bearer test"}, timeout=7)
        assert poller.fetch(URL) is not None
    hop = route.calls[0].request
    assert hop.method == "GET"
    assert "authorization" not in hop.headers  # dropped on a cross-origin hop
    assert hop.extensions["timeout"]["read"] == 7


@respx.mock
def test_fetch_cross_origin_hop_does_not_get_the_client_auth():
    moved = "http://cdn.example.com/frame.png"
    first = respx.get(URL).mock(return_value=httpx.Response(302, headers={"location": moved}))
    hop = respx.get(moved).mock(return_value=_png())
    with httpx.Client(auth=("u", "p")) as client:
        assert Poller(client).fetch(URL) is not None
    assert "authorization" in first.calls[0].request.headers
    assert "authorization" not in hop.calls[0].request.headers


@respx.mock
def test_fetch_never_reads_a_large_redirect_body(client):
    chunks = iter([b"x" * 1024] * 10)
    respx.get(URL).mock(
        return_value=httpx.Response(302, content=chunks, headers={"location": "/moved.png"})
    )
    respx.get("http://frame.example.com/moved.png").mock(return_value=_png())
    assert Poller(client).fetch(URL) is not None
    assert len(list(chunks)) == 10


@respx.mock
def test_fetch_stops_after_too_many_redirects():
    route = respx.get(URL).mock(return_value=httpx.Response(302, headers={"location": URL}))
    with httpx.Client(max_redirects=3) as client, pytest.raises(FetchError, match="more than 3"):
        Poller(client).fetch(URL)
    assert route.call_count == 4


@respx.mock
def test_fetch_asks_for_and_accepts_only_uncompressed_bodies(client):
    zipped = httpx.Response(
        200,
        content=gzip.compress(png_bytes(gradient())),
        headers={"content-type": "image/png", "content-encoding": "gzip"},
    )
    route = respx.get(URL).mock(side_effect=[_png(), zipped])
    poller = Poller(client)
    poller.fetch(URL)
    assert route.calls[0].request.headers["accept-encoding"] == "identity"
    with pytest.raises(FetchError, match="gzip-compressed"):
        poller.fetch(URL, force=True)


@respx.mock
def test_fetch_always_asks_for_identity_encoding(client):
    route = respx.get(URL).mock(return_value=_png())
    Poller(client, headers={"accept-encoding": "br"}).fetch(URL)
    assert route.calls[0].request.headers["accept-encoding"] == "identity"


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    connections = 0


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive
    image = png_bytes(gradient())
    routes: ClassVar[dict] = {
        "/same.png": (304, "image/png", b""),
        "/error.png": (503, "text/plain", b"try later"),
        "/page.png": (200, "text/html", b"<h1>hi</h1>"),
        "/hop.png": (302, "text/plain", b"moved"),
        "/frame.png": (200, "image/png", image),
    }

    def setup(self):
        super().setup()
        self.server.connections += 1

    def do_GET(self):
        status, content_type, body = self.routes[self.path]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if status == 302:
            self.send_header("Location", "/frame.png")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_fetch_reuses_the_connection_after_responses_it_doesnt_use():
    server = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with httpx.Client() as client:
            poller = Poller(client)
            poller.restore({f"{base}/same.png": {"etag": '"1"'}})
            for _ in range(3):
                assert poller.fetch(f"{base}/same.png") is None
            for path in ("/error.png", "/page.png"):
                with pytest.raises(FetchError):
                    poller.fetch(base + path)
            assert poller.fetch(f"{base}/hop.png") is not None
    finally:
        server.shutdown()
        server.server_close()
    assert server.connections == 1


def _jpeg(size, format="JPEG", **params):
    buf = io.BytesIO()
    Image.new("RGB", size, (128, 128, 128)).save(buf, format, **params)
    return httpx.Response(200, content=buf.getvalue(), headers={"content-type": "image/jpeg"})


@respx.mock
def test_fetch_refuses_too_many_pixels_before_decoding(client, monkeypatch):
    loads, real_load = [], ImageFile.ImageFile.load

    def load(self):
        loads.append(self.size)
        return real_load(self)

    monkeypatch.setattr(ImageFile.ImageFile, "load", load)
    respx.get(URL).mock(return_value=_png())
    with pytest.raises(FetchError, match="320x240 image; the most we decode is 76799 pixels"):
        Poller(client, max_pixels=320 * 240 - 1).fetch(URL)
    assert loads == []


@respx.mock
def test_fetch_accepts_an_image_at_the_pixel_limit(client):
    respx.get(URL).mock(return_value=_png())
    assert Poller(client, max_pixels=320 * 240).fetch(URL).image.size == (320, 240)


@pytest.mark.parametrize(
    ("size", "drafted"),
    [
        ((640, 400), (320, 200)),
        ((400, 640), (200, 320)),
        ((400, 300), (200, 150)),  # under twice the target, but over the pixel limit
    ],
)
@respx.mock
def test_fetch_decodes_a_large_jpeg_at_reduced_scale(client, monkeypatch, size, drafted):
    monkeypatch.setattr(fetch_module, "JPEG_DRAFT", (300, 200))
    respx.get(URL).mock(return_value=_jpeg(size))
    assert Poller(client, max_pixels=100_000).fetch(URL).image.size == drafted


@respx.mock
def test_fetch_drafts_an_mpo_like_a_jpeg(client, monkeypatch):
    # Phones and cameras often embed a preview image, which makes the file an MPO
    monkeypatch.setattr(fetch_module, "JPEG_DRAFT", (300, 200))
    mpo = _jpeg((640, 400), "MPO", save_all=True, append_images=[Image.new("RGB", (64, 40))])
    respx.get(URL).mock(return_value=mpo)
    fetched = Poller(client, max_pixels=100_000).fetch(URL)
    assert (fetched.image.format, fetched.image.size) == ("MPO", (320, 200))


@pytest.mark.parametrize(
    ("size", "drafted"),
    [((6000, 4000), (3000, 2000)), ((5472, 3648), (2736, 1824))],  # 24 and 20 MP photos
)
@respx.mock
def test_fetch_decodes_a_camera_photo_at_half_size(client, size, drafted):
    respx.get(URL).mock(return_value=_jpeg(size))
    assert Poller(client).fetch(URL).image.size == drafted
