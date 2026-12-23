#!/usr/bin/env python3
"""Structured JSONL Flight Recorder, per-slot rolling logs, instant SHM snap/grid, and loopback
HTTP/MJPEG live debug stream for `oma-use`.

Storage (XDG_STATE_HOME/oma-use, default ~/.local/state/oma-use):
  - events.jsonl         Structured flight-recorder events (auto-rotates at 10 MiB)
  - slots/slot-N.log     Per-slot rolling log (viewer stderr, spawn errors, step/action trace)

MIT License.
"""
from __future__ import annotations

import datetime
import fcntl
import io
import json
import os
import tempfile
import threading
import time
from typing import Any, Iterator

_MAX_EVENTS_BYTES = 10 * 1024 * 1024  # 10 MiB rotation cap
_MAX_SLOT_LOG_BYTES = 2 * 1024 * 1024  # 2 MiB per-slot rolling cap
_WRITE_LOCK = threading.Lock()


def state_dir(override: str | None = None) -> str:
    if override:
        base = override
    else:
        xdg = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        base = os.path.join(xdg, "oma-use")
    os.makedirs(base, exist_ok=True)
    return base


def events_log_path(state_root: str | None = None) -> str:
    return os.path.join(state_dir(state_root), "events.jsonl")


def slots_log_dir(state_root: str | None = None) -> str:
    d = os.path.join(state_dir(state_root), "slots")
    os.makedirs(d, exist_ok=True)
    return d


def slot_log_path(slot_id: str, state_root: str | None = None) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(slot_id or "slot-0")) or "slot-0"
    return os.path.join(slots_log_dir(state_root), f"{safe}.log")


def bar_status_path(state_root: str | None = None) -> str:
    return os.path.join(state_dir(state_root), "bar-status.json")


def read_bar_status(state_root: str | None = None) -> dict[str, Any]:
    path = bar_status_path(state_root)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def update_bar_status(
    section: str,
    patch: dict[str, Any] | None,
    state_root: str | None = None,
) -> dict[str, Any]:
    """Process-safe atomic section update for ~/.local/state/oma-use/bar-status.json.

    Sections: 'voice', 'live', 'swarm', 'safety'. Watched by Quickshell FileView
    with zero polling timers.
    """
    base = state_dir(state_root)
    path = os.path.join(base, "bar-status.json")
    lock_path = os.path.join(base, ".bar-status.lock")
    sec_key = str(section or "").strip()
    if not sec_key:
        return read_bar_status(state_root)

    with _WRITE_LOCK:
        try:
            with open(lock_path, "a+", encoding="utf-8") as lfh:
                try:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                except OSError:
                    pass
                try:
                    cur: dict[str, Any] = {}
                    if os.path.isfile(path):
                        try:
                            with open(path, "r", encoding="utf-8") as rfh:
                                parsed = json.load(rfh)
                            if isinstance(parsed, dict):
                                cur = parsed
                        except Exception:
                            cur = {}

                    now = int(time.time())
                    if patch is None:
                        cur.pop(sec_key, None)
                    else:
                        sec_val = dict(cur.get(sec_key) if isinstance(cur.get(sec_key), dict) else {})
                        sec_val.update(patch)
                        sec_val["updatedAt"] = now
                        cur[sec_key] = sec_val
                    cur["updatedAt"] = now

                    payload = json.dumps(cur, separators=(",", ":"), default=str)
                    if os.path.isfile(path):
                        # Update in-place under flock so the inode stays stable for Quickshell FileView/inotify
                        with open(path, "r+", encoding="utf-8") as wfh:
                            wfh.seek(0)
                            wfh.write(payload)
                            wfh.truncate()
                            wfh.flush()
                    else:
                        fd, tmp = tempfile.mkstemp(prefix=".bar-status-", suffix=".tmp", dir=base)
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8") as wfh:
                                wfh.write(payload)
                            os.chmod(tmp, 0o644)
                            os.replace(tmp, path)
                        except Exception:
                            try:
                                os.unlink(tmp)
                            except OSError:
                                pass
                            raise
                    return cur
                finally:
                    try:
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        except OSError:
            return {}


def _rotate_if_large(path: str, max_bytes: int) -> None:
    try:
        if os.path.isfile(path) and os.path.getsize(path) >= max_bytes:
            bak = path + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
            except OSError:
                pass
            os.replace(path, bak)
    except OSError:
        pass


def log_event(event: str, state_root: str | None = None, **fields: Any) -> dict:
    """Append one structured JSONL record to events.jsonl (thread-safe, low overhead)."""
    now = time.time()
    rec: dict[str, Any] = {
        "ts": datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "ts_ms": int(round(now * 1000.0)),
        "event": str(event),
    }
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    line = json.dumps(rec, separators=(",", ":"), default=str) + "\n"
    path = events_log_path(state_root)
    with _WRITE_LOCK:
        try:
            _rotate_if_large(path, _MAX_EVENTS_BYTES)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass
    return rec


class LatencyClocks:
    """Perceived-latency clocks for one spoken run; all but endpoint_ms count from the utterance WAV being ready.

    Each clock keeps its first mark only. A clock the run never reached stays None.
    """

    MARKS = ("feedback", "pointer", "action", "answer", "done")

    def __init__(self, endpoint_ms: float | None = None, now: Any = time.monotonic) -> None:
        self._now = now
        self._t0 = now()
        self._lock = threading.Lock()
        self._ms: dict[str, float | None] = {f"{m}_ms": None for m in self.MARKS}
        self.endpoint_ms = None if endpoint_ms is None else round(float(endpoint_ms), 1)

    def mark(self, name: str) -> None:
        key = f"{name}_ms"
        with self._lock:
            if self._ms[key] is None:
                self._ms[key] = round((self._now() - self._t0) * 1000.0, 1)

    def as_dict(self) -> dict[str, float | None]:
        with self._lock:
            return {"endpoint_ms": self.endpoint_ms, **self._ms}


def append_slot_log(slot_id: str, message: str, state_root: str | None = None) -> str:
    """Append a timestamped line to ~/.local/state/oma-use/slots/<slot_id>.log."""
    path = slot_log_path(slot_id, state_root)
    ts = datetime.datetime.now(tz=datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]
    line = f"[{ts}] {str(message).rstrip()}\n"
    with _WRITE_LOCK:
        try:
            _rotate_if_large(path, _MAX_SLOT_LOG_BYTES)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass
    return path


def read_slot_log_tail(slot_id: str, lines: int = 12, state_root: str | None = None) -> str:
    path = slot_log_path(slot_id, state_root)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            all_lines = fh.readlines()
        return "".join(all_lines[-max(1, int(lines)):]).strip()
    except OSError:
        return ""


def read_events(
    last: int = 50,
    event_prefix: str = "",
    slot_id: str = "",
    state_root: str | None = None,
) -> list[dict]:
    """Read the last N matching JSONL events from events.jsonl."""
    path = events_log_path(state_root)
    if not os.path.isfile(path):
        return []
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if event_prefix and not str(obj.get("event") or "").startswith(event_prefix):
                    continue
                if slot_id and str(obj.get("slot_id") or "") != slot_id:
                    continue
                out.append(obj)
    except OSError:
        return []
    return out[-max(1, int(last)):] if last > 0 else out


def follow_events(
    last: int = 25,
    event_prefix: str = "",
    slot_id: str = "",
    state_root: str | None = None,
    poll_s: float = 0.15,
    stop_event: threading.Event | None = None,
) -> Iterator[dict]:
    """Yield the last N events then tail events.jsonl live (handles log rotation cleanly)."""
    for ev in read_events(last=last, event_prefix=event_prefix, slot_id=slot_id, state_root=state_root):
        yield ev
    path = events_log_path(state_root)
    pos = os.path.getsize(path) if os.path.isfile(path) else 0
    while stop_event is None or not stop_event.is_set():
        try:
            if os.path.isfile(path):
                sz = os.path.getsize(path)
                if sz < pos:
                    pos = 0  # rotated
                if sz > pos:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        for raw in fh:
                            raw = raw.strip()
                            if not raw:
                                continue
                            try:
                                obj = json.loads(raw)
                            except Exception:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if event_prefix and not str(obj.get("event") or "").startswith(event_prefix):
                                continue
                            if slot_id and str(obj.get("slot_id") or "") != slot_id:
                                continue
                            yield obj
                        pos = fh.tell()
        except OSError:
            pass
        if stop_event is not None:
            stop_event.wait(poll_s)
        else:
            time.sleep(poll_s)


def format_event_line(ev: dict) -> str:
    """Format one structured flight-recorder event into a crisp single-line terminal log."""
    ts = str(ev.get("ts") or "")
    hhmmss = ts[11:23] if len(ts) >= 23 else ts
    kind = str(ev.get("event") or "event")
    parts: list[str] = []
    if ev.get("slot_id"):
        parts.append(f"[{ev['slot_id']}]")
    if ev.get("action") and kind == "voice.trigger":
        parts.append(str(ev["action"]))
        if ev.get("mode"):
            parts.append(f"mode={ev['mode']}")
        if ev.get("held_ms") is not None:
            parts.append(f"{ev['held_ms']}ms")
        if ev.get("pill"):
            parts.append(f"pill={ev['pill']!r}")
    elif kind == "voice.asr":
        if ev.get("latency_ms") is not None:
            parts.append(f"{ev['latency_ms']}ms")
        if ev.get("rms") is not None:
            parts.append(f"rms={ev['rms']}")
        if ev.get("audio_bytes") is not None:
            parts.append(f"bytes={ev['audio_bytes']}")
        if ev.get("fallback_used"):
            parts.append("FALLBACK")
        if ev.get("transcript"):
            parts.append(f'"{str(ev["transcript"])[:90]}"')
    elif kind == "swarm.plan":
        if ev.get("latency_ms") is not None:
            parts.append(f"{ev['latency_ms']}ms")
        if ev.get("model"):
            parts.append(str(ev["model"]))
        tasks = ev.get("tasks") or []
        parts.append(f"tasks={len(tasks)}")
        if ev.get("fallback_used"):
            parts.append("fallback")
        if ev.get("raw_prompt"):
            parts.append(f'"{str(ev["raw_prompt"])[:72]}"')
    elif kind == "swarm.slot.spawn":
        if ev.get("name"):
            parts.append(f"name={ev['name']!r}")
        if ev.get("url"):
            parts.append(f"url={str(ev['url'])[:64]}")
        elif ev.get("cmd"):
            parts.append(f"cmd={ev['cmd']}")
        if ev.get("goal"):
            parts.append(f'goal="{str(ev["goal"])[:60]}"')
    elif kind == "swarm.slot.action":
        if ev.get("step") is not None:
            parts.append(f"step={ev['step']}")
        if ev.get("subtier"):
            parts.append(str(ev["subtier"]))
        if ev.get("raw_action"):
            parts.append(str(ev["raw_action"])[:64])
        if ev.get("target_xy"):
            parts.append(f"xy={ev['target_xy']}")
        if ev.get("latency_ms") is not None:
            parts.append(f"{ev['latency_ms']}ms")
    elif kind == "swarm.slot.state":
        if ev.get("state"):
            parts.append(f"state={ev['state']}")
        if ev.get("elapsed_ms") is not None:
            parts.append(f"{ev['elapsed_ms']}ms")
        if ev.get("summary"):
            parts.append(f'"{str(ev["summary"])[:72]}"')
    elif kind == "swarm.slot.tile":
        if ev.get("event_kind"):
            parts.append(str(ev["event_kind"]))
        if ev.get("app_id"):
            parts.append(str(ev["app_id"]))
        if ev.get("pid"):
            parts.append(f"pid={ev['pid']}")
        if ev.get("shm_fps") is not None:
            parts.append(f"{ev['shm_fps']}fps")
        if ev.get("exit_code") is not None:
            parts.append(f"rc={ev['exit_code']}")
    elif kind == "voice.pill":
        if ev.get("text"):
            parts.append(f'"{str(ev["text"])[:72]}"')
        if ev.get("rendered") is not None:
            parts.append(f"rendered={ev['rendered']}")
    else:
        for k, v in ev.items():
            if k not in ("ts", "ts_ms", "event", "slot_id"):
                parts.append(f"{k}={str(v)[:60]}")
    if ev.get("error"):
        parts.append(f"ERROR={str(ev['error'])[:96]}")
    return f"{hhmmss} [{kind}] " + " ".join(parts)


# ---------- Instant SHM / BG Frame Snap & Composite Grid ----------

def _capture_slot_image(slot: dict, daemon_contexts: dict, rpc_fn, tmp_dir: str) -> tuple[Any | None, str]:
    """Grab one PIL Image for a slot straight from its zero-copy SHM ring (<5ms), falling back to capture RPC."""
    from PIL import Image

    target = str(slot.get("target") or f"bg:{slot.get('session') or slot.get('slot_id')}")
    ring = ((daemon_contexts.get(target) or {}).get("ring") or {})
    shm_path = str(ring.get("shm_path") or "")
    if shm_path and os.path.isfile(shm_path):
        try:
            from oma_used_wayland import ShmFrameReader
            reader = ShmFrameReader(shm_path)
            try:
                got = reader.read_frame_once()
            finally:
                reader.close()
            if got is not None:
                hdr, buf = got
                w, h = int(hdr["width"]), int(hdr["height"])
                if w > 0 and h > 0 and len(buf) >= w * h * 4:
                    # Cairo FORMAT_RGB24 on little-endian is BGRX
                    im = Image.frombuffer("RGB", (w, h), bytes(buf[: w * h * 4]), "raw", "BGRX", int(hdr["stride"]), 1).copy()
                    return im, "shm"
        except Exception:
            pass

    # Fallback: daemon capture RPC (never touches live display)
    out_p = os.path.join(tmp_dir, f"snap-{slot.get('slot_id', 'slot')}.jpg")
    try:
        cap = rpc_fn("capture", {"target": target, "out_path": out_p, "jpeg_quality": 85, "force": True})
        if cap.get("ok") and os.path.isfile(out_p):
            with Image.open(out_p) as im:
                return im.convert("RGB"), "capture_rpc"
    except Exception:
        pass
    return None, "unavailable"


def render_swarm_grid_image(
    slots: list[dict],
    images_by_slot: dict[str, Any],
    daemon_contexts: dict | None = None,
    tile_w: int = 640,
    tile_h: int = 440,
) -> Any:
    """Compose a crisp labeled diagnostic grid image across all active slots (zero external fonts needed)."""
    from PIL import Image, ImageDraw
    from oma_used_factory import compute_grid

    ordered = sorted(slots, key=lambda s: int(s.get("slot_num") or 0))
    n = len(ordered)
    header_h = 28
    footer_h = 24
    pad = 8
    if n == 0:
        canvas = Image.new("RGB", (720, 200), (14, 18, 28))
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([10, 10, 710, 190], outline=(62, 74, 110), width=2)
        draw.text((24, 86), "oma-use swarm · 0 active slots (press Cmd + / or run oma-use swarm submit)", fill=(160, 178, 210))
        return canvas

    cols, rows = compute_grid(n)
    cell_w = tile_w
    cell_h = header_h + tile_h + footer_h
    total_w = pad + cols * (cell_w + pad)
    total_h = pad + rows * (cell_h + pad)
    canvas = Image.new("RGB", (total_w, total_h), (10, 13, 22))
    draw = ImageDraw.Draw(canvas)
    ctxs = daemon_contexts or {}

    for idx, slot in enumerate(ordered):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (cell_w + pad)
        y0 = pad + r * (cell_h + pad)
        sid = str(slot.get("slot_id") or f"slot-{idx+1}")
        state = str(slot.get("state") or "running")
        name = str(slot.get("name") or sid)[:26]
        acts = int(slot.get("actions_count") or 0)
        target = str(slot.get("target") or "")
        ring = ((ctxs.get(target) or {}).get("ring") or {})
        fps = float(ring.get("shm_avg_fps") or 0.0)

        border_col = (84, 108, 168)
        hdr_bg = (22, 29, 46)
        badge_col = (56, 220, 248)
        if state == "failed":
            border_col = (239, 68, 68)
            hdr_bg = (68, 20, 26)
            badge_col = (252, 165, 165)
        elif state == "safety_paused":
            border_col = (245, 158, 11)
            hdr_bg = (66, 46, 16)
            badge_col = (253, 224, 71)
        elif state == "done":
            border_col = (52, 211, 153)
            hdr_bg = (16, 46, 38)
            badge_col = (110, 231, 183)

        draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], fill=(16, 20, 30), outline=border_col, width=2)
        draw.rectangle([x0 + 2, y0 + 2, x0 + cell_w - 2, y0 + header_h], fill=hdr_bg)
        hdr_txt = f"SLOT {slot.get('slot_num', idx+1)} · {name} · {state.upper()} · {acts} acts · {fps:.1f}fps"
        draw.text((x0 + 10, y0 + 8), hdr_txt[:82], fill=badge_col)

        im = images_by_slot.get(sid)
        if im is not None:
            resized = im.resize((cell_w - 4, tile_h), Image.Resampling.BILINEAR)
            canvas.paste(resized, (x0 + 2, y0 + header_h))
        else:
            draw.text((x0 + 20, y0 + header_h + tile_h // 2 - 6), "(no frame yet)", fill=(120, 130, 155))

        # Draw colored virtual cursor marker if known
        cur = slot.get("cursor")
        sw = max(1, int(slot.get("width") or 844))
        sh = max(1, int(slot.get("height") or 688))
        if isinstance(cur, dict) and (cur.get("x") or cur.get("y")):
            cx = x0 + 2 + int(round(float(cur.get("x", 0)) * (cell_w - 4) / sw))
            cy = y0 + header_h + int(round(float(cur.get("y", 0)) * tile_h / sh))
            draw.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=badge_col, outline=(8, 10, 16), width=1)

        # Footer with last action / summary / error
        fy = y0 + header_h + tile_h
        draw.rectangle([x0 + 2, fy, x0 + cell_w - 2, y0 + cell_h - 2], fill=(18, 22, 34))
        foot = (
            f"ERR: {slot['error']}" if slot.get("error")
            else (f"SAFETY ({slot.get('safety_category')}): {slot.get('safety_reason')}" if state == "safety_paused"
                  else (slot.get("summary") or slot.get("step_label") or slot.get("goal") or ""))
        )
        draw.text((x0 + 10, fy + 6), str(foot)[:86], fill=(212, 222, 240))

    return canvas


def snap_swarm(
    rpc_fn,
    slot_num: int | None = None,
    snap_all: bool = False,
    grid_path: str = "",
    out_dir: str = "",
) -> dict:
    """Capture instant lossless PNG snapshots of active swarm slot(s) and/or composite grid."""
    import tempfile

    sw_st = rpc_fn("swarm.status", {})
    d_st = rpc_fn("status", {})
    slots = list((sw_st or {}).get("slots") or [])
    ctxs = (d_st or {}).get("contexts") or {}

    if slot_num is not None:
        slots = [s for s in slots if int(s.get("slot_num") or 0) == int(slot_num)]

    target_dir = out_dir or os.path.join(state_dir(), "snaps")
    os.makedirs(target_dir, exist_ok=True)

    images: dict[str, Any] = {}
    saved: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="oma-snap-") as tmp_dir:
        for s in sorted(slots, key=lambda x: int(x.get("slot_num") or 0)):
            sid = str(s.get("slot_id") or "")
            t0 = time.monotonic()
            im, src = _capture_slot_image(s, ctxs, rpc_fn, tmp_dir)
            ms = round((time.monotonic() - t0) * 1000.0, 2)
            if im is not None:
                images[sid] = im
                if snap_all or slot_num is not None or not grid_path:
                    out_png = os.path.join(target_dir, f"{sid}.png")
                    im.save(out_png, format="PNG")
                    saved.append({
                        "slot_id": sid,
                        "slot_num": s.get("slot_num"),
                        "name": s.get("name"),
                        "state": s.get("state"),
                        "source": src,
                        "ms": ms,
                        "path": out_png,
                        "size": list(im.size),
                    })
            else:
                saved.append({"slot_id": sid, "slot_num": s.get("slot_num"), "source": src, "ms": ms, "path": ""})

        grid_out = ""
        if grid_path:
            os.makedirs(os.path.dirname(os.path.abspath(grid_path)), exist_ok=True)
            grid_im = render_swarm_grid_image(slots, images, daemon_contexts=ctxs)
            grid_im.save(grid_path, format="PNG")
            grid_out = os.path.abspath(grid_path)

    return {
        "ok": True,
        "active_count": int((sw_st or {}).get("active_count") or 0),
        "queued_count": int((sw_st or {}).get("queued_count") or 0),
        "snaps": saved,
        "grid_path": grid_out,
    }


# ---------- Loopback HTTP / MJPEG / SSE Live Debug Stream Server ----------

_WATCH_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>oma-use swarm live stream</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#090d16;color:#e2e8f0;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;display:grid;grid-template-columns:1fr 440px;height:100vh;overflow:hidden}
.left{display:flex;flex-direction:column;padding:12px;gap:10px;border-right:1px solid #1e293b;overflow:hidden}
.bar{display:flex;justify-content:space-between;align-items:center;font-size:13px;color:#94a3b8}
.bar b{color:#38bdf8}
.stream{flex:1;display:flex;align-items:center;justify-content:center;background:#05080f;border:1px solid #1e293b;border-radius:8px;overflow:hidden}
.stream img{max-width:100%;max-height:100%;object-fit:contain}
.right{display:flex;flex-direction:column;padding:12px;gap:8px;overflow:hidden}
.right h2{font-size:13px;color:#38bdf8;letter-spacing:.05em}
#log{flex:1;overflow-y:auto;font-size:11.5px;line-height:1.45;background:#05080f;border:1px solid #1e293b;border-radius:8px;padding:8px;white-space:pre-wrap;word-break:break-word}
.err{color:#f87171}.ok{color:#34d399}.warn{color:#fbbf24}
</style></head><body>
<div class="left">
  <div class="bar"><span><b>oma-use swarm</b> · live loopback debug stream</span><span id="meta">loading...</span></div>
  <div class="stream"><img id="grid" src="/grid.mjpeg" alt="live swarm grid"></div>
</div>
<div class="right">
  <h2>FLIGHT RECORDER (events.jsonl · SSE)</h2>
  <div id="log"></div>
</div>
<script>
const logEl=document.getElementById('log'), metaEl=document.getElementById('meta');
function addLine(ev){
  const d=document.createElement('div');
  if(ev.error) d.className='err'; else if(ev.event==='voice.asr'||ev.event==='swarm.plan') d.className='ok';
  d.textContent=ev._line || JSON.stringify(ev);
  logEl.appendChild(d);
  while(logEl.childNodes.length>300) logEl.removeChild(logEl.firstChild);
  logEl.scrollTop=logEl.scrollHeight;
}
const es=new EventSource('/events?last=40');
es.onmessage=e=>{try{addLine(JSON.parse(e.data))}catch(_){}};
setInterval(async()=>{
  try{
    const r=await fetch('/status.json'); const j=await r.json();
    const sw=j.swarm||{};
    metaEl.textContent=`active=${sw.active_count||0}/${sw.max_slots||8} queued=${sw.queued_count||0} actions=${sw.total_actions||0}`;
  }catch(_){}
}, 1000);
</script></body></html>
"""


def serve_swarm_http(
    rpc_fn,
    host: str = "127.0.0.1",
    port: int = 8496,
    fps: float = 8.0,
    state_root: str | None = None,
) -> tuple[Any, int]:
    """Start a lightweight loopback-only HTTP server serving /status.json, /events (SSE), /slot/<n>.jpg, /grid.jpg, /grid.mjpeg."""
    import http.server
    import tempfile
    import urllib.parse

    frame_period = 1.0 / max(1.0, min(20.0, float(fps)))
    server_stop = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_bytes(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _jpeg_of_grid(self) -> bytes:
            sw = rpc_fn("swarm.status", {}) or {}
            ds = rpc_fn("status", {}) or {}
            slots = list(sw.get("slots") or [])
            ctxs = ds.get("contexts") or {}
            imgs = {}
            with tempfile.TemporaryDirectory(prefix="oma-mjpeg-") as td:
                for s in slots:
                    im, _ = _capture_slot_image(s, ctxs, rpc_fn, td)
                    if im is not None:
                        imgs[str(s.get("slot_id") or "")] = im
            grid_im = render_swarm_grid_image(slots, imgs, daemon_contexts=ctxs, tile_w=520, tile_h=360)
            buf = io.BytesIO()
            grid_im.save(buf, format="JPEG", quality=78)
            return buf.getvalue()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            p = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if p in ("/", "/index.html"):
                self._send_bytes(200, "text/html; charset=utf-8", _WATCH_HTML.encode("utf-8"))
                return

            if p == "/status.json":
                sw = rpc_fn("swarm.status", {}) or {}
                ds = rpc_fn("status", {}) or {}
                payload = {
                    "ok": True,
                    "ts_ms": int(time.time() * 1000),
                    "swarm": sw,
                    "daemon_pid": ds.get("pid"),
                    "events_log": events_log_path(state_root),
                    "recent_events": read_events(last=15, state_root=state_root),
                }
                self._send_bytes(200, "application/json", json.dumps(payload).encode("utf-8"))
                return

            if p == "/events":
                last_n = int((qs.get("last") or ["30"])[0])
                ev_prefix = (qs.get("event") or [""])[0]
                slot_f = (qs.get("slot") or [""])[0]
                once = str((qs.get("once") or ["0"])[0]).lower() in ("1", "true", "yes")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close" if once else "keep-alive")
                self.end_headers()
                try:
                    if once:
                        for ev in read_events(last=last_n, event_prefix=ev_prefix, slot_id=slot_f, state_root=state_root):
                            out = dict(ev)
                            out["_line"] = format_event_line(ev)
                            self.wfile.write(f"data: {json.dumps(out, default=str)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        return
                    for ev in follow_events(last=last_n, event_prefix=ev_prefix, slot_id=slot_f, state_root=state_root, stop_event=server_stop):
                        out = dict(ev)
                        out["_line"] = format_event_line(ev)
                        chunk = f"data: {json.dumps(out, default=str)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            if p.startswith("/slot/") and p.endswith(".jpg"):
                raw_n = p[len("/slot/"):-4].replace("slot-", "")
                try:
                    snum = int(raw_n)
                except ValueError:
                    self._send_bytes(400, "application/json", b'{"ok":false,"error":"invalid_slot"}')
                    return
                sw = rpc_fn("swarm.status", {}) or {}
                ds = rpc_fn("status", {}) or {}
                match = next((s for s in (sw.get("slots") or []) if int(s.get("slot_num") or 0) == snum), None)
                if not match:
                    self._send_bytes(404, "application/json", b'{"ok":false,"error":"slot_not_found"}')
                    return
                with tempfile.TemporaryDirectory(prefix="oma-slotjpg-") as td:
                    im, _ = _capture_slot_image(match, ds.get("contexts") or {}, rpc_fn, td)
                if im is None:
                    self._send_bytes(503, "application/json", b'{"ok":false,"error":"frame_unavailable"}')
                    return
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=82)
                self._send_bytes(200, "image/jpeg", buf.getvalue())
                return

            if p == "/grid.jpg":
                self._send_bytes(200, "image/jpeg", self._jpeg_of_grid())
                return

            if p == "/grid.mjpeg":
                boundary = "omaframe"
                self.send_response(200)
                self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    while not server_stop.is_set():
                        t0 = time.monotonic()
                        jpg = self._jpeg_of_grid()
                        hdr = (
                            f"--{boundary}\r\n"
                            f"Content-Type: image/jpeg\r\n"
                            f"Content-Length: {len(jpg)}\r\n\r\n"
                        ).encode("ascii")
                        self.wfile.write(hdr + jpg + b"\r\n")
                        self.wfile.flush()
                        dt = time.monotonic() - t0
                        if dt < frame_period:
                            server_stop.wait(frame_period - dt)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            self._send_bytes(404, "application/json", b'{"ok":false,"error":"not_found"}')

        def log_message(self, *args) -> None:
            pass

    srv = http.server.ThreadingHTTPServer((host, int(port)), _Handler)
    srv.daemon_threads = True
    srv._stop_event = server_stop  # type: ignore[attr-defined]
    return srv, int(srv.server_address[1])
