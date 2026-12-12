import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..errors import MediaError, blocked_media_url
from . import progress, storage
from .mediatypes import MIME_BY_EXT, sniff_image

from ..config import (
    MAX_REDIRECTS,
    MEDIA_CONNECT_TIMEOUT_SECONDS,
    MEDIA_BASE_HEADERS,
    MEDIA_HOSTS,
    MEDIA_SOURCES,
    PAGE_HEADERS,
    PAGE_MAX_REDIRECTS,
    REDIRECT_CODES,
)

log = logging.getLogger(__name__)

_local = threading.local()

STREAM_TIMEOUT_SECONDS = 30


def get_session():
    session = getattr(_local, "session", None)
    if session is None:
        session = requests.Session()
        retry = Retry(
            total=2,
            connect=0,
            read=0,
            backoff_factor=0.3,
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST", "HEAD"}),
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _local.session = session
    return session


def hostname(url):
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def host_in(host, allowed):
    return any(host == h or host.endswith("." + h) for h in allowed)


def host_ok(url, allowed):
    return host_in(hostname(url), allowed)


def fetch_page(url, allowed_hosts, headers=None):
    session = get_session()
    for _ in range(PAGE_MAX_REDIRECTS):
        if not host_ok(url, allowed_hosts):
            raise ValueError("Link redirected somewhere unexpected.")
        response = session.get(
            url, headers=headers or PAGE_HEADERS, timeout=15, allow_redirects=False
        )
        location = response.headers.get("Location")
        if response.status_code in REDIRECT_CODES and location:
            url = urljoin(url, location)
            continue
        return url, response.text
    raise ValueError("Too many redirects.")


DEFAULT_SOURCE = MEDIA_SOURCES[-1]


def header_sets(url, extra):
    host = hostname(url)
    source = next((s for s in MEDIA_SOURCES if host_in(host, s.hosts)), DEFAULT_SOURCE)
    sets = []
    for agent in source.agents or (None,):
        for referer in source.referers:
            headers = dict(MEDIA_BASE_HEADERS)
            if agent:
                headers["User-Agent"] = agent
            if referer:
                headers["Referer"] = referer
            sets.append({**headers, **extra})
    return sets


def _get(session, url, headers, timeout):
    return session.get(
        url,
        headers=headers,
        stream=True,
        timeout=(MEDIA_CONNECT_TIMEOUT_SECONDS, timeout),
        allow_redirects=False,
    )


def _request(session, url, extra, cache, timeout):
    host = hostname(url)
    known = cache.get(host)
    if known:
        return _get(session, url, {**known, **extra}, timeout)

    response = None
    for headers in header_sets(url, extra):
        if response is not None:
            response.close()
        response = _get(session, url, headers, timeout)
        if response.status_code not in (401, 403):
            cache[host] = {k: v for k, v in headers.items() if k not in extra}
            break
    return response


def open_media(url, extra_headers=None, cache=None, timeout=30):
    extra = extra_headers or {}
    cache = {} if cache is None else cache
    session = get_session()

    for _ in range(MAX_REDIRECTS):
        if not url.startswith("https://") or not host_ok(url, MEDIA_HOSTS):
            return None
        try:
            try:
                response = _request(session, url, extra, cache, timeout)
            except (requests.ConnectionError, requests.Timeout):
                if timeout < STREAM_TIMEOUT_SECONDS:
                    raise  # probes must fail fast
                # A stalled or reset streaming connection: drop pooled connections, try once more.
                _local.session = None
                session = get_session()
                response = _request(session, url, extra, cache, timeout)
        except requests.RequestException as exc:
            log.warning("media request failed for %.110s: %s", url, exc)
            raise MediaError(
                f"Could not reach the media server ({exc.__class__.__name__}). Try again.", 502
            ) from exc

        location = response.headers.get("Location")
        if response.status_code in REDIRECT_CODES and location:
            url = urljoin(url, location)
            response.close()
            continue
        if response.status_code >= 400:
            log.info("media %s %.110s", response.status_code, url)
        response.final_url = url
        return response
    return None


def resolve_media(url):
    cache = {}
    response = open_media(url, {"Range": "bytes=0-0"}, cache, timeout=10)
    if response is None:
        return None, None
    final_url = getattr(response, "final_url", url)
    status = response.status_code
    response.close()
    if status >= 400:
        return None, None
    return final_url, cache.get(hostname(final_url)) or header_sets(final_url, {})[0]


DOWNLOAD_CHUNK_BYTES = 4 * 1024 * 1024
DOWNLOAD_CONNECTIONS = 4
PIECE_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 1.0
FINAL_STATUSES = (400, 401, 403, 404, 410)
_RANGE_TOTAL = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)")


def _content_length(response):
    try:
        return int(response.headers.get("Content-Length") or 0) or None
    except ValueError:
        return None


class _Stopped(Exception):
    """Another piece of the same file failed, so this one gives up."""


class _Transfer:
    """One file being saved: what every connection working on it shares."""

    def __init__(self, url, path):
        self.url = url
        self.path = path
        self.cache = {}
        self.total = None
        self.done = 0
        self.stop = threading.Event()
        self._lock = threading.Lock()
        # Looked up here because the helper threads can't see which job this is.
        self._job = progress.current()

    def advance(self, count):
        with self._lock:
            self.done += count
            done = self.done
        if self._job is not None:
            self._job.report(self.path, done, self.total)

    def fetch(self, start):
        """Fetch the piece beginning at ``start``, picking up where it broke off if the connection drops.

        Returns (bytes written, True when that was the whole file because the server ignores ranges).
        A refusal such as 404 is final; anything else gets a few tries.
        """
        end = start + DOWNLOAD_CHUNK_BYTES - 1
        got = 0
        failures = 0
        with open(self.path, "r+b") as out:
            while True:
                if self.stop.is_set():
                    raise _Stopped()
                before = got
                problem = MediaError("Could not download the media. Try again.", 502)
                response = None
                try:
                    response = open_media(self.url, {"Range": f"bytes={start + got}-{end}"}, self.cache, timeout=40)
                    if response is None:
                        raise blocked_media_url()
                    status = response.status_code
                    if status == 416:
                        return got, False
                    if status == 200 and start == 0:
                        self.advance(-got)
                        return self._whole(response, out), True
                    if status == 206:
                        match = _RANGE_TOTAL.match(response.headers.get("Content-Range", ""))
                        if match and match.group(1) != "*":
                            total = int(match.group(1))
                            if self.total is None:
                                storage.require_space(total - start - got)
                            self.total = total
                        out.seek(start + got)
                        for block in response.iter_content(64 * 1024):
                            if self.stop.is_set():
                                raise _Stopped()
                            out.write(block)
                            got += len(block)
                            self.advance(len(block))
                        wanted = None if self.total is None else min(end + 1, self.total) - start
                        if wanted is None or got >= wanted:
                            return got, False
                        problem = MediaError("The download was interrupted before it finished. Try again.", 502)
                    else:
                        problem = MediaError(f"The media server refused the download (HTTP {status}).", 502)
                        if status in FINAL_STATUSES:
                            raise problem
                except requests.RequestException as exc:
                    problem = MediaError(f"The download was interrupted ({exc.__class__.__name__}). Try again.", 502)
                except MediaError as exc:
                    if exc.status != 502 or response is not None:
                        raise
                    problem = exc
                finally:
                    if response is not None:
                        response.close()
                # A try that moved the file along doesn't count against the limit.
                failures = 0 if got > before else failures + 1
                if failures >= PIECE_ATTEMPTS:
                    raise problem
                time.sleep(RETRY_DELAY_SECONDS * failures)

    def _whole(self, response, out):
        """The server ignores ranges: take the whole body in one go."""
        self.total = _content_length(response)
        if self.total:
            storage.require_space(self.total)
        out.seek(0)
        out.truncate()
        with self._lock:
            self.done = 0
        written = 0
        for block in response.iter_content(64 * 1024):
            out.write(block)
            written += len(block)
            self.advance(len(block))
        return written

    def fetch_rest(self, starts):
        """Fetch the remaining pieces over several connections; many sites limit the speed of each one."""
        pending = set(starts)

        def one(start):
            self.fetch(start)
            pending.discard(start)

        with ThreadPoolExecutor(DOWNLOAD_CONNECTIONS) as pool:
            futures = [pool.submit(one, start) for start in starts]
            try:
                for future in as_completed(futures):
                    future.result()
            except MediaError as exc:
                log.info("parallel download failed, finishing one piece at a time: %s", exc.message)
            finally:
                self.stop.set()
                for future in futures:
                    future.cancel()
        self.stop.clear()
        # A server that turns down extra connections still gets the file, just more slowly.
        for start in sorted(pending):
            with self._lock:
                self.done = min(self.done, self.total - self._missing(pending))
            self.fetch(start)
            pending.discard(start)

    def _missing(self, pending):
        return sum(min(DOWNLOAD_CHUNK_BYTES, self.total - start) for start in pending)


def download_to_file(url, path):
    """Save a media URL to ``path`` the way a browser would: in ranged pieces.

    ffmpeg's own HTTP client is fragile with some CDNs (YouTube's in particular: no range
    requests, throttling, header quirks), so the server fetches the bytes with the same code that
    already serves previews and ffmpeg only ever reads local files. Returns the size in bytes.
    """
    open(path, "wb").close()
    transfer = _Transfer(url, path)
    got, whole = transfer.fetch(0)
    if not whole and got:
        if transfer.total is None:
            # No length given: carry on in order until a piece comes back short.
            start = got
            while got >= DOWNLOAD_CHUNK_BYTES:
                got, _ = transfer.fetch(start)
                start += got
        elif transfer.total > got:
            transfer.fetch_rest(list(range(got, transfer.total, DOWNLOAD_CHUNK_BYTES)))
    return os.path.getsize(path)


def probe(url, kind, cache):
    try:
        response = open_media(url, {"Range": "bytes=0-0"}, cache, timeout=8)
    except MediaError:
        return False
    if response is None:
        return False
    content_type = response.headers.get("Content-Type", "")
    ok = response.status_code in (200, 206) and (
        content_type.startswith(kind) or "octet-stream" in content_type
    )
    response.close()
    return ok


def content_type_of(url, timeout=8):
    try:
        response = open_media(url, {"Range": "bytes=0-0"}, {}, timeout=timeout)
    except MediaError:
        return None
    if response is None:
        return None
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
    response.close()
    return content_type


def image_type_of(url, timeout=8):
    """What an image URL really is: the first bytes win, then the Content-Type header, then the file extension.

    Some picture servers answer with application/octet-stream (or nothing useful), so trusting the
    header alone made the "convert images" setting silently do nothing for them.
    """
    declared = ""
    head = b""
    try:
        response = open_media(url, {"Range": "bytes=0-31"}, {}, timeout=timeout)
    except MediaError:
        response = None
    if response is not None:
        try:
            declared = response.headers.get("Content-Type", "").split(";")[0].strip()
            head = next(response.iter_content(32), b"") or b""
        except (requests.RequestException, OSError):
            head = b""
        finally:
            response.close()
    sniffed = sniff_image(head)
    if sniffed:
        return sniffed
    if declared.startswith("image/"):
        return declared
    path = urlparse(url).path.lower()
    for ext, mime in MIME_BY_EXT.items():
        if path.endswith(ext) and mime.startswith("image/"):
            return mime
    return None
