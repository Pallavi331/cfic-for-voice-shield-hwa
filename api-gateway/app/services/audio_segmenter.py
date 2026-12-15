"""Shared 5-second audio segmentation service."""

import io
import wave
from typing import List

from app.services.audio_window_buffer import AudioBufferError, AudioWindow, AudioWindowBuffer


def extract_pcm_from_wav(wav_bytes: bytes) -> bytes:
    """Extract raw PCM frames from a canonical WAV byte buffer."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.readframes(wf.getnframes())


def segment_canonical_audio(
    pcm_bytes: bytes,
    sample_rate: int = 16000,
    channels: int = 1,
    window_duration_seconds: float = 5.0,
) -> List[AudioWindow]:
    """Split canonical pcm_s16le audio into consecutive 5-second windows plus any final partial window."""
    if not pcm_bytes:
        raise AudioBufferError("EMPTY_AUDIO", "Audio payload is empty.")

    buf = AudioWindowBuffer(
        sample_rate=sample_rate,
        channels=channels,
        window_duration_seconds=window_duration_seconds,
    )
    windows = buf.append(pcm_bytes)
    tail = buf.flush()
    if tail is not None:
        windows.append(tail)
    return windows
