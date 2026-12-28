import io
import os
import re
import socket
import time
from collections import OrderedDict
from collections.abc import Generator
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPResponse, HTTPSConnection, RemoteDisconnected
from threading import Thread, Timer
from typing import final, override
from urllib.parse import urlsplit

from rasterio.errors import RasterioIOError

REQUEST_TIMEOUT_S = 25
_SOCKET_TIMEOUT_S = 5
_MAX_RANGE_BYTES = 16 * 1024**2
_MAX_REQUEST_BYTES = 256 * 1024**2
_PAGE_BYTES = 16 * 1024
_CACHE_BYTES = 32 * 1024**2
_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e]+"')


class RemoteReadError(RasterioIOError):
    pass


@dataclass(frozen=True)
class ObjectVersion:
    etag: str
    last_modified: str
    size: int

    @classmethod
    def from_response(cls, response: HTTPResponse, *, size: int) -> ObjectVersion:
        etag = response.getheader("ETag", "").strip()
        modified = response.getheader("Last-Modified", "").strip()
        if not _STRONG_ETAG.fullmatch(etag) or size <= 0:
            raise RemoteReadError("MRDEM requires a strong ETag and positive content length")
        try:
            _ = parsedate_to_datetime(modified)
        except ValueError as exc:
            raise RemoteReadError("MRDEM requires a valid Last-Modified header") from exc
        return cls(etag, modified, size)


def _connect(connection: HTTPSConnection, result: Future[HTTPSConnection]) -> None:
    try:
        connection.connect()
    except (OSError, HTTPException, ValueError) as exc:
        connection.close()
        result.set_exception(exc)
    else:
        result.set_result(connection)
    finally:
        if not result.done():
            connection.close()
            result.set_exception(RemoteReadError("MRDEM HTTPS connection failed"))


def _close_after_connect(result: Future[HTTPSConnection]) -> None:
    if result.exception() is None:
        result.result().close()


@final
class RangeSource:
    def __init__(self, url: str) -> None:
        try:
            parts = urlsplit(url)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or parts.fragment
            ):
                raise ValueError
            self.connection = HTTPSConnection(parts.hostname, parts.port)
        except ValueError as exc:
            raise RemoteReadError("MRDEM remote source must be an HTTPS URL") from exc
        self.target = parts.path or "/"
        if parts.query:
            self.target += "?" + parts.query
        self.version: ObjectVersion | None = None
        self._cache: OrderedDict[tuple[int, int], bytes] = OrderedDict()
        self._cache_size = 0
        self.error: RemoteReadError | None = None
        self.bytes_read = 0
        self.range_count = 0
        self._deadline: float = 0
        self._socket: socket.socket | None = None
        self._connecting: Future[HTTPSConnection] | None = None

    @contextmanager
    def request(self, deadline: float) -> Generator[None]:
        self._deadline = deadline
        self.error = None
        self.bytes_read = self.range_count = 0
        timer = Timer(self.remaining(), self._interrupt)
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError as exc:
            raise RemoteReadError("MRDEM could not start its read deadline") from exc
        try:
            yield
            self.check()
        finally:
            timer.cancel()
            timer.join()
            self._socket = None

    def _interrupt(self) -> None:
        if sock := self._socket:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise RemoteReadError("MRDEM request exceeded its read deadline")
        return remaining

    def check(self) -> None:
        if self.error is not None:
            raise self.error
        _ = self.remaining()

    def close(self) -> None:
        self.connection.close()

    def shutdown(self) -> None:
        self.close()
        if self._connecting is not None:
            self._connecting.add_done_callback(_close_after_connect)
            self._connecting = None

    def pin(self, version: ObjectVersion) -> None:
        if self.version != version:
            self._cache.clear()
            self._cache_size = 0
            self.version = version

    def _connected(self) -> HTTPSConnection:
        budget = min(_SOCKET_TIMEOUT_S, self.remaining())
        if self._connecting is None:
            result: Future[HTTPSConnection] = Future()
            candidate = HTTPSConnection(self.connection.host, self.connection.port, timeout=budget)
            try:
                Thread(target=_connect, args=(candidate, result), daemon=True).start()
            except RuntimeError as exc:
                candidate.close()
                raise RemoteReadError("MRDEM could not start its HTTPS connection") from exc
            self._connecting = result
        result = self._connecting
        if not wait((result,), timeout=budget).done:
            raise RemoteReadError("MRDEM HTTPS connection timed out")
        self._connecting = None
        self.connection = result.result()
        return self.connection

    def _send(self, method: str, headers: dict[str, str]) -> HTTPResponse:
        reused = self.connection.sock is not None
        connection = self.connection
        if not reused:
            connection = self._connected()
        self._socket = connection.sock
        if self._socket is not None:
            self._socket.settimeout(min(_SOCKET_TIMEOUT_S, self.remaining()))
        try:
            connection.request(method, self.target, headers=headers)
            return connection.getresponse()
        except RemoteDisconnected, BrokenPipeError, ConnectionResetError:
            connection.close()
            if not reused:
                raise
            return self._send(method, headers)

    @contextmanager
    def _response(self, method: str, **headers: str) -> Generator[HTTPResponse]:
        try:
            with self._send(method, headers) as response:
                yield response
        except (OSError, HTTPException, ValueError) as exc:
            self.close()
            if isinstance(exc, RemoteReadError):
                raise
            raise RemoteReadError(f"MRDEM {method} failed ({type(exc).__name__})") from exc

    def head(self) -> ObjectVersion:
        with self._response("HEAD") as response:
            if response.status != 200:
                raise RemoteReadError(f"MRDEM HEAD returned HTTP {response.status}")
            return ObjectVersion.from_response(
                response, size=int(response.getheader("Content-Length", "0"))
            )

    def _fetch(self, start: int, count: int, version: ObjectVersion) -> bytes:
        if count > _MAX_RANGE_BYTES or self.bytes_read + count > _MAX_REQUEST_BYTES:
            raise RemoteReadError("MRDEM request exceeded its range byte budget")
        last = start + count - 1
        with self._response(
            "GET", **{"Range": f"bytes={start}-{last}", "If-Match": version.etag}
        ) as response:
            if response.status != 206:
                raise RemoteReadError(f"MRDEM range returned HTTP {response.status}")
            if (
                response.getheader("Content-Range") != f"bytes {start}-{last}/{version.size}"
                or response.getheader("Content-Length") != str(count)
                or response.getheader("Transfer-Encoding") is not None
                or response.getheader("Content-Encoding", "identity") != "identity"
                or ObjectVersion.from_response(response, size=version.size) != version
            ):
                raise RemoteReadError("MRDEM range did not match the pinned object and extent")
            self.range_count += 1
            data = response.read(count)
            self.bytes_read += len(data)
            if len(data) != count:
                raise RemoteReadError("MRDEM range was truncated")
            return data

    def read(self, start: int, count: int, version: ObjectVersion) -> bytes:
        self.check()
        if count >= _PAGE_BYTES:
            return self._cached_range(start, count, version)
        parts: list[bytes] = []
        while count:
            page = start // _PAGE_BYTES * _PAGE_BYTES
            data = self._cached_range(page, min(_PAGE_BYTES, version.size - page), version)
            offset = start - page
            piece = data[offset : offset + count]
            parts.append(piece)
            start += len(piece)
            count -= len(piece)
        return b"".join(parts)

    def _cached_range(self, start: int, count: int, version: ObjectVersion) -> bytes:
        key = (start, count)
        if key not in self._cache:
            data = self._fetch(start, count, version)
            while self._cache_size + count > _CACHE_BYTES:
                _, evicted = self._cache.popitem(last=False)
                self._cache_size -= len(evicted)
            self._cache[key] = data
            self._cache_size += count
        self._cache.move_to_end(key)
        return self._cache[key]

    def open(self, path: str, mode: str = "rb") -> RangeFile:
        if path != "mrdem.tif" or not mode.startswith("r") or self.version is None:
            raise FileNotFoundError(path)
        return RangeFile(self, self.version)


@final
class RangeFile(io.RawIOBase):
    def __init__(self, source: RangeSource, version: ObjectVersion) -> None:
        super().__init__()
        self.source = source
        self.version = version
        self.position = 0

    @override
    def tell(self) -> int:
        return self.position

    @override
    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_CUR:
            offset += self.position
        elif whence == os.SEEK_END:
            offset += self.version.size
        self.position = offset
        return offset

    @override
    def read(self, size: int = -1, /) -> bytes:
        count = min(size, self.version.size - self.position)
        try:
            if size < 0 or self.position < 0:
                raise RemoteReadError("MRDEM requires bounded range reads")
            if count <= 0:
                return b""
            data = self.source.read(self.position, count, self.version)
        except RemoteReadError as exc:
            self.source.error = exc
            return b""
        self.position += count
        return data
