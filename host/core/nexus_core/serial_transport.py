"""POSIX USB serial transport for the NEXUS framed protocol."""

from __future__ import annotations

import asyncio
import errno
import glob
import os
import termios
from collections import deque
from pathlib import Path

from .protocol import Envelope, FrameDecoder, encode_frame

DEFAULT_PATTERNS = ("/dev/cu.usbmodem*", "/dev/tty.usbmodem*")


def discover_usb_serial_ports(patterns: tuple[str, ...] = DEFAULT_PATTERNS) -> list[str]:
    ports = {path for pattern in patterns for path in glob.glob(pattern)}
    return sorted(ports, key=lambda path: (not path.startswith("/dev/cu."), path))


class SerialConnection:
    """Nonblocking serial stream with the same framing used by TCP."""

    def __init__(self, path: str, *, baud: int = 115_200) -> None:
        if not Path(path).is_absolute():
            raise ValueError("serial path must be absolute")
        self.path = path
        self.baud = baud
        self._fd: int | None = None
        self._decoder = FrameDecoder()
        self._pending: deque[Envelope] = deque()

    async def open(self) -> None:
        if self._fd is not None:
            return
        fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            self._configure(fd)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def _configure(self, fd: int) -> None:
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None:
            raise ValueError(f"unsupported serial baud rate: {self.baud}")
        attributes = termios.tcgetattr(fd)
        attributes[0] = 0
        attributes[1] = 0
        attributes[2] = (
            (attributes[2] & ~(termios.CSIZE | termios.PARENB | termios.CSTOPB))
            | termios.CS8
            | termios.CREAD
            | termios.CLOCAL
        )
        attributes[3] = 0
        attributes[4] = speed
        attributes[5] = speed
        attributes[6][termios.VMIN] = 0
        attributes[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attributes)

    async def read_envelope(self) -> Envelope:
        while not self._pending:
            fd = self._require_fd()
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                chunk = b""
            except OSError as exc:
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    chunk = b""
                else:
                    raise ConnectionError(f"serial read failed: {exc}") from exc
            if chunk:
                self._pending.extend(self._decoder.feed(chunk))
            else:
                await asyncio.sleep(0.02)
        return self._pending.popleft()

    async def write_envelope(self, envelope: Envelope) -> None:
        data = encode_frame(envelope)
        offset = 0
        while offset < len(data):
            fd = self._require_fd()
            try:
                written = os.write(fd, data[offset:])
            except BlockingIOError:
                written = 0
            except OSError as exc:
                raise ConnectionError(f"serial write failed: {exc}") from exc
            if written == 0:
                await asyncio.sleep(0.01)
            else:
                offset += written

    async def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _require_fd(self) -> int:
        if self._fd is None:
            raise ConnectionError("serial connection is closed")
        return self._fd
