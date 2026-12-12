"""Tests for FastMCP tool registration, invocation, ergonomics, and error surfacing."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lmms_mcp.server import ToolError, create_server
from tests.mock_server import MockLmmsServer, RpcFault

EXPECTED_TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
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
    # 3.4 Tracks (4)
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
    # 3.5 Instrument Parameters (2)
    "lmms_instrument_get_params": ("instrument.get_params", {"track_id": 1042}),
    "lmms_instrument_set_params": (
        "instrument.set_params",
        {"track_id": 1042, "params": {"Gain": 1.25}},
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
    # 3.8 Mixer & Effects (4)
    "lmms_mixer_list": ("mixer.list", {}),
    "lmms_mixer_create_channel": ("mixer.create_channel", {"name": "Drums", "volume": 0.9}),
    "lmms_mixer_set_channel": ("mixer.set_channel", {"channel": 1, "volume": 0.85, "muted": False}),
    "lmms_mixer_add_effect": ("mixer.add_effect", {"channel": 1, "effect": "reverbsc", "wet": 0.2}),
    # 3.9 Asset Discovery (3)
    "lmms_assets_list_samples": ("assets.list_samples", {"category": "drums", "query": "kick"}),
    "lmms_assets_list_instruments": ("assets.list_instruments", {}),
    "lmms_assets_list_effects": ("assets.list_effects", {"query": "reverb", "native_only": True}),
}


def _extract_result_dict(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structured_content", None) is not None:
        return dict(call_result.structured_content)
    text = call_result.content[0].text
    return json.loads(text)


def test_all_31_tools_registered_with_docs_and_instructions() -> None:
    mcp = create_server("/tmp/unused-lmms.sock")
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 31
    assert names == set(EXPECTED_TOOLS.keys())
    for tool in tools:
        assert tool.description and len(tool.description.strip()) > 10

    assert mcp.instructions is not None
    assert "192" in mcp.instructions
    assert "12" in mcp.instructions
    assert "69" in mcp.instructions


def test_every_mcp_tool_invokes_exact_rpc_method() -> None:
    with MockLmmsServer() as srv:
        mcp = create_server(str(srv.socket_path))

        for tool_name, (expected_rpc_method, args) in EXPECTED_TOOLS.items():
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
            assert len(list_resp["result"]["tools"]) == 31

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
