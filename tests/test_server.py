"""Tests for FastMCP tool registration, invocation, ergonomics, and error surfacing."""

from __future__ import annotations

import asyncio
import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from lmms_mcp.server import ToolError, create_server
from tests.mock_server import MockLmmsServer, RpcFault


def _write_test_wav(path: Path, *, freq: float = 440.0, duration: float = 0.25, sr: int = 44100) -> None:
    n_frames = int(sr * duration)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_frames):
            val = int(0.5 * 32767.0 * math.sin(2.0 * math.pi * freq * i / sr))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))


EXPECTED_RPC_TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
    # 3.1 System & State (2)
    "lmms_ping": ("ping", {}),
    "lmms_get_state": ("state.get", {}),
    # 3.2 Transport (4)
    "lmms_transport_play": ("transport.play", {"mode": "song", "pos_ticks": 0}),
    "lmms_transport_stop": ("transport.stop", {}),
    "lmms_set_tempo": ("transport.set_tempo", {"bpm": 124}),
    "lmms_set_time_signature": ("transport.set_time_signature", {"numerator": 3, "denominator": 4}),
    # 3.3 Project Management (4)
    "lmms_project_new": ("project.new", {"clear_default_tracks": True}),
    "lmms_project_open": ("project.open", {"path": "/tmp/demo.mmpz"}),
    "lmms_project_save": ("project.save", {"path": "/tmp/out.mmpz", "with_resources": False}),
    "lmms_project_render": ("project.render", {"output_path": "/tmp/out.wav", "format": "wav", "sample_rate": 44100}),
    # 3.4 Tracks (5)
    "lmms_track_list": ("track.list", {"container": "all"}),
    "lmms_track_create_instrument": (
        "track.create_instrument",
        {
            "instrument": "audiofileprocessor",
            "container": "pattern",
            "name": "Kick",
            "sample_path": "drums/kick01.ogg",
            "base_note": "A4",
        },
    ),
    "lmms_track_update": ("track.update", {"track_id": 1042, "volume": 110.0, "base_note": "C4"}),
    "lmms_track_delete": ("track.delete", {"track_id": 1042}),
    "lmms_track_load_preset": (
        "track.load_preset",
        {"track_id": 1042, "path": "TripleOscillator/DirtyReece.xpf", "preserve_name": False},
    ),
    # 3.5 Instrument Parameters & Sound Shaping (4)
    "lmms_instrument_get_params": ("instrument.get_params", {"track_id": 1042}),
    "lmms_instrument_set_params": (
        "instrument.set_params",
        {"track_id": 1042, "params": {"Gain": 1.25}},
    ),
    "lmms_instrument_get_sound_shaping": ("instrument.get_sound_shaping", {"track_id": 1042}),
    "lmms_instrument_set_sound_shaping": (
        "instrument.set_sound_shaping",
        {
            "track_id": 1042,
            "filter": {"enabled": True, "type": "low-pass", "cutoff": 1200.0},
            "volume": {"envelope": {"attack": 0.02, "decay": 0.3, "sustain": 0.5, "release": 0.2, "amount": 1.0}},
        },
    ),
    # 3.6 Clips & Notes (5)
    "lmms_clip_list": ("clip.list", {"track_id": 1042}),
    "lmms_clip_create": ("clip.create", {"track_id": 1042, "start_bar": 0, "length_bars": 4}),
    "lmms_clip_get_notes": ("clip.get_notes", {"clip_id": 3001}),
    "lmms_clip_set_notes": (
        "clip.set_notes",
        {
            "clip_id": 3001,
            "notes": [
                {"pos": 0, "length": 48, "key": "C4", "volume": 110},
                {"step": 4, "key": "F#3"},
                {"beat": 2, "length": 24, "key": "Bb2"},
            ],
        },
    ),
    "lmms_clip_delete": ("clip.delete", {"clip_id": 3001}),
    # 3.7 Patterns (3)
    "lmms_pattern_list": ("pattern.list", {}),
    "lmms_pattern_create": ("pattern.create", {"name": "Groove", "place_at_bar": 0, "length_bars": 4}),
    "lmms_pattern_set_steps": (
        "pattern.set_steps",
        {"track_id": 1042, "steps": "x--- x--- | x--- x---", "key": "A4"},
    ),
    # 3.8 Mixer, Effects & Sends (9)
    "lmms_mixer_list": ("mixer.list", {}),
    "lmms_mixer_create_channel": ("mixer.create_channel", {"name": "Drums", "volume": 0.9}),
    "lmms_mixer_set_channel": ("mixer.set_channel", {"channel": 1, "volume": 0.85, "muted": False}),
    "lmms_mixer_add_effect": ("mixer.add_effect", {"channel": 1, "effect": "reverbsc", "wet": 0.2}),
    "lmms_mixer_get_effects": ("mixer.get_effects", {"channel": 1}),
    "lmms_mixer_set_effect_params": (
        "mixer.set_effect_params",
        {"channel": 1, "effect_index": 0, "wet": 0.4, "params": {"Size": 0.7}},
    ),
    "lmms_mixer_remove_effect": ("mixer.remove_effect", {"channel": 1, "effect_index": 0}),
    "lmms_mixer_set_send": ("mixer.set_send", {"from_channel": 1, "to_channel": 2, "amount": 0.35}),
    "lmms_mixer_remove_send": ("mixer.remove_send", {"from_channel": 1, "to_channel": 2}),
    # 3.9 Asset Discovery (4)
    "lmms_assets_list_samples": ("assets.list_samples", {"category": "drums", "query": "kick"}),
    "lmms_assets_list_instruments": ("assets.list_instruments", {}),
    "lmms_assets_list_effects": ("assets.list_effects", {"query": "reverb", "native_only": True}),
    "lmms_assets_list_presets": (
        "assets.list_presets",
        {"search": "reece", "kind": "xpf", "source": "factory"},
    ),
}

AUDIO_ANALYSIS_TOOLS = {"lmms_analyze_audio", "lmms_render_and_analyze"}
EXPECTED_ALL_TOOLS = set(EXPECTED_RPC_TOOLS.keys()) | AUDIO_ANALYSIS_TOOLS


def _extract_result_dict(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structured_content", None) is not None:
        return dict(call_result.structured_content)
    text = call_result.content[0].text
    return json.loads(text)


def test_all_42_tools_registered_with_docs_and_instructions() -> None:
    mcp = create_server("/tmp/unused-lmms.sock")
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 42
    assert names == EXPECTED_ALL_TOOLS
    for tool in tools:
        assert tool.description and len(tool.description.strip()) > 10

    assert mcp.instructions is not None
    assert "192" in mcp.instructions
    assert "12" in mcp.instructions
    assert "69" in mcp.instructions
    assert "envelope.amount" in mcp.instructions


def test_every_mcp_tool_invokes_exact_rpc_method() -> None:
    with MockLmmsServer() as srv:
        mcp = create_server(str(srv.socket_path))

        for tool_name, (expected_rpc_method, args) in EXPECTED_RPC_TOOLS.items():
            before = len(srv.requests)
            res = asyncio.run(mcp.call_tool(tool_name, args))
            payload = _extract_result_dict(res)
            assert len(srv.requests) == before + 1
            sent = srv.requests[-1]
            assert sent["method"] == expected_rpc_method
            if expected_rpc_method == "ping":
                assert payload["pong"] is True
            elif expected_rpc_method == "state.get":
                assert payload["ticks_per_bar"] == 192
            else:
                assert payload["echo_method"] == expected_rpc_method


def test_v2_mcp_tools_wire_payloads_and_responses() -> None:
    with MockLmmsServer() as srv:
        srv.register_v2_handlers()
        mcp = create_server(str(srv.socket_path))

        # Presets list & SF2 load
        presets = _extract_result_dict(
            asyncio.run(
                mcp.call_tool(
                    "lmms_assets_list_presets",
                    {"search": "reece", "category": "TripleOscillator", "kind": "xpf", "source": "factory"},
                )
            )
        )
        assert presets["total_matched"] == 1
        assert presets["presets"][0]["name"] == "DirtyReece"

        sf2 = _extract_result_dict(
            asyncio.run(
                mcp.call_tool(
                    "lmms_track_load_preset",
                    {"track_id": 200, "path": "FluidR3_GM.sf2", "bank": 0, "patch": 48, "name": "Strings"},
                )
            )
        )
        assert sf2["kind"] == "sf2"
        assert sf2["bank"] == 0
        assert sf2["patch"] == 48
        assert sf2["track"]["name"] == "Strings"

        # Sound shaping get/set
        shaping = _extract_result_dict(
            asyncio.run(
                mcp.call_tool(
                    "lmms_instrument_set_sound_shaping",
                    {
                        "track_id": 200,
                        "filter": {"enabled": True, "type": "low-pass", "cutoff": 900.0, "resonance": 1.5},
                        "volume": {
                            "envelope": {"attack": 0.05, "decay": 0.4, "sustain": 0.6, "release": 0.3, "amount": 1.0}
                        },
                    },
                )
            )
        )
        assert shaping["filter"]["enabled"] is True
        assert shaping["filter"]["cutoff"] == 900.0
        assert shaping["volume"]["used"] is True

        # Mixer effects & sends
        fx_list = _extract_result_dict(
            asyncio.run(mcp.call_tool("lmms_mixer_get_effects", {"channel": 1, "effect_index": 0}))
        )
        assert fx_list["effects"][0]["plugin"] == "reverbsc"

        fx_set = _extract_result_dict(
            asyncio.run(
                mcp.call_tool(
                    "lmms_mixer_set_effect_params",
                    {"channel": 1, "effect_index": 0, "bypass": True, "wet": 0.25, "auto_quit": 2000.0, "params": {"Size": 0.85}},
                )
            )
        )
        assert fx_set["bypass"] is True
        assert fx_set["enabled"] is False
        assert fx_set["updated"] == ["Size"]

        fx_rm = _extract_result_dict(
            asyncio.run(mcp.call_tool("lmms_mixer_remove_effect", {"channel": 1, "effect_index": 0}))
        )
        assert fx_rm["ok"] is True

        send_set = _extract_result_dict(
            asyncio.run(mcp.call_tool("lmms_mixer_set_send", {"from_channel": 1, "to_channel": 2, "amount": 0.4}))
        )
        assert send_set["created"] is True
        assert send_set["amount"] == 0.4

        send_rm = _extract_result_dict(
            asyncio.run(mcp.call_tool("lmms_mixer_remove_send", {"from_channel": 1, "to_channel": 2}))
        )
        assert send_rm["ok"] is True


def test_lmms_analyze_audio_and_render_and_analyze(tmp_path: Path) -> None:
    wav_file = tmp_path / "tone.wav"
    _write_test_wav(wav_file, freq=440.0, duration=0.25)

    # 1. lmms_analyze_audio works locally even with nonexistent socket
    mcp_local = create_server("/tmp/unused-lmms-analyze.sock")
    analysis = _extract_result_dict(
        asyncio.run(mcp_local.call_tool("lmms_analyze_audio", {"path": str(wav_file)}))
    )
    assert analysis["sample_rate"] == 44100
    assert analysis["channels"] == 2
    assert analysis["is_silent"] is False
    assert analysis["peak_dbfs"] is not None
    assert "spectral_balance" in analysis
    assert "summary" in analysis

    # Missing file -> ToolError
    with pytest.raises(ToolError):
        asyncio.run(mcp_local.call_tool("lmms_analyze_audio", {"path": str(tmp_path / "missing.wav")}))

    # 2. lmms_render_and_analyze with explicit output_path (kept) and omitted output_path (auto-cleaned)
    with MockLmmsServer() as srv:
        def _fake_render(_m: str, params: dict[str, Any], _id: Any) -> dict[str, Any]:
            out = Path(params["output_path"])
            _write_test_wav(out, freq=220.0, duration=0.2)
            return {
                "ok": True,
                "output_path": str(out),
                "format": params.get("format", "wav"),
                "sample_rate": params.get("sample_rate", 44100),
                "bytes": out.stat().st_size,
            }

        srv.register("project.render", _fake_render)
        mcp = create_server(str(srv.socket_path))

        # Explicit output_path -> kept by default
        explicit_out = tmp_path / "explicit.wav"
        res_explicit = _extract_result_dict(
            asyncio.run(
                mcp.call_tool(
                    "lmms_render_and_analyze",
                    {"output_path": str(explicit_out), "sample_rate": 44100, "bit_depth": 16},
                )
            )
        )
        assert res_explicit["cleaned_up"] is False
        assert explicit_out.exists()
        assert res_explicit["render"]["output_path"] == str(explicit_out)
        assert res_explicit["analysis"]["is_silent"] is False
        assert srv.requests[-1]["method"] == "project.render"
        assert srv.requests[-1]["params"]["format"] == "wav"

        # Omitted output_path -> temp WAV created, analyzed, and cleaned up
        res_temp = _extract_result_dict(
            asyncio.run(mcp.call_tool("lmms_render_and_analyze", {}))
        )
        assert res_temp["cleaned_up"] is True
        assert res_temp["analysis"]["is_silent"] is False
        temp_rendered_path = Path(res_temp["render"]["output_path"])
        assert not temp_rendered_path.exists()

        # Non-WAV extension rejected cleanly before hitting IPC
        before = len(srv.requests)
        with pytest.raises(ToolError, match="\\.wav"):
            asyncio.run(
                mcp.call_tool("lmms_render_and_analyze", {"output_path": str(tmp_path / "mix.mp3")})
            )
        assert len(srv.requests) == before


def test_beatmaking_ergonomics_wire_translation() -> None:
    with MockLmmsServer() as srv:
        mcp = create_server(str(srv.socket_path))

        # Note names + step/beat shorthands -> exact integer ticks & MIDI ints
        asyncio.run(
            mcp.call_tool(
                "lmms_clip_set_notes",
                {
                    "clip_id": 500,
                    "notes": [
                        {"pos": 0, "length": 48, "key": "C4", "volume": 115},
                        {"step": 4, "key": "F#3", "type": "step"},
                        {"beat": 2, "length": 24, "key": "Bb2"},
                        {"pos": 144, "length": 48, "key": 69},
                    ],
                },
            )
        )
        assert srv.requests[-1] == {
            "method": "clip.set_notes",
            "id": srv.requests[-1]["id"],
            "params": {
                "clip_id": 500,
                "replace": True,
                "notes": [
                    {"pos": 0, "length": 48, "key": 60, "volume": 115},
                    {"pos": 48, "length": 12, "key": 54, "type": "step"},
                    {"pos": 96, "length": 24, "key": 46},
                    {"pos": 144, "length": 48, "key": 69},
                ],
            },
        }

        # Step string with spaces and barlines + note name key
        asyncio.run(
            mcp.call_tool(
                "lmms_pattern_set_steps",
                {
                    "track_id": 100,
                    "steps": "x--- x--- | x--- x---",
                    "key": "A4",
                },
            )
        )
        assert srv.requests[-1]["params"] == {
            "track_id": 100,
            "steps": "x---x---x---x---",
            "clear": True,
            "key": 69,
        }

        # Step dicts with note names
        asyncio.run(
            mcp.call_tool(
                "lmms_pattern_set_steps",
                {
                    "track_id": 100,
                    "steps": [{"step": 0, "key": "C3", "volume": 120}, {"step": 8, "key": "G3"}],
                },
            )
        )
        assert srv.requests[-1]["params"]["steps"] == [
            {"step": 0, "key": 48, "volume": 120},
            {"step": 8, "key": 55},
        ]

        # Step index list
        asyncio.run(
            mcp.call_tool(
                "lmms_pattern_set_steps",
                {"track_id": 100, "steps": [0, 4, 8, 12]},
            )
        )
        assert srv.requests[-1]["params"]["steps"] == [0, 4, 8, 12]

        # Track create_instrument converts base_note string to MIDI int
        asyncio.run(
            mcp.call_tool(
                "lmms_track_create_instrument",
                {
                    "instrument": "audiofileprocessor",
                    "container": "pattern",
                    "name": "Kick",
                    "base_note": "A4",
                },
            )
        )
        assert srv.requests[-1]["params"]["base_note"] == 69


def test_tool_errors_surface_cleanly_as_tool_error() -> None:
    # 1. Connection error -> ToolError (NOT UnexpectedToolError!) with actionable message
    mcp_disconnected = create_server("/tmp/nonexistent-lmms-mcp-test.sock")
    with pytest.raises(ToolError) as exc_info:
        asyncio.run(mcp_disconnected.call_tool("lmms_ping", {}))
    assert type(exc_info.value) is ToolError
    assert "LMMS IPC socket not found" in str(exc_info.value)

    with MockLmmsServer() as srv:
        mcp = create_server(str(srv.socket_path))

        # 2. Invalid note name -> ToolError before even hitting socket
        with pytest.raises(ToolError) as exc_info:
            asyncio.run(
                mcp.call_tool(
                    "lmms_clip_set_notes",
                    {"clip_id": 1, "notes": [{"pos": 0, "key": "H4"}]},
                )
            )
        assert type(exc_info.value) is ToolError
        assert "Invalid note name" in str(exc_info.value)
        assert srv.requests == []

        # 3. JSON-RPC error -> ToolError preserving code & message
        def _not_found(_m: str, params: dict[str, Any], _id: Any) -> dict[str, Any]:
            raise RpcFault(-32001, "Clip not found", {"clip_id": params["clip_id"]})

        srv.register("clip.get_notes", _not_found)
        with pytest.raises(ToolError) as exc_info:
            asyncio.run(mcp.call_tool("lmms_clip_get_notes", {"clip_id": 777}))
        assert type(exc_info.value) is ToolError
        assert "-32001" in str(exc_info.value)
        assert "Clip not found" in str(exc_info.value)


def test_stdio_entrypoint_mcp_handshake_and_tool_call() -> None:
    """Spawn the real `lmms-mcp` stdio server process and perform an MCP initialize + tools/call."""
    import subprocess
    import sys

    with MockLmmsServer() as srv:
        proc = subprocess.Popen(
            [sys.executable, "-m", "lmms_mcp.server", "--socket", str(srv.socket_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None

            def send(msg: dict[str, Any]) -> None:
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()

            def recv() -> dict[str, Any]:
                line = proc.stdout.readline()
                assert line, f"EOF from lmms-mcp stderr={proc.stderr.read() if proc.stderr else ''}"
                return json.loads(line)

            # 1. MCP initialize
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                }
            )
            init_resp = recv()
            assert init_resp["id"] == 1
            assert init_resp["result"]["serverInfo"]["name"] == "lmms"

            # 2. notifications/initialized
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 3. tools/list
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            list_resp = recv()
            assert list_resp["id"] == 2
            assert len(list_resp["result"]["tools"]) == 42

            # 4. tools/call lmms_ping -> real Unix socket -> MockLmmsServer
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "lmms_ping", "arguments": {}},
                }
            )
            call_resp = recv()
            assert call_resp["id"] == 3
            assert call_resp["result"].get("isError") is not True
            content_json = json.loads(call_resp["result"]["content"][0]["text"])
            assert content_json["pong"] is True
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
