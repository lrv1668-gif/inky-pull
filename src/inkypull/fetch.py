"""Conditional image fetching: only return an image when it actually changed."""

from __future__ import annotations

import hashlib
import io
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from PIL import Image

# The largest response body we'll read; the Pi Zero 2 W has 512 MB of RAM
MAX_BYTES = 32 * 1024 * 1024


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
    is the Retry-After in seconds (None without one) of the most recent fetch to finish,
    whatever its outcome — the server saying when it's worth checking again. With fetches
    on two threads, the one that finished last sets it.

    Safe to call from several threads: the validators are guarded by a lock, which is
    never held during a request, and `export` returns a snapshot.
    """

    def __init__(
        self,
        client: httpx.Client,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        *,
        max_bytes: int = MAX_BYTES,
    ):
        self._client = client
        self._headers = dict(headers or {})
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._validators: dict[str, Validators] = {}
        self.retry_after: float | None = None

    def fetch(self, url: str, *, force: bool = False, wait: float | None = None) -> Fetched | None:
        """`wait` (seconds) asks the server to long-poll: a conditional request gets `?wait=`,
        and a server that supports it holds the request until the image changes."""
        headers = dict(self._headers)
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
            with self._client.stream(
                "GET", target, headers=headers, timeout=self._timeout, follow_redirects=True
            ) as response:
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                body = self._read(url, response, known)
        except httpx.HTTPError as e:
            raise FetchError(f"couldn't reach {url}: {e}") from e
        finally:
            with self._lock:
                self.retry_after = retry_after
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
            image = Image.open(io.BytesIO(body))
            image.load()
        except Exception as e:  # Pillow raises more than OSError, e.g. DecompressionBombError
            raise FetchError(f"{url} returned an image Pillow can't read: {e}") from e

        with self._lock:
            self._validators[url] = validators
        return Fetched(url=url, image=image, digest=digest)

    def _read(
        self, url: str, response: httpx.Response, known: Validators | None
    ) -> bytearray | None:
        """The body of an image response, or None for a 304. At most `max_bytes` of it."""
        if response.status_code == 304:
            if known is None:
                raise FetchError(f"{url} answered 304 to an unconditional request")
            return None
        if response.status_code >= 400:
            raise FetchError(f"{url} returned HTTP {response.status_code}")

        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if not content_type.startswith("image/"):
            raise FetchError(f"{url} returned {content_type or 'no content type'}, not an image")

        too_big = f"{url} sent an image larger than {self._max_bytes} bytes"
        length = response.headers.get("content-length", "").strip()
        # A very long number is too big, and more than int() will parse
        if (
            length.isascii()
            and length.isdigit()
            and (len(length) > 18 or int(length) > self._max_bytes)
        ):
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
