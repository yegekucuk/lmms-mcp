"""Pure-Python audio mix analysis engine for rendered WAV files.

Zero external dependencies (Python 3.12 stdlib only). Supports 8/16/24/32-bit
PCM and 32/64-bit IEEE float WAV files (standard and WAVE_FORMAT_EXTENSIBLE),
mono or stereo (and gracefully handles multi-channel files).
"""

from __future__ import annotations

import array
import math
import struct
import sys
from pathlib import Path
from typing import Any

# Canonical 6-band spectral balance ranges (Hz, half-open [low, high) except top).
SPECTRAL_BANDS: tuple[tuple[str, float, float], ...] = (
    ("sub", 20.0, 60.0),
    ("bass", 60.0, 250.0),
    ("low_mid", 250.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("high_mid", 2000.0, 6000.0),
    ("high", 6000.0, 20000.0),
)

_WAVE_FORMAT_PCM = 0x0001
_WAVE_FORMAT_IEEE_FLOAT = 0x0003
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE

_KSDATAFORMAT_SUBTYPE_PCM = (
    b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
)
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = (
    b"\x03\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
)

_DB_RATIO_CLAMP = 60.0
_SPECTRAL_FLOOR_DB = -120.0
_MAX_SPECTRAL_WINDOWS = 16
_TRUE_PEAK_COARSE_BLOCK = 4096
_TRUE_PEAK_FINE_BLOCK = 256
_TRUE_PEAK_MAX_BLOCKS = 12

# Precomputed caches keyed by FFT size N.
_FFT_BITREV_CACHE: dict[int, list[int]] = {}
_FFT_TWIDDLE_CACHE: dict[int, list[list[complex]]] = {}
_HANN_CACHE: dict[int, list[float]] = {}


def _build_true_peak_taps() -> tuple[tuple[float, ...], ...]:
    """12-tap Hann-windowed sinc kernels for 4x oversampled inter-sample peaks."""
    kernels: list[tuple[float, ...]] = []
    for phase in (0.25, 0.5, 0.75):
        raw: list[float] = []
        for k in range(-5, 7):
            t = k - phase
            if t == 0.0:
                sinc = 1.0
            else:
                sinc = math.sin(math.pi * t) / (math.pi * t)
            win = 0.5 * (1.0 + math.cos(math.pi * t / 6.0))
            raw.append(sinc * win)
        total = sum(raw)
        kernels.append(tuple(v / total for v in raw))
    return tuple(kernels)


_TRUE_PEAK_KERNELS: tuple[tuple[float, ...], ...] = _build_true_peak_taps()


class AudioAnalysisError(ValueError):
    """Raised when a WAV file cannot be parsed or is in an unsupported format."""


def _read_wav(
    path: Path,
) -> tuple[int, int, int, str, int, array.array[Any], float]:
    """Parse a RIFF/WAVE file into interleaved numeric samples and a scale factor.

    Returns:
        (sample_rate, channels, sample_width_bytes, sample_format,
         num_frames, interleaved_array, scale_to_unit)
    """
    if not path.exists():
        raise FileNotFoundError(f"WAV file not found: {path}")
    if not path.is_file():
        raise AudioAnalysisError(f"Not a regular file: {path}")

    data = path.read_bytes()
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AudioAnalysisError(f"Invalid WAV header (expected RIFF/WAVE): {path}")

    pos = 12
    total_len = len(data)
    fmt_chunk: bytes | None = None
    audio_bytes: bytes | None = None

    while pos + 8 <= total_len:
        chunk_id = data[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
        chunk_start = pos + 8
        chunk_end = min(chunk_start + chunk_size, total_len)

        if chunk_id == b"fmt ":
            fmt_chunk = data[chunk_start:chunk_end]
        elif chunk_id == b"data":
            audio_bytes = data[chunk_start:chunk_end]

        # RIFF chunks are word-aligned (padded to even byte boundary).
        pos = chunk_start + chunk_size + (chunk_size & 1)
        if fmt_chunk is not None and audio_bytes is not None:
            break

    if fmt_chunk is None or len(fmt_chunk) < 16:
        raise AudioAnalysisError(f"Missing or truncated 'fmt ' chunk in WAV: {path}")
    if audio_bytes is None:
        raise AudioAnalysisError(f"Missing 'data' chunk in WAV: {path}")

    (
        audio_format,
        channels,
        sample_rate,
        _byte_rate,
        _block_align,
        bits_per_sample,
    ) = struct.unpack_from("<HHIIHH", fmt_chunk, 0)

    if channels <= 0:
        raise AudioAnalysisError(f"Invalid channel count {channels} in WAV: {path}")
    if sample_rate <= 0:
        raise AudioAnalysisError(f"Invalid sample rate {sample_rate} in WAV: {path}")

    if audio_format == _WAVE_FORMAT_EXTENSIBLE:
        if len(fmt_chunk) < 40:
            raise AudioAnalysisError(
                f"Truncated WAVE_FORMAT_EXTENSIBLE chunk in WAV: {path}"
            )
        subformat = fmt_chunk[24:40]
        if subformat == _KSDATAFORMAT_SUBTYPE_PCM:
            audio_format = _WAVE_FORMAT_PCM
        elif subformat == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT:
            audio_format = _WAVE_FORMAT_IEEE_FLOAT
        else:
            raise AudioAnalysisError(
                f"Unsupported WAVE_FORMAT_EXTENSIBLE subformat in WAV: {path}"
            )

    if bits_per_sample % 8 != 0 or bits_per_sample == 0:
        raise AudioAnalysisError(
            f"Unsupported bits_per_sample={bits_per_sample} in WAV: {path}"
        )
    sample_width = bits_per_sample // 8
    frame_bytes = channels * sample_width
    usable_bytes = (len(audio_bytes) // frame_bytes) * frame_bytes
    num_frames = usable_bytes // frame_bytes
    raw = memoryview(audio_bytes)[:usable_bytes]

    is_big_endian = sys.byteorder == "big"

    if audio_format == _WAVE_FORMAT_PCM:
        if bits_per_sample == 8:
            # 8-bit WAV PCM is unsigned [0..255], centered at 128.
            arr: array.array[Any] = array.array("h", (b - 128 for b in raw))
            scale = 1.0 / 128.0
            fmt_name = "pcm_8"
        elif bits_per_sample == 16:
            arr = array.array("h")
            arr.frombytes(raw)
            if is_big_endian:
                arr.byteswap()
            scale = 1.0 / 32768.0
            fmt_name = "pcm_16"
        elif bits_per_sample == 24:
            # Fast C-level unpack: left-shift each 24-bit LE sample by 8 bits into int32.
            n_samples = usable_bytes // 3
            padded = bytearray(n_samples * 4)
            padded[1::4] = raw[0::3]
            padded[2::4] = raw[1::3]
            padded[3::4] = raw[2::3]
            arr = array.array("i")
            arr.frombytes(padded)
            if is_big_endian:
                arr.byteswap()
            scale = 1.0 / 2147483648.0
            fmt_name = "pcm_24"
        elif bits_per_sample == 32:
            arr = array.array("i")
            arr.frombytes(raw)
            if is_big_endian:
                arr.byteswap()
            scale = 1.0 / 2147483648.0
            fmt_name = "pcm_32"
        else:
            raise AudioAnalysisError(
                f"Unsupported PCM bit depth {bits_per_sample} in WAV: {path}"
            )
    elif audio_format == _WAVE_FORMAT_IEEE_FLOAT:
        if bits_per_sample == 32:
            arr = array.array("f")
            arr.frombytes(raw)
            if is_big_endian:
                arr.byteswap()
            scale = 1.0
            fmt_name = "float_32"
        elif bits_per_sample == 64:
            arr = array.array("d")
            arr.frombytes(raw)
            if is_big_endian:
                arr.byteswap()
            scale = 1.0
            fmt_name = "float_64"
        else:
            raise AudioAnalysisError(
                f"Unsupported IEEE float bit depth {bits_per_sample} in WAV: {path}"
            )
        # Sanitize any non-finite float samples so downstream math stays JSON-safe.
        # sum() propagates NaN/Inf in C (unlike min/max which ignore interior NaNs).
        if len(arr) > 0 and not math.isfinite(sum(arr)):
            for i, v in enumerate(arr):
                if not math.isfinite(v):
                    arr[i] = 0.0
    else:
        raise AudioAnalysisError(
            f"Unsupported WAV format tag 0x{audio_format:04x} (only PCM and IEEE float are supported): {path}"
        )

    return sample_rate, channels, sample_width, fmt_name, num_frames, arr, scale


def _count_clipped_samples(
    arr: array.array[Any],
    fmt_name: str,
    scale: float,
    peak_linear: float,
) -> int:
    """Count full-scale / clipped samples across all channels."""
    if peak_linear < 0.999:
        return 0

    if fmt_name == "pcm_16":
        # Full-scale 16-bit signed values: 32767, -32767, -32768.
        return arr.count(32767) + arr.count(-32767) + arr.count(-32768)
    if fmt_name == "pcm_8":
        return arr.count(127) + arr.count(-127) + arr.count(-128)
    if fmt_name in ("pcm_24", "pcm_32"):
        # For 24-bit shifted << 8, max positive is 0x7FFFFF00 = 2147483392 (~0.99999988).
        thresh = int(0.9999 / scale)
        neg_thresh = -thresh
        return sum(1 for x in arr if x >= thresh or x <= neg_thresh)
    # IEEE float: full scale or digital overs (>= 0.9999).
    return sum(1 for x in arr if x >= 0.9999 or x <= -0.9999)


def _estimate_true_peak_linear(
    channel_arrays: list[array.array[Any]],
    scale: float,
    sample_peak_linear: float,
) -> float:
    """Estimate 4x oversampled true peak using a 12-tap windowed-sinc FIR."""
    if sample_peak_linear <= 0.0:
        return 0.0

    best_raw = sample_peak_linear / scale
    cand_thresh = 0.65 * best_raw
    k1, k2, k3 = _TRUE_PEAK_KERNELS
    csize = _TRUE_PEAK_COARSE_BLOCK
    fsize = _TRUE_PEAK_FINE_BLOCK

    for ch in channel_arrays:
        n = len(ch)
        if n < 12:
            continue

        # Two-stage coarse-to-fine block search in C via slice min/max.
        coarse_blocks: list[tuple[float, int]] = []
        for start in range(0, n, csize):
            blk = ch[start : start + csize]
            hi = max(blk)
            lo = min(blk)
            bpeak = hi if hi >= -lo else -lo
            if bpeak >= cand_thresh:
                coarse_blocks.append((bpeak, start))

        if not coarse_blocks:
            continue
        if len(coarse_blocks) > _TRUE_PEAK_MAX_BLOCKS:
            coarse_blocks.sort(key=lambda item: item[0], reverse=True)
            coarse_blocks = coarse_blocks[:_TRUE_PEAK_MAX_BLOCKS]

        fine_blocks: list[tuple[float, int]] = []
        for _, c_start in coarse_blocks:
            c_end = min(n, c_start + csize)
            for f_start in range(c_start, c_end, fsize):
                blk = ch[f_start : min(c_end, f_start + fsize)]
                hi = max(blk)
                lo = min(blk)
                bpeak = hi if hi >= -lo else -lo
                if bpeak >= cand_thresh:
                    fine_blocks.append((bpeak, f_start))

        if len(fine_blocks) > _TRUE_PEAK_MAX_BLOCKS:
            fine_blocks.sort(key=lambda item: item[0], reverse=True)
            fine_blocks = fine_blocks[:_TRUE_PEAK_MAX_BLOCKS]

        for _, start in fine_blocks:
            lo_idx = max(5, start)
            hi_idx = min(n - 7, start + fsize)
            for i in range(lo_idx, hi_idx):
                s0 = ch[i - 5]
                s1 = ch[i - 4]
                s2 = ch[i - 3]
                s3 = ch[i - 2]
                s4 = ch[i - 1]
                s5 = ch[i]
                s6 = ch[i + 1]
                s7 = ch[i + 2]
                s8 = ch[i + 3]
                s9 = ch[i + 4]
                s10 = ch[i + 5]
                s11 = ch[i + 6]

                for k in (k1, k2, k3):
                    val = (
                        s0 * k[0]
                        + s1 * k[1]
                        + s2 * k[2]
                        + s3 * k[3]
                        + s4 * k[4]
                        + s5 * k[5]
                        + s6 * k[6]
                        + s7 * k[7]
                        + s8 * k[8]
                        + s9 * k[9]
                        + s10 * k[10]
                        + s11 * k[11]
                    )
                    if val < 0.0:
                        val = -val
                    if val > best_raw:
                        best_raw = val

    return best_raw * scale


def _k_weighting_coeffs(
    fs: float,
) -> tuple[
    tuple[float, float, float, float, float],
    tuple[float, float, float, float, float],
]:
    """Compute ITU-R BS.1770-4 K-weighting cascaded biquad coefficients for fs."""
    # Stage 1: High-shelf pre-filter (+4 dB shelf around 1682 Hz).
    f0_1 = 1681.974450955533
    g_1 = 3.999843853973347
    q_1 = 0.7071752369554196
    k1 = math.tan(math.pi * f0_1 / fs)
    vh = 10.0 ** (g_1 / 20.0)
    vb = vh ** 0.4996667741545416
    a0_1 = 1.0 + k1 / q_1 + k1 * k1
    s1 = (
        (vh + vb * k1 / q_1 + k1 * k1) / a0_1,
        2.0 * (k1 * k1 - vh) / a0_1,
        (vh - vb * k1 / q_1 + k1 * k1) / a0_1,
        2.0 * (k1 * k1 - 1.0) / a0_1,
        (1.0 - k1 / q_1 + k1 * k1) / a0_1,
    )

    # Stage 2: RLB 2nd-order high-pass filter (~38.1 Hz).
    # Scaled to match exact BS.1770-4 48 kHz Table 2 passband gain across sample rates.
    f0_2 = 38.13547087602444
    q_2 = 0.5003270373238773
    k2 = math.tan(math.pi * f0_2 / fs)
    a0_2 = 1.0 + k2 / q_2 + k2 * k2
    k2_48 = math.tan(math.pi * f0_2 / 48000.0)
    a0_48 = 1.0 + k2_48 / q_2 + k2_48 * k2_48
    gain_s2 = a0_48 / a0_2
    s2 = (
        gain_s2,
        -2.0 * gain_s2,
        gain_s2,
        2.0 * (k2 * k2 - 1.0) / a0_2,
        (1.0 - k2 / q_2 + k2 * k2) / a0_2,
    )
    return s1, s2


def _compute_integrated_lufs(
    channel_arrays: list[array.array[Any]],
    sample_rate: int,
    scale: float,
) -> float | None:
    """Compute ITU-R BS.1770-4 integrated LUFS with two-stage gating."""
    if not channel_arrays or len(channel_arrays[0]) == 0:
        return None

    # Decimate high sample rates for fast pure-Python biquad filtering while
    # keeping K-weighting response accurate within ~0.05 LU.
    if sample_rate >= 80000:
        decim = 4
    elif sample_rate >= 32000:
        decim = 2
    else:
        decim = 1

    fs_eff = sample_rate / decim
    s1, s2 = _k_weighting_coeffs(fs_eff)
    b10, b11, b12, a11, a12 = s1
    b20, b21, b22, a21, a22 = s2

    decimated = [ch[::decim] if decim > 1 else ch for ch in channel_arrays]
    n_dec = len(decimated[0])
    if n_dec == 0:
        return None

    # Channel weights per ITU-R BS.1770-4 (1.0 for L/R/C, 1.41 for Ls/Rs).
    n_ch = len(decimated)
    if n_ch <= 3:
        ch_weights = [1.0] * n_ch
    else:
        ch_weights = [1.0, 1.0, 1.0] + [1.41] * (n_ch - 3)

    scale2 = scale * scale
    block_len = max(1, round(0.4 * fs_eff))
    hop_len = max(1, round(0.1 * fs_eff))

    block_powers: list[float] = []

    if n_dec < block_len:
        # Short clip (< 400 ms): compute single K-weighted block over entire signal.
        weighted_sum = 0.0
        for ch, g in zip(decimated, ch_weights):
            z11 = z12 = z21 = z22 = 0.0
            acc = 0.0
            for x in ch:
                y1 = b10 * x + z11
                z11 = b11 * x - a11 * y1 + z12
                z12 = b12 * x - a12 * y1
                y2 = b20 * y1 + z21
                z21 = b21 * y1 - a21 * y2 + z22
                z22 = b22 * y1 - a22 * y2
                acc += y2 * y2
            weighted_sum += g * (acc * scale2 / n_dec)
        if weighted_sum <= 0.0:
            return None
        return -0.691 + 10.0 * math.log10(weighted_sum)

    if n_dec <= 260_000:
        # Full contiguous pass with exact 400 ms blocks and 100 ms (75% overlap) hops.
        num_hops = n_dec // hop_len
        if num_hops < 4:
            # Edge case if rounding caused num_hops == 3.
            num_hops = 4
            hop_len = n_dec // 4

        hop_sums_per_ch: list[list[float]] = []
        for ch in decimated:
            z11 = z12 = z21 = z22 = 0.0
            ch_hops: list[float] = []
            for h in range(num_hops):
                start = h * hop_len
                end = start + hop_len
                acc = 0.0
                for x in ch[start:end]:
                    y1 = b10 * x + z11
                    z11 = b11 * x - a11 * y1 + z12
                    z12 = b12 * x - a12 * y1
                    y2 = b20 * y1 + z21
                    z21 = b21 * y1 - a21 * y2 + z22
                    z22 = b22 * y1 - a22 * y2
                    acc += y2 * y2
                ch_hops.append(acc)
            hop_sums_per_ch.append(ch_hops)

        inv_block = scale2 / (4.0 * hop_len)
        for j in range(num_hops - 3):
            p = 0.0
            for ch_hops, g in zip(hop_sums_per_ch, ch_weights):
                p += g * (
                    ch_hops[j]
                    + ch_hops[j + 1]
                    + ch_hops[j + 2]
                    + ch_hops[j + 3]
                ) * inv_block
            block_powers.append(p)
    else:
        # Long audio (> ~11.8s at 44.1 kHz): evenly sample 25 x 400ms blocks
        # with 40ms pre-roll each so runtime stays bounded (< 0.2s even on multi-minute WAVs).
        num_blocks = 25
        preroll = max(1, round(0.04 * fs_eff))
        max_start = n_dec - block_len
        inv_block = scale2 / block_len
        for b_idx in range(num_blocks):
            b_start = (
                int(round(b_idx * max_start / (num_blocks - 1)))
                if num_blocks > 1
                else 0
            )
            pre_start = max(0, b_start - preroll)
            b_end = b_start + block_len
            p = 0.0
            for ch, g in zip(decimated, ch_weights):
                z11 = z12 = z21 = z22 = 0.0
                for x in ch[pre_start:b_start]:
                    y1 = b10 * x + z11
                    z11 = b11 * x - a11 * y1 + z12
                    z12 = b12 * x - a12 * y1
                    y2 = b20 * y1 + z21
                    z21 = b21 * y1 - a21 * y2 + z22
                    z22 = b22 * y1 - a22 * y2
                acc = 0.0
                for x in ch[b_start:b_end]:
                    y1 = b10 * x + z11
                    z11 = b11 * x - a11 * y1 + z12
                    z12 = b12 * x - a12 * y1
                    y2 = b20 * y1 + z21
                    z21 = b21 * y1 - a21 * y2 + z22
                    z22 = b22 * y1 - a22 * y2
                    acc += y2 * y2
                p += g * acc * inv_block
            block_powers.append(p)

    # BS.1770-4 Stage 1: Absolute gate at -70.0 LUFS.
    abs_thresh_power = 10.0 ** ((-70.0 + 0.691) / 10.0)
    above_abs = [p for p in block_powers if p > abs_thresh_power]

    if not above_abs:
        # Very quiet non-zero signal: fall back to ungated mean power.
        mean_all = sum(block_powers) / len(block_powers)
        if mean_all <= 0.0:
            return None
        return -0.691 + 10.0 * math.log10(mean_all)

    # BS.1770-4 Stage 2: Relative gate at (ungated_loudness - 10 LU).
    mean_abs = sum(above_abs) / len(above_abs)
    rel_thresh_power = mean_abs * 0.1  # -10 dB in linear power
    above_rel = [p for p in above_abs if p > rel_thresh_power]
    final_blocks = above_rel if above_rel else above_abs
    mean_final = sum(final_blocks) / len(final_blocks)
    if mean_final <= 0.0:
        return None
    return -0.691 + 10.0 * math.log10(mean_final)


def _get_fft_tables(n: int) -> tuple[list[int], list[list[complex]], list[float]]:
    """Return cached bit-reversal permutation, twiddle factors, and Hann window."""
    if n not in _FFT_BITREV_CACHE:
        bits = n.bit_length() - 1
        bitrev = [0] * n
        for i in range(n):
            rev = 0
            v = i
            for _ in range(bits):
                rev = (rev << 1) | (v & 1)
                v >>= 1
            bitrev[i] = rev
        _FFT_BITREV_CACHE[n] = bitrev

        stages: list[list[complex]] = []
        length = 2
        while length <= n:
            half = length >> 1
            step = -2.0 * math.pi / length
            stages.append(
                [complex(math.cos(step * k), math.sin(step * k)) for k in range(half)]
            )
            length <<= 1
        _FFT_TWIDDLE_CACHE[n] = stages

        denom = max(1, n - 1)
        _HANN_CACHE[n] = [
            0.5 * (1.0 - math.cos(2.0 * math.pi * i / denom)) for i in range(n)
        ]

    return _FFT_BITREV_CACHE[n], _FFT_TWIDDLE_CACHE[n], _HANN_CACHE[n]


def _radix2_fft(buf: list[complex], bitrev: list[int], stages: list[list[complex]]) -> list[complex]:
    """Iterative radix-2 Cooley-Tukey FFT using precomputed bit-reversal & twiddles."""
    n = len(buf)
    x = [buf[bitrev[i]] for i in range(n)]
    length = 2
    for twiddles in stages:
        half = length >> 1
        for i in range(0, n, length):
            for k in range(half):
                u = x[i + k]
                v = x[i + k + half] * twiddles[k]
                x[i + k] = u + v
                x[i + k + half] = u - v
        length <<= 1
    return x


def _compute_spectral_balance(
    channel_arrays: list[array.array[Any]],
    sample_rate: int,
    num_frames: int,
) -> dict[str, dict[str, Any]]:
    """Compute 6-band spectral energy distribution using windowed radix-2 FFT."""
    empty_result: dict[str, dict[str, Any]] = {
        name: {
            "range_hz": [int(lo), int(hi)],
            "relative_db": None,
            "pct": 0.0,
        }
        for name, lo, hi in SPECTRAL_BANDS
    }
    if num_frames == 0 or not channel_arrays:
        return empty_result

    fft_size = 8192 if sample_rate >= 80000 else 4096
    bitrev, stages, hann = _get_fft_tables(fft_size)

    # Choose evenly-spaced frame start offsets across the audio.
    if num_frames <= fft_size:
        starts = [0]
    else:
        max_start = num_frames - fft_size
        # Up to 50% overlap if short, capped at _MAX_SPECTRAL_WINDOWS.
        desired = min(_MAX_SPECTRAL_WINDOWS, max(1, 1 + (max_start * 2) // fft_size))
        if desired == 1:
            starts = [0]
        else:
            starts = [
                int(round(i * max_start / (desired - 1))) for i in range(desired)
            ]

    half_n = fft_size // 2
    power_bins = [0.0] * (half_n + 1)

    n_ch = len(channel_arrays)
    if n_ch >= 2:
        # Pack L + j*R into a single complex FFT; by Hermitian symmetry:
        # |X_L[k]|^2 + |X_R[k]|^2 = 0.5 * (|Z[k]|^2 + |Z[N-k]|^2).
        # Avoids mono-downmix cancellation on anti-phase stereo signals!
        left = channel_arrays[0]
        right = channel_arrays[1]
        for start in starts:
            end = min(start + fft_size, num_frames)
            seg_len = end - start
            l_seg = left[start:end]
            r_seg = right[start:end]
            if seg_len == fft_size:
                buf = [
                    complex(l_seg[i] * hann[i], r_seg[i] * hann[i])
                    for i in range(fft_size)
                ]
            else:
                buf = [
                    complex(l_seg[i] * hann[i], r_seg[i] * hann[i])
                    for i in range(seg_len)
                ] + [0j] * (fft_size - seg_len)

            spec = _radix2_fft(buf, bitrev, stages)
            z0 = spec[0]
            power_bins[0] += z0.real * z0.real + z0.imag * z0.imag
            zh = spec[half_n]
            power_bins[half_n] += zh.real * zh.real + zh.imag * zh.imag
            for k in range(1, half_n):
                zp = spec[k]
                zm = spec[fft_size - k]
                power_bins[k] += 0.5 * (
                    zp.real * zp.real
                    + zp.imag * zp.imag
                    + zm.real * zm.real
                    + zm.imag * zm.imag
                )
    else:
        # Mono: pack pairs of real windows (w_a + j*w_b) into one complex FFT.
        mono = channel_arrays[0]
        idx = 0
        n_starts = len(starts)
        while idx < n_starts:
            s_a = starts[idx]
            e_a = min(s_a + fft_size, num_frames)
            seg_a = mono[s_a:e_a]
            len_a = e_a - s_a

            if idx + 1 < n_starts:
                s_b = starts[idx + 1]
                e_b = min(s_b + fft_size, num_frames)
                seg_b = mono[s_b:e_b]
                len_b = e_b - s_b
                if len_a == fft_size and len_b == fft_size:
                    buf = [
                        complex(seg_a[i] * hann[i], seg_b[i] * hann[i])
                        for i in range(fft_size)
                    ]
                else:
                    buf = [
                        complex(
                            (seg_a[i] * hann[i]) if i < len_a else 0.0,
                            (seg_b[i] * hann[i]) if i < len_b else 0.0,
                        )
                        for i in range(fft_size)
                    ]
                idx += 2
            else:
                if len_a == fft_size:
                    buf = [complex(seg_a[i] * hann[i], 0.0) for i in range(fft_size)]
                else:
                    buf = [
                        complex(seg_a[i] * hann[i], 0.0) for i in range(len_a)
                    ] + [0j] * (fft_size - len_a)
                idx += 1

            spec = _radix2_fft(buf, bitrev, stages)
            z0 = spec[0]
            power_bins[0] += z0.real * z0.real + z0.imag * z0.imag
            zh = spec[half_n]
            power_bins[half_n] += zh.real * zh.real + zh.imag * zh.imag
            for k in range(1, half_n):
                zp = spec[k]
                zm = spec[fft_size - k]
                power_bins[k] += 0.5 * (
                    zp.real * zp.real
                    + zp.imag * zp.imag
                    + zm.real * zm.real
                    + zm.imag * zm.imag
                )

    bin_hz = sample_rate / fft_size
    band_energies: dict[str, float] = {}
    total_energy = 0.0

    for band_idx, (name, lo_hz, hi_hz) in enumerate(SPECTRAL_BANDS):
        k_lo = max(1, math.ceil(lo_hz / bin_hz))
        if band_idx == len(SPECTRAL_BANDS) - 1:
            k_hi = min(half_n, math.floor(hi_hz / bin_hz))
        else:
            k_hi = min(half_n, math.ceil(hi_hz / bin_hz) - 1)
        energy = sum(power_bins[k_lo : k_hi + 1]) if k_lo <= k_hi else 0.0
        band_energies[name] = energy
        total_energy += energy

    if total_energy <= 0.0:
        return empty_result

    result: dict[str, dict[str, Any]] = {}
    for name, lo_hz, hi_hz in SPECTRAL_BANDS:
        energy = band_energies[name]
        ratio = energy / total_energy
        pct = round(ratio * 100.0, 2)
        if ratio > 0.0:
            rel_db = max(_SPECTRAL_FLOOR_DB, round(10.0 * math.log10(ratio), 2))
        else:
            rel_db = _SPECTRAL_FLOOR_DB
        result[name] = {
            "range_hz": [int(lo_hz), int(hi_hz)],
            "relative_db": rel_db,
            "pct": pct,
        }
    return result


def _build_diagnostics(
    *,
    sample_rate: int,
    channels: int,
    sample_format: str,
    duration_seconds: float,
    is_silent: bool,
    peak_dbfs: float | None,
    true_peak_approx_dbfs: float | None,
    rms_dbfs: float | None,
    integrated_lufs: float | None,
    crest_factor_db: float | None,
    clipped_samples: int,
    stereo: dict[str, Any] | None,
    spectral_balance: dict[str, dict[str, Any]],
) -> tuple[list[str], str]:
    """Generate actionable mix diagnostics (warnings list and concise summary)."""
    warnings: list[str] = []
    ch_label = "mono" if channels == 1 else ("stereo" if channels == 2 else f"{channels}ch")

    if is_silent:
        warnings.append("Audio is silent (no audible signal detected).")
        summary = (
            f"{duration_seconds:.2f}s {ch_label} {sample_format} @ {sample_rate} Hz | "
            "Silent audio (no audible signal detected)."
        )
        return warnings, summary

    # 1. Clipping / hot peaks
    if clipped_samples > 0 or (peak_dbfs is not None and peak_dbfs >= -0.3):
        pk_str = f"{peak_dbfs:.2f} dBFS" if peak_dbfs is not None else "n/a"
        warnings.append(
            f"Clipping or hot peaks detected (peak {pk_str}, {clipped_samples} clipped samples); "
            "reduce master/channel gain or use a limiter."
        )
    elif true_peak_approx_dbfs is not None and true_peak_approx_dbfs >= -0.1:
        warnings.append(
            f"Inter-sample true peak near/above 0 dBFS (approx {true_peak_approx_dbfs:.2f} dBTP); "
            "leave at least 1 dB headroom."
        )

    # 2. Very quiet mix
    if rms_dbfs is not None and rms_dbfs < -40.0:
        warnings.append(
            f"Mix is very quiet (RMS {rms_dbfs:.2f} dBFS < -40 dBFS); raise track or master gain."
        )

    # 3. Overly crushed dynamics
    if crest_factor_db is not None and crest_factor_db < 4.0:
        warnings.append(
            f"Overly crushed dynamics (crest factor {crest_factor_db:.2f} dB < 4 dB); "
            "ease limiting, compression, or distortion."
        )

    # 4. Stereo image diagnostics
    if stereo is not None:
        corr = stereo["stereo_correlation"]
        bal = stereo["lr_balance_db"]
        if corr < 0.0:
            warnings.append(
                f"Phase cancellation detected (stereo correlation {corr:.2f} < 0); "
                "check inverted polarity or excessive stereo widening."
            )
        if bal is not None and abs(bal) > 3.0:
            louder_side = "right" if bal > 0 else "left"
            warnings.append(
                f"Strong L/R imbalance ({bal:+.2f} dB, louder on {louder_side}); check track panning."
            )

    # 5. Spectral balance diagnostics
    sub_pct = spectral_balance["sub"]["pct"]
    bass_pct = spectral_balance["bass"]["pct"]
    low_mid_pct = spectral_balance["low_mid"]["pct"]
    high_mid_pct = spectral_balance["high_mid"]["pct"]
    high_pct = spectral_balance["high"]["pct"]

    if low_mid_pct > 35.0:
        warnings.append(
            f"Muddy low-mids (250-500 Hz is {low_mid_pct:.1f}% of spectral energy); "
            "high-pass non-bass tracks or cut around 300-400 Hz."
        )
    if (sub_pct + bass_pct) < 8.0:
        warnings.append(
            f"Lacking sub/bass energy (20-250 Hz is {sub_pct + bass_pct:.1f}% of total); "
            "add or boost kick/bass weight."
        )
    if sample_rate >= 22050 and (high_pct < 0.5 or (high_pct < 1.5 and high_mid_pct < 5.0)):
        warnings.append(
            f"Dull highs (6-20 kHz is {high_pct:.1f}%, 2-6 kHz is {high_mid_pct:.1f}%); "
            "add air/presence with hi-hats, brightness, or a high shelf."
        )

    pk_part = f"Peak {peak_dbfs:.2f} dBFS" if peak_dbfs is not None else "Peak n/a"
    rms_part = f"RMS {rms_dbfs:.2f} dBFS" if rms_dbfs is not None else "RMS n/a"
    lufs_part = f"{integrated_lufs:.2f} LUFS" if integrated_lufs is not None else "LUFS n/a"
    crest_part = f"Crest {crest_factor_db:.1f} dB" if crest_factor_db is not None else "Crest n/a"

    parts = [
        f"{duration_seconds:.2f}s {ch_label} {sample_format} @ {sample_rate} Hz",
        f"{pk_part}, {rms_part}, {lufs_part}, {crest_part}",
    ]
    if stereo is not None:
        parts.append(
            f"Stereo corr {stereo['stereo_correlation']:+.2f}, L/R {stereo['lr_balance_db']:+.1f} dB"
        )
    if warnings:
        parts.append(f"{len(warnings)} warning(s)")
    else:
        parts.append("No mix warnings")

    return warnings, " | ".join(parts) + "."


def analyze_wav(path: str | Path) -> dict[str, Any]:
    """Analyze a rendered WAV file and return a JSON-serializable mix report.

    Args:
        path: Path to a PCM (8/16/24/32-bit) or IEEE float (32/64-bit) WAV file.

    Returns:
        Structured dict with metadata, loudness/dynamics, stereo image (for >=2ch),
        6-band spectral balance, actionable warnings, and a concise summary.
    """
    wav_path = Path(path)
    (
        sample_rate,
        channels,
        sample_width,
        sample_format,
        num_frames,
        interleaved,
        scale,
    ) = _read_wav(wav_path)

    duration_seconds = round(num_frames / sample_rate, 4) if sample_rate > 0 else 0.0
    total_samples = len(interleaved)

    if num_frames == 0 or total_samples == 0:
        spectral_balance = _compute_spectral_balance([], sample_rate, 0)
        stereo_info: dict[str, Any] | None = (
            {
                "lr_balance_db": 0.0,
                "stereo_correlation": 0.0,
                "mid_side_ratio_db": 0.0,
            }
            if channels >= 2
            else None
        )
        warnings, summary = _build_diagnostics(
            sample_rate=sample_rate,
            channels=channels,
            sample_format=sample_format,
            duration_seconds=duration_seconds,
            is_silent=True,
            peak_dbfs=None,
            true_peak_approx_dbfs=None,
            rms_dbfs=None,
            integrated_lufs=None,
            crest_factor_db=None,
            clipped_samples=0,
            stereo=stereo_info,
            spectral_balance=spectral_balance,
        )
        return {
            "path": str(wav_path),
            "sample_rate": sample_rate,
            "channels": channels,
            "sample_width_bytes": sample_width,
            "sample_format": sample_format,
            "duration_seconds": duration_seconds,
            "num_frames": 0,
            "is_silent": True,
            "peak_linear": 0.0,
            "peak_dbfs": None,
            "true_peak_approx_dbfs": None,
            "rms_dbfs": None,
            "integrated_lufs": None,
            "crest_factor_db": None,
            "clipped_samples": 0,
            "clipped_ratio": 0.0,
            "stereo": stereo_info,
            "spectral_balance": spectral_balance,
            "warnings": warnings,
            "summary": summary,
        }

    # De-interleave channels via C-level array slicing.
    if channels == 1:
        channel_arrays = [interleaved]
    else:
        channel_arrays = [interleaved[c::channels] for c in range(channels)]

    # Fast C-level peak & RMS via min/max and Python 3.12 math.sumprod.
    max_val = max(interleaved)
    min_val = min(interleaved)
    peak_raw = max(abs(max_val), abs(min_val))
    peak_linear = peak_raw * scale

    ch_sum_sq = [math.sumprod(ch, ch) for ch in channel_arrays]
    total_sum_sq = sum(ch_sum_sq)
    rms_linear = math.sqrt(total_sum_sq / total_samples) * scale

    if peak_linear > 0.0 and rms_linear > 0.0:
        peak_dbfs: float | None = round(20.0 * math.log10(peak_linear), 2)
        rms_dbfs: float | None = round(20.0 * math.log10(rms_linear), 2)
        crest_factor_db: float | None = round(peak_dbfs - rms_dbfs, 2)
        true_peak_linear = _estimate_true_peak_linear(channel_arrays, scale, peak_linear)
        true_peak_approx_dbfs: float | None = round(
            20.0 * math.log10(max(peak_linear, true_peak_linear)), 2
        )
        is_silent = bool(rms_dbfs < -70.0 and peak_dbfs < -60.0)
    else:
        peak_dbfs = None
        rms_dbfs = None
        crest_factor_db = None
        true_peak_approx_dbfs = None
        is_silent = True

    clipped_samples = _count_clipped_samples(
        interleaved, sample_format, scale, peak_linear
    )
    clipped_ratio = round(clipped_samples / total_samples, 6)

    # Stereo image metrics (for 2+ channels, using L=ch0, R=ch1).
    if channels >= 2:
        left = channel_arrays[0]
        right = channel_arrays[1]
        sum_l2 = ch_sum_sq[0]
        sum_r2 = ch_sum_sq[1]
        sum_lr = math.sumprod(left, right)

        # L/R balance in dB: negative = louder on Left, positive = louder on Right.
        if sum_l2 == 0.0 and sum_r2 == 0.0:
            lr_balance_db = 0.0
        elif sum_l2 == 0.0:
            lr_balance_db = _DB_RATIO_CLAMP
        elif sum_r2 == 0.0:
            lr_balance_db = -_DB_RATIO_CLAMP
        else:
            raw_bal = 10.0 * math.log10(sum_r2 / sum_l2)
            lr_balance_db = round(
                max(-_DB_RATIO_CLAMP, min(_DB_RATIO_CLAMP, raw_bal)), 2
            )

        # Phase correlation in [-1.0, +1.0].
        denom_corr = math.sqrt(sum_l2 * sum_r2)
        if denom_corr > 0.0:
            corr = max(-1.0, min(1.0, sum_lr / denom_corr))
            stereo_correlation = round(corr, 4)
        else:
            stereo_correlation = 0.0

        # Mid/Side energy ratio in dB: positive = Mid-dominant (narrow), negative = Side-dominant.
        sum_m2 = max(0.0, 0.5 * (sum_l2 + 2.0 * sum_lr + sum_r2))
        sum_s2 = max(0.0, 0.5 * (sum_l2 - 2.0 * sum_lr + sum_r2))
        if sum_m2 == 0.0 and sum_s2 == 0.0:
            mid_side_ratio_db = 0.0
        elif sum_s2 <= 1e-18 * sum_m2:
            mid_side_ratio_db = _DB_RATIO_CLAMP
        elif sum_m2 <= 1e-18 * sum_s2:
            mid_side_ratio_db = -_DB_RATIO_CLAMP
        else:
            raw_ms = 10.0 * math.log10(sum_m2 / sum_s2)
            mid_side_ratio_db = round(
                max(-_DB_RATIO_CLAMP, min(_DB_RATIO_CLAMP, raw_ms)), 2
            )

        stereo_info = {
            "lr_balance_db": lr_balance_db,
            "stereo_correlation": stereo_correlation,
            "mid_side_ratio_db": mid_side_ratio_db,
        }
    else:
        stereo_info = None

    # Integrated LUFS (ITU-R BS.1770-4) and 6-band spectral balance.
    if peak_linear > 0.0:
        lufs_val = _compute_integrated_lufs(channel_arrays, sample_rate, scale)
        integrated_lufs = round(lufs_val, 2) if lufs_val is not None else None
        spectral_balance = _compute_spectral_balance(
            channel_arrays, sample_rate, num_frames
        )
    else:
        integrated_lufs = None
        spectral_balance = _compute_spectral_balance([], sample_rate, 0)

    warnings, summary = _build_diagnostics(
        sample_rate=sample_rate,
        channels=channels,
        sample_format=sample_format,
        duration_seconds=duration_seconds,
        is_silent=is_silent,
        peak_dbfs=peak_dbfs,
        true_peak_approx_dbfs=true_peak_approx_dbfs,
        rms_dbfs=rms_dbfs,
        integrated_lufs=integrated_lufs,
        crest_factor_db=crest_factor_db,
        clipped_samples=clipped_samples,
        stereo=stereo_info,
        spectral_balance=spectral_balance,
    )

    return {
        "path": str(wav_path),
        "sample_rate": sample_rate,
        "channels": channels,
        "sample_width_bytes": sample_width,
        "sample_format": sample_format,
        "duration_seconds": duration_seconds,
        "num_frames": num_frames,
        "is_silent": is_silent,
        "peak_linear": round(peak_linear, 6),
        "peak_dbfs": peak_dbfs,
        "true_peak_approx_dbfs": true_peak_approx_dbfs,
        "rms_dbfs": rms_dbfs,
        "integrated_lufs": integrated_lufs,
        "crest_factor_db": crest_factor_db,
        "clipped_samples": clipped_samples,
        "clipped_ratio": clipped_ratio,
        "stereo": stereo_info,
        "spectral_balance": spectral_balance,
        "warnings": warnings,
        "summary": summary,
    }


__all__ = [
    "AudioAnalysisError",
    "SPECTRAL_BANDS",
    "analyze_wav",
]
