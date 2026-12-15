"""
Layer: Media & Codec Utilities (depends ONLY on ``app.config``).
Owns: 16-bit PCM normalization/gain/RMS, streaming 24 kHz -> 16 kHz cubic
      resampler (``SmoothResampler24kTo16k``), IMA-ADPCM framing, and edge-TTS.
Called by: ``app.routes``, ``app.ws_gateway``, and ``server.py``.
"""

import audioop
import io
import os
import struct
import tempfile
import wave
from typing import Tuple

import edge_tts

try:
    import miniaudio
except (ImportError, OSError):  # Allows live Gemini server to start if _miniaudio DLL is blocked/missing.
    miniaudio = None

from app.config import IN_GAIN, _URL_RE, logger


def _clamp16(v: int) -> int:
    # Keep sample inside signed 16-bit PCM range (-32768 .. +32767) so it never wraps/clips
    return -32768 if v < -32768 else 32767 if v > 32767 else v


def process_audio_pcm(pcm_data: bytes, target_rms: float = 4000.0, silence_thresh: int = 30) -> bytes:
    """Gain-normalise soft speech and trim extreme edge silence (REST path)."""
    if len(pcm_data) < 4:
        return pcm_data
    count = len(pcm_data) // 2
    samples = list(struct.unpack(f"<{count}h", pcm_data[: count * 2]))

    start_idx = 0
    while start_idx < len(samples) and abs(samples[start_idx]) < silence_thresh:
        start_idx += 1
    end_idx = len(samples) - 1
    while end_idx > start_idx and abs(samples[end_idx]) < silence_thresh:
        end_idx -= 1
    trimmed = samples[start_idx:end_idx + 1] if start_idx < end_idx else samples

    rms = (sum(s * s for s in trimmed) / len(trimmed)) ** 0.5 if trimmed else 0.0
    if 10.0 < rms < target_rms:
        gain = min(target_rms / rms, 8.0)
        trimmed = [max(-32768, min(32767, int(s * gain))) for s in trimmed]
        logger.info(f"🔊 RMS boosted {rms:.1f} -> {rms * gain:.1f} (x{gain:.2f})")
    return struct.pack(f"<{len(trimmed)}h", *trimmed)


def pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000, channels: int = 1, sample_width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sample_width)
        w.setframerate(sample_rate)
        w.writeframes(pcm_data)
    return buf.getvalue()


class SmoothResampler24kTo16k:
    """
    Streaming 24kHz -> 16kHz resampler (3 in -> 2 out).
      out[0] = on-grid sample, lightly smoothed  (sm1 + 14*s0 + s1) / 16
      out[1] = midpoint of s1/s2, 4-point cubic   (-s0 + 9*s1 + 9*s2 - s3) / 16
    Keeps a 1-sample history and a 3-sample look-ahead across chunk boundaries so there
    are no discontinuities (the old version reused s2 as look-ahead => a tick every chunk).
    Why: Gemini outputs 24,000 Hz audio, while the ESP32 speaker plays 16,000 Hz.
    24000 / 16000 = 3 / 2, so every 3 input samples produce 2 smooth output samples.
    """

    def __init__(self, volume_scale: float = 0.46):
        self.volume_scale = volume_scale  # Scale down loudness so speaker DAC doesn't distort
        self.pending = bytearray()        # Holds leftover odd byte across network chunks
        self.buf = [0]                    # buf[0] is the sample *before* the next triplet
        self.last_out = 0                 # Remember last output sample for click-free fade-out

    def _run(self) -> list:
        buf, out, scale, p = self.buf, [], self.volume_scale, 1
        # Process 3 input samples at a time while keeping 1 behind and 3 ahead
        while p + 3 < len(buf):
            sm1, s0, s1, s2, s3 = buf[p - 1], buf[p], buf[p + 1], buf[p + 2], buf[p + 3]
            y0 = (sm1 + 14 * s0 + s1 + 8) >> 4
            y1 = (-s0 + 9 * s1 + 9 * s2 - s3 + 8) >> 4
            out.append(_clamp16(int(y0 * scale)))
            out.append(_clamp16(int(y1 * scale)))
            p += 3
        self.buf = buf[p - 1:]  # Keep trailing samples for the next chunk
        return out

    def process(self, chunk: bytes) -> bytes:
        # Feed raw 24 kHz PCM bytes in, get smooth 16 kHz PCM bytes out
        if not chunk:
            return b""
        self.pending.extend(chunk)
        n = len(self.pending) // 2  # Number of complete 16-bit samples available
        if n == 0:
            return b""
        self.buf.extend(struct.unpack(f"<{n}h", bytes(self.pending[: n * 2])))
        del self.pending[: n * 2]
        out = self._run()
        if not out:
            return b""
        self.last_out = out[-1]
        return struct.pack(f"<{len(out)}h", *out)

    def flush(self) -> bytes:
        # Called at end of reply: drain remaining samples, fade out smoothly, and pad silence
        out = []
        if len(self.buf) > 1:
            self.buf.extend([self.buf[-1]] * 3)   # pad look-ahead with last sample
            out = self._run()
        start = out[-1] if out else self.last_out
        if abs(start) > 10:                        # 32-sample fade-out (anti-pop)
            for k in range(1, 33):
                out.append(int(start * (32 - k) / 32.0))
        out.extend([0] * 128)                      # let DAC DMA drain
        self.pending.clear()
        self.buf = [0]
        self.last_out = 0
        return struct.pack(f"<{len(out)}h", *out)


_MOOD_PROSODY = {
    "celebratory": ("+4%", "+6Hz"),
    "calm_reassuring": ("-4%", "-2Hz"),
    "empathetic_gentle": ("-8%", "-4Hz"),
    "warm_clinical": ("+0%", "+0Hz"),
}


def _mp3_to_pcm16k(mp3_path: str) -> bytes:
    if miniaudio is None:
        raise RuntimeError("miniaudio is unavailable in this Python environment")
    decoded = miniaudio.decode_file(mp3_path)
    return miniaudio.convert_frames(
        decoded.sample_format, decoded.nchannels, decoded.sample_rate, bytes(decoded.samples),
        miniaudio.SampleFormat.SIGNED16, 1, 16000,
    )


async def text_to_pcm_16k(text: str, mood: str = "warm_clinical") -> bytes:
    """edge-tts (plain text + prosody params; the old code double-wrapped SSML => tags were spoken)."""
    if text:
        text = _URL_RE.sub("", text)
        if "RESOURCE_EXHAUSTED" in text or "spending cap" in text or "exceeded its monthly" in text:
            text = "Gemini API spending cap reached. Please check your API key quota."
    if not text or not text.strip():
        return b""

    voice = os.getenv("TTS_VOICE", "en-IN-NeerjaExpressiveNeural")
    rate, pitch = _MOOD_PROSODY.get(mood, _MOOD_PROSODY["warm_clinical"])

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        mp3_path = f.name
    try:
        try:
            await edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch).save(mp3_path)
        except Exception as e:
            logger.warning(f"TTS with prosody failed ({e}); retrying plain")
            await edge_tts.Communicate(text, voice=voice).save(mp3_path)
        pcm = _mp3_to_pcm16k(mp3_path)
        n = len(pcm) // 2
        samples = struct.unpack(f"<{n}h", pcm[: n * 2])
        return struct.pack(f"<{n}h", *[_clamp16(int(s * 0.85)) for s in samples])
    except Exception as err:
        logger.error(f"TTS conversion error: {err}", exc_info=True)
        return b""
    finally:
        if os.path.exists(mp3_path):
            os.remove(mp3_path)


def compute_pcm16_rms(raw: bytes) -> float:
    count = len(raw) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", raw[: count * 2])
    return (sum(s * s for s in samples) / count) ** 0.5


def boost_chunk_gain(raw: bytes, gain: float = IN_GAIN) -> bytes:
    count = len(raw) // 2
    if count == 0:
        return raw
    samples = struct.unpack(f"<{count}h", raw[: count * 2])
    return struct.pack(f"<{count}h", *[_clamp16(int(s * gain)) for s in samples])


def encode_ima_adpcm_frame(chunk: bytes, state: Tuple[int, int]) -> Tuple[bytes, Tuple[int, int]]:
    """Encode a 16-bit PCM chunk into a 4-byte-headered IMA-ADPCM frame."""
    # Pad to a 4-byte boundary (2 samples) so audioop.lin2adpcm never drops a trailing sample;
    # the 4-byte <hBB header carries (predictor, step_index, reserved=0) for ESP32 decoding.
    enc_in = chunk if (len(chunk) % 4 == 0) else (chunk + b"\x00" * (4 - (len(chunk) % 4)))
    pred, idx = state
    adpcm_bytes, next_state = audioop.lin2adpcm(enc_in, 2, (pred, idx))
    return struct.pack("<hBB", pred, idx, 0) + adpcm_bytes, next_state


def decode_ima_adpcm_frame(data: bytes) -> bytes:
    """Decode a 4-byte-headered IMA-ADPCM frame into 16-bit signed PCM."""
    # Each ESP32 ADPCM frame starts with <hBB (predictor, step_index, reserved).
    pred, idx, _ = struct.unpack("<hBB", data[:4])
    pcm, _ = audioop.adpcm2lin(data[4:], 2, (pred, idx))
    return pcm
