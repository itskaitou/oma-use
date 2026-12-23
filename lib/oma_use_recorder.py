#!/usr/bin/env python3
"""Live Session Flight Recorder for oma-use voice & CUA sessions.

Captures a complete, self-contained debugging bundle for every live voice session under:
  ~/.local/state/oma-use/sessions/<YYYYMMDD-HHMMSS>/
    - session.mp4                      (only with record_video: monitor video + mic audio via wf-recorder)
    - trace.jsonl                      (full prompts, raw VLM outputs, parsed actions, visual diffs, ASR timings)
    - frames/run-NN-step-NN-raw.jpg    (exact keyframe sent to the VLM)
    - frames/run-NN-step-NN-click.jpg  (annotated keyframe with click crosshair, action, why, latency)
    - audio/utt-NNN.wav                (trimmed voice clips emitted by VAD)
    - summary.json                     (quick session summary & pointers)
  plus symlink ~/.local/state/oma-use/sessions/latest -> newest session dir.

Zero third-party dependencies (stdlib + PIL if installed + optional wf-recorder). MIT License.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_RECORDER: "LiveSessionRecorder | None" = None


def sessions_root() -> str:
    base = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "oma-use")
    return os.path.join(base, "sessions")


def get_active_recorder() -> "LiveSessionRecorder | None":
    with _ACTIVE_LOCK:
        return _ACTIVE_RECORDER


def set_active_recorder(rec: "LiveSessionRecorder | None") -> None:
    global _ACTIVE_RECORDER
    with _ACTIVE_LOCK:
        _ACTIVE_RECORDER = rec


def _wayland_env() -> dict[str, str]:
    """The environment for wf-recorder, with WAYLAND_DISPLAY found when the caller did not inherit it."""
    env = dict(os.environ)
    if not env.get("WAYLAND_DISPLAY"):
        rt = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        env["XDG_RUNTIME_DIR"] = rt
        for name in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(rt, name)):
                env["WAYLAND_DISPLAY"] = name
                break
    return env


def _pick_record_monitor() -> str:
    """The monitor showing the browser window used last, else the focused monitor.

    A normal browser window wins over an installed web app (class like "brave-x.com__-Default"): both run in the
    browser, but live runs mostly drive tabs. follow_window() corrects a wrong guess once the first run starts.
    """
    try:
        mons = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, timeout=1.5))
    except Exception:
        mons = []
    if not isinstance(mons, list) or not mons:
        return ""
    try:
        clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=1.5))
    except Exception:
        clients = []
    active_ws_to_mon: dict[int, str] = {}
    focused_mon = ""
    for m in mons:
        if not isinstance(m, dict) or m.get("disabled"):
            continue
        name = str(m.get("name") or "")
        if m.get("focused") and name:
            focused_mon = name
        aw = m.get("activeWorkspace")
        if isinstance(aw, dict) and aw.get("id") is not None and name:
            active_ws_to_mon[int(aw["id"])] = name
    best: tuple[tuple[bool, int], str] | None = None
    for c in clients if isinstance(clients, list) else []:
        if not isinstance(c, dict) or c.get("hidden"):
            continue
        cls = str(c.get("class") or "").lower()
        ws = c.get("workspace")
        ws_id = ws.get("id") if isinstance(ws, dict) else None
        if any(b in cls for b in ("brave", "chromium", "chrome")) and ws_id in active_ws_to_mon:
            used = c.get("focusHistoryID")  # 0 is the focused window
            rank = ("__" in cls, int(used) if isinstance(used, int) and used >= 0 else 1 << 20)
            if best is None or rank < best[0]:
                best = (rank, active_ws_to_mon[ws_id])
    return best[1] if best else focused_mon or str(mons[0].get("name") or "")


def _monitor_of_window(window: dict[str, Any] | None) -> str:
    """Name of the monitor that shows this window right now, empty when unknown or not on screen."""
    address = str((window or {}).get("address") or "")
    if not address:
        return ""
    try:
        mons = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, timeout=1.5))
        clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=1.5))
        ws_id = next(c["workspace"]["id"] for c in clients if c.get("address") == address)
        return next((str(m["name"]) for m in mons if not m.get("disabled") and m["activeWorkspace"]["id"] == ws_id), "")
    except Exception:
        return ""


def _annotate_keyframe(
    img_bytes: bytes,
    *,
    vw: int,
    vh: int,
    step: int,
    action: dict[str, Any],
    visual_diff: float | None = None,
) -> bytes:
    """Stamp a crisp crosshair + action/why banner onto a keyframe JPEG (returns original bytes if PIL absent)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return img_bytes
    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        iw, ih = im.size
        d = ImageDraw.Draw(im)

        kind = str(action.get("action") or "?").lower()
        why = str(action.get("why") or action.get("summary") or "")[:64]
        vlm_ms = action.get("_vlm_ms")
        ms_s = f"{float(vlm_ms):.0f}ms" if vlm_ms is not None else ""
        diff_s = f" diff={visual_diff:.1f}" if visual_diff is not None else ""

        # Top translucent-style dark banner with step metadata
        banner = f"STEP {step} · {kind}"
        if action.get("text"):
            banner += f" {str(action['text'])[:24]!r}"
        if ms_s:
            banner += f" · {ms_s}"
        if diff_s:
            banner += diff_s
        if why:
            banner += f" · {why}"
        d.rectangle([0, 0, iw, 24], fill=(15, 23, 36))
        d.text((8, 6), banner[:135], fill=(230, 245, 255))

        # Draw target crosshair if action has viewport (x, y)
        if action.get("x") is not None and action.get("y") is not None:
            sx = float(action["x"]) * (iw / max(1.0, float(vw)))
            sy = float(action["y"]) * (ih / max(1.0, float(vh)))
            sx = max(0.0, min(float(iw - 1), sx))
            sy = max(0.0, min(float(ih - 1), sy))
            col = (34, 197, 94) if kind in ("click", "click_type") else (56, 189, 248)
            for r in (16, 10, 4):
                d.ellipse([sx - r, sy - r, sx + r, sy + r], outline=col, width=2)
            d.line([sx - 22, sy, sx + 22, sy], fill=col, width=2)
            d.line([sx, sy - 22, sx, sy + 22], fill=col, width=2)
            lbl = f"({int(round(float(action['x'])))},{int(round(float(action['y'])))})"
            d.rectangle([sx + 18, max(26, sy - 10), sx + 18 + len(lbl) * 7 + 8, max(44, sy + 8)], fill=(15, 23, 36))
            d.text((sx + 22, max(28, sy - 8)), lbl, fill=col)

        out = io.BytesIO()
        im.save(out, format="JPEG", quality=80, optimize=True)
        return out.getvalue()
    except Exception:
        return img_bytes


class LiveSessionRecorder:
    """Thread-safe per-session flight recorder (video + keyframes + full prompts + audio clips)."""

    def __init__(
        self,
        *,
        root_dir: str | None = None,
        mic_device: str = "",
        record_video: bool = False,
        max_sessions: int = 20,
        fps: int = 15,
    ) -> None:
        self.root_dir = root_dir or sessions_root()
        self.mic_device = (mic_device or "").strip()
        self.record_video = bool(record_video)
        self.max_sessions = max(1, int(max_sessions))
        self.fps = max(5, min(30, int(fps)))

        self.session_id = time.strftime("%Y%m%d-%H%M%S")
        self.session_dir = os.path.join(self.root_dir, self.session_id)
        self.frames_dir = os.path.join(self.session_dir, "frames")
        self.audio_dir = os.path.join(self.session_dir, "audio")
        self.trace_path = os.path.join(self.session_dir, "trace.jsonl")
        self.video_path = os.path.join(self.session_dir, "session.mp4")
        self.summary_path = os.path.join(self.session_dir, "summary.json")

        self._lock = threading.Lock()
        self._started_at = 0.0
        self._run_seq = 0
        self._utt_seq = 0
        self._step_count = 0
        self._video_proc: subprocess.Popen | None = None
        self._video_monitor = ""
        self._video_stop_reason = ""
        self._video_moving = False
        self._video_parts: list[str] = []
        self._closed = False

    def _prune_old_sessions(self) -> None:
        try:
            entries = [
                d for d in os.listdir(self.root_dir)
                if d != "latest" and os.path.isdir(os.path.join(self.root_dir, d))
            ]
            entries.sort()
            while len(entries) > self.max_sessions:
                old = entries.pop(0)
                if old == self.session_id:
                    continue
                shutil.rmtree(os.path.join(self.root_dir, old), ignore_errors=True)
        except OSError:
            pass

    def _write_trace(self, rec: dict[str, Any]) -> None:
        payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()), "t_rel_s": round(time.monotonic() - self._started_at, 3), **rec}
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                with open(self.trace_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass

    def start(self) -> str:
        os.makedirs(self.frames_dir, exist_ok=True)
        os.makedirs(self.audio_dir, exist_ok=True)
        self._started_at = time.monotonic()
        self._prune_old_sessions()

        # Update `latest` symlink atomically
        latest_link = os.path.join(self.root_dir, "latest")
        tmp_link = latest_link + f".tmp.{os.getpid()}"
        try:
            if os.path.lexists(tmp_link):
                os.unlink(tmp_link)
            os.symlink(self.session_dir, tmp_link)
            os.replace(tmp_link, latest_link)
        except OSError:
            pass

        video_started = False
        if self.record_video and shutil.which("wf-recorder"):
            self._video_proc = self._spawn_video(_pick_record_monitor())
            video_started = self._video_proc is not None

        self._write_trace({
            "event": "session.start",
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            "video_started": video_started,
            "video_monitor": self._video_monitor,
            "mic_device": self.mic_device,
        })
        return self.session_dir

    def _spawn_video(self, mon: str) -> subprocess.Popen | None:
        """Start recording this monitor into the next free file: session.mp4, then session-2.mp4 and so on."""
        part = len(self._video_parts) + 1
        path = self.video_path if part == 1 else os.path.join(self.session_dir, f"session-{part}.mp4")
        cmd = [
            "wf-recorder",
            "-D",  # without it a still screen yields no frames, and SIGINT waits for the next one
            "-r", str(self.fps),
            "-c", "libx264",
            "-p", "preset=ultrafast",
            "-p", "crf=28",
            "-y",
        ]
        if mon:
            cmd.extend(["-o", mon])
        if self.mic_device:
            cmd.append(f"--audio={self.mic_device}")  # as a separate word it is ignored: default mic
        cmd.extend(["-f", path])
        try:
            with open(os.path.join(self.session_dir, "wf-recorder.log"), "ab") as log_fh:
                proc = subprocess.Popen(
                    cmd, env=_wayland_env(), stdin=subprocess.DEVNULL, stdout=log_fh, stderr=log_fh, start_new_session=True,
                )
        except OSError:
            return None
        self._video_monitor = mon
        self._video_parts.append(path)
        return proc

    def follow_window(self, window: dict[str, Any] | None) -> bool:
        """Move a running recording to the monitor that shows this window. Never restarts a stopped one."""
        if self._video_proc is None:
            return False
        mon = _monitor_of_window(window)
        with self._lock:
            old = self._video_proc
            if not mon or mon == self._video_monitor or self._closed or old is None or old.poll() is not None:
                return False
            self._video_proc, self._video_moving = None, True
            was = self._video_monitor
        self._stop_video(old)
        with self._lock:
            self._video_moving = False
            if self._closed or self._video_stop_reason:  # stopped for good while moving
                return False
            self._video_proc = self._spawn_video(mon)
            moved = self._video_proc is not None
        self._write_trace({"event": "video.moved", "from": was, "to": mon, "started": moved})
        return moved

    def record_utterance(
        self,
        wav_bytes: bytes | None,
        *,
        transcript: str,
        asr_ms: float | None = None,
        rms: float | None = None,
        route_kind: str = "",
        extra: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            self._utt_seq += 1
            idx = self._utt_seq
        wav_rel = ""
        if wav_bytes:
            wav_rel = f"audio/utt-{idx:03d}.wav"
            try:
                with open(os.path.join(self.session_dir, wav_rel), "wb") as fh:
                    fh.write(wav_bytes)
            except OSError:
                wav_rel = ""
        ev: dict[str, Any] = {
            "event": "voice.utterance",
            "utt_id": idx,
            "wav": wav_rel,
            "audio_bytes": len(wav_bytes or b""),
            "rms": rms,
            "asr_ms": asr_ms,
            "transcript": transcript,
            "route_kind": route_kind,
        }
        if extra:
            ev.update(extra)
        self._write_trace(ev)
        return wav_rel

    def begin_run(self, *, goal: str, url: str, title: str, model: str) -> int:
        with self._lock:
            self._run_seq += 1
            rid = self._run_seq
        self._write_trace({
            "event": "run.start",
            "run_id": rid,
            "goal": goal,
            "url": url,
            "title": title,
            "model": model,
        })
        return rid

    def record_step(
        self,
        *,
        run_id: int,
        step: int,
        url: str,
        vw: int,
        vh: int,
        prompt_text: str,
        raw_vlm: str,
        action: dict[str, Any],
        img_bytes: bytes | None = None,
        visual_diff: float | None = None,
        visual_pingpong: bool = False,
        outcome: str = "",
    ) -> dict[str, str]:
        with self._lock:
            self._step_count += 1
        raw_rel = ""
        ann_rel = ""
        if img_bytes:
            raw_rel = f"frames/run-{run_id:02d}-step-{step:02d}-raw.jpg"
            ann_rel = f"frames/run-{run_id:02d}-step-{step:02d}-click.jpg"
            try:
                with open(os.path.join(self.session_dir, raw_rel), "wb") as fh:
                    fh.write(img_bytes)
                ann_bytes = _annotate_keyframe(
                    img_bytes,
                    vw=vw,
                    vh=vh,
                    step=step,
                    action=action,
                    visual_diff=visual_diff,
                )
                with open(os.path.join(self.session_dir, ann_rel), "wb") as fh:
                    fh.write(ann_bytes)
            except OSError:
                pass
        self._write_trace({
            "event": "run.step",
            "run_id": run_id,
            "step": step,
            "url": url,
            "vw": vw,
            "vh": vh,
            "prompt_text": prompt_text,
            "raw_vlm": raw_vlm,
            "action": {k: v for k, v in (action or {}).items() if not str(k).startswith("_") or k in ("_vlm_ms", "_model")},
            "visual_diff": round(visual_diff, 2) if visual_diff is not None else None,
            "visual_pingpong": bool(visual_pingpong),
            "outcome": outcome,
            "raw_frame": raw_rel,
            "annotated_frame": ann_rel,
        })
        return {"raw_frame": raw_rel, "annotated_frame": ann_rel}

    def end_run(self, *, run_id: int, status: str, steps: int, total_ms: float, summary: str = "", url: str = "") -> None:
        self._write_trace({
            "event": "run.end",
            "run_id": run_id,
            "status": status,
            "steps": steps,
            "total_ms": round(total_ms, 1),
            "summary": summary,
            "url": url,
        })

    def record_event(self, event: str, **fields: Any) -> None:
        self._write_trace({"event": event, **fields})

    @staticmethod
    def _stop_video(vproc: subprocess.Popen | None) -> None:
        if vproc is None or vproc.poll() is not None:
            return
        for send, wait_s in ((lambda: vproc.send_signal(signal.SIGINT), 4.0), (vproc.terminate, 2.0), (vproc.kill, 2.0)):
            try:
                send()
                vproc.wait(timeout=wait_s)
                return
            except Exception:
                continue

    def pause_video_sensitive(self, reason: str = "") -> bool:
        """Stop the unmasked monitor video for the rest of the session; keyframes, trace and audio continue.

        Returns True only for the call that stopped a running recording.
        """
        with self._lock:
            vproc = self._video_proc
            self._video_proc = None
            if not self._video_moving and (vproc is None or vproc.poll() is not None):
                return False
            self._video_stop_reason = str(reason or "sensitive")[:80]
        self._stop_video(vproc)
        self._write_trace({
            "event": "video.stopped_sensitive",
            "reason": self._video_stop_reason,
            "stopped": vproc is None or vproc.poll() is not None,
        })
        return True

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"session_dir": self.session_dir}
            self._closed = True
            vproc = self._video_proc
            self._video_proc = None

        self._stop_video(vproc)

        video_bytes = os.path.getsize(self.video_path) if os.path.isfile(self.video_path) else 0
        summary = {
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            "duration_s": round(max(0.0, time.monotonic() - self._started_at), 2),
            "runs": self._run_seq,
            "steps": self._step_count,
            "utterances": self._utt_seq,
            "video_monitor": self._video_monitor,
            "video_path": self.video_path if video_bytes > 0 else "",
            "video_parts": [p for p in self._video_parts if os.path.isfile(p) and os.path.getsize(p) > 0],
            "video_bytes": video_bytes,
            "video_stopped_sensitive": self._video_stop_reason,
            "trace_path": self.trace_path,
        }
        self._write_trace({"event": "session.end", **summary})
        try:
            with open(self.summary_path, "w", encoding="utf-8") as fh:
                json.dump(summary, fh, indent=2)
        except OSError:
            pass
        return summary
