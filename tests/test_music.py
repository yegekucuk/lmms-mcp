"""Tests for MIDI pitch, note normalization, and step-pattern helpers."""

from __future__ import annotations

import pytest

from lmms_mcp.music import (
    DEFAULT_BASE_KEY,
    DEFAULT_MIDDLE_C,
    TICKS_PER_BAR,
    TICKS_PER_BEAT,
    TICKS_PER_STEP,
    midi_to_note_name,
    normalize_note,
    normalize_steps,
    parse_note_key,
)


def test_constants_match_lmms_spec() -> None:
    assert TICKS_PER_BAR == 192
    assert TICKS_PER_BEAT == 48
    assert TICKS_PER_STEP == 12
    assert DEFAULT_MIDDLE_C == 60
    assert DEFAULT_BASE_KEY == 69


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0),
        (60, 60),
        (69, 69),
        (127, 127),
        ("60", 60),
        (" 69 ", 69),
        ("C-1", 0),
        ("G9", 127),
        ("C4", 60),
        ("A4", 69),
        ("F#3", 54),
        ("Gb3", 54),
        ("Bb2", 46),
        ("c#5", 73),
        ("D♯4", 63),
        ("E♭4", 63),
        ("Cs4", 61),
        ("C##4", 62),
        ("Dbb4", 60),
    ],
)
def test_parse_note_key_valid(raw: int | str, expected: int) -> None:
    assert parse_note_key(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        -1,
        128,
        True,
        False,
        "",
        "   ",
        "H4",
        "C",
        "C-2",
        "G#9",
        "200",
        "-5",
        3.14,  # type: ignore[arg-type]
    ],
)
def test_parse_note_key_invalid(bad: object) -> None:
    with pytest.raises(ValueError):
        parse_note_key(bad)  # type: ignore[arg-type]


def test_midi_to_note_name_roundtrip() -> None:
    assert midi_to_note_name(60) == "C4"
    assert midi_to_note_name(69) == "A4"
    assert midi_to_note_name(54) == "F#3"
    assert midi_to_note_name(54, prefer_flats=True) == "Gb3"
    for midi in range(128):
        assert parse_note_key(midi_to_note_name(midi)) == midi
        assert parse_note_key(midi_to_note_name(midi, prefer_flats=True)) == midi


def test_normalize_note_ergonomics() -> None:
    n1 = normalize_note({"pos": 0, "length": 48, "key": "C4", "volume": 110, "panning": -15})
    assert n1 == {"pos": 0, "length": 48, "key": 60, "volume": 110, "panning": -15}

    # Step shorthand + step type default length (12)
    n2 = normalize_note({"step": 4, "key": "A4", "type": "step"})
    assert n2 == {"pos": 48, "length": 12, "key": 69, "type": "step"}

    # Beat shorthand + regular default length (48)
    n3 = normalize_note({"beat": 1.5, "key": "Bb2"})
    assert n3 == {"pos": 72, "length": 48, "key": 46}


@pytest.mark.parametrize(
    "bad_note",
    [
        {"pos": 0, "length": 48},  # missing key
        {"key": "C4"},  # missing pos/step/beat
        {"pos": -12, "key": "C4"},  # negative pos
        {"pos": 0, "length": 0, "key": "C4"},  # zero length
        {"pos": 0, "key": "C4", "volume": 201},  # volume > 200
        {"pos": 0, "key": "C4", "panning": -101},  # panning < -100
        {"pos": 0, "key": "C4", "type": "ghost"},  # invalid type
        {"pos": True, "key": "C4"},  # bool pos
    ],
)
def test_normalize_note_invalid(bad_note: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        normalize_note(bad_note)


def test_normalize_steps_all_three_formats() -> None:
    assert normalize_steps("x--- x--- | x--- x---") == "x---x---x---x---"
    assert normalize_steps("X.01") == "X.01"
    assert normalize_steps("") == ""
    assert normalize_steps([]) == []
    assert normalize_steps([0, 4, 8, 12]) == [0, 4, 8, 12]
    assert normalize_steps(
        [
            {"step": 0, "key": "A4", "volume": 120, "panning": 0},
            {"step": 8, "key": "C4"},
        ]
    ) == [
        {"step": 0, "key": 69, "volume": 120, "panning": 0},
        {"step": 8, "key": 60},
    ]


@pytest.mark.parametrize(
    "bad_steps",
    [
        "x---z---",  # invalid char
        [-1, 4],  # negative index
        [True, 4],  # bool in list
        [0, {"step": 4}],  # mixed list
        [{"volume": 100}],  # missing step
        [{"step": 0, "volume": 250}],  # bad volume
        [{"step": 0, "panning": 150}],  # bad panning
        123,  # wrong type
    ],
)
def test_normalize_steps_invalid(bad_steps: object) -> None:
    with pytest.raises(ValueError):
        normalize_steps(bad_steps)  # type: ignore[arg-type]
