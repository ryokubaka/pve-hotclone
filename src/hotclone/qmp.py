"""Minimal QEMU monitor (QMP) client.

The live-clone orchestrator drives QEMU directly over the per-VM QMP socket
that Proxmox exposes at /var/run/qemu-server/<vmid>.qmp. It uses the monitor
for migration and for external qcow2 snapshots.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

from hotclone.errors import CloneError

QMP_SOCKET_DIR = Path("/var/run/qemu-server")
QGA_SOCKET_DIR = Path("/var/run/qemu-server")


class QMPError(CloneError):
    """A QMP command failed."""


class QGAError(CloneError):
    """A QEMU guest agent command failed."""


class QMPClient:
    """A synchronous QMP connection for one VM."""

    def __init__(self, vmid: int, timeout: float = 60.0) -> None:
        self.vmid = vmid
        self.path = QMP_SOCKET_DIR / f"{vmid}.qmp"
        self._sock: socket.socket | None = None
        self._file: Any = None
        self._connect(timeout)

    def _connect(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(str(self.path))
                self._sock = sock
                self._file = sock.makefile("rwb", buffering=0)
                self._read()
                self.command("qmp_capabilities")
                return
            except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
                last_error = exc
                time.sleep(0.05)
        raise QMPError(f"could not connect to QMP socket {self.path}: {last_error}")

    def _read(self) -> dict[str, Any]:
        assert self._file is not None
        line = self._file.readline()
        if not line:
            raise QMPError(f"QMP connection for VM {self.vmid} closed")
        return json.loads(line)

    def command(self, name: str, **arguments: Any) -> dict[str, Any]:
        """Send one command and return its response.

        Async events are skipped. An error response raises QMPError.
        """
        payload: dict[str, Any] = {"execute": name}
        if arguments:
            payload["arguments"] = arguments
        assert self._file is not None
        self._file.write((json.dumps(payload) + "\n").encode())
        while True:
            response = self._read()
            if "event" in response:
                continue
            if "error" in response:
                err = response["error"]
                raise QMPError(
                    f"QMP {name} failed on VM {self.vmid}: "
                    f"{err.get('class', 'error')}: {err.get('desc', '')}"
                )
            return response

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "QMPClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class QGAClient:
    """A synchronous QEMU guest agent connection for one VM.

    Proxmox exposes the guest agent on /var/run/qemu-server/<vmid>.qga. Unlike
    QMP, QGA has no greeting or capabilities handshake.
    """

    def __init__(self, vmid: int, timeout: float = 10.0) -> None:
        self.vmid = vmid
        self.path = QGA_SOCKET_DIR / f"{vmid}.qga"
        self._sock: socket.socket | None = None
        self._file: Any = None
        self._connect(timeout)

    def _connect(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(str(self.path))
                self._sock = sock
                self._file = sock.makefile("rwb", buffering=0)
                return
            except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
                last_error = exc
                time.sleep(0.05)
        raise QGAError(f"could not connect to QGA socket {self.path}: {last_error}")

    def command(self, name: str, **arguments: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"execute": name}
        if arguments:
            payload["arguments"] = arguments
        assert self._file is not None
        self._file.write((json.dumps(payload) + "\n").encode())
        while True:
            line = self._file.readline()
            if not line:
                raise QGAError(f"QGA connection for VM {self.vmid} closed")
            response = json.loads(line)
            if "event" in response:
                continue
            if "error" in response:
                err = response["error"]
                raise QGAError(
                    f"QGA {name} failed on VM {self.vmid}: "
                    f"{err.get('class', 'error')}: {err.get('desc', '')}"
                )
            return response

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "QGAClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
