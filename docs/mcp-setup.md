# LMMS Live IPC & MCP Setup Guide (Antigravity & Claude Code)

Control a running **LMMS 1.3-alpha** GUI session directly from **Antigravity**, **Claude Code**, or the terminal using the `lmms-mcp` Model Context Protocol (MCP) server and `lmms-ipc` CLI client.

Every edit happens live inside the open LMMS window — you can watch tracks, steps, piano-roll notes, mixer channels, and effects appear in real time, audition playback immediately, save `.mmpz` projects, and render `.wav`/`.flac`/`.ogg`/`.mp3` audio.

---

## Prerequisites

1. **LMMS built with `patches/lmms-live-ipc.patch`** (Qt5 Network live IPC enabled):
   ```bash
   cd /path/to/lmms
   git apply /path/to/lmms-mcp/patches/lmms-live-ipc.patch
   cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo
   cmake --build build -j$(nproc)
   ```
2. **Python 3.12+ and `uv`** installed (`uv --version`).
3. **Sync the `lmms-mcp` environment once**:
   ```bash
   cd /path/to/lmms-mcp
   uv sync
   ```

---

## Step 1: Launch LMMS with Live IPC

Normal GUI mode enables the local Unix-domain IPC server **automatically**:

```bash
/path/to/lmms/build/lmms
```

### Socket Path Discovery Order

Both LMMS and `lmms-mcp` resolve the Unix socket in the exact same priority order (see [`docs/ipc-protocol.md`](./ipc-protocol.md)):

1. Explicit flag: `lmms --ipc-socket <path>` / `lmms-mcp --socket <path>`
2. Environment variable: `LMMS_IPC_SOCKET=/path/to/lmms-ipc.sock`
3. `$XDG_RUNTIME_DIR/lmms-ipc.sock` (typical on Linux: `/run/user/1000/lmms-ipc.sock`)
4. `/tmp/lmms-ipc-<uid>.sock` fallback

To disable IPC for a GUI session, pass `lmms --no-ipc`.

### Quick Connectivity Check

With LMMS open, verify the bridge from a terminal:

```bash
cd /path/to/lmms-mcp
uv run lmms-ipc ping
uv run lmms-ipc state
```

Expected output from `lmms-ipc ping`:

```json
{
  "pong": true,
  "version": "1.3.0-alpha",
  "pid": 12345,
  "socket": "/run/user/1000/lmms-ipc.sock"
}
```

---

## Step 2: Configure Antigravity MCP

Add the `lmms` entry to your global Antigravity MCP configuration file at **`~/.gemini/config/mcp_config.json`** (also linked at `~/.gemini/antigravity/mcp_config.json`):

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

> **Tip (custom socket path):** If you run LMMS with `--ipc-socket /tmp/my-lmms.sock`, add an `"env"` block or `--socket` argument:
> ```json
> {
>   "mcpServers": {
>     "lmms": {
>       "command": "uv",
>       "args": [
>         "--directory",
>         "/path/to/lmms-mcp",
>         "run",
>         "lmms-mcp"
>       ],
>       "env": {
>         "LMMS_IPC_SOCKET": "/tmp/my-lmms.sock"
>       }
>     }
>   }
> }
> ```

After saving `mcp_config.json`, verify the server under **Additional Options (...) > MCP Servers** in Antigravity and ask the agent to call `lmms_ping`.

---

## Step 3: Configure Claude Code

### Option A: One-Line `claude mcp add`

```bash
claude mcp add --transport stdio lmms -- \
  uv --directory /path/to/lmms-mcp run lmms-mcp
```

Add `--scope user` to make it available across all projects, or `--scope project` to write it to `.mcp.json` in the current repo:

```bash
claude mcp add --scope user --transport stdio lmms -- \
  uv --directory /path/to/lmms-mcp run lmms-mcp
```

### Option B: Copy-Paste `.mcp.json` (Project Scope)

Place this in `.mcp.json` at the root of your workspace:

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

Verify in Claude Code with `/mcp` or `claude mcp list`.

---

## Exposed MCP Tools (42 Tools)

All 40 JSON-RPC 2.0 methods from [`docs/ipc-protocol.md`](./ipc-protocol.md) plus 2 local pure-Python audio mix analysis tools are exposed:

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

### Key LMMS Timing, Pitch & Sound-Shaping Conventions

- **Ticks (4/4 time):** `1 bar = 192 ticks`, `quarter note (beat) = 48 ticks`, `eighth = 24 ticks`, `16th step = 12 ticks` (16 steps/bar).
- **Note names & MIDI keys:** Tools accept both MIDI integers (`0..127`) and scientific pitch names (`"C4"` = `60`, `"A4"` = `69`, `"F#3"` = `54`, `"Bb2"` = `46`).
- **Drum sample pitch:** `audiofileprocessor` uses `base_note = 69` (`"A4"`) by default, so playing key `69` / `"A4"` triggers the sample at its original 1.0x pitch.
- **Volume scales:**
  - `InstrumentTrack` & `Note` volume: `0..200` (default `100`), panning `-100..100`
  - `MixerChannel` volume: `0.0..2.0` (default `1.0` = 100% / 0 dB)
  - Mixer send `amount`: `0.0..1.0` (default `1.0`)
- **Sound Shaping ADSR (`lmms_instrument_set_sound_shaping`):** In LMMS, an envelope/LFO target (`volume`, `cutoff`, `resonance`) is inactive (`used=false`) whenever **both** `envelope.amount == 0` and `lfo.amount == 0`. Always set a non-zero `envelope.amount` (e.g. `1.0`) for ADSR changes to take audible effect.
- **Presets & SoundFonts:** `lmms_assets_list_presets` scans factory/user `.xpf`/`.xiz` presets and factory/user/system `.sf2`/`.sf3` SoundFonts. `lmms_track_load_preset` loads them onto an existing `InstrumentTrack` (with optional `bank` `0..999` and `patch` `0..127` for SoundFonts).
- **Audio Mix Analysis:** `lmms_analyze_audio` and `lmms_render_and_analyze` analyze WAV files locally in pure Python (no external DSP packages required) and return peak/true-peak/RMS/integrated LUFS, crest factor, clipping, L/R balance, stereo correlation, mid/side ratio, 6-band spectral balance (`sub`, `bass`, `low_mid`, `mid`, `high_mid`, `high`), actionable `warnings`, and a plain-text `summary`.

---

## Example Live Beatmaking Workflow

Once LMMS is open and the MCP server is connected, you can prompt Antigravity or Claude Code with something like:

> *"Start a fresh 92 BPM boom-bap beat in LMMS using built-in drum samples, a warm 3xOsc bassline in C minor over 4 bars, route drums to a dedicated mixer channel with subtle ReverbSC, play it live, and export `/tmp/boombap.wav`."*

Under the hood, the agent executes this clean sequence of MCP tool calls:

1. **Reset session & set tempo**
   - `lmms_ping()`
   - `lmms_project_new(clear_default_tracks=True)`
   - `lmms_set_tempo(bpm=92)`
   - `lmms_set_time_signature(numerator=4, denominator=4)`

2. **Discover built-in factory samples**
   - `lmms_assets_list_samples(category="drums", query="hiphop")`
   - `lmms_assets_list_samples(category="drums", query="hihat")`

3. **Create a Drum Bus mixer channel & add subtle glue**
   - `lmms_mixer_create_channel(name="Drums", volume=0.95)` → returns `channel: 1`
   - `lmms_mixer_add_effect(channel=1, effect="reverbsc", wet=0.12)`

4. **Create a Pattern and place it across 4 bars on the Song timeline**
   - `lmms_pattern_create(name="Main Drums", select=True, place_at_bar=0, length_bars=4)`

5. **Add drum tracks inside Pattern Editor & program 16-step grooves**
   - `lmms_track_create_instrument(container="pattern", instrument="audiofileprocessor", name="Kick", sample_path="drums/kick_hiphop01.ogg", volume=115, mixer_channel=1)`
   - `lmms_track_create_instrument(container="pattern", instrument="audiofileprocessor", name="Snare", sample_path="drums/snare_hiphop01.ogg", volume=105, mixer_channel=1)`
   - `lmms_track_create_instrument(container="pattern", instrument="audiofileprocessor", name="Closed Hat", sample_path="drums/hihat_closed01.ogg", volume=80, mixer_channel=1)`
   - `lmms_pattern_set_steps(track_id=<kick_id>, steps="x--- ---- --x- ----")`
   - `lmms_pattern_set_steps(track_id=<snare_id>, steps="---- x--- ---- x---")`
   - `lmms_pattern_set_steps(track_id=<hat_id>, steps="x-x- x-x- x-x- x-xx")`

6. **Add a Song Editor bassline, load a preset, and shape ADSR/filter**
   - `lmms_assets_list_presets(search="bass", kind="xpf")`
   - `lmms_track_create_instrument(container="song", instrument="tripleoscillator", name="Sub Bass", volume=85)`
   - `lmms_track_load_preset(track_id=<bass_id>, path="TripleOscillator/DirtyReece.xpf", name="Sub Bass")`
   - `lmms_instrument_set_sound_shaping(track_id=<bass_id>, filter={"enabled": True, "type": "low-pass", "cutoff": 900.0, "resonance": 1.2}, volume={"envelope": {"attack": 0.02, "decay": 0.35, "sustain": 0.6, "release": 0.2, "amount": 1.0}})`
   - `lmms_clip_create(track_id=<bass_id>, start_bar=0, length_bars=4, name="C Minor Bass")`
   - `lmms_clip_set_notes(clip_id=<clip_id>, notes=[{"pos": 0, "length": 144, "key": "C2", "volume": 110}, {"pos": 144, "length": 48, "key": "Eb2"}, {"pos": 192, "length": 144, "key": "G2"}, {"pos": 336, "length": 48, "key": "F2"}])`

7. **Create a parallel Reverb Send bus, tweak effects, save, and render + analyze**
   - `lmms_mixer_create_channel(name="Reverb Return", volume=0.8)` → returns `channel: 2`
   - `lmms_mixer_add_effect(channel=2, effect="reverbsc", wet=1.0)`
   - `lmms_mixer_get_effects(channel=2)` → inspect effect knobs
   - `lmms_mixer_set_effect_params(channel=2, effect_index=0, params={"Size": 0.78})`
   - `lmms_mixer_set_send(from_channel=1, to_channel=2, amount=0.25)`
   - `lmms_project_save(path="/tmp/boombap.mmpz")`
   - `lmms_render_and_analyze(output_path="/tmp/boombap.wav", sample_rate=44100)` → renders WAV and reports LUFS, peak/RMS, stereo correlation, 6-band spectral balance, and mix warnings

---

## Direct CLI Usage (`lmms-ipc`)

For shell scripts or quick manual inspection without an LLM:

```bash
cd /path/to/lmms-mcp

# Inspect resolved socket path
uv run lmms-ipc socket

# Ping & state snapshot
uv run lmms-ipc ping
uv run lmms-ipc state

# Presets, Sound Shaping, Mixer Effects/Sends & Local WAV Analysis (v2)
uv run lmms-ipc presets --search bass --kind xpf
uv run lmms-ipc load-preset 1042 TripleOscillator/DirtyReece.xpf --name "Reece"
uv run lmms-ipc sound-shaping 1042
uv run lmms-ipc sound-shaping 1042 --set '{"filter":{"enabled":true,"cutoff":900.0}}'
uv run lmms-ipc mixer-effects 1
uv run lmms-ipc mixer-send 1 2 --amount 0.35
uv run lmms-ipc mixer-send 1 2 --remove
uv run lmms-ipc analyze /tmp/boombap.wav

# Call any JSON-RPC method directly
uv run lmms-ipc call transport.set_tempo '{"bpm": 124}'
uv run lmms-ipc call track.list '{"container": "all"}'
uv run lmms-ipc call pattern.set_steps '{"track_id": 1042, "steps": "x---x---x---x---"}'

# Read params JSON from stdin
echo '{"category": "drumsynth/tr808"}' | uv run lmms-ipc call assets.list_samples -

# Target a non-default socket
uv run lmms-ipc --socket /tmp/lmms-smoke.sock ping
```

---

## Troubleshooting

| Symptom | Cause & Fix |
|---------|-------------|
| `LMMS IPC socket not found at '...'` | LMMS is not running (or was started with `--no-ipc` / a different `--ipc-socket`). Start LMMS in GUI mode or align `LMMS_IPC_SOCKET` / `--socket`. |
| `Connection refused on LMMS IPC socket` | A previous LMMS process crashed leaving a stale socket file. Restarting LMMS automatically cleans up stale sockets before binding. |
| Drum sample plays too high or too low | `AudioFileProcessor` plays at original pitch on `key=69` (`"A4"`), not `60` (`"C4"`). Keep `base_note=69` and use `key="A4"` (or omit `key` in `lmms_pattern_set_steps`). |
| Sound Shaping ADSR has no audible effect | In LMMS, an envelope is disabled (`used: false`) when both `envelope.amount == 0` and `lfo.amount == 0`. Set `envelope.amount` to a non-zero value (e.g. `1.0`). |
| Mixer channel sounds way too loud or silent | Mixer channel volume is `0.0..2.0` (`1.0` = 0 dB), whereas `InstrumentTrack` volume is `0..200` (`100` = 0 dB). |
| `mixer.set_send` fails with `-32002` | Master (channel `0`) cannot send to other channels, self-sends are forbidden, and routing cycles are rejected. |
| `project.render` fails with `-32002` | Either a render is already running, or the Song Editor timeline has zero bars of content (place at least one `PatternClip` or `MidiClip` on the Song timeline). |
