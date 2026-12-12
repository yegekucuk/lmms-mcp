"""Tests for the `lmms-ipc` CLI entrypoint."""

from __future__ import annotations

import io
import json
import time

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
