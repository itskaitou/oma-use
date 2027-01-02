#!/usr/bin/env python3
"""Always-open silent voice channel for oma-use (`oma-use voice`).

Key properties:
- 100% provider-agnostic & local-first: reads `[voice]` from ~/.config/oma-use/config.toml
  (supports any OpenAI-compatible `/v1/audio/transcriptions` or local whisper/ASR `/inference` server).
- Continuous microphone capture (`pw-record` with `arecord` fallback) + low-latency
  PCM16 energy VAD endpointer (`vad_silence_ms = 350` default).
- Natural routing into single-desktop `oma-use run` (`--bg` default or `--live`) OR
  multi-desktop `oma-use swarm`, with mid-flight steering and <100 ms spoken "stop" preemption.
- STRICTLY ZERO TTS (never talks back). All feedback is written silently on screen via
  click-through Wayland Layer-Shell annotations (`oma-use annotate` / `annotate.show`).
"""
from __future__ import annotations

import argparse
import array
import collections
import contextlib
import dataclasses
import importlib.machinery
import importlib.util
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import oma_use_approval as approval  # noqa: E402
from oma_use_cdp_live import PageAhead, _is_browser_window, find_live_cdp_tab, run_live_cdp_goal  # noqa: E402
from oma_use_native_live import desktop_command, pick_window, run_live_native_goal, window_match  # noqa: E402
from oma_use_recorder import LiveSessionRecorder, get_active_recorder, set_active_recorder  # noqa: E402
import oma_use_understand as understand  # noqa: E402
from oma_use_second_opinion import for_tasks  # noqa: E402
from oma_use_turns import Turn, TurnMemory  # noqa: E402
from oma_use_world import load_world_config  # noqa: E402
from oma_use_runner import (  # noqa: E402
    SAFETY_MODES,
    extract_json_object,
    load_safety_mode,
    load_vlm_config,
    run_goal,
    save_safety_mode,
)
from oma_use_telemetry import LatencyClocks, log_event, slot_log_path, update_bar_status  # noqa: E402
from oma_use_tile_ui import build_layout_arrange_spec  # noqa: E402
from oma_used_factory import compute_grid, load_swarm_config  # noqa: E402
from oma_used_hud import NOTE_MAX, layer_shell_available  # noqa: E402

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320 samples
FRAME_BYTES = FRAME_SAMPLES * 2  # 640 bytes (PCM16 mono)

# Mid-utterance stop probe: how much speech it needs, and how often it may run
PROBE_MIN_SPEECH_MS = 220.0
PROBE_INTERVAL_S = 0.24
# The first 300-400 ms of "start the video" can transcribe as "Stop". One early probe is therefore only a hint:
# it counts once the speaker pauses this long, or once this much more speech still reads as a stop. The pause has to be
# longer than the closure inside "stock prices" and "stop press" (up to 180 ms), where the words so far also read as "Stop".
PROBE_PAUSE_MS = 220.0
PROBE_AGREE_MS = 200.0

# A pause this long may be the end of the utterance: find out what the words so far mean while the silence runs out
GUESS_PAUSE_MS = 150.0
GUESS_WAIT_S = 0.6  # how long the finished utterance waits for an answer that was asked for in the pause
PAGE_AGE_S = 1.0  # in that pause, read the page again when the last read is older than this
WORD_TAIL_MS = 100  # quiet right after speech that still belongs to the last word

_FILLER_PHRASES = frozenset({
    "alright", "all right", "okay", "ok", "yeah", "yep", "yup", "yes", "nah",
    "hmm", "hm", "um", "uh", "huh", "oh", "ah", "cool", "nice", "great",
    "thanks", "thank you", "hello", "hey", "hi", "well", "so", "right",
    "never mind", "nevermind", "nothing",
})


def _is_filler_utterance(text: str) -> bool:
    norm = re.sub(r"[^a-z0-9\s]", "", (text or "").lower()).strip()
    norm = " ".join(norm.split())
    return (len(norm) < 2) or (norm in _FILLER_PHRASES)


_STOP_PHRASES = frozenset({
    "stop",
    "stop it",
    "stop now",
    "stop everything",
    "stop all",
    "pause",
    "pause it",
    "pause all",
    "halt",
    "halt all",
    "cancel",
    "cancel it",
    "cancel all",
    "abort",
    "abort all",
    "freeze",
    "wait stop",
    "never mind",
    "nevermind",
    "quit",
})

_GLOBAL_STOP_PHRASES = frozenset({
    "stop all",
    "stop everything",
    "stop all tiles",
    "pause all",
    "pause everything",
    "cancel all",
    "cancel everything",
    "halt all",
    "abort all",
    "stop the swarm",
    "stop swarm",
    "close all",
    "close everything",
    "close swarm",
    "close the swarm",
    "close all tiles",
    "clear swarm",
    "clear the swarm",
    "clear all",
    "shut down swarm",
    "kill all",
})

_SWARM_PREFIX_RE = re.compile(r"^(?:swarm|in\s+parallel|parallel)\s*[:,-]?\s+(.+)$", re.I)
_GLOBAL_SPAWN_RE = re.compile(
    r"^(?:open|spawn|start|launch|add)\s+(\d+|two|three|four|five|six|seven|eight|more)\s+(?:more\s+)?(?:slots?|desktops?|windows?|agents?|tabs?)?\s*(.*)$",
    re.I,
)
_SLOT_APP_ID_RE = re.compile(r"^dev\.omause\.slot\.?(\d+)$", re.I)
_SLOT_TITLE_RE = re.compile(r"oma-use-(?:tile-)?slot-(\d+)\b", re.I)
_GRID_APP_ID_RE = re.compile(r"^dev\.omause\.(factory|swarm)(?:\.(m\d+))?$", re.I)

_WORD_NUMS = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
}


@dataclasses.dataclass
class VoiceConfig:
    asr_url: str = ""
    asr_fallback_url: str = ""
    asr_model: str = "whisper-1"
    asr_api_key: str = ""
    vad_silence_ms: int = 350
    pre_roll_ms: int = 500  # sound kept from before speech was noticed, so a soft first syllable is not cut off
    speculative: bool = True  # live mode: read the page and work out the words while the last silence runs out; never acts early
    idle_timeout_s: float = 120.0
    mic_device: str = ""
    vad_rms_threshold: int = 420
    min_speech_ms: int = 180
    max_utterance_s: float = 20.0
    hold_threshold_ms: float = 250.0
    on_press_cancel_cmd: str = ""
    mute_check_cmd: str = ""
    annotate: bool = True
    pointer_aware: bool = True
    default_mode: str = "swarm"
    step_delay_ms: int = 0  # pause between live actions; spoken "slower" and "faster" move it for the session
    understand: bool = True  # ask the text model what an utterance means; off = the built-in rules only
    live_native_fallback: bool = True  # live mode: with no web page in front, act in the native app that is, with the real mouse and keyboard
    record_video: bool = False  # film the whole monitor during a live session; everything else is recorded either way
    tts_enabled: bool = False  # Always False — oma-use voice never speaks back.


def _load_config_toml(config_path: str | None = None) -> dict:
    cfg_file = config_path or os.environ.get(
        "OMA_USE_CONFIG",
        os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "oma-use", "config.toml"),
    )
    if cfg_file and os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "rb") as fh:
                parsed = tomllib.load(fh)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def load_voice_config(config_path: str | None = None) -> VoiceConfig:
    """Load [voice] settings from ~/.config/oma-use/config.toml with OMA_USE_* env overrides."""
    raw = _load_config_toml(config_path)
    sec = raw.get("voice") if isinstance(raw.get("voice"), dict) else {}

    def _get(env_k: str, key: str, default):
        v = os.environ.get(env_k)
        if v is not None and v != "":
            return v
        if key in sec and sec[key] not in (None, ""):
            return sec[key]
        return default

    vad_silence = int(float(_get("OMA_USE_VAD_SILENCE_MS", "vad_silence_ms", 350)))
    vad_silence = max(100, min(3000, vad_silence))

    pre_roll = max(0, min(2000, int(float(_get("OMA_USE_PRE_ROLL_MS", "pre_roll_ms", 500)))))
    speculative = str(_get("OMA_USE_SPECULATIVE", "speculative", True)).strip().lower() not in ("0", "false", "no", "off")

    idle_timeout = float(_get("OMA_USE_VOICE_IDLE_TIMEOUT", "idle_timeout_s", 120.0))
    idle_timeout = max(0.0, min(3600.0, idle_timeout))

    vad_rms = int(float(_get("OMA_USE_VAD_RMS", "vad_rms_threshold", 420)))
    vad_rms = max(50, min(10000, vad_rms))

    min_speech = int(float(_get("OMA_USE_VAD_MIN_SPEECH_MS", "min_speech_ms", 180)))
    min_speech = max(60, min(2000, min_speech))

    max_utt = float(_get("OMA_USE_VOICE_MAX_UTTERANCE_S", "max_utterance_s", 20.0))
    max_utt = max(2.0, min(60.0, max_utt))

    hold_ms = float(_get("OMA_USE_VOICE_HOLD_MS", "hold_threshold_ms", 250.0))
    hold_ms = max(80.0, min(2000.0, hold_ms))

    ann_raw = sec.get("annotate", True)
    annotate = ann_raw if isinstance(ann_raw, bool) else str(ann_raw).strip().lower() not in ("0", "false", "no", "off")
    pa_raw = sec.get("pointer_aware", True)
    pointer_aware = pa_raw if isinstance(pa_raw, bool) else str(pa_raw).strip().lower() not in ("0", "false", "no", "off")
    step_delay = max(0, min(understand.MAX_PACE_MS, int(float(_get("OMA_USE_STEP_DELAY_MS", "step_delay_ms", 0)))))
    ask_model = str(_get("OMA_USE_UNDERSTAND", "understand", True)).strip().lower() not in ("0", "false", "no", "off")
    native = str(_get("OMA_USE_LIVE_NATIVE_FALLBACK", "live_native_fallback", True)).strip().lower() not in ("0", "false", "no", "off")
    record_video = str(_get("OMA_USE_RECORD_VIDEO", "record_video", False)).strip().lower() in ("1", "true", "yes", "on")
    raw_mode = str(_get("OMA_USE_VOICE_MODE", "mode", "swarm")).strip().lower()
    default_mode = raw_mode if raw_mode in ("live", "swarm", "bg") else "swarm"

    return VoiceConfig(
        asr_url=str(_get("OMA_USE_ASR_URL", "asr_url", "")).strip(),
        asr_fallback_url=str(_get("OMA_USE_ASR_FALLBACK_URL", "asr_fallback_url", "")).strip(),
        asr_model=str(_get("OMA_USE_ASR_MODEL", "asr_model", "whisper-1")).strip(),
        asr_api_key=str(_get("OMA_USE_ASR_API_KEY", "asr_api_key", "")).strip(),
        vad_silence_ms=vad_silence,
        pre_roll_ms=pre_roll,
        speculative=speculative,
        idle_timeout_s=idle_timeout,
        mic_device=str(_get("OMA_USE_MIC_DEVICE", "mic_device", "")).strip(),
        vad_rms_threshold=vad_rms,
        min_speech_ms=min_speech,
        max_utterance_s=max_utt,
        hold_threshold_ms=hold_ms,
        on_press_cancel_cmd=str(_get("OMA_USE_VOICE_CANCEL_CMD", "on_press_cancel_cmd", "")).strip(),
        mute_check_cmd=str(_get("OMA_USE_VOICE_MUTE_CHECK_CMD", "mute_check_cmd", "")).strip(),
        annotate=annotate,
        pointer_aware=pointer_aware,
        default_mode=default_mode,
        step_delay_ms=step_delay,
        understand=ask_model,
        live_native_fallback=native,
        record_video=record_video,
        tts_enabled=False,
    )


def pcm16_rms(frame: bytes) -> float:
    """Compute root-mean-square amplitude of a 16-bit signed little-endian PCM frame."""
    n = len(frame) // 2
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(frame[: n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    total = sum(s * s for s in samples)
    return math.sqrt(total / n)


def pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw mono 16-bit PCM bytes in a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class EnergyVAD:
    """Low-latency PCM16 adaptive-noise-floor VAD endpointer with pre-roll and speech-onset callback."""

    def __init__(
        self,
        rms_threshold: int = 420,
        silence_ms: int = 350,
        min_speech_ms: int = 180,
        max_utterance_s: float = 12.0,
        pre_roll_ms: int = 500,
        frame_ms: int = FRAME_MS,
        on_onset=None,
    ) -> None:
        self.rms_threshold = max(50, int(rms_threshold))
        self.frame_ms = max(10, int(frame_ms))
        self.silence_frames = max(1, int(math.ceil(silence_ms / self.frame_ms)))
        # Adaptive Speak-and-Go: longer multi-word sentences (>=650ms) get extra pause headroom (~620ms)
        # so natural mid-sentence breaths never split one instruction into two colliding runs.
        self.long_silence_frames = max(self.silence_frames, int(math.ceil(max(silence_ms, 620) / self.frame_ms)))
        self.long_speech_frames = max(self.silence_frames + 1, int(math.ceil(650.0 / self.frame_ms)))
        self.min_speech_frames = max(1, int(math.ceil(min_speech_ms / self.frame_ms)))
        self.max_frames = max(self.min_speech_frames + 2, int(math.ceil((max_utterance_s * 1000.0) / self.frame_ms)))
        self._on_onset = on_onset
        self._pre_roll: collections.deque[bytes] = collections.deque(
            maxlen=max(1, int(math.ceil(pre_roll_ms / self.frame_ms)))
        )
        self._recent_rms: collections.deque[float] = collections.deque(maxlen=75)  # ~1.5s rolling window
        self._noise_floor: float = 0.0
        self._noise_seeded: bool = False
        self._active = False
        self._speech_frames = 0
        self._trailing_silence = 0
        self._peak_rms: float = 0.0
        self._buf: list[bytes] = []
        self._buf_lead = 0  # frames at the start of _buf from before the onset; they do not count towards the longest utterance
        self.last_endpoint_ms: float = 0.0  # trailing silence spent before the last emitted utterance

    @property
    def is_speaking(self) -> bool:
        return self._active

    @property
    def speech_ms(self) -> float:
        """Voiced milliseconds in the utterance being captured (0 when idle)."""
        return float(self._speech_frames * self.frame_ms) if self._active else 0.0

    @property
    def pause_ms(self) -> float:
        """Silence since the last voiced frame of the utterance being captured (0 when idle)."""
        return float(self._trailing_silence * self.frame_ms) if self._active else 0.0

    def peek_wav(self, min_speech_ms: float = 220.0) -> bytes | None:
        """WAV of the utterance so far, without consuming it; None until enough speech is buffered."""
        if not self._active or self.speech_ms < min_speech_ms:
            return None
        return pcm16_to_wav(b"".join(self._buf))

    def _thresholds(self) -> tuple[float, float]:
        # Dual-threshold hysteresis relative to live ambient noise floor (handles noisy AEC mics cleanly)
        nf = self._noise_floor
        start_t = max(float(self.rms_threshold), nf * 1.95 + 240.0)
        keep_t = max(float(self.rms_threshold) * 0.78, nf * 1.38 + 140.0)
        return start_t, keep_t

    def _update_noise_floor(self, rms: float, active: bool) -> None:
        self._recent_rms.append(rms)
        if not self._noise_seeded:
            self._noise_floor = rms
            self._noise_seeded = True
            return
        if not active:
            # Fast drop when room gets quiet; steady rise to absorb constant AEC / music floor
            alpha = 0.22 if rms < self._noise_floor else 0.08
            self._noise_floor = (1.0 - alpha) * self._noise_floor + alpha * rms
        elif len(self._recent_rms) >= 25:
            # Even if triggered on ambient noise, track the lower 20th percentile so VAD can never latch forever
            srt = sorted(self._recent_rms)
            p20 = srt[max(0, int(len(srt) * 0.20))]
            if p20 > self._noise_floor:
                self._noise_floor = 0.90 * self._noise_floor + 0.10 * p20
            else:
                self._noise_floor = 0.85 * self._noise_floor + 0.15 * p20

    def feed(self, frame: bytes) -> bytes | None:
        """Feed one 20ms PCM16 frame. Fires on_onset at speech start; returns WAV bytes when utterance ends."""
        rms = float(pcm16_rms(frame))
        if not self._noise_seeded:
            self._noise_floor = rms
            self._noise_seeded = True
            self._recent_rms.append(rms)
            self._pre_roll.append(frame)
            return None
        start_t, keep_t = self._thresholds()

        if not self._active:
            self._pre_roll.append(frame)
            if rms >= start_t:
                self._active = True
                self._speech_frames = 1
                self._trailing_silence = 0
                self._peak_rms = rms
                self._buf = list(self._pre_roll)
                self._buf_lead = len(self._buf) - 1
                if self._on_onset is not None:
                    try:
                        self._on_onset()
                    except Exception:
                        pass
            else:
                self._update_noise_floor(rms, active=False)
            return None

        self._buf.append(frame)
        if rms > self._peak_rms:
            self._peak_rms = rms
        self._update_noise_floor(rms, active=True)
        _, keep_t = self._thresholds()
        # Drop back to silence when energy falls below adaptive release floor OR well below peak speech
        eff_keep = max(keep_t, self._peak_rms * 0.28)
        if rms >= eff_keep:
            self._speech_frames += 1
            self._trailing_silence = 0
        else:
            self._trailing_silence += 1

        needed_silence = self.long_silence_frames if self._speech_frames >= self.long_speech_frames else self.silence_frames
        reached_end = self._trailing_silence >= needed_silence
        reached_cap = len(self._buf) - self._buf_lead >= self.max_frames
        if reached_end or reached_cap:
            pcm = b"".join(self._buf)
            speech_cnt = self._speech_frames
            self.last_endpoint_ms = float(self._trailing_silence * self.frame_ms)
            quiet = self._buf[len(self._buf) - self._trailing_silence:][int(math.ceil(WORD_TAIL_MS / self.frame_ms)):]
            self.reset()
            self._pre_roll.extend(quiet)  # the next words may follow at once; their soft start can be in here, spoken words cannot
            if speech_cnt >= self.min_speech_frames:
                return pcm16_to_wav(pcm)
        return None

    def flush(self) -> bytes | None:
        """Flush any buffered speech on shutdown/EOF."""
        if not self._active:
            return None
        pcm = b"".join(self._buf)
        speech_cnt = self._speech_frames
        self.reset()
        if speech_cnt >= self.min_speech_frames:
            return pcm16_to_wav(pcm)
        return None

    def reset(self) -> None:
        self._active = False
        self._speech_frames = 0
        self._trailing_silence = 0
        self._peak_rms = 0.0
        self._buf.clear()
        self._buf_lead = 0
        self._pre_roll.clear()


def resolve_asr_endpoint(base_url: str) -> str:
    """Resolve configured ASR base URL to a concrete multipart transcription endpoint."""
    u = (base_url or "").strip().rstrip("/")
    if not u:
        return ""
    low = u.lower()
    if low.endswith("/inference") or low.endswith("/transcribe") or low.endswith("/audio/transcriptions"):
        return u
    if low.endswith("/v1"):
        return u + "/audio/transcriptions"
    return u + "/v1/audio/transcriptions"


def _encode_multipart(fields: dict[str, str], file_field: str, filename: str, content_type: str, data: bytes) -> tuple[bytes, str]:
    boundary = f"----oma-use-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    parts.append(data)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class ASRClient:
    """Provider-agnostic HTTP multipart ASR client (OpenAI /v1/audio/transcriptions & local /inference)."""

    def __init__(self, cfg: VoiceConfig, timeout_s: float = 15.0) -> None:
        self.cfg = cfg
        self.timeout_s = float(timeout_s)

    def _post_wav(self, endpoint: str, wav_bytes: bytes) -> dict:
        fields: dict[str, str] = {}
        if self.cfg.asr_model:
            fields["model"] = self.cfg.asr_model
        body, ctype = _encode_multipart(fields, "file", "utterance.wav", "audio/wav", wav_bytes)
        headers = {"Content-Type": ctype}
        if self.cfg.asr_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.asr_api_key}"
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
        asr_ms = round((time.monotonic() - t0) * 1000.0, 2)
        text = ""
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                text = str(obj.get("text") or obj.get("transcript") or "").strip()
            else:
                text = str(obj).strip()
        except Exception:
            text = raw
        return {"text": text, "asr_ms": asr_ms, "endpoint": endpoint}

    def transcribe_wav(self, wav_bytes: bytes) -> dict:
        primary = resolve_asr_endpoint(self.cfg.asr_url)
        fallback = resolve_asr_endpoint(self.cfg.asr_fallback_url)
        if not primary and not fallback:
            err = "No ASR endpoint configured. Set [voice].asr_url in ~/.config/oma-use/config.toml or OMA_USE_ASR_URL."
            log_event("voice.asr", audio_bytes=len(wav_bytes or b""), error=err)
            raise RuntimeError(err)
        endpoints = [ep for ep in (primary, fallback) if ep]
        pcm_rms = round(pcm16_rms(wav_bytes[44:]) if len(wav_bytes or b"") > 44 else 0.0, 1)
        last_exc: Exception | None = None
        for idx, ep in enumerate(endpoints):
            try:
                res = self._post_wav(ep, wav_bytes)
                if idx > 0:
                    res["fallback_used"] = True
                log_event(
                    "voice.asr",
                    audio_bytes=len(wav_bytes or b""),
                    rms=pcm_rms,
                    endpoint=ep,
                    fallback_used=bool(idx > 0),
                    latency_ms=res.get("asr_ms"),
                    transcript=str(res.get("text") or ""),
                )
                return res
            except Exception as exc:
                last_exc = exc
                log_event(
                    "voice.asr",
                    audio_bytes=len(wav_bytes or b""),
                    rms=pcm_rms,
                    endpoint=ep,
                    fallback_used=bool(idx > 0),
                    error=str(exc)[:180],
                )
        assert last_exc is not None
        raise last_exc


def detect_mic_command(mic_device: str = "") -> list[str] | None:
    """Return continuous 16kHz mono PCM16 mic capture command (`pw-record` preferred, `arecord` fallback)."""
    pw = shutil.which("pw-record")
    if pw:
        cmd = [pw, "--raw", "--latency=20ms", "--format=s16", f"--rate={SAMPLE_RATE}", "--channels=1"]
        if mic_device:
            cmd.append(f"--target={mic_device}")
        cmd.append("-")
        return cmd
    ar = shutil.which("arecord")
    if ar:
        cmd = [ar, "-q", "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1", "-t", "raw"]
        if mic_device:
            cmd.extend(["-D", mic_device])
        cmd.append("-")
        return cmd
    return None


def _norm_cmd(text: str) -> str:
    norm = re.sub(r"[^a-z0-9\s]+", " ", (text or "").lower()).strip()
    return re.sub(r"\s+", " ", norm)


def is_stop_command(text: str) -> bool:
    """Return True if spoken utterance is an immediate stop/cancel/pause preemption command."""
    norm = _norm_cmd(text)
    if not norm:
        return False
    if norm in _STOP_PHRASES:
        return True
    words = norm.split()
    if len(words) <= 3 and words[0] in ("stop", "halt", "cancel", "abort", "pause"):
        return True
    return understand.only_stop(text)  # "okay, stop, stop, stop", any number of times


def is_clear_stop(text: str) -> bool:
    """A stop that can only be meant for us. "Stop the video" is not: it may be about the page."""
    return _norm_cmd(text) in _STOP_PHRASES or is_global_stop_command(text) or understand.only_stop(text)


_STOP_FILLER_WORDS = frozenset({
    "stop", "halt", "cancel", "abort", "pause", "it", "that", "this", "now", "please", "just", "ok", "okay", "no", "wait",
})


def _is_only_stop_words(text: str) -> bool:
    """True for longer repeats like 'stop stop please stop it' that carry no other instruction."""
    words = _norm_cmd(text).split()
    return bool(words) and all(w in _STOP_FILLER_WORDS for w in words)


def is_global_stop_command(text: str) -> bool:
    """Return True if utterance explicitly stops/cancels/pauses ALL slots globally."""
    norm = _norm_cmd(text)
    if not norm:
        return False
    if norm in _GLOBAL_STOP_PHRASES:
        return True
    words = norm.split()
    return len(words) <= 4 and words[0] in ("stop", "halt", "cancel", "abort", "pause") and any(
        w in ("all", "everything", "swarm") for w in words[1:]
    )


def _parse_global_spawn(text: str) -> dict | None:
    """Detect short homogeneous global swarm spawn commands like 'open 3 more slots...' (not rich numbered multi-task plans)."""
    clean = (text or "").strip()
    # Rich numbered or long multi-site prompts belong to plan_swarm_tasks(), never homogeneous cloning!
    if re.search(r"\b1\)\s+.*\b2\)", clean) or len(clean) > 100:
        return None
    m = _GLOBAL_SPAWN_RE.match(clean)
    if not m:
        return None
    raw_n = m.group(1).lower()
    if raw_n == "more":
        count = 2
    elif raw_n.isdigit():
        count = max(1, min(16, int(raw_n)))
    else:
        count = _WORD_NUMS.get(raw_n, 1)
    rest = (m.group(2) or "").strip(" :,-.")
    tasks = [
        p.strip(" ,.;:")
        for p in re.split(r"\s*(?:;|\band\s+also\b|\balso\s+in\s+parallel\b)\s*", rest, flags=re.I)
        if p.strip(" ,.;:")
    ]
    if not tasks:
        tasks = [f"wait 1s" for _ in range(count)]
    elif len(tasks) == 1 and count > 1:
        tasks = [tasks[0] for _ in range(count)]
    return {"count": count, "tasks": tasks}


def _window_box(w: dict) -> tuple[int, int, int, int] | None:
    at = w.get("at")
    sz = w.get("size")
    if isinstance(at, (list, tuple)) and len(at) >= 2 and isinstance(sz, (list, tuple)) and len(sz) >= 2:
        return (int(at[0]), int(at[1]), int(sz[0]), int(sz[1]))
    rect = w.get("rect")  # what the daemon's own state has
    if isinstance(rect, (list, tuple)) and len(rect) >= 4:
        return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    if all(k in w for k in ("x", "y", "width", "height")):
        return (int(w["x"]), int(w["y"]), int(w["width"]), int(w["height"]))
    return None


def _active_workspace_ids(live_state: dict) -> set[int]:
    ids: set[int] = set()
    for m in live_state.get("monitors") or []:
        aw = m.get("activeWorkspace")
        if isinstance(aw, dict) and aw.get("id") is not None:
            ids.add(int(aw["id"]))
        elif isinstance(aw, int):
            ids.add(aw)
        elif m.get("active_workspace") is not None:
            ids.add(int(m["active_workspace"]))
    aw_top = live_state.get("activeWorkspace") or live_state.get("active_workspace")
    if isinstance(aw_top, dict) and aw_top.get("id") is not None:
        ids.add(int(aw_top["id"]))
    elif isinstance(aw_top, int):
        ids.add(aw_top)
    return ids


def resolve_pointer_target(live_state: dict, swarm_status: dict | None = None) -> dict | None:
    """Resolve the exact target under the live Wayland cursor in <1 ms.

    Supports:
      Case A: `oma-use swarm --tile` frameless per-slot window (`dev.omause.slot.<N>` or title tag)
      Case B: Single-window Swarm grid (`dev.omause.factory` / `dev.omause.swarm` / `.m2`)
      Case C: Any regular live Hyprland desktop window
    """
    if not isinstance(live_state, dict):
        return None
    cur = live_state.get("cursor")
    if not isinstance(cur, dict) or cur.get("x") is None or cur.get("y") is None:
        return None
    cx, cy = int(cur["x"]), int(cur["y"])
    active_ws = _active_workspace_ids(live_state)

    hits: list[tuple[tuple[int, int, int, int], dict, tuple[int, int, int, int]]] = []
    for w in live_state.get("windows") or []:
        if not isinstance(w, dict):
            continue
        if w.get("mapped") is False or w.get("hidden") is True:
            continue
        ws_raw = w.get("workspace")
        ws_id = ws_raw.get("id") if isinstance(ws_raw, dict) else ws_raw
        if active_ws and ws_id is not None and int(ws_id) not in active_ws:
            continue
        box = _window_box(w)
        if not box:
            continue
        wx, wy, ww, wh = box
        if ww <= 0 or wh <= 0:
            continue
        if wx <= cx < wx + ww and wy <= cy < wy + wh:
            # Prefer a fullscreen window, then floating ones on top, then focused, then lowest focusHistoryID
            rank = (
                0 if w.get("fullscreen") else 1,
                0 if w.get("floating") else 1,
                0 if w.get("focused") else 1,
                int(w.get("focusHistoryID", 9999)),
            )
            hits.append((rank, w, box))

    if not hits:
        return None
    hits.sort(key=lambda item: item[0])
    _, win, (wx, wy, ww, wh) = hits[0]

    app_id = str(win.get("class") or win.get("app_id") or win.get("initialClass") or "").strip()
    title = str(win.get("title") or win.get("initialTitle") or "").strip()
    slots = list((swarm_status or {}).get("slots") or [])

    # Case A: Per-slot frameless Hyprland window (`dev.omause.slot.<N>` or title `oma-use-slot-<N>`)
    m_slot = _SLOT_APP_ID_RE.match(app_id) or _SLOT_TITLE_RE.search(title)
    if m_slot:
        slot_num = int(m_slot.group(1))
        slot_meta = next((s for s in slots if int(s.get("slot_num") or 0) == slot_num), None)
        slot_id = str(slot_meta["slot_id"]) if slot_meta else f"slot-{slot_num}"
        session = str(slot_meta.get("session") or slot_id) if slot_meta else slot_id
        target = str(slot_meta.get("target") or f"bg:{session}") if slot_meta else f"bg:{session}"
        return {
            "kind": "swarm_slot",
            "source": "tile_window",
            "slot_id": slot_id,
            "slot_num": slot_num,
            "session": session,
            "target": target,
            "name": str(slot_meta.get("name") or slot_id) if slot_meta else slot_id,
            "win_box": [wx, wy, ww, wh],
            "cursor": [cx, cy],
        }

    # Case B: Single-window Swarm/Factory grid (`dev.omause.factory` / `dev.omause.swarm` / `.m2`)
    m_grid = _GRID_APP_ID_RE.match(app_id)
    if m_grid and slots:
        mon_tag = (m_grid.group(2) or "").lower()
        if mon_tag == "m2":
            visible = [s for s in slots if 9 <= int(s.get("slot_num") or 0) <= 16]
        else:
            visible = [s for s in slots if 1 <= int(s.get("slot_num") or 0) <= 8] or slots
        visible.sort(key=lambda s: int(s.get("slot_num") or 0))
        n = len(visible)
        if n > 0:
            cols, rows = compute_grid(n)
            # Match oma_use_factory_ui.py geometry (hdr_h=56, ftr_h=48, pad=16, gap=12)
            hdr_h, ftr_h, pad, gap = 56.0, 48.0, 16.0, 12.0
            area_x = wx + pad
            area_y = wy + hdr_h + 8.0
            area_w = max(1.0, ww - pad * 2.0)
            area_h = max(1.0, wh - hdr_h - ftr_h - 16.0)
            cell_w = (area_w - gap * max(0, cols - 1)) / float(max(1, cols))
            cell_h = (area_h - gap * max(0, rows - 1)) / float(max(1, rows))
            rel_x = max(0.0, min(area_w - 1.0, cx - area_x))
            rel_y = max(0.0, min(area_h - 1.0, cy - area_y))
            col = min(cols - 1, max(0, int(rel_x / max(1.0, cell_w + gap))))
            row = min(rows - 1, max(0, int(rel_y / max(1.0, cell_h + gap))))
            idx = min(n - 1, row * cols + col)
            s = visible[idx]
            cell_x = int(round(area_x + col * (cell_w + gap)))
            cell_y = int(round(area_y + row * (cell_h + gap)))
            return {
                "kind": "swarm_slot",
                "source": "grid_cell",
                "slot_id": str(s["slot_id"]),
                "slot_num": int(s.get("slot_num") or (idx + 1)),
                "session": str(s.get("session") or s["slot_id"]),
                "target": str(s.get("target") or f"bg:{s.get('session') or s['slot_id']}"),
                "name": str(s.get("name") or s["slot_id"]),
                "cell_box": [cell_x, cell_y, int(round(cell_w)), int(round(cell_h))],
                "win_box": [wx, wy, ww, wh],
                "cursor": [cx, cy],
            }

    # Case C: Regular live Hyprland desktop window
    return {
        "kind": "live_window",
        "source": "live_window",
        "address": str(win.get("address") or ""),
        "class": app_id,
        "title": title,
        "target": "live",
        "win_box": [wx, wy, ww, wh],
        "cursor": [cx, cy],
    }


_LAYOUT_GRID_RE = re.compile(
    r"^(?:re-?tile|tile(?:\s+(?:these|them|windows|tiles|all))?(?:\s+(?:in(?:to)?\s+)?(?:a\s+)?(?:grid|\d+x\d+))?|"
    r"arrange(?:\s+(?:these|them|windows|tiles|all))?(?:\s+(?:in(?:to)?\s+)?(?:a\s+)?grid)?|"
    r"balance(?:\s+(?:the\s+)?(?:grid|tiles|windows))?|"
    r"(?:make\s+(?:it|them)\s+)?(?:a\s+)?(?:grid|2x2|3x2|4x2|2x1|3x1))$",
    re.I,
)
_LAYOUT_COLS_RE = re.compile(
    r"^(?:(?:tile|arrange|put)\s+(?:these|them|windows|tiles|all)\s+)?(?:in\s+)?(?:columns|cols|side\s+by\s+side)$",
    re.I,
)
_LAYOUT_ROWS_RE = re.compile(
    r"^(?:(?:tile|arrange|put)\s+(?:these|them|windows|tiles|all)\s+)?(?:in\s+)?(?:rows|stack(?:\s+vertically)?)$",
    re.I,
)
_LAYOUT_SWAP_RE = re.compile(
    r"^swap\s+(?:slot\s*|tile\s*|window\s*)?(\d+)\s+(?:and|with)\s+(?:slot\s*|tile\s*|window\s*)?(\d+)$",
    re.I,
)
_LAYOUT_LEFT_MAIN_RE = re.compile(
    r"^(?:put|move|pin|focus)\s+(?:(?:slot|tile|window)\s*(\d+)|(this(?:\s+(?:one|tile|window))?))\s+"
    r"(?:on\s+the\s+left(?:\s+half)?|left(?:\s+main)?)(?:\s+and\s+stack(?:\s+the\s+rest)?)?$|"
    r"^left[- ]main(?:\s+(?:slot\s*)?(\d+))?$",
    re.I,
)
_LAYOUT_FULLSCREEN_RE = re.compile(
    r"^(?:fullscreen|maximize|expand|zoom(?:\s+in)?)\s+(?:(?:slot|tile|window)\s*(\d+)|(this(?:\s+(?:one|tile|window))?))$",
    re.I,
)
_CLOSE_SLOT_RE = re.compile(
    r"^(?:close|kill|stop)\s+(?:(?:slot|tile|window)\s*(\d+)|(this(?:\s+(?:one|tile|window))?))$",
    re.I,
)


def classify_layout_command(text: str, pointer_target: dict | None = None) -> dict | None:
    """Recognize 1-frame atomic Hyprland tiling/layout/slot-close commands before spawning any browser."""
    clean = " ".join((text or "").split()).strip().rstrip(".!?")
    if not clean:
        return None
    hovered_num = (
        int(pointer_target["slot_num"])
        if isinstance(pointer_target, dict) and pointer_target.get("kind") == "swarm_slot" and pointer_target.get("slot_num")
        else None
    )

    m_close = _CLOSE_SLOT_RE.match(clean)
    if m_close:
        snum = int(m_close.group(1)) if m_close.group(1) else hovered_num
        if snum:
            return {"kind": "stop", "scope": "slot", "slot_id": f"slot-{snum}", "text": clean}

    if _LAYOUT_GRID_RE.match(clean):
        return {"kind": "layout", "op": "grid", "text": clean}
    if _LAYOUT_COLS_RE.match(clean):
        return {"kind": "layout", "op": "cols", "text": clean}
    if _LAYOUT_ROWS_RE.match(clean):
        return {"kind": "layout", "op": "rows", "text": clean}

    m_swap = _LAYOUT_SWAP_RE.match(clean)
    if m_swap:
        return {"kind": "layout", "op": "swap", "a": int(m_swap.group(1)), "b": int(m_swap.group(2)), "text": clean}

    m_left = _LAYOUT_LEFT_MAIN_RE.match(clean)
    if m_left:
        raw_num = m_left.group(1) or m_left.group(3)
        snum = int(raw_num) if raw_num else (hovered_num or 1)
        return {"kind": "layout", "op": "left_main", "slot_num": snum, "text": clean}

    m_fs = _LAYOUT_FULLSCREEN_RE.match(clean)
    if m_fs:
        snum = int(m_fs.group(1)) if m_fs.group(1) else hovered_num
        if snum:
            return {"kind": "layout", "op": "fullscreen", "slot_num": snum, "text": clean}
    return None


def execute_swarm_layout(layout_cmd: dict, app_id_prefix: str = "dev.omause.slot") -> dict:
    """Execute a 1-frame atomic Hyprland tiling/layout action via `oma-use arrange` / `hyprctl` (<15ms)."""
    t0 = time.monotonic()
    op = str(layout_cmd.get("op") or "grid")
    if not shutil.which("hyprctl"):
        return {"ok": False, "op": op, "error": "hyprctl_unavailable"}
    try:
        clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=2.0))
    except Exception as exc:
        return {"ok": False, "op": op, "error": str(exc)}

    prefix = (app_id_prefix or "dev.omause.slot").strip().rstrip(".")
    tiles: list[tuple[int, int, str]] = []  # (slot_num, ws_id, addr)
    for c in (clients or []):
        if not isinstance(c, dict):
            continue
        cls = str(c.get("class") or c.get("initialClass") or "")
        if not cls.startswith(prefix):
            continue
        m_num = re.search(r"(\d+)$", cls)
        if not m_num:
            continue
        ws_id = int((c.get("workspace") or {}).get("id") or 0)
        addr = str(c.get("address") or "")
        if ws_id > 0 and addr:
            tiles.append((int(m_num.group(1)), ws_id, addr))
    if not tiles:
        return {"ok": False, "op": op, "error": "no_active_tiles"}

    if op == "fullscreen":
        target_num = int(layout_cmd.get("slot_num") or 1)
        hit = next((t for t in tiles if t[0] == target_num), None)
        if not hit:
            return {"ok": False, "op": op, "error": f"slot_{target_num}_not_found"}
        restore_addr = ""
        try:
            aw = json.loads(subprocess.check_output(["hyprctl", "activewindow", "-j"], text=True, timeout=1.5))
            if isinstance(aw, dict):
                restore_addr = str(aw.get("address") or "")
        except Exception:
            pass
        # Use Lua 0.57 `hl.dsp.window.fullscreen({ mode = "maximized" })` with legacy `fullscreen 1` fallback,
        # restoring original focus atomically so the other monitor is never disturbed!
        lua_ops = [
            f'dispatch hl.dsp.focus({{ window = "address:{hit[2]}" }})',
            'dispatch hl.dsp.window.fullscreen({ mode = "maximized" })',
        ]
        leg_ops = [
            f"dispatch focuswindow address:{hit[2]}",
            "dispatch fullscreen 1",
        ]
        if restore_addr and restore_addr != hit[2]:
            lua_ops.append(f'dispatch hl.dsp.focus({{ window = "address:{restore_addr}" }})')
            leg_ops.append(f"dispatch focuswindow address:{restore_addr}")
        cp = subprocess.run(["hyprctl", "--batch", " ; ".join(lua_ops)], capture_output=True, text=True, timeout=3.0, check=False)
        out_lines = [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()]
        ok = cp.returncode == 0 and len(out_lines) == len(lua_ops) and all(ln == "ok" for ln in out_lines)
        if not ok:
            cp2 = subprocess.run(["hyprctl", "--batch", " ; ".join(leg_ops)], capture_output=True, text=True, timeout=3.0, check=False)
            out2 = [ln.strip() for ln in (cp2.stdout or "").splitlines() if ln.strip()]
            ok = cp2.returncode == 0 and len(out2) == len(leg_ops) and all(ln == "ok" for ln in out2)
        ms = round((time.monotonic() - t0) * 1000.0, 2)
        res = {"ok": ok, "op": op, "slot_num": target_num, "workspace": hit[1], "ms": ms}
        log_event("swarm.layout", **res)
        return res

    # Pick workspace with the most active tiles
    by_ws: dict[int, list[tuple[int, str]]] = {}
    for snum, ws_id, addr in tiles:
        by_ws.setdefault(ws_id, []).append((snum, addr))
    ws_id, pairs = max(by_ws.items(), key=lambda kv: len(kv[1]))
    pairs.sort(key=lambda t: t[0])
    addrs = [addr for _, addr in pairs]
    slot_nums = [snum for snum, _ in pairs]

    if op == "swap":
        a, b = int(layout_cmd.get("a") or 1), int(layout_cmd.get("b") or 2)
        if a in slot_nums and b in slot_nums:
            ia, ib = slot_nums.index(a), slot_nums.index(b)
            addrs[ia], addrs[ib] = addrs[ib], addrs[ia]
        spec = build_layout_arrange_spec(addrs, mode="grid")
    elif op == "left_main":
        target_num = int(layout_cmd.get("slot_num") or slot_nums[0])
        p_idx = slot_nums.index(target_num) if target_num in slot_nums else 0
        spec = build_layout_arrange_spec(addrs, mode="left_main", primary_idx=p_idx)
    elif op in ("cols", "rows", "grid"):
        spec = build_layout_arrange_spec(addrs, mode=op)
    else:
        spec = build_layout_arrange_spec(addrs, mode="grid")

    arrange_py = os.path.join(_HERE, "oma-use-arrange.py")
    cp = subprocess.run(
        [sys.executable, arrange_py, "arrange", "-w", str(ws_id), spec],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    ms = round((time.monotonic() - t0) * 1000.0, 2)
    res = {
        "ok": cp.returncode == 0,
        "op": op,
        "workspace": ws_id,
        "tiles": len(addrs),
        "spec": spec,
        "ms": ms,
        "error": (cp.stderr or cp.stdout)[:160] if cp.returncode != 0 else None,
    }
    log_event("swarm.layout", **res)
    return res


def classify_utterance(text: str, default_mode: str = "bg", pointer_target: dict | None = None) -> dict:
    """Route a transcribed utterance honoring global override verbs & atomic tiling first, then speech-onset hover target."""
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return {"kind": "empty", "text": ""}

    # 1. Global stop/pause/cancel overrides ("stop all", "cancel all", "pause all", "stop everything")
    if is_global_stop_command(clean):
        return {"kind": "stop", "scope": "all", "text": clean}

    if is_stop_command(clean):
        if pointer_target and pointer_target.get("kind") == "swarm_slot":
            return {"kind": "stop", "scope": "slot", "slot_id": pointer_target["slot_id"], "text": clean}
        return {"kind": "stop", "scope": "all" if default_mode == "swarm" else "active", "text": clean}

    # 1b. First-class 1-frame atomic Hyprland tiling/layout & targeted slot close commands
    layout_hit = classify_layout_command(clean, pointer_target=pointer_target)
    if layout_hit is not None:
        return layout_hit

    # 2. Global swarm verbs ("swarm ...", "in parallel ...", "open N more ...") always route globally
    m_sw = _SWARM_PREFIX_RE.match(clean)
    if m_sw:
        body = m_sw.group(1).strip()
        parts = [
            p.strip(" ,.;:")
            for p in re.split(r"\s*(?:;|\band\s+also\b|\balso\s+in\s+parallel\b)\s*", body, flags=re.I)
            if p.strip(" ,.;:")
        ]
        return {"kind": "swarm", "global_override": True, "tasks": parts or [body], "text": clean}

    spawn = _parse_global_spawn(clean)
    if spawn is not None:
        return {"kind": "swarm", "global_override": True, "tasks": spawn["tasks"], "count": spawn["count"], "text": clean}

    # 3. Pointer-aware hover routing (locked at speech onset!)
    if pointer_target is not None:
        if pointer_target.get("kind") == "swarm_slot":
            return {
                "kind": "run",
                "goal": clean,
                "text": clean,
                "route_mode": "bg",
                "session": pointer_target["session"],
                "slot_id": pointer_target["slot_id"],
                "pointer_target": pointer_target,
            }
        # A window on the real desktop says nothing about a run on the hidden one
        if pointer_target.get("kind") == "live_window" and default_mode == "live":
            wtitle = pointer_target.get("title") or pointer_target.get("class") or "focused window"
            return {
                "kind": "run",
                "goal": clean,
                "window_context": wtitle,
                "window_address": pointer_target.get("address") or "",
                "text": clean,
                "route_mode": "live",
                "pointer_target": pointer_target,
            }

    # 4. Default mode routing when not hovering a specific tile
    if default_mode == "swarm":
        parts = [
            p.strip(" ,.;:")
            for p in re.split(r"\s*(?:;|\band\s+also\b|\balso\s+in\s+parallel\b)\s*", clean, flags=re.I)
            if p.strip(" ,.;:")
        ]
        return {"kind": "swarm", "tasks": parts or [clean], "text": clean}

    return {"kind": "run", "goal": clean, "text": clean, "route_mode": default_mode}


_SWARM_PLANNER_SYSTEM = (
    "You split a user's spoken desktop automation request into 1 to MAX_SLOTS concrete parallel GUI tasks "
    "for isolated Linux Wayland browser/app desktops. Return ONLY strict JSON:\n"
    '{"tasks":[{"name":"Short Label","url":"https://...","cmd":[],"goal":"Concrete GUI goal"}]}\n'
    "Rules:\n"
    "- Single-site or single-app request -> emit exactly 1 task.\n"
    "- Multi-site comparison or parallel fan-out (e.g. 'compare X at Best Buy, Target, and Apple' or "
    "'open 3 sites for ...') -> emit 1 task per site/item, up to MAX_SLOTS.\n"
    "- EVERY task MUST launch a real visible app: either set a clean canonical https:// URL OR set a real Linux GUI app cmd array "
    '(e.g. ["foot"], ["pinta"], ["libreoffice", "--calc"], ["omacalc"]). For terminal tasks, prefer plain ["foot"] so the agent types commands visibly, or include "--hold" if using "-e" (never exit/close the terminal window!).\n'
    "- NEVER invent or hallucinate complex query-string search URLs (e.g. NO openstreetmap.org/search?query=..., "
    "NO github.com/search?q=..., NO wikipedia.org/w/index.php?search=...). Instead open the clean canonical homepage "
    "(e.g. https://www.openstreetmap.org/, https://en.wikipedia.org/, https://github.com/, https://wiki.archlinux.org/) "
    "and instruct the agent in 'goal' to click the search input, type the query, and press Enter!\n"
    "- NEVER emit empty placeholder tasks like 'Open a new desktop session' with empty url and empty cmd.\n"
    "- Keep 'name' <= 28 chars, 'goal' clear and actionable. Never explain."
)

_SITE_URL_HINTS = {
    "best buy": "https://www.bestbuy.com/",
    "bestbuy": "https://www.bestbuy.com/",
    "target": "https://www.target.com/",
    "apple": "https://www.apple.com/",
    "amazon": "https://www.amazon.com/",
    "walmart": "https://www.walmart.com/",
    "seatgeek": "https://seatgeek.com/",
    "ticketmaster": "https://www.ticketmaster.com/",
    "stubhub": "https://www.stubhub.com/",
    "booking": "https://www.booking.com/",
    "expedia": "https://www.expedia.com/",
    "hotels.com": "https://www.hotels.com/",
    "google hotels": "https://www.google.com/travel/hotels",
    "google maps": "https://www.google.com/maps",
    "google flights": "https://www.google.com/travel/flights",
    "gmail": "https://mail.google.com/",
    "google": "https://www.google.com/",
    "duckduckgo": "https://duckduckgo.com/",
    "airbnb": "https://www.airbnb.com/",
    "resy": "https://resy.com/",
    "opentable": "https://www.opentable.com/",
    "desmos": "https://www.desmos.com/calculator",
    "lichess": "https://lichess.org/",
    "youtube": "https://www.youtube.com/",
    "wikipedia": "https://en.wikipedia.org/",
    "openstreetmap": "https://www.openstreetmap.org/",
    "arch wiki": "https://wiki.archlinux.org/",
    "arch linux": "https://archlinux.org/",
    "github": "https://github.com/",
    "reddit": "https://www.reddit.com/",
    "hacker news": "https://news.ycombinator.com/",
    "twitch": "https://www.twitch.tv/",
    "weather": "https://wttr.in/",
    "spotify": "https://open.spotify.com/",
    "maps": "https://www.google.com/maps",
}

_APP_CMD_HINTS = {
    "pinta": ["pinta"],
    "paint": ["pinta"],
    "spreadsheet": ["libreoffice", "--calc"],
    "libreoffice calc": ["libreoffice", "--calc"],
    "libreoffice": ["libreoffice"],
    "terminal": ["foot"],
    "foot": ["foot"],
    "omacalc": ["omacalc"],
    "calculator": ["omacalc"],
}

_SEARCH_URL_STRIP_DOMAINS = (
    "openstreetmap.org",
    "wikipedia.org",
    "wikivoyage.org",
    "github.com",
    "wiki.archlinux.org",
    "huggingface.co",
)


def _sanitize_planned_url(url: str) -> str:
    """Strip fragile hallucinated /search?... query URLs back to clean canonical homepages so agents use real search inputs."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.I):
        raw = f"https://{raw}" if "." in raw and " " not in raw else ""
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if any(host == d or host.endswith("." + d) for d in _SEARCH_URL_STRIP_DOMAINS):
            if parsed.query and (
                "/search" in path
                or "index.php" in path
                or "query=" in parsed.query.lower()
                or "search=" in parsed.query.lower()
            ):
                return f"{parsed.scheme}://{parsed.netloc}/"
    except Exception:
        pass
    return raw

_EMPTY_SESSION_GOAL_RE = re.compile(
    r"^(?:open|start|launch|create)\s+(?:a\s+)?(?:new\s+)?(?:blank\s+|empty\s+)?(?:(?:desktop|browser|terminal|wayland)\s+)?(?:desktop|session|window|tile|workspace)(?:\s+\d+)?$",
    re.I,
)

_COMPARE_SPLIT_RE = re.compile(
    r"^(?P<head>.+?)\s+(?:at|on|across|between|from|using)\s+(?P<sites>.+)$",
    re.I,
)


def _guess_url_for_text(text: str) -> str:
    low = (text or "").lower()
    m_url = re.search(r"https?://\S+", text or "")
    if m_url:
        return m_url.group(0).rstrip(".,);")
    for key, url in _SITE_URL_HINTS.items():
        if key in low:
            return url
    m_dom = re.search(r"\b([a-z0-9-]+\.(?:com|org|net|io|dev|ai|co))\b", low)
    if m_dom:
        return f"https://{m_dom.group(1)}"
    return ""


def _split_numbered_tasks(text: str) -> list[str]:
    """Split explicit numbered task lists like '1) open Wiki..., 2) open Desmos..., 3) ...' into clean items."""
    raw = " ".join((text or "").split()).strip()
    if not raw:
        return []
    matches = list(re.finditer(r"(?:^|[\s:;,-])(\d{1,2})[.)]\s+", raw))
    if len(matches) < 2:
        return []
    ordered: list[re.Match] = []
    expected = 1
    for m in matches:
        n = int(m.group(1))
        if n == expected:
            ordered.append(m)
            expected += 1
    if len(ordered) < 2:
        return []
    items: list[str] = []
    for i, m in enumerate(ordered):
        start = m.end()
        end = ordered[i + 1].start() if i + 1 < len(ordered) else len(raw)
        seg = raw[start:end].strip(" ,.;:")
        seg = re.sub(r"(?:,\s*|\s+)and\s*$", "", seg, flags=re.I).strip(" ,.;:")
        if seg:
            items.append(seg)
    return items if len(items) >= 2 else []


def _fallback_task_item(clause: str) -> dict:
    """Build one deterministic fallback task dict with best URL or native Linux app cmd."""
    c = clause.strip(" ,.;:")
    url = _guess_url_for_text(c)
    cmd = [] if url else _guess_cmd_for_text(c)
    return {"name": c[:28], "url": url, "cmd": cmd, "goal": c}


def _fallback_plan_swarm_tasks(utterance: str, max_slots: int = 8) -> list[dict]:
    """Deterministic zero-network fallback splitter when primary VLM is unavailable."""
    clean = " ".join((utterance or "").split()).strip()
    if not clean:
        return []
    cap = max(1, min(32, int(max_slots or 8)))

    # 0. Explicit numbered list ("1) ... 2) ... 3) ...")
    numbered = _split_numbered_tasks(clean)
    if len(numbered) >= 2:
        return [_fallback_task_item(c) for c in numbered[:cap]]

    # 1. Explicit multi-clause separator (';', 'and also', 'also in parallel')
    clauses = [
        p.strip(" ,.;:")
        for p in re.split(r"\s*(?:;|\band\s+also\b|\balso\s+in\s+parallel\b)\s*", clean, flags=re.I)
        if p.strip(" ,.;:")
    ]
    if len(clauses) > 1:
        return [_fallback_task_item(c) for c in clauses[:cap]]

    # 2. Multi-site fan-out pattern: "compare X at Best Buy, Target, and Apple"
    m = _COMPARE_SPLIT_RE.match(clean)
    if m:
        head = m.group("head").strip(" ,.;:")
        sites_raw = m.group("sites").strip(" ,.;:")
        if "," in sites_raw or re.search(r"\band\b", sites_raw, re.I):
            sites = [
                s.strip(" ,.;:")
                for s in re.split(r"\s*,\s*(?:and\s+)?|\s+\band\b\s+", sites_raw, flags=re.I)
                if s.strip(" ,.;:")
            ]
            if len(sites) >= 2 and all(len(s.split()) <= 4 for s in sites):
                out = []
                for site in sites[:cap]:
                    goal = f"{head} on {site}"
                    out.append({
                        "name": f"{site} {head}"[:28].strip(),
                        "url": _guess_url_for_text(site),
                        "cmd": [],
                        "goal": goal,
                    })
                return out

    return [{"name": clean[:28], "url": _guess_url_for_text(clean), "cmd": [], "goal": clean}]


def _guess_cmd_for_text(text: str) -> list[str]:
    low = (text or "").lower()
    for key, cmd in _APP_CMD_HINTS.items():
        if re.search(rf"\b{re.escape(key)}\b", low):
            if shutil.which(cmd[0]):
                return list(cmd)
    return []


def _ensure_launch_target(name: str, goal: str, url: str, cmd: list[str]) -> tuple[str, list[str]]:
    """Ensure every planned task launches a real visible URL or app (never an empty black compositor)."""
    if url or cmd:
        return url, cmd
    guessed_url = _guess_url_for_text(f"{name} {goal}")
    if guessed_url:
        return guessed_url, []
    guessed_cmd = _guess_cmd_for_text(f"{name} {goal}")
    if guessed_cmd:
        return "", guessed_cmd
    if _EMPTY_SESSION_GOAL_RE.match(goal.strip()):
        return "https://duckduckgo.com/", []
    q = urllib.parse.quote_plus(goal.strip()[:120])
    return f"https://duckduckgo.com/?q={q}", []


def _normalize_planned_tasks(raw_tasks: object, utterance: str, max_slots: int) -> list[dict]:
    cap = max(1, min(32, int(max_slots or 8)))
    if not isinstance(raw_tasks, list):
        return []
    out: list[dict] = []
    for item in raw_tasks:
        if len(out) >= cap:
            break
        if isinstance(item, str) and item.strip():
            g = item.strip()
            u, c = _ensure_launch_target(g[:28], g, "", [])
            out.append({"name": g[:28], "url": u, "cmd": c, "goal": g})
            continue
        if not isinstance(item, dict):
            continue
        goal = str(item.get("goal") or item.get("task") or "").strip()
        if not goal:
            continue
        name = str(item.get("name") or goal[:28]).strip()[:28]
        url = _sanitize_planned_url(str(item.get("url") or ""))
        cmd_raw = item.get("cmd")
        cmd = [str(x).strip() for x in cmd_raw if str(x).strip()] if isinstance(cmd_raw, list) else []
        if cmd and not shutil.which(cmd[0]):
            # Drop hallucinated/uninstalled binary names cleanly (fall back to installed hint or web)
            cmd = _guess_cmd_for_text(f"{name} {goal}")
        if cmd and os.path.basename(cmd[0]) == "foot" and "-e" in cmd and "--hold" not in cmd:
            cmd = [cmd[0], "--hold", *cmd[1:]]
        if not url and not cmd:
            if _EMPTY_SESSION_GOAL_RE.match(goal):
                continue
            url, cmd = _ensure_launch_target(name, goal, url, cmd)
        out.append({"name": name or goal[:28], "url": url, "cmd": cmd, "goal": goal})
    return out


def plan_swarm_tasks(
    utterance: str,
    max_slots: int = 8,
    vlm_config=None,
    llm_fn=None,
    timeout_s: float = 8.0,
) -> list[dict]:
    """Split a natural-language request into 1..max_slots concrete Swarm tasks via configured VLM (<300ms)."""
    clean = " ".join((utterance or "").split()).strip()
    if not clean:
        return []
    cap = max(1, min(32, int(max_slots or 8)))
    t0 = time.monotonic()

    if llm_fn is not None:
        try:
            resp = llm_fn(clean, cap)
            parsed = resp.get("tasks") if isinstance(resp, dict) else resp
            norm = _normalize_planned_tasks(parsed, clean, cap)
            if norm:
                log_event(
                    "swarm.plan",
                    raw_prompt=clean,
                    model="custom_llm",
                    latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    tasks=[{"name": t["name"], "url": t["url"], "cmd": t["cmd"]} for t in norm],
                    fallback_used=False,
                )
                return norm
        except Exception as exc:
            log_event(
                "swarm.plan",
                raw_prompt=clean,
                model="custom_llm",
                latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
                fallback_used=True,
                error=str(exc)[:180],
            )
        fb = _fallback_plan_swarm_tasks(clean, cap)
        return fb

    cfg = vlm_config if vlm_config is not None else load_vlm_config()
    base = str(getattr(cfg, "base_url", "") or "").strip().rstrip("/")
    model_name = str(getattr(cfg, "model", "") or "default")
    if not base:
        fb = _fallback_plan_swarm_tasks(clean, cap)
        log_event(
            "swarm.plan",
            raw_prompt=clean,
            model="",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
            tasks=[{"name": t["name"], "url": t["url"], "cmd": t["cmd"]} for t in fb],
            fallback_used=True,
        )
        return fb
    endpoint = (
        base
        if base.endswith("/chat/completions")
        else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")
    )
    sys_prompt = _SWARM_PLANNER_SYSTEM.replace("MAX_SLOTS", str(cap))
    body: dict = {
        "model": model_name,
        "temperature": 0.0,
        "max_tokens": 3200,
        "reasoning_effort": "none",
        "enable_thinking": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": clean},
        ],
    }
    headers = {"Content-Type": "application/json"}
    api_key = str(getattr(cfg, "api_key", "") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    err_msg = ""
    try:
        req = urllib.request.Request(endpoint, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        txt = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        obj = extract_json_object(txt) or {}
        norm = _normalize_planned_tasks(obj.get("tasks"), clean, cap)
        if norm:
            log_event(
                "swarm.plan",
                raw_prompt=clean,
                model=model_name,
                latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
                tasks=[{"name": t["name"], "url": t["url"], "cmd": t["cmd"]} for t in norm],
                fallback_used=False,
            )
            return norm
        err_msg = "planner_returned_empty_or_placeholder_tasks"
    except Exception as exc:
        err_msg = str(exc)[:180]
    fb = _fallback_plan_swarm_tasks(clean, cap)
    log_event(
        "swarm.plan",
        raw_prompt=clean,
        model=model_name,
        latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
        tasks=[{"name": t["name"], "url": t["url"], "cmd": t["cmd"]} for t in fb],
        fallback_used=True,
        error=err_msg or None,
    )
    return fb


def _load_oma_used():
    candidates = [
        os.path.join(_HERE, "..", "bin", "oma-used"),
        os.path.expanduser("~/.local/bin/oma-used"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            loader = importlib.machinery.SourceFileLoader("oma_used_voice_mod", path)
            spec = importlib.util.spec_from_loader("oma_used_voice_mod", loader)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate oma-used binary")


MAX_QUEUED = 3
FRONT_TITLE_S = 60.0  # how long the title read when they began to talk counts as what is in front
WAIT_WINDOW_S = 3.5  # an unfinished sentence waits this long for the rest of it to begin


def _same_words(a: str, b: str) -> bool:
    """Equal but for case, spacing and the punctuation around words. "C++" and "C" are different, in any language."""
    def words(text: str) -> list[str]:
        return [w for w in (raw.strip(".,!?;:…\"'“”‘’") for raw in (text or "").casefold().split()) if w]

    return words(a) == words(b) != []


class _Guess:
    """What the words before a pause mean, worked out while nobody knows yet whether the pause is the end.

    It is only ever compared with the finished utterance. Until then nothing is told, stored or done because of it."""

    def __init__(self) -> None:
        self.text = ""
        self.ctx: dict = {}
        self.got: "understand.Understood | None" = None
        self.dropped = False
        self.done = threading.Event()


class VoiceController:
    """Continuous silent voice router with pointer-aware hover locking, mid-flight steering, and <100ms stop preemption."""

    def __init__(
        self,
        cfg: VoiceConfig,
        mode: str = "bg",
        session: str = "default",
        allow_categories: list[str] | None = None,
        max_slots: int | None = None,
        annotate: bool | None = None,
        pointer_aware: bool | None = None,
        keep_open: bool = False,
        ensure_tile_viewer: bool = False,
        task_planner=None,
        layout_fn=None,
        rpc_fn=None,
        run_fn=None,
        asr_client: ASRClient | None = None,
        sock_path: str | None = None,
        on_event=None,
        live_run_fn=None,
        native_run_fn=None,
        find_tab_fn=None,
        understand_fn=None,
        page_ahead: PageAhead | None = None,
    ) -> None:
        self.cfg = cfg
        self.mode = mode if mode in ("bg", "live", "swarm") else "bg"
        self.session = session or "default"
        self.allow_categories = list(allow_categories or [])
        self.max_slots = max_slots
        self.annotate_enabled = cfg.annotate if annotate is None else bool(annotate)
        self.pointer_aware = cfg.pointer_aware if pointer_aware is None else bool(pointer_aware)
        self.keep_open = bool(keep_open)
        self._custom_rpc = rpc_fn is not None
        self.ensure_tile_viewer = bool(ensure_tile_viewer) and (not self._custom_rpc)
        self._task_planner = task_planner
        self._layout_fn = layout_fn or execute_swarm_layout
        self.sock_path = sock_path
        self.on_event = on_event
        self.tts_enabled = False  # Strictly never speaks back.

        if rpc_fn is None:
            used = _load_oma_used()
            self._rpc = lambda m, p=None: used.rpc_call(m, params=p, sock_path=self.sock_path, auto_start=True)
        else:
            self._rpc = rpc_fn

        self._run_fn = run_fn or run_goal
        # Browser lane: on for the real stack, or when a caller injects its own runner (offline bench/tests)
        self._live_lane = live_run_fn is not None or (rpc_fn is None and self._run_fn is run_goal)
        self._live_run_fn = live_run_fn or run_live_cdp_goal
        # The native lane uses the real mouse, so never where this process may not touch the real desktop
        guarded = os.environ.get("OMA_USE_NO_LIVE_LAUNCH") == "1" and os.environ.get("OMA_USE_ALLOW_LIVE_RUN") != "1"
        self._native_lane = cfg.live_native_fallback and self._live_lane and (native_run_fn is not None or live_run_fn is None and not guarded)
        self._native_run_fn = native_run_fn or run_live_native_goal
        self._browser_then: tuple[float, str] = (float("-inf"), "")  # when the browser was last driven, and what had the focus then
        self._find_tab_fn = find_tab_fn or find_live_cdp_tab
        self._asr = asr_client or ASRClient(cfg)
        # Same rule for the text model: the real stack, or an injected stand-in
        if understand_fn is None and rpc_fn is None and cfg.understand:
            understand_fn = understand.Understander.from_config()
        self._understand = understand_fn if cfg.understand else None
        early = cfg.speculative and self.mode == "live"
        self._guess_fn = (understand_fn.twin() if isinstance(understand_fn, understand.Understander) else understand_fn) if early and self._understand else None
        self._guess: _Guess | None = None  # of the pause going on now
        self._guess_busy = False
        self._paused = False  # this pause was noticed
        self._page_ahead = (page_ahead or (PageAhead() if live_run_fn is None and self._live_lane else None)) if early else None
        self._pace_ms = cfg.step_delay_ms
        self._last_goal, self._last_goal_stopped = "", False
        self._last_said = ""
        self._last_title = ""
        self._front_title: tuple[float, str] = (0.0, "")  # of what was in front when they began to talk; when it was read
        self._unfinished: tuple[float, str] | None = None
        self._queued: collections.deque[dict] = collections.deque()  # requests waiting for the running one to finish
        self._handing_over = 0  # the run that just ended, while the next queued request is taken but does not run yet
        self._turns = TurnMemory()
        self._turn: Turn | None = None  # the live request started last
        self._lock = threading.RLock()
        self._active_gen = 0
        self._active_thread: threading.Thread | None = None
        self._active_cancel = threading.Event()
        self._active_goal = ""
        self._stop_event = threading.Event()
        self._last_activity = time.monotonic()
        self._locked_target: dict | None = None
        self._hovered_slot_id: str = ""
        # Mid-utterance "stop" probe state (guarded by self._lock)
        self._utt_id = 0  # bumped at speech onset and once the finished utterance is routed
        self._probe_busy = False
        self._probe_last = 0.0
        self._probe_heard_ms: float | None = None  # speech_ms when a probe of this utterance first read as a stop
        self._partial_stop: dict | None = None
        self._utt_onset = 0.0  # time.monotonic() when the current utterance began
        self._gate_open = False
        self._recent_turns: list[tuple[float, str]] = []  # (mono_ts, spoken_text) for multi-turn memory

    @property
    def target(self) -> str:
        if self.mode == "live":
            return "live"
        return f"bg:{self.session}"

    @property
    def annotate_target(self) -> str:
        if os.environ.get("OMA_USE_NO_LIVE_LAUNCH") == "1" and os.environ.get("OMA_USE_ALLOW_LIVE_RUN") != "1":
            return f"bg:{self.session}"
        return "live"

    def _emit(self, event: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                pass

    def probe_pointer_target(self) -> dict | None:
        """Query oma-used live state + swarm status (about 1 ms) and resolve the hovered target.

        Asks for a fresh state: the cached one keeps the mouse where it was at the last window event."""
        if not self.pointer_aware:
            return None
        try:
            live_st = self._rpc("state", {"target": "live", "fresh": True})
        except Exception:
            return None
        if not isinstance(live_st, dict) or not live_st.get("ok"):
            return None
        try:
            sw_st = self._rpc("swarm.status", {})
        except Exception:
            sw_st = None
        return resolve_pointer_target(live_st, sw_st if isinstance(sw_st, dict) else None)

    def _set_tile_voice_focus(self, slot_id: str, locked: bool = False) -> None:
        try:
            self._rpc("swarm.voice_focus", {"slot_id": slot_id, "locked": locked})
        except Exception:
            pass

    def update_idle_hover(self) -> dict | None:
        """Update subtle hover highlight while idle so the user always sees which tile has voice focus."""
        if not self.pointer_aware:
            return None
        hit = self.probe_pointer_target()
        sid = hit["slot_id"] if (hit and hit.get("kind") == "swarm_slot") else ""
        if sid != self._hovered_slot_id:
            self._hovered_slot_id = sid
            self._set_tile_voice_focus(sid, locked=False)
            self._emit({"event": "voice.hover", "target": hit})
        return hit

    def lock_pointer_target(self) -> dict | None:
        """Lock the hovered target at exact VAD speech onset so mid-sentence cursor drift never misroutes."""
        if not self.pointer_aware:
            return None
        hit = self.probe_pointer_target()
        with self._lock:
            self._locked_target = hit
        if hit and hit.get("kind") == "swarm_slot":
            self._hovered_slot_id = hit["slot_id"]
            self._set_tile_voice_focus(hit["slot_id"], locked=True)
            self.write_screen(f"● Listening -> {hit['slot_id']} ({hit.get('name') or hit['slot_id']})", color="green", ttl=4.0)
        elif hit and hit.get("kind") == "live_window" and self.mode == "live" and (not self._live_lane or _is_browser_window(hit)):
            # Named only when the request can go there: the browser lane never acts on, say, a terminal
            wname = (hit.get("title") or hit.get("class") or "window")[:42]
            self.write_screen(f"● Listening -> {wname}", color="cyan", ttl=3.5)
        self._emit({"event": "voice.target_locked", "target": hit})
        return hit

    def write_screen(
        self,
        text: str,
        color: str = "cyan",
        ttl: float = 5.0,
        box: list[int] | None = None,
        point: list[int] | None = None,
        ann_id: str = "oma-voice",
        most: int = 160,
    ) -> dict | None:
        """Silently write a short note/highlight on screen (never speaks back)."""
        if not self.annotate_enabled:
            return None
        params: dict = {
            "target": self.annotate_target,
            "text": text[:most],
            "color": color,
            "ttl": ttl,
            "id": ann_id,
        }
        if box is not None:
            params["box"] = box
        if point is not None:
            params["point"] = point
        try:
            res = self._rpc("annotate.show", params)
            log_event(
                "voice.pill",
                text=params["text"],
                color=color,
                target=params["target"],
                rendered=bool((res or {}).get("ok")) and bool((res or {}).get("rendered", True)),
                error=(res or {}).get("error") if isinstance(res, dict) and not res.get("ok") else None,
            )
            return res
        except Exception as exc:
            log_event("voice.pill", text=params["text"], color=color, target=params["target"], rendered=False, error=str(exc)[:160])
            return None

    def handle_stop(self, reason: str = "voice_stop", scope: str = "all", slot_id: str = "") -> dict:
        """Immediately preempt active runs and/or swarm slots (<100 ms target)."""
        t0 = time.monotonic()
        self._forget_ahead()
        with self._lock:
            self._active_gen += 1
            self._active_cancel.set()
            prev_goal = self._active_goal
            self._active_goal = ""
            self._unfinished = None
            self._last_goal_stopped = True
            self._turns.end(self._turn, "stopped")
            dropped = self._take_queue()

        rpc_results: dict = {}
        if scope == "slot" and slot_id:
            try:
                rpc_results["swarm_stop"] = self._rpc("swarm.stop", {"slot_id": slot_id})
            except Exception as exc:
                rpc_results["swarm_stop"] = {"ok": False, "error": str(exc)}
            banner = f"■ Stopped {slot_id}"
        else:
            try:
                rpc_results["preempt"] = self._rpc("preempt", {"target": self.target, "reason": reason})
            except Exception as exc:
                rpc_results["preempt"] = {"ok": False, "error": str(exc)}
            if scope == "all" or self.mode == "swarm":
                try:
                    rpc_results["swarm_stop"] = self._rpc("swarm.stop", {"all": True})
                except Exception as exc:
                    rpc_results["swarm_stop"] = {"ok": False, "error": str(exc)}
            banner = "■ Stopped all" if scope == "all" else "■ Stopped"

        preempt_ms = round((time.monotonic() - t0) * 1000.0, 2)
        self.write_screen(banner, color="red", ttl=2.5)
        self._sync_bar("live", {"active": False, "status": "", "goal": "", "phase": ""})
        self._clear_safety()
        ev = {
            "event": "voice.preempted",
            "reason": reason,
            "scope": scope,
            "slot_id": slot_id,
            "previous_goal": prev_goal,
            "preempt_ms": preempt_ms,
            "rpc": rpc_results,
        }
        self._emit(ev)
        self._queue_cleared(dropped, "stopped")
        return ev

    def _take_queue(self) -> list[dict]:
        """Empty the queue. Report what this returns with _queue_cleared once the lock is free."""
        with self._lock:
            dropped = list(self._queued)
            self._queued.clear()
            return dropped

    def _queue_cleared(self, dropped: list[dict], reason: str) -> None:
        if not dropped:
            return
        fields = {"reason": reason, "count": len(dropped), "goals": [d["meant"].goal[:120] for d in dropped]}
        log_event("voice.queue_cleared", **fields)
        rec = get_active_recorder()
        if rec is not None:
            rec.record_event("voice.queue_cleared", **fields)
        self._emit({"event": "voice.queue_cleared", **fields})
        if reason not in ("stopped", "replaced"):  # those two say so themselves
            more = f" (+{len(dropped) - 1} more)" if len(dropped) > 1 else ""
            self.write_screen(f"Not started: {dropped[0]['meant'].goal[:56]}{more}", color="amber", ttl=4.0)

    def _supersede(self) -> bool:
        """A new request is here: end the running one and drop what waits behind it. True if one was running."""
        with self._lock:
            running = self._is_running() or bool(self._handing_over)
            self._active_cancel.set()
            if self._handing_over:
                self._active_gen += 1  # what is being handed over must not start any more
            self._turns.end(self._turn, "replaced")
            dropped = self._take_queue()
        self._queue_cleared(dropped, "replaced")
        return running

    def _sync_bar(self, section: str, patch: dict | None) -> None:
        if self._custom_rpc and os.environ.get("OMA_USE_BAR_STATUS") != "1":
            return
        try:
            update_bar_status(section, patch)
        except Exception:
            pass

    def _sync_phase(self, phase: str, status: str | None = None) -> None:
        """Write the live phase cue (listening, heard, thinking, acting, done or empty) for the center bar."""
        if self.mode == "live":
            self._sync_bar("live", {"phase": phase} if status is None else {"phase": phase, "status": status[:96]})

    def _pace_tag(self) -> str:
        return f"slowed {self._pace_ms / 1000:g} s · " if self._pace_ms else ""

    def set_pace(self, pace: str, said: str = "") -> int:
        """Change the pause between live actions. A run in progress picks it up at its next action."""
        was = self._pace_ms
        self._pace_ms = understand.next_pace_ms(was, pace, self.cfg.step_delay_ms)
        fields = {"pace": pace, "from_ms": was, "to_ms": self._pace_ms, "text": said[:120]}
        log_event("voice.pace", **fields)
        rec = get_active_recorder()
        if rec is not None:
            rec.record_event("voice.pace", **fields)
        self._emit({"event": "voice.pace", **fields})
        note = f"{self._pace_ms / 1000:g} s between actions" if self._pace_ms else "full speed"
        if self._is_running():
            self._sync_bar("live", {"status": f"Pace: {note}"})
        self.write_screen(f"Pace: {note}", color="cyan", ttl=2.5)
        return self._pace_ms

    def _is_running(self) -> bool:
        t = self._active_thread
        return t is not None and t.is_alive() and not self._active_cancel.is_set()

    def _lead_in(self, at: float) -> str:
        """The unfinished sentence that words beginning at this time may continue; it is dropped once it is too old."""
        with self._lock:
            if self._unfinished and at - self._unfinished[0] > WAIT_WINDOW_S:
                self._unfinished = None
            return self._unfinished[1] if self._unfinished else ""

    def _situation(self, spoken_at: float | None) -> dict:
        """What the text model is told besides the words themselves."""
        lead = self._lead_in(time.monotonic() if spoken_at is None else spoken_at)
        with self._lock:
            running = self._is_running() or bool(self._handing_over)
            return {
                "running": running, "active_goal": self._active_goal if running else "", "last_goal": self._last_goal,
                "last_stopped": self._last_goal_stopped, "last_utterance": self._last_said,
                "active_action": self._turn.last_action if running and self._turn else "", "turns": self._turns.context_lines(),
                "unfinished": lead, "pace_ms": self._pace_ms, "page_title": self._title_in_front(),
            }

    def _title_in_front(self) -> str:
        """What they are looking at as they talk, else what the last request was for. The first request of a session has only the former."""
        at, title = self._front_title
        return title if title and time.monotonic() - at <= FRONT_TITLE_S else self._last_title

    def _note_front(self, tab: dict | None, state: dict | None, pointer_target: dict | None) -> None:
        native = pick_window("", state, pointer_target, tab) if self._native_lane else None
        seen = window_match(native, state) if native is not None else tab
        self._front_title = (time.monotonic(), str((seen or {}).get("title") or ""))

    def _ask_meaning(self, text: str, spoken_at: float | None = None, guess: _Guess | None = None) -> "understand.Understood | None":
        """What this utterance means for the live browser run; None when the model gave no usable answer."""
        ctx = self._situation(spoken_at)
        running, lead = ctx["running"], ctx["unfinished"]
        got = understand.instant(text) or understand.show_only(text)
        verdict = self._judge(guess, text, ctx) if got is None and guess is not None else ""
        if verdict == "used":
            got = guess.got
        elif got is None and self._understand is not None:
            try:
                got = self._understand(text, ctx)
            except Exception as exc:
                self._emit({"event": "voice.understand_error", "error": str(exc)[:160]})
        if got is None and running:
            got = understand.follow_up(text)
        fields = {
            "text": text[:200], "running": running, "ok": got is not None, **({"guess": verdict} if verdict else {}),
            **({k: v for k, v in dataclasses.asdict(got).items() if v} if got else {"error": getattr(self._understand, "last_error", "")}),
        }
        log_event("voice.understand", **fields)
        rec = get_active_recorder()
        if rec is not None:
            rec.record_event("voice.understand", **fields)
        if got is not None:
            if got.kind == "wait":
                self._unfinished = (time.monotonic(), f"{lead} {text}".strip()[-300:])
            elif got.kind != "ignore":
                self._unfinished = None
            if got.kind != "ignore":
                self._last_said = text
        return got

    def _settle_phase(self) -> None:
        """Drop a listening/heard cue when nothing was started; an active run writes its own phases."""
        t = self._active_thread
        if t is None or not t.is_alive():
            self._sync_phase("")

    def _clear_safety(self) -> None:
        self._sync_bar("safety", {
            "paused": False, "slotId": "", "title": "", "detail": "", "category": "",
            "gateId": "", "domain": "", "canAlwaysDomain": False,
        })

    def _ask_approval(self, info: dict, cancel: threading.Event) -> str:
        """Show the amber card for one stopped live action and wait for a person's answer."""
        cat, domain, label = str(info["category"]), str(info["domain"]), str(info.get("label") or "")
        try:
            gate = approval.ApprovalGate(cat, domain, bool(info["can_always"]), timeout_s=approval.GATE_TIMEOUT_S)
        except OSError as exc:
            log_event("voice.gate", action="unavailable", category=cat, error=str(exc)[:160])
            return "deny"
        self._gate_open = True
        answer = "deny"
        self._queue_cleared(self._take_queue(), "safety_pause")
        try:
            what = {"click": "Click", "scroll_click": "Click", "click_type": "Type into", "type": "Type into", "select": "Choose", "drag": "Drag in", "key": "Press a key in"}
            verb = what.get(str(info.get("action")), "Use")
            self._sync_phase("")
            self._sync_bar("safety", {
                "paused": True, "source": "live", "slotId": "", "gateId": gate.gate_id, "category": cat, "domain": domain,
                "title": f"{verb} “{label[:40]}”?" if label else f"Paused on {domain or cat}",
                "detail": f"{domain or info.get('where') or 'This page'} · {cat}",
                "canAlwaysDomain": bool(info["can_always"]),
            })
            log_event("voice.gate", action="open", gate_id=gate.gate_id, category=cat, domain=domain)
            self._emit({"event": "voice.gate_open", "gate_id": gate.gate_id, "category": cat, "domain": domain})
            answer = gate.wait(cancel)
            return answer
        finally:
            gate.close()
            self._gate_open = False
            self._clear_safety()
            log_event("voice.gate", action="closed", gate_id=gate.gate_id, answer=answer)

    def _answer_gate_by_voice(self, text: str, spoken_at: float | None) -> dict | None:
        """Apply a spoken approve/deny to the waiting request; None when this utterance is not one."""
        want = approval.spoken_decision(text)
        stop = is_stop_command(text)
        if spoken_at is None or not (want or stop):
            return None  # typed or scripted text never answers a gate
        try:
            # Not those of hidden sessions: whoever speaks has not been shown them. Nor an MCP client's: a page it opened could say "approve"
            gates = [g for g in approval.pending_gates() if not str(g.get("origin") or "").startswith(("bg:", "mcp:"))]
        except OSError:
            return None
        if not gates:
            # A late "approve" must not become a goal of its own; "continue" can be a real request
            late = bool(want) and _norm_cmd(text) != "continue"
            return {"ok": False, "kind": "approval", "error": "nothing is waiting for approval"} if late else None
        if want == "once":
            # Words that began before the question was asked are not an answer to it
            gates = [g for g in gates if float(g.get("opened") or 0) < spoken_at]
            if not gates:
                return {"ok": False, "kind": "approval", "error": "spoken before the request"}
        res = approval.decide("once" if want == "once" else "deny", str(gates[0]["gate_id"]) if len(gates) == 1 else "")
        log_event("voice.gate", action="spoken", answer=want or "deny", ok=res.get("ok"), error=res.get("error"))
        return None if stop else {"kind": "approval", **res}  # a stop also stops the run itself

    def _on_speech_onset(self) -> None:
        with self._lock:
            self._utt_id += 1
            self._partial_stop = None
            self._probe_last = 0.0
            self._probe_heard_ms = None
            self._utt_onset = time.monotonic()
        self._sync_phase("listening")
        self._warm_model()
        self._drop_guess()
        if self.pointer_aware:
            self.lock_pointer_target()
        self._read_page_ahead()

    def _warm_model(self) -> None:
        if isinstance(self._understand, understand.Understander):
            self._understand.warm()

    def _read_page_ahead(self) -> None:
        """Start reading the page in front, in the background; not while a run is using it."""
        if self._page_ahead is None or self._gate_open or self._active_thread is not None and self._active_thread.is_alive():
            return
        target = self._locked_target

        def find() -> dict | None:
            state = self._rpc("state", {"target": "live", "fresh": True})
            tab = self._find_tab_fn("", live_state=state, pointer_target=target, allow_active_fallback=True)
            with contextlib.suppress(Exception):  # only context for the text model
                self._note_front(tab, state, target)
            return tab

        self._page_ahead.start(find)

    def _drop_guess(self) -> None:
        guess, self._guess, self._paused = self._guess, None, False
        if guess is not None:
            guess.dropped = True

    def maybe_guess(self, vad: EnergyVAD) -> bool:
        """Early in a pause, ask in the background what the words so far mean. One question at a time; talking on drops it."""
        if vad.pause_ms <= 0:
            self._drop_guess()
            return False
        if vad.pause_ms < GUESS_PAUSE_MS:
            return False
        if not self._paused:
            self._paused = True
            if self._page_ahead is not None and not self._page_ahead.is_fresh(PAGE_AGE_S):
                self._read_page_ahead()
        if self._guess_fn is None or self._guess is not None or self._guess_busy or self._probe_busy or self._partial_stop or self._gate_open:
            return False
        wav = vad.peek_wav(self.cfg.min_speech_ms)
        if wav is None:
            return False
        self._guess, self._guess_busy = _Guess(), True
        threading.Thread(target=self._work_out, args=(self._guess, wav, self._utt_onset), name="oma-voice-guess", daemon=True).start()
        return True

    def _work_out(self, guess: _Guess, wav: bytes, spoken_at: float) -> None:
        try:
            text = str(self._asr.transcribe_wav(wav).get("text") or "").strip()
            if guess.dropped or _is_filler_utterance(text) or is_clear_stop(text) or understand.instant(text) is not None:
                return  # none of these is ever put to the model
            guess.ctx = self._situation(spoken_at)
            guess.text = text
            guess.got = self._guess_fn(text, guess.ctx)
        except Exception:
            pass  # the finished utterance is asked about as usual
        finally:
            guess.done.set()
            self._guess_busy = False

    def _judge(self, guess: _Guess, text: str, ctx: dict) -> str:
        """"used" when the guess was about these very words in this very situation and has an answer, else why not."""
        why = ("resumed" if guess.dropped else "unheard" if not guess.text else "other words" if not _same_words(guess.text, text)
               else "other situation" if guess.ctx != ctx else "late" if not guess.done.wait(GUESS_WAIT_S) else "no answer" if guess.got is None else "used")
        guess.dropped = True
        return why

    def make_vad(self) -> EnergyVAD:
        return EnergyVAD(
            rms_threshold=self.cfg.vad_rms_threshold,
            silence_ms=self.cfg.vad_silence_ms,
            min_speech_ms=self.cfg.min_speech_ms,
            max_utterance_s=self.cfg.max_utterance_s,
            pre_roll_ms=self.cfg.pre_roll_ms,
            on_onset=self._on_speech_onset,
        )

    def _work_active(self) -> bool:
        """Is there anything a spoken stop could preempt? (may do a local RPC: not for the mic thread)"""
        t = self._active_thread
        if t is not None and t.is_alive():
            return True
        if self.mode != "swarm":
            return False
        try:
            st = self._rpc("swarm.status", {}) or {}
        except Exception:
            return False
        return bool(st.get("queued_count")) or any(
            s.get("state") in ("starting", "running", "safety_paused") for s in (st.get("slots") or []) if isinstance(s, dict)
        )

    def maybe_probe_stop(self, vad: EnergyVAD) -> bool:
        """While someone speaks over active work, check the words so far for a stop command off-thread.

        At most one probe is in flight and one starts per PROBE_INTERVAL_S, sooner when a possible stop is
        followed by a pause. Returns True if one started.
        """
        now = time.monotonic()
        if self._probe_busy or self._partial_stop is not None:
            return False
        settled = self._probe_heard_ms is not None and vad.pause_ms >= PROBE_PAUSE_MS
        if not settled and (now - self._probe_last) < PROBE_INTERVAL_S:
            return False
        if self.mode != "swarm" and not self._work_active():
            return False
        wav = vad.peek_wav(PROBE_MIN_SPEECH_MS)
        if wav is None:
            return False
        with self._lock:
            self._probe_busy = True
            self._probe_last = now
            utt_id, target, speech_ms = self._utt_id, self._locked_target, vad.speech_ms
        args = (wav, utt_id, target, speech_ms, now, vad.pause_ms)
        threading.Thread(target=self._probe_stop, args=args, name="oma-voice-probe", daemon=True).start()
        return True

    def _probe_stop(self, wav: bytes, utt_id: int, target: dict | None, speech_ms: float, t0: float, pause_ms: float = 0.0) -> None:
        try:
            if not self._work_active():
                return
            text = str(self._asr.transcribe_wav(wav).get("text") or "")
            heard = (is_clear_stop if self.mode == "live" and self._understand is not None else is_stop_command)(text)
            with self._lock:
                if utt_id != self._utt_id:
                    return
                first_ms = self._probe_heard_ms
                if not heard:
                    self._probe_heard_ms = None
                    return
                if pause_ms < PROBE_PAUSE_MS and (first_ms is None or speech_ms - first_ms < PROBE_AGREE_MS):
                    self._probe_heard_ms = speech_ms if first_ms is None else first_ms
                    return
            route = classify_utterance(text, default_mode=self.mode, pointer_target=target)
            with self._lock:  # held through the stop, so it can never hit a run this utterance starts later
                if utt_id != self._utt_id or self._partial_stop is not None:
                    return
                scope, slot_id = str(route.get("scope") or "all"), str(route.get("slot_id") or "")
                self._partial_stop = {"scope": scope, "slot_id": slot_id}
                self.handle_stop(reason="voice_partial_stop", scope=scope, slot_id=slot_id)
            log_event(
                "voice.partial_stop", transcript=text, scope=scope, slot_id=slot_id or None,
                speech_ms=round(speech_ms, 1), probe_ms=round((time.monotonic() - t0) * 1000.0, 1),
            )
        except Exception as exc:
            self._emit({"event": "voice.probe_error", "error": str(exc)[:160]})
        finally:
            self._probe_busy = False

    def discard_utterance(self) -> None:
        """Forget the utterance in progress; a probe still in flight for it can no longer act."""
        with self._lock:
            self._utt_id += 1
            self._locked_target = None
            self._partial_stop = None
        self._forget_ahead()
        self._settle_phase()

    def _forget_ahead(self) -> None:
        self._drop_guess()
        if self._page_ahead is not None:
            self._page_ahead.drop()

    def process_frame(self, vad: EnergyVAD, frame: bytes, recorder=None, async_run: bool = True) -> dict | None:
        """Feed one mic frame. Returns the routed result when it completes an utterance with words in it."""
        was_speaking = vad.is_speaking
        wav_bytes = vad.feed(frame)
        if wav_bytes is None:
            if vad.is_speaking:
                self.maybe_probe_stop(vad)
                self.maybe_guess(vad)
            elif was_speaking:  # too short to be speech
                self.discard_utterance()
            return None
        clocks = LatencyClocks(endpoint_ms=vad.last_endpoint_ms)
        guess, self._guess, self._paused = self._guess, None, False
        self._last_activity = time.monotonic()

        def _record(text: str, kind: str, asr_ms) -> None:
            if recorder is None:
                return
            try:
                recorder.record_utterance(
                    wav_bytes,
                    transcript=text,
                    asr_ms=asr_ms,
                    rms=round(pcm16_rms(wav_bytes[44:]) if len(wav_bytes) > 44 else 0.0, 1),
                    route_kind=kind,
                )
            except Exception:
                pass

        try:
            asr_res = self._asr.transcribe_wav(wav_bytes)
        except Exception as exc:
            self.discard_utterance()
            self.write_screen(f"⚠ ASR error: {str(exc)[:64]}", color="amber", ttl=4.0)
            self._emit({"event": "voice.asr_error", "error": str(exc)})
            return None
        text = asr_res.get("text") or ""
        if not text:
            _record("", "empty_asr", asr_res.get("asr_ms"))
            self.discard_utterance()
            return None
        self._sync_phase("heard")
        clocks.mark("feedback")
        self._sync_bar("voice", {
            "listening": True,
            "mode": self.mode,
            "heard": text[:96],
            "screens": "Both screens" if self.mode == "live" else "Workspace 8",
            "pid": os.getpid(),
        })
        self._emit({"event": "voice.transcript", "text": text, "asr_ms": asr_res.get("asr_ms")})
        with self._lock:
            stopped = self._partial_stop
            self._partial_stop = None
            self._utt_id += 1
        if stopped is not None and (is_stop_command(text) or _is_only_stop_words(text)) and not (
            is_global_stop_command(text) and stopped["scope"] != "all"
        ):
            # The probe already carried this stop out mid-utterance
            with self._lock:
                self._locked_target = None
            if stopped["slot_id"]:
                self._set_tile_voice_focus(stopped["slot_id"], locked=False)
            routed = {"ok": True, "kind": "stop", "partial": True, **stopped}
        else:
            routed = self.handle_utterance(text, async_run=async_run, clocks=clocks, spoken_at=self._utt_onset, guess=guess)
        if routed.get("kind") != "run":
            self._settle_phase()
        _record(text, str((routed or {}).get("kind") or ""), asr_res.get("asr_ms"))
        return routed

    def _screen_label(self, pointer_target: dict | None) -> str:
        try:
            st = self._rpc("state", {"target": "live", "fresh": False})
            mons = [m for m in ((st or {}).get("monitors") or []) if isinstance(m, dict) and not m.get("disabled")]
            if len(mons) >= 2:
                ordered = sorted(mons, key=lambda m: (int(m.get("x", 0)), int(m.get("y", 0))))
                mon_id = None
                if isinstance(pointer_target, dict) and pointer_target.get("monitor") is not None:
                    mon_id = pointer_target.get("monitor")
                cur = (st or {}).get("cursor") or {}
                cx = cur.get("x")
                for idx, m in enumerate(ordered):
                    if mon_id is not None and (m.get("id") == mon_id or m.get("name") == mon_id):
                        return "Left screen" if idx == 0 else ("Right screen" if idx == len(ordered) - 1 else str(m.get("name") or "Screen"))
                    if cx is not None:
                        mx = int(m.get("x", 0))
                        mw = int(m.get("width", 1920))
                        if mx <= float(cx) < mx + mw:
                            return "Left screen" if idx == 0 else ("Right screen" if idx == len(ordered) - 1 else str(m.get("name") or "Screen"))
                return "Both screens"
        except Exception:
            pass
        return "Live screen"

    def _contextualize_goal(self, text: str) -> str:
        """Carry forward recent spoken intent when the user gives a short follow-up/correction."""
        now = time.monotonic()
        clean = " ".join((text or "").split()).strip()
        self._recent_turns = [(t, s) for (t, s) in self._recent_turns if (now - t) <= 180.0][-4:]
        low = clean.lower()
        is_followup = (
            low.startswith(("no,", "no ", "actually", "instead", "try ", "use ", "on ", "in ", "not ", "wrong "))
            or (len(clean.split()) <= 10 and any(w in low for w in ("window", "tab", "screen", "that one", "this one", "it")))
        )
        prev_goal = self._recent_turns[-1][1] if self._recent_turns else ""
        self._recent_turns.append((now, clean))
        if is_followup and prev_goal and prev_goal.lower() != low:
            return f"{prev_goal} — Clarification: {clean}"
        return clean

    def handle_utterance(
        self,
        text: str,
        async_run: bool = True,
        pointer_target: dict | None = None,
        clocks: LatencyClocks | None = None,
        spoken_at: float | None = None,
        meant: "understand.Understood | None" = None,
        after_gen: int | None = None,
        guess: _Guess | None = None,
    ) -> dict:
        """Process one transcribed utterance using speech-onset locked target or global overrides.

        spoken_at (time.monotonic() at speech onset) is set only for words heard by the microphone.
        meant and after_gen are set when a queued request starts: it was understood when it was said, and it only
        starts if nothing was stopped or asked for since run after_gen ended.
        guess is what the text model was asked in the pause before this utterance ended; it counts only for the same words.
        """
        self._last_activity = time.monotonic()
        answered = self._answer_gate_by_voice(text, spoken_at) if meant is None else None
        if answered is not None:
            with self._lock:
                self._locked_target = None
            return answered
        with self._lock:
            locked = pointer_target if pointer_target is not None else self._locked_target
            self._locked_target = None
        if locked is None and self.pointer_aware:
            locked = self.probe_pointer_target()
        if locked and locked.get("kind") == "swarm_slot":
            self._set_tile_voice_focus(locked["slot_id"], locked=False)

        route = classify_utterance(text, default_mode=self.mode, pointer_target=locked)
        kind = route["kind"]
        if kind == "empty":
            return {"ok": True, "kind": "empty"}
        if kind == "run" and meant is None and _is_filler_utterance(text):
            return {"ok": True, "kind": "ignored_filler", "text": text}

        live = self.mode == "live" and not route.get("slot_id")
        # A clear stop never waits for the model; "stop the video" does, because it may not be meant for us
        unsure_stop = kind == "stop" and not is_clear_stop(text)
        if live and meant is None and (kind == "run" or unsure_stop):
            meant = self._ask_meaning(text, spoken_at, guess)
            if meant is not None:
                if meant.pace and (meant.kind == "pace" or meant.pace != "normal"):
                    self.set_pace(meant.pace, text)
                if meant.kind in ("ignore", "wait", "pace"):
                    return {"ok": True, "kind": meant.kind, "text": text, "pace_ms": self._pace_ms}
                if meant.kind == "stop":
                    route = {"kind": "stop", "scope": meant.scope or "active", "text": text}
                else:
                    route = {**route, "kind": "run", "goal": meant.goal, "route_mode": "live"}
                kind = route["kind"]
                if meant.kind == "queue":
                    with self._lock:
                        waits = self._is_running() or bool(self._handing_over)
                        full = waits and len(self._queued) >= MAX_QUEUED
                        if waits and not full:
                            self._queued.append({"text": text, "pointer_target": locked, "meant": meant})
                    if full:
                        self._emit({"event": "voice.queue_full", "goal": meant.goal})
                        self.write_screen(f"{MAX_QUEUED} already waiting, not added: {meant.goal[:48]}", color="amber", ttl=4.0)
                        return {"ok": False, "kind": "queue_full", "goal": meant.goal, "text": text}
                    if waits:
                        self._emit({"event": "voice.queued", "goal": meant.goal})
                        self.write_screen(f"Next: {meant.goal[:72]}", color="cyan", ttl=4.0)
                        return {"ok": True, "kind": "queued", "goal": meant.goal, "text": text}

        if kind == "run" and meant is None:  # a hidden desktop is only pointed at too
            meant = understand.show_only(text)
        if meant is not None and kind == "run":
            route["goal"] = meant.goal
        elif kind == "run" and route.get("goal"):
            route["goal"] = self._contextualize_goal(str(route["goal"]))

        if kind == "stop":
            res = self.handle_stop(
                reason="voice_stop",
                scope=str(route.get("scope") or "all"),
                slot_id=str(route.get("slot_id") or ""),
            )
            return {"ok": True, "kind": "stop", **res}

        if kind == "layout":
            lres = self._layout_fn(route)
            op = str(route.get("op") or "grid")
            if lres.get("ok"):
                self.write_screen(f"⊞ Tiled ({op}) · {lres.get('ms', 0)}ms", color="green", ttl=2.5)
            else:
                self.write_screen(f"⚠ Layout ({op}): {str(lres.get('error') or 'failed')[:50]}", color="amber", ttl=3.0)
            ev = {"ok": bool(lres.get("ok")), "kind": "layout", "op": op, "result": lres}
            self._emit({"event": "voice.layout", **ev})
            return ev

        if kind == "swarm":
            eff_max = self.max_slots if self.max_slots is not None else load_swarm_config().max_slots
            if self.max_slots is not None:
                try:
                    self._rpc("swarm.configure", {"max_slots": int(self.max_slots)})
                except Exception:
                    pass
            if self.ensure_tile_viewer:
                ensure_tile_viewer_running(max_slots=eff_max, sock_path=self.sock_path)

            # Plan concrete executable tasks (URL/cmd/goal) from natural language when planner enabled or live swarm.
            # Allow planning up to 16 queued tasks across `eff_max` concurrent slots so continuous Factory queues work cleanly!
            plan_cap = max(eff_max, 24) if (self.mode == "swarm" and not self._custom_rpc and self._task_planner is None) else eff_max
            planned_items: list[dict]
            if self._task_planner is not None:
                planned_items = self._task_planner(route["text"], eff_max) or []
            elif route.get("count") or len(route.get("tasks") or []) > 1:
                planned_items = [
                    {"name": g[:28], "url": _guess_url_for_text(g), "cmd": [], "goal": g}
                    for g in (route.get("tasks") or [])[:plan_cap]
                ]
            elif self.mode == "swarm" and not self._custom_rpc:
                planned_items = plan_swarm_tasks(route["text"], max_slots=plan_cap)
            else:
                planned_items = [
                    {"name": g[:28], "url": _guess_url_for_text(g), "cmd": [], "goal": g}
                    for g in (route.get("tasks") or [route["text"]])[:plan_cap]
                ]
            if not planned_items:
                planned_items = [{"name": route["text"][:28], "url": "", "cmd": [], "goal": route["text"]}]

            submitted = []
            task_goals = []
            for item in planned_items[:plan_cap]:
                goal = str(item.get("goal") or "").strip()
                if not goal:
                    continue
                task_goals.append(goal)
                sub_params: dict = {
                    "goal": goal,
                    "name": str(item.get("name") or goal[:28])[:28],
                    "allow": self.allow_categories,
                }
                if item.get("url"):
                    sub_params["url"] = str(item["url"])
                if item.get("cmd"):
                    sub_params["cmd"] = list(item["cmd"])
                if self.keep_open:
                    sub_params["keep_open"] = True
                    sub_params["reap_delay_s"] = 0.0
                sub = self._rpc("swarm.submit", sub_params)
                submitted.append(sub)
            names = [str(it.get("name") or it.get("goal", ""))[:22] for it in planned_items[:plan_cap]]
            if len(names) == 1:
                label = names[0]
            else:
                label = f"{len(names)} tasks: " + ", ".join(names[:4]) + ("..." if len(names) > 4 else "")
            self.write_screen(f"▶ SWARM · {label}", color="cyan", ttl=5.0)
            ev = {
                "ok": True,
                "kind": "swarm",
                "global_override": bool(route.get("global_override")),
                "tasks": task_goals,
                "planned": planned_items[:plan_cap],
                "submitted": submitted,
            }
            self._emit({"event": "voice.swarm_submitted", **ev})
            return ev

        # Targeted single-desktop or hovered-slot run with mid-flight steering
        goal = route["goal"]
        own_words = text
        eff_session = str(route.get("session") or self.session)
        # End the old run before looking for the tab, so it cannot act in the meantime
        steered = self._supersede() if live and after_gen is None else False
        eff_mode = "bg" if route.get("slot_id") else ("live" if route.get("route_mode") == "live" else "bg")
        eff_target = "live" if eff_mode == "live" else f"bg:{eff_session}"
        slot_tag = f"[{route['slot_id']}] " if route.get("slot_id") else ""

        # Zero-seat own-cursor routing for live voice:
        # 1. Match any live Brave/Chromium CDP tab by spoken site/title/hover (or fall back to the
        #    currently visible browser tab on screen) and drive it over zero-seat CDP with our OWN
        #    Skydive overlay cursor — NEVER moves user's physical mouse and NEVER silently spawns
        #    unexpected background swarm Google windows on the user's workspace!
        # 2. No page in front: the native app that is, over the real mouse and keyboard (oma_use_native_live).
        cdp_match = native_match = seen = command = None
        if eff_mode == "live" and self._live_lane:
            try:
                live_st = self._rpc("state", {"target": "live", "fresh": True})
            except Exception:
                live_st = None
            # The cleaned-up goal may have dropped "on my GitHub window", so look at the spoken words too
            named = goal if meant is None or text in goal else f"{text} {goal}"
            cdp_match = self._find_tab_fn(named, live_state=live_st, pointer_target=locked, allow_active_fallback=True)
            if self._native_lane:
                focused = next((str(w.get("address") or "") for w in (live_st or {}).get("windows") or [] if w.get("focused")), "")
                follow_up = time.monotonic() - self._browser_then[0] <= 90.0 and focused == self._browser_then[1]
                front = pick_window(named, live_st, locked, cdp_match, follow_up)
                command = desktop_command(text, goal)  # only the native lane gets it: on a page, "go to workspace 2" can be a link
                if front is not None:
                    native_match, cdp_match = window_match(front, live_st), None
                elif command and command[0] == "workspace":
                    native_match = {"window": {}, "title": "Desktop", "url": ""}
                if cdp_match is not None:
                    self._browser_then = (time.monotonic(), focused)
            seen = cdp_match or native_match
            self._last_title = str((seen or {}).get("title") or "")
            self._front_title = (0.0, "")
            if seen is None:
                self.write_screen("○ No web page in view — bring a tab to the front, or say 'in background'", color="amber", ttl=3.0)
                ev = {"ok": False, "kind": "no_live_tab", "goal": goal}
                self._emit({"event": "voice.no_live_tab", **ev})
                if steered or after_gen is not None:
                    self._sync_bar("live", {"active": False, "status": "", "goal": "", "phase": ""})
                    self._queue_cleared(self._take_queue(), "no_live_tab")
                return ev

        if route.get("window_context") and not route.get("slot_id"):
            goal_for_runner = f"{goal} (in window '{route['window_context']}')"
        else:
            goal_for_runner = goal

        with self._lock:
            if after_gen is not None and after_gen != self._active_gen:
                self._emit({"event": "voice.superseded", "goal": goal, "gen": after_gen})
                return {"ok": False, "kind": "superseded", "goal": goal}
            self._active_cancel.set()
            alive = self._active_thread is not None and self._active_thread.is_alive()
            if steered or alive:
                steered = True
                try:
                    self._rpc("preempt", {"target": eff_target, "reason": "voice_steer"})
                except Exception:
                    pass
            self._active_gen += 1
            my_gen = self._active_gen
            my_cancel = threading.Event()
            self._active_cancel = my_cancel
            self._active_goal = self._last_goal = goal
            self._last_goal_stopped = False
            turn = None
            if eff_mode == "live":
                turn = self._turn = self._turns.start(
                    text, goal, meant.kind if meant is not None else "task",
                    title=str((seen or {}).get("title") or ""), url=str((seen or {}).get("url") or ""),
                )

        prefix = "↻ Steering:" if steered else "▶"
        self.write_screen(f"{prefix} {slot_tag}{goal[:72]}", color="amber" if steered else "cyan", ttl=6.0)
        if eff_mode == "live":
            wctx = str((seen.get("title") if seen else route.get("window_context")) or "").strip()
            screen_lbl = str(seen.get("screen_label") or "Live screen") if seen else self._screen_label(locked)
            status_line = f"{wctx[:36]} — {goal[:56]}" if wctx else goal[:80]
            self._sync_bar("live", {
                "active": True,
                "screen": screen_lbl,
                "window": wctx[:42],
                "goal": goal[:80],
                "status": status_line[:96],
            })
        self._emit({
            "event": "voice.dispatch",
            "goal": goal,
            "steered": steered,
            "mode": "live_cdp" if cdp_match else "live_native" if native_match else eff_mode,
            "session": eff_session,
            "slot_id": route.get("slot_id") or "",
            "pointer_target": locked,
            "gen": my_gen,
        })

        clocks = clocks or LatencyClocks()
        live_line = [status_line if eff_mode == "live" else ""]

        def _on_phase(phase: str) -> None:
            if not my_cancel.is_set():
                self._sync_phase(phase, f"{phase.capitalize()} · {self._pace_tag()}{live_line[0]}")

        def _on_status(line: str) -> None:
            live_line[0] = str(line)
            if not my_cancel.is_set():
                self._sync_bar("live", {"active": True, "screen": screen_lbl})

        def _emit_clocks(status: str) -> None:
            clocks.mark("done")
            fields = {"gen": my_gen, "goal": goal[:120], "status": status, **clocks.as_dict()}
            log_event("voice.clocks", **fields)
            rec = get_active_recorder()
            if rec is not None:
                rec.record_event("voice.clocks", **fields)
            self._emit({"event": "voice.clocks", **fields})

        def _worker() -> dict:
            show = meant is not None and meant.show
            try:
                if seen is not None:
                    more: dict = {}
                    if show:
                        from oma_use_act import pointer
                        more["show_fn"] = pointer(self._rpc, "live", live_st, seen.get("window_rect"))
                    elif not (meant is not None and meant.kind == "step") and (check := for_tasks()) is not None:
                        more["second_fn"] = check  # one spoken step stays instant
                    lane = {"tab_match": cdp_match} if cdp_match is not None else {"match": native_match, "command": None if show else command}
                    res = (self._live_run_fn if cdp_match is not None else self._native_run_fn)(
                        goal=goal,
                        **lane,
                        rpc_fn=self._rpc,
                        allow_categories=self.allow_categories,
                        max_steps=24,
                        cancel_event=my_cancel,
                        on_status=_on_status,
                        on_phase=_on_phase,
                        clocks=clocks,
                        approval_fn=lambda info: self._ask_approval(info, my_cancel),
                        safety_mode_fn=load_safety_mode,
                        step_delay_fn=lambda: self._pace_ms,
                        on_action=lambda info: self._turns.acted(turn, info),
                        recent_turns_fn=lambda: self._turns.prompt_line(skip=turn),
                        **({"step_count": meant.count} if meant is not None and meant.kind == "step" else {}),
                        **({"spoken": own_words} if cdp_match is not None and self._live_run_fn is run_live_cdp_goal and own_words != goal else {}),
                        **({"page_ahead": self._page_ahead} if self._page_ahead is not None and cdp_match is not None else {}),
                        **more,
                    )
                else:
                    res = self._run_fn(
                        goal=goal_for_runner,
                        mode=eff_mode,
                        session=eff_session,
                        allow_categories=self.allow_categories,
                        sock_path=self.sock_path,
                        rpc_fn=self._rpc,
                        **({"show_only": True} if show else {}),
                    )
            except Exception as exc:
                res = {"ok": False, "status": "error", "error": str(exc)}
            if eff_mode == "live":
                _emit_clocks("preempted" if my_cancel.is_set() else str(res.get("status") or ("done" if res.get("ok") else "error")))

            with self._lock:
                stale = my_cancel.is_set() or my_gen != self._active_gen
                if not stale:
                    self._active_goal = ""

            if stale:
                ev_stale = {"event": "voice.superseded", "goal": goal, "gen": my_gen}
                self._emit(ev_stale)
                return {"ok": False, "status": "superseded", "goal": goal}

            self._last_activity = time.monotonic()
            status = str(res.get("status") or ("done" if res.get("ok") else "error"))
            self._turns.end(turn, "done" if res.get("ok") else "blocked" if status == "blocked_safety" else "not possible there" if status == "cannot" else "stopped" if status == "yielded" else "failed")
            if eff_mode == "live":
                self._sync_bar("live", {"active": False, "status": "", "goal": "", "phase": "done"})
            if status == "blocked_safety":
                cat = res.get("category") or "policy"
                reason_txt = str(res.get("reason") or "Protected field. It will not act here without you.")[:120]
                answer = str(res.get("gate") or "")
                note = {"deny": "Denied, so it was not done", "timeout": "No answer in time, so it was not done"}.get(answer)
                self.write_screen(f"⚠ {slot_tag}{note or f'SafetyGuard ({cat}): {reason_txt[:56]}'}", color="amber", ttl=6.0)
                wctx = str((seen.get("title") if seen else route.get("window_context")) or "").strip()
                # An answered request, or read-only mode, leaves nothing for the card to ask
                if not answer and cat != "read_only":
                    self._sync_bar("safety", {
                        "paused": True,
                        "source": "live" if eff_mode == "live" else "bg",
                        "gateId": "", "domain": "", "canAlwaysDomain": False,
                        "slotId": str(route.get("slot_id") or ""),
                        "title": f"Paused on {wctx or cat}",
                        "detail": reason_txt,
                        "category": str(cat),
                    })
            elif res.get("ok"):
                summary = str(res.get("summary") or goal)
                # An answer is shown whole, and stays long enough to be read
                self.write_screen(f"✓ {slot_tag}{summary}", color="green", ttl=max(5.0, min(30.0, len(summary) / 15)), most=NOTE_MAX)
            elif status == "incomplete" and res.get("summary"):  # what it found is still worth reading, but not as an answer
                text = f"{res.get('error')}. It found: {res['summary']}"
                self.write_screen(f"⚠ {slot_tag}{text}", color="amber", ttl=max(6.0, min(30.0, len(text) / 15)), most=NOTE_MAX)
            elif status == "yielded":  # it gave way, which is no failure
                self.write_screen(f"■ {slot_tag}{res.get('error')}", color="amber", ttl=5.0)
            else:
                err = str(res.get("error") or res.get("reason") or status)[:72]
                self.write_screen(f"✗ {slot_tag}{err}", color="red", ttl=5.0)

            self._emit({"event": "voice.result", "goal": goal, "slot_id": route.get("slot_id") or "", "result": res})
            with self._lock:
                if my_gen != self._active_gen:
                    return res
                waiting = self._queued.popleft() if res.get("ok") and self._queued else None
                dropped = [] if res.get("ok") else self._take_queue()
                self._handing_over = my_gen if waiting is not None else 0
                if self._active_thread is threading.current_thread():
                    self._active_thread = None  # finished: what starts now is not steering this run
            self._queue_cleared(dropped, status)
            if waiting is not None:
                try:
                    self.handle_utterance(async_run=async_run, after_gen=my_gen, **waiting)
                finally:
                    with self._lock:
                        if self._handing_over == my_gen:
                            self._handing_over = 0
            return res

        if not async_run:
            res = _worker()
            return {
                "ok": bool(res.get("ok")),
                "kind": "run",
                "steered": steered,
                "goal": goal,
                "session": eff_session,
                "slot_id": route.get("slot_id") or "",
                "pointer_target": locked,
                "result": res,
            }

        t = threading.Thread(target=_worker, name=f"oma-voice-run-{my_gen}", daemon=True)
        with self._lock:
            begins = my_gen == self._active_gen
            if begins:
                self._active_thread = t
                t.start()
        if not begins:  # stopped or replaced meanwhile
            if eff_mode == "live" and not self._is_running():
                self._sync_bar("live", {"active": False, "status": "", "goal": "", "phase": ""})
            return {"ok": False, "kind": "superseded", "goal": goal}
        return {
            "ok": True,
            "kind": "run",
            "steered": steered,
            "goal": goal,
            "session": eff_session,
            "slot_id": route.get("slot_id") or "",
            "pointer_target": locked,
            "async": True,
            "gen": my_gen,
        }

    def run_mic_loop(self, once: bool = False) -> int:
        """Open continuous microphone capture, run EnergyVAD (speech-onset lock) -> ASR -> router."""
        if not resolve_asr_endpoint(self.cfg.asr_url):
            raise RuntimeError(
                "No ASR endpoint configured. Add [voice] asr_url = \"...\" to ~/.config/oma-use/config.toml "
                "or pass OMA_USE_ASR_URL."
            )
        mic_cmd = detect_mic_command(self.cfg.mic_device)
        if not mic_cmd:
            raise RuntimeError("No audio capture binary found (install pipewire pw-record or alsa-utils arecord).")

        self._warm_model()
        vad = self.make_vad()
        proc = subprocess.Popen(
            mic_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        assert proc.stdout is not None
        self._last_activity = time.monotonic()
        pa_tag = " · pointer-aware" if self.pointer_aware else ""
        # Center bar pill renders voice state cleanly; skip redundant floating Layer-Shell banner in live mode
        live_pill_text = f"● OMA-USE MIC LIVE ({self.mode}{pa_tag}) · Alt+/ to stop"
        if self.mode != "live":
            self.write_screen(live_pill_text, color="cyan", ttl=5.0, ann_id="oma-voice-live")
        self._sync_bar("voice", {
            "listening": True,
            "mode": self.mode,
            "heard": "",
            "screens": "Both screens" if self.mode == "live" else "Workspace 8",
            "safetyMode": load_safety_mode(),
            "pid": os.getpid(),
        })
        self._emit({
            "event": "voice.started",
            "mode": self.mode,
            "mic_cmd": mic_cmd[0],
            "pointer_aware": self.pointer_aware,
            "tts_enabled": False,
        })

        def _handle_sig(*_args):
            self._stop_event.set()
            try:
                proc.terminate()
            except Exception:
                pass

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)

        def _check_external_mute() -> bool:
            cmd_str = (self.cfg.mute_check_cmd or "").strip()
            if not cmd_str:
                return False
            try:
                argv = shlex.split(cmd_str)
                if not argv:
                    return False
                cp = subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=0.18, check=False)
                return cp.returncode == 0
            except Exception:
                return False

        last_hover_poll = 0.0
        last_pill_refresh = time.monotonic()
        last_mute_poll = 0.0
        externally_muted = False
        recorder: LiveSessionRecorder | None = None
        if self.mode == "live" and not once and os.environ.get("OMA_USE_RECORD_SESSION", "1") != "0":
            try:
                recorder = LiveSessionRecorder(mic_device=self.cfg.mic_device, record_video=self.cfg.record_video)
                rec_dir = recorder.start()
                set_active_recorder(recorder)
                self._emit({"event": "voice.recorder_started", "session_dir": rec_dir})
            except Exception as exc:
                recorder = None
                self._emit({"event": "voice.recorder_error", "error": str(exc)})
        try:
            while not self._stop_event.is_set():
                chunk = proc.stdout.read(FRAME_BYTES)
                if not chunk:
                    break
                if len(chunk) < FRAME_BYTES:
                    continue
                now = time.monotonic()
                if (now - last_pill_refresh) >= 3.5:
                    last_pill_refresh = now
                    if self.mode != "live":
                        pill_txt = "○ SWARM MIC PAUSED (external dictation)" if externally_muted else live_pill_text
                        self.write_screen(pill_txt, color="amber" if externally_muted else "cyan", ttl=5.0, ann_id="oma-voice-live")
                if self.cfg.mute_check_cmd and (now - last_mute_poll) >= 0.25:
                    last_mute_poll = now
                    was_muted = externally_muted
                    externally_muted = _check_external_mute()
                    if externally_muted and not was_muted:
                        vad.reset()
                        self.discard_utterance()
                        self.write_screen("○ SWARM MIC PAUSED (external dictation)", color="amber", ttl=4.0, ann_id="oma-voice-live")
                    elif not externally_muted and was_muted:
                        self.write_screen(live_pill_text, color="cyan", ttl=5.0, ann_id="oma-voice-live")
                if externally_muted:
                    continue
                if vad.is_speaking:
                    self._last_activity = now
                elif self.pointer_aware and (now - last_hover_poll) >= 0.18:
                    last_hover_poll = now
                    self.update_idle_hover()

                routed = self.process_frame(vad, chunk, recorder=recorder, async_run=not once)
                if routed is not None:
                    if once:
                        break
                elif self.cfg.idle_timeout_s > 0:
                    active_busy = self._active_thread is not None and self._active_thread.is_alive()
                    if not active_busy and (time.monotonic() - self._last_activity) >= self.cfg.idle_timeout_s:
                        self.write_screen("Voice idle — closed", color="cyan", ttl=2.0)
                        self._emit({"event": "voice.idle_timeout", "idle_timeout_s": self.cfg.idle_timeout_s})
                        break
        finally:
            if self._gate_open:  # closing the mic ends the process: do not leave a request nobody can answer
                self._active_cancel.set()
                t = self._active_thread
                if t is not None:
                    t.join(1.0)
            if recorder is not None:
                set_active_recorder(None)
                try:
                    rec_sum = recorder.stop()
                    self._emit({"event": "voice.recorder_stopped", **rec_sum})
                    if spawn_auto_distill(rec_sum):
                        self._emit({"event": "voice.world_distill", "session_dir": rec_sum["session_dir"]})
                except Exception:
                    pass
            self._forget_ahead()
            self._sync_bar("voice", {"listening": False, "heard": "", "pid": 0})
            self._sync_bar("live", {"active": False, "status": "", "goal": "", "phase": ""})
            try:
                self._rpc("annotate.clear", {"target": self.annotate_target, "id": "oma-voice-live"})
            except Exception:
                pass
            if self._hovered_slot_id:
                self._set_tile_voice_focus("", locked=False)
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return 0


def spawn_auto_distill(summary: dict) -> bool:
    """With [world] auto_distill on, learn from the session that just ended, in a detached process."""
    if int(summary.get("steps") or 0) < 2 or load_world_config().auto_distill == "off":
        return False
    subprocess.Popen(
        [sys.executable, os.path.join(_HERE, "oma_use_world.py"), "distill", "--auto", str(summary["session_dir"])],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    return True


def _runtime_voice_dir() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/oma-use-{os.getuid()}"
    d = os.path.join(base, "oma-use")
    os.makedirs(d, exist_ok=True)
    return d


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def ensure_tile_viewer_running(max_slots: int | None = None, sock_path: str | None = None) -> int | None:
    """Ensure the frameless `oma-use swarm --tile` viewer daemon is running so WS 8 tiles map live."""
    rdir = _runtime_voice_dir()
    pid_path = os.path.join(rdir, "tile-viewer.pid")
    if os.path.isfile(pid_path):
        try:
            old_pid = int(open(pid_path, "r", encoding="utf-8").read().strip())
            if _pid_alive(old_pid):
                return old_pid
        except Exception:
            pass
    tile_ui = os.path.join(_HERE, "oma_use_tile_ui.py")
    if not os.path.isfile(tile_ui):
        return None
    env = dict(os.environ)
    env.setdefault("GDK_SCALE", "1")
    if not env.get("WAYLAND_DISPLAY"):
        rt = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        for cand in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(rt, cand)):
                env["WAYLAND_DISPLAY"] = cand
                break
    cmd = [sys.executable, tile_ui, "--fps", str(load_swarm_config().tile_fps)]
    if max_slots is not None:
        cmd.extend(["--max-slots", str(int(max_slots))])
    if sock_path:
        cmd.extend(["--socket", str(sock_path)])
    try:
        log_fh = open(slot_log_path("tile-manager"), "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
            )
        finally:
            log_fh.close()
        with open(pid_path, "w", encoding="utf-8") as fh:
            fh.write(str(proc.pid))
        return proc.pid
    except Exception:
        return None


def _run_cancel_hook(cmd_str: str, timeout_s: float = 0.25) -> bool:
    """Run optional user-configured pre-press cancel command (e.g. to discard an active dictation take)."""
    raw = (cmd_str or "").strip()
    if not raw:
        return False
    try:
        argv = shlex.split(raw)
        if not argv:
            return False
        subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout_s, check=False)
        return True
    except Exception:
        return False


class HoldTapController:
    """Hold-to-Talk (>=250ms) vs Quick-Tap (<250ms) Open Voice toggle state machine for compositor hotkeys.

    - On press (`down`):
      1. Fires optional `on_press_cancel_cmd` (discards any active external dictation take).
      2. Locks pointer target at press onset (<1ms): hovering a live tile -> `SWARM · SLOT N` (+ tile border pulse),
         anywhere else -> `SWARM · WS 8`.
      3. Immediately begins PCM16 recording so zero opening syllables are clipped.
    - On release (`up`):
      * Held < `hold_threshold_ms` (default 250ms): discards clip and toggles continuous Open Voice Mode
        (`oma-use voice --swarm --pointer-aware --keep-open`).
      * Held >= `hold_threshold_ms`: stops mic, transcribes via configured ASR (primary + fallback),
        and routes via `VoiceController(mode="swarm", pointer_aware=True, keep_open=True)`.
    """

    def __init__(
        self,
        cfg: VoiceConfig | None = None,
        state_dir: str | None = None,
        sock_path: str | None = None,
        clock=None,
        cancel_fn=None,
        voice_controller: VoiceController | None = None,
        asr_client: ASRClient | None = None,
        start_rec_fn=None,
        stop_rec_fn=None,
        toggle_open_fn=None,
    ) -> None:
        self.cfg = cfg if cfg is not None else load_voice_config()
        self.state_dir = state_dir or _runtime_voice_dir()
        os.makedirs(self.state_dir, exist_ok=True)
        self.sock_path = sock_path
        self._clock = clock or time.monotonic
        self._cancel_fn = cancel_fn
        self._ctrl = voice_controller
        self._asr = asr_client
        self._start_rec_fn = start_rec_fn
        self._stop_rec_fn = stop_rec_fn
        self._toggle_open_fn = toggle_open_fn

    @property
    def _state_path(self) -> str:
        return os.path.join(self.state_dir, "voice-trigger.json")

    @property
    def _pcm_path(self) -> str:
        return os.path.join(self.state_dir, "voice-ptt.pcm")

    @property
    def _open_pid_path(self) -> str:
        return os.path.join(self.state_dir, "voice-open.pid")

    def _get_ctrl(self) -> VoiceController:
        if self._ctrl is None:
            eff_mode = self.cfg.default_mode if self.cfg.default_mode in ("live", "swarm", "bg") else "swarm"
            self._ctrl = VoiceController(
                cfg=self.cfg,
                mode=eff_mode,
                pointer_aware=self.cfg.pointer_aware,
                keep_open=(eff_mode == "swarm"),
                ensure_tile_viewer=(eff_mode == "swarm"),
                sock_path=self.sock_path,
            )
        return self._ctrl

    def _get_asr(self) -> ASRClient:
        if self._asr is None:
            self._asr = ASRClient(self.cfg)
        return self._asr

    def _default_start_rec(self) -> int:
        mic_cmd = detect_mic_command(self.cfg.mic_device)
        if not mic_cmd:
            return 0
        out_fh = open(self._pcm_path, "wb")
        try:
            proc = subprocess.Popen(
                mic_cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return int(proc.pid)
        finally:
            out_fh.close()

    def _default_stop_rec(self, pid: int) -> bytes:
        if pid and _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGINT)
            except OSError:
                pass
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline and _pid_alive(pid):
                time.sleep(0.015)
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        try:
            with open(self._pcm_path, "rb") as fh:
                return fh.read()
        except OSError:
            return b""

    def _default_toggle_open_voice(self) -> dict:
        ctrl = self._get_ctrl()
        if os.path.isfile(self._open_pid_path):
            try:
                pid = int(open(self._open_pid_path, "r", encoding="utf-8").read().strip())
            except Exception:
                pid = 0
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    os.remove(self._open_pid_path)
                except OSError:
                    pass
                ctrl.write_screen("■ OMA-USE VOICE · OFF", color="amber", ttl=2.0)
                ctrl._sync_bar("voice", {"listening": False, "heard": "", "pid": 0})
                return {"ok": True, "action": "open_voice_stopped", "pid": pid}
            try:
                os.remove(self._open_pid_path)
            except OSError:
                pass

        eff_mode = self.cfg.default_mode if self.cfg.default_mode in ("live", "swarm", "bg") else "swarm"
        mode_flag = "--live" if eff_mode == "live" else ("--bg" if eff_mode == "bg" else "--swarm")
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            mode_flag,
            "--pointer-aware" if self.cfg.pointer_aware else "--no-pointer-aware",
        ]
        if eff_mode == "swarm":
            cmd.append("--keep-open")
        if self.sock_path:
            cmd.extend(["--socket", str(self.sock_path)])
        env = dict(os.environ)
        env.setdefault("GDK_SCALE", "1")
        log_fh = open(slot_log_path("voice-open"), "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
            )
        finally:
            log_fh.close()
        with open(self._open_pid_path, "w", encoding="utf-8") as fh:
            fh.write(str(proc.pid))
        ctrl._sync_bar("voice", {
            "listening": True,
            "mode": eff_mode,
            "heard": "",
            "screens": "Both screens" if eff_mode == "live" else "Workspace 8",
            "pid": proc.pid,
        })
        ctrl.write_screen("● OMA-USE VOICE · ON", color="cyan", ttl=3.0)
        return {"ok": True, "action": "open_voice_started", "mode": eff_mode, "pid": proc.pid}

    def stop_open_voice(self, stop_work: bool = False) -> dict:
        ctrl = self._get_ctrl()
        stopped_pid = 0
        if os.path.isfile(self._open_pid_path):
            try:
                pid = int(open(self._open_pid_path, "r", encoding="utf-8").read().strip())
            except Exception:
                pid = 0
            if _pid_alive(pid):
                stopped_pid = pid
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            try:
                os.remove(self._open_pid_path)
            except OSError:
                pass
        ctrl._sync_bar("voice", {"listening": False, "heard": "", "pid": 0})
        work_res = None
        if stop_work:
            for g in approval.pending_gates():  # a paused run in another process has no other way to hear this
                approval.decide("deny", str(g["gate_id"]))
            work_res = ctrl.handle_stop(reason="bar_stop", scope="all")
        return {"ok": True, "action": "voice_stopped", "pid": stopped_pid, "stopped_work": bool(stop_work), "work": work_res}

    def down(self) -> dict:
        """Handle hotkey press: cancel external dictation, lock pointer target, show pill, start mic."""
        cancelled_external = False
        if self._cancel_fn is not None:
            cancelled_external = bool(self._cancel_fn())
        elif self.cfg.on_press_cancel_cmd:
            cancelled_external = _run_cancel_hook(self.cfg.on_press_cancel_cmd)

        ctrl = self._get_ctrl()
        locked = ctrl.probe_pointer_target() if self.cfg.pointer_aware else None
        if locked and locked.get("kind") == "swarm_slot":
            slot_num = locked.get("slot_num") or locked.get("slot_id")
            ctrl._set_tile_voice_focus(str(locked["slot_id"]), locked=True)
            pill = f"● SWARM · SLOT {slot_num}"
            ctrl.write_screen(pill, color="green", ttl=20.0)
        elif self.cfg.default_mode == "live":
            pill = "● OMA-USE · LISTENING"
            ctrl.write_screen(pill, color="green", ttl=20.0)
        else:
            pill = "● SWARM · WS 8"
            ctrl.write_screen(pill, color="cyan", ttl=20.0)

        ctrl._sync_bar("voice", {
            "listening": True,
            "mode": self.cfg.default_mode,
            "heard": "",
            "screens": "Both screens" if self.cfg.default_mode == "live" else "Workspace 8",
            "pid": os.getpid(),
        })

        rec_pid = self._start_rec_fn() if self._start_rec_fn is not None else self._default_start_rec()
        press_ts = float(self._clock())
        state = {
            "press_ts": press_ts,
            "rec_pid": int(rec_pid or 0),
            "locked_target": locked,
            "pill": pill,
            "cancelled_external": cancelled_external,
        }
        tmp = self._state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, self._state_path)
        hover_desc = ""
        if isinstance(locked, dict):
            hover_desc = str(locked.get("slot_id") or locked.get("class") or locked.get("kind") or "")
        log_event(
            "voice.trigger",
            action="down",
            hover_target=hover_desc,
            pill=pill,
            rec_pid=int(rec_pid or 0),
            cancel_hook_fired=cancelled_external,
        )
        return {"ok": True, "event": "trigger.down", **state}

    def up(self) -> dict:
        """Handle hotkey release: quick tap (<250ms) toggles open voice; hold (>=250ms) runs PTT."""
        if not os.path.isfile(self._state_path):
            return {"ok": True, "event": "trigger.up", "action": "ignored_no_press"}
        try:
            with open(self._state_path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
        except Exception:
            state = {}
        try:
            os.remove(self._state_path)
        except OSError:
            pass

        press_ts = float(state.get("press_ts") or 0.0)
        rec_pid = int(state.get("rec_pid") or 0)
        locked = state.get("locked_target")
        held_ms = max(0.0, (float(self._clock()) - press_ts) * 1000.0)
        hover_desc = ""
        if isinstance(locked, dict):
            hover_desc = str(locked.get("slot_id") or locked.get("class") or locked.get("kind") or "")

        t_release = time.monotonic()
        pcm = self._stop_rec_fn(rec_pid) if self._stop_rec_fn is not None else self._default_stop_rec(rec_pid)
        try:
            if os.path.isfile(self._pcm_path):
                os.remove(self._pcm_path)
        except OSError:
            pass

        ctrl = self._get_ctrl()
        if locked and isinstance(locked, dict) and locked.get("kind") == "swarm_slot":
            ctrl._set_tile_voice_focus(str(locked["slot_id"]), locked=False)

        # Quick tap (< hold_threshold_ms) -> toggle continuous hands-free Open Voice Mode
        if held_ms < float(self.cfg.hold_threshold_ms):
            res = self._toggle_open_fn() if self._toggle_open_fn is not None else self._default_toggle_open_voice()
            log_event(
                "voice.trigger",
                action="up",
                mode="open_toggle",
                held_ms=round(held_ms, 1),
                hover_target=hover_desc,
                toggle_action=res.get("action"),
            )
            return {"ok": True, "event": "trigger.up", "mode": "tap", "held_ms": round(held_ms, 1), **res}

        # Hold (>= hold_threshold_ms) -> Push-to-Talk straight to locked slot or live/swarm!
        ctrl._sync_bar("voice", {"listening": False, "heard": "", "pid": 0})
        min_bytes = int(SAMPLE_RATE * 2 * 0.12)  # >=120ms PCM16
        if not pcm or len(pcm) < min_bytes:
            ctrl.write_screen("○ SWARM · (no audio)", color="amber", ttl=2.0)
            log_event(
                "voice.trigger",
                action="up",
                mode="ptt",
                held_ms=round(held_ms, 1),
                hover_target=hover_desc,
                audio_bytes=len(pcm or b""),
                error="empty_audio",
            )
            return {"ok": True, "event": "trigger.up", "mode": "hold", "held_ms": round(held_ms, 1), "action": "empty_audio"}

        log_event(
            "voice.trigger",
            action="up",
            mode="ptt",
            held_ms=round(held_ms, 1),
            hover_target=hover_desc,
            audio_bytes=len(pcm),
            rms=round(pcm16_rms(pcm), 1),
        )
        ctrl.write_screen("◌ SWARM · Transcribing...", color="cyan", ttl=4.0)
        try:
            wav_bytes = pcm16_to_wav(pcm)
            clocks = LatencyClocks(endpoint_ms=(time.monotonic() - t_release) * 1000.0)
            asr_res = self._get_asr().transcribe_wav(wav_bytes)
        except Exception as exc:
            ctrl.write_screen(f"⚠ ASR error: {str(exc)[:60]}", color="red", ttl=4.0)
            return {"ok": False, "event": "trigger.up", "mode": "hold", "held_ms": round(held_ms, 1), "error": str(exc)}

        text = str(asr_res.get("text") or "").strip()
        if not text:
            ctrl.write_screen("○ SWARM · (heard nothing)", color="amber", ttl=2.0)
            return {"ok": True, "event": "trigger.up", "mode": "hold", "held_ms": round(held_ms, 1), "action": "empty_transcript"}

        # For hovered-slot direct run, execute synchronously in this detached trigger-up process so pill updates on completion;
        # for swarm.submit, oma-used runs slots in daemon threads so handle_utterance returns immediately!
        ctrl._sync_phase("heard")
        clocks.mark("feedback")
        routed = ctrl.handle_utterance(text, async_run=False, pointer_target=locked, clocks=clocks, spoken_at=press_ts)
        if routed.get("kind") != "run":
            ctrl._settle_phase()
        return {
            "ok": bool(routed.get("ok", True)),
            "event": "trigger.up",
            "mode": "hold",
            "held_ms": round(held_ms, 1),
            "transcript": text,
            "asr_ms": asr_res.get("asr_ms"),
            "fallback_used": bool(asr_res.get("fallback_used", False)),
            "routed": routed,
        }


def voice_status(cfg: VoiceConfig) -> dict:
    mic_cmd = detect_mic_command(cfg.mic_device)
    endpoint = resolve_asr_endpoint(cfg.asr_url)
    fallback_ep = resolve_asr_endpoint(cfg.asr_fallback_url)
    return {
        "ok": True,
        "tts_enabled": False,
        "pointer_aware": cfg.pointer_aware,
        "annotate_enabled": cfg.annotate,
        "layer_shell_available": layer_shell_available(),
        "asr_url": cfg.asr_url,
        "asr_endpoint": endpoint,
        "asr_fallback_endpoint": fallback_ep,
        "asr_configured": bool(endpoint or fallback_ep),
        "asr_model": cfg.asr_model,
        "mic_backend": os.path.basename(mic_cmd[0]) if mic_cmd else "",
        "mic_available": bool(mic_cmd),
        "mic_device": cfg.mic_device or "default",
        "vad_silence_ms": cfg.vad_silence_ms,
        "pre_roll_ms": cfg.pre_roll_ms,
        "speculative": cfg.speculative,
        "vad_rms_threshold": cfg.vad_rms_threshold,
        "idle_timeout_s": cfg.idle_timeout_s,
        "hold_threshold_ms": cfg.hold_threshold_ms,
        "cancel_hook_configured": bool(cfg.on_press_cancel_cmd),
    }


def voice_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `oma-use voice`."""
    args_list = list(sys.argv[1:] if argv is None else argv)

    if args_list and args_list[0] == "status":
        p = argparse.ArgumentParser(prog="oma-use voice status")
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        st = voice_status(load_voice_config())
        if ns.json:
            print(json.dumps(st, indent=2))
        else:
            print(
                f"oma-use voice (silent — ZERO TTS, pointer-aware={'on' if st['pointer_aware'] else 'off'}, "
                f"annotations={'on' if st['annotate_enabled'] else 'off'})"
            )
            print(f"  ASR endpoint:  {st['asr_endpoint'] or '(unconfigured — set [voice].asr_url)'}")
            if st["asr_fallback_endpoint"]:
                print(f"  ASR fallback:  {st['asr_fallback_endpoint']}")
            print(f"  ASR model:     {st['asr_model']}")
            print(f"  Mic backend:   {st['mic_backend'] or '(missing pw-record/arecord)'} (device: {st['mic_device']})")
            print(f"  VAD silence:   {st['vad_silence_ms']} ms (rms threshold {st['vad_rms_threshold']})")
            print(f"  Hold/Tap gate: {st['hold_threshold_ms']:.0f} ms (cancel hook: {'on' if st['cancel_hook_configured'] else 'off'})")
            print(f"  Idle timeout:  {st['idle_timeout_s']} s")
            print(f"  Layer-Shell:   {'available' if st['layer_shell_available'] else 'unavailable'}")
        return 0

    if args_list and args_list[0] == "trigger":
        p = argparse.ArgumentParser(prog="oma-use voice trigger")
        p.add_argument("action", choices=["down", "up"])
        p.add_argument("--socket", default=None)
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        ht = HoldTapController(cfg=load_voice_config(), sock_path=ns.socket)
        res = ht.down() if ns.action == "down" else ht.up()
        if ns.json:
            print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 1

    if args_list and args_list[0] == "toggle":
        p = argparse.ArgumentParser(prog="oma-use voice toggle")
        p.add_argument("--mode", choices=["live", "swarm", "bg"], default=None)
        p.add_argument("--socket", default=None)
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        cfg = load_voice_config()
        if ns.mode:
            cfg.default_mode = ns.mode
        ht = HoldTapController(cfg=cfg, sock_path=ns.socket)
        res = ht._default_toggle_open_voice()
        if ns.json:
            print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 1

    if args_list and args_list[0] == "stop":
        p = argparse.ArgumentParser(prog="oma-use voice stop")
        p.add_argument("--voice-only", action="store_true", help="Only close open mic without stopping active runs")
        p.add_argument("--socket", default=None)
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        ht = HoldTapController(cfg=load_voice_config(), sock_path=ns.socket)
        res = ht.stop_open_voice(stop_work=not ns.voice_only)
        if ns.json:
            print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 1

    if args_list and args_list[0] == "gates":
        p = argparse.ArgumentParser(prog="oma-use voice gates", description="List the actions that wait for a person's approval")
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        gates = approval.pending_gates()
        if ns.json:
            print(json.dumps(gates))
        for g in [] if ns.json else gates:
            print(f"{g['gate_id']}  {g.get('origin') or 'live'}  {g['category']}  {g.get('action') or ''} \"{g.get('label') or ''}\"  {g['domain']}")
        return 0

    if args_list and args_list[0] in ("approve", "deny"):
        cmd = args_list[0]
        p = argparse.ArgumentParser(prog=f"oma-use voice {cmd}")
        p.add_argument("--gate", default="", help="Request ID (default: the one that is waiting)")
        if cmd == "approve":
            p.add_argument("--always-domain", action="store_true", help="Also allow this category on this domain from now on")
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        ok, why = approval.person_at_machine() if cmd == "approve" else (True, "")
        if ok:
            res = approval.decide("deny" if cmd == "deny" else ("always" if ns.always_domain else "once"), ns.gate)
        else:
            res = {"ok": False, "error": why}
        log_event("voice.gate", action=cmd, gate_id=res.get("gate_id") or ns.gate, ok=res["ok"], error=res.get("error"))
        if ns.json:
            print(json.dumps(res))
        if not res["ok"]:
            print(f"oma-use voice {cmd}: {res['error']}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if args_list and args_list[0] == "mode":
        p = argparse.ArgumentParser(prog="oma-use voice mode", description="Safety mode for live browser runs")
        p.add_argument("mode", nargs="?", choices=["ask", "auto", "read_only"])
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        cur = load_safety_mode()
        if ns.mode and SAFETY_MODES.index(ns.mode) > SAFETY_MODES.index(cur):
            ok, why = approval.person_at_machine()  # anyone may tighten; loosening needs a person
            if not ok:
                print(f"oma-use voice mode: {why}", file=sys.stderr)
                return 1
        if ns.mode:
            try:
                save_safety_mode(ns.mode)
            except (OSError, ValueError) as exc:
                print(f"oma-use voice mode: {exc}", file=sys.stderr)
                return 1
            cur = ns.mode
            update_bar_status("voice", {"safetyMode": cur})
            log_event("voice.safety_mode", mode=cur)
        print(json.dumps({"ok": True, "safety_mode": cur}) if ns.json else cur)
        return 0

    if args_list and args_list[0] == "clear-safety":
        p = argparse.ArgumentParser(prog="oma-use voice clear-safety")
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        if approval.pending_gates():
            print("oma-use voice clear-safety: a live run is waiting; use 'voice approve' or 'voice deny'", file=sys.stderr)
            return 1
        update_bar_status("safety", {"paused": False, "slotId": "", "title": "", "detail": "", "category": ""})
        if ns.json:
            print(json.dumps({"ok": True, "action": "safety_cleared"}))
        return 0

    if args_list and args_list[0] == "dispatch":
        p = argparse.ArgumentParser(prog="oma-use voice dispatch")
        p.add_argument("text", help="Spoken/natural-language command to dispatch into Swarm or hovered tile")
        p.add_argument("--no-keep-open", action="store_true", help="Auto-reap finished slots instead of keeping open")
        p.add_argument("--no-tile-viewer", action="store_true", help="Do not auto-launch tile viewer daemon")
        p.add_argument("--no-pointer-aware", action="store_true")
        p.add_argument("--max-slots", type=int, default=None)
        p.add_argument("--socket", default=None)
        p.add_argument("-j", "--json", action="store_true")
        ns = p.parse_args(args_list[1:])
        cfg = load_voice_config()
        ctrl = VoiceController(
            cfg=cfg,
            mode="swarm",
            max_slots=ns.max_slots,
            pointer_aware=not ns.no_pointer_aware,
            keep_open=not ns.no_keep_open,
            ensure_tile_viewer=not ns.no_tile_viewer,
            sock_path=ns.socket,
        )
        res = ctrl.handle_utterance(ns.text, async_run=False)
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"dispatched ({res.get('kind')}): ok={res.get('ok')} tasks={len(res.get('tasks') or [])}")
        return 0 if res.get("ok", True) else 1

    p = argparse.ArgumentParser(
        prog="oma-use voice",
        description="Always-open pointer-aware silent voice channel (ZERO TTS; hover any tile/window & talk naturally).",
    )
    mode_grp = p.add_mutually_exclusive_group()
    mode_grp.add_argument("--bg", action="store_true", help="Route spoken goals to hidden bg desktop (default)")
    mode_grp.add_argument("--live", action="store_true", help="Route spoken goals to live Wayland display")
    mode_grp.add_argument("--swarm", action="store_true", help="Route spoken goals into parallel oma-use swarm slots")
    p.add_argument("-S", "--session", default="default", help="Named bg session (default: default)")
    p.add_argument("--max-slots", type=int, default=None, help="Override swarm concurrency threshold (1..32)")
    p.add_argument("--allow", default="", help="Comma-separated SafetyGuard categories to allow for this voice session")
    p.add_argument("--vad-silence-ms", type=int, default=None, help="Silence endpointer in ms (default from config: 350)")
    p.add_argument("--idle-timeout", type=float, default=None, help="Auto-close after N idle seconds (0 disables)")
    p.add_argument("--mic", default=None, help="Optional PipeWire/ALSA mic target device")
    pa_grp = p.add_mutually_exclusive_group()
    pa_grp.add_argument("--pointer-aware", dest="pointer_aware", action="store_true", default=None, help="Hover-to-target routing locked at speech onset (ON by default)")
    pa_grp.add_argument("--no-pointer-aware", dest="pointer_aware", action="store_false", help="Disable pointer-aware hover routing")
    p.add_argument("--record-video", action="store_true", help="With --live: also film the whole monitor into session.mp4 (OFF by default; masked keyframes, trace and voice clips are kept either way)")
    p.add_argument("--keep-open", action="store_true", help="Keep finished swarm slots open for follow-up hover steering")
    p.add_argument("--no-annotate", action="store_true", help="Disable click-through on-screen callout notes")
    p.add_argument("--once", action="store_true", help="Process one spoken utterance and exit")
    p.add_argument("--socket", default=None, help="Custom oma-used socket path")
    p.add_argument("-j", "--json", action="store_true", help="Emit NDJSON events to stdout")
    ns = p.parse_args(args_list)

    cfg = load_voice_config()
    if ns.vad_silence_ms is not None:
        cfg.vad_silence_ms = max(100, min(3000, ns.vad_silence_ms))
    if ns.idle_timeout is not None:
        cfg.idle_timeout_s = max(0.0, min(3600.0, ns.idle_timeout))
    if ns.mic is not None:
        cfg.mic_device = ns.mic
    if ns.pointer_aware is not None:
        cfg.pointer_aware = ns.pointer_aware
    if ns.no_annotate:
        cfg.annotate = False
    if ns.record_video:
        cfg.record_video = True

    mode = "swarm" if ns.swarm else ("live" if ns.live else "bg")
    allows = [c.strip().lower() for c in ns.allow.split(",") if c.strip()]

    def _printer(ev: dict) -> None:
        if ns.json:
            print(json.dumps(ev), flush=True)
        else:
            name = ev.get("event", "")
            if name == "voice.started":
                pa = " · pointer-aware" if ev.get("pointer_aware") else ""
                print(f"oma-use voice listening ({mode}{pa} · silent · {ev.get('mic_cmd')}) — hover & talk, say 'stop' anytime.", flush=True)
            elif name == "voice.transcript":
                print(f"  heard ({ev.get('asr_ms')} ms): {ev.get('text')}", flush=True)
            elif name == "voice.preempted":
                print(f"  STOPPED ({ev.get('scope') or 'active'}, {ev.get('preempt_ms')} ms)", flush=True)
            elif name == "voice.result":
                res = ev.get("result") or {}
                tag = f"[{ev['slot_id']}] " if ev.get("slot_id") else ""
                print(f"  result {tag}ok={res.get('ok')} status={res.get('status')} {res.get('summary') or res.get('reason') or ''}", flush=True)
            elif name == "voice.idle_timeout":
                print(f"  idle timeout ({ev.get('idle_timeout_s')}s) — closing voice channel.", flush=True)

    ctrl = VoiceController(
        cfg=cfg,
        mode=mode,
        session=ns.session,
        allow_categories=allows,
        max_slots=ns.max_slots,
        annotate=cfg.annotate,
        pointer_aware=cfg.pointer_aware,
        keep_open=ns.keep_open or (mode == "swarm"),
        ensure_tile_viewer=(mode == "swarm"),
        sock_path=ns.socket,
        on_event=_printer,
    )
    try:
        return ctrl.run_mic_loop(once=ns.once)
    except RuntimeError as exc:
        print(f"oma-use voice: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(voice_main())
