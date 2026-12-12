"""Music theory, MIDI pitch, step-sequencer, and LMMS tick helpers.

LMMS 1.3-alpha conventions (docs/ipc-protocol.md §2.2):
- DefaultTicksPerBar = 192 (4/4 time)
- Quarter note (1 beat) = 48 ticks
- Eighth note = 24 ticks
- Sixteenth note (1 step) = 12 ticks (16 steps per bar)
- Standard MIDI note numbers 0..127: C4 = 60, A4 = 69 (440 Hz)
- AudioFileProcessor default base_note = 69 (A4 = original 1.0x sample pitch)
"""

from __future__ import annotations

import re
from typing import Any

TICKS_PER_BAR = 192
TICKS_PER_BEAT = 48
TICKS_PER_EIGHTH = 24
TICKS_PER_STEP = 12
DEFAULT_MIDDLE_C = 60
DEFAULT_BASE_KEY = 69

_NOTE_OFFSETS: dict[str, int] = {
    "C": 0,
    "D": 2,
    "E": 4,
    "F": 5,
    "G": 7,
    "A": 9,
    "B": 11,
}

_SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")

_NOTE_RE = re.compile(r"^\s*([A-Ga-g])\s*(##|bb|[#♯b♭s])?\s*(-?\d+)\s*$")
_VALID_STEP_CHARS = frozenset("xX1.-0")


def parse_note_key(key: int | str) -> int:
    """Convert a MIDI note number (0..127) or scientific pitch name to a MIDI int.

    Examples:
        60      -> 60
        "60"    -> 60
        "C4"    -> 60
        "A4"    -> 69
        "F#3"   -> 54
        "Bb2"   -> 46
        "C-1"   -> 0
        "G9"    -> 127
    """
    if isinstance(key, bool):
        raise ValueError(f"Invalid MIDI note key: {key!r} (bool is not a valid note)")

    if isinstance(key, int):
        if not (0 <= key <= 127):
            raise ValueError(f"MIDI note key out of range 0..127: {key}")
        return key

    if not isinstance(key, str):
        raise ValueError(f"MIDI note key must be an int or note name string, got {type(key).__name__}")

    stripped = key.strip()
    if not stripped:
        raise ValueError("MIDI note key cannot be empty")

    # Allow stringified integers such as "60"
    if re.fullmatch(r"-?\d+", stripped):
        midi = int(stripped)
        if not (0 <= midi <= 127):
            raise ValueError(f"MIDI note key out of range 0..127: {midi}")
        return midi

    match = _NOTE_RE.match(stripped)
    if not match:
        raise ValueError(
            f"Invalid note name {key!r}. Expected MIDI int 0..127 or note name like 'C4', 'F#3', 'Bb2', 'A4'."
        )

    letter = match.group(1).upper()
    accidental = match.group(2) or ""
    octave = int(match.group(3))

    acc_offset = 0
    if accidental in ("#", "♯", "s"):
        acc_offset = 1
    elif accidental in ("b", "♭"):
        acc_offset = -1
    elif accidental == "##":
        acc_offset = 2
    elif accidental == "bb":
        acc_offset = -2

    midi = (octave + 1) * 12 + _NOTE_OFFSETS[letter] + acc_offset
    if not (0 <= midi <= 127):
        raise ValueError(
            f"Note {key!r} resolves to MIDI {midi}, which is outside the valid range 0..127."
        )
    return midi


def midi_to_note_name(key: int, *, prefer_flats: bool = False) -> str:
    """Convert a MIDI note number (0..127) to scientific pitch notation (C4 = 60)."""
    if isinstance(key, bool) or not isinstance(key, int) or not (0 <= key <= 127):
        raise ValueError(f"MIDI note key must be an int in 0..127, got {key!r}")
    octave = (key // 12) - 1
    names = _FLAT_NAMES if prefer_flats else _SHARP_NAMES
    return f"{names[key % 12]}{octave}"


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"'{field}' must be an integer, got {value!r}")
    return value


def normalize_note(note: dict[str, Any]) -> dict[str, Any]:
    """Normalize a user/LLM note dict into the exact JSON-RPC `clip.set_notes` schema.

    Supports:
      - `key`: MIDI int (0..127) OR note name ("C4", "F#3", "Bb2", "A4")
      - `pos`: tick offset >= 0 (if omitted, `step` -> step * 12 or `beat` -> beat * 48)
      - `length`: duration in ticks > 0 (defaults to 12 for type="step", else 48)
      - optional `volume` (0..200), `panning` (-100..100), `type` ("regular" | "step")
    """
    if not isinstance(note, dict):
        raise ValueError(f"Each note must be a dict, got {type(note).__name__}")

    if "key" not in note:
        raise ValueError("Note is missing required field 'key'")
    midi_key = parse_note_key(note["key"])

    note_type = note.get("type")
    if note_type is not None and note_type not in ("regular", "step"):
        raise ValueError(f"Note 'type' must be 'regular' or 'step', got {note_type!r}")

    if "pos" in note and note["pos"] is not None:
        pos = _require_int(note["pos"], "pos")
    elif "step" in note and note["step"] is not None:
        pos = _require_int(note["step"], "step") * TICKS_PER_STEP
    elif "beat" in note and note["beat"] is not None:
        beat_val = note["beat"]
        if isinstance(beat_val, bool) or not isinstance(beat_val, (int, float)):
            raise ValueError(f"'beat' must be a number, got {beat_val!r}")
        pos = int(round(beat_val * TICKS_PER_BEAT))
    else:
        raise ValueError("Note must specify 'pos' (ticks), 'step' (16th-note index), or 'beat'")

    if pos < 0:
        raise ValueError(f"Note 'pos' must be >= 0 ticks, got {pos}")

    if "length" in note and note["length"] is not None:
        length = _require_int(note["length"], "length")
    else:
        length = TICKS_PER_STEP if note_type == "step" else TICKS_PER_BEAT

    if length <= 0:
        raise ValueError(f"Note 'length' must be > 0 ticks, got {length}")

    out: dict[str, Any] = {
        "pos": pos,
        "length": length,
        "key": midi_key,
    }

    if "volume" in note and note["volume"] is not None:
        volume = _require_int(note["volume"], "volume")
        if not (0 <= volume <= 200):
            raise ValueError(f"Note 'volume' must be in 0..200, got {volume}")
        out["volume"] = volume

    if "panning" in note and note["panning"] is not None:
        panning = _require_int(note["panning"], "panning")
        if not (-100 <= panning <= 100):
            raise ValueError(f"Note 'panning' must be in -100..100, got {panning}")
        out["panning"] = panning

    if note_type is not None:
        out["type"] = note_type

    return out


def normalize_steps(
    steps: str | list[int | dict[str, Any]],
) -> str | list[int] | list[dict[str, Any]]:
    """Validate and normalize step inputs for `pattern.set_steps`.

    Accepts all 3 formats documented in docs/ipc-protocol.md §3.7:
      1. Step string: `"x---x---x---x---"` or `"x... x... | x... x..."`
         (spaces and `|` bar separators are stripped; valid chars: x, X, 1, ., -, 0)
      2. List of 0-based step ints: `[0, 4, 8, 12]`
      3. List of step objects: `[{"step": 0, "volume": 120, "key": "A4", "panning": 0}]`
         (note names in `"key"` are automatically converted to MIDI ints)
    """
    if isinstance(steps, str):
        cleaned = re.sub(r"[\s|]+", "", steps)
        invalid = sorted({ch for ch in cleaned if ch not in _VALID_STEP_CHARS})
        if invalid:
            raise ValueError(
                f"Invalid step pattern character(s): {invalid}. "
                "Use 'x'/'X'/'1' for active steps, '.'/'-'/'0' for rests (spaces and '|' allowed)."
            )
        return cleaned

    if not isinstance(steps, list):
        raise ValueError(
            "steps must be a step string (e.g. 'x---x---x---x---'), a list of step ints, "
            "or a list of step dicts."
        )

    if not steps:
        return []

    if all(isinstance(item, int) and not isinstance(item, bool) for item in steps):
        out_ints: list[int] = []
        for idx in steps:
            assert isinstance(idx, int)
            if idx < 0:
                raise ValueError(f"Step index must be >= 0, got {idx}")
            out_ints.append(idx)
        return out_ints

    if all(isinstance(item, dict) for item in steps):
        out_objs: list[dict[str, Any]] = []
        for item in steps:
            assert isinstance(item, dict)
            if "step" not in item:
                raise ValueError("Each step object must include 'step' (0-based int index)")
            step_idx = _require_int(item["step"], "step")
            if step_idx < 0:
                raise ValueError(f"Step index must be >= 0, got {step_idx}")
            obj: dict[str, Any] = {"step": step_idx}
            if "key" in item and item["key"] is not None:
                obj["key"] = parse_note_key(item["key"])
            if "volume" in item and item["volume"] is not None:
                vol = _require_int(item["volume"], "volume")
                if not (0 <= vol <= 200):
                    raise ValueError(f"Step 'volume' must be in 0..200, got {vol}")
                obj["volume"] = vol
            if "panning" in item and item["panning"] is not None:
                pan = _require_int(item["panning"], "panning")
                if not (-100 <= pan <= 100):
                    raise ValueError(f"Step 'panning' must be in -100..100, got {pan}")
                obj["panning"] = pan
            out_objs.append(obj)
        return out_objs

    raise ValueError(
        "Mixed or invalid elements in steps list: use all ints (e.g. [0, 4, 8, 12]) "
        "or all dicts (e.g. [{'step': 0, 'volume': 120}])."
    )
