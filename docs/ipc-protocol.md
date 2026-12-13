# LMMS Live IPC Control Bridge & MCP Protocol Specification

**Branch:** `feat/live-ipc-mcp`  
**Target LMMS:** `1.3.0-alpha` (C++20, Qt 5.15+ / Qt 6 compatible)  
**Purpose:** Allow external tools and AI agents (Antigravity, Claude Code via MCP) to inspect and control a running LMMS GUI instance in real time over a local Unix domain socket.

---

## 1. Transport, Framing & Lifecycle

### 1.1 Transport
- **Socket type:** Local Unix domain socket implemented with Qt Network (`QLocalServer` / `QLocalSocket`, `Qt${QT_VERSION_MAJOR}::Network`).
- **Thread model:** `QLocalServer` lives directly on the **Qt GUI main thread** (parented to `lmms::gui::GuiApplication`). Every `readyRead` dispatch executes on the Qt main thread, avoiding cross-thread Qt UI hazards while coordinating audio-thread mutations with `Engine::audioEngine()->requestChangesGuard()` / `Track::lock()`.
- **Concurrency:** Multiple simultaneous client connections are supported. Each client socket owns a `QByteArray` line buffer.
- **Permissions:** Socket permissions are restricted to owner read/write (`0600`) immediately after `listen()`.

### 1.2 Framing & Wire Format
- **Protocol:** Newline-delimited **JSON-RPC 2.0** (`\n`-terminated UTF-8 JSON objects, no embedded unescaped newlines).
- **Max message size:** 4 MiB per line (return `-32600 Invalid Request` and close/drop buffer if exceeded).
- **Empty lines:** Blank or whitespace-only lines are ignored.
- **Notifications:** Requests omitting `"id"` are executed without sending a response.
- **Standard envelope:**
  ```json
  // Request
  {"jsonrpc":"2.0","id":1,"method":"ping","params":{}}

  // Success response
  {"jsonrpc":"2.0","id":1,"result":{"pong":true,"version":"1.3.0-alpha"}}

  // Error response
  {"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Track not found","data":{"track_id":999}}}
  ```
- `params` is optional and defaults to `{}` if omitted or `null`.

### 1.3 Socket Path Resolution & CLI Activation

Socket path priority (highest to lowest):
1. CLI flag `--ipc-socket <path>` (also forces IPC enabled)
2. Environment variable `LMMS_IPC_SOCKET` (if non-empty)
3. Default path:
   - `$XDG_RUNTIME_DIR/lmms-ipc.sock` if `XDG_RUNTIME_DIR` is set and non-empty
   - `/tmp/lmms-ipc-<uid>.sock` fallback (`getuid()` on POSIX)

Activation rules:
- **Normal GUI mode (`!coreOnly`):** IPC server is **enabled by default**.
- **Headless CLI actions** (`render`, `rendertracks`, `dump`, `compress`, `upgrade`, `makebundle`, `--help`, `--version`, `--import ... -e`) and **unit tests** (`lmmsobjs`): IPC server is **NOT started**.
- **CLI flags** (parsed in `src/core/main.cpp` and documented in `printHelp()`):
  - `--ipc` — explicitly enable IPC server (default in GUI mode)
  - `--no-ipc` — disable IPC server even in GUI mode
  - `--ipc-socket <path>` — enable IPC server and bind to `<path>`

Startup & stale-socket handling:
1. Start the IPC server in `src/core/main.cpp` **after** `new GuiApplication()` and **after** initial project load / `createNewProject()` completes (right before `app->exec()`), so `Engine::getSong()`, `Engine::patternStore()`, `Engine::mixer()`, and all GUI windows are fully initialized.
2. Before calling `QLocalServer::listen(path)`:
   - Probe the existing path with a short-timeout `QLocalSocket::connectToServer(path)` (`waitForConnected(100)`).
   - If another live LMMS process accepts the connection: disconnect immediately, do **not** unlink the socket, log a warning, and continue without IPC (if default path) or log an error (if `--ipc-socket` was explicitly given).
   - If the path is stale (`ConnectionRefusedError` / leftover socket file): call `QLocalServer::removeServer(path)` before `listen(path)`.
3. On shutdown (`QCoreApplication::aboutToQuit` and `IpcServer::~IpcServer()`): close all client sockets, call `server.close()`, and call `QLocalServer::removeServer(path)`.

---

## 2. Conventions, Time Units & Error Codes

### 2.1 Identifiers
- **Tracks & Clips:** Identified by LMMS's built-in `jo_id_t` (`JournallingObject::id()`, unsigned 32-bit integer) — stable across track reordering and safely validated via `Engine::projectJournal()->journallingObject(id)` + `dynamic_cast`.
- **Containers:** `"song"` (`Engine::getSong()`) or `"pattern"` (`Engine::patternStore()`).
- **Patterns:** Identified by 0-based `pattern_index` (`0, 1, 2, ...`), corresponding to `PatternTrack::findPatternTrack(pattern_index)` in Song Editor and column `pattern_index` in `PatternStore`.
- **Mixer channels:** Identified by 0-based integer `channel` (`0` = Master, `1..N-1` = insert channels).

### 2.2 Time, Pitch, Volume & Panning Units
- **Ticks (`TimePos`):** `DefaultTicksPerBar = 192` in 4/4 time.
  - 1 bar (4/4) = `192` ticks
  - 1 quarter note (beat) = `48` ticks
  - 1 eighth note = `24` ticks
  - 1 sixteenth note (1 step) = `12` ticks (`DefaultStepsPerBar = 16`, `DefaultBeatsPerBar = 12`)
  - Dynamic bar length: `TimePos::ticksPerBar()` (scales with time signature: `192 * numerator / denominator`).
- **MIDI Pitch (`key`):** Standard MIDI note number `0..127` in LMMS 1.3-alpha:
  - `C4` = `60` (`DefaultMiddleKey`)
  - `A4` = `69` (`DefaultKey` / `DefaultBaseKey`, 440 Hz)
  - **Important for drum samples (`audiofileprocessor`):** `InstrumentTrack::baseNoteModel()` defaults to `69` (`A4`), so `key = 69` plays a sample at its original 1.0x pitch! Step notes created via `MidiClip::addStepNote()` default to `key = 69`.
- **Note volume / panning:** `volume` `0..200` (default `100`), `panning` `-100..100` (default `0`).
- **Track volume / panning:** `InstrumentTrack` `volume` `0.0..200.0` (default `100.0`), `panning` `-100.0..100.0` (default `0.0`).
- **Mixer channel volume:** `MixerChannel::m_volumeModel` is `0.0..2.0` (default `1.0` = 100% / 0 dB). **Do not confuse with track volume `0..200`!**

### 2.3 JSON-RPC Error Codes
| Code | Meaning |
|------|---------|
| `-32700` | Parse error (invalid JSON) |
| `-32600` | Invalid Request (missing `jsonrpc`/`method`, line too long) |
| `-32601` | Method not found |
| `-32602` | Invalid params (missing/wrong type, out-of-range value) |
| `-32603` | Internal error |
| `-32001` | Not found (track, clip, pattern, mixer channel, parameter, plugin, or file not found) |
| `-32002` | Invalid state (e.g., render already in progress, song is empty, wrong track/clip type) |
| `-32003` | Operation failed (e.g., save/load/render/plugin instantiation failed) |

---

## 3. JSON-RPC Method Catalog

### 3.1 System & State

#### `ping`
Health check and server metadata.
- **Params:** `{}`
- **Result:**
  ```json
  {
    "pong": true,
    "version": "1.3.0-alpha",
    "pid": 12345,
    "socket": "/run/user/1000/lmms-ipc.sock"
  }
  ```

#### `state.get`
Returns a compact snapshot of transport, project metadata, counts, and active playback state.
- **Params:** `{}`
- **Result:**
  ```json
  {
    "version": "1.3.0-alpha",
    "project_file": "/path/to/song.mmpz",
    "modified": true,
    "tempo": 120,
    "time_signature": { "numerator": 4, "denominator": 4 },
    "ticks_per_bar": 192,
    "steps_per_bar": 16,
    "master_volume": 100,
    "master_pitch": 0,
    "length_bars": 4,
    "transport": {
      "playing": false,
      "paused": false,
      "stopped": true,
      "exporting": false,
      "play_mode": "none",
      "play_pos_ticks": 0,
      "play_pos_bar": 0,
      "play_pos_beat": 0
    },
    "current_pattern": 0,
    "counts": {
      "song_tracks": 3,
      "pattern_tracks": 4,
      "patterns": 1,
      "mixer_channels": 2
    }
  }
  ```
  `play_mode` is one of `"none"`, `"song"`, `"pattern"`, `"midi_clip"`, `"automation_clip"`.

---

### 3.2 Transport

#### `transport.play`
Start playback in Song, Pattern, or MidiClip mode.
- **Params:**
  ```json
  {
    "mode": "song",           // optional: "song" (default) | "pattern" | "midi_clip"
    "pattern_index": 0,       // optional (when mode=="pattern"): switch current pattern first
    "clip_id": 12345,         // required when mode=="midi_clip"
    "loop": true,             // optional (when mode=="midi_clip"), default true
    "pos_ticks": 0            // optional: seek before playing
  }
  ```
- **Result:**
  ```json
  { "playing": true, "play_mode": "song", "play_pos_ticks": 0 }
  ```

#### `transport.stop`
Stop playback (silences all active notes).
- **Params:** `{}`
- **Result:**
  ```json
  { "playing": false, "stopped": true, "play_mode": "none", "play_pos_ticks": 0 }
  ```

#### `transport.set_tempo`
Set song BPM (`10..999`).
- **Params:** `{ "bpm": 128 }`
- **Result:** `{ "tempo": 128 }`

#### `transport.set_time_signature`
Set song time signature (`numerator`: `1..32`, `denominator`: power of 2 in `{1,2,4,8,16,32}`).
- **Params:** `{ "numerator": 4, "denominator": 4 }`
- **Result:**
  ```json
  { "numerator": 4, "denominator": 4, "ticks_per_bar": 192, "steps_per_bar": 16 }
  ```

---

### 3.3 Project Management

#### `project.new`
Create a fresh project.
- **Params:**
  ```json
  {
    "clear_default_tracks": false  // optional (default false): if true, clears Song & PatternStore tracks after new project so agent starts from a blank slate
  }
  ```
- **Result:** `{ "ok": true, "project_file": "" }`

#### `project.open`
Load an `.mmp` or `.mmpz` project file.
- **Params:** `{ "path": "/abs/path/to/project.mmpz" }`
- **Result:** `{ "ok": true, "project_file": "/abs/path/to/project.mmpz", "tempo": 120, "length_bars": 8 }`
- **Errors:** `-32001` if file does not exist; `-32003` if load fails.

#### `project.save`
Save the current project to disk (`.mmp` uncompressed XML or `.mmpz` compressed).
- **Params:**
  ```json
  {
    "path": "/abs/path/to/out.mmpz", // optional if project already has a filename
    "with_resources": false          // optional, default false (project bundle)
  }
  ```
- **Result:** `{ "ok": true, "path": "/abs/path/to/out.mmpz" }`

#### `project.render`
Render the current project to an audio file using in-process `RenderManager` (stops playback, renders asynchronously on `ProjectRenderer` worker thread, restores live audio device, and replies on `RenderManager::finished`).
- **Params:**
  ```json
  {
    "output_path": "/abs/path/to/beat.wav", // required
    "format": "wav",          // optional: "wav" | "flac" | "ogg" | "mp3" (default inferred from extension, fallback "wav")
    "sample_rate": 44100,     // optional: 44100 | 48000 | 88200 | 96000 | 176400 | 192000 (default 44100)
    "bitrate": 160,           // optional: 64..320 (default 160, for ogg/mp3)
    "bit_depth": 16,          // optional: 16 | 24 | 32 (default 16; 32 = float)
    "loop": false             // optional: export as seamless loop (default false)
  }
  ```
- **Result:**
  ```json
  { "ok": true, "output_path": "/abs/path/to/beat.wav", "format": "wav", "sample_rate": 44100, "bytes": 1411244 }
  ```
- **Errors:** `-32002` if a render is already in progress or the song has no playable content (`length == 0`); `-32003` if renderer fails to initialize.

---

### 3.4 Tracks

Track summary object returned by `track.*`:
```json
{
  "id": 1042,
  "index": 0,
  "container": "pattern",        // "song" | "pattern"
  "type": "instrument",          // "instrument" | "pattern" | "sample" | "automation"
  "name": "Kick",
  "muted": false,
  "solo": false,
  "clip_count": 1,
  // Present when type == "instrument":
  "instrument": "audiofileprocessor",
  "instrument_display_name": "AudioFileProcessor",
  "volume": 100.0,
  "panning": 0.0,
  "pitch": 0.0,
  "base_note": 69,
  "mixer_channel": 1,
  // Present when type == "pattern":
  "pattern_index": 0
}
```

#### `track.list`
List tracks in Song Editor, Pattern Editor, or both.
- **Params:**
  ```json
  { "container": "all" } // optional: "all" (default) | "song" | "pattern"
  ```
- **Result:** `{ "tracks": [ /* Track summary objects */ ] }`

#### `track.create_instrument`
Create a new `InstrumentTrack`, load an instrument plugin, and optionally load a sample/soundfont and configure mixer/volume/name.
- **Params:**
  ```json
  {
    "container": "pattern",             // optional: "song" (default) | "pattern"
    "instrument": "audiofileprocessor", // required: plugin descriptor name (e.g. "audiofileprocessor", "tripleoscillator", "kicker", "lb302", "sf2player")
    "name": "Kick",                     // optional: custom track name
    "sample_path": "drums/kick01.ogg",  // optional: absolute path or factory/user-relative path; calls instrument->loadFile()
    "volume": 100.0,                    // optional: 0..200
    "panning": 0.0,                     // optional: -100..100
    "base_note": 69,                    // optional: 0..127 (default 69 = A4)
    "mixer_channel": 0                  // optional: >= 0 (auto-creates channels if needed? No — must be < numChannels unless create_mixer_channel is true)
  }
  ```
- **Result:** `{ "track": { /* Track summary object */ } }`
- **Notes:**
  - If `sample_path` is provided AND `name` is provided, re-apply `track->setName(name)` **after** `loadFile()` because `AudioFileProcessor::setAudioFile()` auto-renames the track to the sample filename!
  - If `container == "pattern"`, LMMS automatically creates one `MidiClip` per existing pattern (`Track::create` calls `createClipsForPattern` and `updateAfterTrackAdd`).

#### `track.update`
Update track properties (`InstrumentTrack` or any `Track`).
- **Params:**
  ```json
  {
    "track_id": 1042,          // required
    "name": "808 Kick",        // optional
    "muted": false,            // optional
    "solo": false,             // optional
    "volume": 115.0,           // optional (InstrumentTrack only, 0..200)
    "panning": -15.0,          // optional (InstrumentTrack only, -100..100)
    "pitch": 0.0,              // optional (InstrumentTrack only)
    "base_note": 69,           // optional (InstrumentTrack only, 0..127)
    "mixer_channel": 1         // optional (InstrumentTrack only, 0..numChannels-1)
  }
  ```
- **Result:** `{ "track": { /* updated Track summary object */ } }`

#### `track.delete`
Delete a track safely from its container.
- **Params:** `{ "track_id": 1042 }`
- **Result:** `{ "ok": true, "deleted_track_id": 1042 }`

#### `track.load_preset` *(v2)*
Load a factory/user preset (`.xpf`, `.xiz`) or SoundFont (`.sf2`, `.sf3`) onto an existing `InstrumentTrack`.
- **Params:**
  ```json
  {
    "track_id": 1042,                            // required: existing InstrumentTrack ID
    "path": "TripleOscillator/DirtyReece.xpf",   // required: absolute or relative to factory/user preset or SF2 dirs
    "bank": 0,                                   // optional (for .sf2/.sf3): 0..999
    "patch": 0,                                  // optional (for .sf2/.sf3): 0..127
    "preserve_name": false,                      // optional (default false): keep previous track name
    "name": "Reece Bass"                         // optional: explicit track name applied after load (overrides preserve_name)
  }
  ```
- **Behavior by extension:**
  - `.xpf` / `.xml` (`kind: "xpf"`): loads via `InstrumentTrack::replaceInstrument(DataFile)` under `requestChangesGuard()` (preserves mute, solo, and mixer channel routing).
  - `.sf2` / `.sf3` (`kind: "sf2"`): ensures `sf2player` is loaded, calls `inst->loadFile(resolved)`, and applies optional `bank` (`0..999`) and `patch` (`0..127`).
  - `.xiz` (`kind: "xiz"`): ensures `zynaddsubfx` is loaded and calls `inst->loadFile(resolved)`.
- **Result:**
  ```json
  {
    "track": { /* Track summary object */ },
    "preset_path": "/path/to/lmms/data/presets/TripleOscillator/DirtyReece.xpf",
    "kind": "xpf"
  }
  ```
  When `kind == "sf2"`, also includes `"bank"` and `"patch"` read back from `sf2player`.
- **Errors:** `-32001` if track or preset file not found; `-32002` if track is not an `InstrumentTrack`; `-32602` for unsupported extension or out-of-range `bank`/`patch`; `-32003` if preset/plugin load fails.

---

### 3.5 Instrument Parameters

#### `instrument.get_params`
Inspect all `AutomatableModel` child parameters of a track's loaded instrument (discovered recursively via `instrument->findChildren<AutomatableModel*>()`), plus `sample_path` if the instrument stores a `"src"` file attribute.
- **Params:** `{ "track_id": 1042 }`
- **Result:**
  ```json
  {
    "track_id": 1042,
    "instrument": "kicker",
    "sample_path": "",
    "params": [
      {
        "id": 2001,
        "name": "Start frequency",
        "full_name": "Kicker>Start frequency",
        "type": "float",
        "value": 150.0,
        "min": 5.0,
        "max": 1000.0,
        "step": 1.0,
        "init": 150.0
      }
    ]
  }
  ```
  For `ComboBoxModel` parameters, include `"type": "combobox"` and `"options": ["None", "Linear", "Sinc"]`.

#### `instrument.set_params`
Set one or more instrument parameters and/or load a file (`sample_path` for `audiofileprocessor`, soundfont for `sf2player`, etc.).
- **Params:**
  ```json
  {
    "track_id": 1042,
    "sample_path": "drums/snare_hiphop01.ogg", // optional
    "preserve_name": true,                     // optional (default true): keep existing track name after loadFile()
    "params": {                                // optional: map of param name (case-insensitive match on name or full_name, or stringified model id) -> number/bool
      "Start frequency": 180.0,
      "Length": 320.0,
      "Gain": 1.4
    }
  }
  ```
- **Result:**
  ```json
  {
    "track_id": 1042,
    "sample_path": "/abs/path/to/snare_hiphop01.ogg",
    "updated": ["Start frequency", "Length", "Gain"],
    "not_found": []
  }
  ```
- **Notes:** Parameter key matching normalizes keys by trimming whitespace, stripping stray/matching outer `"` or `'` quotes, and falling back to whitespace-collapsed case-insensitive matching against `full_name` then `name` (or stringified model `id`). Unknown parameter keys return `-32001` with `data: {"not_found": [...]}`.

#### `instrument.get_sound_shaping` *(v2)*
Inspect the per-track `InstrumentSoundShaping` module: track filter settings plus volume, cutoff, and resonance ADSR envelopes and LFOs.
- **Params:** `{ "track_id": 1042 }`
- **Result:**
  ```json
  {
    "track_id": 1042,
    "instrument": "tripleoscillator",
    "filter": {
      "enabled": false,
      "type": 0,
      "type_name": "Low-pass",
      "available_types": ["Low-pass", "Hi-pass", "..."],
      "cutoff": 14000.0,
      "resonance": 0.5
    },
    "volume": {
      "used": false,
      "envelope": {
        "predelay": 0.0,
        "attack": 0.0,
        "hold": 0.5,
        "decay": 0.5,
        "sustain": 0.5,
        "release": 0.1,
        "amount": 0.0
      },
      "lfo": {
        "predelay": 0.0,
        "attack": 0.0,
        "speed": 0.1,
        "amount": 0.0,
        "wave": "sine",
        "wave_index": 0,
        "x100": false,
        "modulate_env_amount": false
      }
    },
    "cutoff": { /* same structure as volume */ },
    "resonance": { /* same structure as volume */ }
  }
  ```
  Note: In LMMS 1.3-alpha, `InstrumentSoundShaping` has a boolean filter enable switch (`enabled`), not a continuous filter wet/dry knob.

#### `instrument.set_sound_shaping` *(v2)*
Partially update filter, ADSR envelopes, and/or LFO parameters on an `InstrumentTrack`. Validates all fields and rejects unknown keys (`-32602`) before mutating.
- **Params:**
  ```json
  {
    "track_id": 1042,
    "filter": {
      "enabled": true,           // optional bool
      "type": "low-pass",        // optional int 0..21 or case-insensitive filter name ("lowpass", "hi-pass", "moog", ...)
      "cutoff": 1200.0,          // optional float 1.0..14000.0 (Hz)
      "resonance": 1.2           // optional float 0.01..10.0 (Q)
    },
    "volume": {                  // optional ("cutoff" and "resonance" accept the same schema)
      "envelope": {
        "predelay": 0.0,         // 0..2
        "attack": 0.02,          // 0..2
        "hold": 0.0,             // 0..2
        "decay": 0.35,           // 0..2
        "sustain": 0.4,          // 0..1
        "release": 0.2,          // 0..2
        "amount": 1.0            // -1..1 (MUST be non-zero for ADSR to take effect!)
      },
      "lfo": {
        "predelay": 0.0,         // 0..1
        "attack": 0.0,           // 0..1
        "speed": 0.15,           // 0.001..1
        "amount": 0.0,           // -1..1
        "wave": "sine",          // int 0..5 or "sine"|"triangle"|"saw"|"square"|"user"|"random"
        "x100": false,           // optional bool
        "modulate_env_amount": false // optional bool
      }
    }
  }
  ```
- **CRITICAL GOTCHA:** In LMMS `EnvelopeAndLfoParameters::updateSampleVars()`, `used` is `false` when **both** `envelope.amount == 0` and `lfo.amount == 0`. Always set a non-zero `envelope.amount` (e.g. `1.0`) when shaping volume, cutoff, or resonance with ADSR!
- **Result:** Same full object as `instrument.get_sound_shaping`.

---

### 3.6 Clips & Notes (Song Editor + Pattern Editor)

Clip summary object:
```json
{
  "id": 3001,
  "track_id": 1042,
  "index": 0,
  "container": "song",       // "song" | "pattern"
  "clip_type": "midi",       // "midi" | "pattern" | "sample" | "automation"
  "midi_type": "melody",     // present when clip_type=="midi": "beat" | "melody"
  "name": "Lead Hook",
  "start_ticks": 0,
  "length_ticks": 768,
  "muted": false,
  "note_count": 8            // present when clip_type=="midi"
}
```

Note object:
```json
{
  "pos": 0,          // tick offset relative to clip start (>= 0)
  "length": 48,      // duration in ticks (> 0; step notes use 12)
  "key": 60,         // MIDI note 0..127 (60 = C4, 69 = A4)
  "volume": 100,     // 0..200 (default 100)
  "panning": 0,      // -100..100 (default 0)
  "type": "regular"  // "regular" (default) | "step"
}
```

#### `clip.list`
List clips on a specific track, or across all tracks in a container.
- **Params:**
  ```json
  {
    "track_id": 1042,     // optional: filter to one track
    "container": "all"    // optional (used when track_id omitted): "all" | "song" | "pattern"
  }
  ```
- **Result:** `{ "clips": [ /* Clip summary objects */ ] }`

#### `clip.create`
Create a clip on a Song `InstrumentTrack` (`MidiClip`) or Song `PatternTrack` (`PatternClip`).
- **Params:**
  ```json
  {
    "track_id": 1042,       // required (Song InstrumentTrack or Song PatternTrack)
    "start_ticks": 0,       // optional (default 0); alternative: "start_bar": 0
    "length_ticks": 192,    // optional; alternative: "length_bars": 1 (if set, calls changeLength() + setAutoResize(false) for explicit length on PatternClip or fixed MidiClip)
    "name": "Verse"         // optional
  }
  ```
- **Result:** `{ "clip": { /* Clip summary object */ } }`
- **Notes:**
  - If `start_bar` is provided, `start_ticks = start_bar * TimePos::ticksPerBar()`.
  - If `length_bars` is provided, `length_ticks = length_bars * TimePos::ticksPerBar()`.
  - On a `PatternTrack`, `PatternTrack::createClip(TimePos(start_ticks))` creates a `PatternClip` that places that pattern into the Song timeline! Calling `changeLength(TimePos(length_ticks))` repeats the pattern across that span.
  - Reject `clip.create` on tracks inside `PatternStore` with `-32002` (PatternStore clips are managed per-pattern via `pattern.create` / `pattern.set_steps`).

#### `clip.get_notes`
Read all notes in a `MidiClip`.
- **Params:** `{ "clip_id": 3001 }`
- **Result:**
  ```json
  {
    "clip_id": 3001,
    "track_id": 1042,
    "start_ticks": 0,
    "length_ticks": 768,
    "notes": [ /* Note objects sorted by pos */ ]
  }
  ```

#### `clip.set_notes`
Set (replace or append) notes in a `MidiClip`. Works on **both** Song Editor `MidiClip`s and Pattern Editor `MidiClip`s (enabling pitched basslines/melodies inside patterns as well as Song Editor!).
- **Params:**
  ```json
  {
    "clip_id": 3001,          // required
    "replace": true,          // optional (default true): clear existing notes first
    "notes": [
      { "pos": 0, "length": 48, "key": 48, "volume": 110, "panning": 0, "type": "regular" },
      { "pos": 48, "length": 48, "key": 55 }
    ]
  }
  ```
- **Result:**
  ```json
  { "clip_id": 3001, "note_count": 2, "length_ticks": 192 }
  ```
- **Implementation rule:** Always call `clip->addNote(note, /*_quant_pos=*/false)` and remember `Note(TimePos(length), TimePos(pos), key, volume, panning)` takes **`length` first, `pos` second**!

#### `clip.delete`
Delete a clip from a Song track.
- **Params:** `{ "clip_id": 3001 }`
- **Result:** `{ "ok": true, "deleted_clip_id": 3001 }`
- **Errors:** Reject deleting a `PatternStore` cell clip directly (`-32002`); use `clip.set_notes` with `notes: []` to clear it instead.

---

### 3.7 Patterns (Beat+Bassline Sequencer)

#### `pattern.list`
List all patterns in `PatternStore` along with their corresponding `PatternTrack` in Song Editor and Song timeline placements.
- **Params:** `{}`
- **Result:**
  ```json
  {
    "current_pattern": 0,
    "patterns": [
      {
        "pattern_index": 0,
        "track_id": 1005,
        "name": "Pattern 0",
        "length_bars": 1,
        "is_current": true,
        "placements": [
          { "clip_id": 3010, "start_ticks": 0, "length_ticks": 768, "muted": false }
        ]
      }
    ]
  }
  ```

#### `pattern.create`
Create a new pattern (`PatternTrack` in Song Editor + clips in `PatternStore`) and optionally place it on the Song timeline.
- **Params:**
  ```json
  {
    "name": "Main Groove",   // optional
    "select": true,          // optional (default true): make it current_pattern
    "place_at_bar": 0,       // optional: if provided, also creates a PatternClip at this bar
    "length_bars": 4         // optional (used with place_at_bar, default 1)
  }
  ```
- **Result:**
  ```json
  {
    "pattern_index": 1,
    "track_id": 1099,
    "name": "Main Groove",
    "clip_id": 3020          // present if place_at_bar was specified
  }
  ```

#### `pattern.set_steps`
High-level step-sequencer setter for an `InstrumentTrack` inside `PatternStore`.
- **Params:**
  ```json
  {
    "track_id": 1042,        // required: InstrumentTrack in PatternStore
    "pattern_index": 0,      // optional: defaults to Engine::patternStore()->currentPattern()
    "steps": [0, 4, 8, 12],  // required: accepts ANY of 3 formats:
                             //   1) array of 0-based step ints: [0, 4, 8, 12]
                             //   2) step string: "x...x...x...x..." ('x'/'X'/'1' = active, '.'/'-'/'0' = rest; spaces ignored)
                             //   3) array of step objects: [{"step": 0, "volume": 120, "key": 69, "panning": 0}]
    "step_count": 16,        // optional: total steps in clip (default: max(16, maxStep+1) rounded up to stepsPerBar)
    "clear": true,           // optional (default true): clear existing notes in this pattern clip first
    "key": 69,               // optional default MIDI key for step notes (default 69 = A4 = original sample pitch)
    "volume": 100,           // optional default volume 0..200 (default 100)
    "panning": 0             // optional default panning -100..100 (default 0)
  }
  ```
- **Result:**
  ```json
  {
    "track_id": 1042,
    "pattern_index": 0,
    "clip_id": 3005,
    "active_steps": [0, 4, 8, 12],
    "step_count": 16,
    "length_ticks": 192
  }
  ```

---

### 3.8 Mixer & Effects

#### `mixer.list`
List all mixer channels (`0` = Master, `1..N-1` = insert channels), their volume/mute/solo/sends/receives, and their effect chains in true DSP order.
- **Params:** `{}`
- **Result:**
  ```json
  {
    "channels": [
      {
        "channel": 0,
        "name": "Master",
        "is_master": true,
        "volume": 1.0,
        "muted": false,
        "solo": false,
        "fx_enabled": true,
        "sends": [],
        "receives": [
          { "from_channel": 1, "from_name": "Drums", "amount": 1.0 }
        ],
        "effects": [
          {
            "index": 0,
            "plugin": "reverbsc",
            "name": "ReverbSC",
            "enabled": true,
            "bypass": false,
            "wet": 0.35,
            "auto_quit_ms": 1000.0,
            "auto_quit_enabled": true,
            "param_count": 3
          }
        ]
      }
    ]
  }
  ```

#### `mixer.create_channel`
Create a new mixer insert channel (using `MixerView::addNewChannel()` in GUI mode so the Mixer window stays synchronized!).
- **Params:**
  ```json
  {
    "name": "Drums",     // optional
    "volume": 1.0        // optional (0.0..2.0)
  }
  ```
- **Result:** `{ "channel": 1, "name": "Drums", "volume": 1.0, "muted": false, "solo": false }`

#### `mixer.set_channel`
Modify a mixer channel's name, volume, mute, or solo state. If `channel >= numChannels()` and `auto_create: true` is passed, creates channels up to `channel` first.
- **Params:**
  ```json
  {
    "channel": 1,           // required (0 = Master)
    "auto_create": false,   // optional (default false)
    "name": "Drum Bus",     // optional
    "volume": 0.85,         // optional: 0.0..2.0
    "muted": false,         // optional
    "solo": false           // optional
  }
  ```
- **Result:** `{ "channel": 1, "name": "Drum Bus", "volume": 0.85, "muted": false, "solo": false }`

#### `mixer.add_effect`
Instantiate and append an audio effect to a mixer channel's `EffectChain`.
- **Params:**
  ```json
  {
    "channel": 0,             // required (0 = Master, or insert channel index)
    "effect": "reverbsc",     // required: native effect descriptor name (e.g. "reverbsc", "delay", "eq", "compressor", "bassbooster", "bitcrush", "flanger", "dualfilter", "waveshaper", "lomm") OR sub-plugin display/key name
    "subplugin": "",          // optional: sub-plugin name for multi-plugin wrappers (LADSPA/LV2/etc.)
    "wet": 0.5,               // optional: -1.0..1.0 (default plugin default 1.0)
    "enabled": true,          // optional (default true)
    "params": {}              // optional: map of EffectControls AutomatableModel names -> values
  }
  ```
- **Result:**
  ```json
  {
    "channel": 0,
    "effect_index": 0,
    "plugin": "reverbsc",
    "name": "ReverbSC",
    "enabled": true,
    "wet": 0.5,
    "params": [ /* AutomatableModel descriptors on effect->controls() */ ]
  }
  ```

#### `mixer.get_effects` *(v2)*
Inspect all effects (or a single effect by `effect_index`) on a mixer channel, including full `AutomatableModel` parameter descriptors.
- **Params:**
  ```json
  {
    "channel": 0,          // required (0..numChannels-1)
    "effect_index": 0      // optional: inspect only one effect slot
  }
  ```
- **Result:**
  ```json
  {
    "channel": 0,
    "channel_name": "Master",
    "fx_enabled": true,
    "effects": [
      {
        "index": 0,
        "plugin": "reverbsc",
        "name": "ReverbSC",
        "enabled": true,
        "bypass": false,
        "wet": 0.35,
        "auto_quit_ms": 1.0,
        "auto_quit_enabled": false,
        "params": [ /* AutomatableModel descriptors */ ]
      }
    ]
  }
  ```

#### `mixer.set_effect_params` *(v2)*
Modify an existing mixer effect's enabled/bypass state, wet/dry mix, auto-quit decay time, and/or control parameters atomically.
- **Params:**
  ```json
  {
    "channel": 0,              // required
    "effect_index": 0,         // required
    "enabled": true,           // optional bool
    "bypass": false,           // optional bool (inverse of enabled; error -32602 if enabled == bypass)
    "wet": 0.4,                // optional float -1.0..1.0
    "auto_quit": 1000.0,       // optional float 1.0..8000.0 ms (alias: auto_quit_ms)
    "params": { "Size": 0.7 }  // optional map of control name/id -> number/bool/combobox option
  }
  ```
- **Result:**
  ```json
  {
    "channel": 0,
    "effect_index": 0,
    "plugin": "reverbsc",
    "name": "ReverbSC",
    "enabled": true,
    "bypass": false,
    "wet": 0.4,
    "auto_quit_ms": 1000.0,
    "updated": ["Size"],
    "params": [ /* updated AutomatableModel descriptors */ ]
  }
  ```

#### `mixer.remove_effect` *(v2)*
Remove and delete an effect from a mixer channel's effect chain by index.
- **Params:** `{ "channel": 0, "effect_index": 0 }`
- **Result:**
  ```json
  {
    "ok": true,
    "channel": 0,
    "removed_index": 0,
    "removed_plugin": "reverbsc",
    "removed_name": "ReverbSC",
    "remaining_effects": 1
  }
  ```

#### `mixer.set_send` *(v2)*
Create or update a send route from `from_channel` to `to_channel`. Rejects Master sends (`from_channel == 0`), self-sends, and routing cycles with `-32002`.
- **Params:**
  ```json
  {
    "from_channel": 1,    // required (insert channel >= 1)
    "to_channel": 2,      // required (0..numChannels-1, != from_channel)
    "amount": 0.35        // optional float 0.0..1.0 (default 1.0)
  }
  ```
- **Result:**
  ```json
  {
    "from_channel": 1,
    "to_channel": 2,
    "amount": 0.35,
    "created": true,
    "sends": [
      { "to_channel": 0, "to_name": "Master", "amount": 1.0 },
      { "to_channel": 2, "to_name": "Reverb Return", "amount": 0.35 }
    ]
  }
  ```

#### `mixer.remove_send` *(v2)*
Remove an existing send route from `from_channel` to `to_channel`.
- **Params:** `{ "from_channel": 1, "to_channel": 2 }`
- **Result:**
  ```json
  {
    "ok": true,
    "from_channel": 1,
    "to_channel": 2,
    "sends": [
      { "to_channel": 0, "to_name": "Master", "amount": 1.0 }
    ]
  }
  ```
- **Errors:** `-32001` if either channel is out of range or no send exists between them.

---

### 3.9 Asset Discovery

#### `assets.list_samples`
List built-in factory samples (`ConfigManager::inst()->factorySamplesDir()`) and user samples (`ConfigManager::inst()->userSamplesDir()`).
- **Params:**
  ```json
  {
    "category": "drums",  // optional substring/prefix filter (e.g. "drums", "drumsynth/tr808", "basses", "beats")
    "query": "kick",      // optional case-insensitive filename substring filter
    "source": "all",      // optional: "all" (default) | "factory" | "user"
    "limit": 100          // optional (default 100, max 500)
  }
  ```
- **Result:**
  ```json
  {
    "factory_dir": "/path/to/lmms/data/samples/",
    "user_dir": "/home/user/lmms/samples/",
    "total_matched": 11,
    "samples": [
      {
        "source": "factory",
        "relative_path": "drums/kick01.ogg",
        "path": "/path/to/lmms/data/samples/drums/kick01.ogg",
        "category": "drums"
      }
    ]
  }
  ```

#### `assets.list_instruments`
List all discovered instrument plugins from `getPluginFactory()->descriptors(Plugin::Type::Instrument)`.
- **Params:** `{}`
- **Result:**
  ```json
  {
    "instruments": [
      {
        "name": "audiofileprocessor",
        "display_name": "AudioFileProcessor",
        "description": "Simple sampler with various settings for using samples (e.g. drums) in an instrument-track",
        "supported_file_types": ["wav", "ogg", "ds", "flac", "mp3"]
      }
    ]
  }
  ```

#### `assets.list_effects`
List all discovered effect plugins (native LMMS effects + sub-plugins via `SubPluginFeatures::listSubPluginKeys`).
- **Params:**
  ```json
  {
    "query": "",           // optional case-insensitive filter on name/display_name
    "native_only": true,   // optional (default true so list stays compact for LLMs; false includes LADSPA/LV2 sub-plugins)
    "limit": 100           // optional (default 100, max 500)
  }
  ```
- **Result:**
  ```json
  {
    "effects": [
      {
        "plugin": "reverbsc",
        "subplugin": "",
        "display_name": "ReverbSC",
        "type": "LMMS",
        "description": "..."
      }
    ]
  }
  ```

#### `assets.list_presets` *(v2)*
List factory, user, and system presets (`.xpf`, `.xiz`) and SoundFonts (`.sf2`, `.sf3`), deduplicated by canonical path and sorted by `(kind, source, relative_path)`.
- **Params:**
  ```json
  {
    "search": "bass",             // optional case-insensitive substring match on filename/relative_path/category (alias: query)
    "category": "TripleOscillator", // optional case-insensitive prefix/substring match on category/relative_path
    "kind": "all",                // optional: "all" (default) | "xpf" | "xiz" | "sf2" ("sf2" matches .sf2 and .sf3)
    "source": "all",              // optional: "all" (default) | "factory" | "user" | "system"
    "limit": 100                  // optional (default 100, clamped 1..500)
  }
  ```
- **Result:**
  ```json
  {
    "factory_dir": "/path/to/lmms/data/presets/",
    "user_dir": "/home/user/lmms/presets/",
    "sf2_dirs": ["/usr/share/sounds/sf2"],
    "total_matched": 42,
    "presets": [
      {
        "kind": "xpf",
        "source": "factory",
        "name": "DirtyReece",
        "category": "TripleOscillator",
        "relative_path": "TripleOscillator/DirtyReece.xpf",
        "path": "/path/to/lmms/data/presets/TripleOscillator/DirtyReece.xpf"
      }
    ]
  }
  ```

---

## 4. Verified LMMS 1.3-alpha C++20 / Qt5 API Cheat-Sheet

All signatures below were verified directly against LMMS `master` (`dc2b71ed9`).

### 4.1 Build & CMake Integration
- **`CMakeLists.txt` (lines 284–302):** Add `Network` to `find_package(Qt${QT_VERSION_MAJOR} ... COMPONENTS Core Gui Widgets Xml Svg Network REQUIRED)`, add `${Qt${QT_VERSION_MAJOR}Network_INCLUDE_DIRS}` to `include_directories(SYSTEM ...)`, and add `Qt${QT_VERSION_MAJOR}::Network` to `QT_LIBRARIES`.
  - System status verified: `Qt5NetworkConfig.cmake` and `/usr/include/x86_64-linux-gnu/qt5/QtNetwork/QLocalServer` are already installed.
- **`src/core/CMakeLists.txt`:** Add `core/ipc/IpcServer.cpp` and `core/ipc/IpcDispatcher.cpp` (or split files) to `LMMS_SRCS`.
- **`src/CMakeLists.txt`:** `CMAKE_AUTOMOC ON` is already set; headers under `include/ipc/` that use `Q_OBJECT` should be added to `LMMS_INCLUDES` (or included in `lmmsobjs` sources) so AUTOMOC processes them cleanly. Note `INCLUDE_DIRECTORIES` already includes `${CMAKE_SOURCE_DIR}/include`, so `#include "ipc/IpcServer.h"` works everywhere.

### 4.2 Engine & Thread Safety
- `#include "Engine.h"`, `#include "AudioEngine.h"`, `#include "ProjectJournal.h"`
- Singletons:
  - `Engine::audioEngine()` -> `AudioEngine*`
  - `Engine::getSong()` -> `Song*`
  - `Engine::patternStore()` -> `PatternStore*`
  - `Engine::mixer()` -> `Mixer*`
  - `Engine::projectJournal()` -> `ProjectJournal*`
  - `ConfigManager::inst()` -> `ConfigManager*`
  - `gui::getGUI()` -> `gui::GuiApplication*` (may be `nullptr` in headless mode; always guard!)
- **Locking rules:**
  - `auto guard = Engine::audioEngine()->requestChangesGuard();` — RAII wrapper for `requestChangeInModel()` / `doneChangeInModel()` (uses `std::recursive_mutex m_changeMutex`, safe to nest!).
  - Use `requestChangesGuard()` when deleting tracks (`delete track`), deleting clips (`delete clip`), or mutating mixer/effect structures.
  - **CRITICAL:** Do **NOT** hold `track->lock()` when calling `delete track;` (`Track::~Track()` calls `lock()` internally on a non-recursive `QMutex`, which would deadlock!).
  - `Track::create(...)`, `EffectChain::appendEffect(...)`, `Song::stop()`, `Song::setTempo()`, and `MidiClip::addNote()` / `clearNotes()` already perform their own internal locking.
  - Updating `AutomatableModel::setValue(float)` on the Qt main thread is safe directly (signals fire synchronously on the main thread).

### 4.3 Song & Transport (`include/Song.h`, `include/MeterModel.h`, `include/TimePos.h`)
- Tempo: `song->getTempo()` (`bpm_t`), `song->setTempo(int bpm)` (maps to `m_tempoModel.setValue(bpm)`, triggers `Song::setTempo()` slot). Valid range: `MinTempo (10)` .. `MaxTempo (999)`.
- Time signature: `MeterModel& ts = song->getTimeSigModel();` -> `ts.getNumerator()`, `ts.getDenominator()`, `ts.setNumerator(n)`, `ts.setDenominator(d)`.
- Playback:
  - `song->playSong()`
  - `song->playPattern()` (plays `Engine::patternStore()->currentPattern()`)
  - `song->playMidiClip(const MidiClip* clip, bool loop = true)`
  - `song->stop()`
  - `song->togglePause()`
  - `song->isPlaying()`, `song->isPaused()`, `song->isStopped()`, `song->isExporting()`
  - `song->playMode()` -> `Song::PlayMode::{None, Song, Pattern, MidiClip, AutomationClip}`
  - `song->getPlayPos()` (`const TimePos&`), `song->setPlayPos(tick_t ticks, Song::PlayMode pm)`
  - `song->ticksPerBar()`, `song->length()` (`bar_t`), `song->updateLength()`
- Project files:
  - `song->createNewProject()`
  - `song->loadProject(const QString& filename)`
  - `song->saveProjectFile(const QString& filename, bool withResources = false)` (returns `bool`)
  - `song->projectFileName()`, `song->isModified()`, `song->setModified()`
- Rendering (`include/RenderManager.h`, `include/ProjectRenderer.h`, `include/OutputSettings.h`):
  - `OutputSettings(sampleRate, bitrate, bitDepth, stereoMode)` where `BitDepth::{Depth16Bit, Depth24Bit, Depth32Bit}` and `StereoMode::{Stereo, JointStereo, Mono}`.
  - `ProjectRenderer::ExportFileFormat::{Wave, Flac, Ogg, MP3}` + `ProjectRenderer::getFileFormatFromExtension(ext)`.
  - `auto* rm = new RenderManager(os, fmt, outputPath);` -> connect `rm`, `&RenderManager::finished`, ... -> `song->setExportLoop(loop); rm->renderProject();` -> delete `rm` in `finished` handler (destructor calls `Engine::audioEngine()->restoreAudioDevice()`).

### 4.4 Tracks & Instruments (`include/Track.h`, `include/TrackContainer.h`, `include/InstrumentTrack.h`, `include/Instrument.h`, `include/Plugin.h`)
- Create track: `Track* t = Track::create(Track::Type::Instrument, container);` (`container` is `Engine::getSong()` or `Engine::patternStore()`).
  - `Track::Type::{Instrument, Pattern, Sample, Automation, HiddenAutomation}`.
- Lookup by ID:
  - `JournallingObject* jo = Engine::projectJournal()->journallingObject(id);`
  - `auto* track = dynamic_cast<Track*>(jo);` — verify `track->trackContainer() == Engine::getSong() || track->trackContainer() == Engine::patternStore()`.
- Load instrument: `Instrument* inst = it->loadInstrument(pluginName);`
  - Note: if plugin is unknown, `Instrument::instantiate` returns a `DummyInstrument`! Validate against `getPluginFactory()->pluginInfo(pluginName.toUtf8().constData()).isNull()` **before** creating the track (or check `dynamic_cast<DummyInstrument*>(inst)`).
- Load sample / soundfont: `inst->loadFile(resolvedPath);` (virtual on `Plugin`).
  - Read back `"src"` path: save to a temporary `QDomDocument doc; QDomElement el = doc.createElement("inst"); inst->saveSettings(doc, el); QString src = el.attribute("src");`.
- Track properties:
  - `track->name()`, `track->setName(QString)`
  - `track->isMuted()`, `track->setMuted(bool)`
  - `track->isSolo()`, `track->setSolo(bool)` (or `track->toggleSolo()` — note `setSolo` updates model; check `toggleSolo()` behavior if switching solo on/off!)
  - `it->volumeModel()->value()` / `setValue(float)` (`0..200`, default `100`)
  - `it->panningModel()->value()` / `setValue(float)` (`-100..100`, default `0`)
  - `it->pitchModel()->value()` / `setValue(float)`
  - `it->baseNoteModel()->value()` / `setValue(int)` (`0..127`, default `69`)
  - `it->mixerChannelModel()->value()` / `setValue(int)` (`0..Engine::mixer()->numChannels()-1`; `MixerChannelLcdModel` automatically keeps range synced with `Mixer`)
- Instrument parameter discovery:
  - `const auto models = inst->findChildren<AutomatableModel*>();` (works across `AudioFileProcessor`, `TripleOscillator` + its 3 `OscillatorObject` children, `Kicker`, `Lb302`, `Sf2Player`, etc. because `Model(parent)` inherits `QObject(parent)`!).
  - Inspect type via `m->dynamicCast<BoolModel>()`, `dynamic_cast<ComboBoxModel*>(m)`, `m->dynamicCast<IntModel>()`, `m->dynamicCast<FloatModel>()`.
  - Read/write: `m->value<float>()`, `m->minValue<float>()`, `m->maxValue<float>()`, `m->step<float>()`, `m->initValue<float>()`, `m->setValue(float)`.
- Delete track:
  - In GUI mode: `TrackView` connects `Track::destroyedTrack()` -> `TrackView::close()` -> `removeTrackView()`. Wrapping `delete track;` in `Engine::audioEngine()->requestChangesGuard()` safely removes it from both audio engine and GUI.

### 4.5 Clips, Notes & Patterns (`include/Clip.h`, `include/MidiClip.h`, `include/Note.h`, `include/PatternStore.h`, `include/PatternTrack.h`, `include/PatternClip.h`)
- Create Song clip:
  - `Clip* c = track->createClip(TimePos(startTicks));`
  - Works on `InstrumentTrack` (returns `MidiClip*`) and `PatternTrack` (returns `PatternClip*`).
  - Optional explicit length: `c->changeLength(TimePos(lengthTicks)); c->setAutoResize(false);`
- **GOTCHA — `Note` constructor argument order (`include/Note.h:103`):**
  ```cpp
  // LENGTH IS FIRST, POS IS SECOND!
  Note note(TimePos(lengthTicks), TimePos(posTicks), key, volume, panning);
  note.setType(isStep ? Note::Type::Step : Note::Type::Regular);
  ```
- **GOTCHA — `MidiClip::addNote` quantization (`src/tracks/MidiClip.cpp:180`):**
  ```cpp
  // ALWAYS pass _quant_pos = false so PianoRoll GUI quantization doesn't alter note positions!
  midiClip->addNote(note, false);
  ```
- Step sequencer on `PatternStore`:
  - `PatternStore* ps = Engine::patternStore();`
  - `ps->numOfPatterns()`, `ps->currentPattern()`, `ps->setCurrentPattern(idx)`, `ps->lengthOfPattern(idx)`.
  - New pattern: `auto* pt = static_cast<PatternTrack*>(Track::create(Track::Type::Pattern, Engine::getSong()));` -> `int idx = pt->patternIndex();` (constructor automatically calls `ps->createClipsForPattern(idx)`, `ps->setCurrentPattern(idx)`, `ps->updateComboBox()`).
  - Accessing a pattern cell clip: `auto* mc = dynamic_cast<MidiClip*>(instrumentTrack->getClip(patternIndex));` (guard `patternIndex < instrumentTrack->numOfClips()`).
  - Step helpers on `MidiClip`: `mc->clearNotes()`, `mc->addStepNote(step)`, `mc->setStep(step, enabled)`, `mc->noteAtStep(step)`, `mc->addSteps()` (extends clip by `TimePos::stepsPerBar()`), `mc->updateLength()`.
  - To extend steps beyond 16 (e.g. 32 steps), call `mc->addSteps()` in a loop while `mc->length().getTicks() < neededSteps * (TimePos::ticksPerBar() / TimePos::stepsPerBar())` before adding step notes.

### 4.6 Mixer & Effects (`include/Mixer.h`, `include/MixerView.h`, `include/EffectChain.h`, `include/Effect.h`, `include/EffectControls.h`, `include/PluginFactory.h`)
- **CRITICAL GUI sync rule (`src/gui/MixerView.cpp:180`):**
  - `MixerView` does **NOT** subscribe to `Mixer::channelCreated`!
  - To create a mixer channel safely in GUI mode:
    ```cpp
    int chIdx = (gui::getGUI() && gui::getGUI()->mixerView())
        ? gui::getGUI()->mixerView()->addNewChannel()
        : Engine::mixer()->createChannel();
    ```
  - After renaming `ch->m_name = newName;`:
    ```cpp
    ch->m_volumeModel.setDisplayName(ch->m_name + ">" + QObject::tr("Volume"));
    ch->m_muteModel.setDisplayName(ch->m_name + ">" + QObject::tr("Mute"));
    ch->m_soloModel.setDisplayName(ch->m_name + ">" + QObject::tr("Solo"));
    if (gui::getGUI() && gui::getGUI()->mixerView()) {
        gui::getGUI()->mixerView()->updateMixerChannel(chIdx);
    }
    ```
  - Note on `ch->m_soloModel`: in GUI mode, `MixerView` connects `m_soloModel::dataChanged` -> `MixerView::toggledSolo()` -> `Mixer::toggledSolo()`. In headless mode, call `Engine::mixer()->toggledSolo()` directly after `ch->m_soloModel.setValue(...)`.
- Listing effects on a `MixerChannel`:
  - Access `ch->m_fxChain.effects()` directly in true DSP chain order (and `ch->m_fxChain.enabledModel()`, `eff->enabledModel()`, `eff->wetDryModel()`, `eff->autoQuitModel()`).
- Removing effects and managing sends:
  - `ch->m_fxChain.removeEffect(eff)` locks audio engine and notifies `EffectRackView`; call `delete eff;` immediately after.
  - Before `Engine::mixer()->createChannelSend(from, to, amount)`, check `from != 0`, `from != to`, and `!mixer->isInfiniteLoop(from, to)`.
  - `MixerView` has no signal listener for send changes; after `createChannelSend` or `deleteChannelSend` in GUI mode, update every channel via `gui::getGUI()->mixerView()->updateMixerChannel(i)` so send knobs never hold dangling pointers.
- Adding an effect (`src/gui/modals/EffectSelectDialog.cpp:66-78, 201`):
  - Resolve `EffectKey` from `getPluginFactory()->descriptors(Plugin::Type::Effect)`:
    - Native effect (`!desc->subPluginFeatures`): `EffectKey key(desc, desc->name);`
    - Sub-plugin (`desc->subPluginFeatures`): enumerate via `desc->subPluginFeatures->listSubPluginKeys(desc, keys)` and match by `key.name` / `key.displayName()`.
  - Instantiate & attach:
    ```cpp
    Effect* eff = Effect::instantiate(key.desc->name, &ch->m_fxChain, &key);
    if (eff && eff->isOkay()) {
        ch->m_fxChain.appendEffect(eff); // locks audioEngine, enables chain, emits dataChanged()
    }
    ```
  - Access effect wet/enabled & controls:
    - Effect's own models (`"Effect enabled"`, `"Wet/Dry mix"`, `"Decay"`) are direct `AutomatableModel*` children of `eff`; plugin parameters are `AutomatableModel*` children of `eff->controls()`.

### 4.7 Built-in Factory Samples (`data/samples/`)
- Factory dir: `ConfigManager::inst()->factorySamplesDir()` (in a build/dev tree: `<repo>/data/samples/`).
- Key beatmaking directories verified present:
  - `drums/`: `kick01..04.ogg`, `kick_hiphop01.ogg`, `kick_hard01.ogg`, `kick_soft01..02.ogg`, `bassdrum01..04.ogg`, `snare01..07.ogg`, `snare_hiphop01..02.ogg`, `snare_acoustic01.ogg`, `snare_electro01.ogg`, `snare_short01.ogg`, `clap01..04.ogg`, `hihat_closed01..05.ogg`, `hihat_opened01..03.ogg`, `crash01..02.ogg`, `ride01..02.ogg`, `rim01.ogg`, `shaker01..03.ogg`, `tom01..05.ogg`
  - `drumsynth/`: `tr808/`, `tr909/`, `tr606/`, `acoustic/`, `electro/`, `linn/`, `latin/`, `r_n_b/`, `misc_claps/`, `misc_hats/`, `misc_perc/`, `misc_bass/` (`.ds` DrumSynth files — supported directly by `audiofileprocessor`!)
  - `basses/`, `bassloops/`, `beats/`, `effects/`, `instruments/`, `latin/`, `misc/`, `stringsnpads/`

---

## 5. Architecture & Component Map

| Component | Paths | Responsibility |
|-----------|-------|----------------|
| **Protocol Spec** | `docs/ipc-protocol.md` | Wire framing, JSON-RPC 2.0 schema, LMMS API conventions |
| **C++20 / Qt5 IPC Server** | `include/ipc/*`, `src/core/ipc/*`, `src/core/main.cpp`, `include/GuiApplication.h`, `src/gui/GuiApplication.cpp`, `tests/src/core/IpcServerTest.cpp` | `QLocalServer` Unix-socket listener, 40-method dispatcher (v1 + v2), GUI-safe synchronization, unit tests |
| **Python MCP Server & CLI** | `src/lmms_mcp/*`, `tests/*`, `docs/mcp-setup.md` | `lmms-mcp` stdio MCP bridge (42 tools incl. WAV audio analysis), `lmms-ipc` CLI client, Antigravity & Claude Code setup guide |
