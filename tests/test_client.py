"""Tests for LmmsClient socket discovery, wire framing, reconnection, and errors."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import time
from pathlib import Path

import pytest

from lmms_mcp.client import (
    LmmsClient,
    LmmsConnectionError,
    LmmsProtocolError,
    LmmsRpcError,
    resolve_socket_path,
)
from tests.mock_server import MockLmmsServer, RpcFault


def test_socket_discovery_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LMMS_IPC_SOCKET", "/env/lmms.sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/9999")

    # 1. Explicit argument wins
    assert resolve_socket_path("/explicit/lmms.sock") == Path("/explicit/lmms.sock")

    # 2. LMMS_IPC_SOCKET env wins over XDG_RUNTIME_DIR
    assert resolve_socket_path() == Path("/env/lmms.sock")

    # 3. $XDG_RUNTIME_DIR/lmms-ipc.sock wins over /tmp fallback
    monkeypatch.delenv("LMMS_IPC_SOCKET")
    assert resolve_socket_path() == Path("/run/user/9999/lmms-ipc.sock")

    # 4. /tmp/lmms-ipc-<uid>.sock fallback
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert resolve_socket_path() == Path(f"/tmp/lmms-ipc-{os.getuid()}.sock")


def test_per_call_and_utf8_roundtrip() -> None:
    with MockLmmsServer() as srv:
        client = LmmsClient(srv.socket_path)
        pong = client.ping()
        assert pong["pong"] is True
        assert pong["version"] == "1.3.0-alpha"

        res = client.call("track.update", {"track_id": 10, "name": "Türkçe Bas — 808"})
        assert res["echo_method"] == "track.update"
        assert res["echo_params"]["name"] == "Türkçe Bas — 808"
        assert len(srv.requests) == 2


def test_persistent_session_and_auto_reconnect() -> None:
    with MockLmmsServer() as srv:
        srv.drop_after_first_request = True
        with LmmsClient(srv.socket_path) as client:
            r1 = client.ping()
            assert r1["pong"] is True
            # Give server a brief moment to close the socket after first request
            time.sleep(0.05)
            # Second call should transparently reconnect and succeed
            srv.drop_after_first_request = False
            r2 = client.ping()
            assert r2["pong"] is True
            assert len(srv.requests) == 2


def test_leading_blank_lines_ignored_and_large_payload() -> None:
    with MockLmmsServer() as srv:
        srv.leading_blank_lines = 3
        big_list = [{"idx": i, "path": f"drums/sample_{i:04d}.ogg"} for i in range(1500)]
        srv.register("assets.list_samples", lambda _m, _p, _id: {"samples": big_list})

        client = LmmsClient(srv.socket_path)
        res = client.call("assets.list_samples", {"category": "drums"})
        assert len(res["samples"]) == 1500
        assert res["samples"][-1]["path"] == "drums/sample_1499.ogg"


def test_notification_sends_without_id() -> None:
    with MockLmmsServer() as srv:
        client = LmmsClient(srv.socket_path)
        client.notify("transport.stop", {})
        # Wait briefly for threaded server to record notification
        deadline = time.monotonic() + 2.0
        while not srv.notifications and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv.notifications == [{"method": "transport.stop", "params": {}}]
        assert srv.requests == []


def test_rpc_error_propagates_code_message_and_data() -> None:
    with MockLmmsServer() as srv:
        def _fail(_m: str, params: dict[str, object], _id: object) -> dict[str, object]:
            raise RpcFault(-32001, "Track not found", {"track_id": params["track_id"]})

        srv.register("track.delete", _fail)
        client = LmmsClient(srv.socket_path)
        with pytest.raises(LmmsRpcError) as exc_info:
            client.call("track.delete", {"track_id": 9999})
        assert exc_info.value.code == -32001
        assert exc_info.value.message == "Track not found"
        assert exc_info.value.data == {"track_id": 9999}
        assert "-32001" in str(exc_info.value)


def test_missing_socket_gives_actionable_error() -> None:
    missing = Path("/tmp/definitely-does-not-exist-lmms-test.sock")
    if missing.exists():
        missing.unlink()
    client = LmmsClient(missing)
    with pytest.raises(LmmsConnectionError) as exc_info:
        client.ping()
    msg = str(exc_info.value)
    assert "not found" in msg
    assert "LMMS" in msg


def test_stale_socket_refused_gives_actionable_error() -> None:
    with tempfile.TemporaryDirectory(prefix="lmms-stale-") as tmp:
        stale_path = Path(tmp) / "stale.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(stale_path))
        sock.close()  # Leave dead socket file on disk

        client = LmmsClient(stale_path)
        with pytest.raises(LmmsConnectionError) as exc_info:
            client.ping()
        assert "refused" in str(exc_info.value).lower()


def test_timeout_error() -> None:
    with MockLmmsServer() as srv:
        def _slow(_m: str, _p: dict[str, object], _id: object) -> dict[str, object]:
            time.sleep(0.35)
            return {"ok": True}

        srv.register("project.render", _slow)
        client = LmmsClient(srv.socket_path, timeout=0.08)
        with pytest.raises(LmmsConnectionError) as exc_info:
            client.call("project.render", {"output_path": "/tmp/a.wav"})
        assert "Timed out" in str(exc_info.value)


def test_protocol_errors_malformed_json_and_mismatched_id() -> None:
    with MockLmmsServer() as srv:
        srv.raw_response_override = lambda _line: b"{not valid json\n"
        client = LmmsClient(srv.socket_path)
        with pytest.raises(LmmsProtocolError, match="Invalid JSON"):
            client.ping()

        srv.raw_response_override = lambda _line: (
            json.dumps({"jsonrpc": "2.0", "id": 99999, "result": {}}).encode() + b"\n"
        )
        with pytest.raises(LmmsProtocolError, match="Mismatched JSON-RPC response id"):
            client.ping()

        srv.raw_response_override = lambda _line: (
            json.dumps({"jsonrpc": "1.0", "id": 3, "result": {}}).encode() + b"\n"
        )
        with pytest.raises(LmmsProtocolError, match="Unexpected jsonrpc version"):
            client.ping()


def test_v2_client_convenience_methods() -> None:
    with MockLmmsServer() as srv:
        srv.register_v2_handlers()
        client = LmmsClient(srv.socket_path)

        # 1. assets.list_presets
        presets = client.list_presets(search="reece", category="TripleOscillator", kind="xpf", source="factory", limit=25)
        assert presets["total_matched"] == 1
        assert srv.requests[-1]["method"] == "assets.list_presets"
        assert srv.requests[-1]["params"] == {
            "search": "reece",
            "category": "TripleOscillator",
            "kind": "xpf",
            "source": "factory",
            "limit": 25,
        }

        # 2. track.load_preset (.xpf and .sf2 with bank/patch)
        loaded_xpf = client.load_preset(101, "TripleOscillator/DirtyReece.xpf", preserve_name=True, name="Reece")
        assert loaded_xpf["kind"] == "xpf"
        assert srv.requests[-1]["method"] == "track.load_preset"
        assert srv.requests[-1]["params"] == {
            "track_id": 101,
            "path": "TripleOscillator/DirtyReece.xpf",
            "preserve_name": True,
            "name": "Reece",
        }

        loaded_sf2 = client.load_preset(102, "FluidR3_GM.sf2", bank=0, patch=33)
        assert loaded_sf2["kind"] == "sf2"
        assert loaded_sf2["bank"] == 0
        assert loaded_sf2["patch"] == 33
        assert srv.requests[-1]["params"] == {
            "track_id": 102,
            "path": "FluidR3_GM.sf2",
            "bank": 0,
            "patch": 33,
            "preserve_name": False,
        }

        # 3. instrument.get_sound_shaping & set_sound_shaping
        shaping = client.get_sound_shaping(101)
        assert shaping["track_id"] == 101
        assert srv.requests[-1]["method"] == "instrument.get_sound_shaping"

        updated_shaping = client.set_sound_shaping(
            101,
            filter={"enabled": True, "type": "low-pass", "cutoff": 1200.0, "resonance": 1.2},
            volume={"envelope": {"attack": 0.02, "decay": 0.3, "sustain": 0.5, "release": 0.2, "amount": 1.0}},
        )
        assert updated_shaping["filter"]["enabled"] is True
        assert updated_shaping["volume"]["used"] is True
        assert srv.requests[-1]["method"] == "instrument.set_sound_shaping"
        assert "cutoff" not in srv.requests[-1]["params"]

        # 4. mixer.get_effects
        fx = client.get_mixer_effects(1, effect_index=0)
        assert fx["channel"] == 1
        assert fx["effects"][0]["plugin"] == "reverbsc"
        assert srv.requests[-1]["method"] == "mixer.get_effects"
        assert srv.requests[-1]["params"] == {"channel": 1, "effect_index": 0}

        # 5. mixer.set_effect_params
        fx_upd = client.set_mixer_effect_params(
            1, 0, enabled=True, wet=0.45, auto_quit=1500.0, params={"Size": 0.8}
        )
        assert fx_upd["wet"] == 0.45
        assert fx_upd["updated"] == ["Size"]
        assert srv.requests[-1]["method"] == "mixer.set_effect_params"
        assert srv.requests[-1]["params"] == {
            "channel": 1,
            "effect_index": 0,
            "enabled": True,
            "wet": 0.45,
            "auto_quit": 1500.0,
            "params": {"Size": 0.8},
        }

        # 6. mixer.remove_effect
        fx_rm = client.remove_mixer_effect(1, 0)
        assert fx_rm["ok"] is True
        assert srv.requests[-1]["method"] == "mixer.remove_effect"
        assert srv.requests[-1]["params"] == {"channel": 1, "effect_index": 0}

        # 7. mixer.set_send & mixer.remove_send
        send_res = client.set_mixer_send(1, 2, amount=0.35)
        assert send_res["created"] is True
        assert send_res["amount"] == 0.35
        assert srv.requests[-1]["method"] == "mixer.set_send"
        assert srv.requests[-1]["params"] == {"from_channel": 1, "to_channel": 2, "amount": 0.35}

        rm_send = client.remove_mixer_send(1, 2)
        assert rm_send["ok"] is True
        assert srv.requests[-1]["method"] == "mixer.remove_send"
        assert srv.requests[-1]["params"] == {"from_channel": 1, "to_channel": 2}
