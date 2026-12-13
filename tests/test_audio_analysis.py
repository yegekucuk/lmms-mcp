"""Unit tests and performance benchmarks for lmms_mcp.audio_analysis."""

from __future__ import annotations

import json
import math
import struct
import time
from pathlib import Path

import pytest

from lmms_mcp.audio_analysis import AudioAnalysisError, SPECTRAL_BANDS, analyze_wav


def _write_wav(
    path: Path,
    channels_data: list[list[float]],
    sample_rate: int = 44100,
    fmt: str = "pcm_16",
    *,
    extensible: bool = False,
    extra_chunks: list[tuple[bytes, bytes]] | None = None,
) -> Path:
    """Write synthetic multi-channel float samples in [-1, 1] to a WAV file."""
    n_channels = len(channels_data)
    n_frames = len(channels_data[0]) if n_channels > 0 else 0
    for ch in channels_data:
        assert len(ch) == n_frames

    # Interleave samples
    interleaved: list[float] = []
    for i in range(n_frames):
        for c in range(n_channels):
            interleaved.append(channels_data[c][i])

    if fmt == "pcm_8":
        format_tag = 1
        bits = 8
        raw = bytes(
            max(0, min(255, int(round(v * 128.0)) + 128)) for v in interleaved
        )
    elif fmt == "pcm_16":
        format_tag = 1
        bits = 16
        clamped = [
            max(-32768, min(32767, int(round(v * 32767.0)))) for v in interleaved
        ]
        raw = struct.pack(f"<{len(clamped)}h", *clamped)
    elif fmt == "pcm_24":
        format_tag = 1
        bits = 24
        buf = bytearray(len(interleaved) * 3)
        for idx, v in enumerate(interleaved):
            iv = max(-8388608, min(8388607, int(round(v * 8388607.0))))
            if iv < 0:
                iv += 1 << 24
            base = idx * 3
            buf[base] = iv & 0xFF
            buf[base + 1] = (iv >> 8) & 0xFF
            buf[base + 2] = (iv >> 16) & 0xFF
        raw = bytes(buf)
    elif fmt == "pcm_32":
        format_tag = 1
        bits = 32
        clamped = [
            max(-2147483648, min(2147483647, int(round(v * 2147483647.0))))
            for v in interleaved
        ]
        raw = struct.pack(f"<{len(clamped)}i", *clamped)
    elif fmt == "float_32":
        format_tag = 3
        bits = 32
        raw = struct.pack(f"<{len(interleaved)}f", *interleaved)
    elif fmt == "float_64":
        format_tag = 3
        bits = 64
        raw = struct.pack(f"<{len(interleaved)}d", *interleaved)
    else:
        raise ValueError(f"Unknown test fmt: {fmt}")

    block_align = n_channels * (bits // 8)
    byte_rate = sample_rate * block_align

    if extensible:
        subformat = (
            b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
            if format_tag == 1
            else b"\x03\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
        )
        fmt_payload = (
            struct.pack(
                "<HHIIHHHHHI",
                0xFFFE,
                n_channels,
                sample_rate,
                byte_rate,
                block_align,
                bits,
                22,
                bits,
                0,
                0,
            )[:24]
            + subformat
        )
    else:
        fmt_payload = struct.pack(
            "<HHIIHH",
            format_tag,
            n_channels,
            sample_rate,
            byte_rate,
            block_align,
            bits,
        )

    chunks = bytearray()
    chunks += b"fmt " + struct.pack("<I", len(fmt_payload)) + fmt_payload
    if len(fmt_payload) & 1:
        chunks += b"\x00"

    if extra_chunks:
        for cid, payload in extra_chunks:
            chunks += cid + struct.pack("<I", len(payload)) + payload
            if len(payload) & 1:
                chunks += b"\x00"

    chunks += b"data" + struct.pack("<I", len(raw)) + raw
    if len(raw) & 1:
        chunks += b"\x00"

    riff = b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + bytes(chunks)
    path.write_bytes(riff)
    return path


def _sine(
    freq_hz: float,
    duration_s: float,
    sample_rate: int = 44100,
    amp: float = 0.5,
    phase: float = 0.0,
) -> list[float]:
    n = int(round(duration_s * sample_rate))
    w = 2.0 * math.pi * freq_hz / sample_rate
    return [amp * math.sin(w * i + phase) for i in range(n)]


def _assert_json_safe(result: dict) -> None:
    encoded = json.dumps(result, allow_nan=False)
    decoded = json.loads(encoded)
    assert isinstance(decoded, dict)


class TestFormatsAndMetadata:
    @pytest.mark.parametrize(
        ("fmt", "width", "extensible"),
        [
            ("pcm_16", 2, False),
            ("pcm_24", 3, False),
            ("pcm_24", 3, True),
            ("pcm_32", 4, False),
            ("float_32", 4, False),
            ("float_32", 4, True),
            ("float_64", 8, False),
            ("pcm_8", 1, False),
        ],
    )
    def test_wav_formats_agree_on_440hz_sine(
        self, tmp_path: Path, fmt: str, width: int, extensible: bool
    ) -> None:
        sig = _sine(440.0, 1.0, 44100, amp=0.5)
        wav = _write_wav(
            tmp_path / f"tone_{fmt}_{extensible}.wav",
            [sig, sig],
            44100,
            fmt=fmt,
            extensible=extensible,
            extra_chunks=[(b"JUNK", b"odd")],  # odd-sized chunk padding test
        )

        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["sample_rate"] == 44100
        assert res["channels"] == 2
        assert res["sample_width_bytes"] == width
        assert res["sample_format"] == fmt
        assert res["num_frames"] == 44100
        assert res["duration_seconds"] == pytest.approx(1.0, abs=1e-3)
        assert res["is_silent"] is False

        # Amplitude 0.5 -> peak = -6.02 dBFS, RMS = -9.03 dBFS, crest = 3.01 dB
        tol = 0.25 if fmt == "pcm_8" else 0.08
        assert res["peak_dbfs"] == pytest.approx(-6.02, abs=tol)
        assert res["rms_dbfs"] == pytest.approx(-9.03, abs=tol)
        assert res["crest_factor_db"] == pytest.approx(3.01, abs=tol)
        assert res["clipped_samples"] == 0
        assert res["clipped_ratio"] == 0.0

        # Stereo dual-mono properties
        assert res["stereo"] is not None
        assert res["stereo"]["lr_balance_db"] == pytest.approx(0.0, abs=0.05)
        assert res["stereo"]["stereo_correlation"] == pytest.approx(1.0, abs=1e-3)
        assert res["stereo"]["mid_side_ratio_db"] >= 50.0

        # 440 Hz sits inside low_mid (250-500 Hz)
        assert res["spectral_balance"]["low_mid"]["pct"] > 95.0

    def test_accepts_str_path_and_mono(self, tmp_path: Path) -> None:
        sig = _sine(100.0, 1.0, 48000, amp=0.25)
        wav = _write_wav(tmp_path / "mono_100hz.wav", [sig], 48000, fmt="pcm_16")

        res = analyze_wav(str(wav))
        _assert_json_safe(res)

        assert res["path"] == str(wav)
        assert res["channels"] == 1
        assert res["sample_rate"] == 48000
        assert res["stereo"] is None
        assert res["peak_dbfs"] == pytest.approx(-12.04, abs=0.08)
        assert res["rms_dbfs"] == pytest.approx(-15.05, abs=0.08)
        assert res["spectral_balance"]["bass"]["pct"] > 95.0

    def test_empty_wav_and_short_wav(self, tmp_path: Path) -> None:
        empty = _write_wav(tmp_path / "empty.wav", [[], []], 44100, fmt="pcm_16")
        res_empty = analyze_wav(empty)
        _assert_json_safe(res_empty)
        assert res_empty["num_frames"] == 0
        assert res_empty["duration_seconds"] == 0.0
        assert res_empty["is_silent"] is True
        assert res_empty["peak_dbfs"] is None
        assert res_empty["rms_dbfs"] is None
        assert res_empty["integrated_lufs"] is None
        assert any("silent" in w.lower() for w in res_empty["warnings"])

        # Very short 50ms WAV (< 400ms LUFS block and < 4096 FFT window)
        short_sig = _sine(1000.0, 0.05, 44100, amp=0.5)
        short_wav = _write_wav(tmp_path / "short.wav", [short_sig], 44100, fmt="pcm_16")
        res_short = analyze_wav(short_wav)
        _assert_json_safe(res_short)
        assert res_short["is_silent"] is False
        assert res_short["integrated_lufs"] is not None
        assert res_short["spectral_balance"]["mid"]["pct"] > 90.0

    def test_error_handling_and_nan_sanitization(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            analyze_wav(tmp_path / "does_not_exist.wav")

        bad = tmp_path / "not_a_wav.wav"
        bad.write_bytes(b"NOT_RIFF_DATA_123456")
        with pytest.raises(AudioAnalysisError):
            analyze_wav(bad)

        # Unsupported format tag (ADPCM = 0x0002)
        fmt_chunk = struct.pack("<HHIIHH", 2, 2, 44100, 176400, 4, 16)
        adpcm = (
            b"RIFF"
            + struct.pack("<I", 4 + 8 + len(fmt_chunk) + 8 + 4)
            + b"WAVE"
            + b"fmt "
            + struct.pack("<I", len(fmt_chunk))
            + fmt_chunk
            + b"data"
            + struct.pack("<I", 4)
            + b"\x00\x00\x00\x00"
        )
        adpcm_path = tmp_path / "adpcm.wav"
        adpcm_path.write_bytes(adpcm)
        with pytest.raises(AudioAnalysisError):
            analyze_wav(adpcm_path)

        # Float WAV with interior NaN/Inf stays JSON-safe
        sig = _sine(440.0, 0.2, 44100, amp=0.5)
        sig[100] = float("nan")
        sig[200] = float("inf")
        nan_wav = _write_wav(tmp_path / "nan.wav", [sig], 44100, fmt="float_32")
        res = analyze_wav(nan_wav)
        _assert_json_safe(res)
        assert res["is_silent"] is False


class TestLoudnessAndDynamics:
    def test_silence_detection(self, tmp_path: Path) -> None:
        zeros = [0.0] * 44100
        wav = _write_wav(tmp_path / "silence.wav", [zeros, zeros], 44100, fmt="pcm_16")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["is_silent"] is True
        assert res["peak_linear"] == 0.0
        assert res["peak_dbfs"] is None
        assert res["true_peak_approx_dbfs"] is None
        assert res["rms_dbfs"] is None
        assert res["integrated_lufs"] is None
        assert res["crest_factor_db"] is None
        assert res["clipped_samples"] == 0
        assert any("silent" in w.lower() for w in res["warnings"])
        assert len(res["warnings"]) == 1  # No spurious mix-balance warnings on silence

    def test_very_quiet_signal_warning(self, tmp_path: Path) -> None:
        # -50 dBFS peak (~ -53 dBFS RMS): audible but very quiet (< -40 dBFS)
        amp = 10.0 ** (-50.0 / 20.0)
        sig = _sine(440.0, 1.0, 44100, amp=amp)
        wav = _write_wav(tmp_path / "quiet.wav", [sig, sig], 44100, fmt="pcm_24")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["is_silent"] is False
        assert res["rms_dbfs"] == pytest.approx(-53.01, abs=0.2)
        assert any("quiet" in w.lower() for w in res["warnings"])

    def test_bs1770_lufs_calibration_1khz_and_100hz(self, tmp_path: Path) -> None:
        # ITU-R BS.1770-4 calibration: 1 kHz stereo sine at -6.02 dBFS peak -> ~ -6.0 LUFS
        s1k = _sine(1000.0, 1.5, 48000, amp=0.5)
        w1k = _write_wav(tmp_path / "ref_1k.wav", [s1k, s1k], 48000, fmt="float_32")
        r1k = analyze_wav(w1k)
        assert r1k["integrated_lufs"] == pytest.approx(-6.0, abs=0.2)

        # 1 kHz mono at same amplitude -> 3.01 LU lower (~ -9.0 LUFS)
        w1k_m = _write_wav(tmp_path / "ref_1k_mono.wav", [s1k], 48000, fmt="float_32")
        r1k_m = analyze_wav(w1k_m)
        assert r1k_m["integrated_lufs"] == pytest.approx(-9.01, abs=0.2)

        # 100 Hz stereo at same amplitude -> K-weighting attenuates ~1.13 dB vs 0 dB
        # and ~1.83 dB relative to 1 kHz (+0.70 dB)
        s100 = _sine(100.0, 1.5, 44100, amp=0.5)
        w100 = _write_wav(tmp_path / "ref_100.wav", [s100, s100], 44100, fmt="pcm_16")
        r100 = analyze_wav(w100)
        assert r100["integrated_lufs"] == pytest.approx(-7.83, abs=0.25)

    def test_clipped_wave_and_crushed_dynamics(self, tmp_path: Path) -> None:
        raw = _sine(440.0, 1.0, 44100, amp=3.0)
        clipped = [max(-1.0, min(1.0, x)) for x in raw]
        wav = _write_wav(tmp_path / "clipped.wav", [clipped, clipped], 44100, fmt="pcm_16")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["peak_dbfs"] >= -0.05
        assert res["clipped_samples"] > 1000
        assert res["clipped_ratio"] > 0.01
        assert res["crest_factor_db"] is not None and res["crest_factor_db"] < 4.0
        assert any("clipping" in w.lower() for w in res["warnings"])
        assert any("crushed" in w.lower() or "crest" in w.lower() for w in res["warnings"])

    def test_inter_sample_true_peak_detection(self, tmp_path: Path) -> None:
        # Quarter-sample-rate square-like pattern [+A, +A, -A, -A] has sqrt(2)*A (+3.01 dB) ISP
        pattern = [0.85, 0.85, -0.85, -0.85] * 2048
        wav = _write_wav(tmp_path / "isp.wav", [pattern], 44100, fmt="float_32")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["peak_dbfs"] == pytest.approx(20 * math.log10(0.85), abs=0.05)
        assert res["true_peak_approx_dbfs"] is not None
        assert res["true_peak_approx_dbfs"] > res["peak_dbfs"] + 2.5
        assert any("true peak" in w.lower() for w in res["warnings"])


class TestStereoImage:
    def test_antiphase_stereo(self, tmp_path: Path) -> None:
        left = _sine(440.0, 1.0, 44100, amp=0.4)
        right = [-x for x in left]
        wav = _write_wav(tmp_path / "antiphase.wav", [left, right], 44100, fmt="pcm_16")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        assert res["stereo"] is not None
        assert res["stereo"]["stereo_correlation"] == pytest.approx(-1.0, abs=1e-3)
        assert res["stereo"]["lr_balance_db"] == pytest.approx(0.0, abs=0.05)
        assert res["stereo"]["mid_side_ratio_db"] <= -50.0
        assert any("phase cancellation" in w.lower() for w in res["warnings"])
        # Spectral analysis must NOT cancel anti-phase stereo to zero!
        assert res["spectral_balance"]["low_mid"]["pct"] > 95.0

    def test_panned_stereo_imbalance(self, tmp_path: Path) -> None:
        # Left = 0.5, Right = 0.125 -> R/L = 0.25 -> -12.04 dB (louder on left)
        left = _sine(300.0, 1.0, 44100, amp=0.5)
        right = _sine(300.0, 1.0, 44100, amp=0.125)
        wav_l = _write_wav(tmp_path / "pan_left.wav", [left, right], 44100, fmt="pcm_16")
        res_l = analyze_wav(wav_l)
        _assert_json_safe(res_l)

        assert res_l["stereo"] is not None
        assert res_l["stereo"]["lr_balance_db"] == pytest.approx(-12.04, abs=0.1)
        assert any("imbalance" in w.lower() and "left" in w.lower() for w in res_l["warnings"])

        # Right-heavy: L = 0.125, R = 0.5 -> +12.04 dB (louder on right)
        wav_r = _write_wav(tmp_path / "pan_right.wav", [right, left], 44100, fmt="pcm_16")
        res_r = analyze_wav(wav_r)
        assert res_r["stereo"] is not None
        assert res_r["stereo"]["lr_balance_db"] == pytest.approx(12.04, abs=0.1)
        assert any("imbalance" in w.lower() and "right" in w.lower() for w in res_r["warnings"])

        # Hard-left (right is pure zero) stays finite & JSON-safe
        zeros = [0.0] * len(left)
        wav_hl = _write_wav(tmp_path / "hard_left.wav", [left, zeros], 44100, fmt="pcm_16")
        res_hl = analyze_wav(wav_hl)
        _assert_json_safe(res_hl)
        assert res_hl["stereo"] is not None
        assert res_hl["stereo"]["lr_balance_db"] == -60.0


class TestSpectralBalanceAndDiagnostics:
    def test_balanced_multiband_mix_has_no_warnings(self, tmp_path: Path) -> None:
        sr = 44100
        dur = 2.0
        n = int(sr * dur)
        # 6 tones (one per band) with a rhythmic percussive envelope so crest > 6 dB
        tones = [
            (45.0, 0.22),    # sub
            (120.0, 0.26),   # bass
            (350.0, 0.14),   # low_mid
            (1000.0, 0.20),  # mid
            (3500.0, 0.14),  # high_mid
            (9500.0, 0.10),  # high
        ]
        left: list[float] = [0.0] * n
        right: list[float] = [0.0] * n
        for i in range(n):
            t = i / sr
            # 2 Hz beat envelope with transient decay -> realistic crest factor (~9 dB)
            beat_phase = (t * 2.0) % 1.0
            env = 0.15 + 0.85 * math.exp(-beat_phase * 7.0)
            val_l = 0.0
            val_r = 0.0
            for idx, (freq, amp) in enumerate(tones):
                ph = 2.0 * math.pi * freq * t
                val_l += amp * math.sin(ph)
                # Slight stereo phase variation on upper bands
                val_r += amp * math.sin(ph + (0.25 if idx >= 3 else 0.0))
            left[i] = env * val_l * 0.65
            right[i] = env * val_r * 0.65

        wav = _write_wav(tmp_path / "balanced_mix.wav", [left, right], sr, fmt="pcm_24")
        res = analyze_wav(wav)
        _assert_json_safe(res)

        sb = res["spectral_balance"]
        assert tuple(sb.keys()) == tuple(name for name, _, _ in SPECTRAL_BANDS)
        total_pct = sum(band["pct"] for band in sb.values())
        assert total_pct == pytest.approx(100.0, abs=0.2)
        for name, _, _ in SPECTRAL_BANDS:
            assert sb[name]["pct"] > 2.0
            assert sb[name]["relative_db"] is not None
            assert sb[name]["relative_db"] <= 0.0

        assert res["crest_factor_db"] is not None and res["crest_factor_db"] > 5.0
        assert res["warnings"] == []
        assert "No mix warnings" in res["summary"]

    def test_muddy_lacking_bass_and_dull_highs_warnings(self, tmp_path: Path) -> None:
        # 1. Muddy low-mid only (350 Hz) -> triggers muddy low-mids, lacking bass, dull highs
        mud = _sine(350.0, 1.0, 44100, amp=0.35)
        w_mud = _write_wav(tmp_path / "muddy.wav", [mud, mud], 44100, fmt="pcm_16")
        r_mud = analyze_wav(w_mud)
        assert r_mud["spectral_balance"]["low_mid"]["pct"] > 95.0
        assert any("muddy" in w.lower() for w in r_mud["warnings"])
        assert any("lacking sub/bass" in w.lower() for w in r_mud["warnings"])
        assert any("dull highs" in w.lower() for w in r_mud["warnings"])

        # 2. Sub + bass only (50 Hz + 120 Hz) -> has bass, not muddy, but dull highs
        s50 = _sine(50.0, 1.0, 44100, amp=0.25)
        s120 = _sine(120.0, 1.0, 44100, amp=0.25)
        low_only = [a + b for a, b in zip(s50, s120)]
        w_low = _write_wav(tmp_path / "low_only.wav", [low_only, low_only], 44100, fmt="pcm_16")
        r_low = analyze_wav(w_low)
        assert not any("lacking sub/bass" in w.lower() for w in r_low["warnings"])
        assert not any("muddy" in w.lower() for w in r_low["warnings"])
        assert any("dull highs" in w.lower() for w in r_low["warnings"])


class TestPerformance:
    def test_10s_44100_stereo_under_1s(self, tmp_path: Path) -> None:
        # Build a 10-second 44.1 kHz stereo 16-bit WAV fast by tiling a 0.5s multi-tone cycle.
        sr = 44100
        half_sec = sr // 2
        left_chunk = [
            0.25 * math.sin(2.0 * math.pi * 60.0 * i / sr)
            + 0.20 * math.sin(2.0 * math.pi * 440.0 * i / sr)
            + 0.15 * math.sin(2.0 * math.pi * 3000.0 * i / sr)
            + 0.10 * math.sin(2.0 * math.pi * 10000.0 * i / sr)
            for i in range(half_sec)
        ]
        right_chunk = [
            0.25 * math.sin(2.0 * math.pi * 60.0 * i / sr)
            + 0.20 * math.sin(2.0 * math.pi * 440.0 * i / sr + 0.1)
            + 0.15 * math.sin(2.0 * math.pi * 3000.0 * i / sr + 0.3)
            + 0.10 * math.sin(2.0 * math.pi * 10000.0 * i / sr + 0.5)
            for i in range(half_sec)
        ]
        # Write 10 seconds directly using packed chunk tiled 20x
        interleaved_chunk = []
        for l_v, r_v in zip(left_chunk, right_chunk):
            interleaved_chunk.append(int(round(l_v * 32767.0)))
            interleaved_chunk.append(int(round(r_v * 32767.0)))
        packed_half = struct.pack(f"<{len(interleaved_chunk)}h", *interleaved_chunk)
        raw_10s = packed_half * 20

        fmt_payload = struct.pack("<HHIIHH", 1, 2, sr, sr * 4, 4, 16)
        wav_path = tmp_path / "perf_10s_stereo.wav"
        wav_path.write_bytes(
            b"RIFF"
            + struct.pack("<I", 4 + 8 + len(fmt_payload) + 8 + len(raw_10s))
            + b"WAVE"
            + b"fmt "
            + struct.pack("<I", len(fmt_payload))
            + fmt_payload
            + b"data"
            + struct.pack("<I", len(raw_10s))
            + raw_10s
        )

        # Warm up FFT cache isn't required — even cold start must be < 1.0s!
        t0 = time.perf_counter()
        res = analyze_wav(wav_path)
        elapsed = time.perf_counter() - t0

        _assert_json_safe(res)
        assert res["duration_seconds"] == pytest.approx(10.0, abs=1e-3)
        assert res["num_frames"] == 441000
        assert res["is_silent"] is False
        assert elapsed < 1.0, f"10s 44.1kHz stereo analysis took {elapsed:.3f}s (limit: < 1.0s)"

    def test_30s_44100_stereo_fast(self, tmp_path: Path) -> None:
        sr = 44100
        half_sec = sr // 2
        chunk = [
            int(
                round(
                    (
                        0.3 * math.sin(2.0 * math.pi * 100.0 * i / sr)
                        + 0.2 * math.sin(2.0 * math.pi * 1200.0 * i / sr)
                        + 0.1 * math.sin(2.0 * math.pi * 8000.0 * i / sr)
                    )
                    * 32767.0
                )
            )
            for i in range(half_sec)
        ]
        interleaved = []
        for s in chunk:
            interleaved.append(s)
            interleaved.append(s)
        raw_30s = struct.pack(f"<{len(interleaved)}h", *interleaved) * 60

        fmt_payload = struct.pack("<HHIIHH", 1, 2, sr, sr * 4, 4, 16)
        wav_path = tmp_path / "perf_30s_stereo.wav"
        wav_path.write_bytes(
            b"RIFF"
            + struct.pack("<I", 4 + 8 + len(fmt_payload) + 8 + len(raw_30s))
            + b"WAVE"
            + b"fmt "
            + struct.pack("<I", len(fmt_payload))
            + fmt_payload
            + b"data"
            + struct.pack("<I", len(raw_30s))
            + raw_30s
        )

        t0 = time.perf_counter()
        res = analyze_wav(wav_path)
        elapsed = time.perf_counter() - t0

        _assert_json_safe(res)
        assert res["duration_seconds"] == pytest.approx(30.0, abs=1e-3)
        assert elapsed < 1.0, f"30s 44.1kHz stereo analysis took {elapsed:.3f}s (limit: < 1.0s)"
