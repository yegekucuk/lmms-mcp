"""Unix-domain socket newline-delimited JSON-RPC 2.0 client for LMMS Live IPC."""

from __future__ import annotations

import errno
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

MAX_LINE_BYTES = 4 * 1024 * 1024  # 4 MiB per docs/ipc-protocol.md §1.2
DEFAULT_TIMEOUT = 15.0
RENDER_TIMEOUT = 300.0
_RECV_CHUNK_SIZE = 65536


class LmmsIpcError(Exception):
    """Base exception for LMMS Live IPC errors."""


class LmmsConnectionError(LmmsIpcError):
    """Raised when LMMS cannot be reached over the Unix domain socket."""

    def __init__(self, message: str, socket_path: Path | None = None) -> None:
        super().__init__(message)
        self.socket_path = socket_path


class LmmsProtocolError(LmmsIpcError):
    """Raised when the IPC wire framing or JSON-RPC envelope is malformed."""


class LmmsRpcError(LmmsIpcError):
    """Raised when LMMS returns a JSON-RPC 2.0 error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        detail = f"LMMS RPC error {code}: {message}"
        if data is not None:
            detail += f" ({json.dumps(data, ensure_ascii=False)})"
        super().__init__(detail)


def resolve_socket_path(socket_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the LMMS IPC Unix socket path matching docs/ipc-protocol.md §1.3.

    Priority (highest to lowest):
      1. Explicit `socket_path` argument (if non-empty)
      2. `LMMS_IPC_SOCKET` environment variable (if non-empty)
      3. `$XDG_RUNTIME_DIR/lmms-ipc.sock` (if `XDG_RUNTIME_DIR` is set and non-empty)
      4. `/tmp/lmms-ipc-<uid>.sock` fallback
    """
    if socket_path is not None:
        explicit = os.fspath(socket_path).strip()
        if explicit:
            return Path(explicit)

    env_socket = os.environ.get("LMMS_IPC_SOCKET", "").strip()
    if env_socket:
        return Path(env_socket)

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        return Path(xdg_runtime) / "lmms-ipc.sock"

    return Path(f"/tmp/lmms-ipc-{os.getuid()}.sock")


class LmmsClient:
    """Thread-safe newline-delimited JSON-RPC 2.0 client over an AF_UNIX socket.

    By default (`persistent=False`), each `call()` / `notify()` opens a fresh local
    connection and closes it cleanly after the reply. This avoids stale file
    descriptors when LMMS is restarted and takes microseconds on AF_UNIX.

    Pass `persistent=True` or use `with LmmsClient(...) as client:` to reuse a
    single socket connection across multiple requests, with automatic reconnection
    if the peer closes the socket between calls.
    """

    def __init__(
        self,
        socket_path: str | os.PathLike[str] | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        persistent: bool = False,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        self._explicit_socket_path = socket_path
        self.timeout = float(timeout)
        self.persistent = persistent
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self._next_id = 1
        self._lock = threading.Lock()
        self._in_context = False

    @property
    def socket_path(self) -> Path:
        """Current resolved socket path (re-evaluated dynamically if not pinned)."""
        return resolve_socket_path(self._explicit_socket_path)

    def __enter__(self) -> LmmsClient:
        with self._lock:
            self._in_context = True
            self._ensure_connected_locked(self.timeout)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        with self._lock:
            self._in_context = False
            self._close_locked()

    def close(self) -> None:
        """Close any open persistent socket connection."""
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._recv_buf.clear()

    def _connect_new(self, path: Path, timeout: float) -> socket.socket:
        if not hasattr(socket, "AF_UNIX"):
            raise LmmsConnectionError(
                "Unix domain sockets (AF_UNIX) are not supported on this platform.",
                socket_path=path,
            )

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(path))
            return sock
        except FileNotFoundError as exc:
            sock.close()
            raise LmmsConnectionError(
                f"LMMS IPC socket not found at '{path}'. "
                "Start LMMS in GUI mode (IPC is enabled by default) or launch it with "
                f"`lmms --ipc-socket {path}` / set LMMS_IPC_SOCKET.",
                socket_path=path,
            ) from exc
        except ConnectionRefusedError as exc:
            sock.close()
            raise LmmsConnectionError(
                f"Connection refused on LMMS IPC socket '{path}'. "
                "LMMS may have exited leaving a stale socket file; restart LMMS "
                "(it automatically cleans up stale sockets on startup).",
                socket_path=path,
            ) from exc
        except PermissionError as exc:
            sock.close()
            raise LmmsConnectionError(
                f"Permission denied connecting to LMMS IPC socket '{path}'. "
                "LMMS restricts socket permissions to the owning user (0600).",
                socket_path=path,
            ) from exc
        except TimeoutError as exc:
            sock.close()
            raise LmmsConnectionError(
                f"Timed out after {timeout:g}s connecting to LMMS IPC socket '{path}'.",
                socket_path=path,
            ) from exc
        except OSError as exc:
            sock.close()
            hint = (
                "Check that LMMS is running with IPC enabled and that the socket path is valid."
                if exc.errno != errno.ENOTSOCK
                else f"'{path}' exists but is not a Unix domain socket."
            )
            raise LmmsConnectionError(
                f"Failed to connect to LMMS IPC socket '{path}': {exc}. {hint}",
                socket_path=path,
            ) from exc

    def _ensure_connected_locked(self, timeout: float) -> socket.socket:
        path = self.socket_path
        if self._sock is None:
            self._sock = self._connect_new(path, timeout)
            self._recv_buf.clear()
        else:
            self._sock.settimeout(timeout)
        return self._sock

    def _encode_message(self, payload: dict[str, Any]) -> bytes:
        try:
            raw = json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise LmmsProtocolError(f"Failed to serialize JSON-RPC request: {exc}") from exc

        if "\n" in raw or "\r" in raw:
            raise LmmsProtocolError("Serialized JSON-RPC payload contains raw newline characters.")

        data = (raw + "\n").encode("utf-8")
        if len(data) > MAX_LINE_BYTES:
            raise LmmsProtocolError(
                f"Encoded request size ({len(data)} bytes) exceeds maximum line limit ({MAX_LINE_BYTES} bytes)."
            )
        return data

    def _read_line_from(self, sock: socket.socket, buf: bytearray, path: Path, timeout: float) -> bytes:
        sock.settimeout(timeout)
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx != -1:
                line = bytes(buf[:nl_idx])
                del buf[: nl_idx + 1]
                if len(line) > MAX_LINE_BYTES:
                    raise LmmsProtocolError(
                        f"Response line ({len(line)} bytes) exceeds maximum limit ({MAX_LINE_BYTES} bytes)."
                    )
                if not line.strip():
                    continue  # Ignore blank/whitespace-only lines per spec §1.2
                return line

            if len(buf) > MAX_LINE_BYTES:
                buf.clear()
                raise LmmsProtocolError(
                    f"Response exceeded maximum line limit ({MAX_LINE_BYTES} bytes) without newline terminator."
                )

            try:
                chunk = sock.recv(_RECV_CHUNK_SIZE)
            except TimeoutError as exc:
                raise LmmsConnectionError(
                    f"Timed out after {timeout:g}s waiting for response from LMMS on '{path}'.",
                    socket_path=path,
                ) from exc
            except OSError as exc:
                raise LmmsConnectionError(
                    f"Lost connection to LMMS on '{path}' while reading response: {exc}",
                    socket_path=path,
                ) from exc

            if not chunk:
                raise LmmsConnectionError(
                    f"LMMS closed the IPC connection on '{path}' before sending a complete response.",
                    socket_path=path,
                )

            buf.extend(chunk)

    def _parse_response(self, raw_line: bytes, expected_id: int) -> Any:
        try:
            text = raw_line.decode("utf-8")
            msg = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LmmsProtocolError(f"Invalid JSON received from LMMS: {exc}") from exc

        if not isinstance(msg, dict):
            raise LmmsProtocolError(f"Expected JSON object response, got {type(msg).__name__}.")

        if msg.get("jsonrpc") != "2.0":
            raise LmmsProtocolError(f"Unexpected jsonrpc version: {msg.get('jsonrpc')!r}")

        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            if not isinstance(err, dict):
                raise LmmsProtocolError(f"Malformed JSON-RPC error object: {err!r}")
            code = int(err.get("code", -32603))
            message = str(err.get("message", "Unknown LMMS error"))
            raise LmmsRpcError(code=code, message=message, data=err.get("data"))

        resp_id = msg.get("id")
        if resp_id != expected_id:
            raise LmmsProtocolError(
                f"Mismatched JSON-RPC response id: expected {expected_id!r}, got {resp_id!r}."
            )

        if "result" not in msg:
            raise LmmsProtocolError("JSON-RPC response missing both 'result' and 'error'.")

        return msg["result"]

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Send a JSON-RPC 2.0 request and return its `result` payload."""
        if not method or not isinstance(method, str):
            raise ValueError("method must be a non-empty string")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dict or None")

        effective_timeout = self.timeout if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise ValueError("timeout must be > 0")

        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": {} if params is None else params,
            }
            wire = self._encode_message(payload)
            path = self.socket_path

            keep_open = self.persistent or self._in_context
            if not keep_open:
                sock = self._connect_new(path, effective_timeout)
                buf = bytearray()
                try:
                    try:
                        sock.sendall(wire)
                    except OSError as exc:
                        raise LmmsConnectionError(
                            f"Failed to send request '{method}' to LMMS on '{path}': {exc}",
                            socket_path=path,
                        ) from exc
                    raw_line = self._read_line_from(sock, buf, path, effective_timeout)
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass
                return self._parse_response(raw_line, req_id)

            # Persistent mode: retry once if an idle cached socket was dropped by LMMS
            reused = self._sock is not None
            for attempt in range(2):
                sock = self._ensure_connected_locked(effective_timeout)
                try:
                    sock.sendall(wire)
                    raw_line = self._read_line_from(sock, self._recv_buf, path, effective_timeout)
                    return self._parse_response(raw_line, req_id)
                except (BrokenPipeError, ConnectionResetError, LmmsConnectionError) as exc:
                    self._close_locked()
                    if reused and attempt == 0:
                        reused = False
                        continue
                    if isinstance(exc, LmmsConnectionError):
                        raise
                    raise LmmsConnectionError(
                        f"Connection lost during '{method}' on '{path}': {exc}",
                        socket_path=path,
                    ) from exc
                except OSError as exc:
                    self._close_locked()
                    raise LmmsConnectionError(
                        f"Socket error during '{method}' on '{path}': {exc}",
                        socket_path=path,
                    ) from exc
                except LmmsProtocolError:
                    self._close_locked()
                    raise

            raise LmmsConnectionError(f"Failed to complete '{method}' on '{path}'.", socket_path=path)

    def notify(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        """Send a JSON-RPC 2.0 notification (no `id`, no response expected)."""
        if not method or not isinstance(method, str):
            raise ValueError("method must be a non-empty string")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a dict or None")

        effective_timeout = self.timeout if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise ValueError("timeout must be > 0")

        with self._lock:
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "method": method,
                "params": {} if params is None else params,
            }
            wire = self._encode_message(payload)
            path = self.socket_path
            keep_open = self.persistent or self._in_context

            if not keep_open:
                sock = self._connect_new(path, effective_timeout)
                try:
                    sock.sendall(wire)
                except OSError as exc:
                    raise LmmsConnectionError(
                        f"Failed to send notification '{method}' to LMMS on '{path}': {exc}",
                        socket_path=path,
                    ) from exc
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass
                return

            reused = self._sock is not None
            for attempt in range(2):
                sock = self._ensure_connected_locked(effective_timeout)
                try:
                    sock.sendall(wire)
                    return
                except (BrokenPipeError, ConnectionResetError) as exc:
                    self._close_locked()
                    if reused and attempt == 0:
                        reused = False
                        continue
                    raise LmmsConnectionError(
                        f"Failed to send notification '{method}' to LMMS on '{path}': {exc}",
                        socket_path=path,
                    ) from exc
                except OSError as exc:
                    self._close_locked()
                    raise LmmsConnectionError(
                        f"Socket error sending notification '{method}' on '{path}': {exc}",
                        socket_path=path,
                    ) from exc

    def ping(self) -> dict[str, Any]:
        """Convenience helper for `ping`."""
        return self.call("ping")

    def get_state(self) -> dict[str, Any]:
        """Convenience helper for `state.get`."""
        return self.call("state.get")

    # ------------------------------------------------------------------
    # v2 Convenience Helpers (Presets, Sound Shaping, Mixer Effects/Sends)
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_params(params: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in params.items() if v is not None}

    def list_presets(
        self,
        *,
        search: str | None = None,
        category: str | None = None,
        kind: str = "all",
        source: str = "all",
        limit: int = 100,
    ) -> dict[str, Any]:
        """List factory, user, and system presets (.xpf, .xiz) and SoundFonts (.sf2/.sf3)."""
        params = self._clean_params(
            {
                "search": search,
                "category": category,
                "kind": kind,
                "source": source,
                "limit": limit,
            }
        )
        return self.call("assets.list_presets", params)

    def load_preset(
        self,
        track_id: int,
        path: str,
        *,
        bank: int | None = None,
        patch: int | None = None,
        preserve_name: bool = False,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Load an .xpf, .xiz, or .sf2/.sf3 preset onto an existing InstrumentTrack."""
        params = self._clean_params(
            {
                "track_id": track_id,
                "path": path,
                "bank": bank,
                "patch": patch,
                "preserve_name": preserve_name,
                "name": name,
            }
        )
        return self.call("track.load_preset", params)

    def get_sound_shaping(self, track_id: int) -> dict[str, Any]:
        """Inspect filter, ADSR envelopes, and LFO settings of an InstrumentTrack."""
        return self.call("instrument.get_sound_shaping", {"track_id": track_id})

    def set_sound_shaping(
        self,
        track_id: int,
        *,
        filter: dict[str, Any] | None = None,
        volume: dict[str, Any] | None = None,
        cutoff: dict[str, Any] | None = None,
        resonance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update filter, ADSR envelopes, and/or LFO parameters on an InstrumentTrack."""
        params = self._clean_params(
            {
                "track_id": track_id,
                "filter": filter,
                "volume": volume,
                "cutoff": cutoff,
                "resonance": resonance,
            }
        )
        return self.call("instrument.set_sound_shaping", params)

    def get_mixer_effects(
        self,
        channel: int,
        *,
        effect_index: int | None = None,
    ) -> dict[str, Any]:
        """Inspect effects and their automatable parameters on a mixer channel."""
        params = self._clean_params(
            {
                "channel": channel,
                "effect_index": effect_index,
            }
        )
        return self.call("mixer.get_effects", params)

    def set_mixer_effect_params(
        self,
        channel: int,
        effect_index: int,
        *,
        enabled: bool | None = None,
        bypass: bool | None = None,
        wet: float | None = None,
        auto_quit: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update enabled/bypass, wet, auto_quit, and control params of a mixer effect."""
        rpc_params = self._clean_params(
            {
                "channel": channel,
                "effect_index": effect_index,
                "enabled": enabled,
                "bypass": bypass,
                "wet": wet,
                "auto_quit": auto_quit,
                "params": params,
            }
        )
        return self.call("mixer.set_effect_params", rpc_params)

    def remove_mixer_effect(self, channel: int, effect_index: int) -> dict[str, Any]:
        """Remove an audio effect from a mixer channel's effect chain by index."""
        return self.call(
            "mixer.remove_effect",
            {"channel": channel, "effect_index": effect_index},
        )

    def set_mixer_send(
        self,
        from_channel: int,
        to_channel: int,
        *,
        amount: float = 1.0,
    ) -> dict[str, Any]:
        """Create or update a mixer send from `from_channel` to `to_channel` (amount 0.0..1.0)."""
        return self.call(
            "mixer.set_send",
            {
                "from_channel": from_channel,
                "to_channel": to_channel,
                "amount": amount,
            },
        )

    def remove_mixer_send(self, from_channel: int, to_channel: int) -> dict[str, Any]:
        """Remove a mixer send route from `from_channel` to `to_channel`."""
        return self.call(
            "mixer.remove_send",
            {"from_channel": from_channel, "to_channel": to_channel},
        )
