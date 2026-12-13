# `lmms-mcp` — Live MCP Server & IPC Bridge for LMMS

Control a running **LMMS** (`1.3-alpha`) desktop session in real time from **Antigravity**, **Claude Code**, or any Model Context Protocol (MCP) client — plus a standalone CLI (`lmms-ipc`).

Every tool call executes directly on the live LMMS GUI instance over a local Unix-domain JSON-RPC 2.0 socket: you can watch tracks, presets/SoundFonts, ADSR/filter/LFO sound shaping, steps, Piano Roll notes, instrument parameters, mixer channels, effect chains, and parallel sends update in real time, audition playback, save `.mmpz` projects, export `.wav` / `.flac` / `.ogg` / `.mp3` audio, and run pure-Python WAV mix analysis (LUFS, peak/RMS, clipping, stereo image, 6-band spectral balance).

```text
Antigravity / Claude Code (MCP Client)
        │  MCP (stdio)
        ▼
  lmms-mcp (Python 3.12)
        │  Newline-delimited JSON-RPC 2.0 over Unix socket
        │  ($XDG_RUNTIME_DIR/lmms-ipc.sock)
        ▼
  LMMS GUI (C++20 / Qt5 QLocalServer — patches/lmms-live-ipc.patch)
```

---

## Repository Structure

| Path | Description |
|------|-------------|
| `src/lmms_mcp/` | Python 3.12 MCP server (`lmms-mcp`), Unix-socket JSON-RPC client, music/step helpers, pure-Python WAV mix analysis (`audio_analysis.py`), and `lmms-ipc` CLI |
| `patches/lmms-live-ipc.patch` | Patch against upstream [`LMMS/lmms`](https://github.com/LMMS/lmms) adding the embedded C++20/Qt5 live IPC server (40 RPC methods), CLI flags (`--ipc`, `--no-ipc`, `--ipc-socket`), and `IpcServerTest` |
| `docs/ipc-protocol.md` | Complete wire protocol & 40-method JSON-RPC 2.0 specification (v1 + v2) |
| `docs/mcp-setup.md` | Detailed setup guide for Antigravity, Claude Code, CLI usage, beatmaking/mixing workflows, and troubleshooting |
| `tests/` | 95 pytest unit, DSP audio-analysis, CLI, and protocol tests using an in-process mock Unix-socket IPC server |

---

## Step 1: Patch and Build LMMS

Upstream LMMS does not ship with a live IPC socket yet. Apply `patches/lmms-live-ipc.patch` to a clone of [`LMMS/lmms`](https://github.com/LMMS/lmms) and build it with Qt5 Network support.

> Tested against `LMMS/lmms` `master` commit `dc2b71ed9` on Ubuntu 24.04 (GCC 13, Qt 5.15, Ninja).

```bash
# 1. Clone LMMS with submodules
git clone --recurse-submodules https://github.com/LMMS/lmms.git
cd lmms

# Optional: check out the exact verified base commit if master has drifted
# git checkout dc2b71ed9 && git submodule update --init --recursive

# 2. Create a local feature branch and apply the live IPC patch
git checkout -b feat/live-ipc
git apply /path/to/lmms-mcp/patches/lmms-live-ipc.patch

# 3. Configure and build (requires Qt5 Network in addition to standard LMMS build deps)
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo
cmake --build build -j$(nproc)

# 4. Run LMMS unit tests (including IpcServerTest)
cd build/tests && ctest --output-on-failure -j4
```

### Launch LMMS with Live IPC

Normal GUI mode automatically starts the Unix-domain IPC server on `$XDG_RUNTIME_DIR/lmms-ipc.sock` (mode `0600`):

```bash
/path/to/lmms/build/lmms
```

Available IPC CLI flags added by the patch:
- `--ipc` — enable IPC server (default in GUI mode)
- `--no-ipc` — disable IPC server for the session
- `--ipc-socket <path>` — override the socket path (also configurable via `LMMS_IPC_SOCKET`)

---

## Step 2: Install `lmms-mcp`

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/yegekucuk/lmms-mcp.git
cd lmms-mcp
uv sync
```

With LMMS running, verify live connectivity from the terminal:

```bash
uv run lmms-ipc ping
uv run lmms-ipc state
```

---

## Step 3: Connect to Antigravity or Claude Code

### Antigravity

Add `lmms` to `~/.gemini/config/mcp_config.json` (use the full path to `uv`, e.g. `which uv`, if GUI apps do not inherit `~/.local/bin` in `PATH`):

```json
{
  "mcpServers": {
    "lmms": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/lmms-mcp",
        "run",
        "lmms-mcp"
      ]
    }
  }
}
```

### Claude Code

```bash
claude mcp add --scope user --transport stdio lmms -- \
  uv --directory /path/to/lmms-mcp run lmms-mcp
```

Or add `.mcp.json` at your project root — see [`docs/mcp-setup.md`](docs/mcp-setup.md) for custom socket overrides and full workflow examples.

---

## Exposed MCP Tools (42 Tools)

| Category | Tools |
|----------|-------|
| **System & State (2)** | `lmms_ping`, `lmms_get_state` |
| **Transport (4)** | `lmms_transport_play`, `lmms_transport_stop`, `lmms_set_tempo`, `lmms_set_time_signature` |
| **Project (4)** | `lmms_project_new`, `lmms_project_open`, `lmms_project_save`, `lmms_project_render` |
| **Tracks & Presets (5)** | `lmms_track_list`, `lmms_track_create_instrument`, `lmms_track_update`, `lmms_track_delete`, `lmms_track_load_preset` |
| **Instrument Params & Sound Shaping (4)** | `lmms_instrument_get_params`, `lmms_instrument_set_params`, `lmms_instrument_get_sound_shaping`, `lmms_instrument_set_sound_shaping` |
| **Clips & Notes (5)** | `lmms_clip_list`, `lmms_clip_create`, `lmms_clip_get_notes`, `lmms_clip_set_notes`, `lmms_clip_delete` |
| **Patterns / Sequencer (3)** | `lmms_pattern_list`, `lmms_pattern_create`, `lmms_pattern_set_steps` |
| **Mixer, Effects & Sends (9)** | `lmms_mixer_list`, `lmms_mixer_create_channel`, `lmms_mixer_set_channel`, `lmms_mixer_add_effect`, `lmms_mixer_get_effects`, `lmms_mixer_set_effect_params`, `lmms_mixer_remove_effect`, `lmms_mixer_set_send`, `lmms_mixer_remove_send` |
| **Asset Discovery (4)** | `lmms_assets_list_samples`, `lmms_assets_list_instruments`, `lmms_assets_list_effects`, `lmms_assets_list_presets` |
| **Audio Mix Analysis (2)** | `lmms_analyze_audio`, `lmms_render_and_analyze` |

### Highlights (v2)
- **Presets & SoundFonts:** Discover `.xpf`, `.xiz`, and `.sf2`/`.sf3` presets across factory, user, and system directories (`lmms_assets_list_presets`) and load them directly onto tracks with optional SoundFont `bank`/`patch` selection (`lmms_track_load_preset`).
- **Sound Shaping (ADSR, Filter, LFO):** Inspect and shape per-track filter (`enabled`, `type`, `cutoff`, `resonance`) and `volume` / `cutoff` / `resonance` ADSR envelopes and LFOs (`lmms_instrument_get_sound_shaping`, `lmms_instrument_set_sound_shaping`). Remember to set a non-zero `envelope.amount` (e.g. `1.0`) for ADSR changes to take audible effect in LMMS.
- **Full Mixer Control:** Inspect effect chains & control parameters (`lmms_mixer_get_effects`), tweak `enabled`/`bypass`/`wet`/`auto_quit` and knob values (`lmms_mixer_set_effect_params`), remove effects (`lmms_mixer_remove_effect`), and route parallel send buses with cycle protection (`lmms_mixer_set_send`, `lmms_mixer_remove_send`).
- **Zero-Dependency Audio Mix Analysis:** Analyze any WAV (`lmms_analyze_audio`) or render and analyze in one call (`lmms_render_and_analyze`) for peak/true-peak/RMS/integrated LUFS, crest factor, clipping, L/R balance, stereo correlation, mid/side ratio, 6-band spectral balance (`sub`, `bass`, `low_mid`, `mid`, `high_mid`, `high`), and actionable mix warnings.

---

## Direct CLI Usage (`lmms-ipc`)

```bash
uv run lmms-ipc socket
uv run lmms-ipc ping
uv run lmms-ipc state
uv run lmms-ipc presets --search bass --kind xpf
uv run lmms-ipc load-preset 1042 TripleOscillator/DirtyReece.xpf
uv run lmms-ipc sound-shaping 1042
uv run lmms-ipc mixer-effects 1
uv run lmms-ipc mixer-send 1 2 --amount 0.35
uv run lmms-ipc analyze /tmp/mix.wav
uv run lmms-ipc call transport.set_tempo '{"bpm": 90}'
uv run lmms-ipc call assets.list_samples '{"category": "drums", "query": "kick"}'
```

---

## Running Tests

```bash
uv run pytest -v
```

---

## License

Licensed under the **GNU General Public License v2.0** (`GPL-2.0`), matching upstream [LMMS](https://github.com/LMMS/lmms). See [`LICENSE`](LICENSE).
