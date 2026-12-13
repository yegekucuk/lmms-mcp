"""Tests for the `lmms-ipc` CLI entrypoint."""

from __future__ import annotations

import io
import json
import math
import struct
import time
import wave
from pathlib import Path

from lmms_mcp.cli import run_cli
from tests.mock_server import MockLmmsServer, RpcFault


def test_cli_socket_ping_state_and_call() -> None:
    with MockLmmsServer() as srv:
        # socket
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--socket", str(srv.socket_path), "socket"], stdout=out, stderr=err)
        assert code == 0
        sock_info = json.loads(out.getvalue())
        assert sock_info == {"socket": str(srv.socket_path), "exists": True}

        # ping
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--socket", str(srv.socket_path), "ping"], stdout=out, stderr=err)
        assert code == 0
        assert json.loads(out.getvalue())["pong"] is True

        # state (--compact)
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--socket", str(srv.socket_path), "--compact", "state"], stdout=out, stderr=err)
        assert code == 0
        raw = out.getvalue().strip()
        assert "\n" not in raw
        assert json.loads(raw)["ticks_per_bar"] == 192

        # call with inline JSON
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "call", "transport.set_tempo", '{"bpm":128}'],
            stdout=out,
            stderr=err,
        )
        assert code == 0
        res = json.loads(out.getvalue())
        assert res["echo_method"] == "transport.set_tempo"
        assert res["echo_params"] == {"bpm": 128}

        # call reading JSON from stdin ('-')
        out, err = io.StringIO(), io.StringIO()
        inp = io.StringIO('{"container":"pattern"}')
        code = run_cli(
            ["--socket", str(srv.socket_path), "call", "track.list", "-"],
            stdout=out,
            stderr=err,
            stdin=inp,
        )
        assert code == 0
        assert json.loads(out.getvalue())["echo_params"] == {"container": "pattern"}

        # notify
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "notify", "transport.stop"],
            stdout=out,
            stderr=err,
        )
        assert code == 0
        deadline = time.monotonic() + 2.0
        while not srv.notifications and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv.notifications == [{"method": "transport.stop", "params": {}}]


def test_cli_error_exit_codes() -> None:
    # Missing socket -> exit 2
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["--socket", "/tmp/no-such-lmms-cli.sock", "ping"], stdout=out, stderr=err)
    assert code == 2
    assert "connection error:" in err.getvalue()

    with MockLmmsServer() as srv:
        # Invalid JSON params -> exit 1
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--socket", str(srv.socket_path), "call", "ping", "{bad"], stdout=out, stderr=err)
        assert code == 1
        assert "Invalid JSON" in err.getvalue()

        # RPC error -> exit 1
        def _err(_m: str, _p: dict[str, object], _id: object) -> dict[str, object]:
            raise RpcFault(-32601, "Method not found")

        srv.register("nope.method", _err)
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--socket", str(srv.socket_path), "call", "nope.method"], stdout=out, stderr=err)
        assert code == 1
        assert "-32601" in err.getvalue()


def test_cli_v2_subcommands_and_analyze(tmp_path: Path) -> None:
    # Create a tiny synthetic WAV for local `analyze`
    wav_path = tmp_path / "cli-test.wav"
    sr = 44100
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(sr // 5):
            val = int(0.4 * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / sr))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))

    # 1. `analyze` runs locally without any LMMS socket
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["analyze", str(wav_path)], stdout=out, stderr=err)
    assert code == 0, err.getvalue()
    analysis = json.loads(out.getvalue())
    assert analysis["sample_rate"] == 44100
    assert analysis["is_silent"] is False

    # Missing file -> exit 1
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["analyze", str(tmp_path / "missing.wav")], stdout=out, stderr=err)
    assert code == 1
    assert "error:" in err.getvalue()

    with MockLmmsServer() as srv:
        srv.register_v2_handlers()

        # 2. presets
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            [
                "--socket",
                str(srv.socket_path),
                "presets",
                "--search",
                "reece",
                "--kind",
                "xpf",
                "--source",
                "factory",
            ],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert json.loads(out.getvalue())["total_matched"] == 1
        assert srv.requests[-1]["method"] == "assets.list_presets"

        # 3. load-preset
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            [
                "--socket",
                str(srv.socket_path),
                "load-preset",
                "101",
                "FluidR3_GM.sf2",
                "--bank",
                "0",
                "--patch",
                "33",
                "--name",
                "Finger Bass",
            ],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        loaded = json.loads(out.getvalue())
        assert loaded["kind"] == "sf2"
        assert loaded["patch"] == 33
        assert loaded["track"]["name"] == "Finger Bass"

        # 4. sound-shaping (get & set)
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "sound-shaping", "101"],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert json.loads(out.getvalue())["track_id"] == 101
        assert srv.requests[-1]["method"] == "instrument.get_sound_shaping"

        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            [
                "--socket",
                str(srv.socket_path),
                "sound-shaping",
                "101",
                "--set",
                '{"filter":{"enabled":true,"cutoff":800.0},"volume":{"envelope":{"amount":1.0}}}',
            ],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        shaped = json.loads(out.getvalue())
        assert shaped["filter"]["enabled"] is True
        assert shaped["volume"]["used"] is True
        assert srv.requests[-1]["method"] == "instrument.set_sound_shaping"

        # 5. mixer-effects
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "mixer-effects", "1", "--effect-index", "0"],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert json.loads(out.getvalue())["effects"][0]["plugin"] == "reverbsc"
        assert srv.requests[-1]["method"] == "mixer.get_effects"

        # 6. mixer-send (set & remove)
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "mixer-send", "1", "2", "--amount", "0.35"],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert json.loads(out.getvalue())["amount"] == 0.35
        assert srv.requests[-1]["method"] == "mixer.set_send"

        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["--socket", str(srv.socket_path), "mixer-send", "1", "2", "--remove"],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert json.loads(out.getvalue())["ok"] is True
        assert srv.requests[-1]["method"] == "mixer.remove_send"
