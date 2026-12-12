"""Bounded, atomic runtime state for the local NEXUS host."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DeviceStateCache:
    """Thread-safe read model persisted for diagnostics and the menu-bar app."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "connection": {
                "status": "offline",
                "port": None,
                "session_id": None,
                "connected_at": None,
                "last_message_at": None,
                "last_error": None,
            },
            "device": {},
            "telemetry": {},
        }

    def set_connecting(self, port: str) -> None:
        with self._lock:
            self._state["connection"].update(
                {"status": "connecting", "port": port, "last_error": None}
            )
            self._persist_locked()

    def set_connected(self, port: str, session_id: str) -> None:
        now = _utc_now()
        with self._lock:
            self._state["connection"].update(
                {
                    "status": "online",
                    "port": port,
                    "session_id": session_id,
                    "connected_at": now,
                    "last_message_at": now,
                    "last_error": None,
                }
            )
            self._persist_locked()

    def set_disconnected(self, error: str | None = None) -> None:
        with self._lock:
            self._state["connection"].update(
                {"status": "offline", "session_id": None, "last_error": error}
            )
            self._persist_locked()

    def record_device_status(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._state["device"] = copy.deepcopy(payload)
            self._state["connection"]["last_message_at"] = _utc_now()
            self._persist_locked()

    def record_telemetry(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._state["telemetry"] = copy.deepcopy(payload)
            self._persist_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def _persist_locked(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(self._state, indent=2, sort_keys=True) + "\n"
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
