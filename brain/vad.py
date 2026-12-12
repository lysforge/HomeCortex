"""Neural Silero VAD (ONNX) endpointing engine with 600ms pre-roll & adaptive noise rejection.

Replaces error-prone cloud server_vad (which clips Chinese short utterances) and pure-RMS
heuristics (which false-trigger on claps/TV/door bangs). Runs Silero VAD ONNX (~1ms per
32ms frame on CPU) combined with a near-field energy gate so distant room chatter never
triggers bogus follow-up turns.
"""

from __future__ import annotations

import array
import collections
import logging
import math
import sys
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("realtime.vad")

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32ms @ 16kHz (required by Silero VAD v5/v6)
FRAME_BYTES = FRAME_SAMPLES * 2  # 1024 bytes S16_LE
PRE_ROLL_BYTES = SAMPLE_RATE * 2 * 600 // 1000  # 600ms pre-speech ring buffer


def pcm16_rms(chunk: bytes) -> float:
    """Fast stdlib RMS for 16-bit little-endian mono PCM."""
    n = len(chunk) // 2
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(chunk[: n * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    total = sum(s * s for s in samples)
    return math.sqrt(total / n)


class _SileroBackend:
    """Per-session isolated Silero VAD ONNX wrapper (gracefully disabled if package absent)."""

    def __init__(self) -> None:
        self._model = None
        self._np = None
        self._torch = None
        self.available = False
        try:
            import numpy as np
            import torch
            from silero_vad import load_silero_vad

            self._np = np
            self._torch = torch
            self._model = load_silero_vad(onnx=True)
            self._model.reset_states()
            self.available = True
        except Exception as e:
            log.warning("Silero VAD ONNX unavailable, falling back to energy VAD: %s", e)

    def reset(self) -> None:
        if self._model is not None:
            try:
                self._model.reset_states()
            except Exception:
                pass

    def speech_prob(self, frame_bytes: bytes) -> float:
        if not self.available or self._model is None or len(frame_bytes) != FRAME_BYTES:
            return -1.0
        arr = self._np.frombuffer(frame_bytes, dtype=self._np.int16).astype(self._np.float32) / 32768.0
        tensor = self._torch.from_numpy(arr)
        return float(self._model(tensor, SAMPLE_RATE).item())


@dataclass
class VadEvent:
    kind: str  # "none" | "started" | "speaking" | "stopped" | "noise_reset"
    pcm: bytes = b""
    voiced_frames: int = 0
    peak_rms: float = 0.0
    noise_floor: float = 0.0


class SileroVadDetector:
    """Stateful streaming endpoint detector for one turn (supports both wakeup and followup)."""

    def __init__(
        self,
        *,
        backend: Optional[_SileroBackend] = None,
        silence_ms: int = 750,
        max_speech_sec: float = 14.0,
    ) -> None:
        self._backend = backend if backend is not None else _SileroBackend()
        self.silence_frames_target = max(8, int(round(silence_ms / 32.0)))
        self.max_total_bytes = int(SAMPLE_RATE * 2 * max_speech_sec)

        self.activation: str = "wakeup"
        self.speech_started: bool = False
        self.rem_buf = bytearray()
        self.pre_roll: collections.deque[bytes] = collections.deque()
        self.pre_roll_bytes: int = 0
        self.noise_floor: float = 130.0
        self.onset_frames: int = 0
        self.voiced_frames: int = 0
        self.silence_frames: int = 0
        self.peak_rms: float = 0.0
        self.total_speech_bytes: int = 0

    @property
    def uses_neural(self) -> bool:
        return bool(self._backend.available)

    def reset(self, activation: str = "wakeup") -> None:
        self.activation = activation
        self.speech_started = False
        self.rem_buf.clear()
        self.pre_roll.clear()
        self.pre_roll_bytes = 0
        self.noise_floor = 130.0
        self.onset_frames = 0
        self.voiced_frames = 0
        self.silence_frames = 0
        self.peak_rms = 0.0
        self.total_speech_bytes = 0
        self._backend.reset()

    def _frame_is_voiced(self, frame: bytes, rms: float, *, onset: bool) -> tuple[bool, float]:
        prob = self._backend.speech_prob(frame)
        is_followup = self.activation == "followup"

        if prob >= 0.0:
            if onset:
                if is_followup:
                    # Combine neural human-speech confidence with near-field energy gate
                    # so claps/TV effects (low prob) AND distant room chatter (low RMS) are both ignored.
                    rms_gate = max(360.0, self.noise_floor * 2.4)
                    voiced = (prob >= 0.58 and rms >= rms_gate) or (prob >= 0.80 and rms >= 280.0)
                else:
                    # Wakeup one-shot: user just woke the speaker, stay sensitive
                    voiced = (prob >= 0.38 and rms >= 180.0) or (prob >= 0.65)
            else:
                # Hysteresis while already speaking: preserve soft sentence endings!
                voiced = prob >= 0.30
            return voiced, prob

        # Pure-RMS fallback (used only in local unit tests when silero_vad is absent)
        if onset:
            th = max(480.0, self.noise_floor * 3.0) if is_followup else max(280.0, self.noise_floor * 2.4)
            return rms >= th, -1.0
        stop_th = max(200.0, min(500.0, self.noise_floor * 1.65))
        return rms >= stop_th, -1.0

    def feed(self, chunk: bytes) -> list[VadEvent]:
        """Feed arbitrary PCM16 16kHz bytes; returns ordered VadEvents."""
        if not chunk:
            return []
        events: list[VadEvent] = []
        self.rem_buf.extend(chunk)

        while len(self.rem_buf) >= FRAME_BYTES:
            frame = bytes(self.rem_buf[:FRAME_BYTES])
            del self.rem_buf[:FRAME_BYTES]
            rms = pcm16_rms(frame)

            if not self.speech_started:
                self.pre_roll.append(frame)
                self.pre_roll_bytes += FRAME_BYTES
                while self.pre_roll_bytes > PRE_ROLL_BYTES and len(self.pre_roll) > 1:
                    old = self.pre_roll.popleft()
                    self.pre_roll_bytes -= len(old)

                voiced, prob = self._frame_is_voiced(frame, rms, onset=True)
                if voiced:
                    self.onset_frames += 1
                    if rms > self.peak_rms:
                        self.peak_rms = rms
                else:
                    self.onset_frames = 0
                    self.noise_floor = max(40.0, min(420.0, self.noise_floor * 0.88 + rms * 0.12))

                need_frames = 3 if self.activation == "followup" else 2
                fast_trigger = (prob >= 0.85 and rms >= 700.0 and self.onset_frames >= 2) if self.activation == "followup" else (prob >= 0.70 and self.onset_frames >= 1)
                if self.onset_frames >= need_frames or fast_trigger:
                    self.speech_started = True
                    self.voiced_frames = self.onset_frames
                    self.silence_frames = 0
                    pre_pcm = b"".join(self.pre_roll)
                    self.pre_roll.clear()
                    self.pre_roll_bytes = 0
                    self.total_speech_bytes = len(pre_pcm)
                    events.append(
                        VadEvent(
                            kind="started",
                            pcm=pre_pcm,
                            voiced_frames=self.voiced_frames,
                            peak_rms=self.peak_rms,
                            noise_floor=self.noise_floor,
                        )
                    )
                continue

            # Speech already started
            self.total_speech_bytes += FRAME_BYTES
            if rms > self.peak_rms:
                self.peak_rms = rms
            voiced, _ = self._frame_is_voiced(frame, rms, onset=False)
            if voiced:
                self.voiced_frames += 1
                self.silence_frames = 0
            else:
                self.silence_frames += 1

            events.append(
                VadEvent(
                    kind="speaking",
                    pcm=frame,
                    voiced_frames=self.voiced_frames,
                    peak_rms=self.peak_rms,
                    noise_floor=self.noise_floor,
                )
            )

            if self.silence_frames >= self.silence_frames_target or self.total_speech_bytes >= self.max_total_bytes:
                # Reject brief isolated non-utterance bursts in followup (< ~256ms voiced OR faint distant murmur)
                if self.activation == "followup" and (self.voiced_frames < 8 or self.peak_rms < 550.0):
                    vf, pr, nf = self.voiced_frames, self.peak_rms, self.noise_floor
                    self.speech_started = False
                    self.onset_frames = 0
                    self.voiced_frames = 0
                    self.silence_frames = 0
                    self.peak_rms = 0.0
                    self.total_speech_bytes = 0
                    self._backend.reset()
                    events.append(VadEvent(kind="noise_reset", voiced_frames=vf, peak_rms=pr, noise_floor=nf))
                else:
                    events.append(
                        VadEvent(
                            kind="stopped",
                            voiced_frames=self.voiced_frames,
                            peak_rms=self.peak_rms,
                            noise_floor=self.noise_floor,
                        )
                    )
                    break

        return events

    def flush_pre_roll_if_wakeup(self) -> bytes:
        """Recover ultra-short one-shot wakeup utterance if capture ended before onset completed."""
        if self.speech_started or self.activation != "wakeup":
            return b""
        buf = b"".join(self.pre_roll) + bytes(self.rem_buf)
        self.pre_roll.clear()
        self.pre_roll_bytes = 0
        self.rem_buf.clear()
        if len(buf) >= 6400 and pcm16_rms(buf) >= 220.0:
            self.speech_started = True
            self.voiced_frames = max(self.voiced_frames, 6)
            self.peak_rms = max(self.peak_rms, pcm16_rms(buf))
            return buf
        return b""
