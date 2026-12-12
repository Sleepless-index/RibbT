"""Saving a media file: several connections, resuming, and giving up."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mediadl.errors import MediaError  # noqa: E402
from mediadl.services import net  # noqa: E402

PIECE = 1000
DATA = os.urandom(PIECE * 9 + 123)
URL = "https://i.imgur.com/file.mp4"


class FakeServer:
    """Stands in for ``open_media``. ``drop`` cuts the first try at those offsets half way through."""

    def __init__(self, status=206, drop=(), delay=0.0, refuse_parallel=False):
        self.status = status
        self.drop = set(drop)
        self.delay = delay
        self.refuse_parallel = refuse_parallel
        self.calls = []
        self.open = 0
        self.most_open = 0
        self.lock = threading.Lock()

    def __call__(self, url, headers, cache=None, timeout=30):
        start, end = (int(part) for part in headers["Range"][len("bytes="):].split("-"))
        with self.lock:
            self.calls.append(start)
            self.open += 1
            self.most_open = max(self.most_open, self.open)
            crowded = self.open > 1
            dropped = start in self.drop
            self.drop.discard(start)
        response = mock.MagicMock()
        response.status_code = self.status
        if self.refuse_parallel and crowded:
            response.status_code = 403
        body = DATA[start:end + 1] if response.status_code == 206 else DATA
        response.headers = {
            "Content-Range": f"bytes {start}-{start + len(body) - 1}/{len(DATA)}",
            "Content-Length": str(len(body)),
        }

        def blocks(_size):
            time.sleep(self.delay)
            if dropped:
                yield body[:len(body) // 2]
                raise requests.ConnectionError("dropped")
            yield body

        def close():
            with self.lock:
                self.open -= 1

        response.iter_content = blocks
        response.close = close
        return response


@mock.patch.object(net, "DOWNLOAD_CHUNK_BYTES", PIECE)
@mock.patch.object(net, "RETRY_DELAY_SECONDS", 0)
class DownloadTests(unittest.TestCase):
    def save(self, server):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        self.addCleanup(os.unlink, path)
        with mock.patch.object(net, "open_media", server):
            size = net.download_to_file(URL, path)
        with open(path, "rb") as saved:
            return size, saved.read()

    def test_uses_several_connections(self):
        server = FakeServer(delay=0.02)
        self.assertEqual(self.save(server), (len(DATA), DATA))
        self.assertEqual(server.most_open, net.DOWNLOAD_CONNECTIONS)

    def test_resumes_a_dropped_piece_from_where_it_broke(self):
        server = FakeServer(drop=(0, 3 * PIECE))
        self.assertEqual(self.save(server), (len(DATA), DATA))
        self.assertIn(PIECE // 2, server.calls)
        self.assertIn(3 * PIECE + PIECE // 2, server.calls)

    def test_a_missing_file_is_asked_for_once(self):
        server = FakeServer(status=404)
        with self.assertRaises(MediaError):
            self.save(server)
        self.assertEqual(len(server.calls), 1)

    def test_a_server_that_ignores_ranges(self):
        server = FakeServer(status=200)
        self.assertEqual(self.save(server), (len(DATA), DATA))
        self.assertEqual(len(server.calls), 1)

    def test_finishes_one_at_a_time_when_extra_connections_are_refused(self):
        server = FakeServer(delay=0.02, refuse_parallel=True)
        self.assertEqual(self.save(server), (len(DATA), DATA))


if __name__ == "__main__":
    unittest.main()
