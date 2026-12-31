"""Pluggable AXI byte transports for VEK280: JTAG-first, XDMA preserved.

Instead of subclassing ``RealXDMA`` to fake PCIe over JTAG, both transports
implement the same peer interface :class:`AxiTransport`:

* :class:`JtagTransport` (default): long-lived ``xsdb -quiet`` -> MicroBlaze/MDM
  -> ``mwr`` / ``mrd`` over USB-JTAG.
* :class:`XdmaTransport` (preserved): standard Linux ``/dev/xdma0_h2c_0`` and
  ``/dev/xdma0_c2h_0`` ``pread`` / ``pwrite`` for PCIe-attached boards.

Switching transports never touches protocol, coverage, or upper-layer Agent code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
import contextlib
from pathlib import Path
import queue
import shutil
import struct
import subprocess
import threading
from typing import Any

from .protocol import (
    AXI_CMD_BASE,
    AXI_CMD_BYTES,
    AXI_CSR_BASE,
    AXI_CSR_BYTES,
    AXI_RESP_BASE,
    AXI_RESP_BYTES,
    WRITABLE_CSR_OFFSETS,
)


DEFAULT_XSDB = "xsdb"
DEFAULT_TARGET_FILTER = 'name =~ "MicroBlaze #*"'


class TransportError(RuntimeError):
    """Base error for any AXI transport failure or address violation."""


class JtagError(TransportError):
    """Failure in the XSDB / MicroBlaze JTAG transport."""


class XdmaError(TransportError):
    """Failure in the PCIe XDMA character-device transport."""


class AxiTransport(ABC):
    """Minimal peer interface shared by JTAG, XDMA, and offline simulators."""

    transport_name: str = "abstract"

    def __init__(self, *, max_events: int = 256) -> None:
        self.events: deque[dict[str, Any]] = deque(maxlen=max_events)

    def __enter__(self) -> "AxiTransport":
        self.open()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    @property
    @abstractmethod
    def is_open(self) -> bool:
        """Whether the underlying transport session/handles are active."""

    @abstractmethod
    def open(self) -> None:
        """Establish transport connectivity."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying handles or child processes."""

    @abstractmethod
    def write_bytes(self, address: int, payload: bytes) -> None:
        """Write raw bytes to a validated AXI address."""

    @abstractmethod
    def read_bytes(self, address: int, size: int) -> bytes:
        """Read raw bytes from a validated AXI address."""

    @staticmethod
    def _check_window(address: int, size: int, base: int, capacity: int, kind: str, exc_cls: type[TransportError]) -> None:
        if size < 0 or address < base or address + size > base + capacity:
            raise exc_cls(
                f"{kind} address 0x{address:x}+{size} outside AXI window 0x{base:x}/0x{capacity:x}"
            )

    def _error_cls(self) -> type[TransportError]:
        return TransportError

    def write_cmd(self, payload: bytes, offset: int = 0) -> None:
        addr = AXI_CMD_BASE + int(offset)
        self._check_window(addr, len(payload), AXI_CMD_BASE, AXI_CMD_BYTES, "CMD", self._error_cls())
        self.write_bytes(addr, bytes(payload))
        self.events.append({"op": "h2c", "address": addr, "bytes": len(payload)})

    def read_resp(self, size: int, offset: int = 0) -> bytes:
        addr = AXI_RESP_BASE + int(offset)
        self._check_window(addr, size, AXI_RESP_BASE, AXI_RESP_BYTES, "RESP", self._error_cls())
        data = self.read_bytes(addr, size)
        self.events.append({"op": "c2h", "address": addr, "bytes": size})
        return data

    def write_csr(self, offset: int, value: int) -> None:
        reg = int(offset)
        if reg not in WRITABLE_CSR_OFFSETS:
            raise self._error_cls()(f"unsupported CSR write offset 0x{reg:03x}")
        addr = AXI_CSR_BASE + reg
        self._check_window(addr, 4, AXI_CSR_BASE, AXI_CSR_BYTES, "CSR_W", self._error_cls())
        val32 = int(value) & 0xFFFFFFFF
        self.write_bytes(addr, struct.pack("<I", val32))
        self.events.append({"op": "csr_write", "offset": reg, "value": val32})

    def read_csr(self, offset: int) -> int:
        reg = int(offset)
        addr = AXI_CSR_BASE + reg
        self._check_window(addr, 4, AXI_CSR_BASE, AXI_CSR_BYTES, "CSR_R", self._error_cls())
        raw = self.read_bytes(addr, 4)
        val32 = struct.unpack("<I", raw)[0]
        self.events.append({"op": "csr_read", "offset": reg, "value": val32})
        return val32


# ---------------------------------------------------------------------------
# Transport 1 (Default): Native USB-JTAG via long-lived XSDB -> MicroBlaze/MDM
# ---------------------------------------------------------------------------
class XSDBSession:
    """Long-lived ``xsdb -quiet`` process with sentinel-framed Tcl commands."""

    _SENTINEL = "VEK280_XSDB_DONE_7F3A"

    def __init__(
        self,
        *,
        xsdb: str = DEFAULT_XSDB,
        hw_server_url: str | None = None,
        target_filter: str = DEFAULT_TARGET_FILTER,
        timeout_s: float = 30.0,
        connect_timeout_s: float = 90.0,
        target_timeout_s: float = 30.0,
    ) -> None:
        self.xsdb = xsdb
        self.hw_server_url = hw_server_url
        self.target_filter = target_filter
        self.timeout_s = max(1.0, float(timeout_s))
        self.connect_timeout_s = max(self.timeout_s, float(connect_timeout_s))
        self.target_timeout_s = max(self.timeout_s, float(target_timeout_s))
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self.log: deque[str] = deque(maxlen=256)

    @property
    def is_open(self) -> bool:
        return self._proc is not None

    @staticmethod
    def _tcl_quote(value: str) -> str:
        if "{" in value or "}" in value:
            raise JtagError(f"unsupported brace in Tcl argument: {value!r}")
        return "{" + value + "}"

    def open(self) -> None:
        if self._proc is not None:
            return
        resolved = shutil.which(self.xsdb)
        if not resolved:
            raise JtagError(f"XSDB executable not found: {self.xsdb}")
        self.xsdb = resolved
        try:
            self._proc = subprocess.Popen(
                [resolved, "-quiet"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise JtagError(f"failed to start XSDB ({resolved}): {exc}") from exc
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        try:
            connect_cmd = (
                f"connect -url {self._tcl_quote(self.hw_server_url)}"
                if self.hw_server_url
                else "connect"
            )
            out = self.send(connect_cmd, timeout_s=self.connect_timeout_s)
            if "error" in out.lower():
                raise JtagError(f"XSDB connect failed: {out.strip()}")

            sel_out = self.send(
                f"targets -set -filter {self._tcl_quote(self.target_filter)}",
                timeout_s=self.target_timeout_s,
            )
            if "error" in sel_out.lower() or "no targets" in sel_out.lower():
                raise JtagError(f"failed to select target ({self.target_filter}): {sel_out.strip()}")

            listing = self.send("puts [targets]", timeout_s=self.target_timeout_s)
            if "MicroBlaze" not in listing:
                raise JtagError(
                    f"no MicroBlaze JTAG target found after selection; targets: {listing.strip()!r}"
                )
            self._halt_target()
        except Exception:
            self.close()
            raise

    @staticmethod
    def _already_stopped(output: str) -> bool:
        low = output.lower()
        return "already stopped" in low or "is stopped" in low

    def _halt_target(self) -> None:
        out = self.send(
            'if {[catch {stop} avp_halt_err]} '
            '{puts "AVP_HALT_ERR $avp_halt_err"} else {puts "AVP_HALT_OK"}',
            timeout_s=self.target_timeout_s,
        )
        if "AVP_HALT_OK" in out or self._already_stopped(out):
            return
        detail = out.strip()
        if "stalled on instruction fetch" in out.lower():
            raise JtagError(
                "MicroBlaze is stalled on instruction fetch; ensure the BD uses "
                f"level-ready vek280_mb_lmb_rom (`bri 0; nop`). XSDB: {detail!r}"
            )
        raise JtagError(f"failed to halt MicroBlaze before AXI access: {detail!r}")

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.write("exit\n")
                proc.stdin.flush()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                proc.kill()

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None and self._lines is not None
        try:
            for line in self._proc.stdout:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def send(self, command: str, *, timeout_s: float | None = None) -> str:
        if self._proc is None or self._proc.stdin is None or self._lines is None:
            raise JtagError("XSDB session is not open")
        limit = self.timeout_s if timeout_s is None else max(1.0, float(timeout_s))
        with self._lock:
            try:
                self._proc.stdin.write(f"{command}\nputs {self._SENTINEL}\n")
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise JtagError(f"XSDB pipe broken while sending command: {exc}") from exc

            chunks: list[str] = []
            while True:
                try:
                    line = self._lines.get(timeout=limit)
                except queue.Empty as exc:
                    raise JtagError(
                        f"XSDB command timed out after {limit:g}s: {command.splitlines()[0]!r}"
                    ) from exc
                if line is None:
                    raise JtagError("XSDB closed stdout before sentinel")
                if line.rstrip("\r\n") == self._SENTINEL:
                    break
                chunks.append(line)
            self.log.append(command)
            return "".join(chunks)


class JtagTransport(AxiTransport):
    """Native VEK280 JTAG/XSDB AXI transport (no XDMA inheritance)."""

    transport_name = "jtag"

    def __init__(
        self,
        *,
        xsdb: str = DEFAULT_XSDB,
        hw_server_url: str | None = None,
        target_filter: str = DEFAULT_TARGET_FILTER,
        xsdb_timeout_s: float = 30.0,
        connect_timeout_s: float = 90.0,
        target_timeout_s: float = 30.0,
        session: XSDBSession | None = None,
    ) -> None:
        super().__init__()
        self.session = session or XSDBSession(
            xsdb=xsdb,
            hw_server_url=hw_server_url,
            target_filter=target_filter,
            timeout_s=xsdb_timeout_s,
            connect_timeout_s=connect_timeout_s,
            target_timeout_s=target_timeout_s,
        )

    def _error_cls(self) -> type[TransportError]:
        return JtagError

    @property
    def is_open(self) -> bool:
        return self.session.is_open

    def open(self) -> None:
        self.session.open()

    def close(self) -> None:
        self.session.close()

    def write_bytes(self, address: int, payload: bytes) -> None:
        if not self.is_open:
            self.open()
        payload = bytes(payload)
        if not payload:
            return
        if address % 4:
            raise JtagError(f"JTAG write address must be 4-byte aligned: 0x{address:x}")
        padded = payload + bytes((-len(payload)) % 4)
        words = [int.from_bytes(padded[i : i + 4], "little") for i in range(0, len(padded), 4)]
        for i in range(0, len(words), 64):
            chunk = words[i : i + 64]
            values = " ".join(f"0x{w:08x}" for w in chunk)
            chunk_addr = address + i * 4
            out = self.session.send(f"mwr -force 0x{chunk_addr:x} {{{values}}}")
            if "error" in out.lower():
                raise JtagError(f"mwr failed at 0x{chunk_addr:x}: {out.strip()}")

    def read_bytes(self, address: int, size: int) -> bytes:
        if not self.is_open:
            self.open()
        if size <= 0:
            return b""
        if address % 4:
            raise JtagError(f"JTAG read address must be 4-byte aligned: 0x{address:x}")
        words_needed = (size + 3) // 4
        data = bytearray()
        for i in range(0, words_needed, 64):
            count = min(64, words_needed - i)
            chunk_addr = address + i * 4
            command = (
                "set avp_out {}; "
                f"foreach avp_v [mrd -force -value 0x{chunk_addr:x} {count}] "
                "{ lappend avp_out [format %08x $avp_v] }; "
                'puts "AVP_MRD [join $avp_out { }]"'
            )
            out = self.session.send(command)
            if "error" in out.lower():
                raise JtagError(f"mrd failed at 0x{chunk_addr:x}: {out.strip()}")
            words: list[int] = []
            for line in out.splitlines():
                if line.startswith("AVP_MRD "):
                    words = [int(tok, 16) for tok in line.split()[1:]]
                    break
            if len(words) != count:
                raise JtagError(
                    f"mrd at 0x{chunk_addr:x} returned {len(words)}/{count} words: {out.strip()!r}"
                )
            for w in words:
                data.extend((w & 0xFFFFFFFF).to_bytes(4, "little"))
        return bytes(data[:size])


# ---------------------------------------------------------------------------
# Transport 2 (Preserved Peer Interface): PCIe XDMA Character Devices
# ---------------------------------------------------------------------------
class XdmaTransport(AxiTransport):
    """Preserved Linux PCIe XDMA transport (``/dev/xdma0_h2c_0`` / ``c2h_0``).

    Unused when only USB-JTAG is physically connected, but kept as a first-class
    peer transport so PCIe-attached VEK280/FPGA boards work with a single
    ``--transport xdma`` switch.
    """

    transport_name = "xdma"

    def __init__(
        self,
        *,
        h2c_path: str | Path = "/dev/xdma0_h2c_0",
        c2h_path: str | Path = "/dev/xdma0_c2h_0",
    ) -> None:
        super().__init__()
        self.h2c_path = str(h2c_path)
        self.c2h_path = str(c2h_path)
        self._h2c_fd: int | None = None
        self._c2h_fd: int | None = None

    def _error_cls(self) -> type[TransportError]:
        return XdmaError

    @property
    def is_open(self) -> bool:
        return self._h2c_fd is not None and self._c2h_fd is not None

    def open(self) -> None:
        if self.is_open:
            return
        import os

        if not hasattr(os, "pread") or not hasattr(os, "pwrite"):
            raise XdmaError("XdmaTransport requires POSIX os.pread/os.pwrite (Linux host)")
        try:
            flags_ro = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
            flags_wo = os.O_WRONLY | getattr(os, "O_CLOEXEC", 0)
            self._c2h_fd = os.open(self.c2h_path, flags_ro)
            self._h2c_fd = os.open(self.h2c_path, flags_wo)
        except OSError as exc:
            self.close()
            raise XdmaError(f"failed to open XDMA nodes ({self.h2c_path}, {self.c2h_path}): {exc}") from exc

    def close(self) -> None:
        import os

        for attr in ("_h2c_fd", "_c2h_fd"):
            fd = getattr(self, attr)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                setattr(self, attr, None)

    def write_bytes(self, address: int, payload: bytes) -> None:
        import os

        if not self.is_open:
            self.open()
        assert self._h2c_fd is not None
        written = os.pwrite(self._h2c_fd, payload, address)
        if written != len(payload):
            raise XdmaError(f"short H2C write at 0x{address:x}: {written}/{len(payload)}")

    def read_bytes(self, address: int, size: int) -> bytes:
        import os

        if not self.is_open:
            self.open()
        assert self._c2h_fd is not None
        data = os.pread(self._c2h_fd, size, address)
        if len(data) != size:
            raise XdmaError(f"short C2H read at 0x{address:x}: {len(data)}/{size}")
        return data


def create_transport(kind: str = "jtag", **kwargs: Any) -> AxiTransport:
    """Explicit transport factory: defaults to ``jtag``, preserves ``xdma``."""
    selected = str(kind).strip().lower()
    if selected == "jtag":
        return JtagTransport(**kwargs)
    if selected == "xdma":
        return XdmaTransport(**kwargs)
    raise TransportError(f"unsupported transport kind {kind!r}; expected 'jtag' or 'xdma'")
