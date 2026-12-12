"""Local host service, transport-neutral sessions, and serial lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from pathlib import Path
from typing import Awaitable, Callable

from .protocol import (
    AuthContext,
    Endpoint,
    Envelope,
    ProtocolError,
    read_envelope,
    write_envelope,
)
from .telemetry import TelemetrySampler
from .serial_transport import SerialConnection, discover_usb_serial_ports
from .state import DeviceStateCache

LOG = logging.getLogger(__name__)


class HostService:
    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        project_dir: Path | None = None,
        telemetry_interval: float = 1.0,
        enable_serial: bool = False,
        serial_port: str | None = None,
        state_path: Path | None = None,
    ) -> None:
        if host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("development host service must bind to loopback")
        self.host = host
        self.port = port
        self.telemetry_interval = telemetry_interval
        self.sampler = TelemetrySampler((project_dir or Path.cwd()).resolve())
        self.enable_serial = enable_serial
        self.serial_port = serial_port
        self.state = DeviceStateCache(state_path)
        self.server: asyncio.Server | None = None
        self._serial_task: asyncio.Task[None] | None = None

    @property
    def bound_port(self) -> int:
        if not self.server or not self.server.sockets:
            raise RuntimeError("service is not running")
        return int(self.server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle_client, self.host, self.port)
        LOG.info("NEXUS host listening on %s:%d", self.host, self.bound_port)
        if self.enable_serial:
            self._serial_task = asyncio.create_task(
                self._serial_loop(), name="nexus-usb-serial"
            )

    async def close(self) -> None:
        if self._serial_task:
            self._serial_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._serial_task
            self._serial_task = None
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def serve_forever(self) -> None:
        await self.start()
        assert self.server is not None
        async with self.server:
            await self.server.serve_forever()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        try:
            await self._run_session(
                lambda: read_envelope(reader),
                lambda envelope: write_envelope(writer, envelope),
                peer=str(peer),
            )
        except (asyncio.IncompleteReadError, ConnectionError):
            LOG.info("peer disconnected: %s", peer)
        except (ProtocolError, asyncio.TimeoutError) as exc:
            LOG.warning("rejected peer %s: %s", peer, exc)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def _serial_loop(self) -> None:
        backoff = 0.5
        while True:
            candidates = (
                [self.serial_port]
                if self.serial_port
                else discover_usb_serial_ports()
            )
            if not candidates:
                self.state.set_disconnected("No USB serial device found")
                await asyncio.sleep(min(backoff, 2.0))
                backoff = min(backoff * 2, 5.0)
                continue

            port = candidates[0]
            connection = SerialConnection(port)
            try:
                self.state.set_connecting(port)
                await connection.open()
                LOG.info("opened NEXUS USB serial candidate %s", port)
                backoff = 0.5
                await self._run_session(
                    connection.read_envelope,
                    connection.write_envelope,
                    peer=port,
                    serial_port=port,
                )
            except asyncio.CancelledError:
                raise
            except (ConnectionError, OSError, ProtocolError, asyncio.TimeoutError) as exc:
                LOG.warning("serial session %s ended: %s", port, exc)
                self.state.set_disconnected(str(exc))
            finally:
                await connection.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)

    async def _run_session(
        self,
        receive: Callable[[], Awaitable[Envelope]],
        send: Callable[[Envelope], Awaitable[None]],
        *,
        peer: str,
        serial_port: str | None = None,
    ) -> None:
        hello = await asyncio.wait_for(receive(), timeout=8.0)
        if hello.message_type != "session.hello" or hello.auth.mode != "development":
            raise ProtocolError("session.hello is required before other messages")
        versions = hello.payload.get("supported_versions")
        if not isinstance(versions, list) or "1.0" not in versions:
            raise ProtocolError("peer does not support protocol 1.0")

        session_id = str(uuid.uuid4())
        sequence = 1
        host_endpoint = Endpoint("host", "local")
        await send(
            Envelope.new(
                "session.welcome",
                {
                    "selected_version": "1.0",
                    "heartbeat_interval_seconds": 5,
                    "capabilities": ["telemetry", "state.snapshot", "device.status"],
                },
                source=host_endpoint,
                destination=hello.source,
                correlation_id=hello.message_id,
                auth=AuthContext("development", session_id, sequence),
            )
        )
        if serial_port:
            self.state.set_connected(serial_port, session_id)
        LOG.info("session %s established with %s", session_id, peer)

        sequence += 1
        await self._send_telemetry(send, hello.source, session_id, sequence)
        while True:
            try:
                incoming = await asyncio.wait_for(receive(), timeout=self.telemetry_interval)
            except asyncio.TimeoutError:
                sequence += 1
                await self._send_telemetry(send, hello.source, session_id, sequence)
                continue
            if incoming.auth.session_id not in {None, session_id}:
                raise ProtocolError("message belongs to a different session")
            if incoming.message_type == "device.status":
                self.state.record_device_status(incoming.payload)
            elif incoming.message_type == "heartbeat.ping":
                sequence += 1
                await send(
                    Envelope.new(
                        "heartbeat.pong",
                        {"alive": True},
                        source=host_endpoint,
                        destination=hello.source,
                        correlation_id=incoming.message_id,
                        auth=AuthContext("development", session_id, sequence),
                    )
                )
            elif incoming.message_type == "session.hello":
                raise ProtocolError("peer requested a new session")
            else:
                sequence += 1
                await send(
                    Envelope.new(
                        "error.unsupported_message",
                        {"rejected_type": incoming.message_type},
                        source=host_endpoint,
                        destination=hello.source,
                        correlation_id=incoming.message_id,
                        auth=AuthContext("development", session_id, sequence),
                    )
                )

    async def _send_telemetry(
        self,
        send: Callable[[Envelope], Awaitable[None]],
        destination: Endpoint,
        session_id: str,
        sequence: int,
    ) -> None:
        payload = self.sampler.sample()
        self.state.record_telemetry(payload)
        await send(
            Envelope.new(
                "telemetry.snapshot",
                payload,
                source=Endpoint("host", "local"),
                destination=destination,
                auth=AuthContext("development", session_id, sequence),
            )
        )
