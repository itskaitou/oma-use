#!/usr/bin/env python3
"""`oma-use doctor`: one read-only health check of everything oma-use depends on.

Never starts the daemon, opens a window or changes a setting. Endpoint probes send no API key and count any
HTTP answer below 500 as reachable. Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import argparse
import ctypes
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

PLUGIN_ID = "itskaitou.oma-use"
PROBE_TIMEOUT_S = 1.5
REQUIRED_TOOLS = ("hyprctl", "jq", "grim", "python3")
TOOLS = (
    "hyprctl", "jq", "grim", "wf-recorder", "wtype", "wl-copy", "wl-paste", "systemd-run", "omarchy", "ffprobe",
    "magick", "mpv", "sway", "python3", "tesseract",
)


def fill_session_env(env: dict[str, str]) -> dict[str, str]:
    """Add the desktop session variables that some agent hosts strip. Never overrides a value that is set."""
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    base = os.path.join(env["XDG_RUNTIME_DIR"], "hypr")
    sigs = [env["HYPRLAND_INSTANCE_SIGNATURE"]] if env.get("HYPRLAND_INSTANCE_SIGNATURE") else [
        os.path.basename(p) for p in sorted(glob.glob(os.path.join(base, "*")), key=os.path.getmtime, reverse=True)
    ]
    for sig in sigs:
        try:
            with open(os.path.join(base, sig, "hyprland.lock"), encoding="utf-8") as fh:
                pid, display = fh.read().split()[:2]
            os.kill(int(pid), 0)
        except (OSError, ValueError):
            continue
        env.setdefault("HYPRLAND_INSTANCE_SIGNATURE", sig)
        env.setdefault("WAYLAND_DISPLAY", display)
        break
    return env


def _check(name: str, status: str, detail: str, fix: str = "", **data: Any) -> dict[str, Any]:
    """status is ok, warn (optional or on demand), fail (broken) or skip. ok is null when skipped."""
    out: dict[str, Any] = {"name": name, "ok": None if status == "skip" else status == "ok", "status": status, "detail": detail}
    if fix and status != "ok":
        out["fix"] = fix
    return {**out, **({"data": data} if data else {})}


def _run(argv: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        cp = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
        return cp.returncode, cp.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def _public_url(url: str) -> str:
    """scheme://host:port only: a configured URL can carry a login or a key."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or "?"
        port = f":{p.port}" if p.port else ""
    except ValueError:
        return "(invalid URL)"
    return f"{p.scheme}://{f'[{host}]' if ':' in host else host}{port}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


def _get(url: str, loopback: bool = False) -> tuple[int, bytes]:
    handlers: list[Any] = [_NoRedirect()] + ([urllib.request.ProxyHandler({})] if loopback else [])
    try:
        with urllib.request.build_opener(*handlers).open(url, timeout=PROBE_TIMEOUT_S) as resp:
            return int(resp.status), resp.read(4_000_000)
    except urllib.error.HTTPError as exc:
        exc.close()
        return int(exc.code), b""


def _reach(url: str) -> tuple[bool, str]:
    """(reachable, words) for one endpoint."""
    t0 = time.monotonic()
    try:
        code, _ = _get(url)
    except Exception as exc:
        why = getattr(exc, "reason", None) or exc
        return False, f"{_public_url(url)} unreachable ({type(why).__name__})"
    return code < 500, f"{_public_url(url)} HTTP {code} in {round((time.monotonic() - t0) * 1000)} ms"


# ---------- Checks ----------

def check_hyprland() -> dict[str, Any]:
    if not shutil.which("hyprctl"):
        return _check("hyprland", "fail", "hyprctl not found", "Run this inside an Omarchy (Hyprland) session", version="missing", lua=False)
    rc, out = _run(["hyprctl", "version"])
    ver = (out.splitlines() or [""])[0].strip()
    if rc != 0 or not ver:
        return _check("hyprland", "fail", "hyprctl gets no answer from Hyprland", "Run this inside your desktop session", version=ver or "missing", lua=False)
    lua = _run(["hyprctl", "eval", "return 1"])[0] == 0
    return _check("hyprland", "ok", f"{ver.split(' built')[0]}, {'Lua config (eval)' if lua else 'legacy IPC'}", version=ver, lua=lua)


def check_tools() -> dict[str, Any]:
    missing = [t for t in TOOLS if not shutil.which(t)]
    broken = [t for t in missing if t in REQUIRED_TOOLS]
    if not missing:
        return _check("tools", "ok", f"all {len(TOOLS)} command-line tools found")
    return _check("tools", "fail" if broken else "warn", "missing: " + ", ".join(missing), "Install with: omarchy pkg add <package>")


def _daemon_socket() -> str:
    """Same rule as default_socket_path() in bin/oma-used."""
    override = os.environ.get("OMA_USED_SOCKET", "").strip()
    if override:
        return override
    rt = os.environ.get("XDG_RUNTIME_DIR", "").rstrip("/").split("/oma-use-bg", 1)[0] or f"/run/user/{os.getuid()}"
    return os.path.join(rt, "oma-use", "oma-used.sock")


def check_daemon() -> dict[str, Any]:
    path = _daemon_socket()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(PROBE_TIMEOUT_S)
            s.connect(path)
            s.sendall(b'{"method": "ping", "params": {}}\n')
            res = json.loads(s.makefile("rb").readline(65536))
        up = float(res["uptime_s"])
    except (FileNotFoundError, ConnectionRefusedError):
        return _check("daemon", "warn", "oma-used is not running; it starts by itself when needed", "oma-use daemon start")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _check("daemon", "fail", f"oma-used does not answer ({type(exc).__name__})", "oma-use daemon stop && oma-use daemon start")
    return _check("daemon", "ok", f"oma-used up {int(up // 3600)}h{int(up % 3600 // 60):02d}m, pid {res.get('pid')}", uptime_s=up, pid=res.get("pid"))


def check_browser() -> dict[str, Any]:
    from oma_use_cdp_live import _cdp_base_urls

    for base in _cdp_base_urls():
        try:
            ver = json.loads(_get(base + "/json/version", loopback=True)[1])
            tabs = json.loads(_get(base + "/json/list", loopback=True)[1])
            pages = sum(1 for t in tabs if t.get("type") == "page")
            name = str(ver["Browser"])
        except Exception:
            continue
        return _check("live_browser", "ok", f"{name} at {_public_url(base)}, {pages} page tabs", browser=name, tabs=pages)
    return _check(
        "live_browser", "warn", "no browser answers on the local debugging port, so live browser runs are off",
        "Start your browser with --remote-debugging-port=9222",
    )


def check_layer_shell() -> dict[str, Any]:
    procs = 0
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                args = fh.read().split(b"\0")
        except OSError:
            continue
        # argv is [python, .../oma_used_hud.py]; "--cli" is the short-lived annotate command
        if len(args) > 1 and os.path.basename(args[1]) == b"oma_used_hud.py" and b"--cli" not in args:
            procs += 1
    try:
        import gi

        # Finds the bindings without importing Gtk, which would connect to the display
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gtk4LayerShell", "1.0")
        ctypes.CDLL("libgtk4-layer-shell.so")
    except (ImportError, ValueError, OSError) as exc:
        return _check("layer_shell", "warn", f"no on-screen notes or cursor ({type(exc).__name__})", "omarchy pkg add gtk4-layer-shell python-gobject", hud_processes=procs)
    if procs > 1:
        return _check("layer_shell", "warn", f"{procs} overlay processes are running, expected one", "oma-use daemon stop && oma-use daemon start", hud_processes=procs)
    return _check("layer_shell", "ok", f"Gtk4LayerShell available, overlay {'running' if procs else 'idle'}", hud_processes=procs)


def check_accessibility() -> dict[str, Any]:
    reg = next((p for p in ("/usr/lib/at-spi2-registryd", "/usr/libexec/at-spi2-registryd") if os.access(p, os.X_OK)), "")
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        found = bool(reg)
    except (ImportError, ValueError):
        found = False
    if found:
        return _check("accessibility", "ok", "AT-SPI2 available", path=reg)
    return _check("accessibility", "warn", "AT-SPI2 missing, so apps cannot be read by element", "omarchy pkg add at-spi2-core python-gobject", path=reg)


def check_recorder() -> dict[str, Any]:
    path = shutil.which("wf-recorder")
    return _check("recorder", "ok", path) if path else _check("recorder", "warn", "wf-recorder not found, so no screen video", "omarchy pkg add wf-recorder")


def check_microphone() -> dict[str, Any]:
    from oma_use_voice import load_voice_config

    want = load_voice_config().mic_device
    rc, out = _run(["pw-dump"], PROBE_TIMEOUT_S)
    try:
        props = [((n.get("info") or {}).get("props") or {}) for n in json.loads(out)] if rc == 0 else None
    except (ValueError, AttributeError):
        props = None
    if props is None:
        return _check("microphone", "warn", "PipeWire gives no device list", "systemctl --user status pipewire")
    sources = {str(p.get("node.name")) for p in props if "Audio/Source" in str(p.get("media.class") or "")}
    if want and want not in sources:
        return _check("microphone", "fail", f"configured mic_device '{want}' is not present", "Set [voice] mic_device in config.toml to a name from: pactl list short sources")
    if not sources:
        return _check("microphone", "warn", "no microphone found", "Connect a microphone")
    return _check("microphone", "ok", f"'{want}' is present" if want else f"system default, {len(sources)} available")


def check_config() -> dict[str, Any]:
    from oma_use_runner import default_config_path

    path = default_config_path()
    if not os.path.isfile(path):
        return _check("config", "warn", "no config.toml, using defaults", f"Create {path}")
    try:
        with open(path, "rb") as fh:
            tomllib.load(fh)
    except (OSError, ValueError):  # the parser's message can quote the file, which may hold keys
        return _check("config", "fail", f"{path} cannot be read as TOML, so its settings are ignored", "Fix the syntax error in that file")
    return _check("config", "ok", path)


def _check_endpoints(name: str, urls: list[str], unset_fix: str) -> dict[str, Any]:
    urls = list(dict.fromkeys(u for u in urls if u))
    if not urls:
        return _check(name, "warn", "not configured", unset_fix)
    got = [_reach(u) for u in urls]
    good = sum(ok for ok, _ in got)
    status = "ok" if good == len(got) else ("warn" if good else "fail")
    return _check(name, status, "; ".join(w for _, w in got), "Start the server or correct its address in config.toml")


def _models_url(base: str) -> str:
    return base.rstrip("/").removesuffix("/chat/completions") + "/models" if base else ""


def check_vlm() -> dict[str, Any]:
    from oma_use_runner import load_vlm_config

    return _check_endpoints("vlm", [_models_url(load_vlm_config().base_url)], "Set [vlm] base_url and model in config.toml")


def check_fast_vision() -> dict[str, Any]:
    from oma_use_runner import load_vlm_config

    cfg = load_vlm_config()
    urls = [_models_url(u) for u in (cfg.fast_vision_url, *cfg.fast_vision_urls)]
    return _check_endpoints("fast_vision", urls, "Optional: set [vlm] fast_vision_url in config.toml")


def check_asr() -> dict[str, Any]:
    from oma_use_voice import load_voice_config

    cfg = load_voice_config()
    return _check_endpoints("asr", [cfg.asr_url, cfg.asr_fallback_url], "Set [voice] asr_url in config.toml to use voice")


def check_bar_plugin() -> dict[str, Any]:
    conf = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "omarchy")
    fix = f"omarchy plugin enable {PLUGIN_ID} --section centerBegin"
    if not os.path.isfile(os.path.join(conf, "plugins", PLUGIN_ID, "manifest.json")):
        return _check("bar_plugin", "warn", "not installed", "Run install.sh from the oma-use repository")

    def has(x: Any) -> bool:
        if isinstance(x, dict):
            return any(has(v) for v in x.values())
        return any(has(v) for v in x) if isinstance(x, list) else x == PLUGIN_ID

    try:
        with open(os.path.join(conf, "shell.json"), encoding="utf-8") as fh:
            shell = json.load(fh)
    except (OSError, ValueError):
        return _check("bar_plugin", "warn", "installed, but shell.json cannot be read", fix)
    if not isinstance(shell, dict) or not has(shell.get("bar")) or has(shell.get("disabledPlugins")):
        return _check("bar_plugin", "warn", "installed but not on the bar", fix)
    return _check("bar_plugin", "ok", "installed and on the bar")


CHECKS: tuple[tuple[str, Callable[[], dict[str, Any]]], ...] = (
    ("hyprland", check_hyprland), ("tools", check_tools), ("daemon", check_daemon), ("live_browser", check_browser),
    ("layer_shell", check_layer_shell), ("accessibility", check_accessibility), ("recorder", check_recorder),
    ("microphone", check_microphone), ("config", check_config), ("vlm", check_vlm), ("fast_vision", check_fast_vision),
    ("asr", check_asr), ("bar_plugin", check_bar_plugin),
)
NETWORK_CHECKS = frozenset({"vlm", "fast_vision", "asr"})


def run_checks(offline: bool = False) -> dict[str, Any]:
    """Run every check at once; one that breaks or hangs is reported and does not hold up the rest."""
    import oma_use_voice  # noqa: F401  (imported once here, not raced by the threads)

    done: dict[str, dict[str, Any]] = {}

    def one(name: str, fn: Callable[[], dict[str, Any]]) -> None:
        try:
            done[name] = fn()
        except Exception as exc:
            done[name] = _check(name, "fail", f"check crashed ({type(exc).__name__})")

    threads = []
    for name, fn in CHECKS:
        if offline and name in NETWORK_CHECKS:
            done[name] = _check(name, "skip", "skipped (--offline)")
            continue
        threads.append(threading.Thread(target=one, args=(name, fn), daemon=True))
        threads[-1].start()
    deadline = time.monotonic() + 8.0
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    checks = [done.get(name) or _check(name, "fail", "no answer in time") for name, _ in CHECKS]
    by_name = {c["name"]: c for c in checks}
    hypr = by_name["hyprland"].get("data") or {}
    tools = [{"name": t, "present": bool(shutil.which(t)), "path": shutil.which(t) or ""} for t in TOOLS]
    try:
        import PIL  # noqa: F401
        pil = True
    except ImportError:
        pil = False
    tools.append({"name": "python-pillow", "present": pil, "path": "PIL" if pil else ""})
    tools.append({
        "name": "at-spi2", "present": bool(by_name["accessibility"]["ok"]),
        "path": (by_name["accessibility"].get("data") or {}).get("path", ""),
    })
    return {
        "ok": not any(c["status"] == "fail" for c in checks),
        "version": os.environ.get("OMA_USE_VERSION", ""),
        "offline": offline,
        "summary": {s: sum(c["status"] == s for c in checks) for s in ("ok", "warn", "fail", "skip")},
        "checks": checks,
        # Kept for callers of the older `doctor --json`
        "hyprland": hypr.get("version", "missing"),
        "hyprlandLua": bool(hypr.get("lua")),
        "waylandDisplay": os.environ.get("WAYLAND_DISPLAY", ""),
        "tools": tools,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="oma-use doctor", description="Check everything oma-use needs. Changes nothing.")
    p.add_argument("-j", "--json", action="store_true", help="Structured output")
    p.add_argument("--offline", action="store_true", help="Skip the configured VLM and speech servers")
    args = p.parse_args(argv)
    fill_session_env(os.environ)  # type: ignore[arg-type]
    res = run_checks(args.offline)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    print(f"oma-use {res['version']}")
    for c in res["checks"]:
        print(f"  {c['status']:<5} {c['name']:<14} {c['detail']}")
        if c.get("fix"):
            print(f"  {'':<5} {'':<14} fix: {c['fix']}")
    s = res["summary"]
    print(f"{s['ok']} ok, {s['warn']} warnings, {s['fail']} failed" + (f", {s['skip']} skipped" if s["skip"] else ""))
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # a probe stuck in DNS must not hold up the exit
