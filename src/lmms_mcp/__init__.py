"""LMMS Live IPC JSON-RPC client, CLI, and MCP server."""

from lmms_mcp.audio_analysis import (
    SPECTRAL_BANDS,
    AudioAnalysisError,
    analyze_wav,
)
from lmms_mcp.client import (
    DEFAULT_TIMEOUT,
    MAX_LINE_BYTES,
    RENDER_TIMEOUT,
    LmmsClient,
    LmmsConnectionError,
    LmmsIpcError,
    LmmsProtocolError,
    LmmsRpcError,
    resolve_socket_path,
)
from lmms_mcp.music import (
    DEFAULT_BASE_KEY,
    DEFAULT_MIDDLE_C,
    TICKS_PER_BAR,
    TICKS_PER_BEAT,
    TICKS_PER_EIGHTH,
    TICKS_PER_STEP,
    midi_to_note_name,
    normalize_note,
    normalize_steps,
    parse_note_key,
)

__all__ = [
    "AudioAnalysisError",
    "DEFAULT_BASE_KEY",
    "DEFAULT_MIDDLE_C",
    "DEFAULT_TIMEOUT",
    "LmmsClient",
    "LmmsConnectionError",
    "LmmsIpcError",
    "LmmsProtocolError",
    "LmmsRpcError",
    "MAX_LINE_BYTES",
    "RENDER_TIMEOUT",
    "SPECTRAL_BANDS",
    "TICKS_PER_BAR",
    "TICKS_PER_BEAT",
    "TICKS_PER_EIGHTH",
    "TICKS_PER_STEP",
    "analyze_wav",
    "midi_to_note_name",
    "normalize_note",
    "normalize_steps",
    "parse_note_key",
    "resolve_socket_path",
]
