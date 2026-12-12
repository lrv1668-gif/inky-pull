"""Conditional image fetching: only return an image when it actually changed."""

from __future__ import annotations

import contextlib
import hashlib
import io
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from PIL import Image, JpegImagePlugin

# The largest response body we'll read; the Pi Zero 2 W has 512 MB of RAM
MAX_BYTES = 32 * 1024 * 1024
# The most pixels we decode: a small PNG can expand to gigabytes, and Pillow's own limit
# (about 179M pixels) is far above what the Pi has
MAX_PIXELS = 16_000_000
# A JPEG at least twice this (long side, short side) decodes at 1/2, 1/4 or 1/8 scale,
# still at least this size: about twice the largest panel (1600x1200). One over
# MAX_PIXELS is scaled down as far as it takes to fit, even below this.
JPEG_DRAFT = (3000, 2000)
# A body we don't need (a redirect's, an error page) is read up to this size so the
# connection can be reused, and dropped with the connection when larger
DRAIN_BYTES = 64 * 1024


class FetchError(Exception):
    """The URL couldn't be fetched or didn't return a usable image."""


@dataclass
class Validators:
    etag: str | None = None
    last_modified: str | None = None
    digest: str | None = None


@dataclass
class Fetched:
    url: str
    image: Image.Image
    digest: str


class Poller:
    """Fetches image URLs with If-None-Match / If-Modified-Since.

    `fetch` returns None when the image is unchanged: either the server answered 304, or
    it sent the same bytes again (for servers that don't send validators). `retry_after`
    is the Retry-After in seconds (None without one) of the last fetch made by the thread
    reading it, whatever its outcome — the server saying when it's worth checking again.

    Safe to call from several threads: the validators are guarded by a lock, which is
    never held during a request, and `export` returns a snapshot.

    Bodies are read uncompressed (`Accept-Encoding: identity`) and at most `max_bytes`
    long, and redirects are followed without reading the redirect's body. An image over
    `max_pixels` is refused before it's decoded.
    """

    def __init__(
        self,
        client: httpx.Client,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        *,
        max_bytes: int = MAX_BYTES,
        max_pixels: int = MAX_PIXELS,
    ):
        self._client = client
        self._headers = dict(headers or {})
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._max_pixels = max_pixels
        self._lock = threading.Lock()
        self._validators: dict[str, Validators] = {}
        self._local = threading.local()

    @property
    def retry_after(self) -> float | None:
        return getattr(self._local, "retry_after", None)

    def fetch(self, url: str, *, force: bool = False, wait: float | None = None) -> Fetched | None:
        """`wait` (seconds) asks the server to long-poll: a conditional request gets `?wait=`,
        and a server that supports it holds the request until the image changes."""
        headers = httpx.Headers(self._headers)
        # A compressed body is decoded a whole chunk at a time, before the size cap, and
        # compressed replies are refused anyway, so a configured value could only cause failures.
        headers["Accept-Encoding"] = "identity"
        target = httpx.URL(url)
        with self._lock:
            known = self._validators.get(url)
        if known and not force:
            # A header value that isn't ASCII can't be sent back; the digest still works
            etag = known.etag if known.etag and known.etag.isascii() else None
            modified = known.last_modified
            modified = modified if modified and modified.isascii() else None
            if etag:
                headers["If-None-Match"] = etag
            if modified:
                headers["If-Modified-Since"] = modified
            if wait and (etag or modified):
                # Merged, not passed as params=, which would replace the URL's own query
                target = target.copy_merge_params({"wait": int(wait)})

        retry_after = None
        try:
            response = self._open(url, target, headers)
            try:
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                body = self._read(url, response, known)
            finally:
                response.close()
        except httpx.HTTPError as e:
            raise FetchError(f"couldn't reach {url}: {e}") from e
        finally:
            self._local.retry_after = retry_after
        if body is None:
            return None

        digest = hashlib.sha256(body).hexdigest()
        validators = Validators(
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            digest=digest,
        )
        if known and not force and known.digest == digest:
            with self._lock:
                self._validators[url] = validators
            return None

        try:
            image = self._decode(url, body)
        except FetchError:
            raise
        except Exception as e:  # Pillow raises more than OSError, e.g. DecompressionBombError
            raise FetchError(f"{url} returned an image Pillow can't read: {e}") from e

        with self._lock:
            self._validators[url] = validators
        return Fetched(url=url, image=image, digest=digest)

    def _decode(self, url: str, body: bytearray) -> Image.Image:
        """Decode `body`, refusing one over `max_pixels` before its pixels are read (open
        reads only the header). A large JPEG is decoded at reduced scale instead."""
        image = Image.open(io.BytesIO(body))
        if isinstance(image, JpegImagePlugin.JpegImageFile):  # MPO too
            image.draft("RGB", self._draft_size(*image.size))
        width, height = image.size
        if width * height > self._max_pixels:
            raise FetchError(
                f"{url} returned a {width}x{height} image; the most we decode is "
                f"{self._max_pixels} pixels"
            )
        image.load()
        return image

    def _draft_size(self, width: int, height: int) -> tuple[int, int]:
        """What to ask JPEG draft for: no smaller than JPEG_DRAFT (in the image's orientation),
        but small enough that the scale draft picks fits `max_pixels` when one of 1/2, 1/4,
        1/8 can. Draft only scales down when the image is at least twice the request."""
        long, short = JPEG_DRAFT
        target = (long, short) if width >= height else (short, long)
        fits = (s for s in (1, 2, 4, 8) if -(-width // s) * -(-height // s) <= self._max_pixels)
        scale = next(fits, 8)
        return (
            max(1, min(target[0], width // scale)),
            max(1, min(target[1], height // scale)),
        )

    def _open(self, url: str, target: httpx.URL, headers: httpx.Headers) -> httpx.Response:
        """Send the GET, following redirects here so that no redirect's body is read in full
        (httpx reads each one when it follows them itself)."""
        request = self._client.build_request("GET", target, headers=headers, timeout=self._timeout)
        response = self._client.send(request, stream=True, follow_redirects=False)
        hops = 0
        while response.next_request is not None:
            _drain(response)
            response.close()
            hops += 1
            if hops > self._client.max_redirects:
                raise FetchError(f"{url} redirected more than {self._client.max_redirects} times")
            # auth=None: the first send applied any client auth; httpx strips it on a cross-origin
            # hop, and send() would otherwise re-apply it.
            response = self._client.send(
                response.next_request, stream=True, follow_redirects=False, auth=None
            )
        return response

    def _read(
        self, url: str, response: httpx.Response, known: Validators | None
    ) -> bytearray | None:
        """The body of an image response, or None for a 304. At most `max_bytes` of it."""
        if response.status_code == 304:
            _drain(response)
            if known is None:
                raise FetchError(f"{url} answered 304 to an unconditional request")
            return None
        if response.status_code >= 400:
            _drain(response)
            raise FetchError(f"{url} returned HTTP {response.status_code}")

        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if not content_type.startswith("image/"):
            _drain(response)
            raise FetchError(f"{url} returned {content_type or 'no content type'}, not an image")
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding not in ("", "identity"):
            _drain(response)
            raise FetchError(
                f"{url} sent a {encoding}-compressed image; only plain bodies are read"
            )

        too_big = f"{url} sent an image larger than {self._max_bytes} bytes"
        length = _content_length(response)
        if length is not None and length > self._max_bytes:
            raise FetchError(too_big)
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > self._max_bytes:
                raise FetchError(too_big)
        return body

    def forget(self, url: str) -> None:
        """Drop what we know about `url`, so the next fetch downloads it in full."""
        with self._lock:
            self._validators.pop(url, None)

    def export(self) -> dict[str, dict]:
        """A copy of the validators, safe to serialise while another thread fetches."""
        with self._lock:
            return {url: asdict(v) for url, v in self._validators.items()}

    def restore(self, data: dict[str, dict]) -> None:
        validators = {
            url: Validators(**{k: v.get(k) for k in ("etag", "last_modified", "digest")})
            for url, v in data.items()
            if isinstance(v, dict)
        }
        with self._lock:
            self._validators = validators


def _content_length(response: httpx.Response) -> int | None:
    """The Content-Length, or None if absent or not a number. One too long for int() to
    parse counts as huge."""
    value = response.headers.get("content-length", "").strip()
    if not (value.isascii() and value.isdigit()):
        return None
    return int(value) if len(value) <= 18 else 10**18


def _drain(response: httpx.Response) -> None:
    """Read a body we don't need if it's small, so the connection can be reused."""
    length = _content_length(response)
    if response.status_code == 304 or (length is not None and length <= DRAIN_BYTES):
        with contextlib.suppress(httpx.HTTPError):  # the response we have still stands
            for _ in response.iter_raw():
                pass


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """A Retry-After header in seconds: delay-seconds or an HTTP date. None if absent or bad."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():  # isdigit alone accepts "²", which float rejects
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())
    except Exception:  # whatever the date parser makes of a bad header
        return None
