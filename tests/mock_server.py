"""Real in-process AF_UNIX newline-delimited JSON-RPC 2.0 mock server for testing."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

HandlerFn = Callable[[str, dict[str, Any], Any], dict[str, Any]]


class MockLmmsServer:
    """Threaded AF_UNIX server speaking LMMS's newline-delimited JSON-RPC 2.0 wire format."""

    def __init__(self, socket_path: Path | None = None) -> None:
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        if socket_path is None:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="lmms-test-")
            self.socket_path = Path(self._tmpdir.name) / "ipc.sock"
        else:
            self.socket_path = socket_path

        self._sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._client_threads: list[threading.Thread] = []
        self._lock = threading.Lock()

        self.requests: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.handlers: dict[str, HandlerFn] = {}
        self.raw_response_override: Callable[[bytes], bytes | None] | None = None
        self.drop_after_first_request = False
        self.leading_blank_lines = 0

    def register(self, method: str, fn: HandlerFn) -> None:
        self.handlers[method] = fn

    def register_v2_handlers(self) -> None:
        """Register realistic v2 canned handlers for preset, sound shaping, and mixer tests."""
        self.register(
            "assets.list_presets",
            lambda _m, p, _id: {
                "factory_dir": "/path/to/lmms/data/presets/",
                "user_dir": "/path/to/user/lmms/presets/",
                "sf2_dirs": ["/usr/share/sounds/sf2"],
                "total_matched": 1,
                "presets": [
                    {
                        "kind": p.get("kind") if p.get("kind") not in (None, "all") else "xpf",
                        "source": p.get("source") if p.get("source") not in (None, "all") else "factory",
                        "name": "DirtyReece",
                        "category": p.get("category") or "TripleOscillator",
                        "relative_path": "TripleOscillator/DirtyReece.xpf",
                        "path": "/path/to/lmms/data/presets/TripleOscillator/DirtyReece.xpf",
                    }
                ],
            },
        )
        self.register(
            "track.load_preset",
            lambda _m, p, _id: {
                "track": {
                    "id": p["track_id"],
                    "index": 0,
                    "container": "song",
                    "type": "instrument",
                    "name": p.get("name") or "DirtyReece",
                    "muted": False,
                    "solo": False,
                    "clip_count": 0,
                    "instrument": "sf2player" if str(p["path"]).endswith((".sf2", ".sf3")) else "tripleoscillator",
                    "volume": 100.0,
                    "panning": 0.0,
                    "pitch": 0.0,
                    "base_note": 69,
                    "mixer_channel": 0,
                },
                "preset_path": p["path"],
                "kind": (
                    "sf2"
                    if str(p["path"]).endswith((".sf2", ".sf3"))
                    else ("xiz" if str(p["path"]).endswith(".xiz") else "xpf")
                ),
                **(
                    {"bank": p.get("bank", 0), "patch": p.get("patch", 0)}
                    if str(p["path"]).endswith((".sf2", ".sf3"))
                    else {}
                ),
            },
        )

        def _sound_shaping(_m: str, p: dict[str, Any], _id: Any) -> dict[str, Any]:
            flt = p.get("filter") or {}
            vol = p.get("volume") or {}
            vol_env = vol.get("envelope") or {}
            vol_lfo = vol.get("lfo") or {}
            return {
                "track_id": p["track_id"],
                "instrument": "tripleoscillator",
                "filter": {
                    "enabled": bool(flt.get("enabled", False)),
                    "type": 0,
                    "type_name": "Low-pass",
                    "available_types": ["Low-pass", "Hi-pass", "Band-pass csg", "Moog"],
                    "cutoff": float(flt.get("cutoff", 14000.0)),
                    "resonance": float(flt.get("resonance", 0.5)),
                },
                "volume": {
                    "used": bool(vol_env.get("amount", 0.0) != 0.0 or vol_lfo.get("amount", 0.0) != 0.0),
                    "envelope": {
                        "predelay": float(vol_env.get("predelay", 0.0)),
                        "attack": float(vol_env.get("attack", 0.0)),
                        "hold": float(vol_env.get("hold", 0.5)),
                        "decay": float(vol_env.get("decay", 0.5)),
                        "sustain": float(vol_env.get("sustain", 0.5)),
                        "release": float(vol_env.get("release", 0.1)),
                        "amount": float(vol_env.get("amount", 0.0)),
                    },
                    "lfo": {
                        "predelay": float(vol_lfo.get("predelay", 0.0)),
                        "attack": float(vol_lfo.get("attack", 0.0)),
                        "speed": float(vol_lfo.get("speed", 0.1)),
                        "amount": float(vol_lfo.get("amount", 0.0)),
                        "wave": str(vol_lfo.get("wave", "sine")),
                        "wave_index": 0,
                        "x100": bool(vol_lfo.get("x100", False)),
                        "modulate_env_amount": bool(vol_lfo.get("modulate_env_amount", False)),
                    },
                },
                "cutoff": {"used": False, "envelope": {}, "lfo": {}},
                "resonance": {"used": False, "envelope": {}, "lfo": {}},
            }

        self.register("instrument.get_sound_shaping", _sound_shaping)
        self.register("instrument.set_sound_shaping", _sound_shaping)
        self.register(
            "mixer.get_effects",
            lambda _m, p, _id: {
                "channel": p["channel"],
                "channel_name": "Master" if p["channel"] == 0 else f"FX {p['channel']}",
                "fx_enabled": True,
                "effects": [
                    {
                        "index": p.get("effect_index", 0),
                        "plugin": "reverbsc",
                        "name": "ReverbSC",
                        "enabled": True,
                        "bypass": False,
                        "wet": 0.35,
                        "auto_quit_ms": 1000.0,
                        "auto_quit_enabled": True,
                        "params": [
                            {
                                "id": 5001,
                                "name": "Size",
                                "full_name": "ReverbSC>Size",
                                "type": "float",
                                "value": 0.7,
                                "min": 0.0,
                                "max": 1.0,
                                "step": 0.01,
                                "init": 0.5,
                            }
                        ],
                    }
                ],
            },
        )
        self.register(
            "mixer.set_effect_params",
            lambda _m, p, _id: {
                "channel": p["channel"],
                "effect_index": p["effect_index"],
                "plugin": "reverbsc",
                "name": "ReverbSC",
                "enabled": not p["bypass"] if "bypass" in p else p.get("enabled", True),
                "bypass": p["bypass"] if "bypass" in p else not p.get("enabled", True),
                "wet": p.get("wet", 0.35),
                "auto_quit_ms": p.get("auto_quit", p.get("auto_quit_ms", 1000.0)),
                "updated": sorted(list((p.get("params") or {}).keys())),
                "params": [],
            },
        )
        self.register(
            "mixer.remove_effect",
            lambda _m, p, _id: {
                "ok": True,
                "channel": p["channel"],
                "removed_index": p["effect_index"],
                "removed_plugin": "reverbsc",
                "removed_name": "ReverbSC",
                "remaining_effects": 0,
            },
        )
        self.register(
            "mixer.set_send",
            lambda _m, p, _id: {
                "from_channel": p["from_channel"],
                "to_channel": p["to_channel"],
                "amount": float(p.get("amount", 1.0)),
                "created": True,
                "sends": [
                    {"to_channel": 0, "to_name": "Master", "amount": 1.0},
                    {
                        "to_channel": p["to_channel"],
                        "to_name": f"FX {p['to_channel']}",
                        "amount": float(p.get("amount", 1.0)),
                    },
                ],
            },
        )
        self.register(
            "mixer.remove_send",
            lambda _m, p, _id: {
                "ok": True,
                "from_channel": p["from_channel"],
                "to_channel": p["to_channel"],
                "sends": [{"to_channel": 0, "to_name": "Master", "amount": 1.0}],
            },
        )

    def start(self) -> Path:
        if self.socket_path.exists():
            self.socket_path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        sock.listen(16)
        sock.settimeout(0.1)
        self._sock = sock
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.socket_path

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        for t in self._client_threads:
            t.join(timeout=1.0)
        self._client_threads.clear()
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    def __enter__(self) -> MockLmmsServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()
            self._client_threads.append(t)

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        handled_count = 0
        try:
            conn.settimeout(0.2)
            while not self._stop_event.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if not line.strip():
                        continue
                    response_bytes = self._process_line(line)
                    handled_count += 1
                    if response_bytes is not None:
                        prefix = b"\n" * self.leading_blank_lines
                        try:
                            conn.sendall(prefix + response_bytes)
                        except OSError:
                            return
                    if self.drop_after_first_request and handled_count >= 1:
                        return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _process_line(self, line: bytes) -> bytes | None:
        if self.raw_response_override is not None:
            return self.raw_response_override(line)

        try:
            req = json.loads(line.decode("utf-8"))
        except Exception:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            return (json.dumps(err) + "\n").encode("utf-8")

        method = req.get("method")
        params = req.get("params") or {}
        has_id = "id" in req
        req_id = req.get("id")

        with self._lock:
            if has_id:
                self.requests.append({"method": method, "params": params, "id": req_id})
            else:
                self.notifications.append({"method": method, "params": params})

        if not has_id:
            # JSON-RPC notification: execute without replying
            if method in self.handlers:
                self.handlers[method](method, params, None)
            return None

        if method in self.handlers:
            try:
                result = self.handlers[method](method, params, req_id)
                resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
            except RpcFault as fault:
                err_obj: dict[str, Any] = {"code": fault.code, "message": fault.message}
                if fault.data is not None:
                    err_obj["data"] = fault.data
                resp = {"jsonrpc": "2.0", "id": req_id, "error": err_obj}
            return (json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")

        # Default echo result for any documented LMMS method
        default_result: dict[str, Any]
        if method == "ping":
            default_result = {
                "pong": True,
                "version": "1.3.0-alpha",
                "pid": os.getpid(),
                "socket": str(self.socket_path),
            }
        elif method == "state.get":
            default_result = {
                "version": "1.3.0-alpha",
                "project_file": "",
                "modified": False,
                "tempo": 120,
                "time_signature": {"numerator": 4, "denominator": 4},
                "ticks_per_bar": 192,
                "steps_per_bar": 16,
                "master_volume": 100,
                "master_pitch": 0,
                "length_bars": 4,
                "transport": {
                    "playing": False,
                    "paused": False,
                    "stopped": True,
                    "exporting": False,
                    "play_mode": "none",
                    "play_pos_ticks": 0,
                    "play_pos_bar": 0,
                    "play_pos_beat": 0,
                },
                "current_pattern": 0,
                "counts": {"song_tracks": 1, "pattern_tracks": 1, "patterns": 1, "mixer_channels": 1},
            }
        else:
            default_result = {"ok": True, "echo_method": method, "echo_params": params}

        resp = {"jsonrpc": "2.0", "id": req_id, "result": default_result}
        return (json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


class RpcFault(Exception):
    """Helper exception for mock handlers to return a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
