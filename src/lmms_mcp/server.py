"""FastMCP stdio server exposing LMMS Live IPC tools to AI agents."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - fallback for mcp 1.x
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

from lmms_mcp.audio_analysis import AudioAnalysisError, analyze_wav
from lmms_mcp.client import DEFAULT_TIMEOUT, RENDER_TIMEOUT, LmmsClient, LmmsIpcError
from lmms_mcp.music import normalize_note, normalize_steps, parse_note_key

SERVER_INSTRUCTIONS = """\
Live control bridge for a running LMMS 1.3-alpha instance via its local Unix-domain JSON-RPC 2.0 IPC socket.

Key LMMS conventions:
- Timing (4/4 default): 1 bar = 192 ticks (DefaultTicksPerBar), 1 beat (quarter) = 48 ticks, 1 eighth = 24 ticks, 1 sixteenth (step) = 12 ticks (16 steps/bar).
- MIDI pitch: standard MIDI 0..127 (C4 = 60, A4 = 69). Tools accept both MIDI integers and scientific note names ("C4", "F#3", "Bb2").
- Drum samples (audiofileprocessor): default base_note is 69 (A4), which plays samples at original 1.0x pitch.
- Volume scales differ between tracks and mixer:
  * InstrumentTrack volume: 0..200 (default 100), panning: -100..100 (default 0)
  * Note volume: 0..200 (default 100), panning: -100..100 (default 0)
  * MixerChannel volume: 0.0..2.0 (default 1.0 = 100% / 0 dB)
- Beatmaking workflow:
  1. Call lmms_ping / lmms_get_state to inspect the session.
  2. Discover built-in drums/synths/presets with lmms_assets_list_samples, lmms_assets_list_instruments, and lmms_assets_list_presets.
  3. Create drum tracks in container="pattern" (e.g. instrument="audiofileprocessor" with sample_path="drums/kick01.ogg"), program grooves with lmms_pattern_set_steps, and place patterns onto the Song timeline with lmms_pattern_create(place_at_bar=..., length_bars=...) or lmms_clip_create on the PatternTrack.
  4. Create melodic/bass tracks in container="song" (or "pattern"), load presets/SoundFonts with lmms_track_load_preset, shape ADSR/filter/LFO with lmms_instrument_set_sound_shaping (remember: envelope.amount must be non-zero for ADSR to take effect!), add clips with lmms_clip_create, and write melodies/chords with lmms_clip_set_notes.
  5. Route tracks to mixer channels (lmms_mixer_create_channel, lmms_track_update), manage effects and parallel sends (lmms_mixer_add_effect, lmms_mixer_get_effects, lmms_mixer_set_effect_params, lmms_mixer_remove_effect, lmms_mixer_set_send, lmms_mixer_remove_send), audition live (lmms_transport_play), save (lmms_project_save), and render + analyze mix balance (lmms_project_render, lmms_analyze_audio, lmms_render_and_analyze).
"""


def _drop_none(params: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in params.items() if v is not None}


def create_server(
    socket_path: str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> FastMCP:
    """Create and configure the LMMS FastMCP server instance."""
    client = LmmsClient(socket_path=socket_path, timeout=timeout, persistent=False)
    mcp = FastMCP("lmms", instructions=SERVER_INSTRUCTIONS)

    def _call(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        call_timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            return client.call(method, params, timeout=call_timeout)
        except (LmmsIpcError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    def _parse_key_or_tool_error(key: int | str | None) -> int | None:
        if key is None:
            return None
        try:
            return parse_note_key(key)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    # ------------------------------------------------------------------
    # 3.1 System & State
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_ping() -> dict[str, Any]:
        """Check connectivity to the running LMMS instance.

        Returns LMMS version, PID, and active Unix IPC socket path.
        """
        return _call("ping")

    @mcp.tool()
    def lmms_get_state() -> dict[str, Any]:
        """Return a compact snapshot of the current LMMS project and transport state.

        Includes project file path, modified flag, tempo (BPM), time signature,
        ticks_per_bar (192 in 4/4), steps_per_bar (16 in 4/4), master volume/pitch,
        song length in bars, live playback state, current_pattern, and track/mixer counts.
        """
        return _call("state.get")

    # ------------------------------------------------------------------
    # 3.2 Transport
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_transport_play(
        mode: Literal["song", "pattern", "midi_clip"] = "song",
        pattern_index: int | None = None,
        clip_id: int | None = None,
        loop: bool | None = None,
        pos_ticks: int | None = None,
    ) -> dict[str, Any]:
        """Start real-time playback in LMMS.

        Args:
            mode: "song" (full timeline, default), "pattern" (active Beat+Bassline pattern),
                or "midi_clip" (single clip audition; requires clip_id).
            pattern_index: Optional 0-based pattern index to select before playing in "pattern" mode.
            clip_id: Required when mode=="midi_clip".
            loop: Optional loop toggle for mode=="midi_clip" (LMMS default: true).
            pos_ticks: Optional playhead tick position to seek to before starting (192 ticks = 1 bar in 4/4).
        """
        params = _drop_none(
            {
                "mode": mode,
                "pattern_index": pattern_index,
                "clip_id": clip_id,
                "loop": loop,
                "pos_ticks": pos_ticks,
            }
        )
        return _call("transport.play", params)

    @mcp.tool()
    def lmms_transport_stop() -> dict[str, Any]:
        """Stop playback in LMMS and silence all active notes."""
        return _call("transport.stop")

    @mcp.tool()
    def lmms_set_tempo(bpm: int) -> dict[str, Any]:
        """Set the song tempo in BPM (valid range: 10..999)."""
        return _call("transport.set_tempo", {"bpm": bpm})

    @mcp.tool()
    def lmms_set_time_signature(numerator: int, denominator: int) -> dict[str, Any]:
        """Set the song time signature.

        Args:
            numerator: Beats per bar (1..32).
            denominator: Beat note value (power of 2 in {1, 2, 4, 8, 16, 32}).
        """
        return _call(
            "transport.set_time_signature",
            {"numerator": numerator, "denominator": denominator},
        )

    # ------------------------------------------------------------------
    # 3.3 Project Management
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_project_new(clear_default_tracks: bool = False) -> dict[str, Any]:
        """Create a fresh LMMS project.

        Args:
            clear_default_tracks: If True, removes default Song & PatternStore tracks so
                you start from a completely blank project.
        """
        return _call("project.new", {"clear_default_tracks": clear_default_tracks})

    @mcp.tool()
    def lmms_project_open(path: str) -> dict[str, Any]:
        """Open an existing LMMS project file (.mmp or .mmpz).

        Args:
            path: Absolute path to the .mmp or .mmpz file.
        """
        return _call("project.open", {"path": path})

    @mcp.tool()
    def lmms_project_save(
        path: str | None = None,
        with_resources: bool = False,
    ) -> dict[str, Any]:
        """Save the current LMMS project to disk (.mmp XML or .mmpz compressed).

        Args:
            path: Target file path (optional if the project already has a filename).
            with_resources: If True, saves as a self-contained project bundle with samples.
        """
        params = _drop_none({"path": path, "with_resources": with_resources})
        return _call("project.save", params)

    @mcp.tool()
    def lmms_project_render(
        output_path: str,
        format: Literal["wav", "flac", "ogg", "mp3"] | None = None,
        sample_rate: int | None = None,
        bitrate: int | None = None,
        bit_depth: int | None = None,
        loop: bool = False,
    ) -> dict[str, Any]:
        """Render/export the current project to an audio file in-process.

        Stops live playback, renders the song on LMMS's worker thread, restores live audio,
        and returns output path, format, sample_rate, and file size in bytes.

        Args:
            output_path: Destination audio file path (e.g. "/tmp/beat.wav").
            format: Optional "wav" | "flac" | "ogg" | "mp3" (inferred from extension if omitted).
            sample_rate: Optional 44100 | 48000 | 88200 | 96000 | 176400 | 192000 (default 44100).
            bitrate: Optional 64..320 kbps for ogg/mp3 (default 160).
            bit_depth: Optional 16 | 24 | 32 (32 = float; default 16).
            loop: If True, exports as a seamless loop (default False).
        """
        params = _drop_none(
            {
                "output_path": output_path,
                "format": format,
                "sample_rate": sample_rate,
                "bitrate": bitrate,
                "bit_depth": bit_depth,
                "loop": loop,
            }
        )
        return _call("project.render", params, call_timeout=max(timeout, RENDER_TIMEOUT))

    # ------------------------------------------------------------------
    # 3.4 Tracks
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_track_list(
        container: Literal["all", "song", "pattern"] = "all",
    ) -> dict[str, Any]:
        """List tracks in the Song Editor, Pattern Editor (PatternStore), or both.

        Returns stable track `id` values along with container, type, name, mute/solo,
        instrument plugin name, volume (0..200), panning (-100..100), base_note, and mixer_channel.
        """
        return _call("track.list", {"container": container})

    @mcp.tool()
    def lmms_track_create_instrument(
        instrument: str,
        container: Literal["song", "pattern"] = "song",
        name: str | None = None,
        sample_path: str | None = None,
        volume: float | None = None,
        panning: float | None = None,
        base_note: int | str | None = None,
        mixer_channel: int | None = None,
    ) -> dict[str, Any]:
        """Create a new InstrumentTrack and load an instrument plugin.

        Args:
            instrument: Plugin descriptor name, e.g. "audiofileprocessor", "tripleoscillator",
                "kicker", "lb302", "sf2player", "monstro", "organic", "bitinvader", "watsyn".
                Use lmms_assets_list_instruments to see all installed plugins.
            container: "song" (Song Editor, default) or "pattern" (Pattern Editor / Beat+Bassline).
            name: Optional custom track name (preserved even if sample_path is loaded).
            sample_path: Optional sample/soundfont path (absolute or factory-relative like
                "drums/kick01.ogg" or "drumsynth/tr808/kick01.ds").
            volume: Optional track volume 0..200 (default 100).
            panning: Optional panning -100..100 (default 0).
            base_note: Optional MIDI key 0..127 or note name (e.g. "A4" / 69).
                AudioFileProcessor defaults to 69 (A4 = 1.0x original sample pitch).
            mixer_channel: Optional 0-based mixer channel index (0 = Master).
        """
        parsed_base = _parse_key_or_tool_error(base_note)
        params = _drop_none(
            {
                "container": container,
                "instrument": instrument,
                "name": name,
                "sample_path": sample_path,
                "volume": volume,
                "panning": panning,
                "base_note": parsed_base,
                "mixer_channel": mixer_channel,
            }
        )
        return _call("track.create_instrument", params)

    @mcp.tool()
    def lmms_track_update(
        track_id: int,
        name: str | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        volume: float | None = None,
        panning: float | None = None,
        pitch: float | None = None,
        base_note: int | str | None = None,
        mixer_channel: int | None = None,
    ) -> dict[str, Any]:
        """Update properties on an existing track.

        Args:
            track_id: Stable track ID from lmms_track_list / lmms_track_create_instrument.
            name: Optional new track name.
            muted: Optional mute state.
            solo: Optional solo state.
            volume: Optional InstrumentTrack volume 0..200.
            panning: Optional InstrumentTrack panning -100..100.
            pitch: Optional InstrumentTrack pitch offset (cents).
            base_note: Optional MIDI key 0..127 or note name (e.g. "A4" or 69).
            mixer_channel: Optional 0-based mixer channel index (0 = Master).
        """
        parsed_base = _parse_key_or_tool_error(base_note)
        params = _drop_none(
            {
                "track_id": track_id,
                "name": name,
                "muted": muted,
                "solo": solo,
                "volume": volume,
                "panning": panning,
                "pitch": pitch,
                "base_note": parsed_base,
                "mixer_channel": mixer_channel,
            }
        )
        return _call("track.update", params)

    @mcp.tool()
    def lmms_track_delete(track_id: int) -> dict[str, Any]:
        """Delete a track safely from its container (Song Editor or PatternStore)."""
        return _call("track.delete", {"track_id": track_id})

    @mcp.tool()
    def lmms_track_load_preset(
        track_id: int,
        path: str,
        bank: int | None = None,
        patch: int | None = None,
        preserve_name: bool = False,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Load a factory/user preset (.xpf, .xiz) or SoundFont (.sf2/.sf3) onto an InstrumentTrack.

        Supports:
          - `.xpf` / `.xml`: replaces the track's instrument via LMMS InstrumentTrackSettings while
            preserving mute, solo, and mixer channel routing.
          - `.sf2` / `.sf3`: ensures `sf2player` is loaded, loads the SoundFont, and optionally
            selects `bank` (0..999) and `patch` (0..127).
          - `.xiz`: ensures `zynaddsubfx` is loaded and loads the ZynAddSubFX preset.

        Use `lmms_assets_list_presets` to discover available factory, user, and system presets/SoundFonts.

        Args:
            track_id: Target InstrumentTrack ID.
            path: Absolute path or relative path inside factory/user preset or SF2 directories
                (e.g. "TripleOscillator/DirtyReece.xpf").
            bank: Optional SoundFont bank number 0..999 (for .sf2/.sf3).
            patch: Optional SoundFont patch/program number 0..127 (for .sf2/.sf3).
            preserve_name: If True, restores the previous track name after loading (default False).
            name: Optional explicit custom track name applied after load (overrides preserve_name).
        """
        params = _drop_none(
            {
                "track_id": track_id,
                "path": path,
                "bank": bank,
                "patch": patch,
                "preserve_name": preserve_name,
                "name": name,
            }
        )
        return _call("track.load_preset", params)

    # ------------------------------------------------------------------
    # 3.5 Instrument Parameters
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_instrument_get_params(track_id: int) -> dict[str, Any]:
        """Inspect all automatable parameters and loaded sample_path of an instrument track.

        Returns each parameter's id, name, full_name, type (float/int/bool/combobox),
        current value, min, max, step, init, and options (for comboboxes).
        """
        return _call("instrument.get_params", {"track_id": track_id})

    @mcp.tool()
    def lmms_instrument_set_params(
        track_id: int,
        params: dict[str, float | int | bool | str] | None = None,
        sample_path: str | None = None,
        preserve_name: bool = True,
    ) -> dict[str, Any]:
        """Modify instrument parameters and/or load a sample/soundfont file.

        Args:
            track_id: Target InstrumentTrack ID.
            params: Map of parameter name (case-insensitive match on `name` or `full_name`,
                or stringified model `id` from lmms_instrument_get_params) to numeric/bool/option value.
            sample_path: Optional file path to load via Plugin::loadFile() (e.g. .ogg/.wav/.ds/.sf2).
            preserve_name: Keep existing track name after loadFile() (default True).
        """
        rpc_params = _drop_none(
            {
                "track_id": track_id,
                "sample_path": sample_path,
                "preserve_name": preserve_name,
                "params": params,
            }
        )
        return _call("instrument.set_params", rpc_params)

    @mcp.tool()
    def lmms_instrument_get_sound_shaping(track_id: int) -> dict[str, Any]:
        """Inspect per-track Sound Shaping: filter, ADSR envelopes, and LFOs (volume, cutoff, resonance).

        Returns the track's filter state (`enabled`, `type`, `type_name`, `available_types`, `cutoff`,
        `resonance`) plus `volume`, `cutoff`, and `resonance` envelope/LFO blocks and their `used` flags.

        Args:
            track_id: Target InstrumentTrack ID.
        """
        return _call("instrument.get_sound_shaping", {"track_id": track_id})

    @mcp.tool()
    def lmms_instrument_set_sound_shaping(
        track_id: int,
        filter: dict[str, Any] | None = None,
        volume: dict[str, Any] | None = None,
        cutoff: dict[str, Any] | None = None,
        resonance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update per-track Sound Shaping: filter, ADSR envelopes, and/or LFOs (partial update).

        CRITICAL LMMS BEHAVIOR:
        In LMMS, an envelope/LFO target (`volume`, `cutoff`, or `resonance`) is inactive (`used=False`)
        whenever BOTH `envelope.amount == 0` AND `lfo.amount == 0`. To make ADSR settings take audible
        effect, you MUST set a non-zero `envelope.amount` (typically `1.0`).

        Args:
            track_id: Target InstrumentTrack ID.
            filter: Optional dict with any of:
                - `enabled`: bool
                - `type`: int 0..21 or case-insensitive filter name (e.g. "low-pass", "hi-pass", "moog")
                - `cutoff`: float 1.0..14000.0 (Hz)
                - `resonance`: float 0.01..10.0 (Q)
            volume: Optional dict with `envelope` and/or `lfo`:
                - `envelope`: `predelay` (0..2), `attack` (0..2), `hold` (0..2), `decay` (0..2),
                  `sustain` (0..1), `release` (0..2), `amount` (-1..1; set non-zero e.g. 1.0 to enable!)
                - `lfo`: `predelay` (0..1), `attack` (0..1), `speed` (0.001..1), `amount` (-1..1),
                  `wave` (0..5 or "sine"|"triangle"|"saw"|"square"|"user"|"random"),
                  `x100` (bool), `modulate_env_amount` (bool)
            cutoff: Optional dict with the same `envelope` / `lfo` schema (modulates filter cutoff).
            resonance: Optional dict with the same `envelope` / `lfo` schema (modulates filter resonance).
        """
        params = _drop_none(
            {
                "track_id": track_id,
                "filter": filter,
                "volume": volume,
                "cutoff": cutoff,
                "resonance": resonance,
            }
        )
        return _call("instrument.set_sound_shaping", params)

    # ------------------------------------------------------------------
    # 3.6 Clips & Notes
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_clip_list(
        track_id: int | None = None,
        container: Literal["all", "song", "pattern"] = "all",
    ) -> dict[str, Any]:
        """List clips on a specific track, or across all tracks in a container.

        Returns clip IDs, start_ticks, length_ticks, clip_type ("midi" | "pattern" | ...),
        and note_count for MIDI clips.
        """
        params = _drop_none({"track_id": track_id, "container": container})
        return _call("clip.list", params)

    @mcp.tool()
    def lmms_clip_create(
        track_id: int,
        start_ticks: int | None = None,
        start_bar: int | None = None,
        length_ticks: int | None = None,
        length_bars: int | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Create a clip on a Song Editor InstrumentTrack (MidiClip) or PatternTrack (PatternClip).

        Note: In 4/4 time, 1 bar = 192 ticks. Prefer `start_bar` / `length_bars` for bar-aligned
        placement or `start_ticks` / `length_ticks` for exact tick placement.
        On a PatternTrack, creating a clip with length_bars=4 repeats that pattern across 4 bars.
        (Cannot be called on PatternStore tracks; use lmms_pattern_create / lmms_pattern_set_steps.)
        """
        params = _drop_none(
            {
                "track_id": track_id,
                "start_ticks": start_ticks,
                "start_bar": start_bar,
                "length_ticks": length_ticks,
                "length_bars": length_bars,
                "name": name,
            }
        )
        return _call("clip.create", params)

    @mcp.tool()
    def lmms_clip_get_notes(clip_id: int) -> dict[str, Any]:
        """Read all notes inside a MidiClip (sorted by tick position)."""
        return _call("clip.get_notes", {"clip_id": clip_id})

    @mcp.tool()
    def lmms_clip_set_notes(
        clip_id: int,
        notes: list[dict[str, Any]],
        replace: bool = True,
    ) -> dict[str, Any]:
        """Write notes to a MidiClip (works on both Song Editor and Pattern Editor MidiClips).

        LMMS tick timing (4/4): 1 bar = 192 ticks, quarter = 48, eighth = 24, 16th step = 12.

        Each note dict supports:
          - `key` (required): MIDI int 0..127 OR note name string like "C4" (60), "A4" (69), "F#3" (54), "Bb2" (46).
            For AudioFileProcessor drum samples, "A4" / 69 plays at original pitch.
          - `pos`: tick offset relative to clip start (>= 0).
            Ergonomic shorthands when `pos` is omitted: `step` (16th-note index -> step*12)
            or `beat` (quarter-note offset -> beat*48).
          - `length`: duration in ticks (> 0; defaults to 48 for regular notes, 12 for step notes).
          - `volume`: optional 0..200 (default 100).
          - `panning`: optional -100..100 (default 0).
          - `type`: optional "regular" (default) | "step".

        Args:
            clip_id: Target MidiClip ID.
            notes: List of note dictionaries.
            replace: If True (default), clears existing notes in the clip first; if False, appends.
        """
        try:
            normalized_notes = [normalize_note(note) for note in notes]
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return _call(
            "clip.set_notes",
            {"clip_id": clip_id, "replace": replace, "notes": normalized_notes},
        )

    @mcp.tool()
    def lmms_clip_delete(clip_id: int) -> dict[str, Any]:
        """Delete a clip from a Song Editor track.

        (PatternStore cell clips cannot be deleted directly; clear them via lmms_clip_set_notes with notes=[].)
        """
        return _call("clip.delete", {"clip_id": clip_id})

    # ------------------------------------------------------------------
    # 3.7 Patterns (Beat+Bassline Sequencer)
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_pattern_list() -> dict[str, Any]:
        """List all Beat+Bassline patterns, their Song PatternTrack IDs, and timeline placements."""
        return _call("pattern.list")

    @mcp.tool()
    def lmms_pattern_create(
        name: str | None = None,
        select: bool = True,
        place_at_bar: int | None = None,
        length_bars: int | None = None,
    ) -> dict[str, Any]:
        """Create a new Beat+Bassline pattern and optionally place it on the Song timeline.

        Args:
            name: Optional pattern name (e.g. "Main Groove").
            select: If True (default), switches current_pattern to the new pattern.
            place_at_bar: Optional 0-based bar index to immediately place a PatternClip in the Song Editor.
            length_bars: Optional placement length in bars when place_at_bar is given (default 1).
        """
        params = _drop_none(
            {
                "name": name,
                "select": select,
                "place_at_bar": place_at_bar,
                "length_bars": length_bars,
            }
        )
        return _call("pattern.create", params)

    @mcp.tool()
    def lmms_pattern_set_steps(
        track_id: int,
        steps: str | list[int] | list[dict[str, Any]],
        pattern_index: int | None = None,
        step_count: int | None = None,
        clear: bool = True,
        key: int | str | None = None,
        volume: int | None = None,
        panning: int | None = None,
    ) -> dict[str, Any]:
        """Program the 16th-note step sequencer for an InstrumentTrack inside PatternStore.

        Each step is 12 ticks (16 steps = 1 bar = 192 ticks in 4/4).
        AudioFileProcessor drum samples default to key=69 ("A4", original 1.0x pitch).

        Args:
            track_id: InstrumentTrack ID in container="pattern".
            steps: Accepts ANY of 3 formats:
                1) Step string: "x---x---x---x---" or "x... x... | x... x..."
                   ('x'/'X'/'1' = active, '.'/'-'/'0' = rest; spaces & '|' barlines ignored).
                2) List of 0-based step indices: [0, 4, 8, 12].
                3) List of per-step dicts: [{"step": 0, "volume": 120, "key": "A4", "panning": 0}].
            pattern_index: Optional 0-based pattern index (defaults to LMMS's current pattern).
            step_count: Optional total step count (e.g. 16 or 32; auto-sized if omitted).
            clear: If True (default), clears existing notes in this pattern cell first.
            key: Optional default MIDI key (0..127) or note name (e.g. "A4" / 69, "C4" / 60).
            volume: Optional default step volume 0..200 (default 100).
            panning: Optional default step panning -100..100 (default 0).
        """
        try:
            normalized_steps = normalize_steps(steps)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        parsed_key = _parse_key_or_tool_error(key)
        params = _drop_none(
            {
                "track_id": track_id,
                "pattern_index": pattern_index,
                "steps": normalized_steps,
                "step_count": step_count,
                "clear": clear,
                "key": parsed_key,
                "volume": volume,
                "panning": panning,
            }
        )
        return _call("pattern.set_steps", params)

    # ------------------------------------------------------------------
    # 3.8 Mixer & Effects
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_mixer_list() -> dict[str, Any]:
        """List all mixer channels (0 = Master, 1..N-1 = insert channels), sends/receives, and effect chains.

        Each channel includes `fx_enabled`, `sends`, `receives`, and DSP-ordered `effects` metadata
        (`enabled`, `bypass`, `wet`, `auto_quit_ms`, `auto_quit_enabled`, `param_count`).
        Note: Mixer channel volume is 0.0..2.0 (1.0 = 100% / 0 dB), unlike track volume (0..200).
        """
        return _call("mixer.list")

    @mcp.tool()
    def lmms_mixer_create_channel(
        name: str | None = None,
        volume: float | None = None,
    ) -> dict[str, Any]:
        """Create a new mixer insert channel (synchronized with the LMMS Mixer GUI).

        Args:
            name: Optional channel name (e.g. "Drums", "Bass").
            volume: Optional initial volume 0.0..2.0 (default 1.0).
        """
        params = _drop_none({"name": name, "volume": volume})
        return _call("mixer.create_channel", params)

    @mcp.tool()
    def lmms_mixer_set_channel(
        channel: int,
        auto_create: bool = False,
        name: str | None = None,
        volume: float | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
    ) -> dict[str, Any]:
        """Modify a mixer channel's name, volume, mute, or solo state.

        Args:
            channel: 0-based channel index (0 = Master, 1..N-1 = insert channels).
            auto_create: If True and channel >= numChannels, creates channels up to `channel` first.
            name: Optional channel name.
            volume: Optional channel volume 0.0..2.0 (1.0 = 100% / 0 dB).
            muted: Optional mute flag.
            solo: Optional solo flag.
        """
        params = _drop_none(
            {
                "channel": channel,
                "auto_create": auto_create,
                "name": name,
                "volume": volume,
                "muted": muted,
                "solo": solo,
            }
        )
        return _call("mixer.set_channel", params)

    @mcp.tool()
    def lmms_mixer_add_effect(
        channel: int,
        effect: str,
        subplugin: str | None = None,
        wet: float | None = None,
        enabled: bool | None = None,
        params: dict[str, float | int | bool | str] | None = None,
    ) -> dict[str, Any]:
        """Append an audio effect to a mixer channel's effect chain.

        Args:
            channel: Target mixer channel index (0 = Master, 1..N-1 = insert).
            effect: Native effect name (e.g. "reverbsc", "delay", "eq", "compressor",
                "bassbooster", "bitcrush", "flanger", "dualfilter", "waveshaper", "lomm")
                or sub-plugin wrapper/display name. Use lmms_assets_list_effects to discover effects.
            subplugin: Optional sub-plugin name for LADSPA/LV2 wrappers.
            wet: Optional wet/dry mix (-1.0..1.0; default plugin default 1.0).
            enabled: Optional initial enabled state (default True).
            params: Optional map of effect control AutomatableModel names -> values.
        """
        rpc_params = _drop_none(
            {
                "channel": channel,
                "effect": effect,
                "subplugin": subplugin,
                "wet": wet,
                "enabled": enabled,
                "params": params,
            }
        )
        return _call("mixer.add_effect", rpc_params)

    @mcp.tool()
    def lmms_mixer_get_effects(
        channel: int,
        effect_index: int | None = None,
    ) -> dict[str, Any]:
        """Inspect effects and their automatable control parameters on a mixer channel.

        Args:
            channel: Target mixer channel index (0 = Master, 1..N-1 = insert).
            effect_index: Optional 0-based effect slot index to inspect only one effect.
        """
        params = _drop_none({"channel": channel, "effect_index": effect_index})
        return _call("mixer.get_effects", params)

    @mcp.tool()
    def lmms_mixer_set_effect_params(
        channel: int,
        effect_index: int,
        enabled: bool | None = None,
        bypass: bool | None = None,
        wet: float | None = None,
        auto_quit: float | None = None,
        params: dict[str, float | int | bool | str] | None = None,
    ) -> dict[str, Any]:
        """Modify an existing mixer effect's state, wet/dry mix, auto-quit decay, and control params.

        Args:
            channel: Target mixer channel index (0 = Master, 1..N-1 = insert).
            effect_index: 0-based effect index in the channel's effect chain.
            enabled: Optional enabled state (True = active, False = bypassed).
            bypass: Optional bypass state (inverse of enabled; do not pass conflicting values).
            wet: Optional wet/dry mix (-1.0..1.0).
            auto_quit: Optional auto-quit decay time in milliseconds (1.0..8000.0).
            params: Optional map of effect control names/IDs -> numeric/bool/combobox values
                (discovered via `lmms_mixer_get_effects`).
        """
        rpc_params = _drop_none(
            {
                "channel": channel,
                "effect_index": effect_index,
                "enabled": enabled,
                "bypass": bypass,
                "wet": wet,
                "auto_quit": auto_quit,
                "params": params,
            }
        )
        return _call("mixer.set_effect_params", rpc_params)

    @mcp.tool()
    def lmms_mixer_remove_effect(
        channel: int,
        effect_index: int,
    ) -> dict[str, Any]:
        """Remove an audio effect from a mixer channel's effect chain by index.

        Args:
            channel: Target mixer channel index (0 = Master, 1..N-1 = insert).
            effect_index: 0-based index of the effect to remove.
        """
        return _call(
            "mixer.remove_effect",
            {"channel": channel, "effect_index": effect_index},
        )

    @mcp.tool()
    def lmms_mixer_set_send(
        from_channel: int,
        to_channel: int,
        amount: float = 1.0,
    ) -> dict[str, Any]:
        """Create or update a mixer send route from one insert channel to another channel.

        Note: Master (channel 0) cannot send to other channels, self-sends are disallowed,
        and routing cycles are rejected. Insert channels start with a default send to Master (0).

        Args:
            from_channel: Source insert channel index (>= 1).
            to_channel: Destination channel index (0 = Master or another insert channel).
            amount: Send gain amount 0.0..1.0 (default 1.0).
        """
        return _call(
            "mixer.set_send",
            {
                "from_channel": from_channel,
                "to_channel": to_channel,
                "amount": amount,
            },
        )

    @mcp.tool()
    def lmms_mixer_remove_send(
        from_channel: int,
        to_channel: int,
    ) -> dict[str, Any]:
        """Remove an existing mixer send route between two channels.

        Args:
            from_channel: Source insert channel index (>= 1).
            to_channel: Destination channel index.
        """
        return _call(
            "mixer.remove_send",
            {"from_channel": from_channel, "to_channel": to_channel},
        )

    # ------------------------------------------------------------------
    # 3.9 Asset Discovery
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_assets_list_samples(
        category: str | None = None,
        query: str | None = None,
        source: Literal["all", "factory", "user"] = "all",
        limit: int = 100,
    ) -> dict[str, Any]:
        """List built-in factory samples and user samples available to AudioFileProcessor.

        Args:
            category: Optional category filter (e.g. "drums", "drumsynth/tr808", "drumsynth/tr909",
                "basses", "beats", "instruments").
            query: Optional case-insensitive filename substring (e.g. "kick", "snare", "hihat", "808").
            source: "all" (default) | "factory" | "user".
            limit: Maximum number of results (default 100, max 500).
        """
        params = _drop_none(
            {
                "category": category,
                "query": query,
                "source": source,
                "limit": limit,
            }
        )
        return _call("assets.list_samples", params)

    @mcp.tool()
    def lmms_assets_list_instruments() -> dict[str, Any]:
        """List all discovered LMMS instrument plugins and their supported file extensions."""
        return _call("assets.list_instruments")

    @mcp.tool()
    def lmms_assets_list_effects(
        query: str | None = None,
        native_only: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List discovered LMMS audio effect plugins.

        Args:
            query: Optional case-insensitive filter on plugin/display name.
            native_only: If True (default), returns compact native LMMS effects only;
                set False to also include LADSPA/LV2 sub-plugins.
            limit: Maximum number of results (default 100, max 500).
        """
        params = _drop_none(
            {
                "query": query,
                "native_only": native_only,
                "limit": limit,
            }
        )
        return _call("assets.list_effects", params)

    @mcp.tool()
    def lmms_assets_list_presets(
        search: str | None = None,
        category: str | None = None,
        kind: Literal["all", "xpf", "xiz", "sf2"] = "all",
        source: Literal["all", "factory", "user", "system"] = "all",
        limit: int = 100,
    ) -> dict[str, Any]:
        """List factory, user, and system presets (.xpf, .xiz) and SoundFonts (.sf2/.sf3).

        Args:
            search: Optional case-insensitive substring match on filename, relative path, or category.
            category: Optional case-insensitive prefix/substring match on category/relative path
                (e.g. "TripleOscillator", "ZynAddSubFX/Bass").
            kind: "all" (default) | "xpf" | "xiz" | "sf2" ("sf2" matches both .sf2 and .sf3).
            source: "all" (default) | "factory" | "user" | "system".
            limit: Maximum number of results (default 100, max 500).
        """
        params = _drop_none(
            {
                "search": search,
                "category": category,
                "kind": kind,
                "source": source,
                "limit": limit,
            }
        )
        return _call("assets.list_presets", params)

    # ------------------------------------------------------------------
    # 3.10 Audio Mix Analysis (Local Pure-Python DSP)
    # ------------------------------------------------------------------

    @mcp.tool()
    def lmms_analyze_audio(path: str) -> dict[str, Any]:
        """Analyze a rendered WAV audio file for loudness, dynamics, stereo image, and 6-band spectral balance.

        Runs locally in pure Python (no LMMS IPC connection required). Supports 8/16/24/32-bit PCM
        and 32/64-bit IEEE float WAVs (mono or stereo).

        Returns metadata (`sample_rate`, `channels`, `duration_seconds`, `is_silent`), loudness &
        dynamics (`peak_dbfs`, `true_peak_approx_dbfs`, `rms_dbfs`, `integrated_lufs`,
        `crest_factor_db`, `clipped_samples`, `clipped_ratio`), `stereo` (`lr_balance_db`,
        `stereo_correlation`, `mid_side_ratio_db`, or null for mono), 6-band `spectral_balance`
        (`sub`, `bass`, `low_mid`, `mid`, `high_mid`, `high`), actionable `warnings`, and `summary`.

        Args:
            path: Path to the WAV file on disk.
        """
        try:
            return analyze_wav(path)
        except (FileNotFoundError, AudioAnalysisError, OSError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def lmms_render_and_analyze(
        output_path: str | None = None,
        sample_rate: int | None = None,
        bit_depth: int | None = None,
        loop: bool = False,
        cleanup: bool | None = None,
    ) -> dict[str, Any]:
        """Render the current LMMS project to WAV and immediately analyze its mix metrics.

        Convenience tool that combines `lmms_project_render` (in uncompressed WAV format) and
        `lmms_analyze_audio` in a single step so you can inspect loudness (LUFS/RMS/peak),
        clipping, stereo correlation, 6-band EQ balance, and mix warnings right after editing.

        Args:
            output_path: Optional destination `.wav` path. If omitted, renders to a temporary WAV
                file and deletes it automatically after analysis (unless `cleanup=False`).
            sample_rate: Optional 44100 | 48000 | 88200 | 96000 | 176400 | 192000 (default 44100).
            bit_depth: Optional 16 | 24 | 32 (32 = IEEE float; default 16).
            loop: If True, exports as a seamless loop (default False).
            cleanup: Whether to delete the WAV file after analysis. Defaults to True when
                `output_path` is omitted, and False when an explicit `output_path` is supplied.
        """
        is_temp = output_path is None
        should_cleanup = is_temp if cleanup is None else cleanup

        if output_path is not None:
            target_path = Path(output_path)
            if target_path.suffix and target_path.suffix.lower() != ".wav":
                raise ToolError(
                    f"lmms_render_and_analyze requires a '.wav' output_path, got '{output_path}'."
                )
            render_path_str = str(target_path)
        else:
            with tempfile.NamedTemporaryFile(
                prefix="lmms-analyze-", suffix=".wav", delete=False
            ) as tmp:
                render_path_str = tmp.name

        cleaned_up = False
        try:
            render_params = _drop_none(
                {
                    "output_path": render_path_str,
                    "format": "wav",
                    "sample_rate": sample_rate,
                    "bit_depth": bit_depth,
                    "loop": loop,
                }
            )
            render_result = _call(
                "project.render",
                render_params,
                call_timeout=max(timeout, RENDER_TIMEOUT),
            )
            rendered_file = str(render_result.get("output_path") or render_path_str)
            try:
                analysis_result = analyze_wav(rendered_file)
            except (FileNotFoundError, AudioAnalysisError, OSError, ValueError) as exc:
                raise ToolError(f"Rendered audio analysis failed: {exc}") from exc
        finally:
            if should_cleanup:
                p = Path(render_path_str)
                if p.exists():
                    try:
                        p.unlink()
                        cleaned_up = True
                    except OSError:
                        pass

        return {
            "render": render_result,
            "analysis": analysis_result,
            "cleaned_up": cleaned_up,
        }

    return mcp


def main(argv: list[str] | None = None) -> None:
    """Entrypoint for the `lmms-mcp` stdio MCP server."""
    parser = argparse.ArgumentParser(
        prog="lmms-mcp",
        description="MCP stdio server bridging AI agents to a live LMMS GUI instance over Unix IPC.",
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Explicit path to LMMS IPC Unix socket (overrides LMMS_IPC_SOCKET and default discovery).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Default per-RPC timeout in seconds (default: {DEFAULT_TIMEOUT:g}).",
    )
    args = parser.parse_args(argv)
    mcp = create_server(socket_path=args.socket, timeout=args.timeout)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
