"""Lightweight CLI (`lmms-ipc`) for direct terminal testing & scripting against LMMS Live IPC."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, TextIO

from lmms_mcp.client import (
    DEFAULT_TIMEOUT,
    RENDER_TIMEOUT,
    LmmsClient,
    LmmsConnectionError,
    LmmsIpcError,
    LmmsRpcError,
    resolve_socket_path,
)


def _parse_json_params(raw: str | None, stdin: TextIO) -> dict[str, Any]:
    if raw is None:
        return {}
    text = stdin.read() if raw == "-" else raw
    text = text.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON params: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"JSON params must be an object ({{...}}), got {type(parsed).__name__}")
    return parsed


def _format_json(data: Any, *, compact: bool) -> str:
    if compact:
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(data, indent=2, ensure_ascii=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lmms-ipc",
        description="Direct CLI client for LMMS Live IPC (JSON-RPC 2.0 over Unix socket).",
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to LMMS IPC Unix socket (overrides LMMS_IPC_SOCKET and default path).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=f"Request timeout in seconds (default: {DEFAULT_TIMEOUT:g}, or {RENDER_TIMEOUT:g} for project.render).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output instead of pretty-printed JSON.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("socket", help="Print the resolved LMMS IPC socket path and whether it exists.")
    sub.add_parser("ping", help="Send a `ping` health check to LMMS.")
    sub.add_parser("state", help="Fetch the current session snapshot (`state.get`).")

    call_p = sub.add_parser(
        "call",
        help="Call any LMMS JSON-RPC method, e.g. `lmms-ipc call transport.set_tempo '{\"bpm\":128}'`.",
    )
    call_p.add_argument("method", help="JSON-RPC method name (e.g. track.list, transport.set_tempo).")
    call_p.add_argument(
        "params",
        nargs="?",
        default=None,
        help="Optional JSON object string (pass '-' to read JSON from stdin).",
    )

    notify_p = sub.add_parser(
        "notify",
        help="Send a JSON-RPC notification (no id, no response awaited).",
    )
    notify_p.add_argument("method", help="JSON-RPC method name.")
    notify_p.add_argument(
        "params",
        nargs="?",
        default=None,
        help="Optional JSON object string (pass '-' to read JSON from stdin).",
    )

    return parser


def run_cli(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    inp = sys.stdin if stdin is None else stdin

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "socket":
        path = resolve_socket_path(args.socket)
        info = {"socket": str(path), "exists": path.exists()}
        print(_format_json(info, compact=args.compact), file=out)
        return 0

    default_timeout = DEFAULT_TIMEOUT if args.timeout is None else args.timeout
    client = LmmsClient(socket_path=args.socket, timeout=default_timeout)

    try:
        if args.command == "ping":
            result = client.call("ping")
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "state":
            result = client.call("state.get")
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "call":
            params = _parse_json_params(args.params, inp)
            call_timeout = (
                RENDER_TIMEOUT
                if args.timeout is None and args.method == "project.render"
                else default_timeout
            )
            result = client.call(args.method, params, timeout=call_timeout)
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "notify":
            params = _parse_json_params(args.params, inp)
            client.notify(args.method, params, timeout=default_timeout)
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=err)
        return 1
    except LmmsConnectionError as exc:
        print(f"connection error: {exc}", file=err)
        return 2
    except LmmsRpcError as exc:
        payload: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            payload["data"] = exc.data
        print(f"rpc error: {_format_json(payload, compact=True)}", file=err)
        return 1
    except LmmsIpcError as exc:
        print(f"ipc error: {exc}", file=err)
        return 1


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(run_cli(argv))


if __name__ == "__main__":
    main()
