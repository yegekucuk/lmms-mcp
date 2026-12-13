"""Lightweight CLI (`lmms-ipc`) for direct terminal testing & scripting against LMMS Live IPC."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, TextIO

from lmms_mcp.audio_analysis import AudioAnalysisError, analyze_wav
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

    presets_p = sub.add_parser(
        "presets",
        help="List factory, user, and system presets (.xpf/.xiz) and SoundFonts (.sf2/.sf3).",
    )
    presets_p.add_argument("--search", default=None, help="Case-insensitive substring search.")
    presets_p.add_argument("--category", default=None, help="Category prefix/substring filter.")
    presets_p.add_argument(
        "--kind",
        choices=("all", "xpf", "xiz", "sf2"),
        default="all",
        help="Filter by preset kind (default: all).",
    )
    presets_p.add_argument(
        "--source",
        choices=("all", "factory", "user", "system"),
        default="all",
        help="Filter by source (default: all).",
    )
    presets_p.add_argument("--limit", type=int, default=100, help="Max results (default: 100).")

    load_preset_p = sub.add_parser(
        "load-preset",
        help="Load an .xpf, .xiz, or .sf2/.sf3 preset onto an existing InstrumentTrack.",
    )
    load_preset_p.add_argument("track_id", type=int, help="Target InstrumentTrack ID.")
    load_preset_p.add_argument("path", help="Absolute or relative preset/SoundFont path.")
    load_preset_p.add_argument("--bank", type=int, default=None, help="Optional SF2 bank (0..999).")
    load_preset_p.add_argument("--patch", type=int, default=None, help="Optional SF2 patch (0..127).")
    load_preset_p.add_argument(
        "--preserve-name",
        action="store_true",
        help="Preserve existing track name after loading preset.",
    )
    load_preset_p.add_argument("--name", default=None, help="Explicit custom track name after load.")

    shaping_p = sub.add_parser(
        "sound-shaping",
        help="Inspect or update per-track Sound Shaping (filter, ADSR envelopes, LFOs).",
    )
    shaping_p.add_argument("track_id", type=int, help="Target InstrumentTrack ID.")
    shaping_p.add_argument(
        "--set",
        dest="set_json",
        default=None,
        help="JSON object of sound-shaping updates (filter/volume/cutoff/resonance), or '-' for stdin.",
    )

    effects_p = sub.add_parser(
        "mixer-effects",
        help="Inspect effects and control parameters on a mixer channel.",
    )
    effects_p.add_argument("channel", type=int, help="Mixer channel index (0 = Master).")
    effects_p.add_argument(
        "--effect-index",
        type=int,
        default=None,
        help="Optional 0-based effect index to inspect a single effect.",
    )

    send_p = sub.add_parser(
        "mixer-send",
        help="Create, update, or remove a mixer send route between two channels.",
    )
    send_p.add_argument("from_channel", type=int, help="Source insert channel index (>= 1).")
    send_p.add_argument("to_channel", type=int, help="Destination channel index.")
    send_p.add_argument(
        "--amount",
        type=float,
        default=1.0,
        help="Send amount 0.0..1.0 (default: 1.0; ignored when --remove is set).",
    )
    send_p.add_argument(
        "--remove",
        action="store_true",
        help="Remove the send route instead of setting it.",
    )

    analyze_p = sub.add_parser(
        "analyze",
        help="Analyze a local WAV audio file for loudness, stereo image, and spectral balance.",
    )
    analyze_p.add_argument("path", help="Path to the WAV file to analyze.")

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

    if args.command == "analyze":
        try:
            analysis = analyze_wav(args.path)
        except (FileNotFoundError, AudioAnalysisError, OSError, ValueError) as exc:
            print(f"error: {exc}", file=err)
            return 1
        print(_format_json(analysis, compact=args.compact), file=out)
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

        if args.command == "presets":
            result = client.list_presets(
                search=args.search,
                category=args.category,
                kind=args.kind,
                source=args.source,
                limit=args.limit,
            )
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "load-preset":
            result = client.load_preset(
                args.track_id,
                args.path,
                bank=args.bank,
                patch=args.patch,
                preserve_name=args.preserve_name,
                name=args.name,
            )
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "sound-shaping":
            if args.set_json is not None:
                patch = _parse_json_params(args.set_json, inp)
                payload = {"track_id": args.track_id, **patch}
                result = client.call("instrument.set_sound_shaping", payload)
            else:
                result = client.get_sound_shaping(args.track_id)
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "mixer-effects":
            result = client.get_mixer_effects(
                args.channel,
                effect_index=args.effect_index,
            )
            print(_format_json(result, compact=args.compact), file=out)
            return 0

        if args.command == "mixer-send":
            if args.remove:
                result = client.remove_mixer_send(args.from_channel, args.to_channel)
            else:
                result = client.set_mixer_send(
                    args.from_channel,
                    args.to_channel,
                    amount=args.amount,
                )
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
